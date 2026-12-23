package updater

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/objstore"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats.go/jetstream"
)

const (
	// ComponentAgent is the sole component eligible for unprivileged pull self-update.
	ComponentAgent = "stp-agent"

	// DefaultHealthWindowSeconds matches ADR-0075 D4's 30-second health window.
	DefaultHealthWindowSeconds uint32 = 30
	MinHealthWindowSeconds     uint32 = 5
	MaxHealthWindowSeconds     uint32 = 300

	// ExitCodeRestartForUpdate signals the supervisor (`--supervise`) to
	// immediately restart into the newly atomically swapped binary.
	ExitCodeRestartForUpdate = 75

	// maxCandidateBinaryBytes bounds candidate self-update downloads (256 MiB).
	maxCandidateBinaryBytes int64 = 256 * 1024 * 1024
)

type boundedWriter struct {
	w       io.Writer
	limit   int64
	written int64
}

func (b *boundedWriter) Write(p []byte) (int, error) {
	if b.written+int64(len(p)) > b.limit {
		return 0, fmt.Errorf("updater: candidate binary exceeds max size %d bytes", b.limit)
	}
	n, err := b.w.Write(p)
	b.written += int64(n)
	return n, err
}

var (
	// ErrInvalidNotice indicates malformed or missing fields on AgentReleaseNotice.
	ErrInvalidNotice = errors.New("updater: invalid AgentReleaseNotice")

	// ErrComponentForbidden indicates an unprivileged self-update targeted a root-owned component.
	ErrComponentForbidden = errors.New("updater: component cannot be self-updated by unprivileged agent")

	// ErrUpdateInProgress indicates a previous release is still awaiting health confirmation.
	ErrUpdateInProgress = errors.New("updater: previous release pending health-window confirmation")

	// ErrRolledBack indicates startup health verification failed and the binary was rolled back.
	ErrRolledBack = errors.New("updater: candidate failed health window and was rolled back")

	// ErrPendingReleaseState indicates pending_release.json is present but
	// unreadable/corrupt. Both systemd and --supervise paths must fail closed:
	// never treat it as "no pending release" and never blind-overwrite the
	// binary because previous_sha256 cannot be verified.
	ErrPendingReleaseState = errors.New("updater: pending_release.json unreadable or corrupt (fail-closed)")

	// ErrReleaseDeferred indicates ApplyRelease stopped before the on-disk
	// commit critical section because an active job was running. The returned
	// ApplyOutcome carries the same deferred AgentReleaseResult as DeferRelease
	// and no live binary, backup, or pending_release.json mutation occurred.
	ErrReleaseDeferred = errors.New("updater: release deferred: active job(s) running")

	safeReleaseIDRe = regexp.MustCompile(`^[A-Za-z0-9._-]{1,128}$`)
	safeVersionRe   = regexp.MustCompile(`^[A-Za-z0-9._+-]{1,64}$`)
)

// StreamFetcher is satisfied by *objstore.Client.
type StreamFetcher interface {
	GetStream(ctx context.Context, downloadURL string, dst io.Writer, expectedSHA256 string) (objstore.TransferResult, error)
}

// ReleasePublisher is satisfied by *natsclient.Client.
type ReleasePublisher interface {
	PublishEventEnvelope(ctx context.Context, subject, msgID string, env *agentv2.Envelope) (*jetstream.PubAck, error)
}

// CommitGuard atomically checks that no execution job is active and, when
// idle, excludes new job dispatches for the duration of ApplyRelease's on-disk
// commit critical section (backup, pending_release.json, atomic rename).
// It returns a finish callback that must be invoked with committed=true when
// the binary swap succeeded. When activeJobs > 0, finish is nil and
// ApplyRelease defers with zero on-disk mutations (ErrReleaseDeferred).
type CommitGuard func() (finish func(committed bool), activeJobs uint32)

