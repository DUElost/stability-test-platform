package natsclient

import (
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"github.com/nats-io/nkeys"
	"google.golang.org/protobuf/proto"
)

func startEmbeddedNATS(t *testing.T) *server.Server {
	t.Helper()
	opts := &server.Options{
		Host:      "127.0.0.1",
		Port:      -1, // ephemeral loopback port
		JetStream: true,
		StoreDir:  t.TempDir(),
		NoLog:     true,
		NoSigs:    true,
	}
	ns, err := server.NewServer(opts)
	if err != nil {
		t.Fatalf("new embedded nats server: %v", err)
	}
	go ns.Start()
	if !ns.ReadyForConnections(5 * time.Second) {
		ns.Shutdown()
		t.Fatalf("embedded nats server did not become ready")
	}
	t.Cleanup(func() {
		ns.Shutdown()
		ns.WaitForShutdown()
	})
	return ns
}

func TestKVSegmentEncodeDecodeParity(t *testing.T) {
	cases := []struct {
		raw     string
		encoded string
	}{
		{"host-lab_01", "host-lab_01"},
		{"198.51.100.5:5555", "198=2E51=2E100=2E5=3A5555"},
		{"a=b/c", "a=3Db=2Fc"},
		{"", "_"},
		{"设备-01", "=E8=AE=BE=E5=A4=87-01"},
	}
	for _, tc := range cases {
		got := EncodeKVSegment(tc.raw)
		if got != tc.encoded {
			t.Fatalf("EncodeKVSegment(%q) = %q, want %q", tc.raw, got, tc.encoded)
		}
		if tc.raw != "" {
			back := DecodeKVSegment(got)
			if back != tc.raw {
				t.Fatalf("DecodeKVSegment(%q) = %q, want %q", got, back, tc.raw)
			}
		}
	}

	if sanitizeDurableToken("lab.01") == sanitizeDurableToken("lab_01") {
		t.Fatalf("durable tokens must not collide for lab.01 vs lab_01")
	}
}

func TestAuthConfigNKeyFingerprintTLSValidationAndRedactURL(t *testing.T) {
	if got := RedactURL("nats://user:secret@198.51.100.10:4222?token=abc"); got != "nats://%2A%2A%2A@198.51.100.10:4222?redacted=1" {
		t.Fatalf("RedactURL unexpected: %q", got)
	}
	if got := RedactURL("nats://198.51.100.10:4222"); got != "nats://198.51.100.10:4222" {
		t.Fatalf("RedactURL clean URL modified: %q", got)
	}
	// R4: Comma-separated multi-server NATS URLs must redact EVERY server entry.
	multi := RedactURL("nats://user1:topsecret1@198.51.100.10:4222, nats://user2:topsecret2@198.51.100.11:4222?token=xyz")
	if strings.Contains(multi, "topsecret1") || strings.Contains(multi, "topsecret2") || strings.Contains(multi, "user1") || strings.Contains(multi, "user2") || strings.Contains(multi, "xyz") {
		t.Fatalf("R4 violation: RedactURL leaked multi-server credentials: %q", multi)
	}
	if !strings.Contains(multi, "198.51.100.10:4222") || !strings.Contains(multi, "198.51.100.11:4222") {
		t.Fatalf("RedactURL dropped hosts in multi-server URL: %q", multi)
	}

	// Generate real Ed25519 NKey seed and verify fingerprint + BuildOptions + .creds fingerprint (N3).
	kp, err := nkeys.CreateUser()
	if err != nil {
		t.Fatalf("CreateUser nkey: %v", err)
	}
	seed, err := kp.Seed()
	if err != nil {
		t.Fatalf("Seed: %v", err)
	}
	seedPath := filepath.Join(t.TempDir(), "host.nk")
	if err := os.WriteFile(seedPath, seed, 0o600); err != nil {
		t.Fatalf("write seed: %v", err)
	}
	credsPath := filepath.Join(t.TempDir(), "host.creds")
	credsBody := "-----BEGIN NATS USER JWT-----\ndummy\n------END NATS USER JWT------\n\n-----BEGIN USER NKEY SEED-----\n" + string(seed) + "\n------END USER NKEY SEED------\n"
	if err := os.WriteFile(credsPath, []byte(credsBody), 0o600); err != nil {
		t.Fatalf("write creds: %v", err)
	}

	a1 := AuthConfig{NKeySeedFile: seedPath}
	fp1, err := a1.AuthKeyFingerprint()
	if err != nil || len(fp1) != 64 {
		t.Fatalf("AuthKeyFingerprint(file) = (%q, %v)", fp1, err)
	}
	a2 := AuthConfig{NKeySeed: string(seed)}
	fp2, err := a2.AuthKeyFingerprint()
	if err != nil || fp2 != fp1 {
		t.Fatalf("AuthKeyFingerprint(inline) = (%q, %v), want %q", fp2, err, fp1)
	}
	a3 := AuthConfig{CredsFile: credsPath}
	fp3, err := a3.AuthKeyFingerprint()
	if err != nil || fp3 != fp1 {
		t.Fatalf("AuthKeyFingerprint(creds) = (%q, %v), want %q", fp3, err, fp1)
	}
	if _, err := a1.BuildOptions(); err != nil {
		t.Fatalf("BuildOptions(nkey): %v", err)
	}

	// Reject ambiguous dual seed config and half-configured mTLS.
	if _, err := (AuthConfig{NKeySeedFile: seedPath, NKeySeed: string(seed)}).BuildOptions(); err == nil {
		t.Fatalf("expected error when both NKeySeedFile and NKeySeed are set")
	}
	if _, err := (AuthConfig{TLSCertFile: "/tmp/only-cert.pem"}).BuildOptions(); err == nil {
		t.Fatalf("expected error when only TLSCertFile is set without TLSKeyFile")
	}
}

