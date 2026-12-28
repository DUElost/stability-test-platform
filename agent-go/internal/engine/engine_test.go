package engine

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	"github.com/DUElost/stability-test-platform/agent-go/internal/execrunner"
	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/outbox"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go/jetstream"
	"google.golang.org/protobuf/proto"
)

type memSink struct {
	mu       sync.Mutex
	progress []*agentv2.StageProgressEvent
	launches []*agentv2.LaunchReceipt
	health   []*agentv2.CollectorHealthReport
	occ      []*agentv2.LogOccurrenceSummary
	resumes  []*agentv2.JobResumeRequest
}

func (s *memSink) PutJobProgress(_ context.Context, ev *agentv2.StageProgressEvent) (uint64, error) {
	s.mu.Lock()
	s.progress = append(s.progress, proto.Clone(ev).(*agentv2.StageProgressEvent))
	n := uint64(len(s.progress))
	s.mu.Unlock()
	return n, nil
}

func (s *memSink) PublishEventEnvelope(_ context.Context, _ string, _ string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	switch p := env.Payload.(type) {
	case *agentv2.Envelope_LaunchReceipt:
		s.launches = append(s.launches, proto.Clone(p.LaunchReceipt).(*agentv2.LaunchReceipt))
	case *agentv2.Envelope_CollectorHealth:
		s.health = append(s.health, proto.Clone(p.CollectorHealth).(*agentv2.CollectorHealthReport))
	case *agentv2.Envelope_LogOccurrenceSummary:
		s.occ = append(s.occ, proto.Clone(p.LogOccurrenceSummary).(*agentv2.LogOccurrenceSummary))
	case *agentv2.Envelope_JobResumeRequest:
		s.resumes = append(s.resumes, proto.Clone(p.JobResumeRequest).(*agentv2.JobResumeRequest))
	}
	return &jetstream.PubAck{Stream: "STP_EVENTS", Sequence: 1}, nil
}

type memOutbox struct {
	mu      sync.Mutex
	reports []*agentv2.JobCompletionReport
	ch      chan *agentv2.JobCompletionReport
}

func newMemOutbox() *memOutbox {
	return &memOutbox{ch: make(chan *agentv2.JobCompletionReport, 16)}
}

func (o *memOutbox) EnqueueAndNotify(rep *agentv2.JobCompletionReport) (*agentv2.JobCompletionReport, error) {
	cp := proto.Clone(rep).(*agentv2.JobCompletionReport)
	digest, err := outbox.ComputeTerminalPayloadDigest(cp)
	if err != nil {
		return nil, err
	}
	cp.TerminalPayloadDigest = digest
	o.mu.Lock()
	o.reports = append(o.reports, cp)
	o.mu.Unlock()
	o.ch <- cp
	return cp, nil
}

func (o *memOutbox) waitReport(t *testing.T, timeout time.Duration) *agentv2.JobCompletionReport {
	t.Helper()
	select {
	case r := <-o.ch:
		return r
	case <-time.After(timeout):
		t.Fatalf("timed out waiting for JobCompletionReport")
		return nil
	}
}

type funcExecutor struct {
	fn func(ctx context.Context, sctx StepContext) (StepResult, error)
}

func (f *funcExecutor) Execute(ctx context.Context, sctx StepContext) (StepResult, error) {
	return f.fn(ctx, sctx)
}

type trackingCollector struct {
	mu          sync.Mutex
	events      *[]string
	eventsMu    *sync.Mutex
	emitCount   int
	flushErr    error
	flushCalled atomic.Bool
}

func (c *trackingCollector) FreezeBaseline(_ context.Context, _ JobInfo) (int64, error) {
	c.eventsMu.Lock()
	*c.events = append(*c.events, "FREEZE_BASELINE")
	c.eventsMu.Unlock()
	return time.Now().UnixMilli(), nil
}

func (c *trackingCollector) Run(
	ctx context.Context,
	info JobInfo,
	emitHealth func(*agentv2.CollectorHealthReport),
	emitOccurrence func(*agentv2.LogOccurrenceSummary),
) error {
	emitHealth(&agentv2.CollectorHealthReport{
		Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK,
		Detail: "tracking_collector_running",
	})
	for i := 1; i <= c.emitCount; i++ {
		emitOccurrence(&agentv2.LogOccurrenceSummary{
			EventId:        fmt.Sprintf("ev-%d-%d", info.JobID, i),
			OccurrenceKey:  fmt.Sprintf("%s:db.%02d", info.DeviceSerial, i),
			IssueSignature: "sig:test",
			RiskLevel:      agentv2.RiskLevel_RISK_LEVEL_A,
			StreamSeq:      uint64(i),
		})
	}
	<-ctx.Done()
	return nil
}

func (c *trackingCollector) FlushFinal(_ context.Context, _ JobInfo) (CollectorWatermark, error) {
	c.flushCalled.Store(true)
	if c.flushErr != nil {
		return CollectorWatermark{
			FinalSeq:        uint64(c.emitCount),
			OccurrenceCount: uint64(c.emitCount),
			Complete:        false,
		}, c.flushErr
	}
	return CollectorWatermark{
		FinalSeq:        uint64(c.emitCount),
		OccurrenceCount: uint64(c.emitCount),
		Complete:        true,
	}, nil
}

func TestFullSixStageOrderingLaunchDurationAnchorAnd4CIsolation(t *testing.T) {
	var (
		eventsMu       sync.Mutex
		events         []string
		preStageDelay  = 150 * time.Millisecond
		launchDoneTime time.Time
		loopDoneTime   time.Time
		custom4CSeen   atomic.Int32
	)
	record := func(tag string) {
		eventsMu.Lock()
		events = append(events, tag)
		eventsMu.Unlock()
	}

	sink := &memSink{}
	ob := newMemOutbox()
	col := &trackingCollector{events: &events, eventsMu: &eventsMu, emitCount: 2}

	exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
		switch sctx.Step.GetStepId() {
		case "init-check-in-flash":
			t.Errorf("ADR-0073 D2.2 violated: init_return_check must be skipped in Stage 1 FLASH")
			return StepResult{ExitCode: 1}, nil
		case "s1-flash":
			time.Sleep(preStageDelay)
			record("STAGE1_FLASH")
			return StepResult{ExitCode: 0}, nil
		case "s2-pre":
			time.Sleep(preStageDelay)
			record("STAGE2_PRE_TEST")
			return StepResult{ExitCode: 0}, nil
		case "s3-launch":
			record("STAGE3_LAUNCH")
			launchDoneTime = time.Now()
			return StepResult{
				ExitCode:             0,
				ActivePID:            4242,
				ProcessProbeEvidence: "pid=4242 monkey",
				SegmentID:            "seg-01",
				LaunchVerified:       true,
			}, nil
		case "s4a-mon":
			record("STAGE4A_TICK")
			return StepResult{ExitCode: 0}, nil
		case "s4c-custom":
			// 4C repeatedly fails non-fatally; MUST NOT poison 4A or fail the job!
			custom4CSeen.Add(1)
			return StepResult{ExitCode: 1, Message: "custom script transient failure"}, nil
		case "s5a-disarm":
			loopDoneTime = time.Now()
			record("STAGE5A_DISARM")
			return StepResult{
				ExitCode:          0,
				ReadbackConfirmed: true,
				ProbeEvidence:     "monkey_pid_gone",
			}, nil
		case "s5b-collect":
			record("STAGE5B_COLLECT")
			return StepResult{ExitCode: 0}, nil
		case "s5c-cleanup":
			record("STAGE5C_CLEANUP")
			return StepResult{ExitCode: 0}, nil
		default:
			return StepResult{ExitCode: 0}, nil
		}
	}}

	mgr, err := NewManager(ManagerConfig{
		HostID:                 "host-01",
		DefaultMonitorInterval: 100 * time.Millisecond,
		DefaultCustomInterval:  80 * time.Millisecond,
	}, exec, sink, ob, func(_ JobInfo) LogCollector { return col }, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	err = mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId:                "cmd-full-1",
		PlanRunId:                1001,
		RootPlanRunId:            1000,
		JobId:                    5001,
		HostId:                   "host-01",
		DeviceSerial:             "SER-FULL-1",
		ExecutionEpoch:           1,
		LeaseFencingToken:        77,
		SpecialtyKey:             "monkey",
		EffectiveDurationSeconds: 1, // anchored AFTER Stage 3!
		Steps: []*agentv2.StageStepSpec{
			{StepId: "init-check-in-flash", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "init_return_check"},
			{StepId: "s1-flash", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "flash_firmware"},
			{StepId: "s2-pre", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "sync_device_time"},
			{StepId: "s3-launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			{StepId: "s4a-mon", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "probe_process"},
			{StepId: "s4c-custom", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "custom_pull", NonFatal: true},
			{StepId: "s5a-disarm", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
			{StepId: "s5b-collect", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5B_COLLECT, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "scan_logs", NonFatal: true},
			{StepId: "s5c-cleanup", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5C_CLEANUP, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
		},
	})
	if err != nil {
		t.Fatalf("Dispatch: %v", err)
	}

	rep := ob.waitReport(t, 5*time.Second)
	mgr.Wait()

	// Verify Stage 1 -> Stage 2 -> FREEZE_BASELINE -> Stage 3 strict ordering!
	eventsMu.Lock()
	evCopy := append([]string(nil), events...)
	eventsMu.Unlock()
	indexOf := func(tag string) int {
		for i, v := range evCopy {
			if v == tag {
				return i
			}
		}
		return -1
	}
	iFlash := indexOf("STAGE1_FLASH")
	iPre := indexOf("STAGE2_PRE_TEST")
	iFreeze := indexOf("FREEZE_BASELINE")
	iLaunch := indexOf("STAGE3_LAUNCH")
	iDisarm := indexOf("STAGE5A_DISARM")
	iCollect := indexOf("STAGE5B_COLLECT")
	iCleanup := indexOf("STAGE5C_CLEANUP")
	if !(iFlash >= 0 && iFlash < iPre && iPre < iFreeze && iFreeze < iLaunch && iLaunch < iDisarm && iDisarm < iCollect && iCollect < iCleanup) {
		t.Fatalf("unexpected stage ordering: %v", evCopy)
	}

	// Verify effective_duration_seconds (1s) started AFTER Stage 3 LaunchReceipt, not before Stage 1/2!
	elapsedFromLaunch := loopDoneTime.Sub(launchDoneTime)
	if elapsedFromLaunch < 900*time.Millisecond {
		t.Fatalf("duration was prematurely consumed before Stage 3: elapsed=%v", elapsedFromLaunch)
	}

	// Verify 4C executed & failed without poisoning 4A or failing the job!
	if custom4CSeen.Load() == 0 {
		t.Fatalf("expected 4C custom loop to execute at least once")
	}
	if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
		t.Fatalf("terminal_status = %v, want COMPLETED (reason=%s)", rep.GetTerminalStatus(), rep.GetTerminationReason())
	}
	if rep.GetTerminationReason() != "timeout" {
		t.Fatalf("termination_reason = %q, want timeout", rep.GetTerminationReason())
	}
	if rep.GetTeardownStatus() != "clean" {
		t.Fatalf("teardown_status = %q, want clean", rep.GetTeardownStatus())
	}
	if !rep.GetHasLaunchReceipt() || len(sink.launches) != 1 || sink.launches[0].GetActivePid() != 4242 {
		t.Fatalf("expected LaunchReceipt with pid=4242, got has=%v count=%d", rep.GetHasLaunchReceipt(), len(sink.launches))
	}
	if rep.GetLogStreamFinalSeq() != 2 || rep.GetLogOccurrenceCount() != 2 || !rep.GetLogStreamComplete() {
		t.Fatalf("unexpected log watermark: seq=%d count=%d complete=%v", rep.GetLogStreamFinalSeq(), rep.GetLogOccurrenceCount(), rep.GetLogStreamComplete())
	}

	// Both flash_integrity and monkey must be CONFIRMED in DisarmResults.
	byFam := map[string]*agentv2.FamilyDisarmResult{}
	for _, dr := range rep.GetDisarmResults() {
		byFam[dr.GetObligationFamily()] = dr
	}
	if byFam[FamilyFlashIntegrity].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
		t.Fatalf("flash_integrity = %v, want CONFIRMED", byFam[FamilyFlashIntegrity])
	}
	if byFam[FamilyMonkey].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
		t.Fatalf("monkey = %v, want CONFIRMED", byFam[FamilyMonkey])
	}
}

