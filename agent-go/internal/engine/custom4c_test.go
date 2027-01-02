package engine

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/objstore"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats.go/jetstream"
	"google.golang.org/protobuf/proto"
)

var (
	_newManagerExactSignature func(ManagerConfig, StepExecutor, EventSink, CompletionOutbox, LogCollectorFactory, SettledLookup) (*Manager, error) = NewManager
	_natsClientEventSink      EventSink                                                                                                            = (*natsclient.Client)(nil)
	_natsClientCustom4CSink   Custom4CProgressSink                                                                                                 = (*natsclient.Client)(nil)
	_objClientUploader        CustomArtifactUploader                                                                                               = (*objstore.Client)(nil)
)

func TestCustom4CZeroSignatureBreak(t *testing.T) {
	sinkType := reflect.TypeOf((*EventSink)(nil)).Elem()
	if sinkType.NumMethod() != 2 {
		t.Fatalf("EventSink method count changed: got %d, want 2", sinkType.NumMethod())
	}
	names := []string{sinkType.Method(0).Name, sinkType.Method(1).Name}
	sort.Strings(names)
	if !reflect.DeepEqual(names, []string{"PublishEventEnvelope", "PutJobProgress"}) {
		t.Fatalf("EventSink method set changed: %v", names)
	}
}

type custom4CRecordingSink struct {
	mu        sync.Mutex
	progress  []*agentv2.StageProgressEvent
	kvJob     map[int64]*agentv2.StageProgressEvent
	envelopes []*agentv2.Envelope
	putHook   func(ev *agentv2.StageProgressEvent)
	putNotify chan struct{}
}

func newCustom4CRecordingSink() *custom4CRecordingSink {
	return &custom4CRecordingSink{kvJob: make(map[int64]*agentv2.StageProgressEvent)}
}

func (s *custom4CRecordingSink) PutJobProgress(ctx context.Context, ev *agentv2.StageProgressEvent) (uint64, error) {
	if s.putHook != nil {
		s.putHook(ev)
	}
	if err := ctx.Err(); err != nil {
		return 0, err
	}
	cp := proto.Clone(ev).(*agentv2.StageProgressEvent)
	s.mu.Lock()
	s.progress = append(s.progress, cp)
	s.kvJob[cp.GetJobId()] = proto.Clone(cp).(*agentv2.StageProgressEvent)
	n := len(s.progress)
	s.mu.Unlock()
	if s.putNotify != nil {
		select {
		case s.putNotify <- struct{}{}:
		default:
		}
	}
	return uint64(n), nil
}

func (s *custom4CRecordingSink) PublishEventEnvelope(_ context.Context, _ string, _ string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	s.mu.Lock()
	s.envelopes = append(s.envelopes, proto.Clone(env).(*agentv2.Envelope))
	s.mu.Unlock()
	return &jetstream.PubAck{Stream: "STP_EVENTS", Sequence: 1}, nil
}

func (s *custom4CRecordingSink) jobKVSnapshot(jobID int64) *agentv2.StageProgressEvent {
	s.mu.Lock()
	defer s.mu.Unlock()
	ev := s.kvJob[jobID]
	if ev == nil {
		return nil
	}
	return proto.Clone(ev).(*agentv2.StageProgressEvent)
}

func (s *custom4CRecordingSink) assertNo4CInJobProgress(t *testing.T) {
	t.Helper()
	s.mu.Lock()
	defer s.mu.Unlock()
	for i, ev := range s.progress {
		if ev.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
			t.Fatalf("PutJobProgress[%d] polluted KV job.<id> with 4C stage: %+v", i, ev)
		}
	}
}

type custom4CKVWrite struct {
	jobID    int64
	payload  []byte
	revision uint64
}

type custom4CKVRecorder struct {
	mu     sync.Mutex
	seq    uint64
	writes []custom4CKVWrite
	latest map[int64][]byte
	err    error
	notify chan int64
}

func (r *custom4CKVRecorder) PutJobCustom4C(_ context.Context, jobID int64, payload []byte) (uint64, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.err != nil {
		return 0, r.err
	}
	r.seq++
	cp := append([]byte(nil), payload...)
	r.writes = append(r.writes, custom4CKVWrite{jobID: jobID, payload: cp, revision: r.seq})
	if r.latest == nil {
		r.latest = make(map[int64][]byte)
	}
	r.latest[jobID] = cp
	if r.notify != nil {
		select {
		case r.notify <- jobID:
		default:
		}
	}
	return r.seq, nil
}

func (r *custom4CKVRecorder) count(jobID int64) int {
	r.mu.Lock()
	defer r.mu.Unlock()
	n := 0
	for _, w := range r.writes {
		if jobID == 0 || w.jobID == jobID {
			n++
		}
	}
	return n
}

func (r *custom4CKVRecorder) assertMonotonicSummaries(t *testing.T, jobID int64) {
	t.Helper()
	r.mu.Lock()
	defer r.mu.Unlock()
	var lastRev uint64
	var lastTicks, lastUpOK uint64
	first := true
	for _, w := range r.writes {
		if w.jobID != jobID {
			continue
		}
		if len(w.payload) == 0 || len(w.payload) > maxCustom4CSummaryBytes {
			t.Fatalf("job4c payload size out of (0,16KiB]: %d", len(w.payload))
		}
		if !utf8.Valid(w.payload) || !json.Valid(w.payload) {
			t.Fatal("job4c payload invalid UTF-8/JSON")
		}
		if w.revision <= lastRev {
			t.Fatalf("KV revisions not monotonic: %d after %d", w.revision, lastRev)
		}
		lastRev = w.revision
		var s Custom4CJobSummary
		if err := json.Unmarshal(w.payload, &s); err != nil {
			t.Fatalf("unmarshal job4c payload: %v", err)
		}
		if !first && s.Ticks < lastTicks {
			t.Fatalf("job4c ticks regressed in KV write order: %d < %d", s.Ticks, lastTicks)
		}
		if !first && s.UploadOK < lastUpOK {
			t.Fatalf("job4c upload_ok regressed in KV write order: %d < %d", s.UploadOK, lastUpOK)
		}
		lastTicks = s.Ticks
		lastUpOK = s.UploadOK
		first = false
	}
}

type custom4CFakeUploader struct {
	mu    sync.Mutex
	calls []objstore.UploadMetadata
	paths []string
	fn    func(ctx context.Context, callIdx int, localPath string, meta objstore.UploadMetadata) (objstore.UploadRawResult, error)
}

func (u *custom4CFakeUploader) UploadFileRaw(ctx context.Context, localPath string, meta objstore.UploadMetadata) (objstore.UploadRawResult, error) {
	u.mu.Lock()
	idx := len(u.calls)
	u.calls = append(u.calls, meta)
	u.paths = append(u.paths, localPath)
	u.mu.Unlock()
	if u.fn != nil {
		return u.fn(ctx, idx, localPath, meta)
	}
	return objstore.UploadRawResult{Completion: objstore.CompleteUploadResponse{Verified: true, ObjectKey: meta.ObjectKey}}, nil
}

func (u *custom4CFakeUploader) callCount() int {
	u.mu.Lock()
	defer u.mu.Unlock()
	return len(u.calls)
}

func (u *custom4CFakeUploader) objectKeys() []string {
	u.mu.Lock()
	defer u.mu.Unlock()
	keys := make([]string, len(u.calls))
	for i, c := range u.calls {
		keys[i] = c.ObjectKey
	}
	return keys
}

func custom4CStepSpec(stepID, action string, intervalSec uint32) *agentv2.StageStepSpec {
	return &agentv2.StageStepSpec{
		StepId:          stepID,
		Stage:           agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM,
		ActionKind:      agentv2.ActionKind_ACTION_KIND_SCRIPT,
		ActionName:      action,
		ActionVersion:   "1.0.0",
		IntervalSeconds: intervalSec,
		NonFatal:        true,
	}
}

func custom4CDispatch(jobID int64, serial string, planRunID int64, steps ...*agentv2.StageStepSpec) *agentv2.StageDispatchCommand {
	return &agentv2.StageDispatchCommand{
		CommandId:                fmt.Sprintf("cmd-u1-%d", jobID),
		PlanRunId:                planRunID,
		RootPlanRunId:            777,
		JobId:                    jobID,
		HostId:                   "host-u1",
		DeviceSerial:             serial,
		ExecutionEpoch:           1,
		LeaseFencingToken:        100 + uint64(jobID),
		SpecialtyKey:             "powercycle",
		EffectiveDurationSeconds: 60,
		Steps:                    steps,
	}
}

func mustRecv[T any](t *testing.T, ch <-chan T, timeout time.Duration, what string) T {
	t.Helper()
	select {
	case v, ok := <-ch:
		if !ok {
			t.Fatalf("channel closed while waiting for %s", what)
		}
		return v
	case <-time.After(timeout):
		var zero T
		t.Fatalf("timed out (%v) waiting for %s", timeout, what)
		return zero
	}
}

func mustWaitChan(t *testing.T, ch <-chan struct{}, timeout time.Duration, what string) {
	t.Helper()
	select {
	case <-ch:
	case <-time.After(timeout):
		t.Fatalf("timed out (%v) waiting for %s", timeout, what)
	}
}

func cleanupManager(m *Manager) {
	if m == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	_ = m.Shutdown(ctx)
}

func parseCompletionCustom4C(t *testing.T, rep *agentv2.JobCompletionReport) (map[string]json.RawMessage, Custom4CJobSummary) {
	t.Helper()
	var top map[string]json.RawMessage
	if err := json.Unmarshal([]byte(rep.GetMetricsJson()), &top); err != nil {
		t.Fatalf("metrics_json invalid: %v (%s)", err, rep.GetMetricsJson())
	}
	raw4C, ok := top["custom_4c"]
	if !ok {
		t.Fatalf("metrics_json missing custom_4c key: %s", rep.GetMetricsJson())
	}
	var summary Custom4CJobSummary
	if err := json.Unmarshal(raw4C, &summary); err != nil {
		t.Fatalf("metrics_json.custom_4c invalid: %v", err)
	}
	return top, summary
}

func TestCustom4CSafeStepKeyAndResolveDir(t *testing.T) {
	re := regexp.MustCompile("^[A-Za-z0-9_-]{1,32}_[0-9a-f]{8}$")
	inputs := []string{
		"s4c-freeze", "",
		"../../etc/passwd", "/abs/path",
		strings.Repeat("a", 80) + "-variant1", strings.Repeat("a", 80) + "-variant2",
		"自愈/步 骤 #1",
	}
	seen := map[string]string{}
	for _, in := range inputs {
		k := SafeCustom4CStepKey(in)
		if !re.MatchString(k) {
			t.Fatalf("SafeCustom4CStepKey(%q) = %q, invalid format", in, k)
		}
		if k != SafeCustom4CStepKey(in) {
			t.Fatalf("SafeCustom4CStepKey not deterministic for %q", in)
		}
		if prev, dup := seen[k]; dup && prev != in {
			t.Fatalf("SafeCustom4CStepKey collision between %q and %q: %s", prev, in, k)
		}
		seen[k] = in
	}

	root := t.TempDir()
	d1, err := ResolveCustom4CDir(root, 10, 2, "../evil step")
	if err != nil {
		t.Fatal(err)
	}
	wantDir := filepath.Join(root, "job-10-epoch-2", "custom_artifacts", SafeCustom4CStepKey("../evil step"))
	if d1 != wantDir {
		t.Fatalf("ResolveCustom4CDir = %q, want %q", d1, wantDir)
	}
	if st, err := os.Stat(d1); err != nil || st.Mode().Perm() != 0o700 {
		t.Fatalf("dir perm = %v err=%v, want 0700", st, err)
	}
}

func TestCustom4CSharedVectorFieldAlignment(t *testing.T) {
	vectorJSON := `{"job_id":101,"execution_epoch":1,"updated_at_unix_ms":1767225600000,"ticks":3,"errors":0,"upload_ok":2,"upload_errors":0,"steps":{"s4c-freeze":{"step_key":"s4c-freeze_4cc7f758","action_name":"custom_freeze_recovery","action_version":"1.0.0","ticks":3,"errors":0,"last_outcome":"SUCCEEDED","last_message":"ok","last_tick_unix_ms":1767225600000,"last_metrics":{"recovery_count":1}}},"events":[{"ts_unix_ms":1767225590000,"step_id":"s4c-freeze","event":"systemui_restarted","detail":"1760->4032"}]}`
	decAny := func(b []byte) any {
		dec := json.NewDecoder(bytes.NewReader(b))
		dec.UseNumber()
		var v any
		if err := dec.Decode(&v); err != nil {
			t.Fatalf("decode vector: %v", err)
		}
		return v
	}
	var summary Custom4CJobSummary
	if err := json.Unmarshal([]byte(vectorJSON), &summary); err != nil {
		t.Fatalf("vector unmarshal into Custom4CJobSummary: %v", err)
	}
	if SafeCustom4CStepKey("s4c-freeze") != "s4c-freeze_4cc7f758" ||
		summary.Steps["s4c-freeze"].StepKey != SafeCustom4CStepKey("s4c-freeze") {
		t.Fatalf("shared vector step_key must equal SafeCustom4CStepKey output: got %s func=%s",
			summary.Steps["s4c-freeze"].StepKey, SafeCustom4CStepKey("s4c-freeze"))
	}
	gotBytes, err := marshalCustom4CSummaryBounded(summary)
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(decAny(gotBytes), decAny([]byte(vectorJSON))) {
		t.Fatalf("shared vector field mismatch:\ngot=%s\nwant=%s", string(gotBytes), vectorJSON)
	}

	spec := custom4CStepSpec("s4c-freeze", "script:custom_freeze_recovery", 60)
	st := newCustom4CJobState([]*agentv2.StageStepSpec{spec})
	if err := st.acquire(context.Background()); err != nil {
		t.Fatal(err)
	}
	st.recordTick(spec, StepResult{ExitCode: 0, Message: "ok", MetricsJSON: "{\"recovery_count\":1}"}, nil, false, 1767225600000)
	st.recordTick(spec, StepResult{ExitCode: 0, Message: "ok", MetricsJSON: "{\"recovery_count\":1}"}, nil, false, 1767225600001)
	st.recordTick(spec, StepResult{ExitCode: 0, Message: "ok", MetricsJSON: "{\"recovery_count\":1}"}, nil, false, 1767225600002)
	st.uploadOK = 2
	ss := st.snapshotLocked(101, 1, 1767225600000)
	st.release()
	if ss.Steps["s4c-freeze"].StepKey != SafeCustom4CStepKey("s4c-freeze") ||
		ss.Steps["s4c-freeze"].ActionName != "custom_freeze_recovery" ||
		ss.Ticks != 3 || ss.UploadOK != 2 || ss.Steps["s4c-freeze"].LastOutcome != "SUCCEEDED" ||
		ss.Steps["s4c-freeze"].LastMetrics["recovery_count"].(json.Number).String() != "1" {
		t.Fatalf("live snapshot field mismatch: %+v", ss)
	}
}

