package engine

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats.go/jetstream"
	"google.golang.org/protobuf/proto"
)

const (
	DefaultFlashKLaneLimit         = 2
	DefaultMonitorInterval         = 15 * time.Second
	DefaultCustomLoopInterval      = 30 * time.Second
	DefaultLeaseKeepaliveInterval  = 60 * time.Second
	DefaultForceDisarmTimeout      = 30 * time.Second
	DefaultMaxForceDisarmTimeout   = 30 * time.Second
	DefaultMonitorFailureThreshold = 3
	DefaultCleanupStepTimeout      = 15 * time.Second
	// DefaultBootCompletedRestartBudget is the restart/reboot tolerance for the
	// Stage 4A check_boot_completed readiness gate on online-expected jobs
	// (ADR-0072 D2.1: default_abnormal_offline_seconds = 1800).
	DefaultBootCompletedRestartBudget = 1800 * time.Second

	// terminalOutboxMaxAttempts bounds durable terminal completion report
	// enqueue retries so a full disk cannot keep a job goroutine alive forever
	// or block Shutdown.
	terminalOutboxMaxAttempts = 4
	// terminalOutboxInitialBackoff is the initial delay between terminal outbox
	// enqueue retries; it doubles after each failed retry.
	terminalOutboxInitialBackoff = 100 * time.Millisecond

	// DefaultResumeMaxAttempts bounds the per-job JobResumeRequest attempts in
	// one resume cycle.
	DefaultResumeMaxAttempts = 3
	// DefaultResumeAttemptTimeout bounds each JobResumeRequest publish+wait.
	DefaultResumeAttemptTimeout = 10 * time.Second
	// DefaultResumeInitialBackoff is the initial delay between resume attempts;
	// it doubles after each transient failure/timeout.
	DefaultResumeInitialBackoff = 2 * time.Second

	// resumeRejectedDisarmTimeoutSeconds is the bounded Stage 5A disarm ceiling
	// used when a fencing-matched JobResumeResponse rejects a resume.
	resumeRejectedDisarmTimeoutSeconds = 30
)

var (
	// ErrInvalidDispatch indicates missing required fencing/identity fields on StageDispatchCommand.
	ErrInvalidDispatch = errors.New("engine: invalid StageDispatchCommand")

	// ErrDuplicateJob indicates the same (job_id, execution_epoch) is already active or pending ACK.
	ErrDuplicateJob = errors.New("engine: job execution epoch already active or settled in outbox")

	// ErrDeviceBusy indicates another active job already holds the device serial on this host.
	ErrDeviceBusy = errors.New("engine: device serial already has an active job on this host")

	// ErrJobNotActive indicates an abort or resume targeted a job not running on this host.
	ErrJobNotActive = errors.New("engine: job not active on this host")

	// ErrStaleFencing indicates an abort or resume carried a stale epoch or mismatched lease token.
	ErrStaleFencing = errors.New("engine: stale execution_epoch or mismatched lease_fencing_token")

	// ErrTerminalReportNotPersisted indicates the authoritative terminal
	// completion report could not be written to the durable outbox after
	// bounded retries and was surfaced through OnError.
	ErrTerminalReportNotPersisted = errors.New("engine: terminal completion report not persisted to durable outbox")

	// ErrResumeInFlight indicates a resume handshake for the same active job is
	// already running; callers must not stack additional JobResumeRequests.
	ErrResumeInFlight = errors.New("engine: resume handshake already in flight")
)

// EventSink is the narrow JetStream/KV publish surface needed by Manager
// (satisfied by *natsclient.Client).
type EventSink interface {
	PutJobProgress(ctx context.Context, ev *agentv2.StageProgressEvent) (uint64, error)
	PublishEventEnvelope(
		ctx context.Context,
		subject string,
		msgID string,
		env *agentv2.Envelope,
	) (*jetstream.PubAck, error)
}

// CompletionOutbox persists and asynchronously replays authoritative JobCompletionReport
// records until terminal JobCompletionAck (satisfied by *outbox.Dispatcher).
type CompletionOutbox interface {
	EnqueueAndNotify(rep *agentv2.JobCompletionReport) (*agentv2.JobCompletionReport, error)
}

// SettledLookup optionally checks whether a (job_id, execution_epoch) already has
// an unacknowledged completion report on disk (satisfied by *outbox.Store).
type SettledLookup interface {
	HasJobEpoch(jobID int64, executionEpoch uint64) bool
}

// ManagerConfig configures the V2 Six-Stage Execution Engine.
type ManagerConfig struct {
	HostID                 string
	FlashKLaneLimit        int
	DefaultMonitorInterval time.Duration
	DefaultCustomInterval  time.Duration
	// LeaseKeepaliveInterval controls how often the engine refreshes the
	// job_progress KV snapshot while a job is alive. The control-plane
	// V2LeaseRenewer uses that freshness as its lease-renewal gate. <= 0 uses
	// DefaultLeaseKeepaliveInterval.
	LeaseKeepaliveInterval  time.Duration
	DefaultForceDisarmLimit time.Duration
	MaxForceDisarmLimit     time.Duration
	MonitorFailureThreshold int
	RequireBootCompleted4A  bool
	// BootCompletedRestartBudget bounds how long the Stage 4A
	// check_boot_completed gate tolerates an online-expected device being
	// unready (crash/reboot) before failing the job. <= 0 uses
	// DefaultBootCompletedRestartBudget.
	BootCompletedRestartBudget time.Duration
	Clock                      func() time.Time
	OnError                    func(jobID int64, stage string, err error)

	// Custom4CKLaneLimit bounds concurrent Stage 4C child scripts on this host
	// (independent of FlashKLaneLimit). <= 0 uses DefaultCustom4CKLaneLimit (2).
	Custom4CKLaneLimit int
	// JobLogsRoot overrides the root for 4C artifact/IPC directory resolution.
	// Empty falls back to DefaultStepExecutor.JobLogsRoot (then TempDir/stp-agent-job-logs).
	JobLogsRoot string
	// Custom4CDrainTimeout bounds the Stage 5B custom-artifact drain window.
	// <= 0 uses DefaultCustom4CDrainTimeout (90s); always derived from collectCtx.
	Custom4CDrainTimeout time.Duration
	// Custom4CUploadTimeout bounds one raw 4C file upload. <= 0 uses 30s.
	Custom4CUploadTimeout time.Duration
	// CustomArtifactUploader optionally enables direct raw 4C artifact uploads
	// (satisfied by *objstore.Client). Nil degrades safely to upload no-op.
	CustomArtifactUploader CustomArtifactUploader
	// Custom4CProgressSink optionally overrides the KV writer for job4c.<job_id>
	// JSON summaries. Nil falls back to m.sink when it implements Custom4CProgressSink.
	Custom4CProgressSink Custom4CProgressSink

	// Terminal resume handoff lifecycle hooks (#4776 R4). They bridge an active
	// job's unresolved recovery request_id into the outbox resume coordinator
	// without racing the outbox dispatcher wakeup.
	OnPrepareTerminalResumeHandoff  func(report *agentv2.JobCompletionReport, activeResumeRequestID string)
	OnCancelTerminalResumeHandoff   func(completionID string)
	OnFinalizeTerminalResumeHandoff func(report *agentv2.JobCompletionReport, activeResumeRequestID string, promotedEpoch uint64)
}

// Manager orchestrates concurrent per-device six-stage executions on a single host.
type Manager struct {
	cfg              ManagerConfig
	executor         StepExecutor
	sink             EventSink
	outbox           CompletionOutbox
	settledLookup    SettledLookup
	collectorFactory LogCollectorFactory
	flashLanes       *FlashLanePool

	mainRootCtx      context.Context
	mainRootCancel   context.CancelFunc
	flashRootCtx     context.Context
	flashRootCancel  context.CancelFunc
	disarmRootCtx    context.Context
	disarmRootCancel context.CancelFunc
	shuttingDown     atomic.Bool

	mu              sync.Mutex
	activeJobs      map[int64]*activeJobHandle
	bySerial        map[string]int64
	highWaterEpochs map[int64]uint64
	resumeInFlight  map[int64]bool
	// terminalHandoff closes new active-resume admission once runJob enters
	// the terminal handoff/enqueue section (#4776 R4-C). Guarded by mu.
	terminalHandoff map[int64]bool
	// resumeRequests is the per-job stable recovery request_id ledger. Each
	// (jobID, from_epoch) pair keeps one stable idempotency request_id across
	// retries and reconnect waves; a new epoch allocates a fresh random ID.
	// Guarded by mu together with terminalHandoff so the terminal handoff
	// snapshot and resume admission share one atomic critical section.
	resumeRequests map[int64]*resumeRequestState
	// resumePubNonce + resumePubSeq make every JobResumeRequest publish carry a
	// unique Nats-Msg-Id so JetStream's duplicate window never swallows retries.
	resumePubNonce string
	resumePubSeq   atomic.Uint64
	wg             sync.WaitGroup

	progressMu     sync.RWMutex
	latestProgress map[int64]*agentv2.StageProgressEvent

	// newTicker is injectable for deterministic Stage 4A timing tests.
	newTicker func(time.Duration) (<-chan time.Time, func())

	custom4Lanes     *custom4CLanePool
	custom4CUploader CustomArtifactUploader
	custom4CKVSink   Custom4CProgressSink
	// custom4CHook is an optional unexported test seam for deterministic
	// interleaving choreography (nil in production).
	custom4CHook func(phase string, jobID int64, stepID string)
}

// NewManager constructs a V2 Six-Stage Execution Engine Manager.
func NewManager(
	cfg ManagerConfig,
	executor StepExecutor,
	sink EventSink,
	completionOutbox CompletionOutbox,
	collectorFactory LogCollectorFactory,
	settledLookup SettledLookup,
) (*Manager, error) {
	if strings.TrimSpace(cfg.HostID) == "" {
		return nil, errors.New("engine: HostID is required")
	}
	if executor == nil {
		return nil, errors.New("engine: StepExecutor is required")
	}
	if sink == nil {
		return nil, errors.New("engine: EventSink is required")
	}
	if completionOutbox == nil {
		return nil, errors.New("engine: CompletionOutbox is required")
	}
	if cfg.FlashKLaneLimit <= 0 {
		cfg.FlashKLaneLimit = DefaultFlashKLaneLimit
	}
	if cfg.DefaultMonitorInterval <= 0 {
		cfg.DefaultMonitorInterval = DefaultMonitorInterval
	}
	if cfg.DefaultCustomInterval <= 0 {
		cfg.DefaultCustomInterval = DefaultCustomLoopInterval
	}
	if cfg.LeaseKeepaliveInterval <= 0 {
		cfg.LeaseKeepaliveInterval = DefaultLeaseKeepaliveInterval
	}
	if cfg.DefaultForceDisarmLimit <= 0 {
		cfg.DefaultForceDisarmLimit = DefaultForceDisarmTimeout
	}
	if cfg.MaxForceDisarmLimit <= 0 {
		cfg.MaxForceDisarmLimit = DefaultMaxForceDisarmTimeout
	}
	if cfg.DefaultForceDisarmLimit > cfg.MaxForceDisarmLimit {
		cfg.DefaultForceDisarmLimit = cfg.MaxForceDisarmLimit
	}
	if cfg.MonitorFailureThreshold <= 0 {
		cfg.MonitorFailureThreshold = DefaultMonitorFailureThreshold
	}
	if cfg.BootCompletedRestartBudget <= 0 {
		cfg.BootCompletedRestartBudget = DefaultBootCompletedRestartBudget
	}
	if cfg.Clock == nil {
		cfg.Clock = time.Now
	}
	if cfg.Custom4CKLaneLimit <= 0 {
		cfg.Custom4CKLaneLimit = DefaultCustom4CKLaneLimit
	}
	if cfg.Custom4CDrainTimeout <= 0 {
		cfg.Custom4CDrainTimeout = DefaultCustom4CDrainTimeout
	}
	if cfg.Custom4CUploadTimeout <= 0 {
		cfg.Custom4CUploadTimeout = DefaultCustom4CUploadTimeout
	}
	if collectorFactory == nil {
		collectorFactory = NewNoopCollectorFactory()
	}
	custom4CKVSink := cfg.Custom4CProgressSink
	if custom4CKVSink == nil && sink != nil {
		if ks, ok := sink.(Custom4CProgressSink); ok {
			custom4CKVSink = ks
		}
	}

	mainRootCtx, mainRootCancel := context.WithCancel(context.Background())
	flashRootCtx, flashRootCancel := context.WithCancel(context.Background())
	disarmRootCtx, disarmRootCancel := context.WithCancel(context.Background())
	return &Manager{
		cfg:              cfg,
		executor:         executor,
		sink:             sink,
		outbox:           completionOutbox,
		settledLookup:    settledLookup,
		collectorFactory: collectorFactory,
		flashLanes:       NewFlashLanePool(cfg.FlashKLaneLimit),
		mainRootCtx:      mainRootCtx,
		mainRootCancel:   mainRootCancel,
		flashRootCtx:     flashRootCtx,
		flashRootCancel:  flashRootCancel,
		disarmRootCtx:    disarmRootCtx,
		disarmRootCancel: disarmRootCancel,
		activeJobs:       make(map[int64]*activeJobHandle),
		bySerial:         make(map[string]int64),
		highWaterEpochs:  make(map[int64]uint64),
		resumeInFlight:   make(map[int64]bool),
		terminalHandoff:  make(map[int64]bool),
		resumeRequests:   make(map[int64]*resumeRequestState),
		resumePubNonce:   generateResumePubNonce(),
		latestProgress:   make(map[int64]*agentv2.StageProgressEvent),
		custom4Lanes:     newCustom4CLanePool(cfg.Custom4CKLaneLimit),
		custom4CUploader: cfg.CustomArtifactUploader,
		custom4CKVSink:   custom4CKVSink,
		newTicker: func(d time.Duration) (<-chan time.Time, func()) {
			t := time.NewTicker(d)
			return t.C, t.Stop
		},
	}, nil
}

