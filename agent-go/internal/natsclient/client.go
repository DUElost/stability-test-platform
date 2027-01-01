package natsclient

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"google.golang.org/protobuf/proto"
)

const (
	DefaultConnectTimeout = 5 * time.Second
	DefaultReconnectWait  = 500 * time.Millisecond
	DefaultStreamMaxBytes = 2 * 1024 * 1024 * 1024 // 2 GiB
	DefaultPresenceTTL    = 45 * time.Second

	// DefaultSlowCommandWorkers bounds concurrent execution of slow STP_COMMANDS
	// (sync_packages / RepresentativeUploadGrant / AgentReleaseNotice) so they
	// never block the ordered fast path.
	DefaultSlowCommandWorkers = 4
	// DefaultSlowCommandQueueSize bounds queued slow commands waiting for a worker.
	DefaultSlowCommandQueueSize = 16

	// slowQueueBusyNakDelay avoids a tight redelivery loop when the bounded slow
	// queue is saturated while preserving delivery for a later retry.
	slowQueueBusyNakDelay = time.Second
)

// Config configures a V2 Go Agent NATS JetStream client connection.
type Config struct {
	URL            string
	Name           string
	HostID         string
	ConnectTimeout time.Duration
	ReconnectWait  time.Duration
	Auth           AuthConfig

	OnDisconnect func(err error)
	OnReconnect  func(url string)
	OnClosed     func()
}

// TopologyConfig mirrors backend/core/nats_bus.py::build_default_topology.
type TopologyConfig struct {
	StreamMaxBytes int64
	PresenceTTL    time.Duration
}

// SyncPackagesItem matches backend/services/admission_v2.py::evaluate_hosts_from_kv
// missing_pkgs entries emitted via _publish_package_sync_command.
type SyncPackagesItem struct {
	Name           string `json:"name"`
	Version        string `json:"version"`
	ExpectedSHA256 string `json:"expected_sha256"`
	ActualSHA256   string `json:"actual_sha256,omitempty"`
}

// SyncPackagesCommand is the JSON command published by V2 admission when a host
// is missing script/tool packages.
type SyncPackagesCommand struct {
	Command         string             `json:"command"`
	PlanRunID       int64              `json:"plan_run_id"`
	HostID          string             `json:"host_id"`
	Packages        []SyncPackagesItem `json:"packages"`
	EmittedAtUnixMs int64              `json:"emitted_at_unix_ms"`
}

// ReceivedCommand wraps a message delivered from STP_COMMANDS to a host.
// Exactly one of Envelope or SyncPackages is non-nil for valid messages.
type ReceivedCommand struct {
	Subject      string
	MsgID        string
	NumDelivered uint64
	Envelope     *agentv2.Envelope
	SyncPackages *SyncPackagesCommand
	Raw          []byte
}

// CommandConsumeOptions configures JetStream pull consumption on STP_COMMANDS.
type CommandConsumeOptions struct {
	HostID             string
	DurableName        string
	AckWait            time.Duration
	InProgressInterval time.Duration
	FetchMaxWait       time.Duration
	// SlowWorkers / SlowQueueSize bound asynchronous execution of slow commands.
	// Zero values use DefaultSlowCommandWorkers / DefaultSlowCommandQueueSize.
	SlowWorkers   int
	SlowQueueSize int
	// SlowClassifier optionally overrides DefaultSlowCommandClassifier.
	SlowClassifier SlowCommandClassifier
}

// SlowCommandClassifier reports whether a decoded command may block for minutes
// and must run outside the ordered fast-path loop in bounded async workers.
type SlowCommandClassifier func(cmd ReceivedCommand) bool

// DefaultSlowCommandClassifier classifies the long-running STP_COMMANDS:
// sync_packages (up to 2m), RepresentativeUploadGrant (up to 5m), and
// AgentReleaseNotice (up to 2m). StageDispatch, AbortCommand, JobCompletionAck
// and JobResumeResponse remain on the strictly ordered fast path.
func DefaultSlowCommandClassifier(cmd ReceivedCommand) bool {
	if cmd.SyncPackages != nil {
		return true
	}
	if cmd.Envelope == nil {
		return false
	}
	switch cmd.Envelope.Payload.(type) {
	case *agentv2.Envelope_RepresentativeUploadGrant,
		*agentv2.Envelope_AgentReleaseNotice:
		return true
	}
	return false
}

// CommandDisposition instructs ConsumeHostCommands how to acknowledge a message.
type CommandDisposition int

const (
	CommandAck CommandDisposition = iota
	CommandNak
	CommandTerm
)