func TestCustom4CSummary16KiBTrimmingKeepsValidJSONAndUTF8(t *testing.T) {
	baseSummary := func() Custom4CJobSummary {
		return Custom4CJobSummary{
			JobID: 101, ExecutionEpoch: 2, UpdatedAtUnixMs: 1767225600000,
			Ticks: 7, Errors: 3, UploadOK: 5, UploadErrors: 2,
			Steps: map[string]Custom4CStepSummary{}, Events: []Custom4CEvent{},
		}
	}

	t.Run("many_events_capped_at_20", func(t *testing.T) {
		s := baseSummary()
		for i := 0; i < 40; i++ {
			s.Events = append(s.Events, Custom4CEvent{
				TSUnixMs: int64(1767225600000 + i), StepID: "s4c-a",
				Event: "systemui_restarted", Detail: fmt.Sprintf("evt-%d:%s", i, strings.Repeat("x", 900)),
			})
		}
		out, err := marshalCustom4CSummaryBounded(s)
		if err != nil {
			t.Fatal(err)
		}
		assertBoundedValidJSON(t, out)
		var got Custom4CJobSummary
		if err := json.Unmarshal(out, &got); err != nil {
			t.Fatal(err)
		}
		if len(got.Events) == 0 || len(got.Events) > 20 {
			t.Fatalf("events length after trim = %d, want 1..20", len(got.Events))
		}
		if len(s.Events) != 40 {
			t.Fatalf("pure marshaler mutated caller events slice: %d", len(s.Events))
		}
	})

	t.Run("huge_last_metrics_trimmed_but_steps_preserved", func(t *testing.T) {
		s := baseSummary()
		for i := 0; i < 8; i++ {
			sid := fmt.Sprintf("step-%d", i)
			lm := map[string]any{}
			for j := 0; j < 40; j++ {
				lm[fmt.Sprintf("metric_%d_%d", i, j)] = strings.Repeat("测", 300)
			}
			s.Steps[sid] = Custom4CStepSummary{
				StepKey: SafeCustom4CStepKey(sid), ActionName: "custom_memleak_monitor", ActionVersion: "1.0.0",
				Ticks: 4, LastOutcome: "SUCCEEDED", LastMessage: "ok", LastMetrics: lm,
			}
		}
		out, err := marshalCustom4CSummaryBounded(s)
		if err != nil {
			t.Fatal(err)
		}
		assertBoundedValidJSON(t, out)
		var got Custom4CJobSummary
		if err := json.Unmarshal(out, &got); err != nil {
			t.Fatal(err)
		}
		if len(got.Steps) != 8 {
			t.Fatalf("steps map must be preserved during last_metrics trim, got %d steps", len(got.Steps))
		}
	})

	t.Run("huge_multibyte_messages_and_pathological_step_ids", func(t *testing.T) {
		s := baseSummary()
		for i := 0; i < 8; i++ {
			sid := strings.Repeat("步", 2000) + fmt.Sprintf("-%d", i)
			s.Steps[sid] = Custom4CStepSummary{
				StepKey: SafeCustom4CStepKey(sid), ActionName: "custom", ActionVersion: "1.0.0",
				Ticks: 1, LastOutcome: "FAILED", LastMessage: strings.Repeat("自愈消息🚀", 4000), LastMetrics: map[string]any{},
			}
		}
		out, err := marshalCustom4CSummaryBounded(s)
		if err != nil {
			t.Fatal(err)
		}
		assertBoundedValidJSON(t, out)
		var m map[string]json.RawMessage
		if err := json.Unmarshal(out, &m); err != nil {
			t.Fatal(err)
		}
		for _, key := range []string{"job_id", "execution_epoch", "updated_at_unix_ms", "ticks", "errors", "upload_ok", "upload_errors", "steps", "events"} {
			if _, ok := m[key]; !ok {
				t.Fatalf("minimal fallback must retain contract key %q", key)
			}
		}
	})
}

func TestCustom4CSummaryNeverMarshalsNullCollections(t *testing.T) {
	base := func(events []Custom4CEvent, steps map[string]Custom4CStepSummary) Custom4CJobSummary {
		return Custom4CJobSummary{
			JobID: 17, ExecutionEpoch: 1, UpdatedAtUnixMs: 1767341191000,
			Ticks: 5, Errors: 0, UploadOK: 16, UploadErrors: 0,
			Steps: steps, Events: events,
		}
	}
	stepWithNilMetrics := func() map[string]Custom4CStepSummary {
		return map[string]Custom4CStepSummary{
			"s4c-layer": {
				StepKey: SafeCustom4CStepKey("s4c-layer"), ActionName: "custom_layer_leak_monitor",
				ActionVersion: "1.0.0", Ticks: 5, Errors: 0, LastOutcome: "SUCCEEDED",
				LastMessage: "ok", LastTickUnixMs: 1767341191000, LastMetrics: nil,
			},
		}
	}

	assertNoNullCollections := func(t *testing.T, out []byte) {
		t.Helper()
		assertBoundedValidJSON(t, out)
		text := string(out)
		for _, forbidden := range []string{`"events":null`, `"steps":null`, `"last_metrics":null`} {
			if strings.Contains(text, forbidden) {
				t.Fatalf("summary JSON contains forbidden %s: %s", forbidden, text)
			}
		}
		if !strings.Contains(text, `"events":[]`) {
			t.Fatalf("summary JSON must contain \"events\":[]: %s", text)
		}
	}

	t.Run("non_nil_empty_events_slice", func(t *testing.T) {
		out, err := marshalCustom4CSummaryBounded(base([]Custom4CEvent{}, stepWithNilMetrics()))
		if err != nil {
			t.Fatal(err)
		}
		assertNoNullCollections(t, out)
		if !strings.Contains(string(out), `"last_metrics":{}`) {
			t.Fatalf("nil last_metrics must marshal as {}: %s", string(out))
		}
	})

	t.Run("nil_events_and_nil_steps", func(t *testing.T) {
		out, err := marshalCustom4CSummaryBounded(base(nil, nil))
		if err != nil {
			t.Fatal(err)
		}
		assertNoNullCollections(t, out)
		if !strings.Contains(string(out), `"steps":{}`) {
			t.Fatalf("nil steps must marshal as {}: %s", string(out))
		}
	})

	t.Run("over_budget_trimmed_to_zero_events", func(t *testing.T) {
		steps := map[string]Custom4CStepSummary{}
		for i := 0; i < 6; i++ {
			sid := fmt.Sprintf("s4c-huge-%d", i)
			lm := map[string]any{}
			for j := 0; j < 15; j++ {
				lm[fmt.Sprintf("k_%d_%d", i, j)] = strings.Repeat("m", 200)
			}
			steps[sid] = Custom4CStepSummary{
				StepKey: SafeCustom4CStepKey(sid), ActionName: "custom_layer_leak_monitor",
				ActionVersion: "1.0.0", Ticks: 5, LastOutcome: "SUCCEEDED",
				LastMessage: strings.Repeat("x", 100), LastTickUnixMs: 1767341191000, LastMetrics: lm,
			}
		}
		events := make([]Custom4CEvent, 0, 25)
		for i := 0; i < 25; i++ {
			events = append(events, Custom4CEvent{
				TSUnixMs: int64(1767341191000 + i), StepID: "s4c-huge-0",
				Event: "layer_alert", Detail: strings.Repeat("e", 250),
			})
		}
		out, err := marshalCustom4CSummaryBounded(base(events, steps))
		if err != nil {
			t.Fatal(err)
		}
		assertNoNullCollections(t, out)
		var got Custom4CJobSummary
		if err := json.Unmarshal(out, &got); err != nil {
			t.Fatal(err)
		}
		if got.Events == nil || len(got.Events) != 0 {
			t.Fatalf("expected trimmed events to be empty non-nil slice, got %#v", got.Events)
		}
	})
}

func assertBoundedValidJSON(t *testing.T, out []byte) {
	t.Helper()
	if len(out) == 0 || len(out) > 16*1024 {
		t.Fatalf("summary size = %d bytes, must be 1..16384", len(out))
	}
	if !utf8.Valid(out) {
		t.Fatal("summary is not valid UTF-8")
	}
	if !json.Valid(out) {
		t.Fatal("summary is not valid JSON")
	}
}

func waitMultiCustom4CReports(t *testing.T, ob *memOutbox, jobIDs []int64, timeout time.Duration) map[int64]*agentv2.JobCompletionReport {
	t.Helper()
	want := make(map[int64]bool, len(jobIDs))
	out := make(map[int64]*agentv2.JobCompletionReport, len(jobIDs))
	for _, id := range jobIDs {
		want[id] = true
	}
	timer := time.NewTimer(timeout)
	defer timer.Stop()
	for len(out) < len(jobIDs) {
		select {
		case r := <-ob.ch:
			if want[r.GetJobId()] {
				out[r.GetJobId()] = r
			}
		case <-timer.C:
			t.Fatalf("timed out waiting for reports of %v (got %d/%d)", jobIDs, len(out), len(jobIDs))
		}
	}
	return out
}

func waitCustom4CReport(t *testing.T, ob *memOutbox, jobID int64, timeout time.Duration) *agentv2.JobCompletionReport {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for {
		rem := time.Until(deadline)
		if rem <= 0 {
			t.Fatalf("timed out waiting for completion report for job %d", jobID)
		}
		select {
		case r := <-ob.ch:
			if r.GetJobId() == jobID {
				return r
			}
		case <-time.After(rem):
			t.Fatalf("timed out waiting for completion report for job %d", jobID)
		}
	}
}

