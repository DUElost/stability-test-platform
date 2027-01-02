package engine

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats.go/jetstream"
	"google.golang.org/protobuf/proto"
)

type resumeGateSink struct {
	*memSink
	entered chan struct{}
	gate    chan struct{}
	once    sync.Once
}

func newResumeGateSink() *resumeGateSink {
	return &resumeGateSink{
		memSink: &memSink{},
		entered: make(chan struct{}),
		gate:    make(chan struct{}),
	}
}

func (s *resumeGateSink) PublishEventEnvelope(ctx context.Context, subject, msgID string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	if env != nil {
		if _, ok := env.Payload.(*agentv2.Envelope_JobResumeRequest); ok {
			s.once.Do(func() { close(s.entered) })
			select {
			case <-s.gate:
			case <-ctx.Done():
				return nil, ctx.Err()
			}
		}
	}
	return s.memSink.PublishEventEnvelope(ctx, subject, msgID, env)
}

type resumeFailSink struct {
	*memSink
	failResume     atomic.Bool
	resumeAttempts atomic.Int32
}

func newResumeFailSink() *resumeFailSink {
	return &resumeFailSink{memSink: &memSink{}}
}

func (s *resumeFailSink) PublishEventEnvelope(ctx context.Context, subject, msgID string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	if env != nil {
		if _, ok := env.Payload.(*agentv2.Envelope_JobResumeRequest); ok {
			s.resumeAttempts.Add(1)
			if s.failResume.Load() {
				return nil, errors.New("simulated transient publish failure")
			}
		}
	}
	return s.memSink.PublishEventEnvelope(ctx, subject, msgID, env)
}

func resumeSinkResumes(s *memSink) []*agentv2.JobResumeRequest {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]*agentv2.JobResumeRequest, len(s.resumes))
	copy(out, s.resumes)
	return out
}

func resumeSinkProgressFor(s *memSink, jobID int64) []*agentv2.StageProgressEvent {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out []*agentv2.StageProgressEvent
	for _, ev := range s.progress {
		if ev.GetJobId() == jobID {
			out = append(out, proto.Clone(ev).(*agentv2.StageProgressEvent))
		}
	}
	return out
}

func resumeActiveEpoch(mgr *Manager, jobID int64) (uint64, bool) {
	mgr.mu.Lock()
	handle, ok := mgr.activeJobs[jobID]
	mgr.mu.Unlock()
	if !ok || handle == nil {
		return 0, false
	}
	return handle.currentEpoch(), true
}

func resumeActiveAbort(mgr *Manager, jobID int64) bool {
	mgr.mu.Lock()
	handle, ok := mgr.activeJobs[jobID]
	mgr.mu.Unlock()
	if !ok || handle == nil {
		return false
	}
	return handle.snapshotAbort() != nil
}