// FlashLanes exposes the host-level Stage 1 K-Lane pool for diagnostics/metrics.
func (m *Manager) FlashLanes() *FlashLanePool {
	return m.flashLanes
}

// ActiveJobCount returns the number of jobs currently executing on this host.
func (m *Manager) ActiveJobCount() uint32 {
	m.mu.Lock()
	defer m.mu.Unlock()
	n := len(m.activeJobs)
	if n <= 0 {
		return 0
	}
	if n > math.MaxUint32 {
		return math.MaxUint32
	}
	return uint32(n)
}

// ActiveJobIDs returns the IDs of all jobs currently executing on this host in
// ascending order.
func (m *Manager) ActiveJobIDs() []int64 {
	m.mu.Lock()
	defer m.mu.Unlock()
	ids := make([]int64, 0, len(m.activeJobs))
	for id := range m.activeJobs {
		ids = append(ids, id)
	}
	sort.Slice(ids, func(i, j int) bool { return ids[i] < ids[j] })
	return ids
}

// RefreshJobProgressKV immediately rewrites the latest job_progress KV snapshot
// for an active job with the handle's current execution_epoch and a fresh
// timestamp. Used after NATS reconnect or a granted JobResumeResponse epoch
// advance so V2LeaseRenewer observes the new epoch without waiting for the next
// keepalive tick. Only PutJobProgress is called (never STP_EVENTS).
func (m *Manager) RefreshJobProgressKV(ctx context.Context, jobID int64) {
	m.mu.Lock()
	handle, ok := m.activeJobs[jobID]
	m.mu.Unlock()
	if !ok || handle == nil {
		return
	}
	m.putLatestProgressKV(ctx, jobID, handle.deviceSerial, handle.leaseFencingToken, handle)
}

// RefreshAllProgressKV immediately refreshes job_progress KV for every active
// job on this host. Canceled contexts abort the pass promptly.
func (m *Manager) RefreshAllProgressKV(ctx context.Context) {
	for _, id := range m.ActiveJobIDs() {
		if ctx != nil && ctx.Err() != nil {
			return
		}
		m.RefreshJobProgressKV(ctx, id)
	}
}

// Shutdown signals active jobs to stop Stages 2..4 and skip Stage 5B while
// preserving a bounded Stage 5A Device Disarm window (ADR-0073 D5.1 / D5.3).
// A flash critical section already executing in Stage 1 is respected within the
// shutdown grace budget: flashRootCtx is cancelled only after ctx expires, at
// which point the interrupted step records an INCOMPLETE flash_integrity debt
// and still flushes its terminal report into the durable outbox. disarmRootCtx
// is likewise cancelled only after all jobs finish or ctx expires.
func (m *Manager) Shutdown(ctx context.Context) error {
	m.shuttingDown.Store(true)
	m.mainRootCancel()
	stopCriticalWatch := context.AfterFunc(ctx, func() {
		m.flashRootCancel()
		m.disarmRootCancel()
	})
	defer stopCriticalWatch()

	done := make(chan struct{})
	go func() {
		m.wg.Wait()
		close(done)
	}()
	select {
	case <-done:
		m.flashRootCancel()
		m.disarmRootCancel()
		return nil
	case <-ctx.Done():
		m.flashRootCancel()
		m.disarmRootCancel()
		// Give interrupted flash/5A goroutines a brief grace moment to flush
		// INCOMPLETE/terminal reports into the durable disk outbox before returning.
		select {
		case <-done:
		case <-time.After(500 * time.Millisecond):
		}
		return ctx.Err()
	}
}

// Wait blocks until all currently dispatched jobs have completed.
func (m *Manager) Wait() {
	m.wg.Wait()
}

// Dispatch validates a StageDispatchCommand, enforces per-device exclusivity,
// monotonic execution_epoch fencing, and idempotency, then starts the job's
// six-stage state machine asynchronously.
func (m *Manager) Dispatch(cmd *agentv2.StageDispatchCommand) error {
	if err := validateDispatch(cmd, m.cfg.HostID); err != nil {
		return err
	}
	if m.shuttingDown.Load() || m.mainRootCtx.Err() != nil {
		return context.Canceled
	}

	cloned := proto.Clone(cmd).(*agentv2.StageDispatchCommand)
	jobID := cloned.GetJobId()
	serial := strings.TrimSpace(cloned.GetDeviceSerial())
	epoch := cloned.GetExecutionEpoch()

	if m.settledLookup != nil && m.settledLookup.HasJobEpoch(jobID, epoch) {
		return ErrDuplicateJob
	}

	m.mu.Lock()
	if existing, ok := m.activeJobs[jobID]; ok {
		activeEpoch := existing.currentEpoch()
		m.mu.Unlock()
		switch {
		case epoch < activeEpoch:
			return fmt.Errorf("%w: job %d active at epoch %d (incoming stale epoch %d)", ErrStaleFencing, jobID, activeEpoch, epoch)
		case epoch == activeEpoch:
			return ErrDuplicateJob
		default:
			return fmt.Errorf("%w: job %d active at epoch %d (incoming %d)", ErrDeviceBusy, jobID, activeEpoch, epoch)
		}
	}
	if hw, ok := m.highWaterEpochs[jobID]; ok {
		if epoch < hw {
			m.mu.Unlock()
			return fmt.Errorf("%w: job %d already reached epoch %d (incoming stale epoch %d)", ErrStaleFencing, jobID, hw, epoch)
		}
		if epoch == hw {
			m.mu.Unlock()
			return ErrDuplicateJob
		}
	}
	if otherJobID, busy := m.bySerial[serial]; busy {
		m.mu.Unlock()
		return fmt.Errorf("%w: serial %s held by job %d", ErrDeviceBusy, serial, otherJobID)
	}

	mainCtx, mainCancel := context.WithCancel(m.mainRootCtx)
	flashCtx, flashCancel := context.WithCancel(m.flashRootCtx)
	disarmCtx, disarmCancel := context.WithCancel(m.disarmRootCtx)
	collectCtx, collectCancel := context.WithCancel(m.mainRootCtx)

	handle := &activeJobHandle{
		jobID:             jobID,
		deviceSerial:      serial,
		executionEpoch:    epoch,
		leaseFencingToken: cloned.GetLeaseFencingToken(),
		mainCancel:        mainCancel,
		flashCancel:       flashCancel,
		disarmCancel:      disarmCancel,
		collectCancel:     collectCancel,
		forceLimitFn:      m.effectiveForceDisarmLimit,
		curEpoch:          epoch,
		resumeWait:        make(map[string]chan resumeOutcome),
	}
	m.activeJobs[jobID] = handle
	m.bySerial[serial] = jobID
	m.recordHighWaterLocked(jobID, epoch)
	m.wg.Add(1)
	m.mu.Unlock()

	go func() {
		defer m.wg.Done()
		defer handle.stopTimers()
		defer mainCancel()
		defer flashCancel()
		defer disarmCancel()
		defer collectCancel()
		m.runJob(cloned, handle, mainCtx, flashCtx, disarmCtx, collectCtx)
	}()
	return nil
}

// HandleAbort validates fencing metadata and routes a tiered AbortCommand
// (ADR-0073 D5.3) to the active job.
func (m *Manager) HandleAbort(cmd *agentv2.AbortCommand) error {
	if cmd == nil || cmd.GetJobId() <= 0 {
		return errors.New("engine: invalid AbortCommand")
	}
	m.mu.Lock()
	handle, ok := m.activeJobs[cmd.GetJobId()]
	m.mu.Unlock()
	if !ok {
		return ErrJobNotActive
	}
	if err := checkFencing(handle, cmd.GetDeviceSerial(), cmd.GetExecutionEpoch(), cmd.GetLeaseFencingToken()); err != nil {
		return err
	}
	handle.applyAbort(abortSignal{
		force:                cmd.GetForce(),
		skipDisarm:           cmd.GetSkipDisarm(),
		disarmTimeoutSeconds: cmd.GetDisarmTimeoutSeconds(),
		operator:             cmd.GetOperator(),
		reason:               cmd.GetReason(),
	})
	return nil
}

type resumeRequestState struct {
	epoch     uint64
	requestID string
}

// RequestResume initiates the fenced UNKNOWN -> RUNNING recovery handshake
// (07-execution-protocol §1) for an active job and waits for the matching
// JobResumeResponse delivered via HandleResumeResponse.
func (m *Manager) RequestResume(ctx context.Context, jobID int64, requestID string, attempt uint32) (*agentv2.JobResumeResponse, error) {
	if jobID <= 0 || strings.TrimSpace(requestID) == "" {
		return nil, errors.New("engine: jobID and requestID are required for RequestResume")
	}
	m.mu.Lock()
	handle, ok := m.activeJobs[jobID]
	inHandoff := m.terminalHandoff[jobID]
	m.mu.Unlock()
	if !ok || inHandoff {
		return nil, ErrJobNotActive
	}
	return m.requestResumeAtEpoch(ctx, handle, jobID, requestID, attempt, handle.currentEpoch(), true)
}

func (m *Manager) requestResumeAtEpoch(
	ctx context.Context,
	handle *activeJobHandle,
	jobID int64,
	requestID string,
	attempt uint32,
	epoch uint64,
	checkHandoff bool,
) (*agentv2.JobResumeResponse, error) {
	ch := make(chan resumeOutcome, 1)
	handle.resumeMu.Lock()
	handle.resumeWait[requestID] = ch
	handle.resumeMu.Unlock()
	defer func() {
		handle.resumeMu.Lock()
		delete(handle.resumeWait, requestID)
		handle.resumeMu.Unlock()
	}()

	req := &agentv2.JobResumeRequest{
		RequestId:             requestID,
		JobId:                 jobID,
		HostId:                m.cfg.HostID,
		DeviceSerial:          handle.deviceSerial,
		CurrentExecutionEpoch: epoch,
		LeaseFencingToken:     handle.leaseFencingToken,
		ResumeAttempt:         attempt,
		RequestedAtUnixMs:     m.cfg.Clock().UnixMilli(),
	}
	env := &agentv2.Envelope{
		SchemaVersion:   2,
		TraceId:         fmt.Sprintf("resume:%d:%s", jobID, requestID),
		EmittedAtUnixMs: req.RequestedAtUnixMs,
		Payload: &agentv2.Envelope_JobResumeRequest{
			JobResumeRequest: req,
		},
	}
	if checkHandoff {
		// Public RequestResume must not publish once the job entered terminal
		// handoff / active removal (#4776 R4-C).
		m.mu.Lock()
		_, active := m.activeJobs[jobID]
		inHandoff := m.terminalHandoff[jobID]
		m.mu.Unlock()
		if !active || inHandoff {
			return nil, ErrJobNotActive
		}
	}
	// request_id is the stable business idempotency key; Nats-Msg-Id must be
	// unique per publish so JetStream's duplicate window never swallows retries.
	msgID := fmt.Sprintf("resume:%s:a%d:%s:%d", requestID, attempt, m.resumePubNonce, m.resumePubSeq.Add(1))
	if _, err := m.sink.PublishEventEnvelope(ctx, natsclient.JobEventSubject(jobID, "resume_request"), msgID, env); err != nil {
		return nil, fmt.Errorf("engine: publish JobResumeRequest: %w", err)
	}

	ticker := time.NewTicker(100 * time.Millisecond)
	defer ticker.Stop()
	for {
		select {
		case out := <-ch:
			return &agentv2.JobResumeResponse{
				RequestId:             requestID,
				JobId:                 jobID,
				Granted:               out.granted,
				GrantedExecutionEpoch: out.grantedEpoch,
				LeaseFencingToken:     handle.leaseFencingToken,
				RejectReason:          out.rejectReason,
				RespondedAtUnixMs:     m.cfg.Clock().UnixMilli(),
			}, nil
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-ticker.C:
			m.mu.Lock()
			_, stillActive := m.activeJobs[jobID]
			m.mu.Unlock()
			if !stillActive {
				return nil, ErrJobNotActive
			}
		}
	}
}

