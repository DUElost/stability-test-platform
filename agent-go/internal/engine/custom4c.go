package engine

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync/atomic"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/objstore"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

const (
	// DefaultCustom4CKLaneLimit bounds concurrent Stage 4C script subprocesses on
	// one host, independent of Stage 1 Flash K-Lane slots.
	DefaultCustom4CKLaneLimit = 2
	// DefaultCustom4CDrainTimeout bounds the Stage 5B custom-artifact pure-upload
	// drain window (never runs scripts).
	DefaultCustom4CDrainTimeout = 90 * time.Second
	// DefaultCustom4CUploadTimeout bounds a single 4C raw file upload.
	DefaultCustom4CUploadTimeout = 30 * time.Second

	maxCustom4CSummaryBytes       = 16 * 1024
	maxCustom4CEvents             = 20
	custom4CIPCReadChunkBytes     = 256 * 1024
	maxCustom4CFilesWalkedPerStep = 512
	maxCustom4CFilesPerTickSync   = 32
	custom4CArtifactsSubdirName   = "custom_artifacts"
	custom4CIPEventsFileName      = "custom_4c_events.jsonl"
)

// CustomArtifactUploader is the narrow raw object upload surface required by
// Stage 4C artifact sync (satisfied by *objstore.Client).
type CustomArtifactUploader interface {
	UploadFileRaw(ctx context.Context, localPath string, meta objstore.UploadMetadata) (objstore.UploadRawResult, error)
}

// Custom4CProgressSink is the narrow KV surface required to publish isolated
// Stage 4C JSON summaries to job_progress/job4c.<job_id> (satisfied by *natsclient.Client).
type Custom4CProgressSink interface {
	PutJobCustom4C(ctx context.Context, jobID int64, payload []byte) (uint64, error)
}

// Custom4CEvent is one bounded custom-script event entry in the shared 4C summary.
type Custom4CEvent struct {
	TSUnixMs int64  `json:"ts_unix_ms"`
	StepID   string `json:"step_id"`
	Event    string `json:"event"`
	Detail   string `json:"detail"`
}

// Custom4CStepSummary mirrors #4767 §2.3 steps.<step_id> summary fields.
type Custom4CStepSummary struct {
	StepKey        string         `json:"step_key"`
	ActionName     string         `json:"action_name"`
	ActionVersion  string         `json:"action_version"`
	Ticks          uint64         `json:"ticks"`
	Errors         uint64         `json:"errors"`
	LastOutcome    string         `json:"last_outcome"`
	LastMessage    string         `json:"last_message"`
	LastTickUnixMs int64          `json:"last_tick_unix_ms"`
	LastMetrics    map[string]any `json:"last_metrics"`
}

// Custom4CJobSummary mirrors #4767 §2.3 job4c.<job_id> and metrics_json["custom_4c"].
type Custom4CJobSummary struct {
	JobID           int64                          `json:"job_id"`
	ExecutionEpoch  uint64                         `json:"execution_epoch"`
	UpdatedAtUnixMs int64                          `json:"updated_at_unix_ms"`
	Ticks           uint64                         `json:"ticks"`
	Errors          uint64                         `json:"errors"`
	UploadOK        uint64                         `json:"upload_ok"`
	UploadErrors    uint64                         `json:"upload_errors"`
	Steps           map[string]Custom4CStepSummary `json:"steps"`
	Events          []Custom4CEvent                `json:"events"`
}

// SafeCustom4CStepKey maps an arbitrary step ID to a collision-resistant,
// traversal-proof segment: [A-Za-z0-9_-]{1,32}_<sha256(stepID)[:8]>.
func SafeCustom4CStepKey(stepID string) string {
	sum := sha256.Sum256([]byte(stepID))
	suffix := hex.EncodeToString(sum[:])[:8]

	var b strings.Builder
	for i := 0; i < len(stepID) && b.Len() < 32; i++ {
		c := stepID[i]
		switch {
		case c >= 'A' && c <= 'Z', c >= 'a' && c <= 'z', c >= '0' && c <= '9', c == '_', c == '-':
			b.WriteByte(c)
		default:
			b.WriteByte('_')
		}
	}
	prefix := strings.Trim(b.String(), "_-")
	if prefix == "" {
		prefix = "step"
	}
	return prefix + "_" + suffix
}

