package telemetry

import (
	"context"
	"errors"
	"strconv"
	"sync/atomic"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"google.golang.org/protobuf/proto"
)

func startTestNATS(t *testing.T) *server.Server {
	t.Helper()
	ns, err := server.NewServer(&server.Options{
		Host:      "127.0.0.1",
		Port:      -1,
		JetStream: true,
		StoreDir:  t.TempDir(),
		NoLog:     true,
		NoSigs:    true,
	})
	if err != nil {
		t.Fatalf("new nats server: %v", err)
	}
	go ns.Start()
	if !ns.ReadyForConnections(5 * time.Second) {
		ns.Shutdown()
		t.Fatalf("nats server not ready")
	}
	t.Cleanup(func() {
		ns.Shutdown()
		ns.WaitForShutdown()
	})
	return ns
}

type fakeTracker struct {
	ch chan adb.TrackEvent
}

func (f *fakeTracker) TrackDevices(ctx context.Context, _ adb.TrackOptions) <-chan adb.TrackEvent {
	out := make(chan adb.TrackEvent, 8)
	go func() {
		defer close(out)
		for {
			select {
			case <-ctx.Done():
				return
			case ev, ok := <-f.ch:
				if !ok {
					return
				}
				select {
				case out <- ev:
				case <-ctx.Done():
					return
				}
			}
		}
	}()
	return out
}

type fakeProber struct {
	fn func(ctx context.Context, dev adb.DeviceInfo) (DeviceProbeResult, error)
}

func (f *fakeProber) Probe(ctx context.Context, dev adb.DeviceInfo) (DeviceProbeResult, error) {
	return f.fn(ctx, dev)
}

func TestParseProbeOutputAndPlatformDetection(t *testing.T) {
	// N2: Test toybox dumpsys battery fallback (no awk), cold-room 5.0°C (50 tenths),
	// and wrapped multi-line `df -k /data` output.
	raw := "" +
		"__STP_PROP__boot=1\n" +
		"__STP_PROP__model=P525AA\n" +
		"__STP_PROP__product=p525\n" +
		"__STP_PROP__build=P525_V406\n" +
		"__STP_PROP__hw=sp9863a\n" +
		"__STP_PROP__plat=ums9230\n" +
		"__STP_PROP__sysfs_bat=\n" +
		"__STP_PROP__sysfs_temp=\n" +
		"__STP_DUMPSYS_BEGIN__\n" +
		"Current Battery Service state:\n" +
		"  AC powered: false\n" +
		"  level: 82\n" +
		"  temperature: 50\n" +
		"__STP_DUMPSYS_END__\n" +
		"__STP_DF_BEGIN__\n" +
		"Filesystem                                         1K-blocks     Used Available Use% Mounted on\n" +
		"/dev/block/platform/bootdevice/by-name/userdata\n" +
		"                                                   115241234 12345678   2097152  11% /data\n" +
		"__STP_DF_END__\n"
	res := ParseProbeOutput(raw, adb.DeviceInfo{Serial: "S1"})
	if !res.BootCompleted || res.Model != "P525AA" || res.BuildVersion != "P525_V406" ||
		res.Platform != agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC ||
		res.BatteryLevel != 82 || res.TemperatureC != 5.0 || res.DataFreeMB != 2048 {
		t.Fatalf("ParseProbeOutput unexpected: %+v", res)
	}

	if got := DetectPlatform("mt6895", "", "", ""); got != agentv2.DevicePlatform_DEVICE_PLATFORM_MTK {
		t.Fatalf("DetectPlatform MTK = %v", got)
	}
	if got := DetectPlatform("qcom", "taro", "", ""); got != agentv2.DevicePlatform_DEVICE_PLATFORM_OTHER {
		t.Fatalf("DetectPlatform OTHER = %v", got)
	}
}

type fakeShellExec struct {
	stdout string
	err    error
}

func (f *fakeShellExec) ShellV2(_ context.Context, _, _ string, _ adb.ShellOptions) (adb.ShellResult, error) {
	if f.err != nil {
		return adb.ShellResult{ExitCode: -1}, f.err
	}
	return adb.ShellResult{Stdout: []byte(f.stdout), ExitCode: 0}, nil
}

func TestADBProberEndToEnd(t *testing.T) {
	prober := &ADBProber{
		Shell: &fakeShellExec{
			stdout: "boot=1\nmodel=NX3_PRO\nproduct=nx3\nbuild=V2.2\nhw=mt6895\nplat=mt6895\nbat=75\ntemp=320\ndata_kb=4194304\n",
		},
		Timeout: time.Second,
	}
	res, err := prober.Probe(context.Background(), adb.DeviceInfo{Serial: "SER_P1"})
	if err != nil {
		t.Fatalf("ADBProber.Probe: %v", err)
	}
	if !res.BootCompleted || res.BatteryLevel != 75 || res.TemperatureC != 32.0 || res.DataFreeMB != 4096 || res.Platform != agentv2.DevicePlatform_DEVICE_PLATFORM_MTK {
		t.Fatalf("ADBProber unexpected result: %+v", res)
	}
}