// Config configures the pull-based atomic self-updater.
type Config struct {
	HostID          string
	CurrentVersion  string
	BinaryPath      string
	StateDir        string
	Clock           func() time.Time
	VerifyCandidate func(ctx context.Context, stagedPath string) error
	OnRestart       func()
	// CommitGuard optionally serializes the final commit phase with job
	// dispatch. See CommitGuard.
	CommitGuard CommitGuard
}

// ApplyOutcome reports the result of handling one AgentReleaseNotice.
type ApplyOutcome struct {
	Switched        bool
	RestartRequired bool
	Result          *agentv2.AgentReleaseResult
}

// Manager coordinates atomic candidate staging, SHA-256 verification, backup,
// promotion, and rollback of stp-agent binaries.
type Manager struct {
	cfg     Config
	store   *StateStore
	fetcher StreamFetcher

	mu sync.Mutex
}

// NewManager initializes a validated updater Manager.
func NewManager(cfg Config, fetcher StreamFetcher) (*Manager, error) {
	if strings.TrimSpace(cfg.HostID) == "" {
		return nil, errors.New("updater: HostID is required")
	}
	if strings.TrimSpace(cfg.BinaryPath) == "" {
		return nil, errors.New("updater: BinaryPath is required")
	}
	if strings.TrimSpace(cfg.StateDir) == "" {
		return nil, errors.New("updater: StateDir is required")
	}
	if fetcher == nil {
		var err error
		fetcher, err = objstore.NewClient(objstore.Config{HostID: cfg.HostID})
		if err != nil {
			return nil, fmt.Errorf("updater: init default objstore fetcher: %w", err)
		}
	}
	if cfg.Clock == nil {
		cfg.Clock = time.Now
	}
	store, err := OpenStateStore(cfg.StateDir)
	if err != nil {
		return nil, err
	}
	return &Manager{
		cfg:     cfg,
		store:   store,
		fetcher: fetcher,
	}, nil
}

// StateStore exposes the underlying crash-safe StateStore (used by Supervisor).
func (m *Manager) StateStore() *StateStore {
	return m.store
}

// SetCommitGuard installs the CommitGuard used by ApplyRelease. Safe to call
// after construction, including while FlushPendingResult loops are running.
func (m *Manager) SetCommitGuard(guard CommitGuard) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.cfg.CommitGuard = guard
}

// ValidateNotice enforces strict syntax and ADR-0037/ADR-0075 component rules.
func ValidateNotice(notice *agentv2.AgentReleaseNotice) (string, error) {
	if notice == nil {
		return "", fmt.Errorf("%w: nil notice", ErrInvalidNotice)
	}
	rid := strings.TrimSpace(notice.GetReleaseId())
	if !safeReleaseIDRe.MatchString(rid) || rid == "." || rid == ".." {
		return "", fmt.Errorf("%w: invalid release_id %q", ErrInvalidNotice, notice.GetReleaseId())
	}
	ver := strings.TrimSpace(notice.GetTargetVersion())
	if !safeVersionRe.MatchString(ver) {
		return "", fmt.Errorf("%w: invalid target_version %q", ErrInvalidNotice, notice.GetTargetVersion())
	}
	comp := strings.TrimSpace(notice.GetComponent())
	if comp != ComponentAgent {
		return "", fmt.Errorf("%w: %q (only %q allowed)", ErrComponentForbidden, comp, ComponentAgent)
	}
	u, err := url.Parse(strings.TrimSpace(notice.GetPresignedDownloadUrl()))
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return "", fmt.Errorf("%w: invalid presigned_download_url", ErrInvalidNotice)
	}
	sha, err := objstore.ValidateSHA256(notice.GetSha256())
	if err != nil {
		return "", fmt.Errorf("%w: %v", ErrInvalidNotice, err)
	}
	return sha, nil
}

func clampHealthWindow(sec uint32) uint32 {
	if sec == 0 {
		return DefaultHealthWindowSeconds
	}
	if sec < MinHealthWindowSeconds {
		return MinHealthWindowSeconds
	}
	if sec > MaxHealthWindowSeconds {
		return MaxHealthWindowSeconds
	}
	return sec
}

