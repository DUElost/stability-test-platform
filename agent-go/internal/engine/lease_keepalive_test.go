package engine

import (
	"context"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats.go/jetstream"
	"google.golang.org/protobuf/proto"
)

type keepaliveSink struct {
	mu         sync.Mutex
	progress   []*agentv2.StageProgressEvent
	byJob      map[int64][]*agentv2.StageProgressEvent
	envByJob   map[int64]int
	allEnvSeen int
}

func newKeepaliveSink() *keepaliveSink {
	return &keepaliveSink{
		byJob:    make(map[int64][]*agentv2.StageProgressEvent),
		envByJob: make(map[int64]int),
	}
}

func (s *keepaliveSink) PutJobProgress(_ context.Context, ev *agentv2.StageProgressEvent) (uint64, error) {
	cp := proto.Clone(ev).(*agentv2.StageProgressEvent)
	s.mu.Lock()
	s.progress = append(s.progress, cp)
	s.byJob[cp.GetJobId()] = append(s.byJob[cp.GetJobId()], cp)
	n := uint64(len(s.progress))
	s.mu.Unlock()
	return n, nil
}

func (s *keepaliveSink) PublishEventEnvelope(_ context.Context, _ string, _ string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	s.mu.Lock()
	s.allEnvSeen++
	if p, ok := env.Payload.(*agentv2.Envelope_StageProgress); ok && p.StageProgress != nil {
		s.envByJob[p.StageProgress.GetJobId()]++
	}
	s.mu.Unlock()
	return &jetstream.PubAck{Stream: "STP_EVENTS", Sequence: 1}, nil
}

func (s *keepaliveSink) jobSnapshot(jobID int64) ([]*agentv2.StageProgressEvent, int, int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	evs := make([]*agentv2.StageProgressEvent, len(s.byJob[jobID]))
	copy(evs, s.byJob[jobID])
	return evs, len(s.progress), s.envByJob[jobID]
}

func (s *keepaliveSink) totalProgress() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.progress)
}

type keepaliveOutbox struct {
	mu        sync.Mutex
	reports   []*agentv2.JobCompletionReport
	ch        chan *agentv2.JobCompletionReport
	onEnqueue func(*agentv2.JobCompletionReport)
}

func newKeepaliveOutbox() *keepaliveOutbox {
	return &keepaliveOutbox{ch: make(chan *agentv2.JobCompletionReport, 8)}
}

func (o *keepaliveOutbox) EnqueueAndNotify(rep *agentv2.JobCompletionReport) (*agentv2.JobCompletionReport, error) {
	cp := proto.Clone(rep).(*agentv2.JobCompletionReport)
	if o.onEnqueue != nil {
		o.onEnqueue(cp)
	}
	o.mu.Lock()
	o.reports = append(o.reports, cp)
	o.mu.Unlock()
	o.ch <- cp
	return cp, nil
}

func (o *keepaliveOutbox) waitReport(t *testing.T, timeout time.Duration) *agentv2.JobCompletionReport {
	t.Helper()
	select {
	case r := <-o.ch:
		return r
	case <-time.After(timeout):
		t.Fatalf("timed out waiting for JobCompletionReport")
		return nil
	}
}

func waitUntil(t *testing.T, timeout time.Duration, desc string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", desc)
}