func TestFlashKLaneConcurrencyMutexAndStandaloneFlashFailure(t *testing.T) {
	var inFlight atomic.Int32
	var maxSeen atomic.Int32

	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		if sctx.Step.GetStepId() == "flash-fail" {
			return StepResult{ExitCode: 2, Message: "brom timeout"}, nil
		}
		cur := inFlight.Add(1)
		for {
			prev := maxSeen.Load()
			if cur <= prev || maxSeen.CompareAndSwap(prev, cur) {
				break
			}
		}
		time.Sleep(120 * time.Millisecond)
		inFlight.Add(-1)
		return StepResult{ExitCode: 0}, nil
	}}

	sink := &memSink{}
	ob := newMemOutbox()
	mgr, err := NewManager(ManagerConfig{
		HostID:          "host-k2",
		FlashKLaneLimit: 2,
	}, exec, sink, ob, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	for i := 1; i <= 4; i++ {
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId:         fmt.Sprintf("flash-%d", i),
			PlanRunId:         200,
			RootPlanRunId:     200,
			JobId:             int64(7000 + i),
			HostId:            "host-k2",
			DeviceSerial:      fmt.Sprintf("FLASH-SER-%d", i),
			ExecutionEpoch:    1,
			LeaseFencingToken: uint64(i),
			Steps: []*agentv2.StageStepSpec{
				{StepId: "flash-ok", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "flash_firmware"},
			},
		}); err != nil {
			t.Fatalf("Dispatch(%d): %v", i, err)
		}
	}
	mgr.Wait()
	if maxSeen.Load() > 2 || maxSeen.Load() < 2 {
		t.Fatalf("K-Lane max in-flight = %d, want exactly 2", maxSeen.Load())
	}

	// Drain 4 reports and verify flash failure produces flash_integrity=FAILED.
	for i := 0; i < 4; i++ {
		rep := ob.waitReport(t, time.Second)
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
			t.Fatalf("standalone flash job %d status=%v", rep.GetJobId(), rep.GetTerminalStatus())
		}
	}

	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId:         "flash-fail-cmd",
		PlanRunId:         201,
		RootPlanRunId:     201,
		JobId:             7099,
		HostId:            "host-k2",
		DeviceSerial:      "FLASH-SER-FAIL",
		ExecutionEpoch:    1,
		LeaseFencingToken: 99,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "flash-fail", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "flash_firmware"},
		},
	}); err != nil {
		t.Fatalf("Dispatch(fail): %v", err)
	}
	failRep := ob.waitReport(t, 2*time.Second)
	mgr.Wait()
	if failRep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_FAILED {
		t.Fatalf("expected FAILED on flash failure, got %v", failRep.GetTerminalStatus())
	}
	if len(failRep.GetDisarmResults()) != 1 ||
		failRep.GetDisarmResults()[0].GetObligationFamily() != FamilyFlashIntegrity ||
		failRep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_FAILED {
		t.Fatalf("expected flash_integrity=FAILED debt trigger, got %v", failRep.GetDisarmResults())
	}
}

func TestStage5BCollectFailureNeverAltersTerminalStatusOrCreatesDebt(t *testing.T) {
	sink := &memSink{}
	ob := newMemOutbox()
	var events []string
	var mu sync.Mutex
	col := &trackingCollector{
		events:   &events,
		eventsMu: &mu,
		flushErr: errors.New("simulated 5B collector flush failure"),
	}

	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		switch sctx.Step.GetStepId() {
		case "s5a-disarm":
			return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "clear"}, nil
		case "s5b-collect":
			return StepResult{ExitCode: 1, Message: "log scan failed"}, nil
		default:
			return StepResult{ExitCode: 0}, nil
		}
	}}

	mgr, err := NewManager(ManagerConfig{HostID: "host-5b"}, exec, sink, ob, func(_ JobInfo) LogCollector { return col }, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId:         "cmd-5b-fail",
		PlanRunId:         300,
		RootPlanRunId:     300,
		JobId:             8001,
		HostId:            "host-5b",
		DeviceSerial:      "SER-5B-1",
		ExecutionEpoch:    1,
		LeaseFencingToken: 11,
		SpecialtyKey:      "mtbf",
		Steps: []*agentv2.StageStepSpec{
			{StepId: "s2-mtbf", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "mtbf_setup"},
			{StepId: "s3-launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "mtbf_launch"},
			{StepId: "s5a-disarm", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "mtbf_finish"},
			{StepId: "s5b-collect", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5B_COLLECT, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "collect_logs", NonFatal: true},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}

	rep := ob.waitReport(t, 3*time.Second)
	mgr.Wait()

	// ADR-0048 + ADR-0073 D5.1: 5B failure MUST NOT change terminal_status or taint disarm_results.
	if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
		t.Fatalf("terminal_status = %v, want COMPLETED despite 5B failure", rep.GetTerminalStatus())
	}
	if rep.GetTeardownStatus() != "collect_degraded" {
		t.Fatalf("teardown_status = %q, want collect_degraded", rep.GetTeardownStatus())
	}
	if rep.GetLogStreamComplete() {
		t.Fatalf("expected log_stream_complete=false when 5B FlushFinal failed")
	}
	if len(rep.GetDisarmResults()) != 1 ||
		rep.GetDisarmResults()[0].GetObligationFamily() != FamilyMTBF ||
		rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
		t.Fatalf("5B failure must not degrade MTBF disarm result: %v", rep.GetDisarmResults())
	}
}