// ApplyRelease validates notice, downloads and SHA-256-verifies the candidate
// binary into a sibling temp file, backs up the current live binary, persists
// PendingReleaseState, atomically renames the candidate into BinaryPath, and
// signals restart.
func (m *Manager) ApplyRelease(ctx context.Context, notice *agentv2.AgentReleaseNotice) (ApplyOutcome, error) {
	m.mu.Lock()
	defer m.mu.Unlock()

	nowMs := m.cfg.Clock().UnixMilli()
	baseResult := func(rolledBack bool, curVer, detail string) *agentv2.AgentReleaseResult {
		return m.releaseResult(notice, nowMs, rolledBack, curVer, detail)
	}

	wantSHA, err := ValidateNotice(notice)
	if err != nil {
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "rejected: "+err.Error()),
		}, err
	}

	targetVer := strings.TrimSpace(notice.GetTargetVersion())
	if pending, loadErr := m.store.LoadPendingRelease(); loadErr != nil {
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "state_error: "+loadErr.Error()),
		}, loadErr
	} else if pending != nil {
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, fmt.Sprintf("rejected: pending release %s awaiting health confirmation", pending.ReleaseID)),
		}, ErrUpdateInProgress
	}

	if targetVer == m.cfg.CurrentVersion {
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "already_at_target_version"),
		}, nil
	}

	// Refuse swapping through a symlink target binary path.
	info, statErr := os.Lstat(m.cfg.BinaryPath)
	if statErr != nil {
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "binary_stat_error: "+statErr.Error()),
		}, statErr
	}
	if info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
		err := fmt.Errorf("updater: binary path %q must be a regular non-symlink file", m.cfg.BinaryPath)
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, err.Error()),
		}, err
	}

	rid := strings.TrimSpace(notice.GetReleaseId())
	dlURL := strings.TrimSpace(notice.GetPresignedDownloadUrl())

	binDir := filepath.Dir(m.cfg.BinaryPath)
	stageFile, err := os.CreateTemp(binDir, ".stp-agent.stage-"+rid+"-*.tmp")
	if err != nil {
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "stage_create_failed: "+err.Error()),
		}, err
	}
	stagePath := stageFile.Name()
	cleanupStage := true
	defer func() {
		if cleanupStage {
			_ = os.Remove(stagePath)
		}
	}()

	bw := &boundedWriter{w: stageFile, limit: maxCandidateBinaryBytes}
	tr, dlErr := m.fetcher.GetStream(ctx, dlURL, bw, wantSHA)
	if dlErr != nil {
		_ = stageFile.Close()
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "download_or_verify_failed: "+dlErr.Error()),
		}, dlErr
	}
	if tr.Bytes == 0 || bw.written == 0 {
		_ = stageFile.Close()
		err := errors.New("updater: downloaded candidate binary is empty")
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, err.Error()),
		}, err
	}
	if err := stageFile.Chmod(0o755); err != nil {
		_ = stageFile.Close()
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "chmod_failed: "+err.Error()),
		}, err
	}
	if err := stageFile.Sync(); err != nil {
		_ = stageFile.Close()
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "fsync_failed: "+err.Error()),
		}, err
	}
	if err := stageFile.Close(); err != nil {
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "close_failed: "+err.Error()),
		}, err
	}

	// Defense-in-depth: independently verify staged binary SHA-256 on disk even
	// if a custom StreamFetcher omitted digest validation.
	gotStageSHA, hashErr := sha256File(stagePath)
	if hashErr != nil {
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "stage_hash_failed: "+hashErr.Error()),
		}, hashErr
	}
	if gotStageSHA != wantSHA {
		err := fmt.Errorf("%w: staged binary got=%s want=%s", objstore.ErrChecksumMismatch, gotStageSHA, wantSHA)
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "stage_verify_failed: "+err.Error()),
		}, err
	}

	if m.cfg.VerifyCandidate != nil {
		if err := m.cfg.VerifyCandidate(ctx, stagePath); err != nil {
			return ApplyOutcome{
				Result: baseResult(false, m.cfg.CurrentVersion, "candidate_verify_failed: "+err.Error()),
			}, err
		}
	}

	// Re-check idleness atomically before the commit critical section and hold
	// the gate across backup / pending_release.json / rename so a job dispatched
	// while the candidate was downloading can neither be overwritten nor start
	// concurrently with the swap. Refusal defers with zero on-disk mutations.
	commitFinish := func(bool) {}
	if m.cfg.CommitGuard != nil {
		finish, active := m.cfg.CommitGuard()
		if finish == nil {
			deferOutcome, _ := m.DeferRelease(notice, active)
			return deferOutcome, fmt.Errorf("%w: %d active job(s) running", ErrReleaseDeferred, active)
		}
		commitFinish = finish
	}
	committed := false
	defer func() { commitFinish(committed) }()

	// Atomically back up the known-good binary before switching.
	backupPath := filepath.Join(binDir, filepath.Base(m.cfg.BinaryPath)+".prev")
	prevSHA, err := copyFileAtomic(m.cfg.BinaryPath, backupPath, 0o755)
	if err != nil {
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "backup_failed: "+err.Error()),
		}, err
	}

	pending := &PendingReleaseState{
		ReleaseID:           strings.TrimSpace(notice.GetReleaseId()),
		HostID:              m.cfg.HostID,
		Component:           ComponentAgent,
		PreviousVersion:     m.cfg.CurrentVersion,
		TargetVersion:       targetVer,
		PreviousBackupPath:  backupPath,
		PreviousSHA256:      prevSHA,
		TargetBinaryPath:    m.cfg.BinaryPath,
		TargetSHA256:        wantSHA,
		HealthWindowSeconds: clampHealthWindow(notice.GetHealthWindowSeconds()),
		SwitchedAtUnixMs:    m.cfg.Clock().UnixMilli(),
	}
	if err := m.store.SavePendingRelease(pending); err != nil {
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "save_pending_failed: "+err.Error()),
		}, err
	}

	// Atomic binary swap.
	if err := os.Rename(stagePath, m.cfg.BinaryPath); err != nil {
		_ = m.store.ClearPendingRelease()
		return ApplyOutcome{
			Result: baseResult(false, m.cfg.CurrentVersion, "atomic_rename_failed: "+err.Error()),
		}, err
	}
	_ = syncDir(binDir)
	cleanupStage = false
	committed = true

	if m.cfg.OnRestart != nil {
		m.cfg.OnRestart()
	}
	return ApplyOutcome{
		Switched:        true,
		RestartRequired: true,
	}, nil
}