func TestCustom4CWatermarkAdvancementRestartAndIPC(t *testing.T) {
	jobLogsRoot := t.TempDir()
	jobID := int64(301)
	planRunID := int64(88)
	epoch := uint64(1)
	stepID := "s4c-mem"
	spec := custom4CStepSpec(stepID, "custom_memleak_monitor", 60)
	info := JobInfo{JobID: jobID, PlanRunID: planRunID, RootPlanRunID: 777, HostID: "host-u1", LeaseFencingToken: 99, ExecutionEpoch: epoch}

	var failMode atomic.Int32
	uploader := &custom4CFakeUploader{}
	uploader.fn = func(_ context.Context, _ int, _ string, meta objstore.UploadMetadata) (objstore.UploadRawResult, error) {
		switch failMode.Load() {
		case 1:
			return objstore.UploadRawResult{}, errors.New("injected s3 failure")
		case 2:
			return objstore.UploadRawResult{Completion: objstore.CompleteUploadResponse{Verified: false, ObjectKey: meta.ObjectKey}}, nil
		default:
			return objstore.UploadRawResult{Completion: objstore.CompleteUploadResponse{Verified: true, ObjectKey: meta.ObjectKey}}, nil
		}
	}
	mgr, err := NewManager(ManagerConfig{
		HostID: "host-u1", JobLogsRoot: jobLogsRoot,
		CustomArtifactUploader: uploader, Custom4CProgressSink: &custom4CKVRecorder{},
	}, &funcExecutor{fn: func(context.Context, StepContext) (StepResult, error) { return StepResult{ExitCode: 0}, nil }},
		newCustom4CRecordingSink(), newMemOutbox(), nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer cleanupManager(mgr)

	dir, err := ResolveCustom4CDir(jobLogsRoot, jobID, epoch, stepID)
	if err != nil {
		t.Fatal(err)
	}
	fPath := filepath.Join(dir, "meminfo.txt")
	if err := os.WriteFile(fPath, []byte("abc"), 0o600); err != nil {
		t.Fatal(err)
	}
	baseTime := time.Unix(1767225600, 0)
	setMtime := func(tm time.Time) {
		if err := os.Chtimes(fPath, tm, tm); err != nil {
			t.Fatal(err)
		}
	}
	setMtime(baseTime)

	st := newCustom4CJobState([]*agentv2.StageStepSpec{spec})
	ctx := context.Background()
	syncOnce := func() (uint64, uint64) {
		if err := st.acquire(ctx); err != nil {
			t.Fatal(err)
		}
		defer st.release()
		ok, e, _ := mgr.syncCustom4CStep(ctx, jobLogsRoot, info, epoch, stepID, st, 0)
		return ok, e
	}

	if ok, e := syncOnce(); ok != 1 || e != 0 {
		t.Fatalf("sync1 = (%d,%d), want (1,0)", ok, e)
	}
	if uploader.callCount() != 1 {
		t.Fatalf("sync1 uploader calls = %d, want 1", uploader.callCount())
	}
	wantKey := "custom-artifacts/88/jobs/301/steps/" + SafeCustom4CStepKey(stepID) + "/meminfo.txt"
	if got := uploader.objectKeys()[0]; got != wantKey {
		t.Fatalf("object key = %q, want %q (must use PlanRunID=88 not RootPlanRunID=777)", got, wantKey)
	}

	if ok, e := syncOnce(); ok != 0 || e != 0 || uploader.callCount() != 1 {
		t.Fatalf("unchanged sync must skip upload: ok=%d e=%d calls=%d", ok, e, uploader.callCount())
	}

	setMtime(baseTime.Add(2 * time.Second))
	if ok, e := syncOnce(); ok != 1 || e != 0 || uploader.callCount() != 2 {
		t.Fatalf("mtime_ns change must trigger re-upload: ok=%d e=%d calls=%d", ok, e, uploader.callCount())
	}

	setMtime(baseTime.Add(4 * time.Second))
	failMode.Store(1)
	if ok, e := syncOnce(); ok != 0 || e != 1 || uploader.callCount() != 3 {
		t.Fatalf("failed sync must not advance watermark: ok=%d e=%d calls=%d", ok, e, uploader.callCount())
	}
	failMode.Store(0)
	if ok, e := syncOnce(); ok != 1 || e != 0 || uploader.callCount() != 4 {
		t.Fatalf("retry after failure must upload pending version: ok=%d e=%d calls=%d", ok, e, uploader.callCount())
	}

	setMtime(baseTime.Add(6 * time.Second))
	failMode.Store(2)
	if ok, e := syncOnce(); ok != 0 || e != 1 {
		t.Fatalf("Verified=false must count as upload error: ok=%d e=%d", ok, e)
	}
	failMode.Store(0)
	if ok, e := syncOnce(); ok != 1 || e != 0 {
		t.Fatalf("Verified=false watermark must retry on next sync: ok=%d e=%d", ok, e)
	}

	st2 := newCustom4CJobState([]*agentv2.StageStepSpec{spec})
	if err := st2.acquire(ctx); err != nil {
		t.Fatal(err)
	}
	callsBefore := uploader.callCount()
	okR, errR, _ := mgr.syncCustom4CStep(ctx, jobLogsRoot, info, epoch, stepID, st2, 0)
	st2.release()
	if okR != 1 || errR != 0 || uploader.callCount() != callsBefore+1 {
		t.Fatalf("restart must re-upload from zeroed watermarks: ok=%d err=%d", okR, errR)
	}
	keys := uploader.objectKeys()
	if keys[len(keys)-1] != wantKey {
		t.Fatalf("restart upload key = %q, want same idempotent key %q", keys[len(keys)-1], wantKey)
	}

	stEmpty := newCustom4CJobState([]*agentv2.StageStepSpec{custom4CStepSpec("s4c-empty", "custom", 60)})
	if err := stEmpty.acquire(ctx); err != nil {
		t.Fatal(err)
	}
	okE, errE, _ := mgr.syncCustom4CStep(ctx, jobLogsRoot, info, epoch, "s4c-empty", stEmpty, 0)
	stEmpty.release()
	if okE != 0 || errE != 0 {
		t.Fatalf("missing artifact dir must be 0-file silent success: ok=%d err=%d", okE, errE)
	}

	logDir := custom4CJobLogDir(jobLogsRoot, jobID, epoch)
	if err := os.MkdirAll(logDir, 0o700); err != nil {
		t.Fatal(err)
	}
	ipcPath := filepath.Join(logDir, "custom_4c_events.jsonl")
	var lines []string
	for i := 0; i < 22; i++ {
		b, _ := json.Marshal(map[string]any{"ts_unix_ms": 1767225600000 + i, "step_id": stepID, "event": "systemui_restarted", "detail": fmt.Sprintf("pid_%d", i)})
		lines = append(lines, string(b))
	}
	fullPartialEv, _ := json.Marshal(map[string]any{"ts_unix_ms": 1767225699999, "step_id": stepID, "event": "systemui_restarted", "detail": "partial_22"})
	fullStr := string(fullPartialEv)
	cutAt := len(fullStr) - 8
	partialPrefix := fullStr[:cutAt]
	content := strings.Join(lines, "\n") + "\n" + partialPrefix
	if err := os.WriteFile(ipcPath, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	stEv := newCustom4CJobState([]*agentv2.StageStepSpec{spec})
	if err := stEv.acquire(ctx); err != nil {
		t.Fatal(err)
	}
	mgr.collectCustom4CEventsLocked(jobLogsRoot, info, epoch, stEv)
	if len(stEv.events) != 20 {
		t.Fatalf("IPC events after 22 lines must cap at 20, got %d", len(stEv.events))
	}
	for _, ev := range stEv.events {
		if strings.Contains(ev.Detail, "partial") {
			t.Fatalf("incomplete trailing line was consumed: %+v", ev)
		}
	}
	remainder := fullStr[cutAt:] + "\n"
	if err := os.WriteFile(ipcPath, []byte(content+remainder), 0o600); err != nil {
		t.Fatal(err)
	}
	mgr.collectCustom4CEventsLocked(jobLogsRoot, info, epoch, stEv)
	if len(stEv.events) != 20 || stEv.events[len(stEv.events)-1].Detail != "partial_22" {
		t.Fatalf("completed trailing line not picked up: len=%d last=%+v", len(stEv.events), stEv.events[len(stEv.events)-1])
	}
	rotB, _ := json.Marshal(map[string]any{"ts_unix_ms": 1767225700001, "step_id": stepID, "event": "aee_checked", "detail": "clean"})
	if err := os.WriteFile(ipcPath, append(rotB, byte(10)), 0o600); err != nil {
		t.Fatal(err)
	}
	mgr.collectCustom4CEventsLocked(jobLogsRoot, info, epoch, stEv)
	lastEv := stEv.events[len(stEv.events)-1]
	if lastEv.Event != "aee_checked" || lastEv.Detail != "clean" {
		t.Fatalf("rotated IPC file not read from start: %+v", lastEv)
	}
	stEv.release()

	if err := st.acquire(ctx); err != nil {
		t.Fatal(err)
	}
	_, _, _ = mgr.syncCustom4CStep(ctx, jobLogsRoot, info, epoch, stepID, st, 0)
	st.release()
	for _, k := range uploader.objectKeys() {
		if strings.Contains(k, "custom_4c_events.jsonl") || strings.Contains(k, ".tmp") {
			t.Fatalf("IPC or .tmp file must never be uploaded: %s", k)
		}
	}
}

func TestCustom4BExplicitScriptStillWritesProgress(t *testing.T) {
	sink := newCustom4CRecordingSink()
	ob := newMemOutbox()
	var c4b atomic.Int32
	c4bThird := make(chan struct{})
	var c4bOnce sync.Once
	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		if sctx.Stage == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL {
			n := c4b.Add(1)
			if n >= 3 {
				c4bOnce.Do(func() { close(c4bThird) })
			}
			return StepResult{ExitCode: 0, Message: "4b ok"}, nil
		}
		return StepResult{ExitCode: 1, Message: "4c fail"}, nil
	}}
	mgr, err := NewManager(ManagerConfig{
		HostID: "host-u1", DefaultCustomInterval: 10 * time.Millisecond,
	}, exec, sink, ob, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer cleanupManager(mgr)

	step4B := &agentv2.StageStepSpec{StepId: "s4b-explicit", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "custom_log_helper"}
	if err := mgr.Dispatch(custom4CDispatch(401, "SER-U1-4B", 88, step4B, custom4CStepSpec("s4c-sibling", "custom_c", 1))); err != nil {
		t.Fatal(err)
	}
	mustWaitChan(t, c4bThird, 3*time.Second, "3rd 4B script tick")
	if err := mgr.HandleAbort(&agentv2.AbortCommand{JobId: 401, DeviceSerial: "SER-U1-4B", ExecutionEpoch: 1, LeaseFencingToken: 100 + 401, Force: false, Reason: "done"}); err != nil {
		t.Fatal(err)
	}
	rep := waitCustom4CReport(t, ob, 401, 5*time.Second)
	mgr.Wait()
	if rep.GetTeardownStatus() != "clean" {
		t.Fatalf("teardown_status = %q, want clean", rep.GetTeardownStatus())
	}
	sink.assertNo4CInJobProgress(t)
	sink.mu.Lock()
	saw4BProgress := false
	for _, ev := range sink.progress {
		if ev.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL && ev.GetStepId() == "s4b-explicit" {
			saw4BProgress = true
		}
	}
	sink.mu.Unlock()
	if !saw4BProgress {
		t.Fatal("4B explicit script progress must still be written to job.<id> (4B must not be changed)")
	}
}

// ── #3939 Deterministic, replayable concurrency interleaving tests ──
// Monotone basis: monotonically increasing per-job script/put sequence numbers
// and monotonically non-decreasing summary counters in KV write order. Every
// schedule uses explicit channel barriers (never wall-clock sleeps) and >=2 failure
// injection points.

func TestCustom4CInterleave4CTickAnd5BDrain(t *testing.T) {
	t.Run("schedule_a_inflight_tick_upload_cancel_then_5b_partial_fail_and_unverified", func(t *testing.T) {
		for replay := 0; replay < 3; replay++ {
			replay := replay
			t.Run(fmt.Sprintf("replay_%d", replay), func(t *testing.T) {
				jobLogsRoot := t.TempDir()
				const jobID int64 = 601
				const planRunID int64 = 4242
				const stepID = "s4c-drain"
				step := custom4CStepSpec(stepID, "custom_freeze_recovery", 60)

				var seq atomic.Uint64
				var activeScripts atomic.Int32
				var lastScriptEndSeq atomic.Uint64
				var inDrain atomic.Bool
				var scriptSeq atomic.Uint64
				tickUploadStarted := make(chan struct{})
				var tickOnce sync.Once

				exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
					activeScripts.Add(1)
					defer func() {
						activeScripts.Add(-1)
						lastScriptEndSeq.Store(seq.Add(1))
					}()
					scriptSeq.Add(1)
					dir, err := ResolveCustom4CDir(jobLogsRoot, sctx.JobID, sctx.ExecutionEpoch, stepID)
					if err != nil {
						return StepResult{ExitCode: -1}, err
					}
					if err := os.MkdirAll(filepath.Join(dir, "sub"), 0o700); err != nil {
						return StepResult{ExitCode: -1}, err
					}
					for name, body := range map[string]string{
						"a.txt":                       "alpha-body",
						filepath.Join("sub", "b.txt"): "bravo-body",
						"z_unverified.txt":            "zeta-body",
						"half.hprof.tmp":              "partial",
						".hidden.txt":                 "hidden",
					} {
						if err := os.WriteFile(filepath.Join(dir, name), []byte(body), 0o600); err != nil {
							return StepResult{ExitCode: -1}, err
						}
					}
					_ = os.Symlink(filepath.Join(dir, "a.txt"), filepath.Join(dir, "link.txt"))
					return StepResult{ExitCode: 0, Message: "ok", MetricsJSON: "{\"recovery_count\":1}"}, nil
				}}

				var mu sync.Mutex
				drainPutSeqs := []uint64{}
				uploader := &custom4CFakeUploader{}
				uploader.fn = func(ctx context.Context, _ int, localPath string, meta objstore.UploadMetadata) (objstore.UploadRawResult, error) {
					mySeq := seq.Add(1)
					if inDrain.Load() {
						if activeScripts.Load() != 0 {
							t.Errorf("5B upload overlapped with running script: activeScripts=%d", activeScripts.Load())
						}
						mu.Lock()
						drainPutSeqs = append(drainPutSeqs, mySeq)
						mu.Unlock()
						switch {
						case strings.HasSuffix(meta.ObjectKey, "/a.txt"):
							return objstore.UploadRawResult{}, errors.New("injected s3 503 in 5B drain")
						case strings.HasSuffix(meta.ObjectKey, "/sub/b.txt"):
							return objstore.UploadRawResult{Completion: objstore.CompleteUploadResponse{Verified: true, ObjectKey: meta.ObjectKey}}, nil
						case strings.HasSuffix(meta.ObjectKey, "/z_unverified.txt"):
							return objstore.UploadRawResult{Completion: objstore.CompleteUploadResponse{Verified: false, ObjectKey: meta.ObjectKey}}, nil
						}
						return objstore.UploadRawResult{}, fmt.Errorf("unexpected file uploaded in drain: %s", localPath)
					}
					// Per-tick sync phase: first file (sorted a.txt) starts upload and blocks until loop cancellation.
					if !strings.HasSuffix(meta.ObjectKey, "/a.txt") {
						t.Errorf("tick sync attempted %s after cancelled first upload; must stop tick sync on cancellation", meta.ObjectKey)
					}
					tickOnce.Do(func() { close(tickUploadStarted) })
					<-ctx.Done()
					return objstore.UploadRawResult{}, ctx.Err()
				}

				kvRec := &custom4CKVRecorder{}
				ob := newMemOutbox()
				sink := newCustom4CRecordingSink()
				mgr, err := NewManager(ManagerConfig{
					HostID: "host-u1", JobLogsRoot: jobLogsRoot,
					CustomArtifactUploader: uploader, Custom4CProgressSink: kvRec,
					Custom4CUploadTimeout: 10 * time.Second,
				}, exec, sink, ob, nil, nil)
				if err != nil {
					t.Fatal(err)
				}
				defer cleanupManager(mgr)
				mgr.custom4CHook = func(phase string, _ int64, _ string) {
					if phase == "drain_started" {
						inDrain.Store(true)
					}
				}

				if err := mgr.Dispatch(custom4CDispatch(jobID, "SER-U1-601", planRunID, step)); err != nil {
					t.Fatal(err)
				}
				mustWaitChan(t, tickUploadStarted, 3*time.Second, "in-flight tick upload start")
				if uploader.callCount() != 1 {
					t.Fatalf("expected only first sorted file uploading before abort, calls=%d", uploader.callCount())
				}
				// Barrier release: abort loop while upload in-flight -> loopWG exits -> 5B drain runs.
				if err := mgr.HandleAbort(&agentv2.AbortCommand{JobId: jobID, DeviceSerial: "SER-U1-601", ExecutionEpoch: 1, LeaseFencingToken: 100 + uint64(jobID), Force: false, Reason: "interleave_replay"}); err != nil {
					t.Fatal(err)
				}
				rep := waitCustom4CReport(t, ob, jobID, 5*time.Second)
				mgr.Wait()

				// #3939 monotone ordering: every 5B PUT started strictly after last script exit.
				endSeq := lastScriptEndSeq.Load()
				mu.Lock()
				if len(drainPutSeqs) != 3 {
					t.Errorf("expected 3 drain PUT attempts (a.txt, sub/b.txt, z_unverified.txt), got %d", len(drainPutSeqs))
				}
				for _, ps := range drainPutSeqs {
					if ps <= endSeq {
						t.Errorf("5B PUT seq %d not after last script end seq %d (loopWG.Wait barrier broken)", ps, endSeq)
					}
				}
				mu.Unlock()

				// Six zero-pollution checks on completion report.
				if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED || rep.GetTerminationReason() != "abort:interleave_replay" {
					t.Fatalf("4C/upload altered terminal status: status=%v reason=%q", rep.GetTerminalStatus(), rep.GetTerminationReason())
				}
				if rep.GetTeardownStatus() != "clean" || !rep.GetLogStreamComplete() || len(rep.GetDisarmResults()) != 0 {
					t.Fatalf("zero-pollution violated: teardown=%s logComplete=%v disarms=%d", rep.GetTeardownStatus(), rep.GetLogStreamComplete(), len(rep.GetDisarmResults()))
				}
				sink.assertNo4CInJobProgress(t)
				if kvEv := sink.jobKVSnapshot(jobID); kvEv != nil && kvEv.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
					t.Fatalf("KV job.<id> holds 4C progress: %+v", kvEv)
				}

				top, summary := parseCompletionCustom4C(t, rep)
				var compatTicks, compatErrors uint64
				_ = json.Unmarshal(top["custom_4c_ticks"], &compatTicks)
				_ = json.Unmarshal(top["custom_4c_errors"], &compatErrors)
				if summary.Ticks != 1 || summary.Errors != 0 || compatTicks != summary.Ticks || compatErrors != summary.Errors {
					t.Fatalf("tick counters mismatch: summary.Ticks=%d Errors=%d compat=(%d,%d)", summary.Ticks, summary.Errors, compatTicks, compatErrors)
				}
				if summary.UploadOK != 1 || summary.UploadErrors != 2 {
					t.Fatalf("expected upload_ok=1 (sub/b.txt) and upload_errors=2 (a.txt 503 + z Verified=false), got ok=%d err=%d", summary.UploadOK, summary.UploadErrors)
				}
				if summary.Steps[stepID].StepKey != SafeCustom4CStepKey(stepID) || summary.Steps[stepID].LastOutcome != "SUCCEEDED" {
					t.Fatalf("unexpected step summary: %+v", summary.Steps[stepID])
				}

				// Exact key-level accounting and filtering.
				wantPrefix := "custom-artifacts/4242/jobs/601/steps/" + SafeCustom4CStepKey(stepID) + "/"
				countsByRel := map[string]int{}
				for _, k := range uploader.objectKeys() {
					if !strings.HasPrefix(k, wantPrefix) {
						t.Fatalf("object key %q must start with %q (PlanRunID not RootPlanRunID)", k, wantPrefix)
					}
					countsByRel[strings.TrimPrefix(k, wantPrefix)]++
				}
				if countsByRel["a.txt"] != 2 || countsByRel["sub/b.txt"] != 1 || countsByRel["z_unverified.txt"] != 1 || len(countsByRel) != 3 {
					t.Fatalf("unexpected per-file upload attempts: %v", countsByRel)
				}
				kvRec.assertMonotonicSummaries(t, jobID)
				if kvRec.count(jobID) < 1 {
					t.Fatal("expected job4c KV writes")
				}
			})
		}
	})

	t.Run("schedule_b_tick_verified_false_then_5b_drain_retries_and_succeeds", func(t *testing.T) {
		for replay := 0; replay < 2; replay++ {
			jobLogsRoot := t.TempDir()
			const jobID int64 = 602
			const stepID = "s4c-unverified"
			var inDrain atomic.Bool
			exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
				dir, err := ResolveCustom4CDir(jobLogsRoot, sctx.JobID, sctx.ExecutionEpoch, stepID)
				if err != nil {
					return StepResult{ExitCode: -1}, err
				}
				if err := os.WriteFile(filepath.Join(dir, "snap.txt"), []byte("snapshot-data"), 0o600); err != nil {
					return StepResult{ExitCode: -1}, err
				}
				// Failure injection #1: script non-zero exit.
				return StepResult{ExitCode: 7, Message: "snapshot partial failure"}, nil
			}}
			uploader := &custom4CFakeUploader{}
			uploader.fn = func(_ context.Context, _ int, _ string, meta objstore.UploadMetadata) (objstore.UploadRawResult, error) {
				if inDrain.Load() {
					return objstore.UploadRawResult{Completion: objstore.CompleteUploadResponse{Verified: true, ObjectKey: meta.ObjectKey}}, nil
				}
				// Failure injection #2: CompleteUpload verified=false without HTTP error.
				return objstore.UploadRawResult{Completion: objstore.CompleteUploadResponse{Verified: false, ObjectKey: meta.ObjectKey}}, nil
			}
			kvRec := &custom4CKVRecorder{notify: make(chan int64, 16)}
			ob := newMemOutbox()
			mgr, err := NewManager(ManagerConfig{
				HostID: "host-u1", JobLogsRoot: jobLogsRoot, DefaultCustomInterval: 200 * time.Millisecond,
				CustomArtifactUploader: uploader, Custom4CProgressSink: kvRec,
			}, exec, newCustom4CRecordingSink(), ob, nil, nil)
			if err != nil {
				t.Fatal(err)
			}
			mgr.custom4CHook = func(phase string, _ int64, _ string) {
				if phase == "drain_started" {
					inDrain.Store(true)
				}
			}
			if err := mgr.Dispatch(custom4CDispatch(jobID, fmt.Sprintf("SER-U1-B%d", replay), 4243, custom4CStepSpec(stepID, "custom_layer_leak_monitor", 60))); err != nil {
				t.Fatal(err)
			}
			// Wait until tick-1 summary (including failed upload_errors=1) is persisted to job4c KV before aborting.
			mustRecv(t, kvRec.notify, 3*time.Second, "first tick job4c KV publish")
			if err := mgr.HandleAbort(&agentv2.AbortCommand{JobId: jobID, DeviceSerial: fmt.Sprintf("SER-U1-B%d", replay), ExecutionEpoch: 1, LeaseFencingToken: 100 + uint64(jobID), Force: false, Reason: "drain_retry"}); err != nil {
				t.Fatal(err)
			}
			rep := waitCustom4CReport(t, ob, jobID, 5*time.Second)
			cleanupManager(mgr)
			_, summary := parseCompletionCustom4C(t, rep)
			if summary.Ticks != 1 || summary.Errors != 1 || summary.Steps[stepID].LastOutcome != "FAILED" {
				t.Fatalf("expected tick failure recorded in summary: %+v", summary)
			}
			if summary.UploadOK != 1 || summary.UploadErrors != 1 {
				t.Fatalf("5B drain must re-upload unverified file successfully: upload_ok=%d upload_errors=%d", summary.UploadOK, summary.UploadErrors)
			}
			if uploader.callCount() != 2 {
				t.Fatalf("expected 2 upload attempts (tick verified=false + drain verified=true), got %d", uploader.callCount())
			}
			if rep.GetTeardownStatus() != "clean" || !rep.GetLogStreamComplete() {
				t.Fatalf("pollution: teardown=%s logComplete=%v", rep.GetTeardownStatus(), rep.GetLogStreamComplete())
			}
			kvRec.assertMonotonicSummaries(t, jobID)
		}
	})

	t.Run("skip5B_force_abort_never_drains_and_leaves_disarm_debt_untouched", func(t *testing.T) {
		jobLogsRoot := t.TempDir()
		const jobID int64 = 603
		const stepID = "s4c-force"
		var inDrain atomic.Bool
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			dir, _ := ResolveCustom4CDir(jobLogsRoot, sctx.JobID, sctx.ExecutionEpoch, stepID)
			_ = os.WriteFile(filepath.Join(dir, "pending.txt"), []byte("left-behind"), 0o600)
			return StepResult{ExitCode: 1, Message: "4c failed"}, nil
		}}
		uploader := &custom4CFakeUploader{}
		uploader.fn = func(_ context.Context, _ int, _ string, _ objstore.UploadMetadata) (objstore.UploadRawResult, error) {
			if inDrain.Load() {
				t.Error("uploader called during skip5B drain")
				return objstore.UploadRawResult{Completion: objstore.CompleteUploadResponse{Verified: true}}, nil
			}
			return objstore.UploadRawResult{}, errors.New("tick s3 error")
		}
		kvRec := &custom4CKVRecorder{notify: make(chan int64, 16)}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{
			HostID: "host-u1", JobLogsRoot: jobLogsRoot,
			CustomArtifactUploader: uploader, Custom4CProgressSink: kvRec,
		}, exec, newCustom4CRecordingSink(), ob, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer cleanupManager(mgr)
		mgr.custom4CHook = func(phase string, _ int64, _ string) {
			if phase == "drain_started" {
				inDrain.Store(true)
			}
		}
		if err := mgr.Dispatch(custom4CDispatch(jobID, "SER-U1-603", 4244, custom4CStepSpec(stepID, "custom_x", 60))); err != nil {
			t.Fatal(err)
		}
		// Wait until tick-1 summary (including upload_errors=1) is persisted to job4c KV before force-aborting;
		// signalling inside uploader.fn races ctx cancellation ahead of st.uploadErr++ in syncCustom4CStep.
		mustRecv(t, kvRec.notify, 3*time.Second, "first tick job4c KV publish")
		if err := mgr.HandleAbort(&agentv2.AbortCommand{JobId: jobID, DeviceSerial: "SER-U1-603", ExecutionEpoch: 1, LeaseFencingToken: 100 + uint64(jobID), Force: true, SkipDisarm: false, Reason: "force_stop"}); err != nil {
			t.Fatal(err)
		}
		rep := waitCustom4CReport(t, ob, jobID, 5*time.Second)
		mgr.Wait()
		if inDrain.Load() {
			t.Fatal("skip5B=true must skip 4C drain entirely")
		}
		if uploader.callCount() != 1 {
			t.Fatalf("only tick upload attempt allowed under skip5B, got %d calls", uploader.callCount())
		}
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED || rep.GetTeardownStatus() != "clean" {
			t.Fatalf("unexpected force-abort status: %v teardown=%s", rep.GetTerminalStatus(), rep.GetTeardownStatus())
		}
		_, summary := parseCompletionCustom4C(t, rep)
		if summary.UploadOK != 0 || summary.UploadErrors != 1 || summary.Errors != 1 {
			t.Fatalf("unexpected summary under skip5B: %+v", summary)
		}
	})

	t.Run("drain_deadline_bounded_and_defaults_are_90s_and_klane_2", func(t *testing.T) {
		m0, err := NewManager(ManagerConfig{HostID: "host-u1"}, &funcExecutor{fn: func(context.Context, StepContext) (StepResult, error) { return StepResult{}, nil }}, newCustom4CRecordingSink(), newMemOutbox(), nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		if m0.cfg.Custom4CDrainTimeout != 90*time.Second || DefaultCustom4CDrainTimeout != 90*time.Second || m0.custom4Lanes.Limit() != 2 || m0.custom4Lanes.Limit() != DefaultCustom4CKLaneLimit {
			t.Fatalf("default drain/k-lane mismatch: drain=%v kLane=%d", m0.cfg.Custom4CDrainTimeout, m0.custom4Lanes.Limit())
		}
		cleanupManager(m0)

		jobLogsRoot := t.TempDir()
		const jobID int64 = 604
		const stepID = "s4c-slow-drain"
		var inDrain atomic.Bool
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			dir, _ := ResolveCustom4CDir(jobLogsRoot, sctx.JobID, sctx.ExecutionEpoch, stepID)
			_ = os.WriteFile(filepath.Join(dir, "big.hprof"), bytes.Repeat([]byte("h"), 2048), 0o600)
			return StepResult{ExitCode: 0}, nil
		}}
		uploader := &custom4CFakeUploader{}
		uploader.fn = func(ctx context.Context, _ int, _ string, _ objstore.UploadMetadata) (objstore.UploadRawResult, error) {
			if !inDrain.Load() {
				return objstore.UploadRawResult{}, errors.New("tick upload offline")
			}
			// Hang ignoring nothing: respect ctx deadline (drain budget must bound this).
			<-ctx.Done()
			return objstore.UploadRawResult{}, ctx.Err()
		}
		kvRec := &custom4CKVRecorder{notify: make(chan int64, 16)}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{
			HostID: "host-u1", JobLogsRoot: jobLogsRoot,
			CustomArtifactUploader: uploader, Custom4CProgressSink: kvRec,
			Custom4CDrainTimeout: 60 * time.Millisecond, Custom4CUploadTimeout: 30 * time.Second,
		}, exec, newCustom4CRecordingSink(), ob, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer cleanupManager(mgr)
		mgr.custom4CHook = func(phase string, _ int64, _ string) {
			if phase == "drain_started" {
				inDrain.Store(true)
			}
		}
		if err := mgr.Dispatch(custom4CDispatch(jobID, "SER-U1-604", 4245, custom4CStepSpec(stepID, "custom_y", 60))); err != nil {
			t.Fatal(err)
		}
		mustRecv(t, kvRec.notify, 3*time.Second, "first tick job4c KV publish")
		if err := mgr.HandleAbort(&agentv2.AbortCommand{JobId: jobID, DeviceSerial: "SER-U1-604", ExecutionEpoch: 1, LeaseFencingToken: 100 + uint64(jobID), Force: false, Reason: "drain_timeout_test"}); err != nil {
			t.Fatal(err)
		}
		startWait := time.Now()
		rep := waitCustom4CReport(t, ob, jobID, 5*time.Second)
		mgr.Wait()
		if elapsed := time.Since(startWait); elapsed > 3*time.Second {
			t.Fatalf("drain deadline failed to bound hanging upload: elapsed=%v", elapsed)
		}
		// Per-file PUT deadline capped by drain budget (not 30s per-file timeout).
		if rep.GetTeardownStatus() != "clean" || !rep.GetLogStreamComplete() {
			t.Fatalf("drain timeout polluted 5B completion: teardown=%s logComplete=%v", rep.GetTeardownStatus(), rep.GetLogStreamComplete())
		}
	})
}