func TestSixValueDisarmMatrixAndAllEightObligationFamilies(t *testing.T) {
	if len(AllObligationFamilies) != 8 {
		t.Fatalf("expected 8 canonical obligation families, got %d: %v", len(AllObligationFamilies), AllObligationFamilies)
	}
	for _, fam := range []string{"mtbf", "power-cycle", "gpu", "monkey", "sleep", "aging-ddr", "usb_net", "flash_integrity"} {
		if !IsValidObligationFamily(fam) {
			t.Fatalf("family %q missing from valid set", fam)
		}
	}

	cases := []struct {
		name string
		res  StepResult
		err  error
		want agentv2.DisarmResultStatus
	}{
		{"exit0_with_readback_is_confirmed", StepResult{ExitCode: 0, ReadbackConfirmed: true}, nil, agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED},
		{"exit0_without_readback_is_unverified", StepResult{ExitCode: 0, ReadbackConfirmed: false}, nil, agentv2.DisarmResultStatus_DISARM_RESULT_EXECUTED_UNVERIFIED},
		{"readback_failed_is_readback_failed", StepResult{ExitCode: 1, ReadbackFailed: true}, nil, agentv2.DisarmResultStatus_DISARM_RESULT_READBACK_FAILED},
		{"nonzero_exit_is_failed", StepResult{ExitCode: 2}, nil, agentv2.DisarmResultStatus_DISARM_RESULT_FAILED},
		{"sigterm_143_is_incomplete", StepResult{ExitCode: 143}, nil, agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE},
		{"deadline_exceeded_is_incomplete", StepResult{ExitCode: -1, TimedOut: true}, context.DeadlineExceeded, agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE},
		{"nonzero_cannot_spoof_confirmed", StepResult{ExitCode: 1, DisarmStatus: agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED}, nil, agentv2.DisarmResultStatus_DISARM_RESULT_FAILED},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, _ := ClassifyDisarmOutcome(tc.res, tc.err)
			if got != tc.want {
				t.Fatalf("ClassifyDisarmOutcome = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestTieredAbortModesAndStaleEpochFencing(t *testing.T) {
	t.Run("graceful_force_false_runs_5A_and_5B", func(t *testing.T) {
		var ran5A, ran5B atomic.Bool
		inLoop := make(chan struct{})
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			switch sctx.Step.GetStepId() {
			case "s4a":
				select {
				case <-inLoop:
				default:
					close(inLoop)
				}
				<-ctx.Done()
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			case "s5a":
				ran5A.Store(true)
				return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "clear"}, nil
			case "s5b":
				ran5B.Store(true)
				return StepResult{ExitCode: 0}, nil
			default:
				return StepResult{ExitCode: 0}, nil
			}
		}}
		sink := &memSink{}
		ob := newMemOutbox()
		mgr, _ := NewManager(ManagerConfig{HostID: "h1"}, exec, sink, ob, nil, nil)

		_ = mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "ab-1", PlanRunId: 1, RootPlanRunId: 1, JobId: 9001, HostId: "h1", DeviceSerial: "S1",
			ExecutionEpoch: 2, LeaseFencingToken: 50, SpecialtyKey: "gpu", EffectiveDurationSeconds: 30,
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s2", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "gpu_setup"},
				{StepId: "s4a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "probe_process"},
				{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "gpu_disarm"},
				{StepId: "s5b", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5B_COLLECT, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "gpu_finish"},
			},
		})
		<-inLoop

		// Stale epoch abort MUST be rejected and NOT stop the job.
		if err := mgr.HandleAbort(&agentv2.AbortCommand{
			JobId: 9001, DeviceSerial: "S1", ExecutionEpoch: 1, LeaseFencingToken: 50, Force: true, SkipDisarm: true,
		}); !errors.Is(err, ErrStaleFencing) {
			t.Fatalf("expected ErrStaleFencing for stale epoch, got %v", err)
		}

		// Mismatched lease token MUST be rejected.
		if err := mgr.HandleAbort(&agentv2.AbortCommand{
			JobId: 9001, DeviceSerial: "S1", ExecutionEpoch: 2, LeaseFencingToken: 999, Force: true,
		}); !errors.Is(err, ErrStaleFencing) {
			t.Fatalf("expected ErrStaleFencing for bad lease token, got %v", err)
		}

		// Valid graceful abort (force=false).
		if err := mgr.HandleAbort(&agentv2.AbortCommand{
			JobId: 9001, DeviceSerial: "S1", ExecutionEpoch: 2, LeaseFencingToken: 50, Force: false, Reason: "user_stop",
		}); err != nil {
			t.Fatalf("HandleAbort: %v", err)
		}
		rep := ob.waitReport(t, 3*time.Second)
		mgr.Wait()
		if !ran5A.Load() || !ran5B.Load() {
			t.Fatalf("graceful abort must run both 5A and 5B: ran5A=%v ran5B=%v", ran5A.Load(), ran5B.Load())
		}
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED {
			t.Fatalf("status = %v, want ABORTED", rep.GetTerminalStatus())
		}
		if rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
			t.Fatalf("gpu disarm = %v, want CONFIRMED", rep.GetDisarmResults()[0])
		}
	})

	t.Run("default_force_true_skips_5B_and_bounds_5A_timeout", func(t *testing.T) {
		var ran5A, ran5B atomic.Bool
		inLoop := make(chan struct{})
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			switch sctx.Step.GetStepId() {
			case "s4a":
				select {
				case <-inLoop:
				default:
					close(inLoop)
				}
				<-ctx.Done()
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			case "s5a":
				ran5A.Store(true)
				// Simulate offline/hung device exceeding bounded force 5A ceiling.
				<-ctx.Done()
				return StepResult{ExitCode: -1, TimedOut: true}, ctx.Err()
			case "s5b":
				ran5B.Store(true)
				return StepResult{ExitCode: 0}, nil
			default:
				return StepResult{ExitCode: 0}, nil
			}
		}}
		sink := &memSink{}
		ob := newMemOutbox()
		mgr, _ := NewManager(ManagerConfig{
			HostID:                  "h1",
			DefaultForceDisarmLimit: 180 * time.Millisecond,
			MaxForceDisarmLimit:     250 * time.Millisecond,
		}, exec, sink, ob, nil, nil)

		_ = mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "ab-2", PlanRunId: 1, RootPlanRunId: 1, JobId: 9002, HostId: "h1", DeviceSerial: "S2",
			ExecutionEpoch: 1, LeaseFencingToken: 51, SpecialtyKey: "power-cycle", EffectiveDurationSeconds: 30,
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s2", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "powercycle_setup"},
				{StepId: "s4a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "probe_process"},
				{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "powercycle_disarm"},
				{StepId: "s5b", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5B_COLLECT, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "powercycle_finish"},
			},
		})
		<-inLoop

		start := time.Now()
		// Requesting 120s must still be clamped to MaxForceDisarmLimit (250ms in test / 30s in prod).
		if err := mgr.HandleAbort(&agentv2.AbortCommand{
			JobId: 9002, DeviceSerial: "S2", ExecutionEpoch: 1, LeaseFencingToken: 51,
			Force: true, SkipDisarm: false, DisarmTimeoutSeconds: 120, Reason: "urgent_stop",
		}); err != nil {
			t.Fatalf("HandleAbort: %v", err)
		}
		rep := ob.waitReport(t, 3*time.Second)
		elapsed := time.Since(start)
		mgr.Wait()

		if !ran5A.Load() {
			t.Fatalf("default force=true must still attempt bounded 5A disarm")
		}
		if ran5B.Load() {
			t.Fatalf("force=true must skip 5B collect")
		}
		if elapsed > 1500*time.Millisecond {
			t.Fatalf("bounded 5A disarm exceeded ceiling: %v", elapsed)
		}
		if rep.GetLogStreamComplete() {
			t.Fatalf("expected log_stream_complete=false when 5B was skipped by force")
		}
		if len(rep.GetDisarmResults()) != 1 || rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE {
			t.Fatalf("expected INCOMPLETE after bounded 5A timeout, got %v", rep.GetDisarmResults())
		}
	})

	t.Run("hard_force_skip_disarm_skips_5A_and_5B_with_operator_flag", func(t *testing.T) {
		var ran5A, ran5B atomic.Bool
		inLoop := make(chan struct{})
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			switch sctx.Step.GetStepId() {
			case "s4a":
				select {
				case <-inLoop:
				default:
					close(inLoop)
				}
				<-ctx.Done()
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			case "s5a":
				ran5A.Store(true)
				return StepResult{ExitCode: 0}, nil
			case "s5b":
				ran5B.Store(true)
				return StepResult{ExitCode: 0}, nil
			default:
				return StepResult{ExitCode: 0}, nil
			}
		}}
		sink := &memSink{}
		ob := newMemOutbox()
		mgr, _ := NewManager(ManagerConfig{HostID: "h1"}, exec, sink, ob, nil, nil)

		_ = mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "ab-3", PlanRunId: 1, RootPlanRunId: 1, JobId: 9003, HostId: "h1", DeviceSerial: "S3",
			ExecutionEpoch: 1, LeaseFencingToken: 52, SpecialtyKey: "aging-ddr", EffectiveDurationSeconds: 30,
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s2", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "aging_ddr_setup"},
				{StepId: "s4a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "probe_process"},
				{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "aging_ddr_disarm"},
				{StepId: "s5b", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5B_COLLECT, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "collect_ddr"},
			},
		})
		<-inLoop

		if err := mgr.HandleAbort(&agentv2.AbortCommand{
			JobId: 9003, DeviceSerial: "S3", ExecutionEpoch: 1, LeaseFencingToken: 52,
			Force: true, SkipDisarm: true, Operator: "ops-alice", Reason: "usb_dead",
		}); err != nil {
			t.Fatalf("HandleAbort: %v", err)
		}
		rep := ob.waitReport(t, 3*time.Second)
		mgr.Wait()

		if ran5A.Load() || ran5B.Load() {
			t.Fatalf("force+skip_disarm must skip BOTH 5A and 5B: ran5A=%v ran5B=%v", ran5A.Load(), ran5B.Load())
		}
		if rep.GetTeardownStatus() != "skipped_by_operator" {
			t.Fatalf("teardown_status = %q, want skipped_by_operator", rep.GetTeardownStatus())
		}
		if len(rep.GetDisarmResults()) != 1 ||
			rep.GetDisarmResults()[0].GetObligationFamily() != FamilyAgingDDR ||
			rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_NOT_EXECUTED ||
			!rep.GetDisarmResults()[0].GetSkippedByOperator() {
			t.Fatalf("unexpected hard-skip disarm result: %v", rep.GetDisarmResults())
		}
	})
}

