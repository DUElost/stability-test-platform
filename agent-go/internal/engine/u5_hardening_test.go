package engine

import (
	"context"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

func u5Dispatch(jobID int64, hostID, serial string, token uint64) *agentv2.StageDispatchCommand {
	return &agentv2.StageDispatchCommand{
		CommandId:         "u5-" + serial,
		PlanRunId:         1,
		RootPlanRunId:     1,
		JobId:             jobID,
		HostId:            hostID,
		DeviceSerial:      serial,
		ExecutionEpoch:    1,
		LeaseFencingToken: token,
		SpecialtyKey:      "monkey",
		Steps: []*agentv2.StageStepSpec{
			{
				StepId:     "launch",
				Stage:      agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH,
				ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN,
				ActionName: "noop",
			},
		},
	}
}

func u5SamePIDs(got, want []int32) bool {
	if len(got) != len(want) {
		return false
	}
	for i := range got {
		if got[i] != want[i] {
			return false
		}
	}
	return true
}

// §4.2 U5 #1: ps -A fallback output has USER/UID in column 0; numeric UID must
// never be mistaken for a PID while legitimate `PID ARGS` layouts still parse.
func TestU5FindDeviceProcessesSkipsNumericUIDColumn(t *testing.T) {
	cases := []struct {
		name    string
		stdout  string
		pattern string
		want    []int32
	}{
		{
			name:    "ps_A_user_pid_numeric_uid_header",
			stdout:  "USER PID PPID VSZ RSS WCHAN ADDR S NAME\n10234 5678 1 0 0 0 0 S com.demo.app\n",
			pattern: "com.demo.app",
			want:    []int32{5678},
		},
		{
			name:    "ps_A_headerless_numeric_uid_then_pid",
			stdout:  "10234 5678 1 0 0 0 0 S com.demo.app\n",
			pattern: "com.demo.app",
			want:    []int32{5678},
		},
		{
			name:    "explicit_two_column_pid_args_header",
			stdout:  "PID ARGS\n5678 com.demo.app\n",
			pattern: "com.demo.app",
			want:    []int32{5678},
		},
		{
			name:    "explicit_two_column_pid_args_headerless",
			stdout:  "5678 com.demo.app\n",
			pattern: "com.demo.app",
			want:    []int32{5678},
		},
		{
			name:    "only_matching_rows_are_returned",
			stdout:  "USER PID PPID NAME\n10234 5678 1 com.demo.app\n10234 9012 1 com.other.app\n",
			pattern: "com.demo.app",
			want:    []int32{5678},
		},
		{
			name:    "header_matching_pattern_is_skipped",
			stdout:  "USER PID PPID NAME\n10234 5678 1 com.demo.app\n",
			pattern: "PID",
			want:    nil,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			adbClient := &fakeADBShell{handler: func(_ string, cmd string) (adb.ShellResult, error) {
				if !strings.HasPrefix(cmd, "ps -A") {
					t.Fatalf("unexpected adb command %q", cmd)
				}
				return adb.ShellResult{ExitCode: 0, Stdout: []byte(tc.stdout)}, nil
			}}
			pids, _, err := findDeviceProcesses(context.Background(), adbClient, "SER-U5", tc.pattern)
			if err != nil {
				t.Fatalf("findDeviceProcesses: %v", err)
			}
			if !u5SamePIDs(pids, tc.want) {
				t.Fatalf("pids = %v, want %v", pids, tc.want)
			}
		})
	}
}