func TestLeaseKeepalivePeriodicKVRefreshWithoutEventAmplification(t *testing.T) {
	sink := newKeepaliveSink()
	outbox := newKeepaliveOutbox()
	stepStarted := make(chan struct{})
	releaseStep := make(chan struct{})
	var startedOnce sync.Once

	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		if sctx.Step.GetStepId() == "s2-pre" {
			startedOnce.Do(func() { close(stepStarted) })
			<-releaseStep
		}
		return StepResult{ExitCode: 0}, nil
	}}
	mgr, err := NewManager(ManagerConfig{
		HostID:                 "h-ka-periodic",
		LeaseKeepaliveInterval: 50 * time.Millisecond,
	}, exec, sink, outbox, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	const jobID int64 = 9101
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "ka-periodic", PlanRunId: 11, RootPlanRunId: 11, JobId: jobID,
		HostId: "h-ka-periodic", DeviceSerial: "KA-SER-1", ExecutionEpoch: 2, LeaseFencingToken: 42,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "s2-pre", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}
	<-stepStarted

	// Wait until several keepalive ticks have hit the KV bucket.
	waitUntil(t, 3*time.Second, "keepalive KV refreshes", func() bool {
		evs, _, _ := sink.jobSnapshot(jobID)
		return len(evs) >= 4
	})
	evs, _, progressEnvs := sink.jobSnapshot(jobID)
	if progressEnvs != 1 {
		t.Fatalf("keepalive must not publish STP_EVENTS; got %d StageProgress envelopes (want 1 from step start)", progressEnvs)
	}
	for _, ev := range evs {
		if ev.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_UNSPECIFIED {
			t.Fatalf("keepalive wrote WORKFLOW_STAGE_UNSPECIFIED")
		}
		if ev.GetStage() != agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST ||
			ev.GetStepId() != "s2-pre" ||
			ev.GetOutcome() != agentv2.StageExecutionOutcome_STAGE_OUTCOME_RUNNING {
			t.Fatalf("keepalive lost real progress identity: stage=%v step=%q outcome=%v",
				ev.GetStage(), ev.GetStepId(), ev.GetOutcome())
		}
		if ev.GetJobId() != jobID || ev.GetExecutionEpoch() != 2 || ev.GetLeaseFencingToken() != 42 {
			t.Fatalf("keepalive lost fencing identity: %v", ev)
		}
	}
	lastBefore := evs[len(evs)-1].GetEmittedAtUnixMs()
	firstBefore := evs[0].GetEmittedAtUnixMs()
	if lastBefore < firstBefore {
		t.Fatalf("keepalive emitted_at went backwards: first=%d last=%d", firstBefore, lastBefore)
	}

	// Hold the step a bit longer to verify timestamps keep advancing without
	// any additional STP_EVENTS write.
	waitUntil(t, 2*time.Second, "timestamp refresh", func() bool {
		snap, _, _ := sink.jobSnapshot(jobID)
		return len(snap) > 0 && snap[len(snap)-1].GetEmittedAtUnixMs() > lastBefore
	})
	_, _, progressEnvs = sink.jobSnapshot(jobID)
	if progressEnvs != 1 {
		t.Fatalf("STP_EVENTS grew during steady-state keepalive: %d", progressEnvs)
	}

	// Stop must happen before the terminal report is enqueued: hold the outbox
	// for several intervals and verify zero KV writes occur meanwhile.
	var (
		countAtEnqueue atomic.Int64
		countAfterDone atomic.Int64
	)
	outbox.onEnqueue = func(*agentv2.JobCompletionReport) {
		countAtEnqueue.Store(int64(sink.totalProgress()))
		time.Sleep(180 * time.Millisecond)
		countAfterDone.Store(int64(sink.totalProgress()))
	}
	close(releaseStep)
	rep := outbox.waitReport(t, 4*time.Second)
	mgr.Wait()
	if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
		t.Fatalf("terminal status = %v, want COMPLETED", rep.GetTerminalStatus())
	}
	if countAtEnqueue.Load() == 0 {
		t.Fatalf("enqueue hook did not observe prior KV writes")
	}
	if got := countAfterDone.Load(); got != countAtEnqueue.Load() {
		t.Fatalf("keepalive kept writing after stop before EnqueueAndNotify: at_enqueue=%d after=%d",
			countAtEnqueue.Load(), got)
	}
	afterWait := sink.totalProgress()
	time.Sleep(160 * time.Millisecond)
	if got := sink.totalProgress(); got != afterWait {
		t.Fatalf("keepalive goroutine still writing after terminal: %d -> %d", afterWait, got)
	}
}

