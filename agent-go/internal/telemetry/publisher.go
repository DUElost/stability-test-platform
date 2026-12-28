package telemetry

import (
	"context"
	"errors"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"google.golang.org/protobuf/proto"
)

const (
	DefaultHeartbeatInterval    = 15 * time.Second
	DefaultCapabilitiesInterval = 60 * time.Second
	DefaultMaxProbeConcurrency  = 16
)

// Store is the narrow NATS KV/Core subset needed by Publisher (satisfied by *natsclient.Client).
type Store interface {
	PutHostPresence(ctx context.Context, snap *agentv2.HostTelemetrySnapshot) (uint64, error)
	PutDevicePresence(ctx context.Context, delta *agentv2.DeviceTelemetryDelta) (uint64, error)
	PutHostCapabilities(ctx context.Context, caps *agentv2.HostCapabilitiesSnapshot) (uint64, error)
	PublishCore(subject string, payload []byte) error
}

// DeviceTracker is satisfied by *adb.Client.
type DeviceTracker interface {
	TrackDevices(ctx context.Context, opts adb.TrackOptions) <-chan adb.TrackEvent
}

// PublisherConfig configures the live telemetry & capabilities publisher.
type PublisherConfig struct {
	HostID               string
	AgentInstanceID      string
	HeartbeatInterval    time.Duration
	CapabilitiesInterval time.Duration
	MaxProbeConcurrency  int
	TrackOptions         adb.TrackOptions
	MetricsFn            func() HostMetrics
	OnError              func(stage string, err error)
}

// Publisher listens to native ADB TrackDevices events and keeps NATS KV
// `device_presence` and `host_capabilities` fresh with zero steady-state PG writes.
type Publisher struct {
	cfg     PublisherConfig
	store   Store
	tracker DeviceTracker
	prober  Prober

	capsMu sync.RWMutex
	caps   *agentv2.HostCapabilitiesSnapshot

	capsNotify chan struct{}

	errMu sync.Mutex
}

// NewPublisher constructs a validated telemetry Publisher.
func NewPublisher(
	cfg PublisherConfig,
	store Store,
	tracker DeviceTracker,
	prober Prober,
	initialCaps *agentv2.HostCapabilitiesSnapshot,
) (*Publisher, error) {
	if strings.TrimSpace(cfg.HostID) == "" {
		return nil, errors.New("telemetry: HostID is required")
	}
	if store == nil {
		return nil, errors.New("telemetry: Store is required")
	}
	if tracker == nil {
		return nil, errors.New("telemetry: DeviceTracker is required")
	}
	if cfg.HeartbeatInterval <= 0 {
		cfg.HeartbeatInterval = DefaultHeartbeatInterval
	}
	if cfg.CapabilitiesInterval <= 0 {
		cfg.CapabilitiesInterval = DefaultCapabilitiesInterval
	}
	if cfg.MaxProbeConcurrency <= 0 {
		cfg.MaxProbeConcurrency = DefaultMaxProbeConcurrency
	}
	if cfg.MetricsFn == nil {
		cfg.MetricsFn = func() HostMetrics {
			return DefaultHostMetrics("/", nil)
		}
	}

	var clonedCaps *agentv2.HostCapabilitiesSnapshot
	if initialCaps != nil {
		clonedCaps = proto.Clone(initialCaps).(*agentv2.HostCapabilitiesSnapshot)
		if clonedCaps.HostId == "" {
			clonedCaps.HostId = cfg.HostID
		}
	}

	return &Publisher{
		cfg:        cfg,
		store:      store,
		tracker:    tracker,
		prober:     prober,
		caps:       clonedCaps,
		capsNotify: make(chan struct{}, 1),
	}, nil
}

// UpdateCapabilities replaces the current HostCapabilitiesSnapshot and triggers
// an immediate asynchronous publish to `host_capabilities` KV.
func (p *Publisher) UpdateCapabilities(caps *agentv2.HostCapabilitiesSnapshot) {
	if caps == nil {
		return
	}
	cloned := proto.Clone(caps).(*agentv2.HostCapabilitiesSnapshot)
	if cloned.HostId == "" {
		cloned.HostId = p.cfg.HostID
	}
	p.capsMu.Lock()
	p.caps = cloned
	p.capsMu.Unlock()

	select {
	case p.capsNotify <- struct{}{}:
	default:
	}
}