func TestResumeActiveJobsGrantedAdvancesEpochRefreshesKVRestoresCompletion(t *testing.T) {
	sink := &memSink{}
	ob := newMemOutbox()
	launchStarted := make(chan struct{})
	releaseLaunch := make(chan struct{})
	var launchOnce sync.Once

	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		if sctx.Step.GetStepId() == "s3-launch" {
			launchOnce.Do(func() { close(launchStarted) })
			<-releaseLaunch
			return StepResult{ExitCode: 0, ActivePID: 4321, LaunchVerified: true}, nil
		}
		return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "monkey_pid_gone"}, nil
	}}

	// Long keepalive interval proves the KV refresh is triggered immediately,
	// not by waiting for the next periodic tick.
	mgr, err := NewManager(ManagerConfig{
		HostID:                 "h-resume-grant",
		LeaseKeepaliveInterval: 10 * time.Second,
	}, exec, sink, ob, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	const jobID int64 = 9401
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "resume-grant-1", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
		HostId: "h-resume-grant", DeviceSerial: "S-RES-G1", ExecutionEpoch: 1, LeaseFencingToken: 88,
		SpecialtyKey: "monkey",
		Steps: []*agentv2.StageStepSpec{
			{StepId: "s3-launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}
	select {
	case <-launchStarted:
	case <-time.After(2 * time.Second):
		t.Fatalf("launch step never started")
	}

	ids := mgr.ActiveJobIDs()
	if len(ids) != 1 || ids[0] != jobID {
		t.Fatalf("ActiveJobIDs = %v, want [%d]", ids, jobID)
	}

	// Reconnect path: RefreshAllProgressKV immediately writes job_progress KV.
	beforeKV := len(resumeSinkProgressFor(sink, jobID))
	mgr.RefreshAllProgressKV(context.Background())
	waitUntil(t, 2*time.Second, "RefreshAllProgressKV write", func() bool {
		return len(resumeSinkProgressFor(sink, jobID)) > beforeKV
	})
	evs := resumeSinkProgressFor(sink, jobID)
	last := evs[len(evs)-1]
	if last.GetExecutionEpoch() != 1 || last.GetLeaseFencingToken() != 88 ||
		last.GetStage() != agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH {
		t.Fatalf("RefreshAllProgressKV snapshot mismatch: %+v", last)
	}

	resumeDone := make(chan struct{})
	go func() {
		mgr.ResumeActiveJobs(context.Background(), 2, 2*time.Second, 5*time.Millisecond)
		close(resumeDone)
	}()
	waitUntil(t, 2*time.Second, "JobResumeRequest publish", func() bool {
		return len(resumeSinkResumes(sink)) == 1
	})
	req := resumeSinkResumes(sink)[0]
	if req.GetJobId() != jobID ||
		req.GetHostId() != "h-resume-grant" ||
		req.GetDeviceSerial() != "S-RES-G1" ||
		req.GetCurrentExecutionEpoch() != 1 ||
		req.GetLeaseFencingToken() != 88 ||
		req.GetRequestId() == "" ||
		req.GetResumeAttempt() != 1 {
		t.Fatalf("unexpected JobResumeRequest: %+v", req)
	}

	if err := mgr.HandleResumeResponse(&agentv2.JobResumeResponse{
		RequestId:             req.GetRequestId(),
		JobId:                 jobID,
		Granted:               true,
		GrantedExecutionEpoch: 2,
		LeaseFencingToken:     88,
	}); err != nil {
		t.Fatalf("HandleResumeResponse: %v", err)
	}
	select {
	case <-resumeDone:
	case <-time.After(2 * time.Second):
		t.Fatalf("ResumeActiveJobs did not return after granted response")
	}

	if epoch, active := resumeActiveEpoch(mgr, jobID); !active || epoch != 2 {
		t.Fatalf("active epoch = (%d, %v), want (2, true)", epoch, active)
	}

	// The granted epoch advance asynchronously refreshes job_progress KV to
	// epoch 2 immediately (without waiting for the 10s keepalive tick).
	waitUntil(t, 2*time.Second, "KV refresh with resumed epoch 2", func() bool {
		for _, ev := range resumeSinkProgressFor(sink, jobID) {
			if ev.GetExecutionEpoch() == 2 && ev.GetLeaseFencingToken() == 88 {
				return true
			}
		}
		return false
	})
	for _, ev := range resumeSinkProgressFor(sink, jobID) {
		if ev.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_UNSPECIFIED {
			t.Fatalf("resume KV refresh wrote WORKFLOW_STAGE_UNSPECIFIED")
		}
	}

	close(releaseLaunch)
	rep := ob.waitReport(t, 3*time.Second)
	mgr.Wait()
	if rep.GetExecutionEpoch() != 2 || rep.GetLeaseFencingToken() != 88 {
		t.Fatalf("completion report did not carry resumed epoch 2: epoch=%d token=%d",
			rep.GetExecutionEpoch(), rep.GetLeaseFencingToken())
	}
	if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
		t.Fatalf("terminal status = %v, want COMPLETED", rep.GetTerminalStatus())
	}
	if len(mgr.ActiveJobIDs()) != 0 {
		t.Fatalf("ActiveJobIDs not empty after completion: %v", mgr.ActiveJobIDs())
	}
}

func TestResumeRejectedTriggersBounded5ADisarmAndSkips5B(t *testing.T) {
	t.Run("rejected_disarms_and_skips_5b", func(t *testing.T) {
		sink := &memSink{}
		ob := newMemOutbox()
		loopStarted := make(chan struct{})
		var loopOnce sync.Once
		var ran5A, ran5B, stage4Canceled atomic.Bool

		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			switch sctx.Step.GetStepId() {
			case "s3-launch":
				return StepResult{ExitCode: 0, ActivePID: 4242, LaunchVerified: true}, nil
			case "s4a-mon":
				loopOnce.Do(func() { close(loopStarted) })
				<-ctx.Done()
				stage4Canceled.Store(true)
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			case "s5a":
				ran5A.Store(true)
				return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "monkey_pid_gone"}, nil
			case "s5b":
				ran5B.Store(true)
				return StepResult{ExitCode: 0}, nil
			default:
				return StepResult{ExitCode: 0}, nil
			}
		}}

		mgr, err := NewManager(ManagerConfig{
			HostID:                 "h-resume-rej",
			DefaultMonitorInterval: 30 * time.Millisecond,
		}, exec, sink, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}

		const jobID int64 = 9402
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "resume-rej-1", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
			HostId: "h-resume-rej", DeviceSerial: "S-RES-R1", ExecutionEpoch: 1, LeaseFencingToken: 77,
			SpecialtyKey: "monkey", EffectiveDurationSeconds: 30,
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s3-launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
				{StepId: "s4a-mon", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "probe_process"},
				{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
				{StepId: "s5b", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5B_COLLECT, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "scan_logs", NonFatal: true},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		select {
		case <-loopStarted:
		case <-time.After(2 * time.Second):
			t.Fatalf("Stage 4 loop never started")
		}

		respCh := make(chan *agentv2.JobResumeResponse, 1)
		errCh := make(chan error, 1)
		go func() {
			resp, resumeErr := mgr.ResumeActiveJob(context.Background(), jobID, 2, 2*time.Second, 5*time.Millisecond)
			respCh <- resp
			errCh <- resumeErr
		}()
		waitUntil(t, 2*time.Second, "JobResumeRequest publish", func() bool {
			return len(resumeSinkResumes(sink)) == 1
		})
		req := resumeSinkResumes(sink)[0]
		if err := mgr.HandleResumeResponse(&agentv2.JobResumeResponse{
			RequestId:         req.GetRequestId(),
			JobId:             jobID,
			Granted:           false,
			RejectReason:      "job_already_terminal:FAILED",
			LeaseFencingToken: 77,
		}); err != nil {
			t.Fatalf("HandleResumeResponse: %v", err)
		}
		resp := <-respCh
		if resumeErr := <-errCh; resumeErr != nil {
			t.Fatalf("ResumeActiveJob returned err=%v, want nil rejected response", resumeErr)
		}
		if resp == nil || resp.GetGranted() || resp.GetRejectReason() != "job_already_terminal:FAILED" {
			t.Fatalf("unexpected rejected resume response: %+v", resp)
		}

		rep := ob.waitReport(t, 3*time.Second)
		mgr.Wait()

		if !stage4Canceled.Load() {
			t.Fatalf("Stage 4 was not canceled by rejected resume")
		}
		if !ran5A.Load() {
			t.Fatalf("Stage 5A disarm step was not executed after resume rejection")
		}
		if ran5B.Load() {
			t.Fatalf("Stage 5B collect must be skipped on force resume rejection")
		}
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED {
			t.Fatalf("terminal_status = %v, want ABORTED", rep.GetTerminalStatus())
		}
		if rep.GetTerminationReason() != "abort:resume_rejected:job_already_terminal:FAILED" {
			t.Fatalf("termination_reason = %q", rep.GetTerminationReason())
		}
		var monkey *agentv2.FamilyDisarmResult
		for _, dr := range rep.GetDisarmResults() {
			if dr.GetObligationFamily() == FamilyMonkey {
				monkey = dr
			}
		}
		if monkey == nil ||
			monkey.GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED ||
			monkey.GetProbeEvidence() != "monkey_pid_gone" {
			t.Fatalf("expected monkey CONFIRMED disarm result, got %v", rep.GetDisarmResults())
		}
		if rep.GetLogStreamComplete() {
			t.Fatalf("skipped 5B must yield log_stream_complete=false")
		}
		if len(mgr.ActiveJobIDs()) != 0 || mgr.ActiveJobCount() != 0 {
			t.Fatalf("activeJobs not released after resume rejection: %v", mgr.ActiveJobIDs())
		}
	})

	t.Run("hung_5a_disarm_is_bounded", func(t *testing.T) {
		sink := &memSink{}
		ob := newMemOutbox()
		loopStarted := make(chan struct{})
		var loopOnce sync.Once
		var ran5A atomic.Bool

		exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
			switch sctx.Step.GetStepId() {
			case "s3-launch":
				return StepResult{ExitCode: 0, ActivePID: 4243, LaunchVerified: true}, nil
			case "s4a-mon":
				loopOnce.Do(func() { close(loopStarted) })
				<-ctx.Done()
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			case "s5a":
				ran5A.Store(true)
				<-ctx.Done()
				return StepResult{ExitCode: -1, TimedOut: true}, ctx.Err()
			default:
				return StepResult{ExitCode: 0}, nil
			}
		}}

		mgr, err := NewManager(ManagerConfig{
			HostID:                  "h-resume-rej-bound",
			DefaultMonitorInterval:  30 * time.Millisecond,
			DefaultForceDisarmLimit: 120 * time.Millisecond,
			MaxForceDisarmLimit:     150 * time.Millisecond,
		}, exec, sink, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}

		const jobID int64 = 9403
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "resume-rej-bound", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
			HostId: "h-resume-rej-bound", DeviceSerial: "S-RES-B1", ExecutionEpoch: 1, LeaseFencingToken: 78,
			SpecialtyKey: "monkey", EffectiveDurationSeconds: 30,
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s3-launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
				{StepId: "s4a-mon", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "probe_process"},
				{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		select {
		case <-loopStarted:
		case <-time.After(2 * time.Second):
			t.Fatalf("Stage 4 loop never started")
		}

		respCh := make(chan *agentv2.JobResumeResponse, 1)
		errCh := make(chan error, 1)
		go func() {
			resp, resumeErr := mgr.ResumeActiveJob(context.Background(), jobID, 2, 2*time.Second, 5*time.Millisecond)
			respCh <- resp
			errCh <- resumeErr
		}()
		waitUntil(t, 2*time.Second, "JobResumeRequest publish", func() bool {
			return len(resumeSinkResumes(sink)) == 1
		})
		req := resumeSinkResumes(sink)[0]
		start := time.Now()
		if err := mgr.HandleResumeResponse(&agentv2.JobResumeResponse{
			RequestId:         req.GetRequestId(),
			JobId:             jobID,
			Granted:           false,
			RejectReason:      "lease_missing",
			LeaseFencingToken: 78,
		}); err != nil {
			t.Fatalf("HandleResumeResponse: %v", err)
		}
		_ = <-respCh
		if resumeErr := <-errCh; resumeErr != nil {
			t.Fatalf("ResumeActiveJob err = %v", resumeErr)
		}
		rep := ob.waitReport(t, 2*time.Second)
		elapsed := time.Since(start)
		mgr.Wait()

		if !ran5A.Load() {
			t.Fatalf("Stage 5A disarm step never started")
		}
		if elapsed > 1500*time.Millisecond {
			t.Fatalf("bounded Stage 5A took too long: %v", elapsed)
		}
		var monkey *agentv2.FamilyDisarmResult
		for _, dr := range rep.GetDisarmResults() {
			if dr.GetObligationFamily() == FamilyMonkey {
				monkey = dr
			}
		}
		if monkey == nil || monkey.GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE {
			t.Fatalf("expected monkey INCOMPLETE disarm result after bounded 5A timeout, got %v", rep.GetDisarmResults())
		}
	})
}