func TestCustom4CInterleaveJobLockAndHostSemaphore(t *testing.T) {
	t.Run("cap1_slow_upload_releases_host_slot_job_lock_serializes_steps", func(t *testing.T) {
		for replay := 0; replay < 2; replay++ {
			jobLogsRoot := t.TempDir()
			const jobA int64 = 1001
			const jobB int64 = 2002
			stepA1 := custom4CStepSpec("s-a1", "custom_a1", 60)
			stepA2 := custom4CStepSpec("s-a2", "custom_a2", 60)
			stepB := custom4CStepSpec("s-b1", "custom_b1", 60)

			beforeLockArrived := make(chan string, 8)
			gateBeforeLock := make(chan struct{})
			j1SlowUploadStarted := make(chan struct{})
			releaseJ1SlowUpload := make(chan struct{})
			j2ScriptEntered := make(chan struct{})
			releaseJ2Script := make(chan struct{})
			j1SecondScriptEntered := make(chan struct{})
			var slowClaimed atomic.Bool
			var j2Once, secondAOnce sync.Once

			var scriptsEnteredJ1 atomic.Int32
			var activeScriptsJ1, maxScriptsJ1 atomic.Int32
			var activeScriptsGlobal, maxScriptsGlobal atomic.Int32
			bumpMax := func(m *atomic.Int32, v int32) {
				for {
					cur := m.Load()
					if v <= cur || m.CompareAndSwap(cur, v) {
						return
					}
				}
			}

			exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
				g := activeScriptsGlobal.Add(1)
				bumpMax(&maxScriptsGlobal, g)
				defer activeScriptsGlobal.Add(-1)

				if sctx.JobID == jobA {
					a1 := activeScriptsJ1.Add(1)
					bumpMax(&maxScriptsJ1, a1)
					defer activeScriptsJ1.Add(-1)
					n := scriptsEnteredJ1.Add(1)
					if n >= 2 {
						secondAOnce.Do(func() { close(j1SecondScriptEntered) })
					}
					dir, err := ResolveCustom4CDir(jobLogsRoot, sctx.JobID, sctx.ExecutionEpoch, sctx.Step.GetStepId())
					if err != nil {
						return StepResult{ExitCode: -1}, err
					}
					if err := os.WriteFile(filepath.Join(dir, "out.txt"), []byte("jobA-artifact"), 0o600); err != nil {
						return StepResult{ExitCode: -1}, err
					}
					return StepResult{ExitCode: 0, Message: "ok"}, nil
				}
				if sctx.JobID == jobB {
					j2Once.Do(func() { close(j2ScriptEntered) })
					select {
					case <-releaseJ2Script:
					case <-ctx.Done():
						return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
					}
					return StepResult{ExitCode: 0, Message: "jobB ok"}, nil
				}
				return StepResult{ExitCode: 0}, nil
			}}

			uploader := &custom4CFakeUploader{}
			var mgrRef *Manager
			uploader.fn = func(ctx context.Context, _ int, _ string, meta objstore.UploadMetadata) (objstore.UploadRawResult, error) {
				if mgrRef != nil && mgrRef.custom4Lanes.InUse() != 0 {
					t.Errorf("host 4C lane held during S3 upload: inUse=%d", mgrRef.custom4Lanes.InUse())
				}
				if meta.JobID != nil && *meta.JobID == jobA && slowClaimed.CompareAndSwap(false, true) {
					close(j1SlowUploadStarted)
					select {
					case <-releaseJ1SlowUpload:
					case <-ctx.Done():
						return objstore.UploadRawResult{}, ctx.Err()
					}
				}
				return objstore.UploadRawResult{Completion: objstore.CompleteUploadResponse{Verified: true, ObjectKey: meta.ObjectKey}}, nil
			}

			kvRec := &custom4CKVRecorder{notify: make(chan int64, 64)}
			ob := newMemOutbox()
			sink := newCustom4CRecordingSink()
			mgr, err := NewManager(ManagerConfig{
				HostID: "host-u1", JobLogsRoot: jobLogsRoot,
				Custom4CKLaneLimit: 1, DefaultCustomInterval: 30 * time.Millisecond,
				CustomArtifactUploader: uploader, Custom4CProgressSink: kvRec,
			}, exec, sink, ob, nil, nil)
			if err != nil {
				t.Fatal(err)
			}
			mgrRef = mgr
			defer cleanupManager(mgr)
			mgr.custom4CHook = func(phase string, jobID int64, stepID string) {
				if phase == "before_job_lock" && jobID == jobA {
					select {
					case beforeLockArrived <- stepID:
					default:
					}
					select {
					case <-gateBeforeLock:
					case <-time.After(5 * time.Second):
					}
				}
			}

			if err := mgr.Dispatch(custom4CDispatch(jobA, "SER-U1-1001", 88, stepA1, stepA2)); err != nil {
				t.Fatal(err)
			}
			mustRecv(t, beforeLockArrived, 3*time.Second, "first J1 step at job lock")
			mustRecv(t, beforeLockArrived, 3*time.Second, "second J1 step at job lock")
			close(gateBeforeLock)

			// J1 step 1 finishes script and enters slow S3 upload holding job lock.
			mustWaitChan(t, j1SlowUploadStarted, 3*time.Second, "J1 slow upload in-flight")
			// While slow upload is still blocked (gate NOT released), start J2 on another device.
			if err := mgr.Dispatch(custom4CDispatch(jobB, "SER-U1-2002", 88, stepB)); err != nil {
				t.Fatal(err)
			}
			mustWaitChan(t, j2ScriptEntered, 3*time.Second, "J2 script must acquire free host lane during J1 slow upload")
			// J2 is running a script now and must hold the single host lane (=1).
			if got := mgr.custom4Lanes.InUse(); got != 1 {
				t.Fatalf("host lane in use during J2 script = %d, want 1", got)
			}
			// And J1 second step MUST still be excluded from script by J1 job lock.
			if got := scriptsEnteredJ1.Load(); got != 1 {
				t.Fatalf("job lock violated: J1 scripts entered while first step still uploading = %d, want 1", got)
			}
			close(releaseJ2Script)
			close(releaseJ1SlowUpload)

			mustWaitChan(t, j1SecondScriptEntered, 3*time.Second, "J1 second step after slow upload released job lock")
			// Collect >=2 job4c KV writes for jobA to verify single-writer monotonic summaries.
			gotKVs := 0
			deadline := time.Now().Add(3 * time.Second)
			for gotKVs < 2 {
				rem := time.Until(deadline)
				if rem <= 0 {
					t.Fatalf("timed out waiting for jobA KV summaries, got %d", gotKVs)
				}
				select {
				case jid := <-kvRec.notify:
					if jid == jobA {
						gotKVs++
					}
				case <-time.After(rem):
					t.Fatal("timed out waiting for jobA KV notify")
				}
			}

			for _, jb := range [2]int64{jobA, jobB} {
				if err := mgr.HandleAbort(&agentv2.AbortCommand{JobId: jb, ExecutionEpoch: 1, LeaseFencingToken: 100 + uint64(jb), Force: false, Reason: "done"}); err != nil {
					t.Fatal(err)
				}
			}
			reps := waitMultiCustom4CReports(t, ob, []int64{jobA, jobB}, 5*time.Second)
			repA, repB := reps[jobA], reps[jobB]
			mgr.Wait()

			if maxScriptsJ1.Load() != 1 {
				t.Fatalf("same-job scripts overlapped: maxScriptsJ1=%d, want 1", maxScriptsJ1.Load())
			}
			if maxScriptsGlobal.Load() != 1 {
				t.Fatalf("host K-Lane limit=1 exceeded: maxScriptsGlobal=%d", maxScriptsGlobal.Load())
			}
			for _, r := range []*agentv2.JobCompletionReport{repA, repB} {
				if r.GetTeardownStatus() != "clean" || !r.GetLogStreamComplete() {
					t.Fatalf("unexpected completion for job %d: teardown=%s logComplete=%v", r.GetJobId(), r.GetTeardownStatus(), r.GetLogStreamComplete())
				}
				_, summary := parseCompletionCustom4C(t, r)
				if summary.JobID != r.GetJobId() {
					t.Fatalf("cross-job summary contamination: got JobID=%d on report %d", summary.JobID, r.GetJobId())
				}
			}
			_, sumA := parseCompletionCustom4C(t, repA)
			if len(sumA.Steps) != 2 || sumA.Steps["s-a1"].StepKey != SafeCustom4CStepKey("s-a1") {
				t.Fatalf("jobA must track both 4C steps: %+v", sumA.Steps)
			}
			sink.assertNo4CInJobProgress(t)
			kvRec.assertMonotonicSummaries(t, jobA)
			kvRec.assertMonotonicSummaries(t, jobB)
		}
	})

	t.Run("cap2_host_limit_never_exceeds_two_scripts", func(t *testing.T) {
		jobLogsRoot := t.TempDir()
		var activeGlobal, maxGlobal atomic.Int32
		acquiredLockCount := make(chan int64, 8)
		enteredScripts := make(chan int64, 8)
		releaseScripts := make(chan struct{})
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			cur := activeGlobal.Add(1)
			for {
				m := maxGlobal.Load()
				if cur <= m || maxGlobal.CompareAndSwap(m, cur) {
					break
				}
			}
			defer activeGlobal.Add(-1)
			enteredScripts <- sctx.JobID
			select {
			case <-releaseScripts:
				return StepResult{ExitCode: 0}, nil
			case <-ctx.Done():
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			}
		}}
		mgr, err := NewManager(ManagerConfig{
			HostID: "host-u1", JobLogsRoot: jobLogsRoot, Custom4CKLaneLimit: 2,
		}, exec, newCustom4CRecordingSink(), newMemOutbox(), nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer cleanupManager(mgr)
		mgr.custom4CHook = func(phase string, jobID int64, _ string) {
			if phase == "acquired_job_lock" {
				acquiredLockCount <- jobID
			}
		}
		var jobs []int64
		for i := int64(1); i <= 3; i++ {
			jid := 3000 + i
			jobs = append(jobs, jid)
			if err := mgr.Dispatch(custom4CDispatch(jid, fmt.Sprintf("SER-CAP2-%d", i), 88, custom4CStepSpec("s4c", "custom_cap", 60))); err != nil {
				t.Fatal(err)
			}
		}
		for i := 0; i < 3; i++ {
			mustRecv(t, acquiredLockCount, 3*time.Second, "job lock acquired for all 3 jobs")
		}
		mustRecv(t, enteredScripts, 3*time.Second, "first script under cap=2")
		mustRecv(t, enteredScripts, 3*time.Second, "second script under cap=2")
		// Negative non-occurrence probe for forbidden 3rd concurrent script while both lanes occupied.
		select {
		case jid := <-enteredScripts:
			t.Fatalf("3rd script %d entered concurrently despite Custom4CKLaneLimit=2", jid)
		case <-time.After(80 * time.Millisecond):
		}
		close(releaseScripts)
		// Liveness: 3rd script was genuinely queued on host lane and must now run to completion.
		mustRecv(t, enteredScripts, 3*time.Second, "queued third script eventually runs after release")
		for _, jid := range jobs {
			if err := mgr.HandleAbort(&agentv2.AbortCommand{JobId: jid, ExecutionEpoch: 1, LeaseFencingToken: 100 + uint64(jid), Force: true, Reason: "cap2_done"}); err != nil {
				t.Fatal(err)
			}
		}
		mgr.Wait()
		if maxGlobal.Load() != 2 {
			t.Fatalf("host lane cap=2 peak concurrent scripts = %d, want 2", maxGlobal.Load())
		}
	})
}