// Run executes the event-driven hotplug + periodic TTL refresh loop until ctx cancels.
func (p *Publisher) Run(ctx context.Context) error {
	p.publishCapabilities(ctx)

	events := p.tracker.TrackDevices(ctx, p.cfg.TrackOptions)
	hbTicker := time.NewTicker(p.cfg.HeartbeatInterval)
	defer hbTicker.Stop()
	capsTicker := time.NewTicker(p.cfg.CapabilitiesInterval)
	defer capsTicker.Stop()

	var latest []adb.DeviceInfo
	haveSnapshot := false

	for {
		select {
		case <-ctx.Done():
			return ctx.Err()

		case <-p.capsNotify:
			p.publishCapabilities(ctx)

		case <-capsTicker.C:
			p.publishCapabilities(ctx)

		case ev, ok := <-events:
			if !ok {
				if ctx.Err() != nil {
					return ctx.Err()
				}
				return nil
			}
			if !ev.Connected {
				p.reportError("adb_track_disconnected", ev.Err)
				// Refresh host presence without falsely renewing device presence while ADB is down;
				// reset haveSnapshot so the first snapshot after ADB reconnects broadcasts an edge.
				latest = nil
				haveSnapshot = false
				p.publishPresence(ctx, nil, false)
				continue
			}
			latest = append([]adb.DeviceInfo(nil), ev.Snapshot...)
			edge := !haveSnapshot || len(ev.Added) > 0 || len(ev.Removed) > 0 || len(ev.Changed) > 0
			haveSnapshot = true
			p.publishPresence(ctx, latest, edge)

		case <-hbTicker.C:
			p.publishPresence(ctx, latest, false)
		}
	}
}

// PublishCapabilitiesOnce synchronously publishes the current HostCapabilitiesSnapshot
// to `host_capabilities` KV and emits the core wakeup notification, returning any KV error.
func (p *Publisher) PublishCapabilitiesOnce(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	p.capsMu.RLock()
	cur := p.caps
	p.capsMu.RUnlock()
	if cur == nil {
		return nil
	}
	snap := proto.Clone(cur).(*agentv2.HostCapabilitiesSnapshot)
	snap.ReportedAtUnixMs = time.Now().UnixMilli()
	if len(snap.Capabilities) > 1 {
		sort.Strings(snap.Capabilities)
	}
	if _, err := p.store.PutHostCapabilities(ctx, snap); err != nil {
		if ctx.Err() == nil {
			p.reportError("put_host_capabilities", err)
		}
		return err
	}
	if raw, err := proto.Marshal(snap); err == nil {
		if err := p.store.PublishCore(natsclient.HostCapabilitiesEventSubject(p.cfg.HostID), raw); err != nil && ctx.Err() == nil {
			p.reportError("publish_host_capabilities", err)
		}
	}
	return nil
}

func (p *Publisher) publishCapabilities(ctx context.Context) {
	_ = p.PublishCapabilitiesOnce(ctx)
}

func (p *Publisher) publishPresence(ctx context.Context, devices []adb.DeviceInfo, structuralEdge bool) {
	if ctx.Err() != nil {
		return
	}
	nowMs := time.Now().UnixMilli()
	deltas := p.buildDeviceDeltas(ctx, devices, nowMs)
	if ctx.Err() != nil {
		return
	}
	metrics := p.cfg.MetricsFn()

	hostSnap := &agentv2.HostTelemetrySnapshot{
		HostId:           p.cfg.HostID,
		AgentInstanceId:  p.cfg.AgentInstanceID,
		CpuPercent:       metrics.CPUPercent,
		MemoryPercent:    metrics.MemoryPercent,
		HddFreeGb:        metrics.HDDFreeGB,
		ActiveJobs:       metrics.ActiveJobs,
		Devices:          deltas,
		ObservedAtUnixMs: nowMs,
	}

	if _, err := p.store.PutHostPresence(ctx, hostSnap); err != nil {
		if ctx.Err() == nil {
			p.reportError("put_host_presence", err)
		}
	}
	p.putDeviceDeltas(ctx, deltas)
	if structuralEdge && ctx.Err() == nil {
		if raw, err := proto.Marshal(hostSnap); err == nil {
			if err := p.store.PublishCore(natsclient.PresenceHostEventSubject(p.cfg.HostID), raw); err != nil && ctx.Err() == nil {
				p.reportError("publish_presence_edge", err)
			}
		}
	}
}