// DeferRelease reports a release notice deferred because active jobs are still
// running. It performs zero filesystem or state-store mutations: the live
// binary, backup, and pending_release.json are left untouched and no restart is
// requested. Invalid notices still fail closed with the regular rejection result.
func (m *Manager) DeferRelease(notice *agentv2.AgentReleaseNotice, activeJobs uint32) (ApplyOutcome, error) {
	nowMs := m.cfg.Clock().UnixMilli()
	if _, err := ValidateNotice(notice); err != nil {
		return ApplyOutcome{
			Result: m.releaseResult(notice, nowMs, false, m.cfg.CurrentVersion, "rejected: "+err.Error()),
		}, err
	}
	detail := fmt.Sprintf("deferred: %d active job(s) running; release not applied and restart not requested", activeJobs)
	return ApplyOutcome{
		Result: m.releaseResult(notice, nowMs, false, m.cfg.CurrentVersion, detail),
	}, nil
}

func (m *Manager) releaseResult(notice *agentv2.AgentReleaseNotice, nowMs int64, rolledBack bool, curVer, detail string) *agentv2.AgentReleaseResult {
	var rid, comp string
	if notice != nil {
		rid = strings.TrimSpace(notice.GetReleaseId())
		comp = strings.TrimSpace(notice.GetComponent())
	}
	return &agentv2.AgentReleaseResult{
		ReleaseId:        rid,
		HostId:           m.cfg.HostID,
		Component:        comp,
		PreviousVersion:  m.cfg.CurrentVersion,
		CurrentVersion:   curVer,
		RolledBack:       rolledBack,
		Detail:           detail,
		ReportedAtUnixMs: nowMs,
	}
}

