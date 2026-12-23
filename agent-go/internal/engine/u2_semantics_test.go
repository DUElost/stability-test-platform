package engine

import (
	"context"
	"errors"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
	"unicode/utf8"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats.go/jetstream"
	"google.golang.org/protobuf/proto"
)

func u2FlashStep(stepID string) *agentv2.StageStepSpec {
	return &agentv2.StageStepSpec{
		StepId:     stepID,
		Stage:      agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH,
		ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT,
		ActionName: "flash_firmware",
	}
}

// ── §4.2 U2 #1: Stage 5A NOT_EXECUTED vs INCOMPLETE ─────────────────────────

func TestU2Stage5ANotExecutedSemantics(t *testing.T) {
	t.Run("force_true_without_5a_step_yields_not_executed", func(t *testing.T) {
		inLoop := make(chan struct{})
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Step.GetStepId() == "s2" {
				select {
				case <-inLoop:
				default:
					close(inLoop)
				}
				<-ctx.Done()
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			}
			return StepResult{ExitCode: 0}, nil
		}}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{HostID: "h-u2-5a-force"}, exec, &memSink{}, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-5a-force", PlanRunId: 1, RootPlanRunId: 1, JobId: 8101,
			HostId: "h-u2-5a-force", DeviceSerial: "S-5A-FORCE", ExecutionEpoch: 1, LeaseFencingToken: 41,
			SpecialtyKey: "monkey",
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s2", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_setup"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		<-inLoop

		if err := mgr.HandleAbort(&agentv2.AbortCommand{
			JobId: 8101, DeviceSerial: "S-5A-FORCE", ExecutionEpoch: 1, LeaseFencingToken: 41,
			Force: true, SkipDisarm: false, Reason: "u2_force",
		}); err != nil {
			t.Fatalf("HandleAbort: %v", err)
		}
		rep := ob.waitReport(t, 2*time.Second)
		mgr.Wait()

		if len(rep.GetDisarmResults()) != 1 ||
			rep.GetDisarmResults()[0].GetObligationFamily() != FamilyMonkey ||
			rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_NOT_EXECUTED {
			t.Fatalf("force=true without 5A step must report NOT_EXECUTED, got %v", rep.GetDisarmResults())
		}
	})

	t.Run("shutdown_without_5a_step_yields_not_executed", func(t *testing.T) {
		inLoop := make(chan struct{})
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			switch sctx.Step.GetStepId() {
			case "s3":
				return StepResult{ExitCode: 0, LaunchVerified: true}, nil
			case "s4a":
				select {
				case <-inLoop:
				default:
					close(inLoop)
				}
				<-ctx.Done()
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			default:
				return StepResult{ExitCode: 0}, nil
			}
		}}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{HostID: "h-u2-5a-shut"}, exec, &memSink{}, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-5a-shut", PlanRunId: 1, RootPlanRunId: 1, JobId: 8102,
			HostId: "h-u2-5a-shut", DeviceSerial: "S-5A-SHUT", ExecutionEpoch: 1, LeaseFencingToken: 42,
			SpecialtyKey: "monkey", EffectiveDurationSeconds: 30,
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s3", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
				{StepId: "s4a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "probe_process"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		<-inLoop

		shutCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		if err := mgr.Shutdown(shutCtx); err != nil {
			t.Fatalf("Shutdown: %v", err)
		}
		rep := ob.waitReport(t, 2*time.Second)
		mgr.Wait()

		if len(rep.GetDisarmResults()) != 1 ||
			rep.GetDisarmResults()[0].GetObligationFamily() != FamilyMonkey ||
			rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_NOT_EXECUTED {
			t.Fatalf("Shutdown without 5A step must report NOT_EXECUTED, got %v", rep.GetDisarmResults())
		}
	})
}

// ── §4.2 U2 #2: hung NATS sink + shutdown must still persist terminal outbox ─

type u2HungSink struct {
	memSink
	hangProgress bool
	hangHealth   bool
	blocked      chan string
}

func newU2HungSink(hangProgress, hangHealth bool) *u2HungSink {
	return &u2HungSink{
		hangProgress: hangProgress,
		hangHealth:   hangHealth,
		blocked:      make(chan string, 16),
	}
}

func (s *u2HungSink) block(ctx context.Context, label string) error {
	select {
	case s.blocked <- label:
	default:
	}
	// Model a NATS client call stalled far beyond the 5s publish timeout.
	timer := time.NewTimer(6 * time.Second)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return errors.New("hung sink did not observe context cancellation")
	}
}