// §4.2 U5 #1: stop_process must terminate the real PID from column 1 of a
// USER/PID `ps -A` fallback row, never the numeric UID in column 0.
func TestU5StopProcessUsesRealPIDFromFallbackPS(t *testing.T) {
	var killed []string
	var mu sync.Mutex
	adbClient := &fakeADBShell{handler: func(_ string, cmd string) (adb.ShellResult, error) {
		switch {
		case strings.HasPrefix(cmd, "ps -A"):
			mu.Lock()
			killSeen := len(killed) > 0
			mu.Unlock()
			if killSeen {
				return adb.ShellResult{ExitCode: 0, Stdout: []byte("USER PID PPID NAME\n")}, nil
			}
			return adb.ShellResult{
				ExitCode: 0,
				Stdout:   []byte("USER PID PPID VSZ RSS WCHAN ADDR S NAME\n10234 5678 1 0 0 0 0 S com.demo.app\n"),
			}, nil
		case strings.HasPrefix(cmd, "kill -TERM"):
			mu.Lock()
			killed = append(killed, cmd)
			mu.Unlock()
			return adb.ShellResult{ExitCode: 0}, nil
		default:
			return adb.ShellResult{ExitCode: 0}, nil
		}
	}}
	exec := NewDefaultStepExecutor(adbClient, nil, t.TempDir())
	res, err := exec.Execute(context.Background(), StepContext{
		JobInfo: JobInfo{JobID: 1, DeviceSerial: "D-U5"},
		Step:    &agentv2.StageStepSpec{ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "stop_process"},
		Params:  map[string]any{"process_name": "com.demo.app"},
	})
	if err != nil || res.ExitCode != 0 || !res.ReadbackConfirmed {
		t.Fatalf("stop_process failed: res=%+v err=%v", res, err)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(killed) != 1 || killed[0] != "kill -TERM 5678 2>/dev/null; true" {
		t.Fatalf("kill command = %v, want kill -TERM 5678 (never numeric UID 10234)", killed)
	}
}

// §4.2 U5 #1: LeaseFencingToken == 0 must fail closed at all three fences.
func TestU5ZeroLeaseFencingRejectedFailClosed(t *testing.T) {
	zeroCmd := u5Dispatch(9701, "h-u5-fence", "S-U5-FENCE-0", 0)
	if err := validateDispatch(zeroCmd, "h-u5-fence"); !errors.Is(err, ErrInvalidDispatch) {
		t.Fatalf("validateDispatch(zero lease token) = %v, want ErrInvalidDispatch", err)
	}

	exec := &funcExecutor{fn: func(_ context.Context, _ StepContext) (StepResult, error) {
		return StepResult{ExitCode: 0, LaunchVerified: true, ReadbackConfirmed: true}, nil
	}}
	mgr, err := NewManager(ManagerConfig{HostID: "h-u5-fence"}, exec, &memSink{}, newMemOutbox(), nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	if err := mgr.Dispatch(zeroCmd); !errors.Is(err, ErrInvalidDispatch) {
		t.Fatalf("Dispatch(zero lease token) = %v, want ErrInvalidDispatch", err)
	}
	if mgr.ActiveJobCount() != 0 {
		t.Fatalf("zero-token dispatch must not create active job, active=%d", mgr.ActiveJobCount())
	}

	zeroHandle := &activeJobHandle{deviceSerial: "S-U5-FENCE-0", executionEpoch: 1, curEpoch: 1, leaseFencingToken: 0}
	if err := checkFencing(zeroHandle, "S-U5-FENCE-0", 1, 0); !errors.Is(err, ErrStaleFencing) {
		t.Fatalf("checkFencing(active token 0, incoming 0) = %v, want ErrStaleFencing", err)
	}
	if err := checkFencing(zeroHandle, "S-U5-FENCE-0", 1, 7); !errors.Is(err, ErrStaleFencing) {
		t.Fatalf("checkFencing(active token 0, incoming 7) = %v, want ErrStaleFencing", err)
	}
	liveHandle := &activeJobHandle{deviceSerial: "S-U5-FENCE-1", executionEpoch: 1, curEpoch: 1, leaseFencingToken: 7}
	if err := checkFencing(liveHandle, "S-U5-FENCE-1", 1, 0); !errors.Is(err, ErrStaleFencing) {
		t.Fatalf("checkFencing(active token 7, incoming 0) = %v, want ErrStaleFencing", err)
	}
	if err := checkFencing(liveHandle, "S-U5-FENCE-1", 1, 7); err != nil {
		t.Fatalf("checkFencing(positive matching token) = %v, want nil", err)
	}

	mgr.activeJobs[9702] = &activeJobHandle{
		jobID: 9702, deviceSerial: "S-U5-FENCE-2", executionEpoch: 1, curEpoch: 1,
		leaseFencingToken: 7, resumeWait: map[string]chan resumeOutcome{},
	}
	if err := mgr.HandleResumeResponse(&agentv2.JobResumeResponse{
		RequestId: "req-zero", JobId: 9702, Granted: true, GrantedExecutionEpoch: 2, LeaseFencingToken: 0,
	}); !errors.Is(err, ErrStaleFencing) {
		t.Fatalf("HandleResumeResponse(zero response token) = %v, want ErrStaleFencing", err)
	}
	if cur := mgr.activeJobs[9702].currentEpoch(); cur != 1 {
		t.Fatalf("zero-token resume response must not advance epoch, got %d", cur)
	}

	mgr.activeJobs[9703] = &activeJobHandle{
		jobID: 9703, deviceSerial: "S-U5-FENCE-3", executionEpoch: 1, curEpoch: 1,
		leaseFencingToken: 0, resumeWait: map[string]chan resumeOutcome{},
	}
	if err := mgr.HandleResumeResponse(&agentv2.JobResumeResponse{
		RequestId: "req-zero-active", JobId: 9703, Granted: true, GrantedExecutionEpoch: 2, LeaseFencingToken: 0,
	}); !errors.Is(err, ErrStaleFencing) {
		t.Fatalf("HandleResumeResponse(active token 0) = %v, want ErrStaleFencing", err)
	}

	mgr.activeJobs[9704] = &activeJobHandle{
		jobID: 9704, deviceSerial: "S-U5-FENCE-4", executionEpoch: 1, curEpoch: 1,
		leaseFencingToken: 7, resumeWait: map[string]chan resumeOutcome{},
	}
	if err := mgr.HandleResumeResponse(&agentv2.JobResumeResponse{
		RequestId: "req-ok", JobId: 9704, Granted: true, GrantedExecutionEpoch: 2, LeaseFencingToken: 7,
	}); err != nil {
		t.Fatalf("HandleResumeResponse(positive matching token) = %v, want nil", err)
	}
}

type u5Outbox struct {
	mu       sync.Mutex
	failLeft int
	failAll  bool
	err      error
	calls    int
	reports  []*agentv2.JobCompletionReport
}

func (o *u5Outbox) EnqueueAndNotify(rep *agentv2.JobCompletionReport) (*agentv2.JobCompletionReport, error) {
	o.mu.Lock()
	defer o.mu.Unlock()
	o.calls++
	if o.failAll || o.failLeft > 0 {
		if o.failLeft > 0 {
			o.failLeft--
		}
		return nil, o.err
	}
	o.reports = append(o.reports, rep)
	return rep, nil
}

func (o *u5Outbox) snapshot() (int, int) {
	o.mu.Lock()
	defer o.mu.Unlock()
	return o.calls, len(o.reports)
}

type u5ErrRecord struct {
	jobID int64
	stage string
	err   error
}

type u5ErrSink struct {
	mu   sync.Mutex
	recs []u5ErrRecord
}

func (s *u5ErrSink) record(jobID int64, stage string, err error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.recs = append(s.recs, u5ErrRecord{jobID: jobID, stage: stage, err: err})
}

func (s *u5ErrSink) byStage(stage string) []u5ErrRecord {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]u5ErrRecord, 0, len(s.recs))
	for _, rec := range s.recs {
		if rec.stage == stage {
			out = append(out, rec)
		}
	}
	return out
}