func TestResumeActiveJobTransientFailureNeverDisarms(t *testing.T) {
	newBlockingJob := func(t *testing.T, sink EventSink, hostID string) (*Manager, *memOutbox, chan struct{}, chan struct{}, *atomic.Bool) {
		t.Helper()
		ob := newMemOutbox()
		launchStarted := make(chan struct{})
		releaseLaunch := make(chan struct{})
		var launchOnce sync.Once
		var ran5A atomic.Bool
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			switch sctx.Step.GetStepId() {
			case "s3-launch":
				launchOnce.Do(func() { close(launchStarted) })
				<-releaseLaunch
				return StepResult{ExitCode: 0, ActivePID: 5001, LaunchVerified: true}, nil
			case "s5a":
				ran5A.Store(true)
				return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "monkey_pid_gone"}, nil
			default:
				return StepResult{ExitCode: 0}, nil
			}
		}}
		mgr, err := NewManager(ManagerConfig{
			HostID:                 hostID,
			LeaseKeepaliveInterval: 10 * time.Second,
		}, exec, sink, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		const jobID int64 = 9406
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "resume-transient-" + hostID, PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
			HostId: hostID, DeviceSerial: "S-RES-T1", ExecutionEpoch: 1, LeaseFencingToken: 63,
			SpecialtyKey: "monkey",
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s3-launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
				{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		select {
		case <-launchStarted:
		case <-time.After(2 * time.Second):
			t.Fatalf("launch step never started")
		}
		return mgr, ob, launchStarted, releaseLaunch, &ran5A
	}

	t.Run("timeout_no_response", func(t *testing.T) {
		sink := &memSink{}
		mgr, ob, _, releaseLaunch, ran5A := newBlockingJob(t, sink, "h-res-trans-timeout")
		const jobID int64 = 9406

		resp, err := mgr.ResumeActiveJob(context.Background(), jobID, 2, 25*time.Millisecond, 5*time.Millisecond)
		if err == nil || resp != nil {
			t.Fatalf("ResumeActiveJob = (%+v, %v), want timeout error", resp, err)
		}
		if got := len(resumeSinkResumes(sink)); got != 2 {
			t.Fatalf("bounded attempts published %d JobResumeRequests, want 2", got)
		}
		if epoch, active := resumeActiveEpoch(mgr, jobID); !active || epoch != 1 {
			t.Fatalf("job must remain active at epoch 1 after transient timeout: (%d, %v)", epoch, active)
		}
		if resumeActiveAbort(mgr, jobID) {
			t.Fatalf("transient timeout must NOT apply abort")
		}
		if ran5A.Load() {
			t.Fatalf("transient timeout must NOT trigger Stage 5A disarm")
		}
		select {
		case rep := <-ob.ch:
			t.Fatalf("transient timeout unexpectedly produced terminal report: %+v", rep)
		default:
		}

		close(releaseLaunch)
		rep := ob.waitReport(t, 3*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
			t.Fatalf("healthy job terminal = %v, want COMPLETED after transient resume timeout", rep.GetTerminalStatus())
		}
		if rep.GetTerminationReason() != "completed" || rep.GetExecutionEpoch() != 1 {
			t.Fatalf("unexpected healthy completion report: reason=%q epoch=%d", rep.GetTerminationReason(), rep.GetExecutionEpoch())
		}
	})

	t.Run("publish_error", func(t *testing.T) {
		sink := newResumeFailSink()
		sink.failResume.Store(true)
		mgr, ob, _, releaseLaunch, ran5A := newBlockingJob(t, sink, "h-res-trans-pub")
		const jobID int64 = 9406

		resp, err := mgr.ResumeActiveJob(context.Background(), jobID, 3, 50*time.Millisecond, 5*time.Millisecond)
		if err == nil || resp != nil {
			t.Fatalf("ResumeActiveJob = (%+v, %v), want publish error", resp, err)
		}
		if got := sink.resumeAttempts.Load(); got != 3 {
			t.Fatalf("resume publish attempts = %d, want 3", got)
		}
		if epoch, active := resumeActiveEpoch(mgr, jobID); !active || epoch != 1 {
			t.Fatalf("job must remain active at epoch 1 after publish errors: (%d, %v)", epoch, active)
		}
		if resumeActiveAbort(mgr, jobID) {
			t.Fatalf("publish error must NOT apply abort")
		}
		if ran5A.Load() {
			t.Fatalf("publish error must NOT trigger Stage 5A disarm")
		}

		close(releaseLaunch)
		rep := ob.waitReport(t, 3*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
			t.Fatalf("healthy job terminal = %v, want COMPLETED after publish errors", rep.GetTerminalStatus())
		}
	})

	t.Run("context_cancel", func(t *testing.T) {
		sink := &memSink{}
		mgr, ob, _, releaseLaunch, ran5A := newBlockingJob(t, sink, "h-res-trans-cancel")
		const jobID int64 = 9406

		ctx, cancel := context.WithCancel(context.Background())
		go func() {
			time.Sleep(15 * time.Millisecond)
			cancel()
		}()
		resp, err := mgr.ResumeActiveJob(ctx, jobID, 3, 2*time.Second, 5*time.Millisecond)
		if !errors.Is(err, context.Canceled) || resp != nil {
			t.Fatalf("ResumeActiveJob = (%+v, %v), want context.Canceled", resp, err)
		}
		if epoch, active := resumeActiveEpoch(mgr, jobID); !active || epoch != 1 {
			t.Fatalf("job must remain active at epoch 1 after ctx cancel: (%d, %v)", epoch, active)
		}
		if resumeActiveAbort(mgr, jobID) {
			t.Fatalf("ctx cancellation must NOT apply abort")
		}
		if ran5A.Load() {
			t.Fatalf("ctx cancellation must NOT trigger Stage 5A disarm")
		}

		close(releaseLaunch)
		rep := ob.waitReport(t, 3*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
			t.Fatalf("healthy job terminal = %v, want COMPLETED after ctx cancel", rep.GetTerminalStatus())
		}
	})
}

func TestResumeActiveJobSingleFlightAndZeroTokenFence(t *testing.T) {
	t.Run("single_flight_per_job", func(t *testing.T) {
		sink := newResumeGateSink()
		ob := newMemOutbox()
		launchStarted := make(chan struct{})
		releaseLaunch := make(chan struct{})
		var launchOnce sync.Once
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Step.GetStepId() == "s3-launch" {
				launchOnce.Do(func() { close(launchStarted) })
				<-releaseLaunch
				return StepResult{ExitCode: 0, ActivePID: 6001, LaunchVerified: true}, nil
			}
			return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "monkey_pid_gone"}, nil
		}}
		mgr, err := NewManager(ManagerConfig{
			HostID:                 "h-resume-sf",
			LeaseKeepaliveInterval: 10 * time.Second,
		}, exec, sink, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		const jobID int64 = 9404
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "resume-sf", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
			HostId: "h-resume-sf", DeviceSerial: "S-RES-SF1", ExecutionEpoch: 1, LeaseFencingToken: 66,
			SpecialtyKey: "monkey",
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s3-launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
				{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		select {
		case <-launchStarted:
		case <-time.After(2 * time.Second):
			t.Fatalf("launch step never started")
		}

		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		const callers = 6
		start := make(chan struct{})
		results := make(chan error, callers)
		for i := 0; i < callers; i++ {
			go func() {
				<-start
				_, err := mgr.ResumeActiveJob(ctx, jobID, 1, 2*time.Second, 5*time.Millisecond)
				results <- err
			}()
		}
		close(start)

		select {
		case <-sink.entered:
		case <-time.After(2 * time.Second):
			t.Fatalf("first resume request never entered publish")
		}
		gotInFlight := 0
		deadline := time.After(2 * time.Second)
		for gotInFlight < callers-1 {
			select {
			case err := <-results:
				if !errors.Is(err, ErrResumeInFlight) {
					t.Fatalf("concurrent ResumeActiveJob err = %v, want ErrResumeInFlight", err)
				}
				gotInFlight++
			case <-deadline:
				t.Fatalf("only %d/%d concurrent callers returned ErrResumeInFlight", gotInFlight, callers-1)
			}
		}

		// Release the single in-flight publish; it must record exactly one request.
		close(sink.gate)
		waitUntil(t, 2*time.Second, "single resume request recorded", func() bool {
			return len(resumeSinkResumes(sink.memSink)) >= 1
		})
		cancel()
		select {
		case <-results:
		case <-time.After(2 * time.Second):
			t.Fatalf("single-flight owner did not return after cancel")
		}
		if got := len(resumeSinkResumes(sink.memSink)); got != 1 {
			t.Fatalf("published JobResumeRequest count = %d, want exactly 1", got)
		}
		if epoch, active := resumeActiveEpoch(mgr, jobID); !active || epoch != 1 {
			t.Fatalf("job state changed unexpectedly: epoch=%d active=%v", epoch, active)
		}
		if resumeActiveAbort(mgr, jobID) {
			t.Fatalf("single-flight transient path must not abort the job")
		}

		close(releaseLaunch)
		rep := ob.waitReport(t, 3*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
			t.Fatalf("job terminal = %v, want COMPLETED", rep.GetTerminalStatus())
		}
	})

	t.Run("zero_and_mismatched_token_fence", func(t *testing.T) {
		sink := &memSink{}
		ob := newMemOutbox()
		launchStarted := make(chan struct{})
		releaseLaunch := make(chan struct{})
		var launchOnce sync.Once
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Step.GetStepId() == "s3-launch" {
				launchOnce.Do(func() { close(launchStarted) })
				<-releaseLaunch
				return StepResult{ExitCode: 0, ActivePID: 7001, LaunchVerified: true}, nil
			}
			return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "monkey_pid_gone"}, nil
		}}
		mgr, err := NewManager(ManagerConfig{
			HostID:                 "h-resume-fence",
			LeaseKeepaliveInterval: 10 * time.Second,
		}, exec, sink, ob, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		const jobID int64 = 9405
		if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "resume-fence", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
			HostId: "h-resume-fence", DeviceSerial: "S-RES-F1", ExecutionEpoch: 1, LeaseFencingToken: 88,
			SpecialtyKey: "monkey",
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s3-launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
				{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		select {
		case <-launchStarted:
		case <-time.After(2 * time.Second):
			t.Fatalf("launch step never started")
		}

		badResponses := []*agentv2.JobResumeResponse{
			{RequestId: "spoof-deny-zero", JobId: jobID, Granted: false, RejectReason: "job_already_terminal:FAILED", LeaseFencingToken: 0},
			{RequestId: "spoof-deny-mismatch", JobId: jobID, Granted: false, RejectReason: "job_already_terminal:FAILED", LeaseFencingToken: 89},
			{RequestId: "spoof-grant-zero", JobId: jobID, Granted: true, GrantedExecutionEpoch: 5, LeaseFencingToken: 0},
		}
		for _, resp := range badResponses {
			err := mgr.HandleResumeResponse(resp)
			if !errors.Is(err, ErrStaleFencing) {
				t.Fatalf("HandleResumeResponse(%s) = %v, want ErrStaleFencing", resp.GetRequestId(), err)
			}
			if epoch, active := resumeActiveEpoch(mgr, jobID); !active || epoch != 1 {
				t.Fatalf("bad-token response %s changed epoch/active: (%d, %v)", resp.GetRequestId(), epoch, active)
			}
			if resumeActiveAbort(mgr, jobID) {
				t.Fatalf("bad-token response %s must NOT trigger abort/5A disarm", resp.GetRequestId())
			}
		}

		close(releaseLaunch)
		rep := ob.waitReport(t, 3*time.Second)
		mgr.Wait()
		if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
			t.Fatalf("job terminal = %v, want COMPLETED (spoofed rejects must not abort)", rep.GetTerminalStatus())
		}
		if rep.GetExecutionEpoch() != 1 || rep.GetTerminationReason() != "completed" {
			t.Fatalf("spoofed grant advanced epoch or changed reason: epoch=%d reason=%q",
				rep.GetExecutionEpoch(), rep.GetTerminationReason())
		}
	})
}