// CommandOutcome is returned by a CommandHandler.
type CommandOutcome struct {
	Disposition CommandDisposition
	NakDelay    time.Duration
	// AfterAck, when non-nil, runs only after a CommandAck disposition has
	// actually been applied to the message. It is never invoked for Nak/Term
	// outcomes or when shutdown overrides an unfinished slow command to Nak.
	// Use it for side effects such as requesting a restart that would cancel
	// the consumer itself, so they cannot race the fast-path or slow-path Ack.
	AfterAck func()
}

// CommandHandler processes one command delivered from STP_COMMANDS.
type CommandHandler func(ctx context.Context, cmd ReceivedCommand) CommandOutcome

// Client manages a persistent NATS + JetStream connection and KV handles.
type Client struct {
	nc *nats.Conn
	js jetstream.JetStream

	closeOnce sync.Once
	closedCh  chan struct{}

	kvMu    sync.RWMutex
	kvCache map[string]jetstream.KeyValue
}

func (c *Client) markClosed() {
	if c == nil || c.closedCh == nil {
		return
	}
	c.closeOnce.Do(func() {
		close(c.closedCh)
	})
}

// Connect establishes a NATS + JetStream connection with validated per-host auth.
func Connect(ctx context.Context, cfg Config) (*Client, error) {
	if ctxErr := ctx.Err(); ctxErr != nil {
		return nil, ctxErr
	}
	rawURL := strings.TrimSpace(cfg.URL)
	if rawURL == "" {
		return nil, errors.New("natsclient: URL must not be empty")
	}
	timeout := cfg.ConnectTimeout
	if timeout <= 0 {
		timeout = DefaultConnectTimeout
	}
	if deadline, ok := ctx.Deadline(); ok {
		if rem := time.Until(deadline); rem <= 0 {
			return nil, context.DeadlineExceeded
		} else if rem < timeout {
			timeout = rem
		}
	}
	reconnectWait := cfg.ReconnectWait
	if reconnectWait <= 0 {
		reconnectWait = DefaultReconnectWait
	}

	name := strings.TrimSpace(cfg.Name)
	if name == "" {
		if h := strings.TrimSpace(cfg.HostID); h != "" {
			name = "stp-agent-" + h
		} else {
			name = "stp-agent"
		}
	}

	client := &Client{
		closedCh: make(chan struct{}),
		kvCache:  make(map[string]jetstream.KeyValue, 4),
	}

	opts := []nats.Option{
		nats.Name(name),
		nats.Timeout(timeout),
		nats.ReconnectWait(reconnectWait),
		nats.MaxReconnects(-1),
		nats.RetryOnFailedConnect(false),
		nats.ClosedHandler(func(_ *nats.Conn) {
			client.markClosed()
			if cfg.OnClosed != nil {
				cfg.OnClosed()
			}
		}),
	}
	if cfg.OnDisconnect != nil {
		opts = append(opts, nats.DisconnectErrHandler(func(_ *nats.Conn, err error) {
			cfg.OnDisconnect(err)
		}))
	}
	if cfg.OnReconnect != nil {
		opts = append(opts, nats.ReconnectHandler(func(nc *nats.Conn) {
			cfg.OnReconnect(RedactURL(nc.ConnectedUrl()))
		}))
	}

	authOpts, err := cfg.Auth.BuildOptions()
	if err != nil {
		return nil, err
	}
	opts = append(opts, authOpts...)

	nc, err := nats.Connect(rawURL, opts...)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, fmt.Errorf("natsclient: connect %s: %w", RedactURL(rawURL), err)
	}
	js, err := jetstream.New(nc)
	if err != nil {
		nc.Close()
		return nil, fmt.Errorf("natsclient: init jetstream: %w", err)
	}
	client.nc = nc
	client.js = js
	return client, nil
}

// IsConnected reports whether the underlying NATS TCP session is active.
func (c *Client) IsConnected() bool {
	return c != nil && c.nc != nil && c.nc.IsConnected()
}

// Conn exposes the underlying *nats.Conn for advanced health checks.
func (c *Client) Conn() *nats.Conn {
	return c.nc
}

// JetStream exposes the underlying jetstream.JetStream context.
func (c *Client) JetStream() jetstream.JetStream {
	return c.js
}

// Drain flushes outbound buffers and closes the NATS connection cleanly.
func (c *Client) Drain() error {
	if c == nil || c.nc == nil {
		return nil
	}
	return c.nc.Drain()
}

// Close immediately terminates the NATS connection.
func (c *Client) Close() {
	if c == nil {
		return
	}
	c.markClosed()
	if c.nc != nil {
		c.nc.Close()
	}
}

