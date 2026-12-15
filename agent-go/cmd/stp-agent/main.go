// Command stp-agent is the V2 static single-binary Go Agent daemon (ADR-0073,
// ADR-0074, ADR-0075). It connects to NATS JetStream, maintains zero-PG-write
// live device telemetry via native ADB TCP 5037, runs the native Six-Stage
// Execution Engine, and guarantees crash-safe terminal completion via local disk
// outbox until JobCompletionAck.
package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"os/signal"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	"github.com/DUElost/stability-test-platform/agent-go/internal/execrunner"
	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/outbox"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/DUElost/stability-test-platform/agent-go/internal/telemetry"
)

// DefaultCapabilities lists the built-in capabilities advertised by stp-agent V2.
var DefaultCapabilities = []string{
	"builtin_adb_wire",
	"durable_outbox",
	"execrunner",
	"v2_six_stage",
}

func main() {
	os.Exit(runCLI(os.Args[1:], os.Getenv, os.Stdout, os.Stderr))
}

func runCLI(args []string, envLookup func(string) string, stdout, stderr io.Writer) int {
	cfg, err := ParseConfig(args, envLookup, stderr)
	if err != nil {
		fmt.Fprintf(stderr, "stp-agent config error: %v\n", err)
		return 2
	}
	if cfg.ShowVersion {
		fmt.Fprintf(stdout, "stp-agent %s\n", cfg.AgentVersion)
		return 0
	}
	if err := cfg.Validate(); err != nil {
		fmt.Fprintf(stderr, "%v\n", err)
		return 2
	}

	if cfg.HealthCheck {
		hcCtx, cancel := context.WithTimeout(context.Background(), cfg.HealthTimeout)
		defer cancel()
		report, hcErr := RunHealthCheck(hcCtx, cfg)
		enc := json.NewEncoder(stdout)
		enc.SetIndent("", "  ")
		_ = enc.Encode(report)
		if hcErr != nil {
			fmt.Fprintf(stderr, "stp-agent health-check failed: %v\n", hcErr)
			return 1
		}
		return 0
	}

	logger := log.New(stderr, "[stp-agent] ", log.LstdFlags|log.LUTC)
	sigCtx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	if err := Run(sigCtx, cfg, logger.Printf); err != nil && !errors.Is(err, context.Canceled) {
		logger.Printf("fatal: %v", err)
		return 1
	}
	return 0
}

// HealthReport is emitted by `stp-agent --health-check` for ADR-0075 D4 30s
// health-window probes and systemd ExecStartPost checks.
type HealthReport struct {
	OK           bool   `json:"ok"`
	HostID       string `json:"host_id"`
	AgentVersion string `json:"agent_version"`
	NATSURL      string `json:"nats_url"`
	NATSOK       bool   `json:"nats_ok"`
	ADBAddr      string `json:"adb_addr"`
	ADBOK        bool   `json:"adb_ok"`
	ADBVersion   int    `json:"adb_version,omitempty"`
	Error        string `json:"error,omitempty"`
}

// RunHealthCheck verifies NATS JetStream topology reachability and optionally
// probes local ADB server TCP 5037 connectivity.
func RunHealthCheck(ctx context.Context, cfg Config) (HealthReport, error) {
	rep := HealthReport{
		HostID:       cfg.HostID,
		AgentVersion: cfg.AgentVersion,
		NATSURL:      natsclient.RedactURL(cfg.NATSURL),
		ADBAddr:      cfg.ADBAddr,
	}

	nc, err := natsclient.Connect(ctx, natsclient.Config{
		URL:    cfg.NATSURL,
		HostID: cfg.HostID,
		Auth:   cfg.NATSAuth,
	})
	if err != nil {
		rep.Error = err.Error()
		return rep, err
	}
	defer nc.Close()

	if err := nc.EnsureTopology(ctx, natsclient.TopologyConfig{StreamMaxBytes: cfg.NATSStreamMaxBytes}); err != nil {
		rep.Error = err.Error()
		return rep, err
	}
	rep.NATSOK = nc.IsConnected()

	adbClient, adbInitErr := adb.NewClient(cfg.ADBAddr)
	if adbInitErr != nil {
		if cfg.RequireADBHealth {
			rep.Error = fmt.Sprintf("adb config error: %v", adbInitErr)
			return rep, adbInitErr
		}
	} else {
		if cfg.ADBBin != "" {
			adbClient.ADBBinary = cfg.ADBBin
		}
		if ver, adbErr := adbClient.HostVersion(ctx); adbErr == nil {
			rep.ADBOK = true
			rep.ADBVersion = ver
		} else if cfg.RequireADBHealth {
			rep.Error = fmt.Sprintf("adb health check failed: %v", adbErr)
			return rep, adbErr
		}
	}

	rep.OK = rep.NATSOK && (!cfg.RequireADBHealth || rep.ADBOK)
	return rep, nil
}