func TestMonitor4ABootCompletedGateAndResumeEpochAdvancement(t *testing.T) {
	sink := &memSink{}
	ob := newMemOutbox()
	inLoop := make(chan struct{})
	var bootCalls atomic.Int32

	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		if sctx.Step.GetActionName() == "check_boot_completed" {
			n := bootCalls.Add(1)
			if n == 1 {
				close(inLoop)
			}
			// Simulate device stuck mid-boot (sys.boot_completed != 1).
			return StepResult{ExitCode: 1, Message: "boot_completed=0"}, nil
		}
		return StepResult{ExitCode: 0}, nil
	}}

	mgr, _ := NewManager(ManagerConfig{
		HostID:                     "h-boot",
		DefaultMonitorInterval:     40 * time.Millisecond,
		MonitorFailureThreshold:    3,
		RequireBootCompleted4A:     true,
		BootCompletedRestartBudget: 50 * time.Millisecond,
	}, exec, sink, ob, nil, nil)

	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "boot-1", PlanRunId: 50, RootPlanRunId: 50, JobId: 9100, HostId: "h-boot", DeviceSerial: "S-BOOT",
		ExecutionEpoch: 1, LeaseFencingToken: 88, EffectiveDurationSeconds: 10,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "mon", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}

	<-inLoop
	// Simulate UNKNOWN -> RUNNING fenced resume advancing epoch 1 -> 2 before completion!
	resumeDone := make(chan *agentv2.JobResumeResponse, 1)
	go func() {
		resp, err := mgr.RequestResume(context.Background(), 9100, "req-resume-1", 1)
		if err == nil {
			resumeDone <- resp
		}
	}()
	// Wait briefly for RequestResume to register waiter and deliver granted response.
	deadline := time.Now().Add(time.Second)
	for {
		sink.mu.Lock()
		n := len(sink.resumes)
		sink.mu.Unlock()
		if n > 0 || time.Now().After(deadline) {
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	if err := mgr.HandleResumeResponse(&agentv2.JobResumeResponse{
		RequestId: "req-resume-1", JobId: 9100, Granted: true, GrantedExecutionEpoch: 2, LeaseFencingToken: 88,
	}); err != nil {
		t.Fatalf("HandleResumeResponse: %v", err)
	}
	resp := <-resumeDone
	if !resp.GetGranted() || resp.GetGrantedExecutionEpoch() != 2 {
		t.Fatalf("unexpected resume response: %v", resp)
	}

	rep := ob.waitReport(t, 3*time.Second)
	mgr.Wait()
	if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_FAILED {
		t.Fatalf("expected FAILED after exceeding the 50ms boot restart budget, got %v", rep.GetTerminalStatus())
	}
	if rep.GetExecutionEpoch() != 2 {
		t.Fatalf("expected completion report to carry resumed epoch 2, got %d", rep.GetExecutionEpoch())
	}
}

type fakeADBShell struct {
	mu      sync.Mutex
	handler func(serial, cmd string) (adb.ShellResult, error)
}

func (f *fakeADBShell) ShellV2(_ context.Context, serial, cmd string, _ adb.ShellOptions) (adb.ShellResult, error) {
	f.mu.Lock()
	h := f.handler
	f.mu.Unlock()
	return h(serial, cmd)
}

func TestDefaultStepExecutorBuiltinsAndExternalScriptContract(t *testing.T) {
	var processKilled atomic.Bool
	fakeADB := &fakeADBShell{
		handler: func(_ string, cmd string) (adb.ShellResult, error) {
			switch {
			case strings.Contains(cmd, "date -u"):
				return adb.ShellResult{ExitCode: 0, Stdout: []byte(fmt.Sprintf("%d\n", time.Now().UTC().Unix()))}, nil
			case cmd == "df -k /data":
				// Wrapped 2-line df output without device-side awk!
				return adb.ShellResult{ExitCode: 0, Stdout: []byte("Filesystem 1K-blocks Used Available Use% Mounted on\n/dev/block/dm-5\n 60000000 10000000 5242880 18% /data\n")}, nil
			case cmd == "getprop sys.boot_completed":
				return adb.ShellResult{ExitCode: 0, Stdout: []byte("1\n")}, nil
			case strings.HasPrefix(cmd, "ps -A"):
				if processKilled.Load() {
					return adb.ShellResult{ExitCode: 0, Stdout: []byte("PID ARGS\n1 init\n")}, nil
				}
				return adb.ShellResult{ExitCode: 0, Stdout: []byte("PID ARGS\n1 init\n3456 sh /sdcard/MonkeyTest.sh\n")}, nil
			case strings.HasPrefix(cmd, "kill -TERM"):
				processKilled.Store(true)
				return adb.ShellResult{ExitCode: 0}, nil
			default:
				return adb.ShellResult{ExitCode: 0}, nil
			}
		},
	}

	scriptsDir := t.TempDir()
	if runtime.GOOS != "windows" {
		sDir := filepath.Join(scriptsDir, "demo_launch", "1.0.0")
		if err := os.MkdirAll(sDir, 0o755); err != nil {
			t.Fatalf("MkdirAll: %v", err)
		}
		scriptContent := "#!/bin/sh\necho 'starting'\ncat \"$STP_PARAMS_FILE\" >/dev/null\necho '__STP_RESULT__:{\"active_pid\":9876,\"verified\":true,\"segment_id\":\"seg-9\",\"readback_confirmed\":true,\"probe_evidence\":\"verified_via_script\"}'\n"
		if err := os.WriteFile(filepath.Join(sDir, "run.sh"), []byte(scriptContent), 0o755); err != nil {
			t.Fatalf("WriteFile: %v", err)
		}
	}

	exec := NewDefaultStepExecutor(fakeADB, execrunner.NewRunner(), scriptsDir)
	baseInfo := JobInfo{JobID: 1, PlanRunID: 1, RootPlanRunID: 1, HostID: "h1", DeviceSerial: "D1", ExecutionEpoch: 1, LeaseFencingToken: 1}

	// 1. sync_device_time (healthy epoch + N1 drift & parse-error rejection)
	res, err := exec.Execute(context.Background(), StepContext{
		JobInfo: baseInfo,
		Step:    &agentv2.StageStepSpec{ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "sync_device_time"},
	})
	if err != nil || res.ExitCode != 0 {
		t.Fatalf("sync_device_time failed: res=%+v err=%v", res, err)
	}
	staleClockADB := &fakeADBShell{
		handler: func(_ string, _ string) (adb.ShellResult, error) {
			return adb.ShellResult{ExitCode: 0, Stdout: []byte("0\n")}, nil // stuck in 1970
		},
	}
	staleClockExec := NewDefaultStepExecutor(staleClockADB, execrunner.NewRunner(), scriptsDir)
	res, err = staleClockExec.Execute(context.Background(), StepContext{
		JobInfo: baseInfo,
		Step:    &agentv2.StageStepSpec{ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "sync_device_time"},
	})
	if err != nil || res.ExitCode == 0 {
		t.Fatalf("sync_device_time must reject 1970 clock drift, got res=%+v err=%v", res, err)
	}
	badClockADB := &fakeADBShell{
		handler: func(_ string, _ string) (adb.ShellResult, error) {
			return adb.ShellResult{ExitCode: 0, Stdout: []byte("not-an-epoch\n")}, nil
		},
	}
	badClockExec := NewDefaultStepExecutor(badClockADB, execrunner.NewRunner(), scriptsDir)
	res, err = badClockExec.Execute(context.Background(), StepContext{
		JobInfo: baseInfo,
		Step:    &agentv2.StageStepSpec{ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "sync_device_time"},
	})
	if err != nil || res.ExitCode == 0 {
		t.Fatalf("sync_device_time must fail on unparseable epoch, got res=%+v err=%v", res, err)
	}

	// 2. check_data_free (5242880 KB = 5120 MiB)
	res, err = exec.Execute(context.Background(), StepContext{
		JobInfo: baseInfo,
		Step:    &agentv2.StageStepSpec{ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "check_data_free"},
		Params:  map[string]any{"min_free_mb": 4096},
	})
	if err != nil || res.ExitCode != 0 {
		t.Fatalf("check_data_free(4096) failed: res=%+v err=%v", res, err)
	}
	res, err = exec.Execute(context.Background(), StepContext{
		JobInfo: baseInfo,
		Step:    &agentv2.StageStepSpec{ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "check_data_free"},
		Params:  map[string]any{"min_free_mb": 8192},
	})
	if err != nil || res.ExitCode == 0 {
		t.Fatalf("check_data_free(8192) should fail threshold, got res=%+v err=%v", res, err)
	}

	// 3. check_boot_completed
	res, err = exec.Execute(context.Background(), StepContext{
		JobInfo: baseInfo,
		Step:    &agentv2.StageStepSpec{ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "check_boot_completed"},
	})
	if err != nil || res.ExitCode != 0 {
		t.Fatalf("check_boot_completed failed: res=%+v err=%v", res, err)
	}

	// 4. probe_process
	res, err = exec.Execute(context.Background(), StepContext{
		JobInfo: baseInfo,
		Step:    &agentv2.StageStepSpec{ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "probe_process"},
		Params:  map[string]any{"process_name": "MonkeyTest.sh"},
	})
	if err != nil || res.ExitCode != 0 || res.ActivePID != 3456 || !res.LaunchVerified {
		t.Fatalf("probe_process failed: res=%+v err=%v", res, err)
	}

	// 5. stop_process (kills and verifies readback clear -> CONFIRMED)
	res, err = exec.Execute(context.Background(), StepContext{
		JobInfo: baseInfo,
		Step:    &agentv2.StageStepSpec{ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "stop_process"},
		Params:  map[string]any{"process_name": "MonkeyTest.sh"},
	})
	if err != nil || res.ExitCode != 0 || !res.ReadbackConfirmed {
		t.Fatalf("stop_process failed: res=%+v err=%v", res, err)
	}

	// 5b. stop_process when process refuses to die -> ReadbackFailed -> DISARM_RESULT_READBACK_FAILED
	stubbornADB := &fakeADBShell{
		handler: func(_ string, cmd string) (adb.ShellResult, error) {
			if strings.HasPrefix(cmd, "ps -A") {
				return adb.ShellResult{ExitCode: 0, Stdout: []byte("PID ARGS\n7777 sh /sdcard/Stubborn.sh\n")}, nil
			}
			return adb.ShellResult{ExitCode: 0}, nil
		},
	}
	stubbornExec := NewDefaultStepExecutor(stubbornADB, execrunner.NewRunner(), scriptsDir)
	res, err = stubbornExec.Execute(context.Background(), StepContext{
		JobInfo: baseInfo,
		Step:    &agentv2.StageStepSpec{ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "stop_process"},
		Params:  map[string]any{"process_name": "Stubborn.sh"},
	})
	if err != nil || !res.ReadbackFailed {
		t.Fatalf("expected ReadbackFailed for stubborn process, got res=%+v err=%v", res, err)
	}
	if status, _ := ClassifyDisarmOutcome(res, err); status != agentv2.DisarmResultStatus_DISARM_RESULT_READBACK_FAILED {
		t.Fatalf("expected READBACK_FAILED, got %v", status)
	}

	// 6. External script with __STP_RESULT__ footer + path traversal rejection
	if runtime.GOOS != "windows" {
		res, err = exec.Execute(context.Background(), StepContext{
			JobInfo: baseInfo,
			Step: &agentv2.StageStepSpec{
				StepId:        "launch-1",
				ActionKind:    agentv2.ActionKind_ACTION_KIND_SCRIPT,
				ActionName:    "demo_launch",
				ActionVersion: "1.0.0",
			},
			Params: map[string]any{"seed": 123},
		})
		if err != nil || res.ExitCode != 0 || res.ActivePID != 9876 || !res.LaunchVerified || !res.ReadbackConfirmed {
			t.Fatalf("external script failed: res=%+v err=%v", res, err)
		}
		if _, err := exec.Execute(context.Background(), StepContext{
			JobInfo: baseInfo,
			Step:    &agentv2.StageStepSpec{ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "../escape"},
		}); err == nil {
			t.Fatalf("expected error on path-traversal script name")
		}
	}
}

func startEmbeddedNATSForEngine(t *testing.T) (*natsserver.Server, string) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen free port: %v", err)
	}
	port := ln.Addr().(*net.TCPAddr).Port
	_ = ln.Close()

	opts := &natsserver.Options{
		Host:      "127.0.0.1",
		Port:      port,
		JetStream: true,
		StoreDir:  t.TempDir(),
		NoLog:     true,
		NoSigs:    true,
	}
	srv, err := natsserver.NewServer(opts)
	if err != nil {
		t.Fatalf("NewServer: %v", err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatalf("embedded NATS server failed to start")
	}
	t.Cleanup(func() {
		srv.Shutdown()
		srv.WaitForShutdown()
	})
	return srv, fmt.Sprintf("nats://127.0.0.1:%d", port)
}