// VerifyTopology performs a strictly read-only check that the control-plane-owned
// V2 streams (STP_EVENTS, STP_COMMANDS) and KV buckets (device_presence,
// host_capabilities, job_progress) already exist and are accessible under the
// current host credential. It NEVER invokes CreateStream or CreateKeyValue,
// supporting least-privilege per-host NKey/mTLS deployments (ADR-0075 D5).
func (c *Client) VerifyTopology(ctx context.Context) error {
	for _, streamName := range []string{StreamEvents, StreamCommands} {
		if _, err := c.js.Stream(ctx, streamName); err != nil {
			return fmt.Errorf("natsclient: verify stream %s: %w", streamName, err)
		}
	}
	for _, bucketName := range []string{KVDevicePresence, KVHostCapabilities, KVJobProgress} {
		kv, err := c.js.KeyValue(ctx, bucketName)
		if err != nil {
			return fmt.Errorf("natsclient: verify kv bucket %s: %w", bucketName, err)
		}
		c.kvMu.Lock()
		c.kvCache[bucketName] = kv
		c.kvMu.Unlock()
	}
	return nil
}

// EnsureTopology idempotently creates or updates the 3 V2 streams and 4 KV
// buckets matching backend/core/nats_bus.py::build_default_topology.
func (c *Client) EnsureTopology(ctx context.Context, cfg TopologyConfig) error {
	maxBytes := cfg.StreamMaxBytes
	if maxBytes <= 0 {
		maxBytes = DefaultStreamMaxBytes
	}
	presenceTTL := cfg.PresenceTTL
	if presenceTTL <= 0 {
		presenceTTL = DefaultPresenceTTL
	}
	presenceMarkerTTL := presenceTTL * 4
	if presenceMarkerTTL < 5*time.Minute {
		presenceMarkerTTL = 5 * time.Minute
	}
	kvMaxBytes := maxBytes / 4
	if kvMaxBytes < 16*1024*1024 {
		kvMaxBytes = 16 * 1024 * 1024
	}

	streams := []jetstream.StreamConfig{
		{
			Name:       StreamEvents,
			Subjects:   []string{SubjectEventsWildcard},
			Retention:  jetstream.LimitsPolicy,
			Storage:    jetstream.FileStorage,
			MaxBytes:   maxBytes,
			MaxAge:     7 * 24 * time.Hour,
			Duplicates: 2 * time.Minute,
		},
		{
			Name:       StreamJobs,
			Subjects:   []string{SubjectJobsWildcard},
			Retention:  jetstream.WorkQueuePolicy,
			Storage:    jetstream.FileStorage,
			MaxBytes:   maxBytes,
			MaxAge:     7 * 24 * time.Hour,
			Duplicates: 2 * time.Minute,
		},
		{
			Name:       StreamCommands,
			Subjects:   []string{SubjectCommandsWildcard},
			Retention:  jetstream.LimitsPolicy,
			Storage:    jetstream.FileStorage,
			MaxBytes:   maxBytes,
			MaxAge:     24 * time.Hour,
			Duplicates: 2 * time.Minute,
		},
	}
	for _, sc := range streams {
		if _, err := c.js.Stream(ctx, sc.Name); err == nil {
			continue
		} else if !errors.Is(err, jetstream.ErrStreamNotFound) {
			return fmt.Errorf("natsclient: inspect stream %s: %w", sc.Name, err)
		}
		if _, err := c.js.CreateStream(ctx, sc); err != nil {
			if _, lookupErr := c.js.Stream(ctx, sc.Name); lookupErr != nil {
				return fmt.Errorf("natsclient: ensure stream %s: %w", sc.Name, err)
			}
		}
	}

	buckets := []jetstream.KeyValueConfig{
		{
			Bucket:         KVDevicePresence,
			Description:    "V2 device & host live presence telemetry (TTL-driven offline detection)",
			History:        1,
			TTL:            presenceTTL,
			LimitMarkerTTL: presenceMarkerTTL,
			Storage:        jetstream.FileStorage,
			MaxBytes:       kvMaxBytes,
		},
		{
			Bucket:      KVHostCapabilities,
			Description: "V2 host script/tool digests and hardware capability snapshots",
			History:     2,
			Storage:     jetstream.FileStorage,
			MaxBytes:    kvMaxBytes,
		},
		{
			Bucket:      KVJobProgress,
			Description: "V2 six-stage live job progress snapshots",
			History:     2,
			TTL:         24 * time.Hour,
			Storage:     jetstream.FileStorage,
			MaxBytes:    kvMaxBytes,
		},
		{
			Bucket:      KVRateLimits,
			Description: "V2 distributed concurrency permits and rate-limit state",
			History:     1,
			TTL:         5 * time.Minute,
			Storage:     jetstream.FileStorage,
			MaxBytes:    16 * 1024 * 1024,
		},
	}
	for _, bc := range buckets {
		kv, err := c.js.KeyValue(ctx, bc.Bucket)
		if err != nil {
			if !errors.Is(err, jetstream.ErrBucketNotFound) {
				return fmt.Errorf("natsclient: inspect kv bucket %s: %w", bc.Bucket, err)
			}
			kv, err = c.js.CreateKeyValue(ctx, bc)
			if err != nil {
				// Handle concurrent creator race cleanly.
				kv, lookupErr := c.js.KeyValue(ctx, bc.Bucket)
				if lookupErr != nil {
					return fmt.Errorf("natsclient: ensure kv bucket %s: %w", bc.Bucket, err)
				}
				c.kvMu.Lock()
				c.kvCache[bc.Bucket] = kv
				c.kvMu.Unlock()
				continue
			}
		}
		c.kvMu.Lock()
		c.kvCache[bc.Bucket] = kv
		c.kvMu.Unlock()
	}
	return nil
}