func (p *Publisher) buildDeviceDeltas(ctx context.Context, devices []adb.DeviceInfo, nowMs int64) []*agentv2.DeviceTelemetryDelta {
	if len(devices) == 0 {
		return nil
	}
	deltas := make([]*agentv2.DeviceTelemetryDelta, len(devices))
	sem := make(chan struct{}, p.cfg.MaxProbeConcurrency)
	var wg sync.WaitGroup

	for i, dev := range devices {
		idx := i
		d := dev
		wg.Add(1)
		go func() {
			defer wg.Done()
			delta := &agentv2.DeviceTelemetryDelta{
				Serial:           d.Serial,
				HostId:           p.cfg.HostID,
				AdbState:         string(d.State),
				Product:          d.Product,
				Model:            d.Model,
				BatteryLevel:     -1,
				UsbPath:          d.USB,
				ObservedAtUnixMs: nowMs,
			}
			if d.State == adb.StateDevice && p.prober != nil && ctx.Err() == nil {
				select {
				case sem <- struct{}{}:
					res, err := p.prober.Probe(ctx, d)
					<-sem
					if err != nil {
						p.reportError("probe_device", err)
					} else {
						delta.BootCompleted = res.BootCompleted
						delta.Product = firstNonEmpty(res.Product, d.Product)
						delta.Model = firstNonEmpty(res.Model, d.Model)
						delta.BuildVersion = res.BuildVersion
						delta.Platform = res.Platform
						delta.BatteryLevel = res.BatteryLevel
						delta.TemperatureC = res.TemperatureC
						delta.DataFreeMb = res.DataFreeMB
					}
				case <-ctx.Done():
				}
			}
			deltas[idx] = delta
		}()
	}
	wg.Wait()
	return deltas
}

// putDeviceDeltas pushes per-device presence KV entries through a bounded worker pool
// (sized by MaxProbeConcurrency) so large fleets do not starve periodic refreshes.
func (p *Publisher) putDeviceDeltas(ctx context.Context, deltas []*agentv2.DeviceTelemetryDelta) {
	if len(deltas) == 0 || ctx.Err() != nil {
		return
	}
	concurrency := p.cfg.MaxProbeConcurrency
	if concurrency <= 0 {
		concurrency = DefaultMaxProbeConcurrency
	}
	if concurrency > len(deltas) {
		concurrency = len(deltas)
	}

	jobs := make(chan *agentv2.DeviceTelemetryDelta)
	var wg sync.WaitGroup
	for w := 0; w < concurrency; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for {
				select {
				case <-ctx.Done():
					return
				case d, ok := <-jobs:
					if !ok || ctx.Err() != nil {
						return
					}
					if _, err := p.store.PutDevicePresence(ctx, d); err != nil {
						if ctx.Err() == nil {
							p.reportError("put_device_presence", err)
						}
					}
				}
			}
		}()
	}

sendLoop:
	for _, d := range deltas {
		select {
		case jobs <- d:
		case <-ctx.Done():
			break sendLoop
		}
	}
	close(jobs)
	wg.Wait()
}

func (p *Publisher) reportError(stage string, err error) {
	if err == nil || p.cfg.OnError == nil {
		return
	}
	p.errMu.Lock()
	defer p.errMu.Unlock()
	p.cfg.OnError(stage, err)
}