// RuntimeOptions allows tests to inject custom StepExecutor or LogCollectorFactory
// while running the full production Run loop.
type RuntimeOptions struct {
	Executor         engine.StepExecutor
	CollectorFactory engine.LogCollectorFactory
	OnReady          func()
}

// Run starts the complete stp-agent daemon and blocks until ctx is cancelled or
// a fatal transport error occurs.
func Run(ctx context.Context, cfg Config, logf func(string, ...any)) error {
	return RunWithOptions(ctx, cfg, logf, RuntimeOptions{})
}

// RunWithOptions executes the stp-agent daemon with optional test seams.
func RunWithOptions(ctx context.Context, cfg Config, logf func(string, ...any), opts RuntimeOptions) error {
	if err := cfg.Validate(); err != nil {
		return err
	}
	if logf == nil {
		logf = func(string, ...any) {}
	}
	logf("starting %s", cfg.RedactedSummary())

	// 1. Open crash-safe local disk outbox before connecting to NATS so any
	//    unacknowledged JobCompletionReports from prior runs are ready to replay.
	outboxDir := filepath.Join(cfg.StateDir, "outbox")
	obStore, err := outbox.Open(outboxDir)
	if err != nil {
		return fmt.Errorf("stp-agent: open outbox: %w", err)
	}
	if n := obStore.Len(); n > 0 {
		logf("recovered %d unacknowledged completion report(s) from %s", n, outboxDir)
	}

	// 2. Connect NATS JetStream client & idempotently ensure V2 topology.
	nc, err := natsclient.Connect(ctx, natsclient.Config{
		URL:    cfg.NATSURL,
		HostID: cfg.HostID,
		Auth:   cfg.NATSAuth,
		OnDisconnect: func(err error) {
			logf("nats disconnected: %v", err)
		},
		OnReconnect: func(redactedURL string) {
			logf("nats reconnected: %s", redactedURL)
		},
	})
	if err != nil {
		return fmt.Errorf("stp-agent: connect nats: %w", err)
	}
	defer func() {
		_ = nc.Drain()
		nc.Close()
	}()

	if err := nc.EnsureTopology(ctx, natsclient.TopologyConfig{
		StreamMaxBytes: cfg.NATSStreamMaxBytes,
	}); err != nil {
		return fmt.Errorf("stp-agent: ensure nats topology: %w", err)
	}

	// 3. Wire ADB client, outbox dispatcher, execution engine, and telemetry publisher.
	adbClient, err := adb.NewClient(cfg.ADBAddr)
	if err != nil {
		return fmt.Errorf("stp-agent: init adb client: %w", err)
	}
	if cfg.ADBBin != "" {
		adbClient.ADBBinary = cfg.ADBBin
	}

	obDisp, err := outbox.NewDispatcher(obStore, nc, outbox.DispatcherConfig{
		OnError: func(cid string, err error) {
			logf("outbox publish retry cid=%s err=%v", cid, err)
		},
	})
	if err != nil {
		return fmt.Errorf("stp-agent: init outbox dispatcher: %w", err)
	}

	executor := opts.Executor
	if executor == nil {
		runner := &execrunner.Runner{
			BaseEnv: engine.SanitizedSubprocessEnv(os.Environ()),
		}
		defExec := engine.NewDefaultStepExecutor(adbClient, runner, cfg.ScriptsRoot)
		defExec.ADBAddr = cfg.ADBAddr
		defExec.PythonBin = cfg.PythonBin
		executor = defExec
	}

	engMgr, err := engine.NewManager(
		engine.ManagerConfig{
			HostID:                 cfg.HostID,
			FlashKLaneLimit:        cfg.FlashKLaneLimit,
			RequireBootCompleted4A: true,
			OnError: func(jobID int64, stage string, err error) {
				logf("engine job=%d stage=%s err=%v", jobID, stage, err)
			},
		},
		executor,
		nc,
		obDisp,
		opts.CollectorFactory,
		obStore,
	)
	if err != nil {
		return fmt.Errorf("stp-agent: init six-stage engine: %w", err)
	}

	installedPkgs := ScanInstalledPackages(cfg.ScriptsRoot)
	initialCaps := &agentv2.HostCapabilitiesSnapshot{
		HostId:            cfg.HostID,
		AgentVersion:      cfg.AgentVersion,
		PrivVersion:       cfg.PrivVersion,
		Capabilities:      append([]string(nil), DefaultCapabilities...),
		InstalledPackages: installedPkgs,
		FlashKLaneLimit:   clampIntToUint32(cfg.FlashKLaneLimit),
		VbusSlotCount:     cfg.VBUSSlotCount,
		ReportedAtUnixMs:  time.Now().UnixMilli(),
	}

	telPub, err := telemetry.NewPublisher(
		telemetry.PublisherConfig{
			HostID:               cfg.HostID,
			AgentInstanceID:      cfg.AgentInstanceID,
			HeartbeatInterval:    cfg.HeartbeatInterval,
			CapabilitiesInterval: cfg.CapabilitiesInterval,
			MetricsFn: func() telemetry.HostMetrics {
				return telemetry.DefaultHostMetrics(cfg.DiskPath, engMgr.ActiveJobCount)
			},
			OnError: func(stage string, err error) {
				logf("telemetry stage=%s err=%v", stage, err)
			},
		},
		nc,
		adbClient,
		&telemetry.ADBProber{Shell: adbClient},
		initialCaps,
	)
	if err != nil {
		return fmt.Errorf("stp-agent: init telemetry publisher: %w", err)
	}

	// 4. Launch coordinated background loops: outbox replay, telemetry, and STP_COMMANDS consumer.
	runCtx, cancelRun := context.WithCancel(ctx)
	defer cancelRun()

	var wg sync.WaitGroup
	errCh := make(chan error, 3)

	wg.Add(1)
	go func() {
		defer wg.Done()
		if err := obDisp.Run(runCtx); err != nil && !errors.Is(err, context.Canceled) {
			errCh <- fmt.Errorf("outbox dispatcher: %w", err)
		}
	}()

	wg.Add(1)
	go func() {
		defer wg.Done()
		if err := telPub.Run(runCtx); err != nil && !errors.Is(err, context.Canceled) {
			errCh <- fmt.Errorf("telemetry publisher: %w", err)
		}
	}()

	cmdHandler := buildCommandHandler(engMgr, obStore, logf)
	wg.Add(1)
	go func() {
		defer wg.Done()
		if err := nc.ConsumeHostCommands(runCtx, cfg.HostID, cfg.DurableConsumer, cmdHandler); err != nil && !errors.Is(err, context.Canceled) {
			errCh <- fmt.Errorf("command consumer: %w", err)
		}
	}()

	if opts.OnReady != nil {
		opts.OnReady()
	}

	var runErr error
	select {
	case <-ctx.Done():
		runErr = ctx.Err()
	case runErr = <-errCh:
		cancelRun()
	}

	// 5. Graceful shutdown: stop accepting commands, wind down running jobs into
	//    the durable disk outbox, and run one final best-effort outbox flush.
	cancelRun()
	shutdownCtx, cancelShutdown := context.WithTimeout(context.Background(), cfg.ShutdownGrace)
	defer cancelShutdown()

	if err := engMgr.Shutdown(shutdownCtx); err != nil {
		logf("engine shutdown wait timed out: %v", err)
	}
	if obStore.Len() > 0 {
		flushCtx, cancelFlush := context.WithTimeout(context.Background(), 3*time.Second)
		_, _ = obDisp.FlushOnce(flushCtx)
		cancelFlush()
	}
	wg.Wait()
	return runErr
}