func (c *Client) kvBucket(ctx context.Context, bucket string) (jetstream.KeyValue, error) {
	c.kvMu.RLock()
	kv, ok := c.kvCache[bucket]
	c.kvMu.RUnlock()
	if ok {
		return kv, nil
	}
	kv, err := c.js.KeyValue(ctx, bucket)
	if err != nil {
		return nil, fmt.Errorf("natsclient: bind kv bucket %s: %w", bucket, err)
	}
	c.kvMu.Lock()
	c.kvCache[bucket] = kv
	c.kvMu.Unlock()
	return kv, nil
}

// PutHostPresence stores raw HostTelemetrySnapshot protobuf bytes at
// device_presence/host.<enc_host> (exact parity with backend/services/telemetry_kv.py).
func (c *Client) PutHostPresence(ctx context.Context, snap *agentv2.HostTelemetrySnapshot) (uint64, error) {
	if snap == nil || strings.TrimSpace(snap.GetHostId()) == "" {
		return 0, errors.New("natsclient: HostTelemetrySnapshot requires non-empty host_id")
	}
	raw, err := proto.Marshal(snap)
	if err != nil {
		return 0, fmt.Errorf("natsclient: marshal HostTelemetrySnapshot: %w", err)
	}
	kv, err := c.kvBucket(ctx, KVDevicePresence)
	if err != nil {
		return 0, err
	}
	return kv.Put(ctx, HostPresenceKey(snap.GetHostId()), raw)
}

// GetHostPresence reads and unmarshals device_presence/host.<enc_host>.
func (c *Client) GetHostPresence(ctx context.Context, hostID string) (*agentv2.HostTelemetrySnapshot, error) {
	kv, err := c.kvBucket(ctx, KVDevicePresence)
	if err != nil {
		return nil, err
	}
	entry, err := kv.Get(ctx, HostPresenceKey(hostID))
	if err != nil {
		return nil, err
	}
	var out agentv2.HostTelemetrySnapshot
	if err := proto.Unmarshal(entry.Value(), &out); err != nil {
		return nil, fmt.Errorf("natsclient: unmarshal HostTelemetrySnapshot: %w", err)
	}
	return &out, nil
}

// PutDevicePresence stores raw DeviceTelemetryDelta protobuf bytes at
// device_presence/dev.<enc_serial>.
func (c *Client) PutDevicePresence(ctx context.Context, delta *agentv2.DeviceTelemetryDelta) (uint64, error) {
	if delta == nil || strings.TrimSpace(delta.GetSerial()) == "" {
		return 0, errors.New("natsclient: DeviceTelemetryDelta requires non-empty serial")
	}
	raw, err := proto.Marshal(delta)
	if err != nil {
		return 0, fmt.Errorf("natsclient: marshal DeviceTelemetryDelta: %w", err)
	}
	kv, err := c.kvBucket(ctx, KVDevicePresence)
	if err != nil {
		return 0, err
	}
	return kv.Put(ctx, DevicePresenceKey(delta.GetSerial()), raw)
}

// GetDevicePresence reads and unmarshals device_presence/dev.<enc_serial>.
func (c *Client) GetDevicePresence(ctx context.Context, serial string) (*agentv2.DeviceTelemetryDelta, error) {
	kv, err := c.kvBucket(ctx, KVDevicePresence)
	if err != nil {
		return nil, err
	}
	entry, err := kv.Get(ctx, DevicePresenceKey(serial))
	if err != nil {
		return nil, err
	}
	var out agentv2.DeviceTelemetryDelta
	if err := proto.Unmarshal(entry.Value(), &out); err != nil {
		return nil, fmt.Errorf("natsclient: unmarshal DeviceTelemetryDelta: %w", err)
	}
	return &out, nil
}

