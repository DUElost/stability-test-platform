package natsclient

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats.go/jetstream"
	"google.golang.org/protobuf/proto"
)

func publishTestEnvelope(t *testing.T, ctx context.Context, client *Client, subject, msgID string, env *agentv2.Envelope) {
	t.Helper()
	raw, err := proto.Marshal(env)
	if err != nil {
		t.Fatalf("marshal %s: %v", msgID, err)
	}
	if _, err := client.JetStream().Publish(ctx, subject, raw, jetstream.WithMsgID(msgID)); err != nil {
		t.Fatalf("publish %s: %v", msgID, err)
	}
}

// TestConsumeHostCommandsSlowPathIsolationAndFastOrdering proves the M3 contract:
// slow STP_COMMANDS (sync_packages / RepresentativeUploadGrant / AgentReleaseNotice)
// never block the ordered fast path (StageDispatch / AbortCommand / JobCompletionAck /
// JobResumeResponse), fast commands are processed strictly in stream order, and the
// slow message keeps its InProgress() heartbeat while blocking.
func TestConsumeHostCommandsSlowPathIsolationAndFastOrdering(t *testing.T) {
	ns := startEmbeddedNATS(t)
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()

	client, err := Connect(ctx, Config{URL: ns.ClientURL(), HostID: "host-slow-iso"})
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer client.Close()
	if err := client.EnsureTopology(ctx, TopologyConfig{StreamMaxBytes: 32 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	const hostID = "host-slow-iso"
	syncPayload := []byte(`{"command":"sync_packages","emitted_at_unix_ms":1,"host_id":"host-slow-iso","packages":[{"name":"flash_firmware","version":"1.4.2","expected_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}],"plan_run_id":101}`)
	if _, err := client.JetStream().Publish(ctx, HostCommandSubject(hostID, "sync_packages"), syncPayload, jetstream.WithMsgID("slow-sync-1")); err != nil {
		t.Fatalf("publish sync_packages: %v", err)
	}
	publishTestEnvelope(t, ctx, client, HostCommandSubject(hostID, "dispatch"), "disp-9001", &agentv2.Envelope{
		SchemaVersion: 2,
		Payload: &agentv2.Envelope_StageDispatch{StageDispatch: &agentv2.StageDispatchCommand{
			CommandId: "disp-9001", JobId: 9001, HostId: hostID, DeviceSerial: "SER-9001",
			ExecutionEpoch: 1, LeaseFencingToken: 1,
		}},
	})
	publishTestEnvelope(t, ctx, client, HostCommandSubject(hostID, "abort"), "abort-9001", &agentv2.Envelope{
		SchemaVersion: 2,
		Payload: &agentv2.Envelope_AbortCommand{AbortCommand: &agentv2.AbortCommand{
			JobId: 9001, ExecutionEpoch: 1, LeaseFencingToken: 1, Force: true,
		}},
	})
	publishTestEnvelope(t, ctx, client, HostCommandSubject(hostID, "ack"), "ack-9001", &agentv2.Envelope{
		SchemaVersion: 2,
		Payload: &agentv2.Envelope_JobCompletionAck{JobCompletionAck: &agentv2.JobCompletionAck{
			CompletionId: "comp-9001", JobId: 9001, ExecutionEpoch: 1, LeaseFencingToken: 1,
			AckStatus: agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED, LeaseDisposition: "released",
		}},
	})

	const durableName = "test_slow_path_isolation"
	consumeCtx, stopConsume := context.WithCancel(ctx)
	slowStarted := make(chan struct{})
	slowRelease := make(chan struct{})
	var slowReleaseOnce sync.Once
	releaseSlow := func() { slowReleaseOnce.Do(func() { close(slowRelease) }) }
	defer releaseSlow()
	fastDone := make(chan struct{}, 1)

	var (
		orderMu sync.Mutex
		order   []string
	)
	var slowCalls atomic.Int32
	var slowDeliveries atomic.Uint64

	handler := func(_ context.Context, cmd ReceivedCommand) CommandOutcome {
		if cmd.SyncPackages != nil {
			slowCalls.Add(1)
			if cmd.NumDelivered > slowDeliveries.Load() {
				slowDeliveries.Store(cmd.NumDelivered)
			}
			select {
			case <-slowStarted:
			default:
				close(slowStarted)
			}
			<-slowRelease
			return CommandOutcome{Disposition: CommandAck}
		}
		if cmd.Envelope == nil {
			return CommandOutcome{Disposition: CommandTerm}
		}
		switch p := cmd.Envelope.Payload.(type) {
		case *agentv2.Envelope_StageDispatch:
			orderMu.Lock()
			order = append(order, "dispatch:"+p.StageDispatch.GetCommandId())
			orderMu.Unlock()
		case *agentv2.Envelope_AbortCommand:
			orderMu.Lock()
			order = append(order, "abort")
			orderMu.Unlock()
		case *agentv2.Envelope_JobCompletionAck:
			orderMu.Lock()
			order = append(order, "ack")
			orderMu.Unlock()
			select {
			case fastDone <- struct{}{}:
			default:
			}
		}
		return CommandOutcome{Disposition: CommandAck}
	}

	done := make(chan error, 1)
	go func() {
		done <- client.ConsumeHostCommandsWithOptions(consumeCtx, CommandConsumeOptions{
			HostID:             hostID,
			DurableName:        durableName,
			AckWait:            250 * time.Millisecond,
			InProgressInterval: 50 * time.Millisecond,
			FetchMaxWait:       100 * time.Millisecond,
		}, handler)
	}()
	var waitOnce sync.Once
	var waitErr error
	waitConsumer := func() error {
		waitOnce.Do(func() {
			select {
			case waitErr = <-done:
			case <-time.After(3 * time.Second):
				waitErr = errors.New("timed out waiting for consumer exit")
			}
		})
		return waitErr
	}
	defer func() {
		releaseSlow()
		stopConsume()
		_ = waitConsumer()
	}()

	select {
	case <-slowStarted:
	case <-time.After(3 * time.Second):
		t.Fatalf("slow sync_packages handler never started")
	}

	// Fast-path commands published after the blocked slow command must still be
	// delivered and executed while the slow handler holds its barrier.
	select {
	case <-fastDone:
	case <-time.After(time.Second):
		t.Fatalf("fast-path commands were blocked behind slow sync_packages (head-of-line blocking)")
	}
	orderMu.Lock()
	gotOrder := append([]string(nil), order...)
	orderMu.Unlock()
	wantOrder := []string{"dispatch:disp-9001", "abort", "ack"}
	if len(gotOrder) != len(wantOrder) {
		t.Fatalf("fast-path order = %v, want %v", gotOrder, wantOrder)
	}
	for i := range wantOrder {
		if gotOrder[i] != wantOrder[i] {
			t.Fatalf("fast-path order = %v, want %v", gotOrder, wantOrder)
		}
	}

	// Hold the slow handler beyond AckWait (250ms) under InProgress() heartbeats:
	// the slow message must not be redelivered while queued/running.
	time.Sleep(400 * time.Millisecond)
	releaseSlow()

	stream, err := client.JetStream().Stream(ctx, StreamCommands)
	if err != nil {
		t.Fatalf("Stream: %v", err)
	}
	cons, err := stream.Consumer(ctx, durableName)
	if err != nil {
		t.Fatalf("Consumer: %v", err)
	}
	deadline := time.Now().Add(3 * time.Second)
	for {
		info, ierr := cons.Info(ctx)
		if ierr == nil && info.NumPending == 0 && info.NumAckPending == 0 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for slow command ack: err=%v", ierr)
		}
		time.Sleep(20 * time.Millisecond)
	}
	if slowCalls.Load() != 1 || slowDeliveries.Load() != 1 {
		t.Fatalf("slow command redelivered while protected by InProgress heartbeat: calls=%d maxDelivered=%d", slowCalls.Load(), slowDeliveries.Load())
	}
	stopConsume()
	if err := waitConsumer(); err != nil && !errors.Is(err, context.Canceled) {
		t.Fatalf("ConsumeHostCommandsWithOptions exit err=%v", err)
	}
}

// TestConsumeHostCommandsShutdownNaksUnfinishedSlowCommand proves shutdown
// never prematurely ACKs an unfinished slow message: the handler returns Ack
// after ctx cancellation, yet the consumer must Nak it so a restarted daemon
// re-executes the slow command.
func TestConsumeHostCommandsShutdownNaksUnfinishedSlowCommand(t *testing.T) {
	ns := startEmbeddedNATS(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	client, err := Connect(ctx, Config{URL: ns.ClientURL(), HostID: "host-slow-nak"})
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer client.Close()
	if err := client.EnsureTopology(ctx, TopologyConfig{StreamMaxBytes: 32 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	const hostID = "host-slow-nak"
	const durableName = "test_slow_shutdown_nak"
	syncPayload := []byte(`{"command":"sync_packages","emitted_at_unix_ms":1,"host_id":"host-slow-nak","packages":[{"name":"flash_firmware","version":"1.4.2","expected_sha256":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}],"plan_run_id":202}`)
	if _, err := client.JetStream().Publish(ctx, HostCommandSubject(hostID, "sync_packages"), syncPayload, jetstream.WithMsgID("slow-shutdown-1")); err != nil {
		t.Fatalf("publish sync_packages: %v", err)
	}

	consumeCtx, stopConsume := context.WithCancel(ctx)
	started := make(chan struct{})
	handler := func(hctx context.Context, cmd ReceivedCommand) CommandOutcome {
		if cmd.SyncPackages != nil {
			close(started)
			<-hctx.Done()
			// Adversarial handler: returns Ack even though shutdown canceled it.
			return CommandOutcome{Disposition: CommandAck}
		}
		return CommandOutcome{Disposition: CommandAck}
	}

	done := make(chan error, 1)
	go func() {
		done <- client.ConsumeHostCommandsWithOptions(consumeCtx, CommandConsumeOptions{
			HostID:             hostID,
			DurableName:        durableName,
			AckWait:            10 * time.Second,
			InProgressInterval: 50 * time.Millisecond,
			FetchMaxWait:       100 * time.Millisecond,
		}, handler)
	}()

	select {
	case <-started:
	case <-time.After(3 * time.Second):
		t.Fatalf("slow handler never started")
	}
	stopConsume()
	select {
	case err := <-done:
		if err != nil && !errors.Is(err, context.Canceled) {
			t.Fatalf("ConsumeHostCommandsWithOptions exit err=%v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatalf("consumer did not exit after shutdown")
	}

	// Give the broker a brief moment to process the shutdown Ack/Nak frame.
	time.Sleep(200 * time.Millisecond)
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
	if info.AckFloor.Stream != 0 {
		t.Fatalf("shutdown prematurely ACKed unfinished slow command: ackFloor=%d (want 0)", info.AckFloor.Stream)
	}

	// A restarted consumer on the SAME durable must receive the message again
	// promptly (Nak), even though AckWait is 10s: proves shutdown Nak'd instead
	// of Acking or merely leaving it unacked until AckWait expiry.
	replayCtx, stopReplay := context.WithCancel(ctx)
	replayed := make(chan uint64, 1)
	replayDone := make(chan error, 1)
	go func() {
		replayDone <- client.ConsumeHostCommandsWithOptions(replayCtx, CommandConsumeOptions{
			HostID:             hostID,
			DurableName:        durableName,
			AckWait:            10 * time.Second,
			InProgressInterval: 50 * time.Millisecond,
			FetchMaxWait:       100 * time.Millisecond,
		}, func(_ context.Context, cmd ReceivedCommand) CommandOutcome {
			if cmd.SyncPackages != nil {
				select {
				case replayed <- cmd.NumDelivered:
				default:
				}
			}
			return CommandOutcome{Disposition: CommandAck}
		})
	}()
	select {
	case numDelivered := <-replayed:
		if numDelivered < 2 {
			t.Fatalf("expected redelivered slow command NumDelivered>=2, got %d", numDelivered)
		}
	case <-time.After(2 * time.Second):
		stopReplay()
		t.Fatalf("restarted consumer did not receive Nak'd slow command (shutdown likely Acked it)")
	}
	stopReplay()
	select {
	case err := <-replayDone:
		if err != nil && !errors.Is(err, context.Canceled) {
			t.Fatalf("replay consumer exit err=%v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatalf("replay consumer did not exit")
	}
}