func TestLeaseKeepaliveWritesInitialSnapshotBeforeFlashKLaneAcquire(t *testing.T) {
	sink := newKeepaliveSink()
	outbox := newKeepaliveOutbox()
	job1Started := make(chan struct{})
	releaseJob1 := make(chan struct{})
	var job1Once, job2Ran sync.Once
	var job2Started atomic.Bool

	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		switch sctx.Step.GetStepId() {
		case "flash-block":
			job1Once.Do(func() { close(job1Started) })
			<-releaseJob1
		case "flash-queued":
			job2Ran.Do(func() { job2Started.Store(true) })
		}
		return StepResult{ExitCode: 0}, nil
	}}
	mgr, err := NewManager(ManagerConfig{
		HostID:                 "h-ka-klane",
		FlashKLaneLimit:        1,
		LeaseKeepaliveInterval: 50 * time.Millisecond,
	}, exec, sink, outbox, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	const job1ID, job2ID int64 = 9201, 9202
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "ka-k1", PlanRunId: 21, RootPlanRunId: 21, JobId: job1ID,
		HostId: "h-ka-klane", DeviceSerial: "KA-SER-K1", ExecutionEpoch: 1, LeaseFencingToken: 51,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "flash-block", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "flash_firmware"},
		},
	}); err != nil {
		t.Fatalf("Dispatch job1: %v", err)
	}
	<-job1Started

	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "ka-k2", PlanRunId: 22, RootPlanRunId: 22, JobId: job2ID,
		HostId: "h-ka-klane", DeviceSerial: "KA-SER-K2", ExecutionEpoch: 1, LeaseFencingToken: 52,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "flash-queued", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "flash_firmware"},
		},
	}); err != nil {
		t.Fatalf("Dispatch job2: %v", err)
	}

	// The queued job must get a legal FLASH snapshot immediately, before Acquire.
	waitUntil(t, 2*time.Second, "queued job initial snapshot", func() bool {
		evs, _, _ := sink.jobSnapshot(job2ID)
		return len(evs) >= 1
	})
	evs, _, envCount := sink.jobSnapshot(job2ID)
	if evs[0].GetStage() != agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH {
		t.Fatalf("initial queued snapshot stage = %v, want FLASH", evs[0].GetStage())
	}
	if evs[0].GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_UNSPECIFIED {
		t.Fatalf("initial queued snapshot must never be UNSPECIFIED")
	}
	if evs[0].GetStepId() != "flash-queued" || evs[0].GetOutcome() != agentv2.StageExecutionOutcome_STAGE_OUTCOME_RUNNING {
		t.Fatalf("unexpected initial snapshot: step=%q outcome=%v", evs[0].GetStepId(), evs[0].GetOutcome())
	}
	if envCount != 0 {
		t.Fatalf("queued initial snapshot wrote STP_EVENTS envelopes: %d", envCount)
	}

	waitUntil(t, 3*time.Second, "queued keepalive refreshes", func() bool {
		snap, _, _ := sink.jobSnapshot(job2ID)
		return len(snap) >= 3
	})
	if job2Started.Load() {
		t.Fatalf("job2 executed while still queued in K-Lane")
	}
	evs, _, envCount = sink.jobSnapshot(job2ID)
	if envCount != 0 {
		t.Fatalf("keepalive during K-Lane wait wrote STP_EVENTS: %d envelopes", envCount)
	}
	for _, ev := range evs {
		if ev.GetStage() != agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH {
			t.Fatalf("queued keepalive stage changed to %v", ev.GetStage())
		}
	}

	close(releaseJob1)
	reports := map[int64]*agentv2.JobCompletionReport{}
	for i := 0; i < 2; i++ {
		r := outbox.waitReport(t, 4*time.Second)
		reports[r.GetJobId()] = r
	}
	mgr.Wait()
	if !job2Started.Load() {
		t.Fatalf("job2 never executed after K-Lane release")
	}
	if reports[job2ID].GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
		t.Fatalf("job2 terminal = %v", reports[job2ID].GetTerminalStatus())
	}
}

