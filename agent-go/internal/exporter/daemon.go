package exporter

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// DaemonConfig configures the JetStream STP_JOBS pull consumer for Stage B exports.
type DaemonConfig struct {
	StreamName         string
	Subject            string
	DurableName        string
	AckWait            time.Duration
	InProgressInterval time.Duration
	FetchMaxWait       time.Duration
	NakDelay           time.Duration
	Logger             *slog.Logger
}

func (c DaemonConfig) withDefaults() DaemonConfig {
	if strings.TrimSpace(c.StreamName) == "" {
		c.StreamName = natsclient.StreamJobs
	}
	if strings.TrimSpace(c.Subject) == "" {
		c.Subject = DefaultExportSubject
	}
	if strings.TrimSpace(c.DurableName) == "" {
		c.DurableName = DefaultDurableConsumer
	}
	if c.AckWait <= 0 {
		c.AckWait = 60 * time.Second
	}
	if c.InProgressInterval <= 0 {
		c.InProgressInterval = c.AckWait / 3
		if c.InProgressInterval < 2*time.Second {
			c.InProgressInterval = 2 * time.Second
		}
	}
	if c.FetchMaxWait <= 0 {
		c.FetchMaxWait = 500 * time.Millisecond
	}
	if c.NakDelay <= 0 {
		// 10s per retry keeps the STP_JOBS redelivery window aligned with control-plane
		// restart/outage recovery (120 deliveries ≈ 20 min) instead of the old 10×5s ≈ 50s.
		c.NakDelay = 10 * time.Second
	}
	if c.Logger == nil {
		c.Logger = slog.Default()
	}
	return c
}

// ExportExecutor abstracts Runner.Execute for unit testing.
type ExportExecutor interface {
	Execute(ctx context.Context, exportID string) (*ExecuteResult, error)
}

// ConsumeExportJobs pulls Stage B export dispatch messages from STP_JOBS one at a
// time (Fetch(1), zero prefetch head-of-line blocking), keeps leases alive via
// InProgress() heartbeats, and survives transient NATS broker restarts cleanly.
func ConsumeExportJobs(
	ctx context.Context,
	client *natsclient.Client,
	exec ExportExecutor,
	cfg DaemonConfig,
) error {
	if client == nil || client.JetStream() == nil || client.Conn() == nil {
		return errors.New("exporter: nats client is required")
	}
	if exec == nil {
		return errors.New("exporter: ExportExecutor is required")
	}
	cfg = cfg.withDefaults()

	bindConsumer := func() (jetstream.Consumer, error) {
		bindCtx, bindCancel := context.WithTimeout(ctx, 1500*time.Millisecond)
		defer bindCancel()
		return client.JetStream().CreateOrUpdateConsumer(bindCtx, cfg.StreamName, jetstream.ConsumerConfig{
			Durable:       cfg.DurableName,
			AckPolicy:     jetstream.AckExplicitPolicy,
			FilterSubject: cfg.Subject,
			AckWait:       cfg.AckWait,
			// Expanded from 10 (~50s): a control-plane restart longer than 50s used to
			// exhaust deliveries and strand a PENDING/RUNNING row behind the partial unique
			// index (#4608 P1 #2 / #4624 U5). 120 × default 10s NakDelay ≈ 20 min window.
			MaxDeliver:    120,
			MaxAckPending: 1,
		})
	}

	var cons jetstream.Consumer
	backoff := 50 * time.Millisecond
	const maxBackoff = 2 * time.Second

	for {
		if ctx.Err() != nil {
			return nil
		}
		if client.Conn().IsClosed() {
			return nil
		}
		if !client.IsConnected() {
			cons = nil
			if !sleepWithCancel(ctx, 50*time.Millisecond, client.Conn()) {
				return nil
			}
			continue
		}
		if cons == nil {
			c, err := bindConsumer()
			if err != nil {
				if ctx.Err() != nil || client.Conn().IsClosed() {
					return nil
				}
				cfg.Logger.Warn("exporter_consumer_bind_retry", "err", err, "backoff", backoff)
				if !sleepWithCancel(ctx, backoff, client.Conn()) {
					return nil
				}
				backoff = minDuration(backoff*2, maxBackoff)
				continue
			}
			cons = c
			backoff = 50 * time.Millisecond
		}

		batch, err := cons.Fetch(1, jetstream.FetchMaxWait(cfg.FetchMaxWait))
		if err != nil {
			if ctx.Err() != nil || client.Conn().IsClosed() {
				return nil
			}
			if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, nats.ErrTimeout) {
				continue
			}
			cfg.Logger.Warn("exporter_fetch_transient_error", "err", err)
			cons = nil
			if !sleepWithCancel(ctx, backoff, client.Conn()) {
				return nil
			}
			backoff = minDuration(backoff*2, maxBackoff)
			continue
		}

		var gotMsg jetstream.Msg
		for m := range batch.Messages() {
			gotMsg = m
		}
		if bErr := batch.Error(); bErr != nil {
			if ctx.Err() != nil || client.Conn().IsClosed() {
				return nil
			}
			if !errors.Is(bErr, nats.ErrTimeout) && !errors.Is(bErr, context.DeadlineExceeded) {
				cfg.Logger.Warn("exporter_batch_transient_error", "err", bErr)
				cons = nil
				if !sleepWithCancel(ctx, backoff, client.Conn()) {
					return nil
				}
				backoff = minDuration(backoff*2, maxBackoff)
			}
			continue
		}
		if gotMsg == nil {
			continue
		}
		backoff = 50 * time.Millisecond
		handleOneExportMsg(ctx, gotMsg, exec, cfg)
	}
}