func TestCustom4CInterleave4CProgressAndKeepalive(t *testing.T) {
	ctx := context.Background()
	type schedCase struct {
		name       string
		concurrent bool
		timeout    bool
		kvAuditErr bool
	}
	schedules := []schedCase{
		{name: "4c_failed_then_keepalive"},
		{name: "keepalive_inflight_then_4c_failed", concurrent: true},
		{name: "4c_timeout_then_keepalive", timeout: true},
		{name: "keepalive_inflight_then_4c_timeout_and_kv_error", concurrent: true, timeout: true, kvAuditErr: true},
	}
	for _, sc := range schedules {
		for replay := 0; replay < 3; replay++ {
			t.Run(fmt.Sprintf("%s/replay_%d", sc.name, replay), func(t *testing.T) {
				const jobID int64 = 700
				info := JobInfo{JobID: jobID, PlanRunID: 99, HostID: "host-u1", DeviceSerial: "SER-U1-700", ExecutionEpoch: 1, LeaseFencingToken: 77}
				handle := &activeJobHandle{jobID: jobID, deviceSerial: info.DeviceSerial, executionEpoch: 1, leaseFencingToken: info.LeaseFencingToken, curEpoch: 1}
				step4C := custom4CStepSpec("s4c-indep", "custom_mon", 60)

				sink := newCustom4CRecordingSink()
				kvRec := &custom4CKVRecorder{}
				execFn := func(_ context.Context, _ StepContext) (StepResult, error) {
					if sc.timeout {
						return StepResult{ExitCode: -1, TimedOut: true, Message: "4c timeout"}, context.DeadlineExceeded
					}
					return StepResult{ExitCode: 2, Message: "4c failed"}, nil
				}
				mgr, err := NewManager(ManagerConfig{HostID: "host-u1"}, &funcExecutor{fn: execFn}, sink, newMemOutbox(), nil, nil)
				if err != nil {
					t.Fatal(err)
				}
				defer cleanupManager(mgr)
				mgr.custom4CKVSink = kvRec

				// Seed main-track 4A progress into latestProgress and KV job.<id>.
				m_emitProgressHelper(mgr, info, handle)

				// Optional failure injection on JetStream STP_EVENTS publish (audit path).
				if sc.kvAuditErr {
					wrappedSink := &erroringPublishSink{custom4CRecordingSink: sink}
					mgr.sink = wrappedSink
				}

				if !sc.concurrent {
					if _, err := mgr.runTrackedStep(ctx, info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM, step4C); err != nil && !sc.timeout {
						t.Fatalf("unexpected err: %v", err)
					}
					mgr.publishLeaseKeepalive(ctx, info, handle)
				} else {
					keepaliveInPut := make(chan struct{})
					releaseKeepalivePut := make(chan struct{})
					var armed atomic.Bool
					armed.Store(true)
					sink.putHook = func(ev *agentv2.StageProgressEvent) {
						if ev.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR && armed.CompareAndSwap(true, false) {
							close(keepaliveInPut)
							select {
							case <-releaseKeepalivePut:
							case <-time.After(4 * time.Second):
							}
						}
					}
					keepaliveDone := make(chan struct{})
					go func() {
						defer close(keepaliveDone)
						mgr.publishLeaseKeepalive(ctx, info, handle)
					}()
					mustWaitChan(t, keepaliveInPut, 3*time.Second, "keepalive blocked inside PutJobProgress")
					// While keepalive write is in-flight, 4C progress emits from another goroutine synchronously here.
					_, _ = mgr.runTrackedStep(ctx, info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM, step4C)
					close(releaseKeepalivePut)
					mustWaitChan(t, keepaliveDone, 3*time.Second, "keepalive completion")
				}

				// Publish isolated job4c summary from a real 4C state.
				st := newCustom4CJobState([]*agentv2.StageStepSpec{step4C})
				if err := st.acquire(ctx); err != nil {
					t.Fatal(err)
				}
				res, execErr := execFn(ctx, StepContext{})
				st.recordTick(step4C, res, execErr, true, 1767225600000)
				mgr.publishCustom4CKVLocked(info, handle.currentEpoch(), st)
				st.release()

				sink.assertNo4CInJobProgress(t)
				kvSnap := sink.jobKVSnapshot(jobID)
				if kvSnap == nil || kvSnap.GetStage() != agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR || kvSnap.GetStepId() != "s4a-main" {
					t.Fatalf("KV job.<id> overwritten by interleaved 4C/keepalive: %+v", kvSnap)
				}
				lp := mgr.latestProgressSnapshot(jobID)
				if lp == nil || lp.GetStage() != agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR || lp.GetStepId() != "s4a-main" {
					t.Fatalf("latestProgress overwritten by 4C: %+v", lp)
				}
				// Audit STP_EVENTS envelope still emitted for 4C; job4c KV isolated and monotonic.
				sink.mu.Lock()
				saw4CAuditEnv := false
				for _, env := range sink.envelopes {
					if sp := env.GetStageProgress(); sp != nil && sp.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
						saw4CAuditEnv = true
					}
				}
				sink.mu.Unlock()
				if !saw4CAuditEnv {
					t.Fatal("4C JetStream STP_EVENTS progress audit envelope missing")
				}
				kvRec.assertMonotonicSummaries(t, jobID)
				if kvRec.count(jobID) != 1 {
					t.Fatalf("expected 1 job4c write, got %d", kvRec.count(jobID))
				}
			})
		}
	}

	t.Run("real_dispatch_keepalive_ticker_with_failing_4c_steps", func(t *testing.T) {
		const jobID int64 = 701
		sink := newCustom4CRecordingSink()
		jobWrites := make(chan struct{}, 64)
		var putCalls atomic.Int32
		sink.putHook = func(ev *agentv2.StageProgressEvent) {
			if putCalls.Add(1)%3 == 0 {
				select {
				case jobWrites <- struct{}{}:
				default:
				}
			}
		}
		kvRec := &custom4CKVRecorder{}
		ob := newMemOutbox()
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			switch sctx.Step.GetStepId() {
			case "s4c-fail":
				return StepResult{ExitCode: 3, Message: "always fails"}, nil
			case "s4c-to":
				return StepResult{ExitCode: -1, TimedOut: true, Message: "always times out"}, context.DeadlineExceeded
			default:
				return StepResult{ExitCode: 0, Message: "4a ok"}, nil
			}
		}}
		mgr, err := NewManager(ManagerConfig{
			HostID: "host-u1", LeaseKeepaliveInterval: 2 * time.Millisecond, DefaultCustomInterval: 3 * time.Millisecond,
			DefaultMonitorInterval: 2 * time.Millisecond, Custom4CProgressSink: kvRec,
		}, exec, sink, ob, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer cleanupManager(mgr)
		mon4A := &agentv2.StageStepSpec{StepId: "s4a-ok", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "custom_4a_ok"}
		steps := []*agentv2.StageStepSpec{mon4A, custom4CStepSpec("s4c-fail", "custom_fail", 0), custom4CStepSpec("s4c-to", "custom_to", 0)}
		if err := mgr.Dispatch(custom4CDispatch(jobID, "SER-U1-701", 99, steps...)); err != nil {
			t.Fatal(err)
		}
		// Deterministic event-count gate: at least 12 concurrent job.<id> progress/keepalive writes completed while 4C failed.
		for i := 0; i < 4; i++ {
			mustWaitChan(t, jobWrites, 5*time.Second, "job.<id> progress/keepalive write batch")
		}
		if err := mgr.HandleAbort(&agentv2.AbortCommand{JobId: jobID, ExecutionEpoch: 1, LeaseFencingToken: 100 + uint64(jobID), Force: false, Reason: "soak_done"}); err != nil {
			t.Fatal(err)
		}
		rep := waitCustom4CReport(t, ob, jobID, 5*time.Second)
		mgr.Wait()
		sink.assertNo4CInJobProgress(t)
		_, summary := parseCompletionCustom4C(t, rep)
		if summary.Steps["s4c-fail"].LastOutcome != "FAILED" || summary.Steps["s4c-to"].LastOutcome != "TIMED_OUT" {
			t.Fatalf("expected FAILED and TIMED_OUT 4C outcomes in isolated summary, got %+v", summary.Steps)
		}
		if summary.Ticks == 0 || summary.Errors == 0 || summary.Ticks != summary.Errors {
			t.Fatalf("expected non-zero 4C ticks/errors isolated from main job, got %+v", summary)
		}
		if rep.GetTeardownStatus() != "clean" || !rep.GetLogStreamComplete() || rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED {
			t.Fatalf("4C failures polluted job terminal/teardown/log state: %+v", rep)
		}
		kvRec.assertMonotonicSummaries(t, jobID)
	})
}