func buildCommandHandler(
	engMgr *engine.Manager,
	obStore *outbox.Store,
	logf func(string, ...any),
) natsclient.CommandHandler {
	return func(_ context.Context, cmd natsclient.ReceivedCommand) natsclient.CommandOutcome {
		if cmd.SyncPackages != nil {
			logf("received sync_packages plan_run=%d count=%d", cmd.SyncPackages.PlanRunID, len(cmd.SyncPackages.Packages))
			return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
		}
		if cmd.Envelope == nil {
			return natsclient.CommandOutcome{Disposition: natsclient.CommandTerm}
		}

		switch p := cmd.Envelope.Payload.(type) {
		case *agentv2.Envelope_StageDispatch:
			err := engMgr.Dispatch(p.StageDispatch)
			switch {
			case err == nil:
				return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
			case errors.Is(err, engine.ErrDuplicateJob):
				logf("ignoring duplicate dispatch job=%d epoch=%d", p.StageDispatch.GetJobId(), p.StageDispatch.GetExecutionEpoch())
				return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
			case errors.Is(err, engine.ErrStaleFencing):
				logf("discarding stale-epoch dispatch job=%d epoch=%d: %v", p.StageDispatch.GetJobId(), p.StageDispatch.GetExecutionEpoch(), err)
				return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
			case errors.Is(err, engine.ErrDeviceBusy):
				logf("device busy for dispatch job=%d serial=%s: %v", p.StageDispatch.GetJobId(), p.StageDispatch.GetDeviceSerial(), err)
				return natsclient.CommandOutcome{Disposition: natsclient.CommandNak, NakDelay: 2 * time.Second}
			case errors.Is(err, engine.ErrInvalidDispatch):
				logf("terminating invalid dispatch command: %v", err)
				return natsclient.CommandOutcome{Disposition: natsclient.CommandTerm}
			default:
				logf("dispatch error job=%d: %v", p.StageDispatch.GetJobId(), err)
				return natsclient.CommandOutcome{Disposition: natsclient.CommandNak, NakDelay: 2 * time.Second}
			}

		case *agentv2.Envelope_AbortCommand:
			if err := engMgr.HandleAbort(p.AbortCommand); err != nil {
				logf("abort job=%d ignored: %v", p.AbortCommand.GetJobId(), err)
			}
			return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}

		case *agentv2.Envelope_JobCompletionAck:
			settled, err := obStore.ApplyAck(p.JobCompletionAck)
			if err != nil {
				logf("completion ack cid=%s status=%v err=%v", p.JobCompletionAck.GetCompletionId(), p.JobCompletionAck.GetAckStatus(), err)
			} else if settled {
				logf("completion settled cid=%s status=%v disposition=%s", p.JobCompletionAck.GetCompletionId(), p.JobCompletionAck.GetAckStatus(), p.JobCompletionAck.GetLeaseDisposition())
			}
			return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}

		case *agentv2.Envelope_JobResumeResponse:
			if err := engMgr.HandleResumeResponse(p.JobResumeResponse); err != nil {
				logf("resume response job=%d ignored: %v", p.JobResumeResponse.GetJobId(), err)
			}
			return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}

		default:
			logf("unhandled envelope payload on subject=%s", cmd.Subject)
			return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
		}
	}
}