type resumeMsgSink struct {
	*memSink
	msgMu  sync.Mutex
	msgIDs []string
}

func newResumeMsgSink() *resumeMsgSink {
	return &resumeMsgSink{memSink: &memSink{}}
}

func (s *resumeMsgSink) PublishEventEnvelope(ctx context.Context, subject, msgID string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	if env != nil {
		if _, ok := env.Payload.(*agentv2.Envelope_JobResumeRequest); ok {
			s.msgMu.Lock()
			s.msgIDs = append(s.msgIDs, msgID)
			s.msgMu.Unlock()
		}
	}
	return s.memSink.PublishEventEnvelope(ctx, subject, msgID, env)
}

func (s *resumeMsgSink) msgIDSnapshot() []string {
	s.msgMu.Lock()
	defer s.msgMu.Unlock()
	out := make([]string, len(s.msgIDs))
	copy(out, s.msgIDs)
	return out
}

type idempotentResumePeerSink struct {
	*memSink
	msgMu  sync.Mutex
	msgIDs []string
	peerMu sync.Mutex
	peer   *Manager
}

func newIdempotentResumePeerSink() *idempotentResumePeerSink {
	return &idempotentResumePeerSink{memSink: &memSink{}}
}

func (s *idempotentResumePeerSink) setPeer(m *Manager) {
	s.peerMu.Lock()
	s.peer = m
	s.peerMu.Unlock()
}

func (s *idempotentResumePeerSink) PublishEventEnvelope(ctx context.Context, subject, msgID string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	var req *agentv2.JobResumeRequest
	if env != nil {
		if p, ok := env.Payload.(*agentv2.Envelope_JobResumeRequest); ok {
			req = p.JobResumeRequest
		}
	}
	if req == nil {
		return s.memSink.PublishEventEnvelope(ctx, subject, msgID, env)
	}
	ack, err := s.memSink.PublishEventEnvelope(ctx, subject, msgID, env)
	if err != nil {
		return ack, err
	}
	s.msgMu.Lock()
	s.msgIDs = append(s.msgIDs, msgID)
	publishOrdinal := len(s.msgIDs)
	s.msgMu.Unlock()

	reqs := resumeSinkResumes(s.memSink)
	if len(reqs) == 0 {
		return ack, nil
	}
	firstID := reqs[0].GetRequestId()
	s.peerMu.Lock()
	peer := s.peer
	s.peerMu.Unlock()
	if peer == nil {
		return ack, nil
	}
	if publishOrdinal == 1 {
		// Unit 2 committed UNKNOWN(e1)->RUNNING(e2), but the grant response is
		// lost in transit. Only a retry with the SAME request_id is idempotent.
		return ack, nil
	}
	if req.GetRequestId() == firstID {
		_ = peer.HandleResumeResponse(&agentv2.JobResumeResponse{
			RequestId:             req.GetRequestId(),
			JobId:                 req.GetJobId(),
			Granted:               true,
			GrantedExecutionEpoch: 2,
			LeaseFencingToken:     req.GetLeaseFencingToken(),
		})
	} else {
		_ = peer.HandleResumeResponse(&agentv2.JobResumeResponse{
			RequestId:         req.GetRequestId(),
			JobId:             req.GetJobId(),
			Granted:           false,
			RejectReason:      "stale_execution_epoch",
			LeaseFencingToken: req.GetLeaseFencingToken(),
		})
	}
	return ack, nil
}

func (s *idempotentResumePeerSink) msgIDSnapshot() []string {
	s.msgMu.Lock()
	defer s.msgMu.Unlock()
	out := make([]string, len(s.msgIDs))
	copy(out, s.msgIDs)
	return out
}

func resumeWaitersCount(mgr *Manager, jobID int64) int {
	mgr.mu.Lock()
	handle := mgr.activeJobs[jobID]
	mgr.mu.Unlock()
	if handle == nil {
		return 0
	}
	handle.resumeMu.Lock()
	defer handle.resumeMu.Unlock()
	return len(handle.resumeWait)
}

func assertAllUnique(t *testing.T, label string, values []string) {
	t.Helper()
	seen := make(map[string]struct{}, len(values))
	for _, v := range values {
		if v == "" {
			t.Fatalf("%s contains empty value: %v", label, values)
		}
		if _, dup := seen[v]; dup {
			t.Fatalf("%s contains duplicate %q: %v", label, v, values)
		}
		seen[v] = struct{}{}
	}
}