func (s *u2HungSink) PutJobProgress(ctx context.Context, ev *agentv2.StageProgressEvent) (uint64, error) {
	if s.hangProgress {
		return 0, s.block(ctx, "kv_progress")
	}
	return s.memSink.PutJobProgress(ctx, ev)
}

func (s *u2HungSink) PublishEventEnvelope(ctx context.Context, subject, msgID string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	if s.hangHealth {
		if p, ok := env.Payload.(*agentv2.Envelope_CollectorHealth); ok && p.CollectorHealth != nil {
			return nil, s.block(ctx, "collector_health")
		}
	}
	return s.memSink.PublishEventEnvelope(ctx, subject, msgID, env)
}

func (s *u2HungSink) waitBlocked(t *testing.T, label string) {
	t.Helper()
	select {
	case got := <-s.blocked:
		if got != label {
			t.Fatalf("hung sink blocked on %q, want %q", got, label)
		}
	case <-time.After(2 * time.Second):
		t.Fatalf("timed out waiting for hung sink to block on %q", label)
	}
}

func u2ShutdownWithinGrace(t *testing.T, mgr *Manager, grace time.Duration) error {
	t.Helper()
	shutCtx, cancel := context.WithTimeout(context.Background(), grace)
	defer cancel()
	return mgr.Shutdown(shutCtx)
}

type u2HealthRunCollector struct{}

func (u2HealthRunCollector) FreezeBaseline(_ context.Context, _ JobInfo) (int64, error) {
	return time.Now().UnixMilli(), nil
}

func (u2HealthRunCollector) Run(
	ctx context.Context,
	_ JobInfo,
	emitHealth func(*agentv2.CollectorHealthReport),
	_ func(*agentv2.LogOccurrenceSummary),
) error {
	if emitHealth != nil {
		emitHealth(&agentv2.CollectorHealthReport{
			Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK,
			Detail: "u2_hung_health",
		})
	}
	<-ctx.Done()
	return nil
}

func (u2HealthRunCollector) FlushFinal(_ context.Context, _ JobInfo) (CollectorWatermark, error) {
	return CollectorWatermark{Complete: false}, nil
}

type u2FlushHealthCollector struct {
	mu         sync.Mutex
	emitHealth func(*agentv2.CollectorHealthReport)
}

func (c *u2FlushHealthCollector) SetEmitters(
	emitHealth func(*agentv2.CollectorHealthReport),
	_ func(*agentv2.LogOccurrenceSummary),
) {
	c.mu.Lock()
	c.emitHealth = emitHealth
	c.mu.Unlock()
}

func (c *u2FlushHealthCollector) FreezeBaseline(_ context.Context, _ JobInfo) (int64, error) {
	return time.Now().UnixMilli(), nil
}

func (c *u2FlushHealthCollector) Run(
	ctx context.Context,
	_ JobInfo,
	_ func(*agentv2.CollectorHealthReport),
	_ func(*agentv2.LogOccurrenceSummary),
) error {
	<-ctx.Done()
	return nil
}

func (c *u2FlushHealthCollector) FlushFinal(ctx context.Context, _ JobInfo) (CollectorWatermark, error) {
	c.mu.Lock()
	emit := c.emitHealth
	c.mu.Unlock()
	if emit != nil {
		emit(&agentv2.CollectorHealthReport{
			Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK,
			Detail: "u2_flush_health",
		})
	}
	if err := ctx.Err(); err != nil {
		return CollectorWatermark{Complete: false}, err
	}
	return CollectorWatermark{Complete: true}, nil
}