// HandleResumeResponse delivers a control-plane JobResumeResponse to a pending
// RequestResume waiter and advances the job's execution_epoch when granted.
//
// Epoch advancement on granted=true is monotonic and therefore always safe.
// A granted=false response is ONLY delivered to an exact pending waiter; any
// unmatched/late rejection is ignored (and logged) because its request may
// belong to an already-superseded epoch (#4776 R1). Rejected-resume 5A disarm
// decisions belong to ResumeActiveJob, which binds them to the requested epoch.
// Zero or mismatched lease tokens are rejected as ErrStaleFencing BEFORE any
// epoch advance.
func (m *Manager) HandleResumeResponse(resp *agentv2.JobResumeResponse) error {
	if resp == nil || resp.GetJobId() <= 0 || strings.TrimSpace(resp.GetRequestId()) == "" {
		return errors.New("engine: invalid JobResumeResponse")
	}
	m.mu.Lock()
	handle, ok := m.activeJobs[resp.GetJobId()]
	if !ok {
		m.mu.Unlock()
		return ErrJobNotActive
	}
	if handle.leaseFencingToken == 0 || resp.GetLeaseFencingToken() == 0 || resp.GetLeaseFencingToken() != handle.leaseFencingToken {
		m.mu.Unlock()
		return fmt.Errorf("%w: resume lease token %d != active %d", ErrStaleFencing, resp.GetLeaseFencingToken(), handle.leaseFencingToken)
	}
	// Epoch advancement and activeJobs membership are synchronized under m.mu
	// so terminal completion observes a stable latestEpoch before releasing the
	// handle: either this grant advances the epoch first, or the handle is gone
	// and the late grant routes to the outbox handoff instead.
	advanced := false
	if resp.GetGranted() && resp.GetGrantedExecutionEpoch() > handle.currentEpoch() {
		handle.updateEpoch(resp.GetGrantedExecutionEpoch())
		m.recordHighWaterLocked(resp.GetJobId(), resp.GetGrantedExecutionEpoch())
		advanced = true
	}
	m.mu.Unlock()
	if advanced {
		m.triggerAsyncProgressRefresh(resp.GetJobId())
	}
	handle.resumeMu.Lock()
	ch, waiting := handle.resumeWait[resp.GetRequestId()]
	handle.resumeMu.Unlock()
	if waiting {
		select {
		case ch <- resumeOutcome{
			granted:      resp.GetGranted(),
			grantedEpoch: resp.GetGrantedExecutionEpoch(),
			rejectReason: resp.GetRejectReason(),
		}:
		default:
		}
		return nil
	}
	if !resp.GetGranted() {
		m.reportErr(resp.GetJobId(), "resume_response_unmatched_reject",
			fmt.Errorf("ignoring unmatched JobResumeResponse granted=false request_id=%s reject_reason=%q",
				resp.GetRequestId(), strings.TrimSpace(resp.GetRejectReason())))
	}
	return nil
}

// activeResumeRequestIDLocked returns the stable request_id allocated for
// jobID's recovery from epoch, if any. Caller must hold m.mu.
func (m *Manager) activeResumeRequestIDLocked(jobID int64, epoch uint64) string {
	if jobID <= 0 || epoch == 0 {
		return ""
	}
	st := m.resumeRequests[jobID]
	if st == nil || st.epoch != epoch || st.requestID == "" {
		return ""
	}
	return st.requestID
}

// stableResumeRequestIDLocked returns the stable business idempotency
// request_id for jobID's recovery from forEpoch. Caller must hold m.mu so that
// admission (terminalHandoff check), allocation and the terminal handoff
// snapshot are one atomic critical section (#4776 R4-C).
func (m *Manager) stableResumeRequestIDLocked(jobID int64, forEpoch uint64) string {
	if m.resumeRequests == nil {
		m.resumeRequests = make(map[int64]*resumeRequestState)
	}
	if st := m.resumeRequests[jobID]; st != nil && st.epoch == forEpoch && st.requestID != "" {
		return st.requestID
	}
	requestID := generateStableResumeRequestID(jobID, forEpoch)
	m.resumeRequests[jobID] = &resumeRequestState{epoch: forEpoch, requestID: requestID}
	return requestID
}

// applyResumeRejectedAbort applies the bounded Stage 5A disarm escalation used
// when the control plane deterministically rejects a resume handshake. It skips
// Stage 5B (force=true) while keeping Stage 5A bounded (<=30s).
func applyResumeRejectedAbort(handle *activeJobHandle, rejectReason string) {
	if handle == nil {
		return
	}
	handle.applyAbort(abortSignal{
		force:                true,
		skipDisarm:           false,
		disarmTimeoutSeconds: resumeRejectedDisarmTimeoutSeconds,
		operator:             "system:resume_rejected",
		reason:               "resume_rejected:" + strings.TrimSpace(rejectReason),
	})
}

// triggerAsyncProgressRefresh schedules one non-blocking job_progress KV
// refresh bound to mainRootCtx so Shutdown cancels it promptly.
func (m *Manager) triggerAsyncProgressRefresh(jobID int64) {
	if jobID <= 0 || m.mainRootCtx == nil || m.mainRootCtx.Err() != nil || m.shuttingDown.Load() {
		return
	}
	m.wg.Add(1)
	go func() {
		defer m.wg.Done()
		m.RefreshJobProgressKV(m.mainRootCtx, jobID)
	}()
}

// ResumeActiveJob performs a bounded, single-flight JobResumeRequest/Response
// handshake for an active job (07-execution-protocol §1).
//
//   - Concurrent calls for the same job return ErrResumeInFlight immediately;
//     only one handshake may be in flight per job.
//   - All attempts and reconnect waves for the same from_epoch reuse one stable
//     request_id while each publish carries a unique Nats-Msg-Id; each attempt
//     is bounded by attemptTimeout. Transient publish failures/timeouts NEVER
//     disarm a healthy running job.
//   - A granted=true response advances the epoch (HandleResumeResponse) and
//     returns success; if a late grant advanced the epoch meanwhile, retries
//     stop immediately without sending another request.
//   - A granted=false rejection only applies when the job is still at the
//     requested epoch; old-epoch/late rejections are ignored. A same-epoch
//     fencing-matched rejection triggers a bounded Stage 5A disarm
//     (force=true, skip 5B) to prevent device-side orphan processes (#4746).
func (m *Manager) ResumeActiveJob(
	ctx context.Context,
	jobID int64,
	maxAttempts int,
	attemptTimeout time.Duration,
	initialBackoff time.Duration,
) (*agentv2.JobResumeResponse, error) {
	if jobID <= 0 {
		return nil, fmt.Errorf("%w: invalid job_id %d", ErrJobNotActive, jobID)
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if maxAttempts <= 0 {
		maxAttempts = DefaultResumeMaxAttempts
	}
	if attemptTimeout <= 0 {
		attemptTimeout = DefaultResumeAttemptTimeout
	}
	if initialBackoff <= 0 {
		initialBackoff = DefaultResumeInitialBackoff
	}

	m.mu.Lock()
	handle, ok := m.activeJobs[jobID]
	if !ok || m.terminalHandoff[jobID] {
		m.mu.Unlock()
		return nil, ErrJobNotActive
	}
	if m.resumeInFlight == nil {
		m.resumeInFlight = make(map[int64]bool)
	}
	if m.resumeInFlight[jobID] {
		m.mu.Unlock()
		return nil, ErrResumeInFlight
	}
	m.resumeInFlight[jobID] = true
	m.mu.Unlock()
	defer func() {
		m.mu.Lock()
		delete(m.resumeInFlight, jobID)
		m.mu.Unlock()
	}()

	backoff := initialBackoff
	var lastErr error
	for attempt := 1; attempt <= maxAttempts; attempt++ {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		// R4-C admission gate: activeJobs membership, terminalHandoff, abort
		// state, epoch snapshot and stable request_id allocation all happen in
		// ONE m.mu critical section. If runJob entered terminal handoff first,
		// we exit without allocating or publishing; if we got m.mu first, our
		// R_active is guaranteed visible to runJob's handoff snapshot.
		m.mu.Lock()
		curHandle, active := m.activeJobs[jobID]
		if !active || curHandle == nil || curHandle != handle ||
			m.terminalHandoff[jobID] || handle.snapshotAbort() != nil {
			m.mu.Unlock()
			return nil, ErrJobNotActive
		}
		sentEpoch := handle.currentEpoch()
		requestID := m.stableResumeRequestIDLocked(jobID, sentEpoch)
		m.mu.Unlock()
		attemptCtx, cancelAttempt := context.WithTimeout(ctx, attemptTimeout)
		resp, err := m.requestResumeAtEpoch(attemptCtx, handle, jobID, requestID, uint32(attempt), sentEpoch, false)
		cancelAttempt()
		if err == nil && resp != nil {
			if resp.GetGranted() {
				return resp, nil
			}
			// Rejection binding (R1): only reject the same epoch that sent the
			// request. If the job advanced meanwhile (e.g. a late granted=true
			// arrived), ignore this old-epoch rejection as a successful recovery.
			if cur := handle.currentEpoch(); cur > sentEpoch {
				return m.resumeAdvancedResponse(jobID, handle, requestID, cur), nil
			}
			applyResumeRejectedAbort(handle, resp.GetRejectReason())
			return resp, nil
		}
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if errors.Is(err, ErrJobNotActive) {
			return nil, ErrJobNotActive
		}
		// A late granted=true may have advanced the epoch while the attempt
		// timed out; treat that as a completed recovery without extra requests.
		if cur := handle.currentEpoch(); cur > sentEpoch {
			return m.resumeAdvancedResponse(jobID, handle, requestID, cur), nil
		}
		// Transient publish failure or attempt timeout: never disarm a healthy
		// running job; retry within the bounded budget.
		lastErr = err
		if attempt >= maxAttempts {
			break
		}
		if !waitResumeBackoff(ctx, backoff) {
			return nil, ctx.Err()
		}
		if cur := handle.currentEpoch(); cur > sentEpoch {
			return m.resumeAdvancedResponse(jobID, handle, requestID, cur), nil
		}
		backoff *= 2
	}
	if lastErr == nil {
		lastErr = errors.New("engine: resume handshake exhausted attempts")
	}
	m.reportErr(jobID, "resume_active_job", lastErr)
	return nil, lastErr
}

// ResumeActiveJobs fans out ResumeActiveJob across all currently active jobs
// with bounded parallelism and waits for the bounded rounds to finish (or ctx
// to cancel). Transient failures are logged by ResumeActiveJob and never
// disarm healthy jobs.
func (m *Manager) ResumeActiveJobs(
	ctx context.Context,
	maxAttempts int,
	attemptTimeout time.Duration,
	initialBackoff time.Duration,
) {
	if ctx == nil {
		ctx = context.Background()
	}
	ids := m.ActiveJobIDs()
	var wg sync.WaitGroup
	for _, id := range ids {
		if ctx.Err() != nil {
			break
		}
		wg.Add(1)
		go func(jobID int64) {
			defer wg.Done()
			_, _ = m.ResumeActiveJob(ctx, jobID, maxAttempts, attemptTimeout, initialBackoff)
		}(id)
	}
	wg.Wait()
}

// resumeAdvancedResponse synthesizes a granted response when the job already
// advanced to a newer epoch while a resume attempt was in flight/backoff.
func (m *Manager) resumeAdvancedResponse(jobID int64, handle *activeJobHandle, requestID string, epoch uint64) *agentv2.JobResumeResponse {
	return &agentv2.JobResumeResponse{
		RequestId:             requestID,
		JobId:                 jobID,
		Granted:               true,
		GrantedExecutionEpoch: epoch,
		LeaseFencingToken:     handle.leaseFencingToken,
		RespondedAtUnixMs:     m.cfg.Clock().UnixMilli(),
	}
}

func generateStableResumeRequestID(jobID int64, epoch uint64) string {
	var nonce [8]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return fmt.Sprintf("res-%d-e%d-%x", jobID, epoch, uint64(time.Now().UnixNano()))
	}
	return fmt.Sprintf("res-%d-e%d-%x", jobID, epoch, nonce[:])
}