func m_emitProgressHelper(m *Manager, info JobInfo, handle *activeJobHandle) {
	m.emitProgress(info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, "s4a-main", agentv2.StageExecutionOutcome_STAGE_OUTCOME_SUCCEEDED, nil, "main ok", "")
}

type erroringPublishSink struct {
	*custom4CRecordingSink
}

func (s *erroringPublishSink) PublishEventEnvelope(ctx context.Context, subject string, msgID string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	if env.GetStageProgress() != nil && env.GetStageProgress().GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
		_, _ = s.custom4CRecordingSink.PublishEventEnvelope(ctx, subject, msgID, env)
		return nil, errors.New("injected STP_EVENTS publish error")
	}
	return s.custom4CRecordingSink.PublishEventEnvelope(ctx, subject, msgID, env)
}

func TestCustom4CSixZeroPollutionInvariants(t *testing.T) {
	type scenario struct {
		name          string
		kind          string
		want4CErrMin  uint64
		wantUploadErr uint64
	}
	scenarios := []scenario{
		{name: "baseline_no_4c", kind: "baseline"},
		{name: "4c_script_nonzero_exit", kind: "exit_fail", want4CErrMin: 1},
		{name: "4c_script_timeout_result", kind: "timeout_result", want4CErrMin: 1},
		{name: "4c_s3_upload_error", kind: "s3_error", wantUploadErr: 1},
		{name: "4c_s3_upload_per_file_timeout", kind: "s3_timeout", wantUploadErr: 1},
		{name: "4c_kv_job4c_put_error", kind: "kv_error", want4CErrMin: 0},
		{name: "nil_uploader_and_non_4c_sink_noop", kind: "nil_injection"},
	}
	for _, sc := range scenarios {
		sc := sc
		t.Run(sc.name, func(t *testing.T) {
			t.Parallel()
			jobLogsRoot := t.TempDir()
			jobID := int64(800)
			const planRunID int64 = 515
			const stepID = "s4c-guard"

			var exec StepExecutor
			if sc.kind == "nil_injection" {
				exec = &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
					if sctx.Stage == agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST || sctx.Stage == agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM {
						return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "clear"}, nil
					}
					return StepResult{ExitCode: 0}, nil
				}}
			} else {
				exec = &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
					switch sctx.Stage {
					case agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST:
						return StepResult{ExitCode: 0, Message: "setup ok"}, nil
					case agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM:
						return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "disarm ok"}, nil
					}
					switch sc.kind {
					case "exit_fail":
						return StepResult{ExitCode: 5, Message: "4C boom"}, nil
					case "timeout_result":
						return StepResult{ExitCode: -1, TimedOut: true, Message: "deadline exceeded"}, context.DeadlineExceeded
					default:
						dir, err := ResolveCustom4CDir(jobLogsRoot, sctx.JobID, sctx.ExecutionEpoch, stepID)
						if err != nil {
							return StepResult{ExitCode: -1}, err
						}
						if err := os.WriteFile(filepath.Join(dir, "artifact.txt"), []byte("payload"), 0o600); err != nil {
							return StepResult{ExitCode: -1}, err
						}
						return StepResult{ExitCode: 0, Message: "script ok"}, nil
					}
				}}
			}

			uploader := &custom4CFakeUploader{}
			uploader.fn = func(ctx context.Context, _ int, _ string, meta objstore.UploadMetadata) (objstore.UploadRawResult, error) {
				switch sc.kind {
				case "s3_error":
					return objstore.UploadRawResult{}, errors.New("s3 500 internal error")
				case "s3_timeout":
					<-ctx.Done()
					return objstore.UploadRawResult{}, ctx.Err()
				default:
					return objstore.UploadRawResult{Completion: objstore.CompleteUploadResponse{Verified: true, ObjectKey: meta.ObjectKey}}, nil
				}
			}
			kvRec := &custom4CKVRecorder{}
			if sc.kind == "kv_error" {
				kvRec.err = errors.New("injected jetstream kv put timeout")
			}
			var errCallbacks atomic.Int32
			cfg := ManagerConfig{
				HostID:                 "host-u1",
				JobLogsRoot:            jobLogsRoot,
				DefaultCustomInterval:  10 * time.Second,
				DefaultMonitorInterval: 10 * time.Second,
				Custom4CUploadTimeout:  40 * time.Millisecond,
				OnError: func(jobID int64, stage string, err error) {
					if stage == "custom_4c_kv_put" {
						errCallbacks.Add(1)
					}
				},
			}
			if sc.kind != "nil_injection" && sc.kind != "baseline" {
				cfg.CustomArtifactUploader = uploader
			}
			sink := newCustom4CRecordingSink()
			ob := newMemOutbox()
			mgr, err := NewManager(cfg, exec, sink, ob, nil, nil)
			if err != nil {
				t.Fatal(err)
			}
			defer cleanupManager(mgr)
			if sc.kind != "nil_injection" {
				mgr.custom4CKVSink = kvRec
			}
			if sc.kind == "nil_injection" {
				// Deliberately inject a plain EventSink lacking PutJobCustom4C and no uploader:
				// Manager must safely degrade both KV summary and upload to no-op.
				mgr.custom4CKVSink = nil
				mgr.custom4CUploader = nil
			}

			var steps []*agentv2.StageStepSpec
			if sc.kind != "baseline" {
				steps = append(steps,
					&agentv2.StageStepSpec{StepId: "s2-setup", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "powercycle_setup"},
					custom4CStepSpec(stepID, "custom_memleak_monitor", 10),
					&agentv2.StageStepSpec{StepId: "s5a-disarm", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "powercycle_disarm"},
				)
			} else {
				steps = append(steps,
					&agentv2.StageStepSpec{StepId: "s2-setup", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "powercycle_setup"},
					&agentv2.StageStepSpec{StepId: "s5a-disarm", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "powercycle_disarm"},
				)
			}
			cmd := custom4CDispatch(jobID, "SER-U1-800-"+sc.name[:4], planRunID, steps...)
			cmd.EffectiveDurationSeconds = 1
			if err := mgr.Dispatch(cmd); err != nil {
				t.Fatal(err)
			}
			rep := waitCustom4CReport(t, ob, jobID, 10*time.Second)
			mgr.Wait()

			// (1) terminalStatus / terminationReason identical to natural duration baseline, never failed by 4C.
			if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED || rep.GetTerminationReason() != "timeout" {
				t.Fatalf("4C altered terminalStatus/reason: status=%v reason=%q", rep.GetTerminalStatus(), rep.GetTerminationReason())
			}
			// (2) collectDegraded never set by 4C -> teardown_status == clean.
			if rep.GetTeardownStatus() != "clean" {
				t.Fatalf("teardown_status = %q, want clean", rep.GetTeardownStatus())
			}
			// (3) logStreamComplete stays true.
			if !rep.GetLogStreamComplete() {
				t.Fatal("log_stream_complete = false, want true")
			}
			// (4) latestProgress / KV job.<id> never written by 4C.
			sink.assertNo4CInJobProgress(t)
			if kv := sink.jobKVSnapshot(jobID); kv != nil && kv.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
				t.Fatalf("KV job.<id> holds 4C progress: %+v", kv)
			}
			// (5) no 5A debt from 4C: DisarmResults exactly one CONFIRMED powercycle from s5a-disarm,
			// never extra families or degraded statuses from 4C.
			if len(rep.GetDisarmResults()) != 1 || rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
				t.Fatalf("5A disarm results polluted by 4C: %+v", rep.GetDisarmResults())
			}

			if sc.kind == "baseline" {
				var top map[string]json.RawMessage
				_ = json.Unmarshal([]byte(rep.GetMetricsJson()), &top)
				if _, exists := top["custom_4c"]; exists {
					t.Fatalf("job without 4C steps must not emit custom_4c metrics block: %s", rep.GetMetricsJson())
				}
				return
			}

			// ⑥ report emitted on time (duration=1s, bounded well below 10s timeout) + summary invariants.
			if sc.kind != "nil_injection" {
				top, summary := parseCompletionCustom4C(t, rep)
				var compatTicks, compatErrs uint64
				_ = json.Unmarshal(top["custom_4c_ticks"], &compatTicks)
				_ = json.Unmarshal(top["custom_4c_errors"], &compatErrs)
				if summary.Ticks == 0 || compatTicks != summary.Ticks || compatErrs != summary.Errors {
					t.Fatalf("custom_4c summary/compat counters mismatch: %+v compat=(%d,%d)", summary, compatTicks, compatErrs)
				}
				switch sc.kind {
				case "exit_fail":
					if summary.Errors != 1 || summary.Steps[stepID].LastOutcome != "FAILED" {
						t.Fatalf("exit_fail summary mismatch: %+v", summary)
					}
				case "timeout_result":
					if summary.Errors != 1 || summary.Steps[stepID].LastOutcome != "TIMED_OUT" {
						t.Fatalf("timeout summary mismatch: %+v", summary)
					}
				case "s3_error", "s3_timeout":
					if summary.UploadOK != 0 || summary.UploadErrors < 1 {
						t.Fatalf("upload failure must record upload_errors only (script errors stay 0): %+v", summary)
					}
					if summary.Errors != 0 || summary.Ticks != 1 {
						t.Fatalf("upload failure leaked into 4C script error counter: %+v", summary)
					}
				case "kv_error":
					if errCallbacks.Load() == 0 {
						t.Fatal("kv_error scenario must surface custom_4c_kv_put via OnError without failing job")
					}
				}
			}
		})
	}

	t.Run("real_default_executor_subprocess_timeout_still_clean_and_syncs_ondisk_files", func(t *testing.T) {
		t.Parallel()
		root := t.TempDir()
		scriptsRoot := filepath.Join(root, "scripts")
		scriptDir := filepath.Join(scriptsRoot, "custom_timeout_demo", "1.0.0")
		if err := os.MkdirAll(scriptDir, 0o755); err != nil {
			t.Fatal(err)
		}
		scriptBody := "#!/bin/sh\nprintf \"early data\" > \"$STP_CUSTOM_ARTIFACT_DIR/early.txt\"\nsleep 5\n"
		if err := os.WriteFile(filepath.Join(scriptDir, "run.sh"), []byte(scriptBody), 0o755); err != nil {
			t.Fatal(err)
		}
		jobLogsRoot := filepath.Join(root, "job_logs")
		defExec := NewDefaultStepExecutor(nil, nil, scriptsRoot)
		defExec.JobLogsRoot = jobLogsRoot
		defExec.PythonBin = "python3"

		uploader := &custom4CFakeUploader{}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{
			HostID: "host-u1", JobLogsRoot: jobLogsRoot,
			CustomArtifactUploader: uploader, Custom4CProgressSink: &custom4CKVRecorder{},
			DefaultCustomInterval: 10 * time.Second, DefaultMonitorInterval: 10 * time.Second,
		}, defExec, newCustom4CRecordingSink(), ob, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer cleanupManager(mgr)
		st := custom4CStepSpec("s4c-real-timeout", "custom_timeout_demo", 10)
		st.TimeoutSeconds = 1
		cmd := custom4CDispatch(850, "SER-U1-850", 900, st)
		cmd.EffectiveDurationSeconds = 2
		if err := mgr.Dispatch(cmd); err != nil {
			t.Fatal(err)
		}
		rep := waitCustom4CReport(t, ob, 850, 10*time.Second)
		mgr.Wait()
		_, summary := parseCompletionCustom4C(t, rep)
		if summary.Ticks != 1 || summary.Errors != 1 || summary.Steps["s4c-real-timeout"].LastOutcome != "TIMED_OUT" {
			t.Fatalf("expected 1 TIMED_OUT tick from real subprocess timeout: %+v", summary)
		}
		if summary.UploadOK != 1 {
			t.Fatalf("early.txt written before timeout must be synced on tick end: upload_ok=%d", summary.UploadOK)
		}
		if rep.GetTeardownStatus() != "clean" || !rep.GetLogStreamComplete() {
			t.Fatalf("real 4C timeout degraded teardown/log stream: teardown=%s logComplete=%v", rep.GetTeardownStatus(), rep.GetLogStreamComplete())
		}
	})
}