func TestEndToEndEmbeddedNATSDispatchEngineOutboxAndAckSettlement(t *testing.T) {
	_, natsURL := startEmbeddedNATSForEngine(t)

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	client, err := natsclient.Connect(ctx, natsclient.Config{
		URL:    natsURL,
		HostID: "host-e2e-01",
	})
	if err != nil {
		t.Fatalf("natsclient.Connect: %v", err)
	}
	defer client.Close()

	if err := client.EnsureTopology(ctx, natsclient.TopologyConfig{StreamMaxBytes: 64 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	obStore, err := outbox.Open(t.TempDir())
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	obDisp, err := outbox.NewDispatcher(obStore, client, outbox.DispatcherConfig{
		InitialRetry: 20 * time.Millisecond,
		MaxRetry:     80 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("outbox.NewDispatcher: %v", err)
	}
	go func() { _ = obDisp.Run(ctx) }()

	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		if sctx.Stage == agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM {
			return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "e2e_clear"}, nil
		}
		if sctx.Stage == agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH {
			return StepResult{ExitCode: 0, ActivePID: 5555, LaunchVerified: true}, nil
		}
		return StepResult{ExitCode: 0}, nil
	}}

	mgr, err := NewManager(ManagerConfig{HostID: "host-e2e-01"}, exec, client, obDisp, nil, obStore)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	// Start host command consumer routing dispatch + completion ACK.
	cmdDone := make(chan error, 1)
	go func() {
		cmdDone <- client.ConsumeHostCommands(ctx, "host-e2e-01", "test_e2e_cons", func(_ context.Context, cmd natsclient.ReceivedCommand) natsclient.CommandOutcome {
			if cmd.Envelope == nil {
				return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
			}
			switch p := cmd.Envelope.Payload.(type) {
			case *agentv2.Envelope_StageDispatch:
				_ = mgr.Dispatch(p.StageDispatch)
			case *agentv2.Envelope_JobCompletionAck:
				_, _ = obStore.ApplyAck(p.JobCompletionAck)
			}
			return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
		})
	}()

	// Control plane publishes StageDispatchCommand onto STP_COMMANDS.
	dispatchEnv := &agentv2.Envelope{
		SchemaVersion:   2,
		TraceId:         "e2e-dispatch-1",
		EmittedAtUnixMs: time.Now().UnixMilli(),
		Payload: &agentv2.Envelope_StageDispatch{
			StageDispatch: &agentv2.StageDispatchCommand{
				CommandId:         "cmd-e2e-1",
				PlanRunId:         900,
				RootPlanRunId:     900,
				JobId:             9901,
				HostId:            "host-e2e-01",
				DeviceSerial:      "E2E-SER-01",
				ExecutionEpoch:    1,
				LeaseFencingToken: 123,
				SpecialtyKey:      "monkey",
				Steps: []*agentv2.StageStepSpec{
					{StepId: "pre", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
					{StepId: "launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
					{StepId: "disarm", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
				},
			},
		},
	}
	if _, err := client.PublishEventEnvelope(ctx, natsclient.HostCommandSubject("host-e2e-01", "dispatch"), "cmd-e2e-1", dispatchEnv); err != nil {
		t.Fatalf("publish dispatch: %v", err)
	}

	// Simulated control plane consumes STP_EVENTS for stp.events.job.9901.complete.
	evStream, err := client.JetStream().Stream(ctx, natsclient.StreamEvents)
	if err != nil {
		t.Fatalf("Stream(STP_EVENTS): %v", err)
	}
	cpCons, err := evStream.CreateOrUpdateConsumer(ctx, jetstream.ConsumerConfig{
		Durable:       "cp_complete_listener",
		AckPolicy:     jetstream.AckExplicitPolicy,
		FilterSubject: natsclient.JobEventSubject(9901, "complete"),
	})
	if err != nil {
		t.Fatalf("CreateOrUpdateConsumer: %v", err)
	}
	msg, err := cpCons.Next(jetstream.FetchMaxWait(5 * time.Second))
	if err != nil {
		t.Fatalf("waiting for JobCompletionReport on STP_EVENTS: %v", err)
	}
	_ = msg.Ack()

	var compEnv agentv2.Envelope
	if err := proto.Unmarshal(msg.Data(), &compEnv); err != nil {
		t.Fatalf("unmarshal completion envelope: %v", err)
	}
	rep := compEnv.GetJobCompletionReport()
	if rep == nil || rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED || !rep.GetHasLaunchReceipt() {
		t.Fatalf("unexpected JobCompletionReport: %+v", rep)
	}
	if len(rep.GetTerminalPayloadDigest()) != 64 {
		t.Fatalf("missing terminal_payload_digest: %q", rep.GetTerminalPayloadDigest())
	}

	// Control plane replies with JobCompletionAck -> outbox must settle to 0!
	ackEnv := &agentv2.Envelope{
		SchemaVersion:   2,
		TraceId:         "e2e-ack-1",
		EmittedAtUnixMs: time.Now().UnixMilli(),
		Payload: &agentv2.Envelope_JobCompletionAck{
			JobCompletionAck: &agentv2.JobCompletionAck{
				CompletionId:      rep.GetCompletionId(),
				JobId:             rep.GetJobId(),
				ExecutionEpoch:    rep.GetExecutionEpoch(),
				LeaseFencingToken: rep.GetLeaseFencingToken(),
				AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
				LeaseDisposition:  "released",
			},
		},
	}
	if _, err := client.PublishEventEnvelope(ctx, natsclient.HostCommandSubject("host-e2e-01", "ack"), "ack-9901", ackEnv); err != nil {
		t.Fatalf("publish ack: %v", err)
	}

	waitDeadline := time.Now().Add(3 * time.Second)
	for obStore.Len() > 0 {
		if time.Now().After(waitDeadline) {
			t.Fatalf("outbox did not clear after JobCompletionAck; len=%d", obStore.Len())
		}
		time.Sleep(15 * time.Millisecond)
	}

	// Also ensure metrics_json is valid JSON.
	var metrics map[string]any
	if err := json.Unmarshal([]byte(rep.GetMetricsJson()), &metrics); err != nil {
		t.Fatalf("invalid metrics_json %q: %v", rep.GetMetricsJson(), err)
	}

	cancel()
	<-cmdDone
	mgr.Wait()
}

func TestDispatchExclusivityDuplicateDedupeAndMissingDisarmNotExecuted(t *testing.T) {
	gate := make(chan struct{})
	started := make(chan struct{})
	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		if sctx.Step.GetStepId() == "block-pre" {
			close(started)
			<-gate
		}
		return StepResult{ExitCode: 0}, nil
	}}

	sink := &memSink{}
	ob := newMemOutbox()
	obStore, err := outbox.Open(t.TempDir())
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	mgr, err := NewManager(ManagerConfig{HostID: "h-dedupe"}, exec, sink, ob, nil, obStore)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	cmd1 := &agentv2.StageDispatchCommand{
		CommandId: "d1", PlanRunId: 10, RootPlanRunId: 10, JobId: 4001, HostId: "h-dedupe", DeviceSerial: "DEV-X",
		ExecutionEpoch: 1, LeaseFencingToken: 10,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "block-pre", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "powercycle_setup"},
			// Intentionally NO Stage 5A disarm step -> MUST report NOT_EXECUTED!
		},
	}
	if err := mgr.Dispatch(cmd1); err != nil {
		t.Fatalf("Dispatch(cmd1): %v", err)
	}
	<-started

	// Duplicate redelivery of same (job_id, epoch) -> ErrDuplicateJob.
	if err := mgr.Dispatch(cmd1); !errors.Is(err, ErrDuplicateJob) {
		t.Fatalf("expected ErrDuplicateJob, got %v", err)
	}

	// Concurrent different job on same device serial -> ErrDeviceBusy.
	cmdOther := proto.Clone(cmd1).(*agentv2.StageDispatchCommand)
	cmdOther.JobId = 4002
	if err := mgr.Dispatch(cmdOther); !errors.Is(err, ErrDeviceBusy) {
		t.Fatalf("expected ErrDeviceBusy for same serial, got %v", err)
	}

	close(gate)
	rep := ob.waitReport(t, 2*time.Second)
	mgr.Wait()

	if len(rep.GetDisarmResults()) != 1 ||
		rep.GetDisarmResults()[0].GetObligationFamily() != FamilyPowerCycle ||
		rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_NOT_EXECUTED {
		t.Fatalf("missing 5A disarm step must report NOT_EXECUTED, got %v", rep.GetDisarmResults())
	}

	// Outbox-backed dedupe: once completion sits unacked in obStore, re-dispatching same (job, epoch) returns ErrDuplicateJob.
	if _, err := obStore.Enqueue(rep); err != nil {
		t.Fatalf("obStore.Enqueue: %v", err)
	}
	if err := mgr.Dispatch(cmd1); !errors.Is(err, ErrDuplicateJob) {
		t.Fatalf("expected ErrDuplicateJob when report already pending in outbox, got %v", err)
	}
}