// PutHostCapabilities stores raw HostCapabilitiesSnapshot protobuf bytes at
// host_capabilities/host.<enc_host>.
func (c *Client) PutHostCapabilities(ctx context.Context, caps *agentv2.HostCapabilitiesSnapshot) (uint64, error) {
	if caps == nil || strings.TrimSpace(caps.GetHostId()) == "" {
		return 0, errors.New("natsclient: HostCapabilitiesSnapshot requires non-empty host_id")
	}
	raw, err := proto.Marshal(caps)
	if err != nil {
		return 0, fmt.Errorf("natsclient: marshal HostCapabilitiesSnapshot: %w", err)
	}
	kv, err := c.kvBucket(ctx, KVHostCapabilities)
	if err != nil {
		return 0, err
	}
	return kv.Put(ctx, HostCapabilitiesKey(caps.GetHostId()), raw)
}

// GetHostCapabilities reads and unmarshals host_capabilities/host.<enc_host>.
func (c *Client) GetHostCapabilities(ctx context.Context, hostID string) (*agentv2.HostCapabilitiesSnapshot, error) {
	kv, err := c.kvBucket(ctx, KVHostCapabilities)
	if err != nil {
		return nil, err
	}
	entry, err := kv.Get(ctx, HostCapabilitiesKey(hostID))
	if err != nil {
		return nil, err
	}
	var out agentv2.HostCapabilitiesSnapshot
	if err := proto.Unmarshal(entry.Value(), &out); err != nil {
		return nil, fmt.Errorf("natsclient: unmarshal HostCapabilitiesSnapshot: %w", err)
	}
	return &out, nil
}

// PutJobProgress stores raw StageProgressEvent protobuf bytes at job_progress/job.<job_id>.
func (c *Client) PutJobProgress(ctx context.Context, ev *agentv2.StageProgressEvent) (uint64, error) {
	if ev == nil || ev.GetJobId() <= 0 {
		return 0, errors.New("natsclient: StageProgressEvent requires positive job_id")
	}
	raw, err := proto.Marshal(ev)
	if err != nil {
		return 0, fmt.Errorf("natsclient: marshal StageProgressEvent: %w", err)
	}
	kv, err := c.kvBucket(ctx, KVJobProgress)
	if err != nil {
		return 0, err
	}
	return kv.Put(ctx, JobProgressKey(ev.GetJobId()), raw)
}

// PutJobCustom4C stores raw JSON summary bytes at job_progress/job4c.<job_id>.
// Unlike PutJobProgress, payload is JSON (not protobuf StageProgressEvent) and the
// key lives outside the `job.*` namespace consumed by JobProgressBridge and
// lease renewal.
func (c *Client) PutJobCustom4C(ctx context.Context, jobID int64, payload []byte) (uint64, error) {
	if jobID <= 0 {
		return 0, errors.New("natsclient: PutJobCustom4C requires positive job_id")
	}
	if len(payload) == 0 {
		return 0, errors.New("natsclient: PutJobCustom4C requires non-empty payload")
	}
	kv, err := c.kvBucket(ctx, KVJobProgress)
	if err != nil {
		return 0, err
	}
	return kv.Put(ctx, JobCustom4CKey(jobID), payload)
}

// PublishEventEnvelope publishes a V2 Protobuf Envelope to JetStream (e.g. STP_EVENTS)
// with optional Nats-Msg-Id deduplication.
func (c *Client) PublishEventEnvelope(
	ctx context.Context,
	subject string,
	msgID string,
	env *agentv2.Envelope,
) (*jetstream.PubAck, error) {
	if env == nil {
		return nil, errors.New("natsclient: nil Envelope")
	}
	if strings.TrimSpace(subject) == "" {
		return nil, errors.New("natsclient: empty subject")
	}
	clone := proto.Clone(env).(*agentv2.Envelope)
	if clone.SchemaVersion == 0 {
		clone.SchemaVersion = 2
	}
	if clone.EmittedAtUnixMs == 0 {
		clone.EmittedAtUnixMs = time.Now().UnixMilli()
	}
	raw, err := proto.Marshal(clone)
	if err != nil {
		return nil, fmt.Errorf("natsclient: marshal Envelope: %w", err)
	}
	var pubOpts []jetstream.PublishOpt
	if id := strings.TrimSpace(msgID); id != "" {
		pubOpts = append(pubOpts, jetstream.WithMsgID(id))
	}
	return c.js.Publish(ctx, subject, raw, pubOpts...)
}

