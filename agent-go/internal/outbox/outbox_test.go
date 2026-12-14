package outbox

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats.go/jetstream"
)

func sampleCompletion(id string, jobID int64) *agentv2.JobCompletionReport {
	return &agentv2.JobCompletionReport{
		CompletionId:      id,
		PlanRunId:         1001,
		RootPlanRunId:     1000,
		JobId:             jobID,
		HostId:            "host-ob-01",
		DeviceSerial:      "SER01",
		ExecutionEpoch:    2,
		LeaseFencingToken: 42,
		TerminalStatus:    agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED,
		TerminationReason: "completed",
		TeardownStatus:    "clean",
		DisarmResults: []*agentv2.FamilyDisarmResult{
			{
				ObligationFamily: "monkey",
				Result:           agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED,
				ProbeEvidence:    "pid_gone",
			},
		},
		LogStreamFinalSeq:  5,
		LogOccurrenceCount: 5,
		LogStreamComplete:  true,
		HasLaunchReceipt:   true,
	}
}

func TestStoreCrashPersistenceIdempotencyAndAckFencing(t *testing.T) {
	dir := t.TempDir()
	store, err := Open(dir)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}

	// Reject path-traversal completion_id.
	bad := sampleCompletion("../evil", 5001)
	if _, err := store.Enqueue(bad); !errors.Is(err, ErrInvalidReport) {
		t.Fatalf("expected ErrInvalidReport on traversal completion_id, got %v", err)
	}

	rep := sampleCompletion("comp-5001-e2", 5001)
	saved, err := store.Enqueue(rep)
	if err != nil {
		t.Fatalf("Enqueue: %v", err)
	}
	if len(saved.GetTerminalPayloadDigest()) != 64 {
		t.Fatalf("expected 64-char sha256 digest, got %q", saved.GetTerminalPayloadDigest())
	}

	// Re-enqueue identical payload must be idempotent.
	if _, err := store.Enqueue(rep); err != nil {
		t.Fatalf("idempotent Enqueue failed: %v", err)
	}

	// Conflicting payload under same completion_id must return ErrPayloadConflict.
	conflict := sampleCompletion("comp-5001-e2", 5001)
	conflict.TerminalStatus = agentv2.JobTerminalStatus_JOB_TERMINAL_FAILED
	if _, err := store.Enqueue(conflict); !errors.Is(err, ErrPayloadConflict) {
		t.Fatalf("expected ErrPayloadConflict, got %v", err)
	}

	// Simulate crash + process restart by opening a brand new Store on the same directory.
	reloaded, err := Open(dir)
	if err != nil {
		t.Fatalf("Open(reloaded): %v", err)
	}
	if reloaded.Len() != 1 || reloaded.Pending()[0].GetTerminalPayloadDigest() != saved.GetTerminalPayloadDigest() {
		t.Fatalf("reloaded outbox mismatch: len=%d", reloaded.Len())
	}

	// Non-terminal ACKs (UNSPECIFIED & RETRYABLE_ERROR) must NOT delete disk state.
	for _, nonTerm := range []agentv2.TerminalAckStatus{
		agentv2.TerminalAckStatus_TERMINAL_ACK_UNSPECIFIED,
		agentv2.TerminalAckStatus_TERMINAL_ACK_RETRYABLE_ERROR,
	} {
		if settled, err := reloaded.ApplyAck(&agentv2.JobCompletionAck{
			CompletionId:      "comp-5001-e2",
			JobId:             5001,
			ExecutionEpoch:    2,
			LeaseFencingToken: 42,
			AckStatus:         nonTerm,
		}); settled || !errors.Is(err, ErrNonTerminalAck) {
			t.Fatalf("expected ErrNonTerminalAck for %v, got (%v, %v)", nonTerm, settled, err)
		}
	}
	if reloaded.Len() != 1 {
		t.Fatalf("entry must remain after non-terminal acks")
	}

	// Fencing mismatch must NOT delete disk state.
	if settled, err := reloaded.ApplyAck(&agentv2.JobCompletionAck{
		CompletionId:      "comp-5001-e2",
		JobId:             5001,
		ExecutionEpoch:    1, // stale epoch mismatch
		LeaseFencingToken: 42,
		AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
	}); settled || !errors.Is(err, ErrAckFencingMismatch) {
		t.Fatalf("expected ErrAckFencingMismatch, got (%v, %v)", settled, err)
	}
	if reloaded.Len() != 1 {
		t.Fatalf("entry must remain after fencing mismatch ack")
	}

	// All 4 ADR-0073 D5.2 terminal ACK statuses must settle & delete persisted file.
	for i, status := range []agentv2.TerminalAckStatus{
		agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
		agentv2.TerminalAckStatus_TERMINAL_ACK_IDEMPOTENT_DUPLICATE,
		agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
		agentv2.TerminalAckStatus_TERMINAL_ACK_PAYLOAD_CONFLICT,
	} {
		cid := "comp-term-" + string(rune('a'+i))
		if i == 0 {
			cid = "comp-5001-e2"
		} else {
			if _, err := reloaded.Enqueue(sampleCompletion(cid, int64(5001+i))); err != nil {
				t.Fatalf("Enqueue(%s): %v", cid, err)
			}
		}
		settled, err := reloaded.ApplyAck(&agentv2.JobCompletionAck{
			CompletionId:      cid,
			JobId:             int64(5001 + i),
			ExecutionEpoch:    2,
			LeaseFencingToken: 42,
			AckStatus:         status,
		})
		if !settled || err != nil {
			t.Fatalf("ApplyAck(%v) = (%v, %v), want (true, nil)", status, settled, err)
		}
	}
	if reloaded.Len() != 0 {
		t.Fatalf("expected empty outbox after settling all entries, got %d", reloaded.Len())
	}
}