func TestManagerShutdownExecutesBounded5ADisarmAndSkips5B(t *testing.T) {
	t.Run("shutdown_runs_5A_and_skips_5B", func(t *testing.T) {
		var ran5A, ran5B atomic.Bool
		inLoop := make(chan struct{})
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			switch sctx.Step.GetStepId() {
			case "s4a":
				select {
				case <-inLoop:
				default:
					close(inLoop)
				}
				<-ctx.Done()
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			case "s5a":
				ran5A.Store(true)
				if ctx.Err() != nil {
					t.Errorf("disarmCtx was prematurely cancelled during Shutdown: %v", ctx.Err())
				}
				return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "shutdown_disarm_clear"}, nil
			case "s5b":
				ran5B.Store(true)
				return StepResult{ExitCode: 0}, nil
			default:
				return StepResult{ExitCode: 0}, nil
			}
		}}
		sink := &memSink{}
		ob := newMemOutbox()
		mgr, err := NewManager(ManagerConfig{HostID: "h-shut"}, exec, sink, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}

		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "shut-1", PlanRunId: 1, RootPlanRunId: 1, JobId: 9501, HostId: "h-shut", DeviceSerial: "S-SHUT-1",
			ExecutionEpoch: 1, LeaseFencingToken: 71, SpecialtyKey: "monkey", EffectiveDurationSeconds: 30,
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s2", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_setup"},
				{StepId: "s4a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "probe_process"},
				{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
				{StepId: "s5b", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5B_COLLECT, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "scan_logs"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		<-inLoop

		shutCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		if err := mgr.Shutdown(shutCtx); err != nil {
			t.Fatalf("Shutdown returned error: %v", err)
		}

		rep := ob.waitReport(t, 2*time.Second)
		if !ran5A.Load() {
			t.Fatalf("R2 regression: Shutdown must execute 5A Device Disarm")
		}
		if ran5B.Load() {
			t.Fatalf("Shutdown must skip 5B Result Collect")
		}
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED || rep.GetTerminationReason() != "agent_shutdown" {
			t.Fatalf("unexpected shutdown terminal status/reason: %v / %q", rep.GetTerminalStatus(), rep.GetTerminationReason())
		}
		if len(rep.GetDisarmResults()) != 1 || rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
			t.Fatalf("expected monkey=CONFIRMED after shutdown 5A disarm, got %v", rep.GetDisarmResults())
		}
	})

	t.Run("shutdown_deadline_cancels_hung_5A_and_records_incomplete", func(t *testing.T) {
		var ran5A atomic.Bool
		inLoop := make(chan struct{})
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			switch sctx.Step.GetStepId() {
			case "s4a":
				select {
				case <-inLoop:
				default:
					close(inLoop)
				}
				<-ctx.Done()
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			case "s5a":
				ran5A.Store(true)
				<-ctx.Done()
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			default:
				return StepResult{ExitCode: 0}, nil
			}
		}}
		sink := &memSink{}
		ob := newMemOutbox()
		mgr, _ := NewManager(ManagerConfig{HostID: "h-shut2"}, exec, sink, ob, nil, nil)
		_ = mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "shut-2", PlanRunId: 1, RootPlanRunId: 1, JobId: 9502, HostId: "h-shut2", DeviceSerial: "S-SHUT-2",
			ExecutionEpoch: 1, LeaseFencingToken: 72, SpecialtyKey: "monkey", EffectiveDurationSeconds: 30,
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s2", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_setup"},
				{StepId: "s4a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "probe_process"},
				{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
			},
		})
		<-inLoop

		shutCtx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
		defer cancel()
		err := mgr.Shutdown(shutCtx)
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("expected DeadlineExceeded on hung 5A, got %v", err)
		}
		rep := ob.waitReport(t, 2*time.Second)
		if !ran5A.Load() {
			t.Fatalf("expected 5A to start before shutdown deadline")
		}
		if len(rep.GetDisarmResults()) != 1 || rep.GetDisarmResults()[0].GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE {
			t.Fatalf("expected INCOMPLETE after hung 5A cancelled at shutdown deadline, got %v", rep.GetDisarmResults())
		}
	})
}

func TestZeroValueFencingRejectedAndStaleEpochDispatchRejected(t *testing.T) {
	inLoop := make(chan struct{})
	exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
		if sctx.Step.GetStepId() == "s4a" {
			select {
			case <-inLoop:
			default:
				close(inLoop)
			}
			<-ctx.Done()
			return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
		}
		return StepResult{ExitCode: 0, ReadbackConfirmed: true}, nil
	}}
	sink := &memSink{}
	ob := newMemOutbox()
	mgr, _ := NewManager(ManagerConfig{HostID: "h-fence"}, exec, sink, ob, nil, nil)

	cmdEpoch2 := &agentv2.StageDispatchCommand{
		CommandId: "f-2", PlanRunId: 1, RootPlanRunId: 1, JobId: 9601, HostId: "h-fence", DeviceSerial: "S-FENCE",
		ExecutionEpoch: 2, LeaseFencingToken: 88, EffectiveDurationSeconds: 30,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "s4a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "probe_process"},
		},
	}
	if err := mgr.Dispatch(cmdEpoch2); err != nil {
		t.Fatalf("Dispatch(epoch=2): %v", err)
	}
	<-inLoop

	// R3.1: Zero-value epoch/lease AbortCommand MUST be rejected (cannot bypass fencing).
	if err := mgr.HandleAbort(&agentv2.AbortCommand{
		JobId: 9601, DeviceSerial: "S-FENCE", ExecutionEpoch: 0, LeaseFencingToken: 0, Force: true, SkipDisarm: true,
	}); !errors.Is(err, ErrStaleFencing) {
		t.Fatalf("expected ErrStaleFencing for zero epoch+lease abort, got %v", err)
	}
	if err := mgr.HandleAbort(&agentv2.AbortCommand{
		JobId: 9601, DeviceSerial: "S-FENCE", ExecutionEpoch: 2, LeaseFencingToken: 0, Force: true, SkipDisarm: true,
	}); !errors.Is(err, ErrStaleFencing) {
		t.Fatalf("expected ErrStaleFencing for zero lease abort, got %v", err)
	}

	// R3.1: Zero-value lease JobResumeResponse MUST be rejected and NOT advance epoch.
	if err := mgr.HandleResumeResponse(&agentv2.JobResumeResponse{
		RequestId: "spoof-req", JobId: 9601, Granted: true, GrantedExecutionEpoch: 5, LeaseFencingToken: 0,
	}); !errors.Is(err, ErrStaleFencing) {
		t.Fatalf("expected ErrStaleFencing for zero lease resume response, got %v", err)
	}

	// R3.2: Stale epoch=1 dispatch while job is active at epoch=2 MUST return ErrStaleFencing (not ErrDeviceBusy).
	cmdEpoch1 := proto.Clone(cmdEpoch2).(*agentv2.StageDispatchCommand)
	cmdEpoch1.CommandId = "f-1"
	cmdEpoch1.ExecutionEpoch = 1
	if err := mgr.Dispatch(cmdEpoch1); !errors.Is(err, ErrStaleFencing) {
		t.Fatalf("expected ErrStaleFencing for stale epoch=1 dispatch while active at epoch=2, got %v", err)
	}

	// Valid abort with exact fencing stops job cleanly at epoch=2 (confirming spoofed resume did not bump to 5).
	if err := mgr.HandleAbort(&agentv2.AbortCommand{
		JobId: 9601, DeviceSerial: "S-FENCE", ExecutionEpoch: 2, LeaseFencingToken: 88, Force: true,
	}); err != nil {
		t.Fatalf("valid HandleAbort: %v", err)
	}
	rep := ob.waitReport(t, 2*time.Second)
	mgr.Wait()
	if rep.GetExecutionEpoch() != 2 {
		t.Fatalf("expected final epoch 2 (unaffected by spoofed resume), got %d", rep.GetExecutionEpoch())
	}

	// R3.2: Even after job finishes & leaves activeJobs, delayed stale epoch=1 dispatch MUST still return ErrStaleFencing.
	if err := mgr.Dispatch(cmdEpoch1); !errors.Is(err, ErrStaleFencing) {
		t.Fatalf("expected ErrStaleFencing for delayed stale epoch=1 after completion, got %v", err)
	}
}