func TestU2HungNATSSinkShutdownPersistsTerminalOutbox(t *testing.T) {
	t.Run("emit_progress_hung_nats_shutdown_flushes_outbox", func(t *testing.T) {
		sink := newU2HungSink(true, false)
		ob := newMemOutbox()
		exec := &funcExecutor{fn: func(ctx context.Context, _ StepContext) (StepResult, error) {
			if ctx.Err() != nil {
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			}
			return StepResult{ExitCode: 0, LaunchVerified: true}, nil
		}}
		mgr, err := NewManager(ManagerConfig{HostID: "h-u2-hung-prog"}, exec, sink, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-hung-prog", PlanRunId: 1, RootPlanRunId: 1, JobId: 8201,
			HostId: "h-u2-hung-prog", DeviceSerial: "S-HUNG-PROG", ExecutionEpoch: 1, LeaseFencingToken: 51,
			SpecialtyKey: "monkey", EffectiveDurationSeconds: 300,
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s3", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		sink.waitBlocked(t, "kv_progress")

		if err := u2ShutdownWithinGrace(t, mgr, 400*time.Millisecond); err != nil {
			t.Fatalf("Shutdown within grace failed: %v", err)
		}
		rep := ob.waitReport(t, 2*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED || rep.GetTerminationReason() != "agent_shutdown" {
			t.Fatalf("unexpected shutdown report: status=%v reason=%q", rep.GetTerminalStatus(), rep.GetTerminationReason())
		}
	})

	t.Run("collector_run_health_hung_nats_shutdown_flushes_outbox", func(t *testing.T) {
		sink := newU2HungSink(false, true)
		ob := newMemOutbox()
		exec := &funcExecutor{fn: func(_ context.Context, _ StepContext) (StepResult, error) {
			return StepResult{ExitCode: 0, LaunchVerified: true, ActivePID: 77}, nil
		}}
		mgr, err := NewManager(ManagerConfig{HostID: "h-u2-hung-health"}, exec, sink, ob,
			func(_ JobInfo) LogCollector { return u2HealthRunCollector{} }, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-hung-health", PlanRunId: 1, RootPlanRunId: 1, JobId: 8202,
			HostId: "h-u2-hung-health", DeviceSerial: "S-HUNG-HEALTH", ExecutionEpoch: 1, LeaseFencingToken: 52,
			SpecialtyKey: "monkey", EffectiveDurationSeconds: 300,
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s3", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		sink.waitBlocked(t, "collector_health")

		if err := u2ShutdownWithinGrace(t, mgr, 400*time.Millisecond); err != nil {
			t.Fatalf("Shutdown within grace failed: %v", err)
		}
		rep := ob.waitReport(t, 2*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED || rep.GetTerminationReason() != "agent_shutdown" {
			t.Fatalf("unexpected shutdown report: status=%v reason=%q", rep.GetTerminalStatus(), rep.GetTerminationReason())
		}
	})

	t.Run("collector_flush_health_hung_nats_shutdown_flushes_outbox", func(t *testing.T) {
		sink := newU2HungSink(false, true)
		ob := newMemOutbox()
		exec := &funcExecutor{fn: func(_ context.Context, _ StepContext) (StepResult, error) {
			return StepResult{ExitCode: 0, LaunchVerified: true}, nil
		}}
		mgr, err := NewManager(ManagerConfig{HostID: "h-u2-hung-flush"}, exec, sink, ob,
			func(_ JobInfo) LogCollector { return &u2FlushHealthCollector{} }, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-hung-flush", PlanRunId: 1, RootPlanRunId: 1, JobId: 8203,
			HostId: "h-u2-hung-flush", DeviceSerial: "S-HUNG-FLUSH", ExecutionEpoch: 1, LeaseFencingToken: 53,
			SpecialtyKey: "monkey",
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s3", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		sink.waitBlocked(t, "collector_health")

		if err := u2ShutdownWithinGrace(t, mgr, 400*time.Millisecond); err != nil {
			t.Fatalf("Shutdown within grace failed: %v", err)
		}
		rep := ob.waitReport(t, 2*time.Second)
		mgr.Wait()
		if rep == nil {
			t.Fatalf("expected terminal report in outbox")
		}
		if rep.GetLogStreamComplete() {
			t.Fatalf("FlushFinal interrupted by shutdown must not report log_stream_complete=true")
		}
	})

	t.Run("cleanup_5c_bounded_by_shutdown_and_flushes_outbox", func(t *testing.T) {
		cleanupStarted := make(chan struct{})
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Step.GetStepId() == "s5c" {
				close(cleanupStarted)
				<-ctx.Done()
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			}
			return StepResult{ExitCode: 0, LaunchVerified: true}, nil
		}}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{HostID: "h-u2-5c"}, exec, &memSink{}, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-5c", PlanRunId: 1, RootPlanRunId: 1, JobId: 8204,
			HostId: "h-u2-5c", DeviceSerial: "S-5C", ExecutionEpoch: 1, LeaseFencingToken: 54,
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s3", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
				{StepId: "s5c", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5C_CLEANUP, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		<-cleanupStarted

		if err := u2ShutdownWithinGrace(t, mgr, 400*time.Millisecond); err != nil {
			t.Fatalf("Shutdown within grace failed: %v", err)
		}
		rep := ob.waitReport(t, 2*time.Second)
		mgr.Wait()
		if rep == nil {
			t.Fatalf("expected terminal report in outbox")
		}
	})
}

// ── §4.2 U2 #3: 4A check_boot_completed 1800s restart budget ────────────────

type u2FakeClock struct {
	mu  sync.Mutex
	now time.Time
}

func (c *u2FakeClock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.now
}

func (c *u2FakeClock) Set(t time.Time) {
	c.mu.Lock()
	c.now = t
	c.mu.Unlock()
}

func TestU2Monitor4ABootCompletedRestartBudget(t *testing.T) {
	base := time.Unix(1700000000, 0)
	clock := &u2FakeClock{now: base}
	ticks := make(chan time.Time)
	var seenInterval atomic.Int64
	var bootCalls atomic.Int32
	bootEntered := make(chan struct{})
	releaseCheck := make(chan struct{})

	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		if NormalizeActionName(sctx.Step.GetActionName()) == "check_boot_completed" {
			bootCalls.Add(1)
			bootEntered <- struct{}{}
			<-releaseCheck
			return StepResult{ExitCode: 1, Stdout: "0", Message: "boot_completed=0"}, nil
		}
		return StepResult{ExitCode: 0, LaunchVerified: true}, nil
	}}
	ob := newMemOutbox()
	mgr, err := NewManager(ManagerConfig{
		HostID:                     "h-u2-boot",
		DefaultMonitorInterval:     15 * time.Second,
		RequireBootCompleted4A:     true,
		BootCompletedRestartBudget: DefaultBootCompletedRestartBudget,
		Clock:                      clock.Now,
	}, exec, &memSink{}, ob, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	mgr.newTicker = func(d time.Duration) (<-chan time.Time, func()) {
		seenInterval.Store(int64(d))
		return ticks, func() {}
	}

	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "u2-boot", PlanRunId: 1, RootPlanRunId: 1, JobId: 8301,
		HostId: "h-u2-boot", DeviceSerial: "S-BOOT-U2", ExecutionEpoch: 1, LeaseFencingToken: 61,
		SpecialtyKey: "monkey", EffectiveDurationSeconds: 3600,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "s3", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}

	sendTick := func() {
		select {
		case ticks <- clock.Now():
		case <-time.After(time.Second):
			t.Fatalf("4A monitor stopped before 1800s boot restart budget elapsed (bootCalls=%d)", bootCalls.Load())
		}
	}

	// Round 1 at t=0. The clock is only moved while the boot-check executor is
	// paused at bootEntered, i.e. after the previous cycle's recordBootFailure
	// has read the clock and before the current cycle reads it.
	<-bootEntered
	clock.Set(base)
	releaseCheck <- struct{}{}

	// Six more rounds at +15s each: 6×15s = 90s of consecutive unready device
	// must be tolerated (old 3×15s streak killed the job at 45s).
	for round := 1; round <= 6; round++ {
		sendTick()
		<-bootEntered
		clock.Set(base.Add(time.Duration(round) * 15 * time.Second))
		releaseCheck <- struct{}{}
	}

	// Barrier: wait until the 7th failure has been evaluated (monitor back at
	// select) and the 8th check is paused before deciding its clock value.
	sendTick()
	<-bootEntered
	if got := bootCalls.Load(); got != 8 {
		t.Fatalf("boot check count = %d, want 7 evaluated + 1 pending", got)
	}
	select {
	case rep := <-ob.ch:
		t.Fatalf("job failed inside the 1800s restart budget: %+v", rep)
	default:
	}
	if mgr.ActiveJobCount() != 1 {
		t.Fatalf("expected job still active after 90s unready window, active=%d", mgr.ActiveJobCount())
	}

	// Cross the virtual 1800s budget (1801s since the first unready sample).
	clock.Set(base.Add(DefaultBootCompletedRestartBudget + time.Second))
	releaseCheck <- struct{}{}

	rep := ob.waitReport(t, 2*time.Second)
	mgr.Wait()
	if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_FAILED {
		t.Fatalf("expected FAILED after exceeding 1800s boot restart budget, got %v (reason=%s)", rep.GetTerminalStatus(), rep.GetTerminationReason())
	}
	if !strings.Contains(rep.GetTerminationReason(), "boot_completed_not_ready") {
		t.Fatalf("unexpected termination reason %q", rep.GetTerminationReason())
	}
	if got := time.Duration(seenInterval.Load()); got != 15*time.Second {
		t.Fatalf("monitor ticker interval = %v, want 15s", got)
	}
}

// ── §4.2 U2 #4: Stage 1 flash lane queue vs critical-section cancel split ───

// u2BlockingSkippedSink pauses the Stage 1 init_return_check SKIPPED progress
// publish so a test can deterministically land an abort during the skip, before
// any flash critical-section step starts.
type u2BlockingSkippedSink struct {
	memSink
	skipped chan struct{}
	release chan struct{}
}

func (s *u2BlockingSkippedSink) PutJobProgress(ctx context.Context, ev *agentv2.StageProgressEvent) (uint64, error) {
	if ev.GetOutcome() == agentv2.StageExecutionOutcome_STAGE_OUTCOME_SKIPPED && ev.GetStepId() == "init_return_check" {
		select {
		case <-s.skipped:
		default:
			close(s.skipped)
		}
		<-s.release
	}
	return s.memSink.PutJobProgress(ctx, ev)
}

func TestU2Stage1FlashLaneQueueAndCriticalSectionAbort(t *testing.T) {
	t.Run("queued_flash_acquire_cancels_on_graceful_abort", func(t *testing.T) {
		startedA := make(chan struct{})
		releaseA := make(chan struct{})
		var ranB atomic.Bool
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			if sctx.JobInfo.JobID == 8401 {
				select {
				case <-startedA:
				default:
					close(startedA)
				}
				<-releaseA
				return StepResult{ExitCode: 0}, nil
			}
			ranB.Store(true)
			return StepResult{ExitCode: 0}, nil
		}}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{HostID: "h-u2-lane-q", FlashKLaneLimit: 1}, exec, &memSink{}, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-lane-a", PlanRunId: 1, RootPlanRunId: 1, JobId: 8401,
			HostId: "h-u2-lane-q", DeviceSerial: "S-LANE-A", ExecutionEpoch: 1, LeaseFencingToken: 71,
			Steps: []*agentv2.StageStepSpec{u2FlashStep("flash-a")},
		}); err != nil {
			t.Fatalf("Dispatch A: %v", err)
		}
		<-startedA

		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-lane-b", PlanRunId: 1, RootPlanRunId: 1, JobId: 8402,
			HostId: "h-u2-lane-q", DeviceSerial: "S-LANE-B", ExecutionEpoch: 1, LeaseFencingToken: 72,
			Steps: []*agentv2.StageStepSpec{u2FlashStep("flash-b")},
		}); err != nil {
			t.Fatalf("Dispatch B: %v", err)
		}
		if err := mgr.HandleAbort(&agentv2.AbortCommand{
			JobId: 8402, DeviceSerial: "S-LANE-B", ExecutionEpoch: 1, LeaseFencingToken: 72,
			Force: false, Reason: "user_stop",
		}); err != nil {
			t.Fatalf("HandleAbort(B): %v", err)
		}

		repB := ob.waitReport(t, 2*time.Second)
		if repB.GetJobId() != 8402 {
			t.Fatalf("expected queued job 8402 to finish first, got report for job %d", repB.GetJobId())
		}
		if repB.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED {
			t.Fatalf("queued job status = %v, want ABORTED", repB.GetTerminalStatus())
		}
		if ranB.Load() {
			t.Fatalf("queued flash job 8402 must not execute its flash step after graceful abort")
		}
		if mgr.ActiveJobCount() != 1 {
			t.Fatalf("lane holder 8401 must stay active while releasing, active=%d", mgr.ActiveJobCount())
		}

		close(releaseA)
		repA := ob.waitReport(t, 2*time.Second)
		mgr.Wait()
		if repA.GetJobId() != 8401 || repA.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
			t.Fatalf("lane holder report unexpected: job=%d status=%v", repA.GetJobId(), repA.GetTerminalStatus())
		}
	})

	t.Run("running_flash_ignores_graceful_abort_until_completion", func(t *testing.T) {
		started := make(chan struct{})
		release := make(chan struct{})
		ctxErrCh := make(chan error, 1)
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Step.GetStepId() == "flash" {
				close(started)
				<-release
				ctxErrCh <- ctx.Err()
				return StepResult{ExitCode: 0, Message: "flash_done"}, nil
			}
			return StepResult{ExitCode: 0}, nil
		}}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{HostID: "h-u2-lane-run"}, exec, &memSink{}, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-flash-run", PlanRunId: 1, RootPlanRunId: 1, JobId: 8411,
			HostId: "h-u2-lane-run", DeviceSerial: "S-FLASH-RUN", ExecutionEpoch: 1, LeaseFencingToken: 73,
			Steps: []*agentv2.StageStepSpec{u2FlashStep("flash")},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		<-started

		if err := mgr.HandleAbort(&agentv2.AbortCommand{
			JobId: 8411, DeviceSerial: "S-FLASH-RUN", ExecutionEpoch: 1, LeaseFencingToken: 73,
			Force: false, Reason: "user_stop",
		}); err != nil {
			t.Fatalf("HandleAbort: %v", err)
		}
		select {
		case rep := <-ob.ch:
			t.Fatalf("job completed before flash critical section finished: %+v", rep)
		default:
		}

		close(release)
		if err := <-ctxErrCh; err != nil {
			t.Fatalf("force=false abort cancelled flash critical section context: %v", err)
		}
		rep := ob.waitReport(t, 2*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED {
			t.Fatalf("terminal status = %v, want ABORTED", rep.GetTerminalStatus())
		}
		if len(rep.GetDisarmResults()) != 1 ||
			rep.GetDisarmResults()[0].GetObligationFamily() != FamilyFlashIntegrity ||
			rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
			t.Fatalf("flash_integrity = %v, want CONFIRMED after completed flash critical section", rep.GetDisarmResults())
		}
	})

	t.Run("running_flash_cancelled_by_force_abort", func(t *testing.T) {
		started := make(chan struct{})
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Step.GetStepId() == "flash" {
				close(started)
				<-ctx.Done()
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			}
			return StepResult{ExitCode: 0}, nil
		}}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{HostID: "h-u2-lane-force"}, exec, &memSink{}, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-flash-force", PlanRunId: 1, RootPlanRunId: 1, JobId: 8421,
			HostId: "h-u2-lane-force", DeviceSerial: "S-FLASH-FORCE", ExecutionEpoch: 1, LeaseFencingToken: 74,
			Steps: []*agentv2.StageStepSpec{u2FlashStep("flash")},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		<-started

		if err := mgr.HandleAbort(&agentv2.AbortCommand{
			JobId: 8421, DeviceSerial: "S-FLASH-FORCE", ExecutionEpoch: 1, LeaseFencingToken: 74,
			Force: true, SkipDisarm: false, DisarmTimeoutSeconds: 1, Reason: "urgent_stop",
		}); err != nil {
			t.Fatalf("HandleAbort: %v", err)
		}
		rep := ob.waitReport(t, 2*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED {
			t.Fatalf("terminal status = %v, want ABORTED", rep.GetTerminalStatus())
		}
		if len(rep.GetDisarmResults()) != 1 ||
			rep.GetDisarmResults()[0].GetObligationFamily() != FamilyFlashIntegrity ||
			rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE {
			t.Fatalf("force=true interrupted flash_integrity = %v, want INCOMPLETE", rep.GetDisarmResults())
		}
	})

	t.Run("shutdown_respects_flash_critical_section_within_grace", func(t *testing.T) {
		started := make(chan struct{})
		release := make(chan struct{})
		ctxErrCh := make(chan error, 1)
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Step.GetStepId() == "flash" {
				close(started)
				<-release
				ctxErrCh <- ctx.Err()
				return StepResult{ExitCode: 0}, nil
			}
			return StepResult{ExitCode: 0}, nil
		}}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{HostID: "h-u2-lane-shut"}, exec, &memSink{}, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-flash-shut", PlanRunId: 1, RootPlanRunId: 1, JobId: 8431,
			HostId: "h-u2-lane-shut", DeviceSerial: "S-FLASH-SHUT", ExecutionEpoch: 1, LeaseFencingToken: 75,
			Steps: []*agentv2.StageStepSpec{u2FlashStep("flash")},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		<-started

		shutErr := make(chan error, 1)
		shutCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		go func() { shutErr <- mgr.Shutdown(shutCtx) }()
		<-mgr.mainRootCtx.Done()
		select {
		case err := <-ctxErrCh:
			t.Fatalf("flash context ended before critical section release: %v", err)
		default:
		}

		close(release)
		if err := <-ctxErrCh; err != nil {
			t.Fatalf("Shutdown cancelled running flash critical section instead of respecting grace: %v", err)
		}
		if err := <-shutErr; err != nil {
			t.Fatalf("Shutdown: %v", err)
		}
		rep := ob.waitReport(t, 2*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED || rep.GetTerminationReason() != "agent_shutdown" {
			t.Fatalf("unexpected shutdown report: status=%v reason=%q", rep.GetTerminalStatus(), rep.GetTerminationReason())
		}
		if len(rep.GetDisarmResults()) != 1 ||
			rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
			t.Fatalf("flash_integrity = %v, want CONFIRMED after graceful shutdown respected flash", rep.GetDisarmResults())
		}
	})

	t.Run("shutdown_grace_expiry_aborts_flash_and_persists_incomplete_report", func(t *testing.T) {
		started := make(chan struct{})
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Step.GetStepId() == "flash" {
				close(started)
				<-ctx.Done()
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			}
			return StepResult{ExitCode: 0}, nil
		}}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{HostID: "h-u2-lane-shut2"}, exec, &memSink{}, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-flash-shut2", PlanRunId: 1, RootPlanRunId: 1, JobId: 8432,
			HostId: "h-u2-lane-shut2", DeviceSerial: "S-FLASH-SHUT2", ExecutionEpoch: 1, LeaseFencingToken: 76,
			Steps: []*agentv2.StageStepSpec{u2FlashStep("flash")},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		<-started

		shutCtx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
		defer cancel()
		err = mgr.Shutdown(shutCtx)
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("Shutdown overrunning grace must return DeadlineExceeded while flash is still running, got %v", err)
		}
		rep := ob.waitReport(t, 2*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED || rep.GetTerminationReason() != "agent_shutdown" {
			t.Fatalf("unexpected shutdown report: status=%v reason=%q", rep.GetTerminalStatus(), rep.GetTerminationReason())
		}
		if len(rep.GetDisarmResults()) != 1 ||
			rep.GetDisarmResults()[0].GetObligationFamily() != FamilyFlashIntegrity ||
			rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE {
			t.Fatalf("grace-expired flash_integrity = %v, want INCOMPLETE debt + terminal report in outbox", rep.GetDisarmResults())
		}
	})

	t.Run("graceful_abort_during_init_return_check_skip_leaves_no_flash_integrity_debt", func(t *testing.T) {
		var flashRan atomic.Bool
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Step.GetStepId() == "flash-step" {
				flashRan.Store(true)
			}
			return StepResult{ExitCode: 0}, nil
		}}
		sink := &u2BlockingSkippedSink{
			skipped: make(chan struct{}),
			release: make(chan struct{}),
		}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{HostID: "h-u2-pre-critical"}, exec, sink, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		initCheck := &agentv2.StageStepSpec{
			StepId:     "init_return_check",
			Stage:      agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH,
			ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT,
			ActionName: "init_return_check",
		}
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-flash-pre-critical", PlanRunId: 1, RootPlanRunId: 1, JobId: 8441,
			HostId: "h-u2-pre-critical", DeviceSerial: "S-FLASH-PRE", ExecutionEpoch: 1, LeaseFencingToken: 77,
			Steps: []*agentv2.StageStepSpec{initCheck, u2FlashStep("flash-step")},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		<-sink.skipped

		if err := mgr.HandleAbort(&agentv2.AbortCommand{
			JobId: 8441, DeviceSerial: "S-FLASH-PRE", ExecutionEpoch: 1, LeaseFencingToken: 77,
			Force: false, Reason: "user_stop",
		}); err != nil {
			t.Fatalf("HandleAbort: %v", err)
		}
		close(sink.release)

		rep := ob.waitReport(t, 2*time.Second)
		mgr.Wait()
		if flashRan.Load() {
			t.Fatalf("flash step must not execute when abort landed before the critical section")
		}
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED {
			t.Fatalf("terminal status = %v, want ABORTED", rep.GetTerminalStatus())
		}
		for _, dr := range rep.GetDisarmResults() {
			if dr.GetObligationFamily() == FamilyFlashIntegrity {
				t.Fatalf("zero-hardware-touch abort must not register flash_integrity, got %v", dr)
			}
		}
		if rep.GetTeardownStatus() != "clean" {
			t.Fatalf("teardown status = %q, want clean (no flash_integrity MAINTENANCE debt)", rep.GetTeardownStatus())
		}
	})

	t.Run("running_flash_natural_failure_after_graceful_abort_is_failed", func(t *testing.T) {
		started := make(chan struct{})
		release := make(chan struct{})
		ctxErrCh := make(chan error, 1)
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Step.GetStepId() == "flash" {
				close(started)
				<-release
				ctxErrCh <- ctx.Err()
				return StepResult{ExitCode: 1, Message: "flash_natural_failure"}, nil
			}
			return StepResult{ExitCode: 0}, nil
		}}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{HostID: "h-u2-flash-fail"}, exec, &memSink{}, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "u2-flash-natural-fail", PlanRunId: 1, RootPlanRunId: 1, JobId: 8442,
			HostId: "h-u2-flash-fail", DeviceSerial: "S-FLASH-FAIL", ExecutionEpoch: 1, LeaseFencingToken: 78,
			Steps: []*agentv2.StageStepSpec{u2FlashStep("flash")},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		<-started

		if err := mgr.HandleAbort(&agentv2.AbortCommand{
			JobId: 8442, DeviceSerial: "S-FLASH-FAIL", ExecutionEpoch: 1, LeaseFencingToken: 78,
			Force: false, Reason: "user_stop",
		}); err != nil {
			t.Fatalf("HandleAbort: %v", err)
		}
		select {
		case rep := <-ob.ch:
			t.Fatalf("job completed before flash critical section finished: %+v", rep)
		default:
		}

		close(release)
		if err := <-ctxErrCh; err != nil {
			t.Fatalf("force=false abort cancelled flash critical section context: %v", err)
		}
		rep := ob.waitReport(t, 2*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED {
			t.Fatalf("terminal status = %v, want ABORTED (operator abort)", rep.GetTerminalStatus())
		}
		if len(rep.GetDisarmResults()) != 1 ||
			rep.GetDisarmResults()[0].GetObligationFamily() != FamilyFlashIntegrity ||
			rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_FAILED {
			t.Fatalf("natural failure after force=false abort must report FAILED, got %v", rep.GetDisarmResults())
		}
	})
}