// PublishCore broadcasts a lightweight non-persistent core NATS event
// (such as presence edge notifications consumed by WS EventHub).
func (c *Client) PublishCore(subject string, payload []byte) error {
	if strings.TrimSpace(subject) == "" {
		return errors.New("natsclient: empty core subject")
	}
	return c.nc.Publish(subject, payload)
}

// ConsumeHostCommands attaches a durable JetStream pull consumer on STP_COMMANDS
// filtered to hostID (`stp.commands.host.<enc_host>.>`) and dispatches decoded
// commands sequentially to handler until ctx is cancelled.
func (c *Client) ConsumeHostCommands(
	ctx context.Context,
	hostID string,
	durableName string,
	handler CommandHandler,
) error {
	return c.ConsumeHostCommandsWithOptions(ctx, CommandConsumeOptions{
		HostID:      hostID,
		DurableName: durableName,
	}, handler)
}

// ConsumeHostCommandsWithOptions runs the durable JetStream pull consumer using
// non-overlapping Fetch(1) requests. Fast-path control commands (StageDispatch,
// AbortCommand, JobCompletionAck, JobResumeResponse) are processed strictly in
// stream order in the consume loop. Slow commands (sync_packages,
// RepresentativeUploadGrant, AgentReleaseNotice) are offloaded to bounded async
// workers with per-message InProgress() heartbeats so they never block the fast
// path. On shutdown unfinished slow messages are Nak'd (never prematurely Ack'd).
func (c *Client) ConsumeHostCommandsWithOptions(
	ctx context.Context,
	opts CommandConsumeOptions,
	handler CommandHandler,
) error {
	if strings.TrimSpace(opts.HostID) == "" {
		return errors.New("natsclient: hostID is required")
	}
	if handler == nil {
		return errors.New("natsclient: nil CommandHandler")
	}
	durable := strings.TrimSpace(opts.DurableName)
	if durable == "" {
		durable = "stp_agent_" + sanitizeDurableToken(opts.HostID)
	}
	ackWait := opts.AckWait
	if ackWait <= 0 {
		ackWait = 60 * time.Second
	}
	inProgInterval := opts.InProgressInterval
	if inProgInterval <= 0 {
		inProgInterval = ackWait / 3
		if inProgInterval < 25*time.Millisecond {
			inProgInterval = 25 * time.Millisecond
		}
	}
	fetchWait := opts.FetchMaxWait
	if fetchWait <= 0 {
		fetchWait = 500 * time.Millisecond
	}

	bindConsumer := func(bctx context.Context) (jetstream.Consumer, error) {
		stream, err := c.js.Stream(bctx, StreamCommands)
		if err != nil {
			return nil, fmt.Errorf("natsclient: bind stream %s: %w", StreamCommands, err)
		}
		cons, err := stream.CreateOrUpdateConsumer(bctx, jetstream.ConsumerConfig{
			Durable:       durable,
			AckPolicy:     jetstream.AckExplicitPolicy,
			AckWait:       ackWait,
			MaxDeliver:    10,
			FilterSubject: HostCommandWildcard(opts.HostID),
		})
		if err != nil {
			return nil, fmt.Errorf("natsclient: create consumer %s: %w", durable, err)
		}
		return cons, nil
	}

	cons, err := bindConsumer(ctx)
	if err != nil {
		return err
	}

	slowWorkers := opts.SlowWorkers
	if slowWorkers <= 0 {
		slowWorkers = DefaultSlowCommandWorkers
	}
	slowQueueSize := opts.SlowQueueSize
	if slowQueueSize <= 0 {
		slowQueueSize = DefaultSlowCommandQueueSize
	}
	classifier := opts.SlowClassifier
	if classifier == nil {
		classifier = DefaultSlowCommandClassifier
	}

	// Slow handlers are canceled explicitly only after the consume loop has
	// stopped and any in-flight Fetch has settled, so a shutdown never Naks a
	// slow message while a stale pull request could re-deliver it Ack-pending.
	slowCtx, cancelSlow := context.WithCancel(context.WithoutCancel(ctx))
	slowQueue := make(chan *queuedSlowCommand, slowQueueSize)
	var slowWG sync.WaitGroup
	for i := 0; i < slowWorkers; i++ {
		slowWG.Add(1)
		go func() {
			defer slowWG.Done()
			for job := range slowQueue {
				if slowCtx.Err() != nil {
					job.finalize(func() { _ = job.msg.Nak() })
					continue
				}
				outcome := handler(slowCtx, job.cmd)
				job.finalize(func() {
					if slowCtx.Err() != nil {
						// Shutdown: never Ack an unfinished slow message; Nak so
						// a restarted consumer redelivers it instead of losing it.
						_ = job.msg.Nak()
						return
					}
					applyCommandOutcome(job.msg, outcome)
				})
			}
		}()
	}
	defer func() {
		cancelSlow()
		close(slowQueue)
		slowWG.Wait()
	}()

	const (
		initialRetryBackoff = 50 * time.Millisecond
		maxRetryBackoff     = 2 * time.Second
	)
	retryBackoff := initialRetryBackoff
	needRebind := false

	waitRetry := func() error {
		d := retryBackoff
		retryBackoff *= 2
		if retryBackoff > maxRetryBackoff {
			retryBackoff = maxRetryBackoff
		}
		timer := time.NewTimer(d)
		defer timer.Stop()
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-c.closedCh:
			return fmt.Errorf("natsclient: consume command: %w", nats.ErrConnectionClosed)
		case <-timer.C:
			return nil
		}
	}

	for {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if c.nc.IsClosed() {
			return fmt.Errorf("natsclient: consume command: %w", nats.ErrConnectionClosed)
		}
		if !c.nc.IsConnected() {
			needRebind = true
			if err := waitRetry(); err != nil {
				return err
			}
			continue
		}
		if needRebind {
			rebindCtx, cancelRebind := context.WithTimeout(ctx, 3*time.Second)
			rebound, rebindErr := bindConsumer(rebindCtx)
			cancelRebind()
			if rebindErr != nil {
				if isFatalConsumeError(ctx, c.nc, rebindErr) {
					return rebindErr
				}
				if err := waitRetry(); err != nil {
					return err
				}
				continue
			}
			cons = rebound
			needRebind = false
			retryBackoff = initialRetryBackoff
		}

		// Pull strictly 1 message at a time with zero overlapping prefetch so
		// ordered fast-path handlers process commands in stream order and queued
		// messages never start their AckWait timer in a local buffer.
		batch, err := cons.Fetch(1, jetstream.FetchMaxWait(fetchWait))
		if err != nil {
			if isFatalConsumeError(ctx, c.nc, err) {
				if ctx.Err() != nil {
					return ctx.Err()
				}
				return fmt.Errorf("natsclient: fetch command: %w", err)
			}
			needRebind = true
			if wErr := waitRetry(); wErr != nil {
				return wErr
			}
			continue
		}

		var msg jetstream.Msg
		select {
		case <-ctx.Done():
			// Let the in-flight Fetch request reach its server-side expiry before
			// slow workers Nak unfinished messages in the deferred shutdown: an
			// outstanding pull request could otherwise be satisfied by a Naked
			// message and leave it Ack-pending. Any message raced into the batch
			// is NAK'd cleanly.
			drainDeadline := time.NewTimer(fetchWait + 100*time.Millisecond)
			defer drainDeadline.Stop()
			for {
				select {
				case m, ok := <-batch.Messages():
					if !ok || m == nil {
						return ctx.Err()
					}
					_ = m.Nak()
				case <-drainDeadline.C:
					return ctx.Err()
				}
			}
		case <-c.closedCh:
			return fmt.Errorf("natsclient: consume command: %w", nats.ErrConnectionClosed)
		case m, ok := <-batch.Messages():
			if !ok || m == nil {
				batchErr := batch.Error()
				if batchErr == nil ||
					errors.Is(batchErr, nats.ErrTimeout) ||
					errors.Is(batchErr, context.DeadlineExceeded) {
					retryBackoff = initialRetryBackoff
					continue
				}
				if isFatalConsumeError(ctx, c.nc, batchErr) {
					if ctx.Err() != nil {
						return ctx.Err()
					}
					return fmt.Errorf("natsclient: consume command: %w", batchErr)
				}
				// Recoverable transport/broker restart error (e.g. "nats: server shutdown",
				// ErrDisconnected, ErrNoHeartbeat, leadership change): keep consumer alive
				// with bounded backoff until NATS reconnects and consumer rebinds cleanly.
				needRebind = true
				if wErr := waitRetry(); wErr != nil {
					return wErr
				}
				continue
			}
			retryBackoff = initialRetryBackoff
			msg = m
		}

		cmd, parseErr := decodeCommandMessage(msg)
		if parseErr != nil {
			// Malformed wire message cannot succeed on redelivery: terminate to avoid poison-pill loops.
			_ = msg.TermWithReason(parseErr.Error())
			continue
		}

		if classifier(cmd) {
			job := &queuedSlowCommand{
				msg:           msg,
				cmd:           cmd,
				stopHeartbeat: startInProgressHeartbeat(msg, inProgInterval),
			}
			select {
			case slowQueue <- job:
				continue
			default:
				// Bounded queue saturated: never Ack; Nak with delay so fast-path
				// messages behind this slow command keep flowing and the slow
				// command is redelivered after workers free up.
				job.finalize(func() { _ = msg.NakWithDelay(slowQueueBusyNakDelay) })
				continue
			}
		}

		// Extend JetStream AckWait while ordered handlers (e.g. StageDispatch)
		// execute without redelivery races.
		stopHeartbeat := startInProgressHeartbeat(msg, inProgInterval)
		outcome := handler(ctx, cmd)
		stopHeartbeat()
		applyCommandOutcome(msg, outcome)
	}
}