// ReconcilePendingOnStartup runs inside a freshly started stp-agent binary (e.g.
// under systemd without --supervise). If a PendingReleaseState exists:
//   - Runs healthFn within pending.HealthWindowSeconds (default 30s).
//   - On success: clears pending_release.json and saves a promoted AgentReleaseResult.
//   - On failure/timeout: atomically rolls back PreviousBackupPath -> TargetBinaryPath,
//     saves a RolledBack=true AgentReleaseResult, clears pending_release.json, and
//     returns ErrRolledBack so the caller exits non-zero and systemd restarts the
//     restored known-good binary.
func (m *Manager) ReconcilePendingOnStartup(
	ctx context.Context,
	windowOverride time.Duration,
	healthFn func(ctx context.Context) error,
) (*agentv2.AgentReleaseResult, error) {
	m.mu.Lock()
	defer m.mu.Unlock()

	pending, err := m.store.LoadPendingRelease()
	if err != nil {
		return nil, fmt.Errorf("%w: %w", ErrPendingReleaseState, err)
	}
	if pending == nil {
		return nil, nil
	}

	window := time.Duration(clampHealthWindow(pending.HealthWindowSeconds)) * time.Second
	if windowOverride > 0 {
		window = windowOverride
	}
	hcCtx, cancel := context.WithTimeout(ctx, window)
	defer cancel()

	var hcErr error
	curHost := strings.TrimSpace(m.cfg.HostID)
	wantHost := strings.TrimSpace(pending.HostID)
	curVer := strings.TrimSpace(m.cfg.CurrentVersion)
	wantVer := strings.TrimSpace(pending.TargetVersion)
	switch {
	case wantHost == "" || curHost == "" || curHost != wantHost:
		hcErr = fmt.Errorf("running host_id %q does not match pending host_id %q", curHost, wantHost)
	case wantVer == "" || curVer == "" || curVer != wantVer:
		hcErr = fmt.Errorf("running version %q does not match pending target %q", curVer, wantVer)
	case healthFn == nil:
		hcErr = errors.New("updater: nil health verification callback")
	default:
		hcErr = healthFn(hcCtx)
	}

	if hcErr == nil {
		res := m.buildResultRecord(pending, false, pending.TargetVersion, "promoted")
		if err := m.store.SavePendingResult(res); err != nil {
			return nil, err
		}
		if err := m.store.ClearPendingRelease(); err != nil {
			return nil, err
		}
		return recordToProto(res), nil
	}

	rbRes, rbErr := m.rollbackLocked(pending, "startup_health_failed: "+hcErr.Error())
	if rbErr != nil {
		return nil, fmt.Errorf("updater: rollback failed after health error (%v): %w", hcErr, rbErr)
	}
	return rbRes, fmt.Errorf("%w: %v", ErrRolledBack, hcErr)
}

func (m *Manager) rollbackLocked(pending *PendingReleaseState, reason string) (*agentv2.AgentReleaseResult, error) {
	if err := restoreBackupAtomic(pending); err != nil {
		return nil, err
	}
	rec := m.buildResultRecord(pending, true, pending.PreviousVersion, reason)
	if err := m.store.SavePendingResult(rec); err != nil {
		return nil, err
	}
	if err := m.store.ClearPendingRelease(); err != nil {
		return nil, err
	}
	return recordToProto(rec), nil
}