func TestBuiltinStopProcessReadbackErrorAndPinnedVersionAndEnvSanitization(t *testing.T) {
	// R4: stop_process readback transport error MUST classify as READBACK_FAILED (not FAILED).
	var psCalls atomic.Int32
	flakyReadbackADB := &fakeADBShell{
		handler: func(_ string, cmd string) (adb.ShellResult, error) {
			if strings.HasPrefix(cmd, "ps -A") {
				n := psCalls.Add(1)
				if n == 1 {
					return adb.ShellResult{ExitCode: 0, Stdout: []byte("PID ARGS\n4321 sh /sdcard/Stress.sh\n")}, nil
				}
				return adb.ShellResult{}, errors.New("adb transport closed during readback")
			}
			return adb.ShellResult{ExitCode: 0}, nil
		},
	}
	rbExec := NewDefaultStepExecutor(flakyReadbackADB, nil, t.TempDir())
	res, err := rbExec.Execute(context.Background(), StepContext{
		JobInfo: JobInfo{JobID: 1, DeviceSerial: "D-R4"},
		Step:    &agentv2.StageStepSpec{ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "stop_process"},
		Params:  map[string]any{"process_name": "Stress.sh"},
	})
	if err == nil || !res.ReadbackFailed {
		t.Fatalf("expected error + ReadbackFailed=true, got res=%+v err=%v", res, err)
	}
	if status, _ := ClassifyDisarmOutcome(res, err); status != agentv2.DisarmResultStatus_DISARM_RESULT_READBACK_FAILED {
		t.Fatalf("R4 regression: ClassifyDisarmOutcome = %v, want DISARM_RESULT_READBACK_FAILED", status)
	}

	if runtime.GOOS == "windows" {
		return
	}

	// R5: Pinned action_version MUST fail closed and NEVER silently fall back to unversioned dir.
	scriptsDir := t.TempDir()
	unversionedDir := filepath.Join(scriptsDir, "powercycle_disarm")
	if err := os.MkdirAll(unversionedDir, 0o755); err != nil {
		t.Fatalf("MkdirAll: %v", err)
	}
	if err := os.WriteFile(filepath.Join(unversionedDir, "run.sh"), []byte("#!/bin/sh\necho WRONG_UNVERSIONED\n"), 0o755); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}
	pinExec := NewDefaultStepExecutor(nil, nil, scriptsDir)
	if _, err := pinExec.Execute(context.Background(), StepContext{
		JobInfo: JobInfo{JobID: 1, DeviceSerial: "D-R5"},
		Step: &agentv2.StageStepSpec{
			ActionKind:    agentv2.ActionKind_ACTION_KIND_SCRIPT,
			ActionName:    "powercycle_disarm",
			ActionVersion: "1.0.12",
		},
	}); err == nil {
		t.Fatalf("R5 regression: missing pinned version 1.0.12 silently fell back to unversioned script")
	}

	// R6: External scripts & 4C custom loops MUST NOT receive STP_NATS_* or daemon secrets in env.
	envDir := filepath.Join(scriptsDir, "dump_env", "1.0.0")
	if err := os.MkdirAll(envDir, 0o755); err != nil {
		t.Fatalf("MkdirAll: %v", err)
	}
	if err := os.WriteFile(filepath.Join(envDir, "run.sh"), []byte("#!/bin/sh\nenv\n"), 0o755); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}
	rawRunner := &execrunner.Runner{
		BaseEnv: []string{
			"PATH=/usr/bin:/bin",
			"STP_NATS_PASSWORD=super-secret-nats-pass",
			"STP_NATS_TOKEN=super-secret-nats-token",
			"STP_NATS_URL=nats://user:super-secret-url@198.51.100.10:4222",
			"STP_NATS_CREDS_FILE=/etc/stp/host.creds",
			"STP_AGENT_SECRET=legacy-shared-secret",
			"DATABASE_URL=postgres://u:p@198.51.100.11/db",
		},
	}
	secExec := NewDefaultStepExecutor(nil, rawRunner, scriptsDir)
	envRes, envErr := secExec.Execute(context.Background(), StepContext{
		JobInfo: JobInfo{JobID: 99, PlanRunID: 1, RootPlanRunID: 1, HostID: "h1", DeviceSerial: "D-R6", ExecutionEpoch: 1, LeaseFencingToken: 777},
		Stage:   agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM,
		Step: &agentv2.StageStepSpec{
			StepId:        "custom-4c-env",
			ActionKind:    agentv2.ActionKind_ACTION_KIND_SCRIPT,
			ActionName:    "dump_env",
			ActionVersion: "1.0.0",
		},
	})
	if envErr != nil || envRes.ExitCode != 0 {
		t.Fatalf("env dump script failed: res=%+v err=%v", envRes, envErr)
	}
	for _, forbidden := range []string{
		"STP_NATS_PASSWORD", "super-secret-nats-pass",
		"STP_NATS_TOKEN", "super-secret-nats-token",
		"STP_NATS_URL", "super-secret-url",
		"STP_NATS_CREDS_FILE", "STP_AGENT_SECRET", "legacy-shared-secret", "DATABASE_URL",
	} {
		if strings.Contains(envRes.Stdout, forbidden) {
			t.Fatalf("R6 regression: child script env leaked %q:\n%s", forbidden, envRes.Stdout)
		}
	}
	if !strings.Contains(envRes.Stdout, "STP_JOB_ID=99") || !strings.Contains(envRes.Stdout, "STP_LEASE_FENCING_TOKEN=777") {
		t.Fatalf("expected standard STP job vars in child env, got:\n%s", envRes.Stdout)
	}
}

type failingFreezeCollector struct{}

func (failingFreezeCollector) FreezeBaseline(_ context.Context, _ JobInfo) (int64, error) {
	return 0, errors.New("permission denied on /data/aee_exp")
}
func (failingFreezeCollector) Run(ctx context.Context, _ JobInfo, _ func(*agentv2.CollectorHealthReport), _ func(*agentv2.LogOccurrenceSummary)) error {
	<-ctx.Done()
	return nil
}
func (failingFreezeCollector) FlushFinal(_ context.Context, _ JobInfo) (CollectorWatermark, error) {
	return CollectorWatermark{Complete: false}, nil
}

func TestLaunchReceiptVerifiedTruthfulnessAndFreezeBaselineDegradesTeardown(t *testing.T) {
	sink := &memSink{}
	ob := newMemOutbox()
	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		switch sctx.Step.GetStepId() {
		case "launch-unverified":
			// ExitCode 0 without LaunchVerified=true MUST report LaunchReceipt.Verified=false (N2).
			return StepResult{ExitCode: 0, LaunchVerified: false}, nil
		case "launch-step1":
			return StepResult{ExitCode: 0, ActivePID: 1234, SegmentID: "seg-a", LaunchVerified: true}, nil
		case "launch-step2":
			// Second step without PID must NOT wipe out step 1's ActivePID/Verified (N2).
			return StepResult{ExitCode: 0}, nil
		default:
			return StepResult{ExitCode: 0}, nil
		}
	}}
	mgr, _ := NewManager(ManagerConfig{HostID: "h-n2n5"}, exec, sink, ob, func(_ JobInfo) LogCollector {
		return failingFreezeCollector{}
	}, nil)

	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "n2n5-1", PlanRunId: 1, RootPlanRunId: 1, JobId: 9701, HostId: "h-n2n5", DeviceSerial: "D-N2-1",
		ExecutionEpoch: 1, LeaseFencingToken: 11,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "launch-unverified", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
		},
	}); err != nil {
		t.Fatalf("Dispatch(1): %v", err)
	}
	rep1 := ob.waitReport(t, 2*time.Second)
	mgr.Wait()

	// N2: Verified must be false when LaunchVerified is false.
	if len(sink.launches) != 1 || sink.launches[0].GetVerified() {
		t.Fatalf("N2 regression: expected LaunchReceipt.Verified=false, got %+v", sink.launches)
	}
	// N5: FreezeBaseline failure must mark teardown_status=collect_degraded and log_stream_complete=false.
	if rep1.GetTeardownStatus() != "collect_degraded" || rep1.GetLogStreamComplete() {
		t.Fatalf("N5 regression: expected teardown_status=collect_degraded & log_stream_complete=false, got %q / %v", rep1.GetTeardownStatus(), rep1.GetLogStreamComplete())
	}

	// N2 multi-step merge: step 2 must not clobber step 1 ActivePID / SegmentID / Verified.
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "n2n5-2", PlanRunId: 1, RootPlanRunId: 1, JobId: 9702, HostId: "h-n2n5", DeviceSerial: "D-N2-2",
		ExecutionEpoch: 1, LeaseFencingToken: 12,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "launch-step1", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
			{StepId: "launch-step2", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
		},
	}); err != nil {
		t.Fatalf("Dispatch(2): %v", err)
	}
	_ = ob.waitReport(t, 2*time.Second)
	mgr.Wait()
	if len(sink.launches) != 2 || sink.launches[1].GetActivePid() != 1234 || sink.launches[1].GetSegmentId() != "seg-a" || !sink.launches[1].GetVerified() {
		t.Fatalf("N2 multi-step merge regression: got %+v", sink.launches[1])
	}
}