func custom4CLogsRootCandidates(jobLogsRoot string) []string {
	fallback := filepath.Join(os.TempDir(), fallbackJobLogsRootName)
	primary := strings.TrimSpace(jobLogsRoot)
	if primary == "" || primary == fallback {
		return []string{fallback}
	}
	return []string{primary, fallback}
}

func custom4CStepDirInRoot(root string, jobID int64, epoch uint64, stepID string) string {
	jobDirName := fmt.Sprintf("job-%d-epoch-%d", jobID, epoch)
	return filepath.Join(root, jobDirName, custom4CArtifactsSubdirName, SafeCustom4CStepKey(stepID))
}

// ResolveCustom4CDir is the single-source resolver for a 4C step's artifact
// directory (<root>/job-<jobID>-epoch-<epoch>/custom_artifacts/<SafeCustom4CStepKey>).
// It creates the directory with 0700 and shares ensureJobLogDir's exact fallback
// to os.TempDir()/stp-agent-job-logs when jobLogsRoot is empty or uncreatable.
// DefaultStepExecutor (STP_CUSTOM_ARTIFACT_DIR) and Manager artifact sync both use it.
func ResolveCustom4CDir(jobLogsRoot string, jobID int64, epoch uint64, stepID string) (string, error) {
	roots := custom4CLogsRootCandidates(jobLogsRoot)
	var lastErr error
	for _, root := range roots {
		if err := os.MkdirAll(root, 0o700); err != nil {
			lastErr = err
			continue
		}
		jobDir := filepath.Join(root, fmt.Sprintf("job-%d-epoch-%d", jobID, epoch))
		if err := os.MkdirAll(jobDir, 0o700); err != nil {
			lastErr = err
			continue
		}
		dir := custom4CStepDirInRoot(root, jobID, epoch, stepID)
		if err := os.MkdirAll(dir, 0o700); err != nil {
			lastErr = err
			continue
		}
		_ = os.Chmod(jobDir, 0o700)
		_ = os.Chmod(dir, 0o700)
		return dir, nil
	}
	if lastErr == nil {
		lastErr = errors.New("engine: no custom 4C directory root available")
	}
	return "", lastErr
}

func custom4CJobLogDir(jobLogsRoot string, jobID int64, epoch uint64) string {
	jobDirName := fmt.Sprintf("job-%d-epoch-%d", jobID, epoch)
	roots := custom4CLogsRootCandidates(jobLogsRoot)
	for _, r := range roots {
		d := filepath.Join(r, jobDirName)
		if st, err := os.Stat(d); err == nil && st.IsDir() {
			return d
		}
	}
	return filepath.Join(roots[0], jobDirName)
}

func custom4CObjectKey(planRunID, jobID int64, stepKey, relSlashPath string) string {
	return fmt.Sprintf("custom-artifacts/%d/jobs/%d/steps/%s/%s", planRunID, jobID, stepKey, relSlashPath)
}

// custom4CLanePool is a host-level context-cancellable semaphore for 4C scripts.
type custom4CLanePool struct {
	sem chan struct{}
}

func newCustom4CLanePool(limit int) *custom4CLanePool {
	if limit <= 0 {
		limit = DefaultCustom4CKLaneLimit
	}
	return &custom4CLanePool{sem: make(chan struct{}, limit)}
}