func TestTopologyKVPresenceCapabilitiesAndDedupPublish(t *testing.T) {
	ns := startEmbeddedNATS(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	client, err := Connect(ctx, Config{
		URL:    ns.ClientURL(),
		HostID: "host-rehearsal-01",
	})
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer client.Close()

	if err := client.EnsureTopology(ctx, TopologyConfig{
		StreamMaxBytes: 64 * 1024 * 1024,
		PresenceTTL:    30 * time.Second,
	}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}
	// Idempotent second call must succeed.
	if err := client.EnsureTopology(ctx, TopologyConfig{
		StreamMaxBytes: 64 * 1024 * 1024,
		PresenceTTL:    30 * time.Second,
	}); err != nil {
		t.Fatalf("EnsureTopology(idempotent): %v", err)
	}

	// 1. Host & Device presence KV roundtrip (raw protobuf bytes matching Python telemetry_kv.py).
	dev := &agentv2.DeviceTelemetryDelta{
		Serial:           "SER_LAB_01",
		HostId:           "host-rehearsal-01",
		AdbState:         "device",
		BootCompleted:    true,
		Product:          "nx3",
		Model:            "NX3_PRO",
		BuildVersion:     "V2.1.0",
		Platform:         agentv2.DevicePlatform_DEVICE_PLATFORM_MTK,
		BatteryLevel:     87,
		TemperatureC:     34.5,
		DataFreeMb:       12000,
		UsbPath:          "1-2.3",
		ObservedAtUnixMs: time.Now().UnixMilli(),
	}
	snap := &agentv2.HostTelemetrySnapshot{
		HostId:           "host-rehearsal-01",
		AgentInstanceId:  "inst-01",
		CpuPercent:       12.5,
		MemoryPercent:    38.0,
		HddFreeGb:        512,
		ActiveJobs:       2,
		Devices:          []*agentv2.DeviceTelemetryDelta{dev},
		ObservedAtUnixMs: time.Now().UnixMilli(),
	}
	if _, err := client.PutHostPresence(ctx, snap); err != nil {
		t.Fatalf("PutHostPresence: %v", err)
	}
	if _, err := client.PutDevicePresence(ctx, dev); err != nil {
		t.Fatalf("PutDevicePresence: %v", err)
	}

	gotHost, err := client.GetHostPresence(ctx, "host-rehearsal-01")
	if err != nil || !proto.Equal(snap, gotHost) {
		t.Fatalf("GetHostPresence mismatch: got=%v err=%v", gotHost, err)
	}
	gotDev, err := client.GetDevicePresence(ctx, "SER_LAB_01")
	if err != nil || !proto.Equal(dev, gotDev) {
		t.Fatalf("GetDevicePresence mismatch: got=%v err=%v", gotDev, err)
	}

	// 2. HostCapabilitiesSnapshot roundtrip.
	caps := &agentv2.HostCapabilitiesSnapshot{
		HostId:       "host-rehearsal-01",
		AgentVersion: "2.0.0-dev",
		PrivVersion:  "2.0.0-dev",
		Capabilities: []string{"adb_tcp_v2", "exec_runner", "vbus_flash"},
		InstalledPackages: []*agentv2.PackageDigest{
			{Name: "monkey_setup", Version: "1.2.0", Kind: "script", Sha256: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
		},
		FlashKLaneLimit:  2,
		VbusSlotCount:    4,
		ReportedAtUnixMs: time.Now().UnixMilli(),
	}
	if _, err := client.PutHostCapabilities(ctx, caps); err != nil {
		t.Fatalf("PutHostCapabilities: %v", err)
	}
	gotCaps, err := client.GetHostCapabilities(ctx, "host-rehearsal-01")
	if err != nil || !proto.Equal(caps, gotCaps) {
		t.Fatalf("GetHostCapabilities mismatch: got=%v err=%v", gotCaps, err)
	}

	// 3. STP_EVENTS publish + Nats-Msg-Id deduplication.
	env := &agentv2.Envelope{
		TraceId: "trace-dedup",
		Payload: &agentv2.Envelope_LaunchReceipt{
			LaunchReceipt: &agentv2.LaunchReceipt{
				JobId:             5001,
				DeviceSerial:      "SER_LAB_01",
				ExecutionEpoch:    1,
				LeaseFencingToken: 99,
				SpecialtyKey:      "monkey",
				ActivePid:         4321,
				LaunchedAtUnixMs:  time.Now().UnixMilli(),
				Verified:          true,
			},
		},
	}
	ack1, err := client.PublishEventEnvelope(ctx, JobEventSubject(5001, "launch"), "msg-dedup-1", env)
	if err != nil || ack1.Duplicate {
		t.Fatalf("first publish = (%+v, %v), want non-duplicate", ack1, err)
	}
	ack2, err := client.PublishEventEnvelope(ctx, JobEventSubject(5001, "launch"), "msg-dedup-1", env)
	if err != nil || !ack2.Duplicate {
		t.Fatalf("second publish = (%+v, %v), want duplicate=true", ack2, err)
	}
}

func TestConsumeHostCommandsEnvelopeSyncPackagesAndRetry(t *testing.T) {
	ns := startEmbeddedNATS(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	client, err := Connect(ctx, Config{URL: ns.ClientURL(), HostID: "host.01"})
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer client.Close()

	if err := client.EnsureTopology(ctx, TopologyConfig{StreamMaxBytes: 32 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	// Publish 1 protobuf dispatch command, 1 JSON sync_packages command, and 1 poison-pill payload.
	dispatchEnv := &agentv2.Envelope{
		SchemaVersion: 2,
		Payload: &agentv2.Envelope_StageDispatch{
			StageDispatch: &agentv2.StageDispatchCommand{
				CommandId:         "cmd-1",
				JobId:             7001,
				HostId:            "host.01",
				DeviceSerial:      "SER77",
				ExecutionEpoch:    1,
				LeaseFencingToken: 12,
			},
		},
	}
	rawDisp, _ := proto.Marshal(dispatchEnv)
	if _, err := client.JetStream().Publish(ctx, HostCommandSubject("host.01", "dispatch"), rawDisp, jetstream.WithMsgID("cmd-1")); err != nil {
		t.Fatalf("publish dispatch: %v", err)
	}

	// R1: Exact JSON payload emitted by Python backend/services/admission_v2.py:284-291.
	const wantExpectedSHA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	const wantActualSHA = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	syncPayload := []byte(`{"command":"sync_packages","emitted_at_unix_ms":1796862500000,"host_id":"host.01","packages":[{"actual_sha256":"` + wantActualSHA + `","expected_sha256":"` + wantExpectedSHA + `","name":"flash_firmware","version":"1.4.2"}],"plan_run_id":999}`)
	if _, err := client.JetStream().Publish(ctx, HostCommandSubject("host.01", "sync_packages"), syncPayload, jetstream.WithMsgID("sync-1")); err != nil {
		t.Fatalf("publish sync_packages: %v", err)
	}

	// Poison pill must be Term'd cleanly without stalling valid messages or staying pending (N1).
	if _, err := client.JetStream().Publish(ctx, HostCommandSubject("host.01", "dispatch"), []byte{0xff, 0xff, 0xff}, jetstream.WithMsgID("bad-1")); err != nil {
		t.Fatalf("publish poison: %v", err)
	}

	const durableName = "test_host01_poison_check"
	consumeCtx, stopConsume := context.WithCancel(ctx)
	var dispatchAttempts atomic.Int32
	var gotSync atomic.Bool
	var syncPkgExpectedSHA atomic.Value
	var syncPkgActualSHA atomic.Value
	done := make(chan error, 1)
	go func() {
		done <- client.ConsumeHostCommands(consumeCtx, "host.01", durableName, func(_ context.Context, cmd ReceivedCommand) CommandOutcome {
			if cmd.Envelope != nil && cmd.Envelope.GetStageDispatch() != nil {
				if dispatchAttempts.Add(1) == 1 {
					// Verify NakWithDelay triggers redelivery.
					return CommandOutcome{Disposition: CommandNak, NakDelay: 20 * time.Millisecond}
				}
				return CommandOutcome{Disposition: CommandAck}
			}
			if cmd.SyncPackages != nil && cmd.SyncPackages.PlanRunID == 999 && len(cmd.SyncPackages.Packages) == 1 {
				syncPkgExpectedSHA.Store(cmd.SyncPackages.Packages[0].ExpectedSHA256)
				syncPkgActualSHA.Store(cmd.SyncPackages.Packages[0].ActualSHA256)
				gotSync.Store(true)
				return CommandOutcome{Disposition: CommandAck}
			}
			return CommandOutcome{Disposition: CommandAck}
		})
	}()

	// N1: Wait until consumer has fully drained ALL 3 messages (1 Nak redelivery + 1 sync + 1 Term'd poison pill).
	stream, err := client.JetStream().Stream(ctx, StreamCommands)
	if err != nil {
		t.Fatalf("Stream(%s): %v", StreamCommands, err)
	}
	waitDeadline := time.Now().Add(4 * time.Second)
	for {
		if dispatchAttempts.Load() >= 2 && gotSync.Load() {
			if cons, cerr := stream.Consumer(ctx, durableName); cerr == nil {
				if info, ierr := cons.Info(ctx); ierr == nil && info.NumPending == 0 && info.NumAckPending == 0 {
					stopConsume()
					break
				}
			}
		}
		if time.Now().After(waitDeadline) {
			stopConsume()
			t.Fatalf("timed out waiting for consumer drain (attempts=%d sync=%v)", dispatchAttempts.Load(), gotSync.Load())
		}
		time.Sleep(15 * time.Millisecond)
	}

	select {
	case err := <-done:
		if err != nil && !errors.Is(err, context.Canceled) {
			t.Fatalf("ConsumeHostCommands unexpected err: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatalf("timed out waiting for ConsumeHostCommands exit")
	}

	// Verify R1 JSON fields survived intact.
	if got, _ := syncPkgExpectedSHA.Load().(string); got != wantExpectedSHA {
		t.Fatalf("R1 SyncPackagesItem.ExpectedSHA256 = %q, want %q", got, wantExpectedSHA)
	}
	if got, _ := syncPkgActualSHA.Load().(string); got != wantActualSHA {
		t.Fatalf("R1 SyncPackagesItem.ActualSHA256 = %q, want %q", got, wantActualSHA)
	}

	// N1: Assert poison-pill was Term'd (never Nak-redelivered):
	// 3 stream messages (cmd-1, sync-1, bad-1) with exactly 1 intentional Nak on cmd-1
	// => NumPending=0, NumAckPending=0, NumRedelivered=0, Delivered.Consumer=4, AckFloor.Stream=3.
	cons, err := stream.Consumer(ctx, durableName)
	if err != nil {
		t.Fatalf("inspect consumer: %v", err)
	}
	info, err := cons.Info(ctx)
	if err != nil {
		t.Fatalf("consumer info: %v", err)
	}
	if info.NumPending != 0 || info.NumAckPending != 0 || info.NumRedelivered != 0 ||
		info.Delivered.Consumer != 4 || info.AckFloor.Stream != 3 {
		t.Fatalf("N1 poison-pill invariant violated: pending=%d ackPending=%d redelivered=%d delivered=%d ackFloor=%d (want 0,0,0,4,3)",
			info.NumPending, info.NumAckPending, info.NumRedelivered, info.Delivered.Consumer, info.AckFloor.Stream)
	}
}

// TestLiveRehearsalNATS runs an opt-in cross-host integration check against a live
// NATS JetStream rehearsal instance when STP_V2_LIVE_NATS_URL is set.
func TestLiveRehearsalNATS(t *testing.T) {
	liveURL := os.Getenv("STP_V2_LIVE_NATS_URL")
	if liveURL == "" {
		t.Skip("set STP_V2_LIVE_NATS_URL to run live NATS JetStream rehearsal test")
	}
	hostID := os.Getenv("STP_V2_LIVE_HOST_ID")
	if hostID == "" {
		hostID = "rehearsal-go-u2"
	}
	keepKeys := os.Getenv("STP_V2_LIVE_KEEP_KEYS") == "1"

	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()

	client, err := Connect(ctx, Config{
		URL:    liveURL,
		HostID: hostID,
		Auth:   AuthConfig{Token: os.Getenv("STP_V2_LIVE_NATS_TOKEN")},
	})
	if err != nil {
		t.Fatalf("live Connect: %v", err)
	}
	defer client.Close()

	if err := client.EnsureTopology(ctx, TopologyConfig{}); err != nil {
		t.Fatalf("live EnsureTopology: %v", err)
	}

	nowMs := time.Now().UnixMilli()
	caps := &agentv2.HostCapabilitiesSnapshot{
		HostId:       hostID,
		AgentVersion: "2.0.0-u2-rehearsal",
		PrivVersion:  "2.0.0-u2",
		Capabilities: []string{"adb_tcp_v2", "exec_runner", "zstd_objstore"},
		InstalledPackages: []*agentv2.PackageDigest{
			{Name: "monkey_setup", Version: "1.0.0", Kind: "script", Sha256: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
		},
		FlashKLaneLimit:  2,
		VbusSlotCount:    4,
		ReportedAtUnixMs: nowMs,
	}
	if _, err := client.PutHostCapabilities(ctx, caps); err != nil {
		t.Fatalf("live PutHostCapabilities: %v", err)
	}

	dev := &agentv2.DeviceTelemetryDelta{
		Serial:           "SER_REHEARSAL_GO_U2",
		HostId:           hostID,
		AdbState:         "device",
		BootCompleted:    true,
		Model:            "NX3_PRO",
		Product:          "nx3",
		BuildVersion:     "V2_REHEARSAL",
		Platform:         agentv2.DevicePlatform_DEVICE_PLATFORM_MTK,
		BatteryLevel:     90,
		TemperatureC:     31.5,
		DataFreeMb:       16384,
		UsbPath:          "1-2.1",
		ObservedAtUnixMs: nowMs,
	}
	snap := &agentv2.HostTelemetrySnapshot{
		HostId:           hostID,
		AgentInstanceId:  "inst-go-u2",
		CpuPercent:       8.5,
		MemoryPercent:    22.0,
		HddFreeGb:        400,
		ActiveJobs:       0,
		Devices:          []*agentv2.DeviceTelemetryDelta{dev},
		ObservedAtUnixMs: nowMs,
	}
	if _, err := client.PutHostPresence(ctx, snap); err != nil {
		t.Fatalf("live PutHostPresence: %v", err)
	}
	if _, err := client.PutDevicePresence(ctx, dev); err != nil {
		t.Fatalf("live PutDevicePresence: %v", err)
	}

	gotCaps, err := client.GetHostCapabilities(ctx, hostID)
	if err != nil || !proto.Equal(caps, gotCaps) {
		t.Fatalf("live GetHostCapabilities mismatch: got=%v err=%v", gotCaps, err)
	}
	gotHost, err := client.GetHostPresence(ctx, hostID)
	if err != nil || !proto.Equal(snap, gotHost) {
		t.Fatalf("live GetHostPresence mismatch: got=%v err=%v", gotHost, err)
	}

	if !keepKeys {
		if kv, err := client.kvBucket(ctx, KVHostCapabilities); err == nil {
			_ = kv.Purge(ctx, HostCapabilitiesKey(hostID))
		}
		if kv, err := client.kvBucket(ctx, KVDevicePresence); err == nil {
			_ = kv.Purge(ctx, HostPresenceKey(hostID))
			_ = kv.Purge(ctx, DevicePresenceKey(dev.GetSerial()))
		}
	}
}

func TestVerifyTopologyReadOnlyFailsWhenMissingAndSucceedsOnceProvisioned(t *testing.T) {
	ns := startEmbeddedNATS(t)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	client, err := Connect(ctx, Config{URL: ns.ClientURL(), HostID: "host-ro-1"})
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer client.Close()

	// 1. On an unprovisioned broker, VerifyTopology MUST fail closed AND must NOT create streams/KV.
	if err := client.VerifyTopology(ctx); err == nil {
		t.Fatalf("expected VerifyTopology to fail on empty JetStream broker")
	}
	if _, err := client.JetStream().Stream(ctx, StreamEvents); err == nil {
		t.Fatalf("VerifyTopology unexpectedly created %s stream!", StreamEvents)
	}
	if _, err := client.JetStream().KeyValue(ctx, KVHostCapabilities); err == nil {
		t.Fatalf("VerifyTopology unexpectedly created %s KV bucket!", KVHostCapabilities)
	}

	// 2. Once control plane provisions topology, VerifyTopology succeeds and warms KV cache.
	if err := client.EnsureTopology(ctx, TopologyConfig{StreamMaxBytes: 32 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}
	roClient, err := Connect(ctx, Config{URL: ns.ClientURL(), HostID: "host-ro-2"})
	if err != nil {
		t.Fatalf("Connect(ro2): %v", err)
	}
	defer roClient.Close()
	if err := roClient.VerifyTopology(ctx); err != nil {
		t.Fatalf("VerifyTopology after EnsureTopology failed: %v", err)
	}

	// 3. Verify HostReleaseEventSubject conforms to STP_EVENTS `stp.events.>` filter.
	if got := HostReleaseEventSubject("host.01"); got != "stp.events.host.release.host=2E01" {
		t.Fatalf("HostReleaseEventSubject = %q, want stp.events.host.release.host=2E01", got)
	}
}

func TestConsumeHostCommandsSlowHandlerDoesNotRedeliverQueuedMessage(t *testing.T) {
	ns := startEmbeddedNATS(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	client, err := Connect(ctx, Config{URL: ns.ClientURL(), HostID: "host-r3-slow"})
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer client.Close()
	if err := client.EnsureTopology(ctx, TopologyConfig{StreamMaxBytes: 32 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	// Publish slow-cmd followed immediately by fast-cmd BEFORE starting consumer.
	publishCmd := func(id string, jobID int64) {
		raw, _ := proto.Marshal(&agentv2.Envelope{
			SchemaVersion: 2,
			Payload: &agentv2.Envelope_StageDispatch{
				StageDispatch: &agentv2.StageDispatchCommand{
					CommandId:         id,
					JobId:             jobID,
					HostId:            "host-r3-slow",
					DeviceSerial:      "SER-R3",
					ExecutionEpoch:    1,
					LeaseFencingToken: 1,
				},
			},
		})
		if _, err := client.JetStream().Publish(ctx, HostCommandSubject("host-r3-slow", "dispatch"), raw, jetstream.WithMsgID(id)); err != nil {
			t.Fatalf("publish %s: %v", id, err)
		}
	}
	publishCmd("slow-cmd", 1)
	publishCmd("fast-cmd", 2)

	const durableName = "test_r3_no_prefetch_redeliver"
	consumeCtx, stopConsume := context.WithCancel(ctx)
	var slowDeliveries, fastDeliveries atomic.Uint64
	var seenCount atomic.Int32
	done := make(chan error, 1)
	go func() {
		done <- client.ConsumeHostCommandsWithOptions(consumeCtx, CommandConsumeOptions{
			HostID:             "host-r3-slow",
			DurableName:        durableName,
			AckWait:            400 * time.Millisecond,
			InProgressInterval: 100 * time.Millisecond,
			FetchMaxWait:       100 * time.Millisecond,
		}, func(_ context.Context, cmd ReceivedCommand) CommandOutcome {
			cid := cmd.Envelope.GetStageDispatch().GetCommandId()
			switch cid {
			case "slow-cmd":
				slowDeliveries.Store(cmd.NumDelivered)
				// Exceed AckWait (400ms) while protected by InProgress() heartbeats.
				time.Sleep(750 * time.Millisecond)
			case "fast-cmd":
				fastDeliveries.Store(cmd.NumDelivered)
			}
			if seenCount.Add(1) >= 2 {
				stopConsume()
			}
			return CommandOutcome{Disposition: CommandAck}
		})
	}()

	select {
	case err := <-done:
		if err != nil && !errors.Is(err, context.Canceled) {
			t.Fatalf("ConsumeHostCommandsWithOptions err: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("timed out waiting for slow+fast commands")
	}

	if slowDeliveries.Load() != 1 || fastDeliveries.Load() != 1 {
		t.Fatalf("R3 regression: expected NumDelivered=1 for both commands, got slow=%d fast=%d", slowDeliveries.Load(), fastDeliveries.Load())
	}
	stream, err := client.JetStream().Stream(ctx, StreamCommands)
	if err != nil {
		t.Fatalf("Stream: %v", err)
	}
	cons, err := stream.Consumer(ctx, durableName)
	if err != nil {
		t.Fatalf("Consumer: %v", err)
	}
	info, err := cons.Info(ctx)
	if err != nil {
		t.Fatalf("Consumer.Info: %v", err)
	}
	if info.NumAckPending != 0 || info.Delivered.Stream != 2 {
		t.Fatalf("R3 regression: unexpected consumer state NumAckPending=%d Delivered.Stream=%d (want 0 and 2)", info.NumAckPending, info.Delivered.Stream)
	}
}

func TestConsumeHostCommandsSurvivesNATSBrokerRestart(t *testing.T) {
	// Reserve a fixed local port and persistent JetStream StoreDir so we can
	// stop and restart the embedded NATS broker mid-flight (exact R6 scenario).
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen free port: %v", err)
	}
	port := ln.Addr().(*net.TCPAddr).Port
	_ = ln.Close()
	storeDir := t.TempDir()

	startServer := func() *server.Server {
		srv, err := server.NewServer(&server.Options{
			Host:      "127.0.0.1",
			Port:      port,
			JetStream: true,
			StoreDir:  storeDir,
			NoLog:     true,
			NoSigs:    true,
		})
		if err != nil {
			t.Fatalf("NewServer: %v", err)
		}
		go srv.Start()
		if !srv.ReadyForConnections(5 * time.Second) {
			t.Fatalf("embedded NATS did not become ready on port %d", port)
		}
		return srv
	}

	srv1 := startServer()
	var activeSrv atomic.Pointer[server.Server]
	activeSrv.Store(srv1)
	t.Cleanup(func() {
		if s := activeSrv.Load(); s != nil {
			s.Shutdown()
			s.WaitForShutdown()
		}
	})

	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()

	client, err := Connect(ctx, Config{
		URL:           fmt.Sprintf("nats://127.0.0.1:%d", port),
		HostID:        "host-r6-restart",
		ReconnectWait: 50 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer client.Close()
	if err := client.EnsureTopology(ctx, TopologyConfig{StreamMaxBytes: 32 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	publishCmd := func(id string, jobID int64) {
		raw, _ := proto.Marshal(&agentv2.Envelope{
			SchemaVersion: 2,
			Payload: &agentv2.Envelope_StageDispatch{
				StageDispatch: &agentv2.StageDispatchCommand{
					CommandId:         id,
					JobId:             jobID,
					HostId:            "host-r6-restart",
					DeviceSerial:      "SER-R6",
					ExecutionEpoch:    1,
					LeaseFencingToken: 1,
				},
			},
		})
		if _, err := client.JetStream().Publish(ctx, HostCommandSubject("host-r6-restart", "dispatch"), raw, jetstream.WithMsgID(id)); err != nil {
			t.Fatalf("publish %s: %v", id, err)
		}
	}

	gotIDs := make(chan string, 4)
	consumeCtx, stopConsume := context.WithCancel(ctx)
	defer stopConsume()
	consumeDone := make(chan error, 1)
	go func() {
		consumeDone <- client.ConsumeHostCommandsWithOptions(consumeCtx, CommandConsumeOptions{
			HostID:       "host-r6-restart",
			DurableName:  "test_r6_restart_survival",
			FetchMaxWait: 2 * time.Second,
		}, func(_ context.Context, cmd ReceivedCommand) CommandOutcome {
			if d := cmd.Envelope.GetStageDispatch(); d != nil {
				gotIDs <- d.GetCommandId()
			}
			return CommandOutcome{Disposition: CommandAck}
		})
	}()

	// 1. Verify command delivery BEFORE broker shutdown.
	publishCmd("before-restart", 101)
	select {
	case id := <-gotIDs:
		if id != "before-restart" {
			t.Fatalf("got %q before restart, want before-restart", id)
		}
	case err := <-consumeDone:
		t.Fatalf("consumer exited prematurely before restart: %v", err)
	case <-time.After(3 * time.Second):
		t.Fatalf("timed out waiting for before-restart command")
	}

	// Allow the consumer loop to enter an active in-flight Fetch(1) before shutting down the broker,
	// ensuring broker shutdown delivers a real mid-Fetch batch.Error() ("nats: server shutdown").
	time.Sleep(50 * time.Millisecond)

	// 2. Shut down the NATS broker for 250ms; consumer MUST stay alive during disconnect!
	srv1.Shutdown()
	srv1.WaitForShutdown()
	activeSrv.Store(nil)

	select {
	case err := <-consumeDone:
		t.Fatalf("R6 regression: consumer died during 250ms NATS broker shutdown: %v", err)
	case <-time.After(250 * time.Millisecond):
	}

	// 3. Restart the NATS broker on the same port/StoreDir and wait for auto-reconnect.
	srv2 := startServer()
	activeSrv.Store(srv2)

	deadline := time.Now().Add(5 * time.Second)
	for !client.IsConnected() && time.Now().Before(deadline) {
		time.Sleep(25 * time.Millisecond)
	}
	if !client.IsConnected() {
		t.Fatalf("client did not reconnect after NATS broker restart")
	}

	// 4. Publish a new command AFTER restart; the SAME running consumer MUST receive it!
	publishCmd("after-restart", 102)
	select {
	case id := <-gotIDs:
		if id != "after-restart" {
			t.Fatalf("got %q after restart, want after-restart", id)
		}
	case err := <-consumeDone:
		t.Fatalf("R6 regression: consumer exited after NATS restart: %v", err)
	case <-time.After(8 * time.Second):
		t.Fatalf("R6 regression: consumer did not resume delivering commands after NATS restart")
	}

	// 5. Permanently closing the client connection during an active in-flight Fetch(1)
	//    MUST wake closedCh and terminate the consumer promptly without waiting FetchMaxWait+1s (R7).
	time.Sleep(50 * time.Millisecond)
	closeStart := time.Now()
	client.Close()
	select {
	case err := <-consumeDone:
		if !errors.Is(err, nats.ErrConnectionClosed) {
			t.Fatalf("expected nats.ErrConnectionClosed after client.Close(), got %v", err)
		}
		if elapsed := time.Since(closeStart); elapsed > time.Second {
			t.Fatalf("R7 regression: consumer waited %v after client.Close() (should wake immediately via closedCh)", elapsed)
		}
	case <-time.After(3 * time.Second):
		t.Fatalf("consumer did not exit after permanent client.Close()")
	}
}

func TestJobCustom4CKeyAndPutJobCustom4CIsolatedFromJobWildcard(t *testing.T) {
	if got := JobCustom4CKey(101); got != "job4c.101" {
		t.Fatalf("JobCustom4CKey(101) = %q, want job4c.101", got)
	}
	if JobCustom4CKey(7) == JobProgressKey(7) {
		t.Fatalf("JobCustom4CKey collides with JobProgressKey: %q", JobCustom4CKey(7))
	}

	ns := startEmbeddedNATS(t)
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()

	client, err := Connect(ctx, Config{URL: ns.ClientURL(), HostID: "host-job4c-kv"})
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer client.Close()
	if err := client.EnsureTopology(ctx, TopologyConfig{StreamMaxBytes: 32 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	if _, err := client.PutJobCustom4C(ctx, 0, []byte("{}")); err == nil {
		t.Fatal("PutJobCustom4C must reject job_id=0")
	}
	if _, err := client.PutJobCustom4C(ctx, -5, []byte("{}")); err == nil {
		t.Fatal("PutJobCustom4C must reject negative job_id")
	}
	if _, err := client.PutJobCustom4C(ctx, 101, nil); err == nil {
		t.Fatal("PutJobCustom4C must reject empty payload")
	}

	kv, err := client.kvBucket(ctx, KVJobProgress)
	if err != nil {
		t.Fatalf("kvBucket: %v", err)
	}
	watcher, err := kv.Watch(ctx, "job.*")
	if err != nil {
		t.Fatalf("kv.Watch(job.*): %v", err)
	}
	defer watcher.Stop()
	// Drain initial sync sentinel so subsequent reads are strictly live events.
	for {
		select {
		case entry, ok := <-watcher.Updates():
			if !ok {
				t.Fatal("job.* watcher closed during initial sync")
			}
			if entry == nil {
				goto initialDone
			}
		case <-ctx.Done():
			t.Fatal("timed out waiting for job.* initial sync sentinel")
		}
	}

initialDone:
	jsonV1 := []byte(`{"job_id":101,"execution_epoch":1,"ticks":1,"errors":0}`)
	rev1, err := client.PutJobCustom4C(ctx, 101, jsonV1)
	if err != nil || rev1 == 0 {
		t.Fatalf("PutJobCustom4C v1: rev=%d err=%v", rev1, err)
	}
	jsonV2 := []byte(`{"job_id":101,"execution_epoch":1,"ticks":2,"errors":0}`)
	rev2, err := client.PutJobCustom4C(ctx, 101, jsonV2)
	if err != nil || rev2 <= rev1 {
		t.Fatalf("PutJobCustom4C v2 must return higher monotonic revision: rev1=%d rev2=%d err=%v", rev1, rev2, err)
	}

	// Write a real protobuf job.101 AFTER job4c.101 on the SAME connection.
	// JetStream KV preserves per-connection order to watchers, so observing job.101
	// on a job.* watcher proves job4c.101 was never matched by job.*.
	progEv := &agentv2.StageProgressEvent{
		JobId: 101, Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR,
		Outcome: agentv2.StageExecutionOutcome_STAGE_OUTCOME_SUCCEEDED, EmittedAtUnixMs: 1767225600000,
	}
	if _, err := client.PutJobProgress(ctx, progEv); err != nil {
		t.Fatalf("PutJobProgress: %v", err)
	}

	sawJobProgress := false
	for !sawJobProgress {
		select {
		case entry, ok := <-watcher.Updates():
			if !ok || entry == nil {
				continue
			}
			if entry.Key() == JobCustom4CKey(101) {
				t.Fatalf("job4c key %q was delivered to job.* watcher", entry.Key())
			}
			if entry.Key() == JobProgressKey(101) {
				sawJobProgress = true
			}
		case <-time.After(3 * time.Second):
			t.Fatal("timed out waiting for job.101 on job.* watcher")
		}
	}

	// Direct Get verifies raw JSON round-trip and monotonic latest value.
	entry, err := kv.Get(ctx, JobCustom4CKey(101))
	if err != nil {
		t.Fatalf("kv.Get(job4c.101): %v", err)
	}
	if string(entry.Value()) != string(jsonV2) || entry.Revision() != rev2 {
		t.Fatalf("job4c.101 stored = %s rev=%d, want %s rev=%d", string(entry.Value()), entry.Revision(), string(jsonV2), rev2)
	}

	jobEntry, err := kv.Get(ctx, JobProgressKey(101))
	if err != nil {
		t.Fatalf("kv.Get(job.101): %v", err)
	}
	var gotProg agentv2.StageProgressEvent
	if err := proto.Unmarshal(jobEntry.Value(), &gotProg); err != nil || gotProg.GetStage() != agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR {
		t.Fatalf("job.101 protobuf snapshot corrupted: %+v err=%v", &gotProg, err)
	}

	// Closed client surfaces KV error cleanly rather than panicking.
	client.Close()
	if _, err := client.PutJobCustom4C(context.Background(), 102, jsonV1); err == nil {
		t.Fatal("PutJobCustom4C on closed NATS client must return error")
	}
}