func TestCustom4CDoesNotBlockShutdownGrace(t *testing.T) {
	t.Run("shutdown_during_tick_upload_cancels_immediately_and_flushes_report", func(t *testing.T) {
		jobLogsRoot := t.TempDir()
		uploadInFlight := make(chan struct{})
		var once sync.Once
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			dir, _ := ResolveCustom4CDir(jobLogsRoot, sctx.JobID, sctx.ExecutionEpoch, sctx.Step.GetStepId())
			_ = os.WriteFile(filepath.Join(dir, "f.txt"), []byte("data"), 0o600)
			return StepResult{ExitCode: 0}, nil
		}}
		uploader := &custom4CFakeUploader{}
		uploader.fn = func(ctx context.Context, _ int, _ string, _ objstore.UploadMetadata) (objstore.UploadRawResult, error) {
			once.Do(func() { close(uploadInFlight) })
			<-ctx.Done()
			return objstore.UploadRawResult{}, ctx.Err()
		}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{
			HostID: "host-u1", JobLogsRoot: jobLogsRoot,
			CustomArtifactUploader: uploader, Custom4CProgressSink: &custom4CKVRecorder{},
			DefaultCustomInterval: time.Second,
		}, exec, newCustom4CRecordingSink(), ob, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		if err := mgr.Dispatch(custom4CDispatch(901, "SER-U1-901", 1, custom4CStepSpec("s4c-sh", "custom_sh", 60))); err != nil {
			t.Fatal(err)
		}
		mustWaitChan(t, uploadInFlight, 3*time.Second, "tick upload in-flight before Shutdown")
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		start := time.Now()
		err = mgr.Shutdown(ctx)
		elapsed := time.Since(start)
		if err != nil {
			t.Fatalf("Shutdown blocked past grace by 4C upload: err=%v elapsed=%v", err, elapsed)
		}
		if elapsed > 1500*time.Millisecond {
			t.Fatalf("Shutdown took too long after cancelling 4C upload: %v", elapsed)
		}
		mgr.Wait()
		select {
		case rep := <-ob.ch:
			if rep.GetJobId() != 901 {
				t.Fatalf("unexpected report job %d", rep.GetJobId())
			}
			_, _ = parseCompletionCustom4C(t, rep)
		case <-time.After(2 * time.Second):
			t.Fatal("terminal report not persisted to outbox before Shutdown returned")
		}
	})

	t.Run("shutdown_during_5b_drain_keeps_clean_teardown_and_log_stream_complete", func(t *testing.T) {
		jobLogsRoot := t.TempDir()
		var inDrain atomic.Bool
		drainUploadStarted := make(chan struct{})
		var drainOnce sync.Once
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			dir, _ := ResolveCustom4CDir(jobLogsRoot, sctx.JobID, sctx.ExecutionEpoch, sctx.Step.GetStepId())
			_ = os.WriteFile(filepath.Join(dir, "left.txt"), []byte("left-on-disk"), 0o600)
			return StepResult{ExitCode: 1, Message: "4c failed"}, nil
		}}
		uploader := &custom4CFakeUploader{}
		uploader.fn = func(ctx context.Context, _ int, _ string, _ objstore.UploadMetadata) (objstore.UploadRawResult, error) {
			if !inDrain.Load() {
				return objstore.UploadRawResult{}, errors.New("tick upload failed so file stays for drain")
			}
			drainOnce.Do(func() { close(drainUploadStarted) })
			<-ctx.Done()
			return objstore.UploadRawResult{}, ctx.Err()
		}
		kvRec := &custom4CKVRecorder{notify: make(chan int64, 16)}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{
			HostID: "host-u1", JobLogsRoot: jobLogsRoot,
			CustomArtifactUploader: uploader, Custom4CProgressSink: kvRec,
			DefaultCustomInterval: 10 * time.Second,
		}, exec, newCustom4CRecordingSink(), ob, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer cleanupManager(mgr)
		mgr.custom4CHook = func(phase string, _ int64, _ string) {
			if phase == "drain_started" {
				inDrain.Store(true)
			}
		}
		if err := mgr.Dispatch(custom4CDispatch(902, "SER-U1-902", 1, custom4CStepSpec("s4c-shd", "custom_shd", 60))); err != nil {
			t.Fatal(err)
		}
		// Let tick 1 upload fail and publish its job4c KV summary before triggering graceful abort.
		mustRecv(t, kvRec.notify, 3*time.Second, "first tick job4c KV publish")
		if err := mgr.HandleAbort(&agentv2.AbortCommand{JobId: 902, ExecutionEpoch: 1, LeaseFencingToken: 100 + 902, Force: false, Reason: "enter_5b_drain"}); err != nil {
			t.Fatal(err)
		}
		mustWaitChan(t, drainUploadStarted, 3*time.Second, "5B drain upload blocked before Shutdown")

		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		start := time.Now()
		err = mgr.Shutdown(ctx)
		elapsed := time.Since(start)
		if err != nil || elapsed > 1500*time.Millisecond {
			t.Fatalf("Shutdown blocked by 4C 5B drain: err=%v elapsed=%v", err, elapsed)
		}
		mgr.Wait()
		select {
		case rep := <-ob.ch:
			// 4C drain cancellation on Shutdown must NEVER flip logStreamComplete or collectDegraded.
			if rep.GetTeardownStatus() != "clean" || !rep.GetLogStreamComplete() {
				t.Fatalf("4C drain shutdown flipped log_stream_complete/teardown: teardown=%s logComplete=%v", rep.GetTeardownStatus(), rep.GetLogStreamComplete())
			}
			_, _ = parseCompletionCustom4C(t, rep)
		case <-time.After(time.Second):
			t.Fatal("no terminal report from 902 after Shutdown")
		}
	})
}

// TestCustom4OnlyStage4LeaseKeepalive locks the #4767 v1.2 §2.2 4C-only lease
// freshness contract: pure-wait Stage 4 seeds one LOOP_4A_MONITOR/stage-4-loop
// snapshot via writeProgressSnapshotKVOnly and runLeaseKeepalive refreshes it
// periodically, while 4C ticks (even failing/timing out) never touch it.
func TestCustom4OnlyStage4LeaseKeepalive(t *testing.T) {
	cases := []struct {
		name                   string
		specialtyKey           string
		requireBootCompleted4A bool
		mode                   string
	}{
		{name: "ops_fail_ticks", specialtyKey: "ops", requireBootCompleted4A: false, mode: "fail"},
		{name: "ops_timeout_ticks", specialtyKey: "ops", requireBootCompleted4A: false, mode: "timeout"},
		{name: "powercycle_offline_expected_fail_ticks", specialtyKey: "powercycle", requireBootCompleted4A: true, mode: "fail"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			const jobID int64 = 9601
			const leaseToken uint64 = 987654
			const epoch uint64 = 7
			const planRunID int64 = 6001
			sink := newCustom4CRecordingSink()
			sink.putNotify = make(chan struct{}, 256)
			var scriptExecs atomic.Int64
			exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
				if sctx.Stage == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
					scriptExecs.Add(1)
					if tc.mode == "timeout" {
						return StepResult{ExitCode: -1, TimedOut: true, Message: "4c timeout tick"}, context.DeadlineExceeded
					}
					return StepResult{ExitCode: 3, Message: "4c error tick"}, nil
				}
				<-ctx.Done()
				return StepResult{ExitCode: -1}, ctx.Err()
			}}
			ob := newMemOutbox()
			mgr, err := NewManager(ManagerConfig{
				HostID:                 "host-u1",
				RequireBootCompleted4A: tc.requireBootCompleted4A,
				LeaseKeepaliveInterval: 10 * time.Millisecond,
				DefaultCustomInterval:  25 * time.Millisecond,
			}, exec, sink, ob, nil, nil)
			if err != nil {
				t.Fatal(err)
			}
			defer cleanupManager(mgr)

			step4C := custom4CStepSpec("s4c-only-step", "custom_ops_guard", 1)
			cmd := custom4CDispatch(jobID, "SER-U1-9601", planRunID, step4C)
			cmd.ExecutionEpoch = epoch
			cmd.LeaseFencingToken = leaseToken
			cmd.SpecialtyKey = tc.specialtyKey
			cmd.EffectiveDurationSeconds = 30

			start := time.Now()
			if err := mgr.Dispatch(cmd); err != nil {
				t.Fatal(err)
			}
			// Event-count barrier: >=20 PutJobProgress calls from a 10ms keepalive ticker
			// guarantee >100ms real runtime and >=19 keepalive refreshes after seed.
			deadline := time.NewTimer(6 * time.Second)
			defer deadline.Stop()
			for {
				sink.mu.Lock()
				nPuts := len(sink.progress)
				sink.mu.Unlock()
				if nPuts >= 20 {
					break
				}
				select {
				case <-sink.putNotify:
				case <-deadline.C:
					t.Fatalf("timed out waiting for >=20 PutJobProgress calls (got %d, lease keepalive seed missing?)", nPuts)
				}
			}

			elapsed := time.Since(start)
			if elapsed <= 100*time.Millisecond {
				t.Fatalf("job ran %v, want > 100ms before assertion", elapsed)
			}

			lpDuring := mgr.latestProgressSnapshot(jobID)
			if lpDuring == nil || lpDuring.GetStage() != agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR || lpDuring.GetStepId() != "stage-4-loop" {
				t.Fatalf("live latestProgress not seeded with stage-4-loop snapshot: %+v", lpDuring)
			}

			if err := mgr.HandleAbort(&agentv2.AbortCommand{JobId: jobID, DeviceSerial: "SER-U1-9601", ExecutionEpoch: epoch, LeaseFencingToken: leaseToken, Force: false, Reason: "keepalive_regression_done"}); err != nil {
				t.Fatal(err)
			}
			rep := waitCustom4CReport(t, ob, jobID, 5*time.Second)
			mgr.Wait()

			sink.mu.Lock()
			progress := append([]*agentv2.StageProgressEvent(nil), sink.progress...)
			var seedLoop4AEnvelopes, c4Envelopes int
			for _, env := range sink.envelopes {
				sp := env.GetStageProgress()
				if sp == nil {
					continue
				}
				if sp.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR {
					seedLoop4AEnvelopes++
				}
				if sp.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
					c4Envelopes++
				}
			}
			sink.mu.Unlock()

			if len(progress) <= 1 {
				t.Fatalf("expected >1 PutJobProgress calls (seed + keepalive refreshes), got %d", len(progress))
			}
			for i, ev := range progress {
				if ev.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
					t.Fatalf("PutJobProgress[%d] has forbidden 4C stage: %+v", i, ev)
				}
				if ev.GetStage() != agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR ||
					ev.GetStepId() != "stage-4-loop" ||
					ev.GetOutcome() != agentv2.StageExecutionOutcome_STAGE_OUTCOME_RUNNING ||
					ev.GetExecutionEpoch() != epoch ||
					ev.GetLeaseFencingToken() != leaseToken ||
					ev.GetJobId() != jobID ||
					ev.GetMessage() != "stage 4 loop active" {
					t.Fatalf("PutJobProgress[%d] unexpected fields: %+v", i, ev)
				}
				if i > 0 && ev.GetEmittedAtUnixMs() <= progress[i-1].GetEmittedAtUnixMs() {
					t.Fatalf("PutJobProgress timestamps not advancing: [%d]=%d after [%d]=%d", i, ev.GetEmittedAtUnixMs(), i-1, progress[i-1].GetEmittedAtUnixMs())
				}
			}
			if seedLoop4AEnvelopes != 0 {
				t.Fatalf("seed/keepalive emitted LOOP_4A_MONITOR STP_EVENTS envelopes (must be 0, got %d)", seedLoop4AEnvelopes)
			}
			if gotExecs := scriptExecs.Load(); gotExecs == 0 || int64(c4Envelopes) != 2*gotExecs {
				t.Fatalf("STP_EVENTS 4C envelope count mismatch: got %d, want exactly 2 per tick (2*%d)", c4Envelopes, gotExecs)
			}
			if kv := sink.jobKVSnapshot(jobID); kv == nil || kv.GetStage() != agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR || kv.GetStepId() != "stage-4-loop" {
				t.Fatalf("final KV job.<id> snapshot polluted: %+v", kv)
			}
			_, summary := parseCompletionCustom4C(t, rep)
			if summary.Ticks == 0 || summary.Errors == 0 {
				t.Fatalf("4C failures must be tracked in isolated custom_4c summary, not job.<id>: %+v", summary)
			}
		})
	}

	t.Run("explicit_4a_step_does_not_write_stage4_loop_seed", func(t *testing.T) {
		sink := newCustom4CRecordingSink()
		var mon4ARan atomic.Int32
		fourATwoTicks := make(chan struct{})
		var twice sync.Once
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Stage == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR {
				if mon4ARan.Add(1) >= 2 {
					twice.Do(func() { close(fourATwoTicks) })
				}
			}
			return StepResult{ExitCode: 0, Message: "ok"}, nil
		}}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{
			HostID: "host-u1", RequireBootCompleted4A: true, DefaultMonitorInterval: 20 * time.Millisecond,
			LeaseKeepaliveInterval: 5 * time.Millisecond,
		}, exec, sink, ob, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer cleanupManager(mgr)
		monStep := &agentv2.StageStepSpec{StepId: "s4a-explicit", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "custom_4a_step", IntervalSeconds: 1}
		cmd := custom4CDispatch(9610, "SER-U1-9610", 6001, monStep, custom4CStepSpec("s4c-x", "custom_x", 1))
		cmd.SpecialtyKey = "ops"
		cmd.EffectiveDurationSeconds = 30
		if err := mgr.Dispatch(cmd); err != nil {
			t.Fatal(err)
		}
		mustWaitChan(t, fourATwoTicks, 3*time.Second, "explicit 4A step to run >=2 ticks")
		if err := mgr.HandleAbort(&agentv2.AbortCommand{JobId: 9610, ExecutionEpoch: 1, LeaseFencingToken: 100 + 9610, Force: true, Reason: "done"}); err != nil {
			t.Fatal(err)
		}
		waitCustom4CReport(t, ob, 9610, 5*time.Second)
		mgr.Wait()
		sink.mu.Lock()
		defer sink.mu.Unlock()
		if len(sink.progress) == 0 {
			t.Fatal("expected 4A step PutJobProgress writes")
		}
		for _, ev := range sink.progress {
			if ev.GetStepId() == "stage-4-loop" {
				t.Fatalf("seed stage-4-loop must NOT be written when explicit monitor4A steps exist: %+v", ev)
			}
		}
	})
	t.Run("enforce_boot_gate_true_does_not_write_stage4_loop_seed", func(t *testing.T) {
		sink := newCustom4CRecordingSink()
		bootStepWrites := make(chan struct{}, 64)
		var bootWrites atomic.Int32
		sink.putHook = func(ev *agentv2.StageProgressEvent) {
			if ev.GetStepId() == "builtin-boot-completed-4a" && bootWrites.Add(1) == 6 {
				close(bootStepWrites)
			}
		}
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			return StepResult{ExitCode: 0, Message: "ok"}, nil
		}}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{
			HostID: "host-u1", RequireBootCompleted4A: true, DefaultMonitorInterval: 10 * time.Millisecond,
			DefaultCustomInterval: 50 * time.Millisecond,
		}, exec, sink, ob, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer cleanupManager(mgr)
		cmd := custom4CDispatch(9611, "SER-U1-9611", 6001, custom4CStepSpec("s4c-y", "custom_y", 1))
		cmd.SpecialtyKey = "ops"
		cmd.EffectiveDurationSeconds = 30
		if err := mgr.Dispatch(cmd); err != nil {
			t.Fatal(err)
		}
		mustWaitChan(t, bootStepWrites, 5*time.Second, "6 implicit boot gate step progress writes")
		if err := mgr.HandleAbort(&agentv2.AbortCommand{JobId: 9611, ExecutionEpoch: 1, LeaseFencingToken: 100 + 9611, Force: true, Reason: "done"}); err != nil {
			t.Fatal(err)
		}
		waitCustom4CReport(t, ob, 9611, 5*time.Second)
		mgr.Wait()
		sink.mu.Lock()
		defer sink.mu.Unlock()
		for _, ev := range sink.progress {
			if ev.GetStepId() == "stage-4-loop" {
				t.Fatalf("seed stage-4-loop must NOT be written when enforceBootGate is true: %+v", ev)
			}
		}
	})
}