func TestPublisherHotplugCapabilitiesEdgeEventAndProbeResilience(t *testing.T) {
	ns := startTestNATS(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	client, err := natsclient.Connect(ctx, natsclient.Config{URL: ns.ClientURL(), HostID: "host-t1"})
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer client.Close()

	if err := client.EnsureTopology(ctx, natsclient.TopologyConfig{StreamMaxBytes: 32 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	// Subscribe to core NATS presence edge & capabilities broadcast subjects.
	edgeCh := make(chan *nats.Msg, 4)
	sub, err := client.Conn().ChanSubscribe(natsclient.PresenceHostEventSubject("host-t1"), edgeCh)
	if err != nil {
		t.Fatalf("ChanSubscribe presence: %v", err)
	}
	defer sub.Unsubscribe()
	capsEvCh := make(chan *nats.Msg, 4)
	subCaps, err := client.Conn().ChanSubscribe(natsclient.HostCapabilitiesEventSubject("host-t1"), capsEvCh)
	if err != nil {
		t.Fatalf("ChanSubscribe capabilities: %v", err)
	}
	defer subCaps.Unsubscribe()
	_ = client.Conn().Flush()

	tracker := &fakeTracker{ch: make(chan adb.TrackEvent, 4)}
	var probeErrs atomic.Int32
	prober := &fakeProber{
		fn: func(_ context.Context, dev adb.DeviceInfo) (DeviceProbeResult, error) {
			if dev.Serial == "SER_FLAKY" {
				return DeviceProbeResult{BatteryLevel: -1}, errors.New("probe timeout")
			}
			return DeviceProbeResult{
				BootCompleted: true,
				Model:         "NX3",
				Product:       "nx3",
				BuildVersion:  "NX3_V2.1",
				Platform:      agentv2.DevicePlatform_DEVICE_PLATFORM_MTK,
				BatteryLevel:  91,
				TemperatureC:  33.0,
				DataFreeMB:    8192,
			}, nil
		},
	}

	initCaps := &agentv2.HostCapabilitiesSnapshot{
		HostId:          "host-t1",
		AgentVersion:    "2.0.0",
		Capabilities:    []string{"vbus_flash", "adb_tcp_v2"},
		FlashKLaneLimit: 2,
		VbusSlotCount:   4,
	}

	pub, err := NewPublisher(
		PublisherConfig{
			HostID:               "host-t1",
			AgentInstanceID:      "inst-t1",
			HeartbeatInterval:    50 * time.Millisecond,
			CapabilitiesInterval: 1 * time.Second,
			MetricsFn: func() HostMetrics {
				return HostMetrics{CPUPercent: 11, MemoryPercent: 42, HDDFreeGB: 300, ActiveJobs: 1}
			},
			OnError: func(stage string, _ error) {
				if stage == "probe_device" {
					probeErrs.Add(1)
				}
			},
		},
		client,
		tracker,
		prober,
		initCaps,
	)
	if err != nil {
		t.Fatalf("NewPublisher: %v", err)
	}

	runCtx, stopRun := context.WithCancel(ctx)
	runDone := make(chan error, 1)
	go func() {
		runDone <- pub.Run(runCtx)
	}()

	// Emit a hotplug event with one healthy device and one failing-probe device.
	devs := []adb.DeviceInfo{
		{Serial: "SER_OK", State: adb.StateDevice, USB: "1-2.1", Model: "NX3"},
		{Serial: "SER_FLAKY", State: adb.StateDevice, USB: "1-2.2", Model: "FALLBACK_MODEL"},
	}
	tracker.ch <- adb.TrackEvent{
		Snapshot:  devs,
		Added:     devs,
		Connected: true,
	}

	// Expect core presence edge broadcast.
	select {
	case msg := <-edgeCh:
		var edgeSnap agentv2.HostTelemetrySnapshot
		if err := proto.Unmarshal(msg.Data, &edgeSnap); err != nil {
			t.Fatalf("unmarshal edge snap: %v", err)
		}
		if len(edgeSnap.GetDevices()) != 2 || edgeSnap.GetHddFreeGb() != 300 {
			t.Fatalf("unexpected edgeSnap: %+v", &edgeSnap)
		}
	case <-time.After(3 * time.Second):
		t.Fatalf("timed out waiting for presence edge event")
	}

	// Verify KV entries written for host, healthy device, flaky device (degraded), and capabilities.
	gotHost, err := client.GetHostPresence(ctx, "host-t1")
	if err != nil || len(gotHost.GetDevices()) != 2 {
		t.Fatalf("GetHostPresence = (%+v, %v)", gotHost, err)
	}
	gotOK, err := client.GetDevicePresence(ctx, "SER_OK")
	if err != nil || !gotOK.GetBootCompleted() || gotOK.GetBatteryLevel() != 91 || gotOK.GetPlatform() != agentv2.DevicePlatform_DEVICE_PLATFORM_MTK {
		t.Fatalf("GetDevicePresence(SER_OK) = (%+v, %v)", gotOK, err)
	}
	gotFlaky, err := client.GetDevicePresence(ctx, "SER_FLAKY")
	if err != nil || gotFlaky.GetBatteryLevel() != -1 || gotFlaky.GetModel() != "FALLBACK_MODEL" {
		t.Fatalf("GetDevicePresence(SER_FLAKY) = (%+v, %v)", gotFlaky, err)
	}
	if probeErrs.Load() == 0 {
		t.Fatalf("expected probe_device error callback for SER_FLAKY")
	}

	// Verify dynamic UpdateCapabilities refreshes host_capabilities KV AND broadcasts wake event (N3).
	pub.UpdateCapabilities(&agentv2.HostCapabilitiesSnapshot{
		AgentVersion: "2.0.1",
		Capabilities: []string{"adb_tcp_v2"},
	})
	deadline := time.Now().Add(2 * time.Second)
	for {
		gotCaps, err := client.GetHostCapabilities(ctx, "host-t1")
		if err == nil && gotCaps.GetAgentVersion() == "2.0.1" {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for updated capabilities, last=(%v, %v)", gotCaps, err)
		}
		time.Sleep(15 * time.Millisecond)
	}
	var sawCapsBroadcast bool
	capsDeadline := time.After(2 * time.Second)
	for !sawCapsBroadcast {
		select {
		case msg := <-capsEvCh:
			var evCaps agentv2.HostCapabilitiesSnapshot
			if err := proto.Unmarshal(msg.Data, &evCaps); err == nil && evCaps.GetAgentVersion() == "2.0.1" {
				sawCapsBroadcast = true
			}
		case <-capsDeadline:
			t.Fatalf("timed out waiting for stp.events.host.capabilities broadcast")
		}
	}

	stopRun()
	if err := <-runDone; err != nil && !errors.Is(err, context.Canceled) {
		t.Fatalf("Publisher.Run exit err = %v", err)
	}
}

type u4FakeStore struct {
	putDeviceFn func(ctx context.Context, d *agentv2.DeviceTelemetryDelta) (uint64, error)
	edgeCount   atomic.Int32
}

func (s *u4FakeStore) PutHostPresence(_ context.Context, _ *agentv2.HostTelemetrySnapshot) (uint64, error) {
	return 1, nil
}

func (s *u4FakeStore) PutDevicePresence(ctx context.Context, d *agentv2.DeviceTelemetryDelta) (uint64, error) {
	if s.putDeviceFn != nil {
		return s.putDeviceFn(ctx, d)
	}
	return 1, nil
}

func (s *u4FakeStore) PutHostCapabilities(_ context.Context, _ *agentv2.HostCapabilitiesSnapshot) (uint64, error) {
	return 1, nil
}

func (s *u4FakeStore) PublishCore(_ string, _ []byte) error {
	s.edgeCount.Add(1)
	return nil
}

func TestPublisherDevicePresenceBoundedConcurrency(t *testing.T) {
	const deviceCount = 100
	const perCallDelay = 20 * time.Millisecond

	var inFlight, maxInFlight, completed atomic.Int32
	store := &u4FakeStore{}
	store.putDeviceFn = func(ctx context.Context, _ *agentv2.DeviceTelemetryDelta) (uint64, error) {
		cur := inFlight.Add(1)
		for {
			prev := maxInFlight.Load()
			if cur <= prev || maxInFlight.CompareAndSwap(prev, cur) {
				break
			}
		}
		defer inFlight.Add(-1)
		timer := time.NewTimer(perCallDelay)
		defer timer.Stop()
		select {
		case <-timer.C:
		case <-ctx.Done():
			return 0, ctx.Err()
		}
		completed.Add(1)
		return 1, nil
	}

	pub, err := NewPublisher(
		PublisherConfig{HostID: "host-u4"},
		store,
		&fakeTracker{ch: make(chan adb.TrackEvent)},
		nil,
		nil,
	)
	if err != nil {
		t.Fatalf("NewPublisher: %v", err)
	}

	devices := make([]adb.DeviceInfo, 0, deviceCount)
	for i := 0; i < deviceCount; i++ {
		devices = append(devices, adb.DeviceInfo{Serial: "DEV" + strconv.Itoa(i), State: adb.StateDevice})
	}

	start := time.Now()
	pub.publishPresence(context.Background(), devices, true)
	elapsed := time.Since(start)

	if completed.Load() != deviceCount {
		t.Fatalf("PutDevicePresence completed %d, want %d", completed.Load(), deviceCount)
	}
	serialFloor := time.Duration(deviceCount) * perCallDelay
	if elapsed >= serialFloor/2 {
		t.Fatalf("publishPresence took %v, want significantly below serial %v", elapsed, serialFloor)
	}
	if maxInFlight.Load() <= 1 {
		t.Fatalf("maxInFlight = %d, want concurrent execution (>1)", maxInFlight.Load())
	}
	if maxInFlight.Load() > DefaultMaxProbeConcurrency {
		t.Fatalf("maxInFlight = %d exceeds bound %d", maxInFlight.Load(), DefaultMaxProbeConcurrency)
	}
	if store.edgeCount.Load() != 1 {
		t.Fatalf("PublishCore edge count = %d, want 1", store.edgeCount.Load())
	}
}

func TestPublisherDevicePresenceOnErrorSerialized(t *testing.T) {
	const deviceCount = 64
	var onErrCount int
	var onErrStages []string

	store := &u4FakeStore{}
	store.putDeviceFn = func(_ context.Context, _ *agentv2.DeviceTelemetryDelta) (uint64, error) {
		return 0, errors.New("simulated kv put failure")
	}

	pub, err := NewPublisher(
		PublisherConfig{
			HostID:              "host-u4-err",
			MaxProbeConcurrency: 16,
			OnError: func(stage string, _ error) {
				// Intentionally plain non-atomic state with an overlap window:
				// Publisher.reportError must serialize OnError invocations.
				time.Sleep(1 * time.Millisecond)
				onErrCount++
				onErrStages = append(onErrStages, stage)
			},
		},
		store,
		&fakeTracker{ch: make(chan adb.TrackEvent)},
		nil,
		nil,
	)
	if err != nil {
		t.Fatalf("NewPublisher: %v", err)
	}

	devices := make([]adb.DeviceInfo, deviceCount)
	for i := range devices {
		devices[i] = adb.DeviceInfo{Serial: "E" + strconv.Itoa(i), State: adb.StateDevice}
	}
	pub.publishPresence(context.Background(), devices, false)
	if onErrCount != deviceCount {
		t.Fatalf("OnError calls = %d, want %d", onErrCount, deviceCount)
	}
	for _, st := range onErrStages {
		if st != "put_device_presence" {
			t.Fatalf("unexpected OnError stage %q", st)
		}
	}
}

func TestPublisherDevicePresenceRespectsContextCancel(t *testing.T) {
	const deviceCount = 100
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	var started atomic.Int32
	store := &u4FakeStore{}
	store.putDeviceFn = func(ctx context.Context, _ *agentv2.DeviceTelemetryDelta) (uint64, error) {
		if started.Add(1) == 4 {
			cancel()
		}
		timer := time.NewTimer(50 * time.Millisecond)
		defer timer.Stop()
		select {
		case <-timer.C:
			return 1, nil
		case <-ctx.Done():
			return 0, ctx.Err()
		}
	}

	pub, err := NewPublisher(
		PublisherConfig{HostID: "host-u4-cancel", MaxProbeConcurrency: 8},
		store,
		&fakeTracker{ch: make(chan adb.TrackEvent)},
		nil,
		nil,
	)
	if err != nil {
		t.Fatalf("NewPublisher: %v", err)
	}
	devices := make([]adb.DeviceInfo, deviceCount)
	for i := range devices {
		devices[i] = adb.DeviceInfo{Serial: "C" + strconv.Itoa(i), State: adb.StateDevice}
	}

	start := time.Now()
	pub.publishPresence(ctx, devices, true)
	elapsed := time.Since(start)

	if started.Load() >= int32(deviceCount) {
		t.Fatalf("started %d PutDevicePresence calls after ctx cancellation, want early stop", started.Load())
	}
	if elapsed >= 1*time.Second {
		t.Fatalf("publishPresence on cancel took %v, want prompt return", elapsed)
	}
	if store.edgeCount.Load() != 0 {
		t.Fatalf("PublishCore edge emitted after ctx cancellation: %d", store.edgeCount.Load())
	}
}