func generateResumePubNonce() string {
	var nonce [4]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return fmt.Sprintf("%x", uint32(time.Now().UnixNano()))
	}
	return fmt.Sprintf("%x", nonce[:])
}

func waitResumeBackoff(ctx context.Context, backoff time.Duration) bool {
	if backoff <= 0 {
		return ctx.Err() == nil
	}
	timer := time.NewTimer(backoff)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}

type partitionedSteps struct {
	flash       []*agentv2.StageStepSpec
	preTest     []*agentv2.StageStepSpec
	launch      []*agentv2.StageStepSpec
	monitor4A   []*agentv2.StageStepSpec
	collector4B []*agentv2.StageStepSpec
	custom4C    []*agentv2.StageStepSpec
	disarm5A    []*agentv2.StageStepSpec
	collect5B   []*agentv2.StageStepSpec
	cleanup5C   []*agentv2.StageStepSpec
}

func partitionSteps(steps []*agentv2.StageStepSpec) partitionedSteps {
	var p partitionedSteps
	for _, st := range steps {
		if st == nil {
			continue
		}
		switch st.GetStage() {
		case agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH:
			p.flash = append(p.flash, st)
		case agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST:
			p.preTest = append(p.preTest, st)
		case agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH:
			p.launch = append(p.launch, st)
		case agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR:
			p.monitor4A = append(p.monitor4A, st)
		case agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL:
			p.collector4B = append(p.collector4B, st)
		case agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM:
			p.custom4C = append(p.custom4C, st)
		case agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM:
			p.disarm5A = append(p.disarm5A, st)
		case agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5B_COLLECT:
			p.collect5B = append(p.collect5B, st)
		case agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5C_CLEANUP:
			p.cleanup5C = append(p.cleanup5C, st)
		default:
			// Unspecified stage defaults conservatively to PRE_TEST.
			p.preTest = append(p.preTest, st)
		}
	}
	return p
}