// TestCustom4C5BDrainSkipVsNoSkipDiscrimination closes review observation M4:
// (a) natural completion (!skip5B) with live collectCtx uploads leftover 5B files;
// (b) skip5B == true even while collectCtx is NOT cancelled never triggers 4C drain.
func TestCustom4C5BDrainSkipVsNoSkipDiscrimination(t *testing.T) {
	t.Run("normal_completion_not_skip5B_uploads_unsynced_files_in_5b", func(t *testing.T) {
		t.Parallel()
		jobLogsRoot := t.TempDir()
		const jobID int64 = 9701
		const stepID = "s4c-drain-pos"
		var inDrain atomic.Bool
		drainKeys := make([]string, 0, 4)
		var drainKeysMu sync.Mutex
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			dir, _ := ResolveCustom4CDir(jobLogsRoot, sctx.JobID, sctx.ExecutionEpoch, stepID)
			_ = os.WriteFile(filepath.Join(dir, "drain_target.txt"), []byte("for-5b-drain"), 0o600)
			return StepResult{ExitCode: 0}, nil
		}}
		uploader := &custom4CFakeUploader{}
		uploader.fn = func(_ context.Context, _ int, _ string, meta objstore.UploadMetadata) (objstore.UploadRawResult, error) {
			if !inDrain.Load() {
				return objstore.UploadRawResult{}, errors.New("tick upload fails so file remains for 5B")
			}
			drainKeysMu.Lock()
			drainKeys = append(drainKeys, meta.ObjectKey)
			drainKeysMu.Unlock()
			return objstore.UploadRawResult{Completion: objstore.CompleteUploadResponse{Verified: true, ObjectKey: meta.ObjectKey}}, nil
		}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{
			HostID: "host-u1", JobLogsRoot: jobLogsRoot, DefaultCustomInterval: 10 * time.Second,
			CustomArtifactUploader: uploader, Custom4CProgressSink: &custom4CKVRecorder{},
		}, exec, newCustom4CRecordingSink(), ob, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer cleanupManager(mgr)
		mgr.custom4CHook = func(phase string, _ int64, _ string) {
			if phase == "drain_started" {
				inDrain.Store(true)
			}
		}
		cmd := custom4CDispatch(jobID, "SER-U1-9701", 88, custom4CStepSpec(stepID, "custom_pos", 10))
		cmd.EffectiveDurationSeconds = 1 // natural duration completion (no abort) -> !skip5B
		if err := mgr.Dispatch(cmd); err != nil {
			t.Fatal(err)
		}
		rep := waitCustom4CReport(t, ob, jobID, 8*time.Second)
		mgr.Wait()
		if !inDrain.Load() {
			t.Fatal("normal !skip5B completion must run 4C 5B drain")
		}
		wantKey := "custom-artifacts/88/jobs/" + "9701" + "/steps/" + SafeCustom4CStepKey(stepID) + "/drain_target.txt"
		found := false
		drainKeysMu.Lock()
		for _, k := range drainKeys {
			if k == wantKey {
				found = true
			}
		}
		drainKeysMu.Unlock()
		if !found {
			t.Fatalf("expected %s to be uploaded during 5B drain, got %v", wantKey, drainKeys)
		}
		_, summary := parseCompletionCustom4C(t, rep)
		if summary.UploadOK != 1 || summary.UploadErrors != 1 {
			t.Fatalf("expected upload_ok=1 (5B) and upload_errors=1 (tick), got %+v", summary)
		}
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED || rep.GetTeardownStatus() != "clean" || !rep.GetLogStreamComplete() {
			t.Fatalf("unexpected report on normal completion: %+v", rep)
		}
	})

	t.Run("skip5B_true_even_with_live_collectCtx_never_uploads", func(t *testing.T) {
		t.Parallel()
		jobLogsRoot := t.TempDir()
		const jobID int64 = 9702
		const stepID = "s4c-drain-neg"
		var inDrain atomic.Bool
		var drainUploadCalls atomic.Int32
		var rootCtxAliveAt5A atomic.Bool

		var mgrRef *Manager
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Stage == agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM {
				// Set shuttingDown without calling Shutdown() or collectCancel(): this makes
				// skip5B=true while collectCtx and mainRootCtx remain completely UNcancelled.
				mgrRef.shuttingDown.Store(true)
				rootCtxAliveAt5A.Store(mgrRef.mainRootCtx.Err() == nil)
				return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "flag_set"}, nil
			}
			if sctx.Stage == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
				dir, _ := ResolveCustom4CDir(jobLogsRoot, sctx.JobID, sctx.ExecutionEpoch, stepID)
				_ = os.WriteFile(filepath.Join(dir, "never_drain.txt"), []byte("must-not-upload-in-skip5b"), 0o600)
				return StepResult{ExitCode: 1, Message: "4c failed"}, nil
			}
			return StepResult{ExitCode: 0}, nil
		}}
		uploader := &custom4CFakeUploader{}
		uploader.fn = func(ctx context.Context, _ int, _ string, meta objstore.UploadMetadata) (objstore.UploadRawResult, error) {
			if inDrain.Load() {
				drainUploadCalls.Add(1)
				return objstore.UploadRawResult{Completion: objstore.CompleteUploadResponse{Verified: true, ObjectKey: meta.ObjectKey}}, nil
			}
			return objstore.UploadRawResult{}, errors.New("tick upload error")
		}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{
			HostID: "host-u1", JobLogsRoot: jobLogsRoot, DefaultCustomInterval: 10 * time.Second,
			CustomArtifactUploader: uploader, Custom4CProgressSink: &custom4CKVRecorder{},
		}, exec, newCustom4CRecordingSink(), ob, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer cleanupManager(mgr)
		mgrRef = mgr
		mgr.custom4CHook = func(phase string, _ int64, _ string) {
			if phase == "drain_started" {
				inDrain.Store(true)
			}
		}
		step5A := &agentv2.StageStepSpec{StepId: "s5a-set-flag", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "noop"}
		cmd := custom4CDispatch(jobID, "SER-U1-9702", 88, custom4CStepSpec(stepID, "custom_neg", 10), step5A)
		cmd.EffectiveDurationSeconds = 1
		if err := mgr.Dispatch(cmd); err != nil {
			t.Fatal(err)
		}
		rep := waitCustom4CReport(t, ob, jobID, 8*time.Second)
		mgr.Wait()

		if !rootCtxAliveAt5A.Load() || mgr.mainRootCtx.Err() != nil {
			t.Fatal("precondition failed: mainRootCtx/collectCtx must remain uncancelled in this skip5B scenario")
		}
		if !mgr.shuttingDown.Load() {
			t.Fatal("precondition failed: shuttingDown flag must be true at Stage 5B")
		}
		if inDrain.Load() || drainUploadCalls.Load() != 0 {
			t.Fatalf("skip5B=true must NOT run 4C drain even with live collectCtx: inDrain=%v drainCalls=%d", inDrain.Load(), drainUploadCalls.Load())
		}
		if rep.GetTeardownStatus() != "clean" || rep.GetLogStreamComplete() {
			t.Fatalf("unexpected skip5B teardown/logStream: teardown=%s logComplete=%v", rep.GetTeardownStatus(), rep.GetLogStreamComplete())
		}
		_, summary := parseCompletionCustom4C(t, rep)
		if summary.UploadOK != 0 || summary.UploadErrors != 1 || summary.Errors != 1 {
			t.Fatalf("unexpected summary on skip5B (only tick failure counted): %+v", summary)
		}
	})
}

// TestCustom4CIPCRenameRotationSameFileDetection covers review item B-3:
// rename old file away + create new inode whose size exceeds previous offset.
func TestCustom4CIPCRenameRotationSameFileDetection(t *testing.T) {
	jobLogsRoot := t.TempDir()
	jobID := int64(8801)
	epoch := uint64(1)
	info := JobInfo{JobID: jobID, PlanRunID: 88, HostID: "host-u1", ExecutionEpoch: epoch}
	mgr, err := NewManager(ManagerConfig{HostID: "host-u1", JobLogsRoot: jobLogsRoot},
		&funcExecutor{fn: func(context.Context, StepContext) (StepResult, error) { return StepResult{}, nil }},
		newCustom4CRecordingSink(), newMemOutbox(), nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer cleanupManager(mgr)

	logDir := custom4CJobLogDir(jobLogsRoot, jobID, epoch)
	if err := os.MkdirAll(logDir, 0o700); err != nil {
		t.Fatal(err)
	}
	ipcPath := filepath.Join(logDir, custom4CIPEventsFileName)
	makeLine := func(ts int64, event, detail string) []byte {
		b, mErr := json.Marshal(map[string]any{"ts_unix_ms": ts, "step_id": "s4c-rename", "event": event, "detail": detail})
		if mErr != nil {
			t.Fatal(mErr)
		}
		return append(b, byte(10))
	}

	// 1. Initial file read advances offset to off1.
	var initBuf []byte
	for i := 0; i < 3; i++ {
		initBuf = append(initBuf, makeLine(int64(1767225600000+i), "initial_event", strings.Repeat("x", 120))...)
	}
	if err := os.WriteFile(ipcPath, initBuf, 0o600); err != nil {
		t.Fatal(err)
	}
	st := newCustom4CJobState(nil)
	ctx := context.Background()
	if err := st.acquire(ctx); err != nil {
		t.Fatal(err)
	}
	mgr.collectCustom4CEventsLocked(jobLogsRoot, info, epoch, st)
	off1 := st.ipcOffset
	if len(st.events) != 3 || off1 != int64(len(initBuf)) || off1 < 200 {
		st.release()
		t.Fatalf("initial IPC read unexpected: len=%d off1=%d want %d", len(st.events), off1, len(initBuf))
	}
	st.release()

	// 2. Rename old file aside and create a brand-new inode LARGER than old offset.
	if err := os.Rename(ipcPath, ipcPath+".rotated"); err != nil {
		t.Fatal(err)
	}
	var newBuf []byte
	newBuf = append(newBuf, makeLine(1767225699000, "rename_first_event", "FIRST_LINE_OF_NEW_INODE")...)
	for i := 0; i < 5; i++ {
		newBuf = append(newBuf, makeLine(int64(1767225699001+i), "rename_pad_event", strings.Repeat("y", 140))...)
	}
	if len(newBuf) <= int(off1) {
		t.Fatalf("test precondition: new file size %d must exceed old offset %d", len(newBuf), off1)
	}
	if err := os.WriteFile(ipcPath, newBuf, 0o600); err != nil {
		t.Fatal(err)
	}

	if err := st.acquire(ctx); err != nil {
		t.Fatal(err)
	}
	mgr.collectCustom4CEventsLocked(jobLogsRoot, info, epoch, st)
	if len(st.events) != 9 {
		st.release()
		t.Fatalf("expected 3 old + 6 new events = 9, got %d", len(st.events))
	}
	if st.events[3].Event != "rename_first_event" || st.events[3].Detail != "FIRST_LINE_OF_NEW_INODE" {
		st.release()
		t.Fatalf("first line of larger renamed-in new file was missed: got events[3]=%+v all=%+v", st.events[3], st.events)
	}
	if st.ipcOffset != int64(len(newBuf)) {
		st.release()
		t.Fatalf("offset after reading new inode = %d, want %d", st.ipcOffset, len(newBuf))
	}

	// 3. Subsequent append on the SAME inode must NOT reset offset to 0 (only append delta read).
	appendLine := makeLine(1767225699999, "same_inode_append", "only_delta")
	af, err := os.OpenFile(ipcPath, os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		st.release()
		t.Fatal(err)
	}
	if _, err := af.Write(appendLine); err != nil {
		_ = af.Close()
		st.release()
		t.Fatal(err)
	}
	_ = af.Close()
	mgr.collectCustom4CEventsLocked(jobLogsRoot, info, epoch, st)
	if len(st.events) != 10 || st.events[9].Event != "same_inode_append" ||
		st.ipcOffset != int64(len(newBuf))+int64(len(appendLine)) {
		saveLen := len(st.events)
		st.release()
		t.Fatalf("same-inode append offset handling wrong: len=%d want 10, offset=%d want %d", saveLen, st.ipcOffset, int64(len(newBuf))+int64(len(appendLine)))
	}
	st.release()
}
