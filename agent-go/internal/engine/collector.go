package engine

import (
	"context"
	"errors"
	"sync"
	"time"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

// JobInfo carries immutable identity and fencing metadata for a running job.
type JobInfo struct {
	PlanRunID         int64
	RootPlanRunID     int64
	JobID             int64
	HostID            string
	DeviceSerial      string
	ExecutionEpoch    uint64
	LeaseFencingToken uint64
	SpecialtyKey      string
}

// CollectorWatermark records the exact Stage 4B log stream completion boundary
// persisted into JobCompletionReport for Stage 6 convergence (ADR-0076 D3).
type CollectorWatermark struct {
	FinalSeq               uint64
	OccurrenceCount        uint64
	Complete               bool
	BaselineFrozenAtUnixMs int64
	LastHealth             agentv2.CollectorHealthStatus
}

// LogCollector encapsulates Stage 4B baseline freezing, live log-funnel polling,
// and Stage 5B final flush (ADR-0073 D4.1, ADR-0076).
//
// Slice 2 ships NoopCollector; Slice 3 plugs in native MTK AEE & UNISOC YLog
// real-time collectors through this exact interface.
type LogCollector interface {
	// FreezeBaseline MUST be invoked strictly AFTER Stage 2 (PRE_TEST) completes
	// and BEFORE Stage 3 (TEST_LAUNCH) fires so old pre-test dumps are never ingested.
	FreezeBaseline(ctx context.Context, info JobInfo) (baselineFrozenAtUnixMs int64, err error)

	// Run executes in the isolated Stage 4B goroutine until ctx cancels.
	Run(
		ctx context.Context,
		info JobInfo,
		emitHealth func(*agentv2.CollectorHealthReport),
		emitOccurrence func(*agentv2.LogOccurrenceSummary),
	) error

	// FlushFinal drains trailing logs during Stage 5B (skipped under force=true)
	// and returns the authoritative stream completion watermark.
	FlushFinal(ctx context.Context, info JobInfo) (CollectorWatermark, error)
}

// CollectorEmitterAware is optionally implemented by LogCollector implementations
// (such as V2-S3 native MTK/UNISOC collectors) that emit fenced health/occurrence
// events during FreezeBaseline and Stage 5B FlushFinal in addition to Stage 4B Run.
type CollectorEmitterAware interface {
	SetEmitters(
		emitHealth func(*agentv2.CollectorHealthReport),
		emitOccurrence func(*agentv2.LogOccurrenceSummary),
	)
}

// HealthStatusCarrier may be implemented by typed collector errors so engine.Manager
// preserves explicit PERMISSION_DENIED / STORAGE_FULL / TOOL_MISSING health states
// instead of downgrading FreezeBaseline failures to generic COLLECTOR_HEALTH_ERROR.
type HealthStatusCarrier interface {
	CollectorHealthStatus() agentv2.CollectorHealthStatus
}

// HealthStatusFromError extracts an explicit CollectorHealthStatus from err,
// defaulting to COLLECTOR_HEALTH_ERROR for untyped errors.
func HealthStatusFromError(err error) agentv2.CollectorHealthStatus {
	if err == nil {
		return agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK
	}
	var carrier HealthStatusCarrier
	if errors.As(err, &carrier) {
		if st := carrier.CollectorHealthStatus(); st != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_UNSPECIFIED {
			return st
		}
	}
	return agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_ERROR
}

// LogCollectorFactory instantiates a fresh LogCollector per dispatched job.
type LogCollectorFactory func(info JobInfo) LogCollector

// NoopCollector is the default Slice 2 LogCollector implementation. It records
// baseline freeze timing, reports fenced COLLECTOR_HEALTH_OK telemetry, and
// returns a deterministic zero-occurrence completion watermark.
type NoopCollector struct {
	mu               sync.Mutex
	baselineFrozenAt int64
	lastPollOK       int64
}

// NewNoopCollectorFactory returns a factory creating fresh NoopCollector instances.
func NewNoopCollectorFactory() LogCollectorFactory {
	return func(_ JobInfo) LogCollector {
		return &NoopCollector{}
	}
}

// FreezeBaseline records the exact wall-clock baseline boundary before Stage 3.
func (c *NoopCollector) FreezeBaseline(ctx context.Context, _ JobInfo) (int64, error) {
	if err := ctx.Err(); err != nil {
		return 0, err
	}
	now := time.Now().UnixMilli()
	c.mu.Lock()
	c.baselineFrozenAt = now
	c.mu.Unlock()
	return now, nil
}

// Run emits an initial fenced COLLECTOR_HEALTH_OK report and waits for ctx cancel.
func (c *NoopCollector) Run(
	ctx context.Context,
	info JobInfo,
	emitHealth func(*agentv2.CollectorHealthReport),
	_ func(*agentv2.LogOccurrenceSummary),
) error {
	now := time.Now().UnixMilli()
	c.mu.Lock()
	baseline := c.baselineFrozenAt
	c.lastPollOK = now
	c.mu.Unlock()

	if emitHealth != nil {
		emitHealth(&agentv2.CollectorHealthReport{
			JobId:                  info.JobID,
			HostId:                 info.HostID,
			DeviceSerial:           info.DeviceSerial,
			Platform:               agentv2.DevicePlatform_DEVICE_PLATFORM_UNSPECIFIED,
			Status:                 agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK,
			Detail:                 "noop_collector_ready",
			BaselineFrozenAtUnixMs: baseline,
			LastPollOkUnixMs:       now,
			ExecutionEpoch:         info.ExecutionEpoch,
			LeaseFencingToken:      info.LeaseFencingToken,
			StreamSeq:              0,
		})
	}
	<-ctx.Done()
	return nil
}

// FlushFinal returns an authoritative empty watermark on clean Stage 5B completion.
func (c *NoopCollector) FlushFinal(ctx context.Context, _ JobInfo) (CollectorWatermark, error) {
	c.mu.Lock()
	baseline := c.baselineFrozenAt
	c.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return CollectorWatermark{
			BaselineFrozenAtUnixMs: baseline,
			Complete:               false,
			LastHealth:             agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK,
		}, err
	}
	return CollectorWatermark{
		FinalSeq:               0,
		OccurrenceCount:        0,
		Complete:               true,
		BaselineFrozenAtUnixMs: baseline,
		LastHealth:             agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK,
	}, nil
}