func (m *Manager) runJob(
	cmd *agentv2.StageDispatchCommand,
	handle *activeJobHandle,
	mainCtx context.Context,
	flashCtx context.Context,
	disarmCtx context.Context,
	collectCtx context.Context,
) {
	info := JobInfo{
		PlanRunID:         cmd.GetPlanRunId(),
		RootPlanRunID:     cmd.GetRootPlanRunId(),
		JobID:             cmd.GetJobId(),
		HostID:            m.cfg.HostID,
		DeviceSerial:      strings.TrimSpace(cmd.GetDeviceSerial()),
		ExecutionEpoch:    cmd.GetExecutionEpoch(),
		LeaseFencingToken: cmd.GetLeaseFencingToken(),
		SpecialtyKey:      strings.TrimSpace(cmd.GetSpecialtyKey()),
	}

	parts := partitionSteps(cmd.GetSteps())
	var custom4CJob *custom4CJobState
	if len(parts.custom4C) > 0 {
		custom4CJob = newCustom4CJobState(parts.custom4C)
	}

	// Lease keepalive is deliberately bound to its own context (never mainCtx):
	// a force=false graceful abort cancels mainCtx while flashCtx/disarmCtx/
	// collectCtx are still executing, and the control-plane lease must keep
	// being renewed until the terminal report is durably enqueued. It only
	// writes the job_progress KV snapshot (never STP_EVENTS).
	keepaliveCtx, keepaliveCancel := context.WithCancel(context.Background())
	var (
		keepaliveWG   sync.WaitGroup
		keepaliveOnce sync.Once
	)
	stopKeepalive := func() {
		keepaliveOnce.Do(func() {
			keepaliveCancel()
			keepaliveWG.Wait()
		})
	}
	defer func() {
		m.clearLatestProgress(info.JobID)
	}()
	defer stopKeepalive()
	keepaliveWG.Add(1)
	go func() {
		defer keepaliveWG.Done()
		m.runLeaseKeepalive(keepaliveCtx, info, handle)
	}()

	footprints := make(map[string]bool)
	disarmResults := make(map[string]*agentv2.FamilyDisarmResult)

	var (
		mainFailedReason     string
		mainTimedOut         bool
		flashSucceeded       bool
		hasLaunchReceipt     bool
		launchMetrics        = map[string]any{}
		collector            LogCollector
		collectorFrozen      bool
		baselineFreezeFailed bool
		trackedSeq           atomic.Uint64
		trackedOccCount      atomic.Uint64
		logPublishFailed     atomic.Bool
		custom4CErrors       atomic.Uint64
		custom4CTicks        atomic.Uint64
	)

	emitCollectorHealth := func(rep *agentv2.CollectorHealthReport) {
		if rep == nil {
			return
		}
		cp := proto.Clone(rep).(*agentv2.CollectorHealthReport)
		cp.JobId = info.JobID
		cp.HostId = info.HostID
		cp.DeviceSerial = info.DeviceSerial
		cp.ExecutionEpoch = handle.currentEpoch()
		cp.LeaseFencingToken = info.LeaseFencingToken
		m.publishCollectorHealth(cp)
	}
	emitCollectorOcc := func(occ *agentv2.LogOccurrenceSummary) {
		if occ == nil {
			return
		}
		cp := proto.Clone(occ).(*agentv2.LogOccurrenceSummary)
		cp.PlanRunId = info.PlanRunID
		cp.RootPlanRunId = info.RootPlanRunID
		cp.JobId = info.JobID
		cp.HostId = info.HostID
		cp.DeviceSerial = info.DeviceSerial
		cp.ExecutionEpoch = handle.currentEpoch()
		cp.LeaseFencingToken = info.LeaseFencingToken
		if cp.StreamSeq == 0 {
			cp.StreamSeq = trackedSeq.Add(1)
		} else {
			atomicMaxUint64(&trackedSeq, cp.StreamSeq)
		}
		// N6: derive canonical EventId from the live fenced ExecutionEpoch whenever
		// the collector leaves EventId unset (handles JobResumeResponse e1 -> e2 cleanly).
		if cp.EventId == "" {
			cp.EventId = fmt.Sprintf("job-%d-e%d-seq-%d", info.JobID, cp.ExecutionEpoch, cp.StreamSeq)
		}
		trackedOccCount.Add(1)
		if err := m.publishLogOccurrence(cp); err != nil {
			logPublishFailed.Store(true)
		}
	}

	// ── STAGE 1: FLASH (ADR-0073 D2 — skips software init_return_check, uses K-Lane) ──
	if len(parts.flash) > 0 {
		// Write the first valid stage snapshot BEFORE entering the K-Lane queue:
		// a job can wait behind another flash job for longer than the lease TTL,
		// and the V2LeaseRenewer requires fresh fenced KV progress to renew it.
		// Never publish WORKFLOW_STAGE_UNSPECIFIED.
		initialStepID := "stage-1-flash"
		if sid := strings.TrimSpace(parts.flash[0].GetStepId()); sid != "" {
			initialStepID = sid
		}
		m.writeProgressSnapshotKVOnly(
			keepaliveCtx, info, handle,
			agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH,
			initialStepID,
			agentv2.StageExecutionOutcome_STAGE_OUTCOME_RUNNING,
			nil, "waiting for flash K-Lane", "",
		)
		// K-Lane queueing uses mainCtx: any abort (force=false or force=true) or
		// shutdown cancels a waiting Acquire immediately (ADR-0065 queue isolation).
		if err := m.flashLanes.Acquire(mainCtx); err != nil {
			mainFailedReason = "flash_lane_acquire_aborted:" + err.Error()
		} else {
			flashOK := true
			enteredCritical := false
			flashCancelled := false
			for _, st := range parts.flash {
				if strings.EqualFold(NormalizeActionName(st.GetActionName()), "init_return_check") {
					// ADR-0073 D2.2: skip software init_return_check in Stage 1 FLASH (#4004/#4368).
					m.emitProgress(info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH, st.GetStepId(), agentv2.StageExecutionOutcome_STAGE_OUTCOME_SKIPPED, nil, "skipped software init_return_check in Stage 1 FLASH (ADR-0073 D2.2)", "")
					continue
				}
				if !enteredCritical {
					// A graceful abort or shutdown that landed before any critical
					// section step started cancels immediately without touching hardware.
					if ctxErr := mainCtx.Err(); ctxErr != nil {
						flashOK = false
						mainFailedReason = fmt.Sprintf("flash_aborted_before_critical_section:%s:%v", st.GetStepId(), ctxErr)
						break
					}
				} else if ctxErr := flashCtx.Err(); ctxErr != nil {
					// Only force=true abort or shutdown grace expiry cancels flashCtx.
					flashOK = false
					flashCancelled = true
					mainFailedReason = fmt.Sprintf("flash_step_error:%s:%v", st.GetStepId(), ctxErr)
					break
				}
				enteredCritical = true
				// Record the flash_integrity footprint only when hardware is actually
				// about to be touched; an abort before this point leaves zero debt.
				footprints[FamilyFlashIntegrity] = true
				// Once the flash critical section is entered, execution runs on
				// flashCtx so force=false abort waits for completion (ADR-0065 D2/D3).
				res, err := m.runTrackedStep(flashCtx, info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH, st)
				if err != nil || res.ExitCode != 0 {
					flashOK = false
					if flashCtx.Err() != nil || errors.Is(err, context.Canceled) || res.KilledByCancel {
						flashCancelled = true
					}
					if err != nil {
						mainFailedReason = fmt.Sprintf("flash_step_error:%s:%v", st.GetStepId(), err)
					} else {
						mainFailedReason = fmt.Sprintf("flash_step_failed:%s:exit=%d", st.GetStepId(), res.ExitCode)
					}
					break
				}
			}
			m.flashLanes.Release()
			flashSucceeded = flashOK
			if enteredCritical {
				if flashSucceeded {
					disarmResults[FamilyFlashIntegrity] = &agentv2.FamilyDisarmResult{
						ObligationFamily: FamilyFlashIntegrity,
						Result:           agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED,
						ProbeEvidence:    "flash_stage_succeeded",
						VerifiedAtUnixMs: m.cfg.Clock().UnixMilli(),
					}
				} else {
					// INCOMPLETE is reserved for a flash critical section that was
					// actually cancelled (force abort / shutdown grace expiry); a
					// natural non-zero exit remains FAILED even after force=false abort.
					status := agentv2.DisarmResultStatus_DISARM_RESULT_FAILED
					if flashCancelled {
						status = agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE
					}
					disarmResults[FamilyFlashIntegrity] = &agentv2.FamilyDisarmResult{
						ObligationFamily: FamilyFlashIntegrity,
						Result:           status,
						ProbeEvidence:    mainFailedReason,
						VerifiedAtUnixMs: m.cfg.Clock().UnixMilli(),
					}
				}
			}
		}
	}

	// ── STAGE 2: PRE_TEST ────────────────────────────────────────────────────────────
	if mainFailedReason == "" && mainCtx.Err() == nil && len(parts.preTest) > 0 {
		for _, st := range parts.preTest {
			params := parseStepParams(st.GetParamsJson())
			if fam := FootprintFamilyForStep(agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, st.GetActionName(), params); fam != "" {
				footprints[fam] = true
			}
			res, err := m.runTrackedStep(mainCtx, info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, st)
			if err != nil || res.ExitCode != 0 {
				if err != nil {
					mainFailedReason = fmt.Sprintf("pre_test_error:%s:%v", st.GetStepId(), err)
				} else {
					mainFailedReason = fmt.Sprintf("pre_test_failed:%s:exit=%d", st.GetStepId(), res.ExitCode)
				}
				break
			}
		}
	}

	// ── 4B BASELINE FREEZE BARRIER (strictly AFTER Stage 2 & BEFORE Stage 3!) ───────
	entersActiveTest := len(parts.launch) > 0 ||
		len(parts.monitor4A) > 0 ||
		len(parts.collector4B) > 0 ||
		len(parts.custom4C) > 0 ||
		cmd.GetEffectiveDurationSeconds() > 0

	if mainFailedReason == "" && mainCtx.Err() == nil && entersActiveTest {
		collector = m.collectorFactory(info)
		if collector != nil {
			if aware, ok := collector.(CollectorEmitterAware); ok {
				aware.SetEmitters(emitCollectorHealth, emitCollectorOcc)
			}
			frozenAt, err := collector.FreezeBaseline(mainCtx, info)
			if err != nil {
				baselineFreezeFailed = true
				m.reportErr(info.JobID, "collector_freeze_baseline", err)
				m.publishCollectorHealth(&agentv2.CollectorHealthReport{
					JobId:             info.JobID,
					HostId:            info.HostID,
					DeviceSerial:      info.DeviceSerial,
					Status:            HealthStatusFromError(err),
					Detail:            "freeze_baseline_error:" + err.Error(),
					ExecutionEpoch:    handle.currentEpoch(),
					LeaseFencingToken: info.LeaseFencingToken,
					StreamSeq:         0,
				})
			} else {
				collectorFrozen = true
				launchMetrics["baseline_frozen_at_unix_ms"] = frozenAt
			}
		}
	}

	// ── STAGE 3: TEST_LAUNCH + LaunchReceipt (ADR-0073 D3 duration anchor!) ─────────
	if mainFailedReason == "" && mainCtx.Err() == nil && len(parts.launch) > 0 {
		if specFam := SpecialtyObligationFamily(info.SpecialtyKey); specFam != "" {
			footprints[specFam] = true
		}
		var mergedLaunch StepResult
		for _, st := range parts.launch {
			params := parseStepParams(st.GetParamsJson())
			if fam := FootprintFamilyForStep(agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, st.GetActionName(), params); fam != "" {
				footprints[fam] = true
			}
			res, err := m.runTrackedStep(mainCtx, info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, st)
			if err != nil || res.ExitCode != 0 {
				if err != nil {
					mainFailedReason = fmt.Sprintf("launch_error:%s:%v", st.GetStepId(), err)
				} else {
					mainFailedReason = fmt.Sprintf("launch_failed:%s:exit=%d", st.GetStepId(), res.ExitCode)
				}
				break
			}
			if res.ActivePID > 0 {
				mergedLaunch.ActivePID = res.ActivePID
			}
			if strings.TrimSpace(res.ProcessProbeEvidence) != "" {
				mergedLaunch.ProcessProbeEvidence = res.ProcessProbeEvidence
			}
			if strings.TrimSpace(res.SegmentID) != "" {
				mergedLaunch.SegmentID = res.SegmentID
			}
			if res.LaunchVerified {
				mergedLaunch.LaunchVerified = true
			}
		}
		if mainFailedReason == "" && mainCtx.Err() == nil {
			launchedAt := m.cfg.Clock().UnixMilli()
			receipt := &agentv2.LaunchReceipt{
				JobId:                info.JobID,
				DeviceSerial:         info.DeviceSerial,
				ExecutionEpoch:       handle.currentEpoch(),
				LeaseFencingToken:    info.LeaseFencingToken,
				SpecialtyKey:         info.SpecialtyKey,
				ActivePid:            mergedLaunch.ActivePID,
				ProcessProbeEvidence: mergedLaunch.ProcessProbeEvidence,
				SegmentId:            mergedLaunch.SegmentID,
				LaunchedAtUnixMs:     launchedAt,
				Verified:             mergedLaunch.LaunchVerified,
			}
			m.publishLaunchReceipt(receipt)
			hasLaunchReceipt = true
			launchMetrics["launched_at_unix_ms"] = launchedAt
		}
	}

	// ── STAGE 4: ORTHOGONAL PARALLEL LOOPS (4A Monitor / 4B Log Funnel / 4C Custom) ─
	hasStage4Work := cmd.GetEffectiveDurationSeconds() > 0 ||
		len(parts.monitor4A) > 0 ||
		len(parts.collector4B) > 0 ||
		len(parts.custom4C) > 0

	if mainFailedReason == "" && mainCtx.Err() == nil && hasStage4Work {
		duration := time.Duration(cmd.GetEffectiveDurationSeconds()) * time.Second
		var (
			loopCtx    context.Context
			cancelLoop context.CancelFunc
		)
		if duration > 0 {
			// Effective test duration countdown starts ONLY HERE after Stage 3 LaunchReceipt!
			loopCtx, cancelLoop = context.WithTimeout(mainCtx, duration)
		} else {
			loopCtx, cancelLoop = context.WithCancel(mainCtx)
		}

		var (
			loopFailMu  sync.Mutex
			loopFailMsg string
			setLoopFail = func(reason string) {
				loopFailMu.Lock()
				if loopFailMsg == "" {
					loopFailMsg = reason
				}
				loopFailMu.Unlock()
				cancelLoop()
			}
			loopWG sync.WaitGroup
		)

		offlineExpected := IsOfflineExpected(info.SpecialtyKey, cmd.GetSteps())
		enforceBootGate := m.cfg.RequireBootCompleted4A && !offlineExpected && !hasBootCompletedStep(parts.monitor4A)
		if duration > 0 && len(parts.monitor4A) == 0 && !enforceBootGate {
			// Pure-wait Stage 4 with only isolated loops (e.g. 4C-only ops/flash
			// declarative jobs): seed one fenced LOOP_4A_MONITOR snapshot into
			// latestProgress + KV job.<id> so runLeaseKeepalive keeps renewing the
			// lease via V2LeaseRenewer. Uses writeProgressSnapshotKVOnly (KV only,
			// zero STP_EVENTS envelopes). 4C ticks themselves never write it.
			m.writeProgressSnapshotKVOnly(
				keepaliveCtx, info, handle,
				agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR,
				"stage-4-loop",
				agentv2.StageExecutionOutcome_STAGE_OUTCOME_RUNNING,
				nil, "stage 4 loop active", "",
			)
		}

		// Track 4B: isolated real-time log funnel collector goroutine.
		if collector != nil && collectorFrozen {
			loopWG.Add(1)
			go func() {
				defer loopWG.Done()
				if err := collector.Run(loopCtx, info, emitCollectorHealth, emitCollectorOcc); err != nil && loopCtx.Err() == nil {
					m.reportErr(info.JobID, "loop_4b_collector", err)
					emitCollectorHealth(&agentv2.CollectorHealthReport{
						Status: HealthStatusFromError(err),
						Detail: err.Error(),
					})
				}
			}()
		}

		// Optional explicit 4B script steps run isolated from 4A failure_streak.
		for _, st := range parts.collector4B {
			step := st
			loopWG.Add(1)
			go func() {
				defer loopWG.Done()
				m.runIsolatedPeriodicStep(loopCtx, info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL, step, m.cfg.DefaultCustomInterval, nil, nil)
			}()
		}

		// Track 4C: each custom script loop runs in its own isolated non-fatal goroutine
		// with per-job 4C lock -> host Custom4C K-Lane lock order and job4c KV summaries.
		// ADR-0073 D4.1: 4C failures NEVER touch 4A failure_streak or kill the main job.
		for _, st := range parts.custom4C {
			step := st
			loopWG.Add(1)
			go func() {
				defer loopWG.Done()
				m.runCustom4CStepLoop(loopCtx, info, handle, custom4CJob, step, m.cfg.DefaultCustomInterval, &custom4CTicks, &custom4CErrors)
			}()
		}

		// Track 4A: process monitor + sys.boot_completed=1 gate with private failure_streak.
		loopWG.Add(1)
		go func() {
			defer loopWG.Done()
			m.runMonitor4ALoop(loopCtx, info, handle, parts.monitor4A, duration > 0, offlineExpected, setLoopFail)
			if duration == 0 {
				// One-shot monitor without duration: stop 4B/4C after single monitor cycle.
				cancelLoop()
			}
		}()

		loopWG.Wait()
		cancelLoop()

		loopFailMu.Lock()
		if loopFailMsg != "" {
			mainFailedReason = loopFailMsg
		} else if duration > 0 && mainCtx.Err() == nil && errors.Is(loopCtx.Err(), context.DeadlineExceeded) {
			mainTimedOut = true
		}
		loopFailMu.Unlock()
	}

	// ── SETTLE AUTHORITATIVE TERMINAL STATUS BEFORE STAGE 5 (ADR-0048!) ────────────
	// Stage 5A/5B/5C outcomes write ONLY to teardown_status & disarm_results;
	// they MUST NEVER alter terminalStatus.
	var (
		terminalStatus    agentv2.JobTerminalStatus
		terminationReason string
	)
	abortBefore5 := handle.snapshotAbort()
	switch {
	case abortBefore5 != nil:
		terminalStatus = agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED
		if r := strings.TrimSpace(abortBefore5.reason); r != "" {
			terminationReason = "abort:" + r
		} else {
			terminationReason = "abort"
		}
	case m.shuttingDown.Load() || m.mainRootCtx.Err() != nil:
		terminalStatus = agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED
		terminationReason = "agent_shutdown"
	case mainFailedReason != "":
		terminalStatus = agentv2.JobTerminalStatus_JOB_TERMINAL_FAILED
		terminationReason = mainFailedReason
	case mainTimedOut:
		terminalStatus = agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED
		terminationReason = "timeout"
	default:
		terminalStatus = agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED
		terminationReason = "completed"
	}

	// ── STAGE 5A: DEVICE DISARM (ADR-0073 D5.1 / D5.3 Tiered Force + 6-Value) ──────
	disarmDegraded := false
	skippedByOperator := false

	abortNow := handle.markEnter5A()
	if abortNow != nil && abortNow.force && abortNow.skipDisarm {
		// Tier 2 Hard Skip: skip 5A entirely, mark all unresolved footprints NOT_EXECUTED + skipped_by_operator=true.
		skippedByOperator = true
		for fam := range footprints {
			if _, exists := disarmResults[fam]; exists {
				continue
			}
			disarmResults[fam] = &agentv2.FamilyDisarmResult{
				ObligationFamily:  fam,
				Result:            agentv2.DisarmResultStatus_DISARM_RESULT_NOT_EXECUTED,
				ProbeEvidence:     "skipped_by_operator",
				SkippedByOperator: true,
				VerifiedAtUnixMs:  m.cfg.Clock().UnixMilli(),
			}
		}
		m.emitProgress(info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, "stage-5a", agentv2.StageExecutionOutcome_STAGE_OUTCOME_SKIPPED, mapToSortedDisarmSlice(disarmResults), "5A skipped by operator (force+skip_disarm)", "")
	} else {
		// Tier 0 (normal / graceful abort) or Tier 1 (default force=true, skip_disarm=false,
		// or daemon graceful Shutdown: bounded <=30s while keeping disarmCtx alive).
		stage5ACtx := disarmCtx
		var cancel5A context.CancelFunc
		isShutdownBounded := m.shuttingDown.Load() || m.mainRootCtx.Err() != nil
		isForceBounded := (abortNow != nil && abortNow.force) || isShutdownBounded
		if isForceBounded {
			var reqSec uint32
			if abortNow != nil {
				reqSec = abortNow.disarmTimeoutSeconds
			}
			limit := m.effectiveForceDisarmLimit(reqSec)
			stage5ACtx, cancel5A = context.WithTimeout(disarmCtx, limit)
		}

		for _, st := range parts.disarm5A {
			if stage5ACtx.Err() != nil {
				break
			}
			params := parseStepParams(st.GetParamsJson())
			fam := DisarmFamilyForStep(st.GetActionName(), params, info.SpecialtyKey)
			res, err := m.runTrackedStep(stage5ACtx, info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, st)
			status, evidence := ClassifyDisarmOutcome(res, err)
			if status != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
				disarmDegraded = true
			}
			if fam != "" {
				postStepAbort := handle.snapshotAbort()
				opSkipped := postStepAbort != nil && postStepAbort.force && postStepAbort.skipDisarm && status != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED
				dr := &agentv2.FamilyDisarmResult{
					ObligationFamily:    fam,
					Result:              status,
					ProbeEvidence:       evidence,
					DisarmActionName:    NormalizeActionName(st.GetActionName()),
					DisarmActionVersion: st.GetActionVersion(),
					SkippedByOperator:   opSkipped,
					VerifiedAtUnixMs:    m.cfg.Clock().UnixMilli(),
				}
				mergeFamilyDisarmResult(disarmResults, dr)
			}
		}

		// Sample stage5ACtx.Err() BEFORE cancel5A(): cancelling the derived
		// timeout context always sets context.Canceled, which must not be
		// mistaken for a real 5A timeout/cancellation (otherwise families with
		// no disarm step under force=true/Shutdown are mislabeled INCOMPLETE).
		stage5AErr := stage5ACtx.Err()
		if cancel5A != nil {
			cancel5A()
		}

		// Fill any remaining active footprint family that never achieved an explicit 5A outcome.
		post5AAbort := handle.snapshotAbort()
		escalatedSkip := post5AAbort != nil && post5AAbort.force && post5AAbort.skipDisarm
		for fam := range footprints {
			if _, exists := disarmResults[fam]; exists {
				continue
			}
			disarmDegraded = true
			if escalatedSkip {
				skippedByOperator = true
				disarmResults[fam] = &agentv2.FamilyDisarmResult{
					ObligationFamily:  fam,
					Result:            agentv2.DisarmResultStatus_DISARM_RESULT_NOT_EXECUTED,
					ProbeEvidence:     "skipped_by_operator",
					SkippedByOperator: true,
					VerifiedAtUnixMs:  m.cfg.Clock().UnixMilli(),
				}
			} else if stage5AErr != nil {
				evidence := "disarm_timeout_or_cancelled"
				if isForceBounded && errors.Is(stage5AErr, context.DeadlineExceeded) {
					evidence = "force_disarm_timeout"
				}
				disarmResults[fam] = &agentv2.FamilyDisarmResult{
					ObligationFamily: fam,
					Result:           agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE,
					ProbeEvidence:    evidence,
					VerifiedAtUnixMs: m.cfg.Clock().UnixMilli(),
				}
			} else {
				disarmResults[fam] = &agentv2.FamilyDisarmResult{
					ObligationFamily: fam,
					Result:           agentv2.DisarmResultStatus_DISARM_RESULT_NOT_EXECUTED,
					ProbeEvidence:    "no_disarm_step_configured",
					VerifiedAtUnixMs: m.cfg.Clock().UnixMilli(),
				}
			}
		}

		sorted5A := mapToSortedDisarmSlice(disarmResults)
		for _, dr := range sorted5A {
			if dr.GetResult() != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
				disarmDegraded = true
			}
		}
		if len(parts.disarm5A) > 0 || len(sorted5A) > 0 {
			outcome := agentv2.StageExecutionOutcome_STAGE_OUTCOME_SUCCEEDED
			if disarmDegraded {
				outcome = agentv2.StageExecutionOutcome_STAGE_OUTCOME_FAILED
			}
			m.emitProgress(info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, "stage-5a-summary", outcome, sorted5A, "5A disarm stage finished", "")
		}
	}

	// ── STAGE 5B: RESULT COLLECT (Best-Effort, Skipped on force=true / shutdown, ZERO Debt!) ──
	collectDegraded := baselineFreezeFailed
	finalSeq := trackedSeq.Load()
	finalOccCount := trackedOccCount.Load()
	logStreamComplete := !entersActiveTest // flash-only/pre-test-only jobs have no 4B log stream

	abortFor5B := handle.snapshotAbort()
	skip5B := (abortFor5B != nil && abortFor5B.force) || m.shuttingDown.Load() || m.mainRootCtx.Err() != nil
	if skip5B {
		// ADR-0073 D5.3: force=true and daemon shutdown skip 5B Result Collect.
		if entersActiveTest {
			logStreamComplete = false
		}
		m.emitProgress(info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5B_COLLECT, "stage-5b", agentv2.StageExecutionOutcome_STAGE_OUTCOME_SKIPPED, nil, "5B collect skipped due to force abort or shutdown", "")
	} else {
		for _, st := range parts.collect5B {
			if collectCtx.Err() != nil {
				collectDegraded = true
				break
			}
			res, err := m.runTrackedStep(collectCtx, info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5B_COLLECT, st)
			if err != nil || res.ExitCode != 0 {
				// ADR-0073 D5.1: 5B failures record evidence gap ONLY, NEVER create debt or alter terminalStatus.
				collectDegraded = true
			}
		}
		if collector != nil && collectorFrozen {
			wm, err := collector.FlushFinal(collectCtx, info)
			if curSeq := trackedSeq.Load(); curSeq > finalSeq {
				finalSeq = curSeq
			}
			if curOcc := trackedOccCount.Load(); curOcc > finalOccCount {
				finalOccCount = curOcc
			}
			if wm.FinalSeq > finalSeq {
				finalSeq = wm.FinalSeq
			}
			if wm.OccurrenceCount > finalOccCount {
				finalOccCount = wm.OccurrenceCount
			}
			if err != nil {
				collectDegraded = true
				logStreamComplete = false
				m.reportErr(info.JobID, "post_5b_collector_flush", err)
			} else {
				logStreamComplete = wm.Complete
			}
		}
		if logPublishFailed.Load() {
			// Fail-closed watermark: never claim log_stream_complete=true when any
			// LogOccurrenceSummary exhausted NATS JetStream publish retries.
			collectDegraded = true
			logStreamComplete = false
		}
		// 4C artifact drain runs strictly after loopWG.Wait() and only when !skip5B.
		// It is a pure bounded upload of already-on-disk files and NEVER mutates
		// collectDegraded, logStreamComplete, finalSeq, or any 5A footprint.
		if custom4CJob != nil {
			m.drainCustom4CArtifacts(collectCtx, info, handle, custom4CJob)
		}
	}

	// ── STAGE 5C: AGENT CLEANUP (Bounded, Local Resource Drain) ────────────────────
	cleanupDegraded := false
	if len(parts.cleanup5C) > 0 {
		// Bound 5C to the shutdown-aware root so SIGTERM cancels cleanup promptly
		// and the terminal report still reaches the durable outbox within ShutdownGrace.
		cleanupCtx, cancelCleanup := context.WithTimeout(m.mainRootCtx, DefaultCleanupStepTimeout*time.Duration(len(parts.cleanup5C)))
		for _, st := range parts.cleanup5C {
			if cleanupCtx.Err() != nil {
				cleanupDegraded = true
				break
			}
			res, err := m.runTrackedStep(cleanupCtx, info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5C_CLEANUP, st)
			if err != nil || res.ExitCode != 0 {
				cleanupDegraded = true
			}
		}
		cancelCleanup()
	}

	// ── AUTHORITATIVE TERMINAL COMPLETION VIA DURABLE DISK OUTBOX (ADR-0073 D5.2) ──
	teardownStatus := computeTeardownStatus(skippedByOperator, disarmDegraded, collectDegraded, cleanupDegraded)
	launchMetrics["custom_4c_ticks"] = custom4CTicks.Load()
	launchMetrics["custom_4c_errors"] = custom4CErrors.Load()
	if custom4CJob != nil {
		// Uncontended: all 4C loops exited at loopWG.Wait() and 5B drain returned.
		_ = custom4CJob.acquire(context.Background())
		if raw4C := m.marshalCustom4CStateLocked(info, handle.currentEpoch(), custom4CJob); len(raw4C) > 0 {
			launchMetrics["custom_4c"] = json.RawMessage(raw4C)
		}
		custom4CJob.release()
	}
	metricsBytes, _ := json.Marshal(launchMetrics)

	// R4-C terminal handoff admission gate: one m.mu critical section closes
	// new active-resume admission (terminalHandoff[jobID]=true), snapshots the
	// final epoch and captures any already-allocated R_active. This guarantees
	// either ResumeActiveJob wins m.mu first (its R_active is observed here and
	// handed off) or runJob wins first (ResumeActiveJob exits without allocating
	// or publishing a stray R_active during the durable enqueue window).
	m.mu.Lock()
	if m.terminalHandoff == nil {
		m.terminalHandoff = make(map[int64]bool)
	}
	m.terminalHandoff[info.JobID] = true
	finalEpoch := handle.currentEpoch()
	activeResumeRequestID := m.activeResumeRequestIDLocked(info.JobID, finalEpoch)
	m.mu.Unlock()

	sortedDisarms := mapToSortedDisarmSlice(disarmResults)
	completionID := fmt.Sprintf("comp-%d-e%d-l%d", info.JobID, finalEpoch, info.LeaseFencingToken)

	report := &agentv2.JobCompletionReport{
		CompletionId:       completionID,
		PlanRunId:          info.PlanRunID,
		RootPlanRunId:      info.RootPlanRunID,
		JobId:              info.JobID,
		HostId:             info.HostID,
		DeviceSerial:       info.DeviceSerial,
		ExecutionEpoch:     finalEpoch,
		LeaseFencingToken:  info.LeaseFencingToken,
		TerminalStatus:     terminalStatus,
		TerminationReason:  terminationReason,
		TeardownStatus:     teardownStatus,
		DisarmResults:      sortedDisarms,
		LogStreamFinalSeq:  finalSeq,
		LogOccurrenceCount: finalOccCount,
		LogStreamComplete:  logStreamComplete,
		HasLaunchReceipt:   hasLaunchReceipt,
		MetricsJson:        string(metricsBytes),
		CompletedAtUnixMs:  m.cfg.Clock().UnixMilli(),
	}

	// Stop keepalive before the durable terminal enqueue: no KV writes may
	// continue after the terminal report is handed to the outbox.
	stopKeepalive()

	handoffPrepared := false
	if activeResumeRequestID != "" && m.cfg.OnPrepareTerminalResumeHandoff != nil {
		m.cfg.OnPrepareTerminalResumeHandoff(report, activeResumeRequestID)
		handoffPrepared = true
	}

	// Retry the durable terminal enqueue with bounded attempts/backoff and
	// shutdown-aware waits. Exhaustion is surfaced via OnError so a full disk
	// never silently drops the terminal state or blocks Shutdown().
	enqErr := m.enqueueTerminalReportWithRetry(info.JobID, report)
	if enqErr != nil && handoffPrepared && m.cfg.OnCancelTerminalResumeHandoff != nil {
		m.cfg.OnCancelTerminalResumeHandoff(report.GetCompletionId())
	}

	// Release active in-memory registration ONLY AFTER the durable outbox write
	// has been attempted to completion (persisted, or bounded retries exhausted
	// with an explicit outbox_enqueue_exhausted error signal). Retaining the
	// registration on failure would keep the device serial wedged forever with
	// no recovery path after disk-full retries are exhausted.
	m.mu.Lock()
	// Re-check the epoch under m.mu (which also guards HandleResumeResponse's
	// epoch advancement) to detect a late granted=true that landed during the
	// durable enqueue, then release the active registration and ALL per-job
	// handoff ledger state (no map leaks on success or enqueue exhaustion).
	latestEpoch := handle.currentEpoch()
	m.recordHighWaterLocked(info.JobID, latestEpoch)
	delete(m.activeJobs, info.JobID)
	if m.bySerial[info.DeviceSerial] == info.JobID {
		delete(m.bySerial, info.DeviceSerial)
	}
	delete(m.terminalHandoff, info.JobID)
	delete(m.resumeRequests, info.JobID)
	m.mu.Unlock()

	if enqErr == nil && m.cfg.OnFinalizeTerminalResumeHandoff != nil {
		// Lock-free finalize: promote a just-persisted e1 report if the epoch
		// advanced during enqueue, otherwise trigger the inherited R_active
		// handshake so the outbox coordinator replays via Unit 2 Branch A/A2.
		m.cfg.OnFinalizeTerminalResumeHandoff(report, activeResumeRequestID, latestEpoch)
	}
}