func (p *custom4CLanePool) Acquire(ctx context.Context) error {
	if p == nil {
		return nil
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	select {
	case p.sem <- struct{}{}:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (p *custom4CLanePool) Release() {
	if p == nil {
		return
	}
	select {
	case <-p.sem:
	default:
	}
}

func (p *custom4CLanePool) InUse() int {
	if p == nil {
		return 0
	}
	return len(p.sem)
}

func (p *custom4CLanePool) Limit() int {
	if p == nil {
		return 0
	}
	return cap(p.sem)
}

type custom4CFileWatermark struct {
	size    int64
	mtimeNS int64
}

// custom4CJobState holds all mutable per-job 4C state. Every field below is read
// or written ONLY while holding lockCh (the single per-job 4C serialization lock).
// lockCh is channel-based so acquisition is context-cancellable (never blocks
// ShutdownGrace or loop exit on a stuck peer).
type custom4CJobState struct {
	lockCh chan struct{} // pre-filled token mutex (cap 1)

	steps       map[string]Custom4CStepSummary
	stepOrder   []string
	watermarks  map[string]custom4CFileWatermark
	uploadOK    uint64
	uploadErr   uint64
	events      []Custom4CEvent
	ipcOffset   int64
	ipcFileInfo os.FileInfo
}

func newCustom4CJobState(steps []*agentv2.StageStepSpec) *custom4CJobState {
	lockCh := make(chan struct{}, 1)
	lockCh <- struct{}{}
	st := &custom4CJobState{
		lockCh:     lockCh,
		steps:      make(map[string]Custom4CStepSummary),
		watermarks: make(map[string]custom4CFileWatermark),
		events:     make([]Custom4CEvent, 0, maxCustom4CEvents),
	}
	for _, spec := range steps {
		if spec == nil {
			continue
		}
		id := spec.GetStepId()
		if _, exists := st.steps[id]; exists {
			continue
		}
		st.stepOrder = append(st.stepOrder, id)
		st.steps[id] = Custom4CStepSummary{
			StepKey:       SafeCustom4CStepKey(id),
			ActionName:    NormalizeActionName(spec.GetActionName()),
			ActionVersion: spec.GetActionVersion(),
			LastMetrics:   map[string]any{},
		}
	}
	sort.Strings(st.stepOrder)
	return st
}

func (st *custom4CJobState) acquire(ctx context.Context) error {
	if st == nil {
		return errors.New("engine: nil custom 4C job state")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	select {
	case <-st.lockCh:
		if err := ctx.Err(); err != nil {
			st.lockCh <- struct{}{}
			return err
		}
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (st *custom4CJobState) release() {
	if st == nil {
		return
	}
	st.lockCh <- struct{}{}
}

func custom4COutcomeLabel(res StepResult, err error) string {
	switch {
	case (err != nil && errors.Is(err, context.DeadlineExceeded)) || res.TimedOut:
		return "TIMED_OUT"
	case (err != nil && errors.Is(err, context.Canceled)) || res.KilledByCancel:
		return "ABORTED"
	case err != nil || res.ExitCode != 0:
		return "FAILED"
	default:
		return "SUCCEEDED"
	}
}

func parseCustom4CMetrics(raw string) map[string]any {
	out := map[string]any{}
	s := strings.TrimSpace(raw)
	if s == "" || s == "null" {
		return out
	}
	dec := json.NewDecoder(strings.NewReader(s))
	dec.UseNumber()
	var m map[string]any
	if err := dec.Decode(&m); err != nil || m == nil {
		return out
	}
	return m
}

func (st *custom4CJobState) recordTick(step *agentv2.StageStepSpec, res StepResult, execErr error, countError bool, nowMs int64) {
	if st == nil || step == nil {
		return
	}
	id := step.GetStepId()
	ss, ok := st.steps[id]
	if !ok {
		ss = Custom4CStepSummary{
			StepKey:       SafeCustom4CStepKey(id),
			ActionName:    NormalizeActionName(step.GetActionName()),
			ActionVersion: step.GetActionVersion(),
		}
		st.stepOrder = append(st.stepOrder, id)
		sort.Strings(st.stepOrder)
	}
	ss.Ticks++
	if countError {
		ss.Errors++
	}
	msg := res.Message
	if msg == "" && execErr != nil {
		msg = execErr.Error()
	}
	if msg == "" && res.ExitCode != 0 {
		msg = fmt.Sprintf("exit_code=%d", res.ExitCode)
	}
	ss.LastOutcome = custom4COutcomeLabel(res, execErr)
	ss.LastMessage = truncateText(msg, 512)
	ss.LastTickUnixMs = nowMs
	ss.LastMetrics = parseCustom4CMetrics(res.MetricsJSON)
	st.steps[id] = ss
}

func (st *custom4CJobState) snapshotLocked(jobID int64, epoch uint64, nowMs int64) Custom4CJobSummary {
	out := Custom4CJobSummary{
		JobID:           jobID,
		ExecutionEpoch:  epoch,
		UpdatedAtUnixMs: nowMs,
		Steps:           make(map[string]Custom4CStepSummary, len(st.steps)),
		Events:          make([]Custom4CEvent, len(st.events)),
		UploadOK:        st.uploadOK,
		UploadErrors:    st.uploadErr,
	}
	copy(out.Events, st.events)
	for id, ss := range st.steps {
		out.Ticks += ss.Ticks
		out.Errors += ss.Errors
		cp := ss
		if ss.LastMetrics == nil {
			cp.LastMetrics = map[string]any{}
		} else {
			m := make(map[string]any, len(ss.LastMetrics))
			for k, v := range ss.LastMetrics {
				m[k] = v
			}
			cp.LastMetrics = m
		}
		out.Steps[id] = cp
	}
	return out
}

// marshalCustom4CSummaryBounded trims events (<=20, oldest dropped first),
// then last_metrics, then last_message on a private deep copy, re-marshaling via
// encoding/json and re-checking byte length after every step until <=16 KiB.
// It NEVER slices marshaled bytes and always emits valid JSON / UTF-8.
func marshalCustom4CSummaryBounded(in Custom4CJobSummary) ([]byte, error) {
	// Work on a private copy so trimming never mutates the caller's live state.
	if in.Steps == nil {
		in.Steps = map[string]Custom4CStepSummary{}
	} else {
		m := make(map[string]Custom4CStepSummary, len(in.Steps))
		for k, v := range in.Steps {
			if v.LastMetrics == nil {
				v.LastMetrics = map[string]any{}
			} else {
				lm := make(map[string]any, len(v.LastMetrics))
				for mk, mv := range v.LastMetrics {
					lm[mk] = mv
				}
				v.LastMetrics = lm
			}
			m[k] = v
		}
		in.Steps = m
	}
	if len(in.Events) == 0 {
		in.Events = []Custom4CEvent{}
	} else {
		ev := make([]Custom4CEvent, len(in.Events))
		copy(ev, in.Events)
		if len(ev) > maxCustom4CEvents {
			ev = ev[len(ev)-maxCustom4CEvents:]
		}
		in.Events = ev
	}

	ids := make([]string, 0, len(in.Steps))
	for id := range in.Steps {
		ids = append(ids, id)
	}
	sort.Strings(ids)

	fits := func() ([]byte, bool, error) {
		b, err := json.Marshal(in)
		if err != nil {
			return nil, false, err
		}
		return b, len(b) <= maxCustom4CSummaryBytes, nil
	}

	if b, ok, err := fits(); err != nil || ok {
		return b, err
	}

	// 1. Drop oldest events progressively.
	for len(in.Events) > 0 {
		if len(in.Events) == 1 {
			in.Events = []Custom4CEvent{}
		} else {
			in.Events = in.Events[len(in.Events)/2:]
		}
		if b, ok, err := fits(); err != nil || ok {
			return b, err
		}
	}

	// 2. Clear last_metrics per step in deterministic order.
	for _, id := range ids {
		ss := in.Steps[id]
		ss.LastMetrics = map[string]any{}
		in.Steps[id] = ss
		if b, ok, err := fits(); err != nil || ok {
			return b, err
		}
	}

	// 3. Truncate last_message progressively.
	for _, maxMsg := range []int{128, 0} {
		for _, id := range ids {
			ss := in.Steps[id]
			ss.LastMessage = truncateText(ss.LastMessage, maxMsg)
			in.Steps[id] = ss
		}
		if b, ok, err := fits(); err != nil || ok {
			return b, err
		}
	}

	// 4. Defensive minimal envelope (only reachable with pathological step IDs).
	minimal := Custom4CJobSummary{
		JobID:           in.JobID,
		ExecutionEpoch:  in.ExecutionEpoch,
		UpdatedAtUnixMs: in.UpdatedAtUnixMs,
		Ticks:           in.Ticks,
		Errors:          in.Errors,
		UploadOK:        in.UploadOK,
		UploadErrors:    in.UploadErrors,
		Steps:           map[string]Custom4CStepSummary{},
		Events:          []Custom4CEvent{},
	}
	b, err := json.Marshal(minimal)
	if err != nil {
		return nil, err
	}
	if len(b) > maxCustom4CSummaryBytes {
		return nil, errors.New("engine: minimal custom 4C summary exceeds size cap")
	}
	return b, nil
}

type custom4CFileCandidate struct {
	localPath string
	rel       string
	size      int64
	mtimeNS   int64
}

func listCustom4CFiles(stepDir string) []custom4CFileCandidate {
	out := make([]custom4CFileCandidate, 0, 16)
	_ = filepath.WalkDir(stepDir, func(p string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			if d != nil && d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		if d == nil {
			return nil
		}
		if d.IsDir() {
			if p != stepDir && strings.HasPrefix(d.Name(), ".") {
				return filepath.SkipDir
			}
			return nil
		}
		if d.Type()&fs.ModeSymlink != 0 || !objstore.IsRawUploadCandidateName(d.Name()) {
			return nil
		}
		info, err := d.Info()
		if err != nil || !info.Mode().IsRegular() || info.Size() < 1 {
			return nil
		}
		rel, err := filepath.Rel(stepDir, p)
		if err != nil || rel == "." || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
			return nil
		}
		out = append(out, custom4CFileCandidate{
			localPath: p,
			rel:       filepath.ToSlash(rel),
			size:      info.Size(),
			mtimeNS:   info.ModTime().UnixNano(),
		})
		if len(out) >= maxCustom4CFilesWalkedPerStep {
			return filepath.SkipAll
		}
		return nil
	})
	sort.Slice(out, func(i, j int) bool { return out[i].rel < out[j].rel })
	return out
}

func (m *Manager) custom4CJobLogsRoot() string {
	if m == nil {
		return ""
	}
	if root := strings.TrimSpace(m.cfg.JobLogsRoot); root != "" {
		return root
	}
	if de, ok := m.executor.(*DefaultStepExecutor); ok && de != nil {
		return strings.TrimSpace(de.JobLogsRoot)
	}
	return ""
}

func (m *Manager) custom4CUploadTimeout() time.Duration {
	if m.cfg.Custom4CUploadTimeout > 0 {
		return m.cfg.Custom4CUploadTimeout
	}
	return DefaultCustom4CUploadTimeout
}

func (m *Manager) custom4CDrainTimeout() time.Duration {
	if m.cfg.Custom4CDrainTimeout > 0 {
		return m.cfg.Custom4CDrainTimeout
	}
	return DefaultCustom4CDrainTimeout
}

// syncCustom4CStep uploads only changed on-disk regular artifacts for one step.
// Caller MUST hold st lockCh. Never runs scripts, never touches watermarks unless
// UploadFileRaw succeeds AND reports Completion.Verified == true. A missing
// directory is a silent 0-file success. Parent cancellation stops promptly
// without counting teardown cancellation as an upload error.
func (m *Manager) syncCustom4CStep(
	ctx context.Context,
	jobLogsRoot string,
	info JobInfo,
	epoch uint64,
	stepID string,
	st *custom4CJobState,
	maxFiles int,
) (okCount, errCount uint64, cancelled bool) {
	uploader := m.custom4CUploader
	if uploader == nil || st == nil || info.PlanRunID <= 0 || info.JobID <= 0 {
		return 0, 0, false
	}
	dir, dirErr := ResolveCustom4CDir(jobLogsRoot, info.JobID, epoch, stepID)
	if dirErr != nil || dir == "" {
		return 0, 0, false
	}
	files := listCustom4CFiles(dir)
	if len(files) == 0 {
		return 0, 0, false
	}

	stepKey := SafeCustom4CStepKey(stepID)
	uploadTimeout := m.custom4CUploadTimeout()
	processed := 0
	for _, fc := range files {
		if maxFiles > 0 && processed >= maxFiles {
			break
		}
		if err := ctx.Err(); err != nil {
			return okCount, errCount, true
		}
		wmKey := stepKey + "\x00" + fc.rel
		if wm, exists := st.watermarks[wmKey]; exists && wm.size == fc.size && wm.mtimeNS == fc.mtimeNS {
			continue
		}
		processed++

		fileCtx, cancelFile := context.WithTimeout(ctx, uploadTimeout)
		planRunID := info.PlanRunID
		jobID := info.JobID
		ep := epoch
		meta := objstore.UploadMetadata{
			Role:           objstore.RoleCustomArtifact,
			ObjectKey:      custom4CObjectKey(planRunID, jobID, stepKey, fc.rel),
			HostID:         info.HostID,
			PlanRunID:      &planRunID,
			JobID:          &jobID,
			ExecutionEpoch: &ep,
		}
		if info.LeaseFencingToken > 0 {
			lt := info.LeaseFencingToken
			meta.LeaseFencingToken = &lt
		}
		res, upErr := uploader.UploadFileRaw(fileCtx, fc.localPath, meta)
		cancelFile()

		if ctx.Err() != nil {
			return okCount, errCount, true
		}
		if upErr != nil || !res.Completion.Verified {
			st.uploadErr++
			errCount++
			continue
		}
		st.watermarks[wmKey] = custom4CFileWatermark{size: fc.size, mtimeNS: fc.mtimeNS}
		st.uploadOK++
		okCount++
	}
	return okCount, errCount, false
}

// collectCustom4CEventsLocked incrementally reads $STP_LOG_DIR/custom_4c_events.jsonl
// (same (job_id, epoch) IPC only — never uploaded to S3), skipping incomplete
// trailing lines ("跳残末行") and tolerating rotation/truncation, keeping <=20 events.
// Caller MUST hold st lockCh.
func (m *Manager) collectCustom4CEventsLocked(jobLogsRoot string, info JobInfo, epoch uint64, st *custom4CJobState) {
	if st == nil {
		return
	}
	logDir := custom4CJobLogDir(jobLogsRoot, info.JobID, epoch)
	path := filepath.Join(logDir, custom4CIPEventsFileName)
	f, err := os.Open(path)
	if err != nil {
		return
	}
	defer f.Close()

	fi, err := f.Stat()
	if err != nil || !fi.Mode().IsRegular() {
		return
	}
	offset := st.ipcOffset
	if st.ipcFileInfo != nil && !os.SameFile(st.ipcFileInfo, fi) {
		// Rename rotation replaced the file with a new inode: read from byte 0
		// even when the new file is already larger than the previous offset.
		offset = 0
	}
	if fi.Size() < offset {
		// File truncated since previous read: restart from beginning.
		offset = 0
	}
	st.ipcFileInfo = fi
	if _, err := f.Seek(offset, io.SeekStart); err != nil {
		return
	}
	buf, err := io.ReadAll(io.LimitReader(f, custom4CIPCReadChunkBytes))
	if err != nil {
		return
	}
	lastNL := bytes.LastIndexByte(buf, '\n')
	if lastNL < 0 {
		// Empty or only an incomplete trailing line is available: do not consume.
		st.ipcOffset = offset
		return
	}
	complete := buf[:lastNL+1]
	st.ipcOffset = offset + int64(lastNL+1)
	nowMs := m.cfg.Clock().UnixMilli()

	for _, rawLine := range bytes.Split(complete, []byte{'\n'}) {
		line := bytes.TrimSpace(rawLine)
		if len(line) == 0 {
			continue
		}
		dec := json.NewDecoder(bytes.NewReader(line))
		dec.UseNumber()
		var obj map[string]any
		if err := dec.Decode(&obj); err != nil || obj == nil {
			continue
		}
		eventName, _ := obj["event"].(string)
		eventName = truncateText(strings.TrimSpace(eventName), 64)
		if eventName == "" {
			continue
		}
		stepID, _ := obj["step_id"].(string)
		stepID = truncateText(strings.TrimSpace(stepID), 128)

		var detail string
		switch d := obj["detail"].(type) {
		case string:
			detail = d
		case nil:
		default:
			if b, mErr := json.Marshal(d); mErr == nil {
				detail = string(b)
			}
		}
		detail = truncateText(detail, 256)

		var ts int64
		if n, ok := obj["ts_unix_ms"].(json.Number); ok {
			if v, err := n.Int64(); err == nil {
				ts = v
			} else if fv, err := n.Float64(); err == nil {
				ts = int64(fv)
			}
		}
		if ts <= 0 {
			ts = nowMs
		}
		ev := Custom4CEvent{TSUnixMs: ts, StepID: stepID, Event: eventName, Detail: detail}

		duplicate := false
		for _, prev := range st.events {
			if prev == ev {
				duplicate = true
				break
			}
		}
		if duplicate {
			continue
		}
		st.events = append(st.events, ev)
		if len(st.events) > maxCustom4CEvents {
			st.events = append([]Custom4CEvent(nil), st.events[len(st.events)-maxCustom4CEvents:]...)
		}
	}
}

func (m *Manager) marshalCustom4CStateLocked(info JobInfo, epoch uint64, st *custom4CJobState) []byte {
	snap := st.snapshotLocked(info.JobID, epoch, m.cfg.Clock().UnixMilli())
	raw, err := marshalCustom4CSummaryBounded(snap)
	if err != nil {
		m.reportErr(info.JobID, "custom_4c_marshal", err)
		return nil
	}
	return raw
}

// publishCustom4CKVLocked writes the <=16 KiB JSON summary to KV job4c.<job_id>
// with the 5s eventPublishContext timeout. Caller MUST hold st lockCh (making the
// per-job lock the single writer for job4c.<job_id>). Never touches job.<job_id>.
func (m *Manager) publishCustom4CKVLocked(info JobInfo, epoch uint64, st *custom4CJobState) {
	sink := m.custom4CKVSink
	if sink == nil || st == nil {
		return
	}
	payload := m.marshalCustom4CStateLocked(info, epoch, st)
	if len(payload) == 0 {
		return
	}
	pubCtx, cancel := m.eventPublishContext()
	_, err := sink.PutJobCustom4C(pubCtx, info.JobID, payload)
	cancel()
	if err != nil {
		m.reportErr(info.JobID, "custom_4c_kv_put", err)
	}
}

// execCustom4CScriptWithLane acquires the host 4C lane semaphore AFTER the caller
// has acquired the per-job 4C lock (strict lock order: job lock -> host lane),
// runs exactly one child-process step with a defer-released lane permit, and
// returns before any S3 upload begins so slow uploads never occupy host lanes.
func (m *Manager) execCustom4CScriptWithLane(
	ctx context.Context,
	info JobInfo,
	handle *activeJobHandle,
	step *agentv2.StageStepSpec,
) (StepResult, error, bool) {
	if m.custom4Lanes != nil {
		if err := m.custom4Lanes.Acquire(ctx); err != nil {
			return StepResult{}, err, false
		}
		defer m.custom4Lanes.Release()
	}
	if ctx.Err() != nil {
		return StepResult{}, ctx.Err(), false
	}
	if m.custom4CHook != nil {
		m.custom4CHook("lane_acquired", info.JobID, step.GetStepId())
	}
	res, err := m.runTrackedStep(ctx, info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM, step)
	return res, err, true
}

// runCustom4CStepLoop executes one Stage 4C step's non-fatal periodic loop with
// per-job serialization ("script + this tick's artifact sync"), isolated progress,
// and isolated KV summary publication. 4B loops never enter this function.
func (m *Manager) runCustom4CStepLoop(
	ctx context.Context,
	info JobInfo,
	handle *activeJobHandle,
	state *custom4CJobState,
	step *agentv2.StageStepSpec,
	defaultInterval time.Duration,
	ticks *atomic.Uint64,
	errCount *atomic.Uint64,
) {
	if state == nil || step == nil {
		return
	}
	baseInterval := time.Duration(step.GetIntervalSeconds()) * time.Second
	if baseInterval <= 0 {
		baseInterval = defaultInterval
	}
	if baseInterval <= 0 {
		baseInterval = DefaultCustomLoopInterval
	}
	maxBackoff := baseInterval * 4
	if maxBackoff < time.Second {
		maxBackoff = time.Second
	}
	curWait := baseInterval
	jobLogsRoot := m.custom4CJobLogsRoot()

	execTick := func() bool {
		if ctx.Err() != nil {
			return false
		}
		if m.custom4CHook != nil {
			m.custom4CHook("before_job_lock", info.JobID, step.GetStepId())
		}
		if err := state.acquire(ctx); err != nil {
			return false
		}
		defer state.release()

		if m.custom4CHook != nil {
			m.custom4CHook("acquired_job_lock", info.JobID, step.GetStepId())
		}
		if ctx.Err() != nil {
			return false
		}

		res, execErr, ran := m.execCustom4CScriptWithLane(ctx, info, handle, step)
		if !ran {
			return false
		}
		if ticks != nil {
			ticks.Add(1)
		}
		countErr := ctx.Err() == nil && (execErr != nil || res.ExitCode != 0)
		if countErr && errCount != nil {
			errCount.Add(1)
		}
		state.recordTick(step, res, execErr, countErr, m.cfg.Clock().UnixMilli())

		if ctx.Err() != nil {
			return false
		}

		// Host lane semaphore is already released; job lock still covers this
		// tick's artifact sync and single-writer KV summary publication.
		if m.custom4CHook != nil {
			m.custom4CHook("before_tick_sync", info.JobID, step.GetStepId())
		}
		_, _, syncCancelled := m.syncCustom4CStep(
			ctx, jobLogsRoot, info, handle.currentEpoch(), step.GetStepId(), state, maxCustom4CFilesPerTickSync,
		)
		m.collectCustom4CEventsLocked(jobLogsRoot, info, handle.currentEpoch(), state)
		if !syncCancelled && ctx.Err() == nil {
			m.publishCustom4CKVLocked(info, handle.currentEpoch(), state)
		}
		if ctx.Err() != nil {
			return false
		}

		if execErr != nil || res.ExitCode != 0 {
			curWait = minDur(curWait*2, maxBackoff)
		} else {
			curWait = baseInterval
		}
		return true
	}

	if !execTick() {
		return
	}
	for {
		timer := time.NewTimer(curWait)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
			if !execTick() {
				timer.Stop()
				return
			}
		}
	}
}

// drainCustom4CArtifacts runs the bounded Stage 5B custom-artifact drain. It is
// invoked only when !skip5B and strictly after loopWG.Wait(), so no 4C script is
// running and none is started here. Bounded by WithTimeout(collectCtx, 90s) plus
// a per-file upload deadline, and touches zero 5B/log/debt/terminal fields.
func (m *Manager) drainCustom4CArtifacts(
	collectCtx context.Context,
	info JobInfo,
	handle *activeJobHandle,
	state *custom4CJobState,
) {
	if state == nil || len(state.stepOrder) == 0 {
		return
	}
	drainCtx, cancel := context.WithTimeout(collectCtx, m.custom4CDrainTimeout())
	defer cancel()

	if err := state.acquire(drainCtx); err != nil {
		return
	}
	defer state.release()

	jobLogsRoot := m.custom4CJobLogsRoot()
	epoch := handle.currentEpoch()
	if m.custom4CHook != nil {
		m.custom4CHook("drain_started", info.JobID, "")
	}
	for _, stepID := range state.stepOrder {
		if drainCtx.Err() != nil {
			break
		}
		m.syncCustom4CStep(drainCtx, jobLogsRoot, info, epoch, stepID, state, 0)
	}
	m.collectCustom4CEventsLocked(jobLogsRoot, info, epoch, state)
	if drainCtx.Err() == nil {
		m.publishCustom4CKVLocked(info, epoch, state)
	}
}