func TestLeaseKeepaliveContinuesAcrossGracefulAbortCriticalContexts(t *testing.T) {
	t.Run("flash_ctx", func(t *testing.T) {
		sink := newKeepaliveSink()
		outbox := newKeepaliveOutbox()
		started := make(chan struct{})
		release := make(chan struct{})
		var once sync.Once
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Step.GetStepId() == "flash-slow" {
				once.Do(func() { close(started) })
				<-release
			}
			return StepResult{ExitCode: 0}, nil
		}}
		mgr, err := NewManager(ManagerConfig{
			HostID:                 "h-ka-grace-flash",
			LeaseKeepaliveInterval: 50 * time.Millisecond,
		}, exec, sink, outbox, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		const jobID int64 = 9301
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "ka-g1", PlanRunId: 31, RootPlanRunId: 31, JobId: jobID,
			HostId: "h-ka-grace-flash", DeviceSerial: "KA-SER-G1", ExecutionEpoch: 1, LeaseFencingToken: 61,
			Steps: []*agentv2.StageStepSpec{
				{StepId: "flash-slow", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "flash_firmware"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		<-started
		_, kvBefore, envBefore := sink.jobSnapshot(jobID)
		if err := mgr.HandleAbort(&agentv2.AbortCommand{
			JobId: jobID, DeviceSerial: "KA-SER-G1", ExecutionEpoch: 1, LeaseFencingToken: 61,
			Force: false, Reason: "graceful_stop",
		}); err != nil {
			t.Fatalf("HandleAbort: %v", err)
		}
		waitUntil(t, 3*time.Second, "keepalive during flashCtx after graceful abort", func() bool {
			_, count, _ := sink.jobSnapshot(jobID)
			return count >= kvBefore+2
		})
		evs, _, envAfter := sink.jobSnapshot(jobID)
		if envAfter != envBefore {
			t.Fatalf("graceful abort keepalive wrote STP_EVENTS: %d -> %d", envBefore, envAfter)
		}
		last := evs[len(evs)-1]
		if last.GetStage() != agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH ||
			last.GetStepId() != "flash-slow" ||
			last.GetOutcome() != agentv2.StageExecutionOutcome_STAGE_OUTCOME_RUNNING {
			t.Fatalf("flashCtx keepalive lost real stage: %v step=%q outcome=%v",
				last.GetStage(), last.GetStepId(), last.GetOutcome())
		}
		close(release)
		rep := outbox.waitReport(t, 4*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED {
			t.Fatalf("terminal = %v, want ABORTED", rep.GetTerminalStatus())
		}
	})

	t.Run("disarm_ctx", func(t *testing.T) {
		sink := newKeepaliveSink()
		outbox := newKeepaliveOutbox()
		loopStarted := make(chan struct{})
		disarmStarted := make(chan struct{})
		releaseDisarm := make(chan struct{})
		var loopOnce, disarmOnce sync.Once
		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			switch sctx.Step.GetStepId() {
			case "s4a":
				loopOnce.Do(func() { close(loopStarted) })
				<-ctx.Done()
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			case "s5a":
				disarmOnce.Do(func() { close(disarmStarted) })
				<-releaseDisarm
				return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "clear"}, nil
			}
			return StepResult{ExitCode: 0}, nil
		}}
		mgr, err := NewManager(ManagerConfig{
			HostID:                 "h-ka-grace-disarm",
			LeaseKeepaliveInterval: 50 * time.Millisecond,
		}, exec, sink, outbox, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		const jobID int64 = 9302
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "ka-g2", PlanRunId: 32, RootPlanRunId: 32, JobId: jobID,
			HostId: "h-ka-grace-disarm", DeviceSerial: "KA-SER-G2", ExecutionEpoch: 1, LeaseFencingToken: 62,
			SpecialtyKey: "gpu", EffectiveDurationSeconds: 30,
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s4a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "probe_process"},
				{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "gpu_disarm"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		<-loopStarted
		if err := mgr.HandleAbort(&agentv2.AbortCommand{
			JobId: jobID, DeviceSerial: "KA-SER-G2", ExecutionEpoch: 1, LeaseFencingToken: 62,
			Force: false, Reason: "graceful_stop",
		}); err != nil {
			t.Fatalf("HandleAbort: %v", err)
		}
		<-disarmStarted
		_, kvBefore, envBefore := sink.jobSnapshot(jobID)
		waitUntil(t, 3*time.Second, "keepalive during disarmCtx after graceful abort", func() bool {
			_, count, _ := sink.jobSnapshot(jobID)
			return count >= kvBefore+2
		})
		evs, _, envAfter := sink.jobSnapshot(jobID)
		if envAfter != envBefore {
			t.Fatalf("disarmCtx keepalive wrote STP_EVENTS: %d -> %d", envBefore, envAfter)
		}
		last := evs[len(evs)-1]
		if last.GetStage() != agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM ||
			last.GetStepId() != "s5a" ||
			last.GetOutcome() != agentv2.StageExecutionOutcome_STAGE_OUTCOME_RUNNING {
			t.Fatalf("disarmCtx keepalive lost real stage: %v step=%q outcome=%v",
				last.GetStage(), last.GetStepId(), last.GetOutcome())
		}
		close(releaseDisarm)
		rep := outbox.waitReport(t, 4*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED {
			t.Fatalf("terminal = %v, want ABORTED", rep.GetTerminalStatus())
		}
		afterDone := sink.totalProgress()
		time.Sleep(160 * time.Millisecond)
		if got := sink.totalProgress(); got != afterDone {
			t.Fatalf("keepalive goroutine still writing after terminal: %d -> %d", afterDone, got)
		}
	})
}