// enqueueTerminalReportWithRetry persists the authoritative terminal completion
// report into the durable outbox with bounded, shutdown-aware retries. Every
// failed attempt is recorded via OnError; exhausting retries (or shutdown
// cancelling the backoff wait) emits a clear outbox_enqueue_exhausted signal
// wrapping ErrTerminalReportNotPersisted instead of silently losing the report.
func (m *Manager) enqueueTerminalReportWithRetry(jobID int64, report *agentv2.JobCompletionReport) error {
	backoff := terminalOutboxInitialBackoff
	var lastErr error
	for attempt := 1; attempt <= terminalOutboxMaxAttempts; attempt++ {
		if _, err := m.outbox.EnqueueAndNotify(report); err == nil {
			return nil
		} else {
			lastErr = err
		}
		m.reportErr(
			jobID,
			"outbox_enqueue",
			fmt.Errorf("attempt %d/%d: %w", attempt, terminalOutboxMaxAttempts, lastErr),
		)
		shutdownAborted := m.mainRootCtx.Err() != nil
		if attempt >= terminalOutboxMaxAttempts || shutdownAborted {
			exhaustedErr := fmt.Errorf(
				"%w: job=%d completion_id=%s attempts=%d shutdown=%t: %v",
				ErrTerminalReportNotPersisted, jobID, report.GetCompletionId(), attempt, shutdownAborted, lastErr,
			)
			m.reportErr(jobID, "outbox_enqueue_exhausted", exhaustedErr)
			return exhaustedErr
		}
		timer := time.NewTimer(backoff)
		select {
		case <-timer.C:
			backoff *= 2
		case <-m.mainRootCtx.Done():
			timer.Stop()
			exhaustedErr := fmt.Errorf(
				"%w: job=%d completion_id=%s attempts=%d shutdown=true: %v",
				ErrTerminalReportNotPersisted, jobID, report.GetCompletionId(), attempt, lastErr,
			)
			m.reportErr(jobID, "outbox_enqueue_exhausted", exhaustedErr)
			return exhaustedErr
		}
	}
	return lastErr
}