// ScanInstalledPackages discovers locally installed versioned scripts under
// `<scriptsRoot>/<name>/<version>/` and computes deterministic content SHA-256
// digests for HostCapabilitiesSnapshot admission checks (ADR-0074 D4).
func ScanInstalledPackages(scriptsRoot string) []*agentv2.PackageDigest {
	root := strings.TrimSpace(scriptsRoot)
	if root == "" {
		return nil
	}
	scriptDirs, err := os.ReadDir(root)
	if err != nil {
		return nil
	}
	var out []*agentv2.PackageDigest
	for _, sd := range scriptDirs {
		if !sd.IsDir() || strings.HasPrefix(sd.Name(), ".") {
			continue
		}
		verDirs, err := os.ReadDir(filepath.Join(root, sd.Name()))
		if err != nil {
			continue
		}
		for _, vd := range verDirs {
			if !vd.IsDir() || strings.HasPrefix(vd.Name(), ".") {
				continue
			}
			pkgDir := filepath.Join(root, sd.Name(), vd.Name())
			digest, err := hashDirectoryDeterministic(pkgDir)
			if err != nil {
				continue
			}
			out = append(out, &agentv2.PackageDigest{
				Name:    sd.Name(),
				Version: vd.Name(),
				Kind:    "script",
				Sha256:  digest,
			})
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Name != out[j].Name {
			return out[i].Name < out[j].Name
		}
		return out[i].Version < out[j].Version
	})
	return out
}

func hashDirectoryDeterministic(dir string) (string, error) {
	var files []string
	err := filepath.WalkDir(dir, func(path string, d os.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		if d.IsDir() {
			return nil
		}
		rel, err := filepath.Rel(dir, path)
		if err != nil {
			return err
		}
		files = append(files, filepath.ToSlash(rel))
		return nil
	})
	if err != nil || len(files) == 0 {
		return "", errors.New("empty package directory")
	}
	sort.Strings(files)

	h := sha256.New()
	for _, rel := range files {
		raw, err := os.ReadFile(filepath.Join(dir, filepath.FromSlash(rel)))
		if err != nil {
			return "", err
		}
		h.Write([]byte(rel))
		h.Write([]byte{0})
		h.Write(raw)
		h.Write([]byte{0})
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}
