package outbox

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"sync/atomic"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats.go/jetstream"
)

const (
	DefaultInitialRetry = 500 * time.Millisecond
	DefaultMaxRetry     = 15 * time.Second
)

// EnvelopePublisher is the narrow subset of *natsclient.Client required by Dispatcher.
type EnvelopePublisher interface {
	PublishEventEnvelope(
		ctx context.Context,
		subject string,
		msgID string,
		env *agentv2.Envelope,
	) (*jetstream.PubAck, error)
}

// DispatcherConfig configures outbox retry scheduling.
type DispatcherConfig struct {
	InitialRetry time.Duration
	MaxRetry     time.Duration
	OnError      func(completionID string, err error)
}

// Dispatcher continuously replays persisted JobCompletionReport records to
// JetStream `STP_EVENTS` until each entry is settled by ApplyAck.
type Dispatcher struct {
	store     *Store
	pub       EnvelopePublisher
	cfg       DispatcherConfig
	notify    chan struct{}
	bootNonce string
	attempts  atomic.Uint64
}

// NewDispatcher creates a Dispatcher bound to store and pub.
func NewDispatcher(store *Store, pub EnvelopePublisher, cfg DispatcherConfig) (*Dispatcher, error) {
	if store == nil {
		return nil, errors.New("outbox: nil Store")
	}
	if pub == nil {
		return nil, errors.New("outbox: nil EnvelopePublisher")
	}
	if cfg.InitialRetry <= 0 {
		cfg.InitialRetry = DefaultInitialRetry
	}
	if cfg.MaxRetry <= 0 {
		cfg.MaxRetry = DefaultMaxRetry
	}
	if cfg.MaxRetry < cfg.InitialRetry {
		cfg.MaxRetry = cfg.InitialRetry
	}
	var nonceBytes [4]byte
	_, _ = rand.Read(nonceBytes[:])
	return &Dispatcher{
		store:     store,
		pub:       pub,
		cfg:       cfg,
		notify:    make(chan struct{}, 1),
		bootNonce: hex.EncodeToString(nonceBytes[:]),
	}, nil
}

// Notify wakes the background Run loop immediately after a new report is enqueued.
func (d *Dispatcher) Notify() {
	select {
	case d.notify <- struct{}{}:
	default:
	}
}

// EnqueueAndNotify atomically persists rep and wakes the publisher loop.
func (d *Dispatcher) EnqueueAndNotify(rep *agentv2.JobCompletionReport) (*agentv2.JobCompletionReport, error) {
	saved, err := d.store.Enqueue(rep)
	if err != nil {
		return nil, err
	}
	d.Notify()
	return saved, nil
}

// FlushOnce attempts one delivery pass over all currently pending completion reports.
// Returns the number of reports published in this pass and the first publish error (if any).
func (d *Dispatcher) FlushOnce(ctx context.Context) (int, error) {
	pending := d.store.Pending()
	published := 0
	var firstErr error
	for _, rep := range pending {
		if ctx.Err() != nil {
			return published, ctx.Err()
		}
		subject := natsclient.JobEventSubject(rep.GetJobId(), "complete")
		env := &agentv2.Envelope{
			SchemaVersion:   2,
			TraceId:         fmt.Sprintf("complete:%d:%s", rep.GetJobId(), rep.GetCompletionId()),
			EmittedAtUnixMs: time.Now().UnixMilli(),
			Payload: &agentv2.Envelope_JobCompletionReport{
				JobCompletionReport: rep,
			},
		}
		// Use a per-boot + per-attempt Nats-Msg-Id so retries after TERMINAL_ACK_RETRYABLE_ERROR,
		// dropped ACKs, or rapid crash-restart replays are actually delivered to STP_EVENTS
		// consumers instead of being silently swallowed by JetStream's 2-minute duplicate window.
		// Exact business idempotency & conflict detection live in (completion_id, terminal_payload_digest).
		attempt := d.attempts.Add(1)
		msgID := fmt.Sprintf("complete:%s:%s:%d", rep.GetCompletionId(), d.bootNonce, attempt)
		if _, err := d.pub.PublishEventEnvelope(ctx, subject, msgID, env); err != nil {
			if firstErr == nil {
				firstErr = err
			}
			if d.cfg.OnError != nil && ctx.Err() == nil {
				d.cfg.OnError(rep.GetCompletionId(), err)
			}
			continue
		}
		published++
	}
	return published, firstErr
}

// Run immediately flushes any pre-existing crash-recovery reports and then
// loops retrying pending entries with bounded exponential backoff until ctx cancels.
func (d *Dispatcher) Run(ctx context.Context) error {
	backoff := d.cfg.InitialRetry

	for {
		if ctx.Err() != nil {
			return ctx.Err()
		}

		if d.store.Len() > 0 {
			_, err := d.FlushOnce(ctx)
			if err != nil && ctx.Err() != nil {
				return ctx.Err()
			}
			// Back off both on transport error and while waiting for async terminal ACK
			// so JetStream is not hammered at InitialRetry cadence.
			backoff = minDuration(backoff*2, d.cfg.MaxRetry)
		} else {
			backoff = d.cfg.InitialRetry
		}

		timer := time.NewTimer(backoff)
		select {
		case <-ctx.Done():
			timer.Stop()
			return ctx.Err()
		case <-d.notify:
			timer.Stop()
			backoff = d.cfg.InitialRetry
		case <-timer.C:
		}
	}
}

func minDuration(a, b time.Duration) time.Duration {
	if a < b {
		return a
	}
	return b
}