func (m *Manager) runMonitor4ALoop(
	ctx context.Context,
	info JobInfo,
	handle *activeJobHandle,
	steps []*agentv2.StageStepSpec,
	hasDuration bool,
	offlineExpected bool,
	onFatal func(reason string),
) {
	interval := m.cfg.DefaultMonitorInterval
	foundExplicit := false
	for _, st := range steps {
		if st.GetIntervalSeconds() > 0 {
			cand := time.Duration(st.GetIntervalSeconds()) * time.Second
			if !foundExplicit || cand < interval {
				interval = cand
				foundExplicit = true
			}
		}
	}
	if interval <= 0 {
		interval = DefaultMonitorInterval
	}

	enforceBootGate := m.cfg.RequireBootCompleted4A && !offlineExpected && !hasBootCompletedStep(steps)

	// Pure duration wait when no 4A steps and implicit boot gate is inactive.
	if len(steps) == 0 && !enforceBootGate {
		if hasDuration {
			<-ctx.Done()
		}
		return
	}

	budget := m.cfg.BootCompletedRestartBudget
	if budget <= 0 {
		budget = DefaultBootCompletedRestartBudget
	}
	// Online-expected jobs tolerate crash/reboot boot_completed unreadiness up
	// to the configurable restart budget (ADR-0072 default_abnormal_offline_seconds
	// = 1800s) instead of failing after 3×15s monitor ticks.
	bootRestartTolerant := !offlineExpected
	failureStreak4A := 0
	var (
		bootUnready      bool
		bootUnreadySince time.Time
	)
	recordBootFailure := func(detail string) bool {
		if bootRestartTolerant {
			now := m.cfg.Clock()
			if !bootUnready {
				bootUnready = true
				bootUnreadySince = now
			}
			if now.Sub(bootUnreadySince) >= budget {
				onFatal(fmt.Sprintf("%s (restart_budget_exceeded=%s)", detail, budget))
				return false
			}
			return true
		}
		failureStreak4A++
		if failureStreak4A >= m.cfg.MonitorFailureThreshold {
			onFatal(fmt.Sprintf("%s (streak=%d)", detail, failureStreak4A))
			return false
		}
		return true
	}
	recordBootSuccess := func() {
		bootUnready = false
		bootUnreadySince = time.Time{}
	}

	runOneCycle := func() bool {
		if ctx.Err() != nil {
			return false
		}
		cycleOK := true
		failDetail := ""

		// ADR-0073 D4.1 (#4222) + ADR-0072 D2.1: enforce sys.boot_completed=1 online
		// readiness baseline on non-offline-expected specialties.
		if enforceBootGate {
			bootStep := &agentv2.StageStepSpec{
				StepId:     "builtin-boot-completed-4a",
				Stage:      agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR,
				ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN,
				ActionName: "check_boot_completed",
			}
			res, err := m.runTrackedStep(ctx, info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, bootStep)
			if err != nil || res.ExitCode != 0 {
				if ctx.Err() != nil {
					return false
				}
				if !recordBootFailure("boot_completed_not_ready") {
					return false
				}
				return true
			}
			recordBootSuccess()
		}

		if cycleOK {
			for _, st := range steps {
				if ctx.Err() != nil {
					return false
				}
				res, err := m.runTrackedStep(ctx, info, handle, agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR, st)
				if err != nil || res.ExitCode != 0 {
					if ctx.Err() != nil {
						return false
					}
					if isBootCompletedStep(st) {
						if !recordBootFailure("boot_completed_not_ready") {
							return false
						}
						return true
					}
					cycleOK = false
					if err != nil {
						failDetail = fmt.Sprintf("monitor_4a_error:%s:%v", st.GetStepId(), err)
					} else {
						failDetail = fmt.Sprintf("monitor_4a_failed:%s:exit=%d", st.GetStepId(), res.ExitCode)
					}
					break
				}
				if isBootCompletedStep(st) {
					recordBootSuccess()
				}
			}
		}

		if cycleOK {
			failureStreak4A = 0
			return true
		}
		failureStreak4A++
		if failureStreak4A >= m.cfg.MonitorFailureThreshold {
			onFatal(fmt.Sprintf("%s (streak=%d)", failDetail, failureStreak4A))
			return false
		}
		return true
	}

	if !runOneCycle() || !hasDuration {
		return
	}

	tickFactory := m.newTicker
	if tickFactory == nil {
		tickFactory = func(d time.Duration) (<-chan time.Time, func()) {
			t := time.NewTicker(d)
			return t.C, t.Stop
		}
	}
	tickC, stopTicker := tickFactory(interval)
	defer stopTicker()
	for {
		select {
		case <-ctx.Done():
			return
		case <-tickC:
			if !runOneCycle() {
				return
			}
		}
	}
}

func (m *Manager) runIsolatedPeriodicStep(
	ctx context.Context,
	info JobInfo,
	handle *activeJobHandle,
	stage agentv2.WorkflowStage,
	step *agentv2.StageStepSpec,
	defaultInterval time.Duration,
	ticks *atomic.Uint64,
	errCount *atomic.Uint64,
) {
	baseInterval := time.Duration(step.GetIntervalSeconds()) * time.Second
	if baseInterval <= 0 {
		baseInterval = defaultInterval
	}
	maxBackoff := baseInterval * 4
	if maxBackoff < time.Second {
		maxBackoff = time.Second
	}

	curWait := baseInterval
	execTick := func() {
		if ctx.Err() != nil {
			return
		}
		if ticks != nil {
			ticks.Add(1)
		}
		res, err := m.runTrackedStep(ctx, info, handle, stage, step)
		if ctx.Err() != nil {
			return
		}
		if err != nil || res.ExitCode != 0 {
			if errCount != nil {
				errCount.Add(1)
			}
			curWait = minDur(curWait*2, maxBackoff)
		} else {
			curWait = baseInterval
		}
	}

	execTick()
	for {
		timer := time.NewTimer(curWait)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
			execTick()
		}
	}
}

func (m *Manager) runTrackedStep(
	ctx context.Context,
	info JobInfo,
	handle *activeJobHandle,
	stage agentv2.WorkflowStage,
	step *agentv2.StageStepSpec,
) (StepResult, error) {
	m.emitProgress(info, handle, stage, step.GetStepId(), agentv2.StageExecutionOutcome_STAGE_OUTCOME_RUNNING, nil, "step started", "")

	sctx := StepContext{
		JobInfo: info,
		Stage:   stage,
		Step:    step,
		Params:  parseStepParams(step.GetParamsJson()),
	}
	sctx.ExecutionEpoch = handle.currentEpoch()

	res, err := m.executor.Execute(ctx, sctx)

	outcome := agentv2.StageExecutionOutcome_STAGE_OUTCOME_SUCCEEDED
	msg := res.Message
	switch {
	case err != nil && errors.Is(err, context.DeadlineExceeded), res.TimedOut:
		outcome = agentv2.StageExecutionOutcome_STAGE_OUTCOME_TIMED_OUT
		if msg == "" && err != nil {
			msg = err.Error()
		}
	case err != nil && errors.Is(err, context.Canceled), res.KilledByCancel:
		outcome = agentv2.StageExecutionOutcome_STAGE_OUTCOME_ABORTED
		if msg == "" && err != nil {
			msg = err.Error()
		}
	case err != nil:
		outcome = agentv2.StageExecutionOutcome_STAGE_OUTCOME_FAILED
		if msg == "" {
			msg = err.Error()
		}
	case res.ExitCode != 0:
		outcome = agentv2.StageExecutionOutcome_STAGE_OUTCOME_FAILED
		if msg == "" {
			msg = fmt.Sprintf("exit_code=%d", res.ExitCode)
		}
	}

	m.emitProgress(info, handle, stage, step.GetStepId(), outcome, nil, msg, res.MetricsJSON)
	return res, err
}

const eventPublishTimeout = 5 * time.Second

// eventPublishContext returns the bounded context used for synchronous
// telemetry publishes. Binding to mainRootCtx means SIGTERM/Shutdown cancels
// in-flight NATS calls immediately, so emitProgress/publishCollectorHealth/
// publishLaunchReceipt cannot starve ShutdownGrace before the terminal report
// reaches outbox.EnqueueAndNotify (ADR-0073 D5.2).
func (m *Manager) eventPublishContext() (context.Context, context.CancelFunc) {
	return context.WithTimeout(m.mainRootCtx, eventPublishTimeout)
}

func (m *Manager) setLatestProgress(jobID int64, ev *agentv2.StageProgressEvent) {
	if ev == nil {
		return
	}
	cp := proto.Clone(ev).(*agentv2.StageProgressEvent)
	m.progressMu.Lock()
	if m.latestProgress != nil {
		m.latestProgress[jobID] = cp
	}
	m.progressMu.Unlock()
}

func (m *Manager) latestProgressSnapshot(jobID int64) *agentv2.StageProgressEvent {
	m.progressMu.RLock()
	ev := m.latestProgress[jobID]
	m.progressMu.RUnlock()
	if ev == nil {
		return nil
	}
	return proto.Clone(ev).(*agentv2.StageProgressEvent)
}

func (m *Manager) clearLatestProgress(jobID int64) {
	m.progressMu.Lock()
	delete(m.latestProgress, jobID)
	m.progressMu.Unlock()
}

// runLeaseKeepalive periodically refreshes the job_progress KV snapshot until
// keepaliveCtx is cancelled. It never publishes to STP_EVENTS.
func (m *Manager) runLeaseKeepalive(ctx context.Context, info JobInfo, handle *activeJobHandle) {
	interval := m.cfg.LeaseKeepaliveInterval
	if interval <= 0 {
		interval = DefaultLeaseKeepaliveInterval
	}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			m.publishLeaseKeepalive(ctx, info, handle)
		}
	}
}

// publishLeaseKeepalive re-writes the latest real StageProgressEvent to the
// job_progress KV bucket with a fresh EmittedAtUnixMs. Only PutJobProgress is
// called — PublishEventEnvelope / STP_EVENTS is intentionally untouched.
func (m *Manager) publishLeaseKeepalive(ctx context.Context, info JobInfo, handle *activeJobHandle) {
	m.putLatestProgressKV(ctx, info.JobID, info.DeviceSerial, info.LeaseFencingToken, handle)
}

// putLatestProgressKV is the shared KV-only snapshot writer for keepalive and
// explicit resume/reconnect refreshes. It never publishes to STP_EVENTS and
// skips UNSPECIFIED / isolated 4C snapshots.
func (m *Manager) putLatestProgressKV(ctx context.Context, jobID int64, deviceSerial string, leaseToken uint64, handle *activeJobHandle) {
	if handle == nil {
		return
	}
	snapshot := m.latestProgressSnapshot(jobID)
	if snapshot == nil {
		return
	}
	if snapshot.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_UNSPECIFIED ||
		snapshot.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
		return
	}
	ev := proto.Clone(snapshot).(*agentv2.StageProgressEvent)
	ev.JobId = jobID
	ev.DeviceSerial = deviceSerial
	ev.ExecutionEpoch = handle.currentEpoch()
	ev.LeaseFencingToken = leaseToken
	ev.EmittedAtUnixMs = m.cfg.Clock().UnixMilli()
	if ctx == nil {
		ctx = m.mainRootCtx
	}
	if ctx == nil {
		ctx = context.Background()
	}
	pubCtx, cancel := context.WithTimeout(ctx, eventPublishTimeout)
	defer cancel()
	if _, err := m.sink.PutJobProgress(pubCtx, ev); err != nil {
		m.reportErr(jobID, "put_job_progress", err)
	}
}

// writeProgressSnapshotKVOnly records the latest progress snapshot and writes
// only the job_progress KV entry (no STP_EVENTS envelope). Used for the first
// legal stage snapshot before a job may block in the Stage 1 K-Lane queue.
func (m *Manager) writeProgressSnapshotKVOnly(
	ctx context.Context,
	info JobInfo,
	handle *activeJobHandle,
	stage agentv2.WorkflowStage,
	stepID string,
	outcome agentv2.StageExecutionOutcome,
	disarm []*agentv2.FamilyDisarmResult,
	msg string,
	metricsJSON string,
) {
	if stage == agentv2.WorkflowStage_WORKFLOW_STAGE_UNSPECIFIED {
		return
	}
	nowMs := m.cfg.Clock().UnixMilli()
	ev := &agentv2.StageProgressEvent{
		JobId:             info.JobID,
		DeviceSerial:      info.DeviceSerial,
		ExecutionEpoch:    handle.currentEpoch(),
		LeaseFencingToken: info.LeaseFencingToken,
		Stage:             stage,
		StepId:            stepID,
		Outcome:           outcome,
		DisarmResults:     disarm,
		Message:           truncateText(msg, 512),
		MetricsJson:       metricsJSON,
		EmittedAtUnixMs:   nowMs,
	}
	m.setLatestProgress(info.JobID, ev)
	pubCtx, cancel := context.WithTimeout(ctx, eventPublishTimeout)
	defer cancel()
	if _, err := m.sink.PutJobProgress(pubCtx, ev); err != nil {
		m.reportErr(info.JobID, "put_job_progress", err)
	}
}