type queuedSlowCommand struct {
	msg           jetstream.Msg
	cmd           ReceivedCommand
	stopHeartbeat func()
	finishOnce    sync.Once
}

func (q *queuedSlowCommand) finalize(fn func()) {
	q.finishOnce.Do(func() {
		if q.stopHeartbeat != nil {
			q.stopHeartbeat()
		}
		fn()
	})
}

func applyCommandOutcome(msg jetstream.Msg, outcome CommandOutcome) {
	switch outcome.Disposition {
	case CommandAck:
		_ = msg.Ack()
		if outcome.AfterAck != nil {
			outcome.AfterAck()
		}
	case CommandNak:
		if outcome.NakDelay > 0 {
			_ = msg.NakWithDelay(outcome.NakDelay)
		} else {
			_ = msg.Nak()
		}
	case CommandTerm:
		_ = msg.Term()
	default:
		_ = msg.Ack()
		if outcome.AfterAck != nil {
			outcome.AfterAck()
		}
	}
}

// startInProgressHeartbeat extends JetStream AckWait with periodic InProgress()
// calls until the returned stop func is invoked (idempotent and synchronous:
// it returns only after the heartbeat goroutine has exited).
func startInProgressHeartbeat(msg jetstream.Msg, interval time.Duration) func() {
	done := make(chan struct{})
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		t := time.NewTicker(interval)
		defer t.Stop()
		for {
			select {
			case <-done:
				return
			case <-t.C:
				_ = msg.InProgress()
			}
		}
	}()
	var once sync.Once
	return func() {
		once.Do(func() { close(done) })
		wg.Wait()
	}
}