type flakyPublisher struct {
	failFirst int32
	attempts  atomic.Int32
	mu        sync.Mutex
	seen      []*agentv2.JobCompletionReport
}

func (f *flakyPublisher) PublishEventEnvelope(
	_ context.Context,
	_ string,
	_ string,
	env *agentv2.Envelope,
) (*jetstream.PubAck, error) {
	n := f.attempts.Add(1)
	if n <= f.failFirst {
		return nil, errors.New("simulated transient NATS disconnect")
	}
	f.mu.Lock()
	f.seen = append(f.seen, env.GetJobCompletionReport())
	f.mu.Unlock()
	return &jetstream.PubAck{Stream: "STP_EVENTS", Sequence: uint64(n)}, nil
}

func TestDispatcherRetriesUntilTerminalAck(t *testing.T) {
	store, err := Open(t.TempDir())
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	pub := &flakyPublisher{failFirst: 2}
	disp, err := NewDispatcher(store, pub, DispatcherConfig{
		InitialRetry: 15 * time.Millisecond,
		MaxRetry:     40 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewDispatcher: %v", err)
	}

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		done <- disp.Run(ctx)
	}()

	if _, err := disp.EnqueueAndNotify(sampleCompletion("comp-retry-1", 6001)); err != nil {
		t.Fatalf("EnqueueAndNotify: %v", err)
	}

	// Wait until attempt #3 succeeds.
	deadline := time.Now().Add(3 * time.Second)
	for pub.attempts.Load() < 3 {
		if time.Now().After(deadline) {
			cancel()
			t.Fatalf("timed out waiting for retry delivery, attempts=%d", pub.attempts.Load())
		}
		time.Sleep(10 * time.Millisecond)
	}

	// Settle via terminal ACK and verify outbox clears cleanly.
	settled, err := store.ApplyAck(&agentv2.JobCompletionAck{
		CompletionId:      "comp-retry-1",
		JobId:             6001,
		ExecutionEpoch:    2,
		LeaseFencingToken: 42,
		AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
	})
	if !settled || err != nil {
		cancel()
		t.Fatalf("ApplyAck: (%v, %v)", settled, err)
	}

	cancel()
	if err := <-done; err != nil && !errors.Is(err, context.Canceled) {
		t.Fatalf("Dispatcher.Run exit err = %v", err)
	}
	if store.Len() != 0 {
		t.Fatalf("expected store.Len() == 0")
	}
}