func u5SuccessExecutor() *funcExecutor {
	return &funcExecutor{fn: func(_ context.Context, _ StepContext) (StepResult, error) {
		return StepResult{ExitCode: 0, LaunchVerified: true, ReadbackConfirmed: true}, nil
	}}
}

// §4.2 U5 #1: outbox enqueue failures are retried with a bounded, shutdown-aware
// policy and never silently discard the terminal report.
func TestU5TerminalOutboxEnqueueFailureBoundedRetry(t *testing.T) {
	t.Run("transient_failure_recovers_within_bound", func(t *testing.T) {
		ob := &u5Outbox{failLeft: 2, err: errors.New("simulated ENOSPC")}
		sink := &u5ErrSink{}
		mgr, err := NewManager(
			ManagerConfig{HostID: "h-u5-ob", OnError: sink.record},
			u5SuccessExecutor(), &memSink{}, ob, nil, nil,
		)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(u5Dispatch(9711, "h-u5-ob", "S-U5-OB-1", 7)); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		mgr.Wait()

		calls, stored := ob.snapshot()
		if calls != 3 || stored != 1 {
			t.Fatalf("outbox calls=%d stored=%d, want 3 calls and 1 stored report", calls, stored)
		}
		if len(sink.byStage("outbox_enqueue")) < 2 {
			t.Fatalf("expected explicit outbox_enqueue error records for failed attempts, got %+v", sink.recs)
		}
		if got := sink.byStage("outbox_enqueue_exhausted"); len(got) != 0 {
			t.Fatalf("successful retry must not emit exhaustion signal, got %+v", got)
		}
		if mgr.ActiveJobCount() != 0 {
			t.Fatalf("active job registration not released after persisted retry: %d", mgr.ActiveJobCount())
		}
	})

	t.Run("exhausted_retries_surface_clear_failure_signal", func(t *testing.T) {
		ob := &u5Outbox{failAll: true, err: errors.New("simulated ENOSPC disk full")}
		sink := &u5ErrSink{}
		mgr, err := NewManager(
			ManagerConfig{HostID: "h-u5-ob-2", OnError: sink.record},
			u5SuccessExecutor(), &memSink{}, ob, nil, nil,
		)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		start := time.Now()
		if err := mgr.Dispatch(u5Dispatch(9712, "h-u5-ob-2", "S-U5-OB-2", 7)); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		mgr.Wait()
		elapsed := time.Since(start)

		calls, stored := ob.snapshot()
		if calls != terminalOutboxMaxAttempts {
			t.Fatalf("outbox calls = %d, want bounded %d attempts", calls, terminalOutboxMaxAttempts)
		}
		if stored != 0 {
			t.Fatalf("expected no persisted report, got %d", stored)
		}
		if elapsed > 3*time.Second {
			t.Fatalf("bounded retries took too long: %s", elapsed)
		}
		exh := sink.byStage("outbox_enqueue_exhausted")
		if len(exh) != 1 {
			t.Fatalf("expected 1 outbox_enqueue_exhausted signal, got %+v", exh)
		}
		if !errors.Is(exh[0].err, ErrTerminalReportNotPersisted) {
			t.Fatalf("exhaustion error = %v, want ErrTerminalReportNotPersisted", exh[0].err)
		}
		if !strings.Contains(exh[0].err.Error(), "simulated ENOSPC disk full") {
			t.Fatalf("exhaustion error must retain underlying cause, got %v", exh[0].err)
		}
		if mgr.ActiveJobCount() != 0 {
			t.Fatalf("active job registration not released after exhaustion: %d", mgr.ActiveJobCount())
		}
	})

	t.Run("shutdown_cancels_retry_wait_without_blocking", func(t *testing.T) {
		ob := &u5Outbox{failAll: true, err: errors.New("simulated ENOSPC disk full")}
		sink := &u5ErrSink{}
		firstFailure := make(chan struct{}, 1)
		var once sync.Once
		mgr, err := NewManager(
			ManagerConfig{
				HostID: "h-u5-ob-3",
				OnError: func(jobID int64, stage string, err error) {
					sink.record(jobID, stage, err)
					if stage == "outbox_enqueue" {
						once.Do(func() { firstFailure <- struct{}{} })
					}
				},
			},
			u5SuccessExecutor(), &memSink{}, ob, nil, nil,
		)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(u5Dispatch(9713, "h-u5-ob-3", "S-U5-OB-3", 7)); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		select {
		case <-firstFailure:
		case <-time.After(2 * time.Second):
			t.Fatalf("timed out waiting for first outbox_enqueue failure record")
		}

		shutCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		start := time.Now()
		if err := mgr.Shutdown(shutCtx); err != nil {
			t.Fatalf("Shutdown: %v", err)
		}
		if elapsed := time.Since(start); elapsed > time.Second {
			t.Fatalf("Shutdown blocked on outbox retry wait: %s", elapsed)
		}

		calls, _ := ob.snapshot()
		if calls != 1 {
			t.Fatalf("outbox calls after shutdown-cancelled retry = %d, want 1", calls)
		}
		exh := sink.byStage("outbox_enqueue_exhausted")
		if len(exh) != 1 || !errors.Is(exh[0].err, ErrTerminalReportNotPersisted) {
			t.Fatalf("expected shutdown-aborted exhaustion signal wrapping ErrTerminalReportNotPersisted, got %+v", exh)
		}
		if mgr.ActiveJobCount() != 0 {
			t.Fatalf("active job registration not released after shutdown abort: %d", mgr.ActiveJobCount())
		}
	})
}