// R1: a late rejection for an old e1 request must never disarm a job that was
// already resumed to healthy epoch 2; the resumed job must complete normally.
func TestLateOldEpochRejectionDoesNotAbortResumedE2Job(t *testing.T) {
	sink := &memSink{}
	ob := newMemOutbox()
	monitorStarted := make(chan struct{})
	releaseMonitor := make(chan struct{})
	var monitorOnce sync.Once
	exec := &funcExecutor{fn: func(ctx context.Context, sctx StepContext) (StepResult, error) {
		switch sctx.Step.GetStepId() {
		case "launch":
			return StepResult{ExitCode: 0, ActivePID: 42, LaunchVerified: true}, nil
		case "monitor":
			monitorOnce.Do(func() { close(monitorStarted) })
			select {
			case <-ctx.Done():
				return StepResult{ExitCode: -1, KilledByCancel: true}, ctx.Err()
			case <-releaseMonitor:
				return StepResult{ExitCode: 0}, nil
			}
		case "disarm":
			return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "pid_gone"}, nil
		default:
			return StepResult{ExitCode: 0}, nil
		}
	}}
	mgr, err := NewManager(ManagerConfig{HostID: "h-r1-late"}, exec, sink, ob, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	const jobID int64 = 9410
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "r1-late", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
		HostId: "h-r1-late", DeviceSerial: "S-R1-LATE", ExecutionEpoch: 1, LeaseFencingToken: 79,
		SpecialtyKey: "monkey",
		Steps: []*agentv2.StageStepSpec{
			{StepId: "launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			{StepId: "monitor", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "probe_process"},
			{StepId: "disarm", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}
	select {
	case <-monitorStarted:
	case <-time.After(2 * time.Second):
		t.Fatalf("monitor never started")
	}

	done := make(chan error, 1)
	go func() {
		_, e := mgr.ResumeActiveJob(context.Background(), jobID, 2, 80*time.Millisecond, 5*time.Millisecond)
		done <- e
	}()
	waitUntil(t, 2*time.Second, "two resume attempts", func() bool {
		return len(resumeSinkResumes(sink)) == 2
	})
	reqs := resumeSinkResumes(sink)
	if reqs[0].GetRequestId() != reqs[1].GetRequestId() {
		t.Fatalf("stable request_id changed between attempts: %q vs %q",
			reqs[0].GetRequestId(), reqs[1].GetRequestId())
	}
	if reqs[0].GetCurrentExecutionEpoch() != 1 || reqs[1].GetCurrentExecutionEpoch() != 1 {
		t.Fatalf("precondition: both requests must carry epoch 1")
	}
	if err := mgr.HandleResumeResponse(&agentv2.JobResumeResponse{
		RequestId:             reqs[1].GetRequestId(),
		JobId:                 jobID,
		Granted:               true,
		GrantedExecutionEpoch: 2,
		LeaseFencingToken:     79,
	}); err != nil {
		t.Fatalf("HandleResumeResponse(grant): %v", err)
	}
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("ResumeActiveJob err = %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatalf("grant did not finish handshake")
	}
	if epoch, active := resumeActiveEpoch(mgr, jobID); !active || epoch != 2 {
		t.Fatalf("precondition: job must be active at e2, got epoch=%d active=%v", epoch, active)
	}

	// Late rejection for the old e1 request arrives with the same lease token.
	if err := mgr.HandleResumeResponse(&agentv2.JobResumeResponse{
		RequestId:         reqs[0].GetRequestId(),
		JobId:             jobID,
		Granted:           false,
		RejectReason:      "stale_execution_epoch",
		LeaseFencingToken: 79,
	}); err != nil {
		t.Fatalf("HandleResumeResponse(late reject): %v", err)
	}
	if resumeActiveAbort(mgr, jobID) {
		t.Fatalf("late old-epoch rejection must NOT abort the healthy e2 job")
	}
	if epoch, active := resumeActiveEpoch(mgr, jobID); !active || epoch != 2 {
		t.Fatalf("healthy e2 job state changed after late rejection: epoch=%d active=%v", epoch, active)
	}

	close(releaseMonitor)
	rep := ob.waitReport(t, 3*time.Second)
	mgr.Wait()
	if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED ||
		rep.GetTerminationReason() != "completed" {
		t.Fatalf("resumed e2 job did not complete normally: status=%v reason=%q",
			rep.GetTerminalStatus(), rep.GetTerminationReason())
	}
	if rep.GetExecutionEpoch() != 2 {
		t.Fatalf("terminal report epoch = %d, want 2", rep.GetExecutionEpoch())
	}
}

// R2 (engine): stable request_id across attempts/waves + unique Nats-Msg-Id.
func TestResumeActiveJobStableRequestIDAndUniqueMsgID(t *testing.T) {
	sink := newResumeMsgSink()
	ob := newMemOutbox()
	launchStarted := make(chan struct{})
	releaseLaunch := make(chan struct{})
	var once sync.Once
	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		if sctx.Step.GetStepId() == "s3-launch" {
			once.Do(func() { close(launchStarted) })
			<-releaseLaunch
			return StepResult{ExitCode: 0, ActivePID: 1001, LaunchVerified: true}, nil
		}
		return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "pid_gone"}, nil
	}}
	mgr, err := NewManager(ManagerConfig{HostID: "h-stable-id", LeaseKeepaliveInterval: 10 * time.Second}, exec, sink, ob, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	const jobID int64 = 9411
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "stable-id", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
		HostId: "h-stable-id", DeviceSerial: "S-STABLE", ExecutionEpoch: 1, LeaseFencingToken: 80,
		SpecialtyKey: "monkey",
		Steps: []*agentv2.StageStepSpec{
			{StepId: "s3-launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}
	select {
	case <-launchStarted:
	case <-time.After(2 * time.Second):
		t.Fatalf("launch never started")
	}

	// Two attempts in one bounded round, then a second reconnect wave at e1.
	if _, err := mgr.ResumeActiveJob(context.Background(), jobID, 2, 15*time.Millisecond, 2*time.Millisecond); err == nil {
		t.Fatalf("expected timeout error on first round")
	}
	if _, err := mgr.ResumeActiveJob(context.Background(), jobID, 1, 15*time.Millisecond, 2*time.Millisecond); err == nil {
		t.Fatalf("expected timeout error on second wave")
	}
	reqs := resumeSinkResumes(sink.memSink)
	if len(reqs) != 3 {
		t.Fatalf("published JobResumeRequests = %d, want 3", len(reqs))
	}
	firstID := reqs[0].GetRequestId()
	for i, req := range reqs {
		if req.GetCurrentExecutionEpoch() != 1 || req.GetLeaseFencingToken() != 80 {
			t.Fatalf("request[%d] epoch/token mismatch: %+v", i, req)
		}
		if req.GetRequestId() != firstID {
			t.Fatalf("request[%d] request_id = %q, want stable %q", i, req.GetRequestId(), firstID)
		}
	}
	if firstID == "" {
		t.Fatalf("stable request_id must not be empty")
	}
	msgIDs := sink.msgIDSnapshot()
	if len(msgIDs) != 3 {
		t.Fatalf("published msgIDs = %d, want 3", len(msgIDs))
	}
	assertAllUnique(t, "Nats-Msg-Id", msgIDs)

	// A late granted=true advances the epoch outside any waiter; next epoch gets
	// a new request_id when triggered again.
	if err := mgr.HandleResumeResponse(&agentv2.JobResumeResponse{
		RequestId: firstID, JobId: jobID, Granted: true, GrantedExecutionEpoch: 2, LeaseFencingToken: 80,
	}); err != nil {
		t.Fatalf("HandleResumeResponse: %v", err)
	}
	if epoch, active := resumeActiveEpoch(mgr, jobID); !active || epoch != 2 {
		t.Fatalf("epoch after grant = (%d, %v), want (2, true)", epoch, active)
	}
	if _, err := mgr.ResumeActiveJob(context.Background(), jobID, 1, 15*time.Millisecond, 2*time.Millisecond); err == nil {
		t.Fatalf("expected timeout on e2 request")
	}
	reqs = resumeSinkResumes(sink.memSink)
	if len(reqs) != 4 {
		t.Fatalf("published requests = %d, want 4", len(reqs))
	}
	if reqs[3].GetCurrentExecutionEpoch() != 2 || reqs[3].GetRequestId() == firstID {
		t.Fatalf("e2 resume must allocate new request_id: %+v", reqs[3])
	}
	msgIDs = sink.msgIDSnapshot()
	assertAllUnique(t, "Nats-Msg-Id", msgIDs)

	close(releaseLaunch)
	rep := ob.waitReport(t, 3*time.Second)
	mgr.Wait()
	if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED || rep.GetExecutionEpoch() != 2 {
		t.Fatalf("unexpected completion: status=%v epoch=%d", rep.GetTerminalStatus(), rep.GetExecutionEpoch())
	}
}

// R2 (engine): attempt 1 commits at the peer but drops the grant response;
// attempt 2 must reuse the same request_id (with a unique Nats-Msg-Id) to hit
// Unit 2 branch A idempotent replay and advance to e2 without aborting.
func TestResumeActiveJobLostGrantResponseIdempotentReplay(t *testing.T) {
	sink := newIdempotentResumePeerSink()
	ob := newMemOutbox()
	launchStarted := make(chan struct{})
	releaseLaunch := make(chan struct{})
	var once sync.Once
	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		if sctx.Step.GetStepId() == "s3-launch" {
			once.Do(func() { close(launchStarted) })
			<-releaseLaunch
			return StepResult{ExitCode: 0, ActivePID: 2002, LaunchVerified: true}, nil
		}
		return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "pid_gone"}, nil
	}}
	mgr, err := NewManager(ManagerConfig{HostID: "h-lost-grant", LeaseKeepaliveInterval: 10 * time.Second}, exec, sink, ob, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	sink.setPeer(mgr)
	const jobID int64 = 9412
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "lost-grant", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
		HostId: "h-lost-grant", DeviceSerial: "S-LOST-GRANT", ExecutionEpoch: 1, LeaseFencingToken: 81,
		SpecialtyKey: "monkey",
		Steps: []*agentv2.StageStepSpec{
			{StepId: "s3-launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}
	select {
	case <-launchStarted:
	case <-time.After(2 * time.Second):
		t.Fatalf("launch never started")
	}

	resp, err := mgr.ResumeActiveJob(context.Background(), jobID, 2, 40*time.Millisecond, 2*time.Millisecond)
	if err != nil {
		t.Fatalf("ResumeActiveJob err = %v", err)
	}
	if resp == nil || !resp.GetGranted() || resp.GetGrantedExecutionEpoch() != 2 {
		t.Fatalf("ResumeActiveJob resp = %+v, want granted e2", resp)
	}
	if epoch, active := resumeActiveEpoch(mgr, jobID); !active || epoch != 2 {
		t.Fatalf("job not at healthy e2: epoch=%d active=%v", epoch, active)
	}
	if resumeActiveAbort(mgr, jobID) {
		t.Fatalf("lost-grant replay must not abort the healthy job")
	}
	reqs := resumeSinkResumes(sink.memSink)
	if len(reqs) != 2 {
		t.Fatalf("published requests = %d, want 2", len(reqs))
	}
	if reqs[0].GetRequestId() == "" || reqs[0].GetRequestId() != reqs[1].GetRequestId() {
		t.Fatalf("lost-grant retry must reuse request_id: %q vs %q",
			reqs[0].GetRequestId(), reqs[1].GetRequestId())
	}
	if reqs[0].GetResumeAttempt() != 1 || reqs[1].GetResumeAttempt() != 2 {
		t.Fatalf("attempts = %d/%d, want 1/2", reqs[0].GetResumeAttempt(), reqs[1].GetResumeAttempt())
	}
	msgIDs := sink.msgIDSnapshot()
	if len(msgIDs) != 2 {
		t.Fatalf("msgIDs = %d, want 2", len(msgIDs))
	}
	assertAllUnique(t, "Nats-Msg-Id", msgIDs)

	close(releaseLaunch)
	rep := ob.waitReport(t, 3*time.Second)
	mgr.Wait()
	if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED ||
		rep.GetExecutionEpoch() != 2 {
		t.Fatalf("unexpected completion after lost-grant replay: status=%v epoch=%d",
			rep.GetTerminalStatus(), rep.GetExecutionEpoch())
	}
}

// R1: a late granted=true arriving during the retry backoff advances the epoch;
// ResumeActiveJob must stop after the backoff without publishing extra requests.
func TestResumeActiveJobLateGrantDuringBackoffStopsRetries(t *testing.T) {
	sink := &memSink{}
	ob := newMemOutbox()
	launchStarted := make(chan struct{})
	releaseLaunch := make(chan struct{})
	var once sync.Once
	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		if sctx.Step.GetStepId() == "s3-launch" {
			once.Do(func() { close(launchStarted) })
			<-releaseLaunch
			return StepResult{ExitCode: 0, ActivePID: 3003, LaunchVerified: true}, nil
		}
		return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "pid_gone"}, nil
	}}
	mgr, err := NewManager(ManagerConfig{HostID: "h-late-backoff", LeaseKeepaliveInterval: 10 * time.Second}, exec, sink, ob, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	const jobID int64 = 9413
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "late-backoff", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
		HostId: "h-late-backoff", DeviceSerial: "S-LATE-BACKOFF", ExecutionEpoch: 1, LeaseFencingToken: 82,
		SpecialtyKey: "monkey",
		Steps: []*agentv2.StageStepSpec{
			{StepId: "s3-launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}
	select {
	case <-launchStarted:
	case <-time.After(2 * time.Second):
		t.Fatalf("launch never started")
	}

	type result struct {
		resp *agentv2.JobResumeResponse
		err  error
	}
	resultCh := make(chan result, 1)
	go func() {
		resp, e := mgr.ResumeActiveJob(context.Background(), jobID, 3, 30*time.Millisecond, 200*time.Millisecond)
		resultCh <- result{resp: resp, err: e}
	}()
	waitUntil(t, 2*time.Second, "first resume request", func() bool {
		return len(resumeSinkResumes(sink)) == 1
	})
	req := resumeSinkResumes(sink)[0]
	// Wait until attempt 1 timed out and its waiter was removed (backoff window).
	waitUntil(t, 2*time.Second, "attempt 1 waiter removed", func() bool {
		return resumeWaitersCount(mgr, jobID) == 0
	})
	if err := mgr.HandleResumeResponse(&agentv2.JobResumeResponse{
		RequestId:             req.GetRequestId(),
		JobId:                 jobID,
		Granted:               true,
		GrantedExecutionEpoch: 2,
		LeaseFencingToken:     82,
	}); err != nil {
		t.Fatalf("HandleResumeResponse(late grant): %v", err)
	}
	select {
	case res := <-resultCh:
		if res.err != nil {
			t.Fatalf("ResumeActiveJob err = %v", res.err)
		}
		if res.resp == nil || !res.resp.GetGranted() || res.resp.GetGrantedExecutionEpoch() != 2 {
			t.Fatalf("ResumeActiveJob resp = %+v, want synthetic granted e2", res.resp)
		}
	case <-time.After(2 * time.Second):
		t.Fatalf("ResumeActiveJob did not exit")
	}
	if got := len(resumeSinkResumes(sink)); got != 1 {
		t.Fatalf("extra resume requests published after late grant: %d, want 1", got)
	}
	if epoch, active := resumeActiveEpoch(mgr, jobID); !active || epoch != 2 {
		t.Fatalf("job epoch = (%d, %v), want (2, true)", epoch, active)
	}
	if resumeActiveAbort(mgr, jobID) {
		t.Fatalf("late grant path must not abort")
	}

	close(releaseLaunch)
	rep := ob.waitReport(t, 3*time.Second)
	mgr.Wait()
	if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED ||
		rep.GetExecutionEpoch() != 2 {
		t.Fatalf("unexpected completion: status=%v epoch=%d", rep.GetTerminalStatus(), rep.GetExecutionEpoch())
	}
}

type hookTerminalOutbox struct {
	*memOutbox
	mu        sync.Mutex
	eventsMu  *sync.Mutex
	events    *[]string
	onEnqueue func(rep *agentv2.JobCompletionReport)
}

func (o *hookTerminalOutbox) EnqueueAndNotify(rep *agentv2.JobCompletionReport) (*agentv2.JobCompletionReport, error) {
	if o.events != nil && o.eventsMu != nil {
		o.eventsMu.Lock()
		*o.events = append(*o.events, "enqueue")
		o.eventsMu.Unlock()
	}
	if o.onEnqueue != nil {
		o.onEnqueue(rep)
	}
	return o.memOutbox.EnqueueAndNotify(rep)
}

type failingTerminalOutbox struct {
	calls atomic.Int32
}

func (o *failingTerminalOutbox) EnqueueAndNotify(*agentv2.JobCompletionReport) (*agentv2.JobCompletionReport, error) {
	o.calls.Add(1)
	return nil, errors.New("simulated disk full")
}

func TestTerminalResumeHandoffHooksLifecycle(t *testing.T) {
	newHookedJob := func(t *testing.T, hostID string, outbox CompletionOutbox, hooks *ManagerConfig, sink EventSink) (*Manager, *memOutbox, string, int64, uint64, chan struct{}, chan struct{}, chan struct{}) {
		t.Helper()
		launchStarted := make(chan struct{})
		releaseLaunch := make(chan struct{})
		var launchOnce sync.Once
		exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
			if sctx.Step.GetStepId() == "s3-launch" {
				launchOnce.Do(func() { close(launchStarted) })
				<-releaseLaunch
				return StepResult{ExitCode: 0, ActivePID: 4004, LaunchVerified: true}, nil
			}
			return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "pid_gone"}, nil
		}}
		var memOb *memOutbox
		if ho, ok := outbox.(*hookTerminalOutbox); ok {
			memOb = ho.memOutbox
		} else {
			memOb = newMemOutbox()
		}
		cfg := *hooks
		manager, err := NewManager(cfg, exec, sink, outbox, nil, nil)
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		const jobID int64 = 9414
		const leaseToken uint64 = 83
		if err := manager.Dispatch(&agentv2.StageDispatchCommand{
			CommandId: "handoff-hook-" + hostID, PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
			HostId: hostID, DeviceSerial: "S-HOOK-1", ExecutionEpoch: 1, LeaseFencingToken: leaseToken,
			SpecialtyKey: "monkey",
			Steps: []*agentv2.StageStepSpec{
				{StepId: "s3-launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
				{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
			},
		}); err != nil {
			t.Fatalf("Dispatch: %v", err)
		}
		select {
		case <-launchStarted:
		case <-time.After(2 * time.Second):
			t.Fatalf("launch never started")
		}
		return manager, memOb, fmt.Sprintf("comp-%d-e1-l%d", jobID, leaseToken), jobID, leaseToken, launchStarted, releaseLaunch, make(chan struct{})
	}

	t.Run("prepare_before_enqueue_and_finalize_after_release", func(t *testing.T) {
		sink := &memSink{}
		var (
			mu                  sync.Mutex
			events              []string
			preparedReqID       string
			finalizedReqID      string
			finalizedEpoch      uint64
			activeAtFinish      uint32
			gateClosedAtPrepare bool
			ledgerReqAtPrepare  string
			finalizeCalled      = make(chan struct{})
			finalizeOnce        sync.Once
			preparedReportI     string
		)
		var mgr *Manager
		cfg := ManagerConfig{
			HostID: "h-hook-normal",
			OnPrepareTerminalResumeHandoff: func(rep *agentv2.JobCompletionReport, activeResumeRequestID string) {
				if mgr != nil {
					mgr.mu.Lock()
					gateClosedAtPrepare = mgr.terminalHandoff[rep.GetJobId()]
					ledgerReqAtPrepare = mgr.activeResumeRequestIDLocked(rep.GetJobId(), rep.GetExecutionEpoch())
					mgr.mu.Unlock()
				}
				mu.Lock()
				events = append(events, "prepare")
				preparedReqID = activeResumeRequestID
				preparedReportI = rep.GetCompletionId()
				mu.Unlock()
			},
			OnCancelTerminalResumeHandoff: func(completionID string) {
				mu.Lock()
				events = append(events, "cancel")
				mu.Unlock()
			},
			OnFinalizeTerminalResumeHandoff: func(rep *agentv2.JobCompletionReport, activeResumeRequestID string, promotedEpoch uint64) {
				if mgr != nil {
					activeAtFinish = mgr.ActiveJobCount()
				}
				mu.Lock()
				events = append(events, "finalize")
				finalizedReqID = activeResumeRequestID
				finalizedEpoch = promotedEpoch
				mu.Unlock()
				finalizeOnce.Do(func() { close(finalizeCalled) })
			},
		}
		outbox := &hookTerminalOutbox{memOutbox: newMemOutbox(), eventsMu: &mu, events: &events}
		m, ob, wantCID, jobID, _, _, releaseLaunch, _ := newHookedJob(t, "h-hook-normal", outbox, &cfg, sink)
		mgr = m
		resumeDone := make(chan error, 1)
		go func() {
			_, e := m.ResumeActiveJob(context.Background(), jobID, 1, 2*time.Second, time.Millisecond)
			resumeDone <- e
		}()
		waitUntil(t, 2*time.Second, "active resume request", func() bool { return len(resumeSinkResumes(sink)) == 1 })
		reqID := resumeSinkResumes(sink)[0].GetRequestId()

		close(releaseLaunch)
		select {
		case <-finalizeCalled:
		case <-time.After(3 * time.Second):
			t.Fatalf("finalize hook was not called")
		}
		rep := ob.waitReport(t, 2*time.Second)
		m.Wait()
		select {
		case <-resumeDone:
		case <-time.After(2 * time.Second):
			t.Fatalf("ResumeActiveJob did not exit after natural completion")
		}
		if rep.GetCompletionId() != wantCID {
			t.Fatalf("completion_id = %q, want %q", rep.GetCompletionId(), wantCID)
		}
		mu.Lock()
		gotEvents := append([]string(nil), events...)
		gotPrepared, gotFinalized, gotEpoch, gotCID := preparedReqID, finalizedReqID, finalizedEpoch, preparedReportI
		mu.Unlock()
		if gotPrepared != reqID || gotFinalized != reqID || gotCID != wantCID {
			t.Fatalf("hook request_id mismatch: prepared=%q finalized=%q want=%q cid=%q", gotPrepared, gotFinalized, reqID, gotCID)
		}
		if gotEpoch != 1 {
			t.Fatalf("finalize promotedEpoch = %d, want 1", gotEpoch)
		}
		if activeAtFinish != 0 {
			t.Fatalf("activeJobs still non-empty at finalize: %d", activeAtFinish)
		}
		if !gateClosedAtPrepare || ledgerReqAtPrepare != reqID {
			t.Fatalf("prepare must run with terminalHandoff closed and R_active ledger present: gate=%v ledgerReq=%q want=%q",
				gateClosedAtPrepare, ledgerReqAtPrepare, reqID)
		}
		if len(gotEvents) != 3 || gotEvents[0] != "prepare" || gotEvents[1] != "enqueue" || gotEvents[2] != "finalize" {
			t.Fatalf("hook ordering = %v, want [prepare enqueue finalize]", gotEvents)
		}
		m.mu.Lock()
		_, thLeft := m.terminalHandoff[jobID]
		_, rrLeft := m.resumeRequests[jobID]
		m.mu.Unlock()
		if thLeft || rrLeft {
			t.Fatalf("terminalHandoff/resumeRequests leaked after completion: terminalHandoff=%v resumeRequests=%v", thLeft, rrLeft)
		}
	})

	t.Run("cancel_hook_when_enqueue_exhausted", func(t *testing.T) {
		sink := &memSink{}
		var (
			mu             sync.Mutex
			events         []string
			cancelCID      string
			finalizeCalled bool
			prepareCID     string
			prepareDone    = make(chan struct{})
			prepareOnce    sync.Once
		)
		cfg := ManagerConfig{
			HostID: "h-hook-cancel",
			OnPrepareTerminalResumeHandoff: func(rep *agentv2.JobCompletionReport, activeResumeRequestID string) {
				mu.Lock()
				events = append(events, "prepare")
				prepareCID = rep.GetCompletionId()
				mu.Unlock()
				prepareOnce.Do(func() { close(prepareDone) })
			},
			OnCancelTerminalResumeHandoff: func(completionID string) {
				mu.Lock()
				events = append(events, "cancel")
				cancelCID = completionID
				mu.Unlock()
			},
			OnFinalizeTerminalResumeHandoff: func(*agentv2.JobCompletionReport, string, uint64) {
				mu.Lock()
				finalizeCalled = true
				mu.Unlock()
			},
		}
		failOut := &failingTerminalOutbox{}
		m, _, wantCID, jobID, _, _, releaseLaunch, _ := newHookedJob(t, "h-hook-cancel", failOut, &cfg, sink)
		resumeDone := make(chan error, 1)
		go func() {
			_, e := m.ResumeActiveJob(context.Background(), jobID, 1, 2*time.Second, time.Millisecond)
			resumeDone <- e
		}()
		waitUntil(t, 2*time.Second, "active resume request", func() bool { return len(resumeSinkResumes(sink)) == 1 })
		close(releaseLaunch)
		select {
		case <-prepareDone:
		case <-time.After(2 * time.Second):
			t.Fatalf("prepare hook was not called")
		}
		m.Wait()
		select {
		case <-resumeDone:
		case <-time.After(2 * time.Second):
			t.Fatalf("ResumeActiveJob did not exit")
		}
		mu.Lock()
		gotEvents := append([]string(nil), events...)
		gotCancel, gotPrepared, gotFinalize := cancelCID, prepareCID, finalizeCalled
		mu.Unlock()
		if failOut.calls.Load() == 0 {
			t.Fatalf("outbox enqueue was never attempted")
		}
		if gotPrepared != wantCID || gotCancel != wantCID {
			t.Fatalf("prepare/cancel completion_id mismatch: prepare=%q cancel=%q want=%q", gotPrepared, gotCancel, wantCID)
		}
		if gotFinalize {
			t.Fatalf("finalize hook must not be called when enqueue exhausted")
		}
		if len(gotEvents) != 2 || gotEvents[0] != "prepare" || gotEvents[1] != "cancel" {
			t.Fatalf("hook events = %v, want [prepare cancel]", gotEvents)
		}
		m.mu.Lock()
		_, thLeft := m.terminalHandoff[jobID]
		_, rrLeft := m.resumeRequests[jobID]
		_, activeLeft := m.activeJobs[jobID]
		m.mu.Unlock()
		if thLeft || rrLeft || activeLeft {
			t.Fatalf("enqueue exhaustion leaked ledger state: terminalHandoff=%v resumeRequests=%v active=%v",
				thLeft, rrLeft, activeLeft)
		}
	})

	t.Run("enqueue_epoch_race_finalize_promotes_immediately", func(t *testing.T) {
		sink := &memSink{}
		var (
			mu             sync.Mutex
			events         []string
			preparedReqID  string
			finalizedReqID string
			finalizedEpoch uint64
			rejectEpoch    uint64
			resumeErr      error
			finalizeSeen   = make(chan struct{})
			finalizeOnce   sync.Once
		)
		var mgr *Manager
		var activeReqID string
		cfg := ManagerConfig{
			HostID: "h-hook-race",
			OnPrepareTerminalResumeHandoff: func(rep *agentv2.JobCompletionReport, activeResumeRequestID string) {
				mu.Lock()
				events = append(events, "prepare")
				preparedReqID = activeResumeRequestID
				rejectEpoch = rep.GetExecutionEpoch()
				mu.Unlock()
			},
			OnFinalizeTerminalResumeHandoff: func(rep *agentv2.JobCompletionReport, activeResumeRequestID string, promotedEpoch uint64) {
				mu.Lock()
				events = append(events, "finalize")
				finalizedReqID = activeResumeRequestID
				finalizedEpoch = promotedEpoch
				mu.Unlock()
				finalizeOnce.Do(func() { close(finalizeSeen) })
			},
		}
		outbox := &hookTerminalOutbox{memOutbox: newMemOutbox()}
		outbox.eventsMu = &mu
		outbox.events = &events
		outbox.onEnqueue = func(rep *agentv2.JobCompletionReport) {
			mu.Lock()
			events = append(events, "enqueue-race-grant")
			reqID := activeReqID
			mu.Unlock()
			err := mgr.HandleResumeResponse(&agentv2.JobResumeResponse{
				RequestId:             reqID,
				JobId:                 rep.GetJobId(),
				Granted:               true,
				GrantedExecutionEpoch: 2,
				LeaseFencingToken:     rep.GetLeaseFencingToken(),
			})
			mu.Lock()
			resumeErr = err
			mu.Unlock()
		}
		m, ob, _, jobID, _, _, releaseLaunch, _ := newHookedJob(t, "h-hook-race", outbox, &cfg, sink)
		mgr = m
		resumeDone := make(chan error, 1)
		go func() {
			_, e := m.ResumeActiveJob(context.Background(), jobID, 1, 2*time.Second, time.Millisecond)
			resumeDone <- e
		}()
		waitUntil(t, 2*time.Second, "active resume request", func() bool { return len(resumeSinkResumes(sink)) == 1 })
		mu.Lock()
		activeReqID = resumeSinkResumes(sink)[0].GetRequestId()
		mu.Unlock()

		close(releaseLaunch)
		select {
		case <-finalizeSeen:
		case <-time.After(3 * time.Second):
			t.Fatalf("finalize hook was not called")
		}
		rep := ob.waitReport(t, 2*time.Second)
		m.Wait()
		select {
		case err := <-resumeDone:
			if err != nil {
				t.Fatalf("ResumeActiveJob err = %v", err)
			}
		case <-time.After(2 * time.Second):
			t.Fatalf("ResumeActiveJob did not return after race grant")
		}
		if rep.GetExecutionEpoch() != 1 {
			t.Fatalf("precondition: persisted report must carry epoch 1, got %d", rep.GetExecutionEpoch())
		}
		mu.Lock()
		gotEvents := append([]string(nil), events...)
		gotPrepared, gotFinalized, gotEpoch, gotErr := preparedReqID, finalizedReqID, finalizedEpoch, resumeErr
		mu.Unlock()
		if gotErr != nil {
			t.Fatalf("HandleResumeResponse during enqueue err = %v", gotErr)
		}
		if gotPrepared != gotFinalized || gotPrepared == "" {
			t.Fatalf("hook request_id mismatch: prepared=%q finalized=%q", gotPrepared, gotFinalized)
		}
		if gotEpoch != 2 {
			t.Fatalf("finalize promotedEpoch = %d, want 2 (epoch advanced during enqueue)", gotEpoch)
		}
		if len(gotEvents) != 4 ||
			gotEvents[0] != "prepare" ||
			gotEvents[1] != "enqueue" ||
			gotEvents[2] != "enqueue-race-grant" ||
			gotEvents[3] != "finalize" {
			t.Fatalf("hook events/order = %v, want [prepare enqueue enqueue-race-grant finalize]", gotEvents)
		}
		_ = rejectEpoch
	})
}

type blockingTerminalOutbox struct {
	*memOutbox
	entered chan struct{}
	release chan struct{}
	once    sync.Once
}

func (o *blockingTerminalOutbox) EnqueueAndNotify(rep *agentv2.JobCompletionReport) (*agentv2.JobCompletionReport, error) {
	o.once.Do(func() {
		close(o.entered)
		<-o.release
	})
	return o.memOutbox.EnqueueAndNotify(rep)
}

// R4-C: once runJob enters the terminal handoff/enqueue section, a concurrent
// ResumeActiveJob (e.g. OnReconnect during disk fsync) must be rejected by the
// terminalHandoff admission gate without allocating R_active or publishing any
// JobResumeRequest. The report must settle with the correct epoch afterwards.
func TestR4CResumeBlockedDuringTerminalEnqueueAdmissionGate(t *testing.T) {
	sink := &memSink{}
	blocking := &blockingTerminalOutbox{
		memOutbox: newMemOutbox(),
		entered:   make(chan struct{}),
		release:   make(chan struct{}),
	}
	var releaseOnce sync.Once
	releaseAll := func() { releaseOnce.Do(func() { close(blocking.release) }) }
	defer releaseAll()

	var (
		hooksMu sync.Mutex
		events  []string
	)
	cfg := ManagerConfig{
		HostID: "h-r4c-gate",
		OnPrepareTerminalResumeHandoff: func(rep *agentv2.JobCompletionReport, activeResumeRequestID string) {
			hooksMu.Lock()
			events = append(events, "prepare:"+activeResumeRequestID)
			hooksMu.Unlock()
		},
		OnFinalizeTerminalResumeHandoff: func(rep *agentv2.JobCompletionReport, activeResumeRequestID string, promotedEpoch uint64) {
			hooksMu.Lock()
			events = append(events, fmt.Sprintf("finalize:%s:e%d", activeResumeRequestID, promotedEpoch))
			hooksMu.Unlock()
		},
	}
	exec := &funcExecutor{fn: func(_ context.Context, sctx StepContext) (StepResult, error) {
		return StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "pid_gone"}, nil
	}}
	mgr, err := NewManager(cfg, exec, sink, blocking, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	const (
		jobID      int64  = 9415
		leaseToken uint64 = 84
	)
	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "r4c-gate", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
		HostId: "h-r4c-gate", DeviceSerial: "S-R4C-GATE", ExecutionEpoch: 1, LeaseFencingToken: leaseToken,
		SpecialtyKey: "monkey",
		Steps: []*agentv2.StageStepSpec{
			{StepId: "s3-launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			{StepId: "s5a", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}
	select {
	case <-blocking.entered:
	case <-time.After(2 * time.Second):
		t.Fatalf("runJob never entered terminal enqueue")
	}

	// Precondition: terminal gate is closed before enqueue while activeJobs is
	// still registered and no R_active exists yet.
	mgr.mu.Lock()
	gateSet := mgr.terminalHandoff[jobID]
	_, stillActive := mgr.activeJobs[jobID]
	ledgerLen := len(mgr.resumeRequests)
	mgr.mu.Unlock()
	if !gateSet || !stillActive || ledgerLen != 0 {
		t.Fatalf("precondition failed: gate=%v active=%v resumeRequests=%d", gateSet, stillActive, ledgerLen)
	}

	type resumeResult struct {
		resp *agentv2.JobResumeResponse
		err  error
	}
	resumeCh := make(chan resumeResult, 1)
	go func() {
		resp, e := mgr.ResumeActiveJob(context.Background(), jobID, 1, 100*time.Millisecond, time.Millisecond)
		resumeCh <- resumeResult{resp: resp, err: e}
	}()
	var res resumeResult
	select {
	case res = <-resumeCh:
	case <-time.After(time.Second):
		releaseAll()
		t.Fatalf("ResumeActiveJob was not rejected promptly by terminalHandoff gate")
	}
	if res.err != nil && !errors.Is(res.err, ErrJobNotActive) {
		releaseAll()
		t.Fatalf("ResumeActiveJob during terminal enqueue err = %v, want ErrJobNotActive", res.err)
	}
	if res.err == nil || res.resp != nil {
		releaseAll()
		t.Fatalf("ResumeActiveJob during terminal enqueue = (%+v, %v), want (nil, ErrJobNotActive)", res.resp, res.err)
	}
	if got := len(resumeSinkResumes(sink)); got != 0 {
		releaseAll()
		t.Fatalf("JobResumeRequests published during terminal enqueue: %d", got)
	}
	mgr.mu.Lock()
	gateStillSet := mgr.terminalHandoff[jobID]
	ledgerLen = len(mgr.resumeRequests)
	mgr.mu.Unlock()
	if !gateStillSet || ledgerLen != 0 {
		releaseAll()
		t.Fatalf("R4-C gate leaked/allowed allocation during enqueue: gate=%v resumeRequests=%d",
			gateStillSet, ledgerLen)
	}

	releaseAll()
	rep := blocking.waitReport(t, 2*time.Second)
	mgr.Wait()
	if rep.GetExecutionEpoch() != 1 {
		t.Fatalf("terminal report epoch = %d, want 1", rep.GetExecutionEpoch())
	}
	mgr.mu.Lock()
	_, thLeft := mgr.terminalHandoff[jobID]
	_, rrLeft := mgr.resumeRequests[jobID]
	_, activeLeft := mgr.activeJobs[jobID]
	mgr.mu.Unlock()
	if thLeft || rrLeft || activeLeft {
		t.Fatalf("ledger leak after terminal completion: terminalHandoff=%v resumeRequests=%v active=%v",
			thLeft, rrLeft, activeLeft)
	}
	hooksMu.Lock()
	gotEvents := append([]string(nil), events...)
	hooksMu.Unlock()
	// OnPrepare must not fire without R_active; only the unconditional finalize
	// callback is invoked with an empty request id and the unchanged epoch.
	if len(gotEvents) != 1 || gotEvents[0] != "finalize::e1" {
		t.Fatalf("unexpected handoff hooks without R_active: %v", gotEvents)
	}
}