func handleOneExportMsg(
	ctx context.Context,
	msg jetstream.Msg,
	exec ExportExecutor,
	cfg DaemonConfig,
) {
	var dispatch DispatchMessage
	if err := json.Unmarshal(msg.Data(), &dispatch); err != nil {
		cfg.Logger.Error("exporter_poison_dispatch_json", "err", err)
		_ = msg.TermWithReason("invalid_dispatch_json")
		return
	}
	if dispatch.Schema != ExportDispatchSchema || strings.TrimSpace(dispatch.ExportID) == "" {
		cfg.Logger.Error("exporter_poison_dispatch_schema", "schema", dispatch.Schema, "export_id", dispatch.ExportID)
		_ = msg.TermWithReason("invalid_dispatch_schema")
		return
	}

	stopHB := make(chan struct{})
	hbDone := make(chan struct{})
	go func() {
		defer close(hbDone)
		ticker := time.NewTicker(cfg.InProgressInterval)
		defer ticker.Stop()
		for {
			select {
			case <-stopHB:
				return
			case <-ctx.Done():
				return
			case <-ticker.C:
				_ = msg.InProgress()
			}
		}
	}()

	res, err := exec.Execute(ctx, dispatch.ExportID)
	close(stopHB)
	<-hbDone

	if err == nil {
		cfg.Logger.Info(
			"exporter_job_completed",
			"export_id", dispatch.ExportID,
			"already_succeeded", res != nil && res.AlreadySucceeded,
		)
		ackCtx, ackCancel := context.WithTimeout(ctx, 5*time.Second)
		if ackErr := msg.DoubleAck(ackCtx); ackErr != nil {
			_ = msg.Ack()
		}
		ackCancel()
		return
	}

	var apiErr *ControlPlaneAPIError
	if errors.As(err, &apiErr) {
		if apiErr.StatusCode == 404 ||
			apiErr.Code == "delivery_export_terminal" ||
			apiErr.Code == "delivery_package_already_exported" {
			// Non-retryable terminal or missing export: ACK so stream does not poison-loop.
			cfg.Logger.Warn("exporter_job_terminal_ack", "export_id", dispatch.ExportID, "code", apiErr.Code, "status", apiErr.StatusCode)
			_ = msg.Ack()
			return
		}
	}

	if IsRetryableError(ctx, err) {
		cfg.Logger.Warn("exporter_job_transient_nak", "export_id", dispatch.ExportID, "err", err)
		_ = msg.NakWithDelay(cfg.NakDelay)
		return
	}

	// Runner already reported FAILED to CP on deterministic validation/IO/digest failures; ACK so we don't infinite-loop.
	cfg.Logger.Error("exporter_job_failed", "export_id", dispatch.ExportID, "err", err)
	_ = msg.Ack()
}

func sleepWithCancel(ctx context.Context, d time.Duration, nc *nats.Conn) bool {
	timer := time.NewTimer(d)
	defer timer.Stop()
	ticker := time.NewTicker(25 * time.Millisecond)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return false
		case <-timer.C:
			return !nc.IsClosed()
		case <-ticker.C:
			if nc.IsClosed() {
				return false
			}
		}
	}
}

func minDuration(a, b time.Duration) time.Duration {
	if a < b {
		return a
	}
	return b
}

// VerifyExportStreamReadOnly checks that STP_JOBS stream exists under current credentials.
func VerifyExportStreamReadOnly(ctx context.Context, client *natsclient.Client, streamName string) error {
	if strings.TrimSpace(streamName) == "" {
		streamName = natsclient.StreamJobs
	}
	if _, err := client.JetStream().Stream(ctx, streamName); err != nil {
		return fmt.Errorf("exporter: verify stream %s: %w", streamName, err)
	}
	return nil
}