func TestOfflineExpectedSpecialtiesSkipImplicit4ABootCompletedGate(t *testing.T) {
	if !IsOfflineExpected("power-cycle", nil) || !IsOfflineExpected("aging-ddr", nil) || !IsOfflineExpected("flash", nil) {
		t.Fatalf("IsOfflineExpected returned false for expected-offline specialties")
	}
	if IsOfflineExpected("monkey", nil) || IsOfflineExpected("mtbf", nil) {
		t.Fatalf("IsOfflineExpected returned true for always-online specialties")
	}
	if !IsOfflineExpected("", []*agentv2.StageStepSpec{{ActionName: "script:powercycle_setup"}}) {
		t.Fatalf("IsOfflineExpected missed powercycle_setup step")
	}
	// R2: Single-Plan combined Stage 1 FLASH + Stage 3/4A monkey (with or without explicit specialty_key)
	// MUST NOT disable Stage 4A sys.boot_completed=1!
	combinedFlashMonkeySteps := []*agentv2.StageStepSpec{
		{StepId: "flash", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "flash_firmware"},
		{StepId: "launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
		{StepId: "mon", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
	}
	if IsOfflineExpected("monkey", combinedFlashMonkeySteps) {
		t.Fatalf("R2 regression: Stage 1 flash_firmware must NOT mark combined monkey plan as offline-expected")
	}
	if IsOfflineExpected("", combinedFlashMonkeySteps) {
		t.Fatalf("R2 regression: Stage 1 flash_firmware + Stage 3/4A steps with empty specialty must NOT disable 4A boot gate")
	}
	if !IsOfflineExpected("", []*agentv2.StageStepSpec{
		{StepId: "flash-only", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "flash_firmware"},
	}) {
		t.Fatalf("pure Stage 1 flash-only plan should remain offline-expected")
	}

	var bootChecks atomic.Int32
	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		if NormalizeActionName(sctx.Step.GetActionName()) == "check_boot_completed" {
			bootChecks.Add(1)
			return StepResult{ExitCode: 1, Stdout: "0"}, nil
		}
		return StepResult{ExitCode: 0, LaunchVerified: true, ReadbackConfirmed: true}, nil
	}}

	sink := &memSink{}
	ob := newMemOutbox()
	mgr, err := NewManager(ManagerConfig{
		HostID:                     "h-offline-policy",
		DefaultMonitorInterval:     15 * time.Millisecond,
		MonitorFailureThreshold:    2,
		RequireBootCompleted4A:     true,
		BootCompletedRestartBudget: time.Millisecond,
	}, exec, sink, ob, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	// 1. power-cycle with RequireBootCompleted4A=true MUST skip implicit boot gate and complete cleanly!
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "pc-1", PlanRunId: 1, RootPlanRunId: 1, JobId: 9801, HostId: "h-offline-policy", DeviceSerial: "D-PC",
		ExecutionEpoch: 1, LeaseFencingToken: 1, SpecialtyKey: "power-cycle", EffectiveDurationSeconds: 1,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
			{StepId: "disarm", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
		},
	}); err != nil {
		t.Fatalf("Dispatch(power-cycle): %v", err)
	}
	repPC := ob.waitReport(t, 4*time.Second)
	mgr.Wait()
	if repPC.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
		t.Fatalf("power-cycle job unexpectedly failed under RequireBootCompleted4A=true: status=%v reason=%s", repPC.GetTerminalStatus(), repPC.GetTerminationReason())
	}
	if bootChecks.Load() != 0 {
		t.Fatalf("expected 0 implicit check_boot_completed calls for power-cycle, got %d", bootChecks.Load())
	}

	// 2. monkey with RequireBootCompleted4A=true MUST enforce implicit boot gate and fail when boot_completed=0.
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "mk-1", PlanRunId: 2, RootPlanRunId: 2, JobId: 9802, HostId: "h-offline-policy", DeviceSerial: "D-MK",
		ExecutionEpoch: 1, LeaseFencingToken: 2, SpecialtyKey: "monkey", EffectiveDurationSeconds: 5,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
		},
	}); err != nil {
		t.Fatalf("Dispatch(monkey): %v", err)
	}
	repMK := ob.waitReport(t, 3*time.Second)
	mgr.Wait()
	if repMK.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_FAILED || bootChecks.Load() < 2 {
		t.Fatalf("expected monkey to fail on implicit boot gate, got status=%v bootChecks=%d", repMK.GetTerminalStatus(), bootChecks.Load())
	}

	// 3. R2: Combined single-Plan 1.FLASH (flash_firmware) + 3.TEST_LAUNCH + 4A (monkey)
	//    MUST still enforce implicit sys.boot_completed=1 gate during Stage 4A!
	bootChecks.Store(0)
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "r2-flash-monkey", PlanRunId: 3, RootPlanRunId: 3, JobId: 9803, HostId: "h-offline-policy", DeviceSerial: "D-FM",
		ExecutionEpoch: 1, LeaseFencingToken: 3, SpecialtyKey: "monkey", EffectiveDurationSeconds: 5,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "flash", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "flash_firmware"},
			{StepId: "launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
			{StepId: "mon", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
		},
	}); err != nil {
		t.Fatalf("Dispatch(flash+monkey): %v", err)
	}
	repFM := ob.waitReport(t, 3*time.Second)
	mgr.Wait()
	if repFM.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_FAILED || bootChecks.Load() < 2 {
		t.Fatalf("R2 regression: combined 1.FLASH+4A monkey job skipped implicit boot gate: status=%v bootChecks=%d", repFM.GetTerminalStatus(), bootChecks.Load())
	}
}

type typedHealthErr struct {
	status agentv2.CollectorHealthStatus
	msg    string
}

func (e typedHealthErr) Error() string { return e.msg }
func (e typedHealthErr) CollectorHealthStatus() agentv2.CollectorHealthStatus {
	return e.status
}

type typedFailingFreezeCollector struct {
	err error
}

func (c typedFailingFreezeCollector) FreezeBaseline(_ context.Context, _ JobInfo) (int64, error) {
	return 0, c.err
}
func (c typedFailingFreezeCollector) Run(_ context.Context, _ JobInfo, _ func(*agentv2.CollectorHealthReport), _ func(*agentv2.LogOccurrenceSummary)) error {
	return nil
}
func (c typedFailingFreezeCollector) FlushFinal(_ context.Context, _ JobInfo) (CollectorWatermark, error) {
	return CollectorWatermark{}, nil
}

func TestEngineFreezeBaselinePreservesTypedPermissionDeniedHealth(t *testing.T) {
	sink := &memSink{}
	ob := newMemOutbox()
	mgr, err := NewManager(
		ManagerConfig{HostID: "h-perm"},
		&funcExecutor{fn: func(_ context.Context, _ StepContext) (StepResult, error) {
			return StepResult{ExitCode: 0, LaunchVerified: true, ActivePID: 101}, nil
		}},
		sink,
		ob,
		func(_ JobInfo) LogCollector {
			return typedFailingFreezeCollector{err: typedHealthErr{
				status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED,
				msg:    "cat /data/aee_exp/db_history: permission denied",
			}}
		},
		nil,
	)
	if err != nil {
		t.Fatal(err)
	}
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "perm-1", PlanRunId: 1, RootPlanRunId: 1, JobId: 9901, HostId: "h-perm", DeviceSerial: "D-PERM",
		ExecutionEpoch: 1, LeaseFencingToken: 1,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
		},
	}); err != nil {
		t.Fatal(err)
	}
	rep := ob.waitReport(t, 4*time.Second)
	mgr.Wait()
	if rep.GetLogStreamComplete() {
		t.Fatalf("expected LogStreamComplete=false when baseline freeze failed")
	}
	sink.mu.Lock()
	defer sink.mu.Unlock()
	foundPerm := false
	for _, h := range sink.health {
		if h.GetStatus() == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED {
			foundPerm = true
			break
		}
	}
	if !foundPerm {
		t.Fatalf("expected COLLECTOR_HEALTH_PERMISSION_DENIED in health reports, got %+v", sink.health)
	}
}

type failingOccPublishSink struct {
	memSink
	occAttempts atomic.Int32
}

func (s *failingOccPublishSink) PublishEventEnvelope(ctx context.Context, subject, msgID string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	if _, isOcc := env.Payload.(*agentv2.Envelope_LogOccurrenceSummary); isOcc {
		s.occAttempts.Add(1)
		return nil, errors.New("simulated jetstream unavailable")
	}
	return s.memSink.PublishEventEnvelope(ctx, subject, msgID, env)
}

type flushEmittingCollector struct {
	emitOcc func(*agentv2.LogOccurrenceSummary)
}

func (c *flushEmittingCollector) SetEmitters(_ func(*agentv2.CollectorHealthReport), emitOcc func(*agentv2.LogOccurrenceSummary)) {
	c.emitOcc = emitOcc
}
func (c *flushEmittingCollector) FreezeBaseline(_ context.Context, _ JobInfo) (int64, error) {
	return time.Now().UnixMilli(), nil
}
func (c *flushEmittingCollector) Run(ctx context.Context, _ JobInfo, _ func(*agentv2.CollectorHealthReport), _ func(*agentv2.LogOccurrenceSummary)) error {
	<-ctx.Done()
	return nil
}
func (c *flushEmittingCollector) FlushFinal(_ context.Context, _ JobInfo) (CollectorWatermark, error) {
	if c.emitOcc != nil {
		c.emitOcc(&agentv2.LogOccurrenceSummary{
			OccurrenceKey: "occ-flush-fail",
			StreamSeq:     1,
		})
	}
	return CollectorWatermark{FinalSeq: 1, OccurrenceCount: 1, Complete: true}, nil
}

func TestEngineLogOccurrencePublishFailureForcesIncompleteWatermark(t *testing.T) {
	sink := &failingOccPublishSink{}
	ob := newMemOutbox()
	mgr, err := NewManager(
		ManagerConfig{HostID: "h-occ-fail"},
		&funcExecutor{fn: func(_ context.Context, _ StepContext) (StepResult, error) {
			return StepResult{ExitCode: 0, LaunchVerified: true, ActivePID: 102}, nil
		}},
		sink,
		ob,
		func(_ JobInfo) LogCollector { return &flushEmittingCollector{} },
		nil,
	)
	if err != nil {
		t.Fatal(err)
	}
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "occfail-1", PlanRunId: 2, RootPlanRunId: 2, JobId: 9902, HostId: "h-occ-fail", DeviceSerial: "D-OCC",
		ExecutionEpoch: 1, LeaseFencingToken: 2,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
		},
	}); err != nil {
		t.Fatal(err)
	}
	rep := ob.waitReport(t, 4*time.Second)
	mgr.Wait()
	if sink.occAttempts.Load() != 3 {
		t.Fatalf("expected 3 bounded publish retry attempts, got %d", sink.occAttempts.Load())
	}
	if rep.GetLogStreamComplete() {
		t.Fatalf("fail-closed violation: LogStreamComplete MUST be false after exhausted LogOccurrenceSummary publish failure")
	}
	if rep.GetLogStreamFinalSeq() != 1 || rep.GetLogOccurrenceCount() != 1 {
		t.Fatalf("expected watermark seq=1 occ=1 from FlushFinal, got seq=%d occ=%d", rep.GetLogStreamFinalSeq(), rep.GetLogOccurrenceCount())
	}
}