func restoreBackupAtomic(pending *PendingReleaseState) error {
	if pending == nil {
		return errors.New("updater: nil pending state for rollback")
	}
	info, err := os.Lstat(pending.PreviousBackupPath)
	if err != nil {
		return fmt.Errorf("updater: backup binary missing at %q: %w", pending.PreviousBackupPath, err)
	}
	if info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
		return fmt.Errorf("updater: backup binary %q is not a regular file", pending.PreviousBackupPath)
	}
	wantPrevSHA, err := objstore.ValidateSHA256(pending.PreviousSHA256)
	if err != nil {
		return fmt.Errorf("updater: missing or invalid backup previous_sha256: %w", err)
	}
	gotSHA, err := sha256File(pending.PreviousBackupPath)
	if err != nil {
		return fmt.Errorf("updater: hash backup binary: %w", err)
	}
	if gotSHA != wantPrevSHA {
		return fmt.Errorf("updater: backup binary sha mismatch got=%s want=%s", gotSHA, wantPrevSHA)
	}
	if _, err := copyFileAtomic(pending.PreviousBackupPath, pending.TargetBinaryPath, 0o755); err != nil {
		return fmt.Errorf("updater: restore backup binary: %w", err)
	}
	return nil
}

func (m *Manager) buildResultRecord(pending *PendingReleaseState, rolledBack bool, currentVersion, detail string) *PendingResultRecord {
	return &PendingResultRecord{
		ReleaseID:       pending.ReleaseID,
		HostID:          pending.HostID,
		Component:       pending.Component,
		PreviousVersion: pending.PreviousVersion,
		CurrentVersion:  currentVersion,
		RolledBack:      rolledBack,
		Detail:          detail,
		ReportedAtMs:    m.cfg.Clock().UnixMilli(),
	}
}

// FlushPendingResult publishes any persisted PendingResultRecord to JetStream
// STP_EVENTS and clears pending_result.json only after broker confirmation.
func (m *Manager) FlushPendingResult(ctx context.Context, pub ReleasePublisher) (bool, error) {
	if pub == nil {
		return false, errors.New("updater: nil ReleasePublisher")
	}
	m.mu.Lock()
	defer m.mu.Unlock()

	rec, err := m.store.LoadPendingResult()
	if err != nil || rec == nil {
		return false, err
	}
	if err := PublishReleaseResult(ctx, pub, recordToProto(rec)); err != nil {
		return false, err
	}
	if err := m.store.ClearPendingResult(); err != nil {
		return true, err
	}
	return true, nil
}

// PublishReleaseResult publishes an AgentReleaseResult Envelope onto STP_EVENTS.
func PublishReleaseResult(ctx context.Context, pub ReleasePublisher, res *agentv2.AgentReleaseResult) error {
	if pub == nil || res == nil {
		return errors.New("updater: publisher and result are required")
	}
	nowMs := res.GetReportedAtUnixMs()
	if nowMs <= 0 {
		nowMs = time.Now().UnixMilli()
		res.ReportedAtUnixMs = nowMs
	}
	env := &agentv2.Envelope{
		SchemaVersion:   2,
		TraceId:         fmt.Sprintf("release:%s:%s", res.GetHostId(), res.GetReleaseId()),
		EmittedAtUnixMs: nowMs,
		Payload: &agentv2.Envelope_AgentReleaseResult{
			AgentReleaseResult: res,
		},
	}
	subject := natsclient.HostReleaseEventSubject(res.GetHostId())
	msgID := fmt.Sprintf("release:%s:%s:%t:%d", res.GetHostId(), res.GetReleaseId(), res.GetRolledBack(), nowMs)
	_, err := pub.PublishEventEnvelope(ctx, subject, msgID, env)
	return err
}

func recordToProto(rec *PendingResultRecord) *agentv2.AgentReleaseResult {
	if rec == nil {
		return nil
	}
	return &agentv2.AgentReleaseResult{
		ReleaseId:        rec.ReleaseID,
		HostId:           rec.HostID,
		Component:        rec.Component,
		PreviousVersion:  rec.PreviousVersion,
		CurrentVersion:   rec.CurrentVersion,
		RolledBack:       rec.RolledBack,
		Detail:           rec.Detail,
		ReportedAtUnixMs: rec.ReportedAtMs,
	}
}
