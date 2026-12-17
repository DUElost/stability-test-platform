package logfunnel

import (
	"context"
	"sync"

	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

// RouterConfig configures the platform-aware Stage 4B collector factory.
type RouterConfig struct {
	Device    DeviceClient
	Spool     *SpoolManager
	Collector CollectorConfig
}

// PlatformRoutingCollector lazily probes the device SoC platform during FreezeBaseline
// (strictly AFTER Stage 2 & BEFORE Stage 3) and delegates to the single authoritative
// per-platform Reconciler (ADR-0032 D6 / ADR-0076 D2):
//   - MTK / UNSPECIFIED (fail-open) -> MTKCollector
//   - UNISOC                        -> UNISOCCollector
//   - OTHER (e.g. QCOM)             -> NoopCollector (skipped)
type PlatformRoutingCollector struct {
	cfg RouterConfig

	mu         sync.Mutex
	delegate   engine.LogCollector
	emitHealth func(*agentv2.CollectorHealthReport)
	emitOcc    func(*agentv2.LogOccurrenceSummary)
}

// NewPlatformCollectorFactory creates an engine.LogCollectorFactory routing each job
// to its device's native Go single-reconciler collector.
func NewPlatformCollectorFactory(cfg RouterConfig) engine.LogCollectorFactory {
	return func(_ engine.JobInfo) engine.LogCollector {
		return &PlatformRoutingCollector{cfg: cfg}
	}
}

// SetEmitters implements engine.CollectorEmitterAware and forwards callbacks to the delegate.
func (r *PlatformRoutingCollector) SetEmitters(
	emitHealth func(*agentv2.CollectorHealthReport),
	emitOcc func(*agentv2.LogOccurrenceSummary),
) {
	r.mu.Lock()
	r.emitHealth = emitHealth
	r.emitOcc = emitOcc
	del := r.delegate
	r.mu.Unlock()

	if aware, ok := del.(engine.CollectorEmitterAware); ok {
		aware.SetEmitters(emitHealth, emitOcc)
	}
}

// FreezeBaseline probes device platform/build_version, instantiates the matching
// single-reconciler delegate, forwards emitters, and freezes the device baseline.
// N1: only fail-open to MTK when ProbeDeviceMetadata succeeded with empty/unknown
// platform properties; transport or permission errors are surfaced directly so a
// UNISOC device is never silently misrouted to MTKCollector on ADB failure.
func (r *PlatformRoutingCollector) FreezeBaseline(ctx context.Context, info engine.JobInfo) (int64, error) {
	meta, err := ProbeDeviceMetadata(ctx, r.cfg.Device, info.DeviceSerial)
	if err != nil {
		return 0, err
	}

	var del engine.LogCollector
	switch meta.Platform {
	case agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC:
		uc := NewUNISOCCollector(r.cfg.Device, r.cfg.Spool, r.cfg.Collector)
		uc.SetBuildVersion(meta.BuildVersion)
		del = uc
	case agentv2.DevicePlatform_DEVICE_PLATFORM_OTHER:
		del = &engine.NoopCollector{}
	default:
		// MTK and UNSPECIFIED (fail-open on transient getprop jitter, per backend/agent/aee/AGENTS.md).
		mc := NewMTKCollector(r.cfg.Device, r.cfg.Spool, r.cfg.Collector)
		mc.SetBuildVersion(meta.BuildVersion)
		del = mc
	}

	r.mu.Lock()
	r.delegate = del
	eh, eo := r.emitHealth, r.emitOcc
	r.mu.Unlock()

	if aware, ok := del.(engine.CollectorEmitterAware); ok {
		aware.SetEmitters(eh, eo)
	}
	return del.FreezeBaseline(ctx, info)
}

// Run delegates Stage 4B polling to the selected platform collector.
func (r *PlatformRoutingCollector) Run(
	ctx context.Context,
	info engine.JobInfo,
	emitHealth func(*agentv2.CollectorHealthReport),
	emitOccurrence func(*agentv2.LogOccurrenceSummary),
) error {
	r.mu.Lock()
	del := r.delegate
	r.mu.Unlock()
	if del == nil {
		return nil
	}
	return del.Run(ctx, info, emitHealth, emitOccurrence)
}

// FlushFinal delegates Stage 5B final drain and watermark computation to the selected collector.
func (r *PlatformRoutingCollector) FlushFinal(ctx context.Context, info engine.JobInfo) (engine.CollectorWatermark, error) {
	r.mu.Lock()
	del := r.delegate
	r.mu.Unlock()
	if del == nil {
		return engine.CollectorWatermark{Complete: false}, nil
	}
	return del.FlushFinal(ctx, info)
}