// ── §4.2 U2 #5: UTF-8 safe truncateText ─────────────────────────────────────

func TestU2TruncateTextUTF8AndProtoMarshal(t *testing.T) {
	text := strings.Repeat("中文截断测试", 80) // 18 bytes per repeat, 1440 bytes
	for _, maxLen := range []int{1, 2, 3, 4, 5, 6, 7, 10, 11, 512} {
		out := truncateText(text, maxLen)
		if len(out) > maxLen {
			t.Fatalf("truncateText(maxLen=%d) len=%d exceeds budget", maxLen, len(out))
		}
		if !utf8.ValidString(out) {
			t.Fatalf("truncateText(maxLen=%d) produced invalid UTF-8", maxLen)
		}
		ev := &agentv2.StageProgressEvent{
			JobId:           1,
			Stage:           agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST,
			StepId:          "utf8-step",
			Message:         out,
			Outcome:         agentv2.StageExecutionOutcome_STAGE_OUTCOME_FAILED,
			EmittedAtUnixMs: 1,
		}
		if _, err := proto.Marshal(ev); err != nil {
			t.Fatalf("proto.Marshal failed for truncateText(maxLen=%d): %v", maxLen, err)
		}
	}
	if got := truncateText("abcdefghij", 8); got != "abcde..." {
		t.Fatalf("ASCII truncation behavior changed: got %q", got)
	}

	// End-to-end: engine progress events must carry valid UTF-8 after truncation.
	sink := &memSink{}
	ob := newMemOutbox()
	longChinese := strings.Repeat("刷机失败原因", 200)
	exec := &funcExecutor{fn: func(_ context.Context, _ StepContext) (StepResult, error) {
		return StepResult{ExitCode: 1, Message: longChinese}, nil
	}}
	mgr, err := NewManager(ManagerConfig{HostID: "h-u2-utf8"}, exec, sink, ob, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "u2-utf8", PlanRunId: 1, RootPlanRunId: 1, JobId: 8501,
		HostId: "h-u2-utf8", DeviceSerial: "S-UTF8", ExecutionEpoch: 1, LeaseFencingToken: 81,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "s2", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}
	_ = ob.waitReport(t, 2*time.Second)
	mgr.Wait()
	sink.mu.Lock()
	defer sink.mu.Unlock()
	if len(sink.progress) == 0 {
		t.Fatalf("expected StageProgressEvent emissions")
	}
	for _, ev := range sink.progress {
		if !utf8.ValidString(ev.GetMessage()) {
			t.Fatalf("emitted progress message is invalid UTF-8")
		}
		if _, err := proto.Marshal(ev); err != nil {
			t.Fatalf("emitted progress event proto.Marshal failed: %v", err)
		}
	}
}