func isFatalConsumeError(ctx context.Context, nc *nats.Conn, err error) bool {
	if ctx.Err() != nil {
		return true
	}
	if nc == nil || nc.IsClosed() {
		return true
	}
	if errors.Is(err, nats.ErrConnectionClosed) ||
		errors.Is(err, nats.ErrAuthorization) ||
		errors.Is(err, nats.ErrPermissionViolation) {
		return true
	}
	return false
}

func decodeCommandMessage(msg jetstream.Msg) (ReceivedCommand, error) {
	subject := msg.Subject()
	raw := msg.Data()
	var msgID string
	if hdr := msg.Headers(); hdr != nil {
		msgID = hdr.Get(jetstream.MsgIDHeader)
	}
	var numDelivered uint64
	if meta, err := msg.Metadata(); err == nil && meta != nil {
		numDelivered = meta.NumDelivered
	}

	if strings.HasSuffix(subject, ".sync_packages") {
		var sp SyncPackagesCommand
		if err := json.Unmarshal(raw, &sp); err != nil {
			return ReceivedCommand{}, fmt.Errorf("decode sync_packages JSON: %w", err)
		}
		if sp.Command != "" && sp.Command != "sync_packages" {
			return ReceivedCommand{}, fmt.Errorf("unexpected sync_packages command %q", sp.Command)
		}
		return ReceivedCommand{
			Subject:      subject,
			MsgID:        msgID,
			NumDelivered: numDelivered,
			SyncPackages: &sp,
			Raw:          raw,
		}, nil
	}

	var env agentv2.Envelope
	if err := proto.Unmarshal(raw, &env); err != nil {
		return ReceivedCommand{}, fmt.Errorf("decode protobuf Envelope: %w", err)
	}
	if env.Payload == nil {
		return ReceivedCommand{}, errors.New("decoded protobuf Envelope has empty payload")
	}
	return ReceivedCommand{
		Subject:      subject,
		MsgID:        msgID,
		NumDelivered: numDelivered,
		Envelope:     &env,
		Raw:          raw,
	}, nil
}

func sanitizeDurableToken(hostID string) string {
	var b strings.Builder
	for i := 0; i < len(hostID) && b.Len() < 32; i++ {
		c := hostID[i]
		if (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-' {
			b.WriteByte(c)
		} else {
			b.WriteByte('_')
		}
	}
	sum := sha256.Sum256([]byte(hostID))
	suffix := hex.EncodeToString(sum[:4])
	if b.Len() == 0 {
		return "host_" + suffix
	}
	return b.String() + "_" + suffix
}