func (m *Manager) emitProgress(
	info JobInfo,
	handle *activeJobHandle,
	stage agentv2.WorkflowStage,
	stepID string,
	outcome agentv2.StageExecutionOutcome,
	disarm []*agentv2.FamilyDisarmResult,
	msg string,
	metricsJSON string,
) {
	nowMs := m.cfg.Clock().UnixMilli()
	ev := &agentv2.StageProgressEvent{
		JobId:             info.JobID,
		DeviceSerial:      info.DeviceSerial,
		ExecutionEpoch:    handle.currentEpoch(),
		LeaseFencingToken: info.LeaseFencingToken,
		Stage:             stage,
		StepId:            stepID,
		Outcome:           outcome,
		DisarmResults:     disarm,
		Message:           truncateText(msg, 512),
		MetricsJson:       metricsJSON,
		EmittedAtUnixMs:   nowMs,
	}
	// Stage 4C custom steps never write latestProgress or KV job.<id> (isolated
	// from main stage progress and lease keepalive snapshots). JetStream
	// STP_EVENTS progress audit envelopes are still emitted; Stage 4B is untouched.
	isCustom4C := stage == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM
	if !isCustom4C {
		m.setLatestProgress(info.JobID, ev)
	}
	pubCtx, cancel := m.eventPublishContext()
	defer cancel()

	if !isCustom4C {
		if _, err := m.sink.PutJobProgress(pubCtx, ev); err != nil {
			m.reportErr(info.JobID, "put_job_progress", err)
		}
	}
	env := &agentv2.Envelope{
		SchemaVersion:   2,
		TraceId:         fmt.Sprintf("prog:%d:%s:%d", info.JobID, stepID, nowMs),
		EmittedAtUnixMs: nowMs,
		Payload: &agentv2.Envelope_StageProgress{
			StageProgress: ev,
		},
	}
	if _, err := m.sink.PublishEventEnvelope(pubCtx, natsclient.JobEventSubject(info.JobID, "progress"), "", env); err != nil {
		m.reportErr(info.JobID, "publish_stage_progress", err)
	}
}

func (m *Manager) publishLaunchReceipt(receipt *agentv2.LaunchReceipt) {
	pubCtx, cancel := m.eventPublishContext()
	defer cancel()
	env := &agentv2.Envelope{
		SchemaVersion:   2,
		TraceId:         fmt.Sprintf("launch:%d:e%d", receipt.GetJobId(), receipt.GetExecutionEpoch()),
		EmittedAtUnixMs: receipt.GetLaunchedAtUnixMs(),
		Payload: &agentv2.Envelope_LaunchReceipt{
			LaunchReceipt: receipt,
		},
	}
	msgID := fmt.Sprintf("launch:%d:e%d", receipt.GetJobId(), receipt.GetExecutionEpoch())
	if _, err := m.sink.PublishEventEnvelope(pubCtx, natsclient.JobEventSubject(receipt.GetJobId(), "launch"), msgID, env); err != nil {
		m.reportErr(receipt.GetJobId(), "publish_launch_receipt", err)
	}
}

func (m *Manager) publishCollectorHealth(rep *agentv2.CollectorHealthReport) {
	pubCtx, cancel := m.eventPublishContext()
	defer cancel()
	env := &agentv2.Envelope{
		SchemaVersion:   2,
		TraceId:         fmt.Sprintf("chealth:%d:e%d", rep.GetJobId(), rep.GetExecutionEpoch()),
		EmittedAtUnixMs: m.cfg.Clock().UnixMilli(),
		Payload: &agentv2.Envelope_CollectorHealth{
			CollectorHealth: rep,
		},
	}
	if _, err := m.sink.PublishEventEnvelope(pubCtx, natsclient.JobEventSubject(rep.GetJobId(), "collector_health"), "", env); err != nil {
		m.reportErr(rep.GetJobId(), "publish_collector_health", err)
	}
}

func (m *Manager) publishLogOccurrence(occ *agentv2.LogOccurrenceSummary) error {
	env := &agentv2.Envelope{
		SchemaVersion:   2,
		TraceId:         fmt.Sprintf("logocc:%d:%d", occ.GetJobId(), occ.GetStreamSeq()),
		EmittedAtUnixMs: m.cfg.Clock().UnixMilli(),
		Payload: &agentv2.Envelope_LogOccurrenceSummary{
			LogOccurrenceSummary: occ,
		},
	}
	msgID := ""
	if occ.GetEventId() != "" {
		msgID = "occ:" + occ.GetEventId()
	}

	var lastErr error
	backoffs := [...]time.Duration{0, 50 * time.Millisecond, 150 * time.Millisecond}
	for attempt, wait := range backoffs {
		if wait > 0 {
			timer := time.NewTimer(wait)
			select {
			case <-timer.C:
			case <-m.mainRootCtx.Done():
				timer.Stop()
				if lastErr != nil {
					m.reportErr(occ.GetJobId(), "publish_log_occurrence", lastErr)
					return lastErr
				}
				return m.mainRootCtx.Err()
			}
		}
		pubCtx, cancel := m.eventPublishContext()
		_, err := m.sink.PublishEventEnvelope(pubCtx, natsclient.JobEventSubject(occ.GetJobId(), "log_occurrence"), msgID, env)
		cancel()
		if err == nil {
			return nil
		}
		lastErr = err
		if attempt == len(backoffs)-1 {
			m.reportErr(occ.GetJobId(), "publish_log_occurrence", lastErr)
		}
	}
	return lastErr
}

func (m *Manager) reportErr(jobID int64, stage string, err error) {
	if err != nil && m.cfg.OnError != nil {
		m.cfg.OnError(jobID, stage, err)
	}
}

func validateDispatch(cmd *agentv2.StageDispatchCommand, expectedHostID string) error {
	if cmd == nil {
		return fmt.Errorf("%w: nil command", ErrInvalidDispatch)
	}
	if cmd.GetJobId() <= 0 {
		return fmt.Errorf("%w: job_id must be > 0", ErrInvalidDispatch)
	}
	if strings.TrimSpace(cmd.GetDeviceSerial()) == "" {
		return fmt.Errorf("%w: device_serial is required", ErrInvalidDispatch)
	}
	if cmd.GetExecutionEpoch() == 0 {
		return fmt.Errorf("%w: execution_epoch must be > 0", ErrInvalidDispatch)
	}
	if cmd.GetLeaseFencingToken() == 0 {
		return fmt.Errorf("%w: lease_fencing_token must be > 0", ErrInvalidDispatch)
	}
	if len(cmd.GetSteps()) == 0 {
		return fmt.Errorf("%w: steps must not be empty", ErrInvalidDispatch)
	}
	if h := strings.TrimSpace(cmd.GetHostId()); h != "" && h != expectedHostID {
		return fmt.Errorf("%w: host_id %q does not match local host %q", ErrInvalidDispatch, h, expectedHostID)
	}
	return nil
}

func checkFencing(handle *activeJobHandle, serial string, epoch, leaseToken uint64) error {
	if s := strings.TrimSpace(serial); s != "" && s != handle.deviceSerial {
		return fmt.Errorf("%w: serial mismatch %q != %q", ErrStaleFencing, s, handle.deviceSerial)
	}
	if epoch == 0 || epoch < handle.currentEpoch() {
		return fmt.Errorf("%w: epoch %d < active %d", ErrStaleFencing, epoch, handle.currentEpoch())
	}
	if handle.leaseFencingToken == 0 || leaseToken == 0 || leaseToken != handle.leaseFencingToken {
		return fmt.Errorf("%w: lease token %d != active %d", ErrStaleFencing, leaseToken, handle.leaseFencingToken)
	}
	return nil
}

func (m *Manager) recordHighWaterLocked(jobID int64, epoch uint64) {
	if jobID <= 0 || epoch == 0 {
		return
	}
	if cur, ok := m.highWaterEpochs[jobID]; ok && cur >= epoch {
		return
	}
	if len(m.highWaterEpochs) >= 10000 {
		for id := range m.highWaterEpochs {
			if _, active := m.activeJobs[id]; !active {
				delete(m.highWaterEpochs, id)
				if len(m.highWaterEpochs) < 9000 {
					break
				}
			}
		}
	}
	m.highWaterEpochs[jobID] = epoch
}

func atomicMaxUint64(target *atomic.Uint64, val uint64) {
	for {
		cur := target.Load()
		if val <= cur {
			return
		}
		if target.CompareAndSwap(cur, val) {
			return
		}
	}
}

func mergeFamilyDisarmResult(dst map[string]*agentv2.FamilyDisarmResult, incoming *agentv2.FamilyDisarmResult) {
	if incoming == nil || incoming.GetObligationFamily() == "" {
		return
	}
	fam := incoming.GetObligationFamily()
	existing, ok := dst[fam]
	if !ok {
		dst[fam] = incoming
		return
	}
	// Confirmed readback from a later disarm step supersedes earlier non-confirmed status;
	// otherwise keep the stricter (higher severity) failure status.
	if incoming.GetResult() == agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
		dst[fam] = incoming
		return
	}
	if disarmSeverity(incoming.GetResult()) >= disarmSeverity(existing.GetResult()) {
		dst[fam] = incoming
	}
}

func disarmSeverity(s agentv2.DisarmResultStatus) int {
	switch s {
	case agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED:
		return 1
	case agentv2.DisarmResultStatus_DISARM_RESULT_EXECUTED_UNVERIFIED:
		return 2
	case agentv2.DisarmResultStatus_DISARM_RESULT_NOT_EXECUTED:
		return 3
	case agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE:
		return 4
	case agentv2.DisarmResultStatus_DISARM_RESULT_FAILED:
		return 5
	case agentv2.DisarmResultStatus_DISARM_RESULT_READBACK_FAILED:
		return 6
	default:
		return 7
	}
}

func mapToSortedDisarmSlice(m map[string]*agentv2.FamilyDisarmResult) []*agentv2.FamilyDisarmResult {
	if len(m) == 0 {
		return nil
	}
	out := make([]*agentv2.FamilyDisarmResult, 0, len(m))
	for _, dr := range m {
		out = append(out, proto.Clone(dr).(*agentv2.FamilyDisarmResult))
	}
	sort.Slice(out, func(i, j int) bool {
		return out[i].GetObligationFamily() < out[j].GetObligationFamily()
	})
	return out
}

func computeTeardownStatus(skipped, disarmDegraded, collectDegraded, cleanupDegraded bool) string {
	if skipped {
		return "skipped_by_operator"
	}
	switch {
	case !disarmDegraded && !collectDegraded && !cleanupDegraded:
		return "clean"
	case disarmDegraded && !collectDegraded && !cleanupDegraded:
		return "disarm_degraded"
	case !disarmDegraded && collectDegraded && !cleanupDegraded:
		return "collect_degraded"
	case !disarmDegraded && !collectDegraded && cleanupDegraded:
		return "cleanup_degraded"
	default:
		return "degraded"
	}
}

func isBootCompletedStep(st *agentv2.StageStepSpec) bool {
	return st != nil &&
		st.GetActionKind() == agentv2.ActionKind_ACTION_KIND_BUILTIN &&
		strings.EqualFold(NormalizeActionName(st.GetActionName()), "check_boot_completed")
}

func hasBootCompletedStep(steps []*agentv2.StageStepSpec) bool {
	for _, st := range steps {
		if isBootCompletedStep(st) {
			return true
		}
	}
	return false
}

func (m *Manager) effectiveForceDisarmLimit(requestedSec uint32) time.Duration {
	limit := m.cfg.DefaultForceDisarmLimit
	if requestedSec > 0 {
		req := time.Duration(requestedSec) * time.Second
		if req < limit || req <= m.cfg.MaxForceDisarmLimit {
			limit = req
		}
	}
	if limit > m.cfg.MaxForceDisarmLimit {
		limit = m.cfg.MaxForceDisarmLimit
	}
	return limit
}

func minDur(a, b time.Duration) time.Duration {
	if a < b {
		return a
	}
	return b
}
