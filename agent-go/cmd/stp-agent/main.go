// Command stp-agent is the V2 static single-binary Go Agent daemon (ADR-0073,
// ADR-0074, ADR-0075). It connects to NATS JetStream, maintains zero-PG-write
// live device telemetry via native ADB TCP 5037, runs the native Six-Stage
// Execution Engine, synchronizes ADR-0051 script packages on demand, supports
// pull-based atomic self-update with 30s health-window rollback, and guarantees
// crash-safe terminal completion via local disk outbox until JobCompletionAck.
package main

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	"github.com/DUElost/stability-test-platform/agent-go/internal/execrunner"
	"github.com/DUElost/stability-test-platform/agent-go/internal/logfunnel"
	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/objstore"
	"github.com/DUElost/stability-test-platform/agent-go/internal/outbox"
	"github.com/DUElost/stability-test-platform/agent-go/internal/pkgcache"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/DUElost/stability-test-platform/agent-go/internal/telemetry"
	"github.com/DUElost/stability-test-platform/agent-go/internal/updater"
	"google.golang.org/protobuf/proto"
)

// DefaultCapabilities lists the built-in capabilities always advertised by stp-agent V2.
// "pkgcache_adr0051" is advertised dynamically only when a package downloader is configured.
var DefaultCapabilities = []string{
	"builtin_adb_wire",
	"durable_outbox",
	"execrunner",
	"pull_self_update",
	"readonly_topology",
	"v2_six_stage",
}

// ErrRestartForUpdate indicates the daemon completed an atomic self-update swap
// and gracefully wound down active work so the supervisor/systemd can restart it.
var ErrRestartForUpdate = errors.New("stp-agent: restart requested for staged release")

// errReleaseCommitInProgress rejects fast-path StageDispatch while a release
// swap is committing or has committed and a restart is pending. The command is
// Nak'd with delay so the control plane redelivers it to the restarted agent
// instead of starting a job that the imminent shutdown would abort.
var errReleaseCommitInProgress = errors.New("stp-agent: release update in progress")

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
		// Normal daemon mode still owns a pending self-update candidate under
		// systemd: initialize the updater and fail closed via rollback before
		// returning the config error. --health-check / --supervise are not
		// candidate daemon boots and --supervised children are handled by their
		// parent supervisor.
		if !cfg.HealthCheck && !cfg.Supervise && !cfg.SupervisedChild {
			logger := log.New(stderr, "[stp-agent] ", log.LstdFlags|log.LUTC)
			mgr, mErr := newStartupUpdater(cfg, nil)
			if mErr != nil {
				logger.Printf("startup rollback init failed after config error: %v", mErr)
			} else {
				rollbackPendingOnStartupFailure(mgr, false, "config_validate", err, logger.Printf)
			}
		}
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

	if cfg.Supervise {
		childArgs := stripSuperviseFlag(args)
		if err := updater.RunSupervisor(sigCtx, updater.SupervisorConfig{
			BinaryPath:       cfg.BinaryPath,
			ChildArgs:        childArgs,
			StateDir:         filepath.Join(cfg.StateDir, "updater"),
			RequireADBHealth: cfg.RequireADBHealth,
			ShutdownGrace:    cfg.ShutdownGrace,
			Stdout:           stdout,
			Stderr:           stderr,
			Logf:             logger.Printf,
		}); err != nil && !errors.Is(err, context.Canceled) {
			logger.Printf("supervisor fatal: %v", err)
			return 1
		}
		return 0
	}

	err = Run(sigCtx, cfg, logger.Printf)
	switch {
	case err == nil, errors.Is(err, context.Canceled):
		return 0
	case errors.Is(err, ErrRestartForUpdate):
		logger.Printf("exiting with code %d for staged self-update restart", updater.ExitCodeRestartForUpdate)
		return updater.ExitCodeRestartForUpdate
	default:
		logger.Printf("fatal: %v", err)
		return 1
	}
}

func stripSuperviseFlag(args []string) []string {
	out := make([]string, 0, len(args))
	for _, a := range args {
		if a == "--supervise" || a == "-supervise" || strings.HasPrefix(a, "--supervise=") || strings.HasPrefix(a, "-supervise=") {
			continue
		}
		out = append(out, a)
	}
	return out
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

func ensureOrVerifyTopology(ctx context.Context, nc *natsclient.Client, cfg Config) error {
	if err := nc.VerifyTopology(ctx); err == nil {
		return nil
	} else if cfg.ReadOnlyTopology {
		return fmt.Errorf("read-only topology verification failed: %w", err)
	}
	return nc.EnsureTopology(ctx, natsclient.TopologyConfig{
		StreamMaxBytes: cfg.NATSStreamMaxBytes,
	})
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

	if err := ensureOrVerifyTopology(ctx, nc, cfg); err != nil {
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

// RuntimeOptions allows tests to inject custom StepExecutor, LogCollectorFactory,
// PackageDownloader, or ReleaseFetcher while running the full production Run loop.
type RuntimeOptions struct {
	Executor          engine.StepExecutor
	CollectorFactory  engine.LogCollectorFactory
	PackageDownloader pkgcache.PackageDownloader
	ReleaseFetcher    updater.StreamFetcher
	EvidenceSpool     *logfunnel.SpoolManager
	Uploader          *logfunnel.RepresentativeUploader
	OnReady           func()
}

// Run starts the complete stp-agent daemon and blocks until ctx is cancelled,
// a staged self-update triggers restart, or a fatal transport error occurs.
func Run(ctx context.Context, cfg Config, logf func(string, ...any)) error {
	return RunWithOptions(ctx, cfg, logf, RuntimeOptions{})
}

// newStartupUpdater constructs the self-update Manager used for pending-release
// reconciliation. It returns (nil, nil) when the config lacks the paths needed
// to locate state (cfg.Validate will report the missing mandatory fields).
func newStartupUpdater(cfg Config, fetcher updater.StreamFetcher) (*updater.Manager, error) {
	if strings.TrimSpace(cfg.HostID) == "" ||
		strings.TrimSpace(cfg.BinaryPath) == "" ||
		strings.TrimSpace(cfg.StateDir) == "" {
		return nil, nil
	}
	return updater.NewManager(updater.Config{
		HostID:         cfg.HostID,
		CurrentVersion: cfg.AgentVersion,
		BinaryPath:     cfg.BinaryPath,
		StateDir:       filepath.Join(cfg.StateDir, "updater"),
	}, fetcher)
}

func rollbackPendingOnStartupFailure(
	updMgr *updater.Manager,
	supervised bool,
	stage string,
	initErr error,
	logf func(string, ...any),
) {
	if supervised || updMgr == nil || initErr == nil {
		return
	}
	if _, rbErr := updMgr.ReconcilePendingOnStartup(context.Background(), 0, func(context.Context) error {
		return fmt.Errorf("%s: %w", stage, initErr)
	}); rbErr != nil {
		logf("startup rollback triggered after %s error: %v", stage, rbErr)
	}
}

// RunWithOptions executes the stp-agent daemon with optional test seams.
func RunWithOptions(ctx context.Context, cfg Config, logf func(string, ...any), opts RuntimeOptions) error {
	if logf == nil {
		logf = func(string, ...any) {}
	}
	// 1. Initialize updater before cfg.Validate so ANY in-process early startup
	//    failure under systemd (config validation, outbox, NATS, ADB, objstore,
	//    engine, telemetry) rolls back a broken pending candidate (ADR-0075 D4).
	//    Crashes before RunWithOptions is entered (bad ELF, SIGSEGV, init()
	//    panic) are physically outside this process and remain owned by the
	//    --supervise parent (ADR-0075 D4).
	updMgr, updErr := newStartupUpdater(cfg, opts.ReleaseFetcher)
	if updErr != nil {
		return fmt.Errorf("stp-agent: init updater: %w", updErr)
	}
	rollbackPendingOnStartupError := func(stage string, initErr error) {
		rollbackPendingOnStartupFailure(updMgr, cfg.SupervisedChild, stage, initErr, logf)
	}
	if err := cfg.Validate(); err != nil {
		rollbackPendingOnStartupError("config_validate", err)
		return err
	}
	if cfg.HealthTimeout <= 0 {
		cfg.HealthTimeout = 10 * time.Second
	}
	if cfg.ShutdownGrace <= 0 {
		cfg.ShutdownGrace = 15 * time.Second
	}
	logf("starting %s", cfg.RedactedSummary())

	// Open crash-safe local disk outbox before connecting to NATS so any
	// unacknowledged JobCompletionReports from prior runs are ready to replay.
	outboxDir := filepath.Join(cfg.StateDir, "outbox")
	obStore, err := outbox.Open(outboxDir)
	if err != nil {
		rollbackPendingOnStartupError("open_outbox", err)
		return fmt.Errorf("stp-agent: open outbox: %w", err)
	}
	if n := obStore.Len(); n > 0 {
		logf("recovered %d unacknowledged completion report(s) from %s", n, outboxDir)
	}

	// 2. Connect NATS JetStream client & verify (or ensure) V2 topology.
	// reconnectCh is buffered size 1 so OnReconnect never blocks the NATS client
	// callback goroutine and bursts of reconnect events coalesce.
	reconnectCh := make(chan struct{}, 1)
	nc, err := natsclient.Connect(ctx, natsclient.Config{
		URL:    cfg.NATSURL,
		HostID: cfg.HostID,
		Auth:   cfg.NATSAuth,
		OnDisconnect: func(err error) {
			logf("nats disconnected: %v", err)
		},
		OnReconnect: makeReconnectCallback(logf, reconnectCh),
	})
	if err != nil {
		rollbackPendingOnStartupError("nats_connect", err)
		return fmt.Errorf("stp-agent: connect nats: %w", err)
	}
	defer func() {
		_ = nc.Drain()
		nc.Close()
	}()

	if err := ensureOrVerifyTopology(ctx, nc, cfg); err != nil {
		rollbackPendingOnStartupError("nats_topology", err)
		return fmt.Errorf("stp-agent: verify/ensure nats topology: %w", err)
	}

	// 3. Wire ADB client, package cache, outbox dispatcher, execution engine, and telemetry publisher.
	adbClient, err := adb.NewClient(cfg.ADBAddr)
	if err != nil {
		rollbackPendingOnStartupError("init_adb", err)
		return fmt.Errorf("stp-agent: init adb client: %w", err)
	}
	if cfg.ADBBin != "" {
		adbClient.ADBBinary = cfg.ADBBin
	}

	objClient, objErr := objstore.NewClient(objstore.Config{
		ControlPlaneBaseURL: cfg.ControlPlaneURL,
		AgentSecret:         cfg.AgentSecret,
		HostID:              cfg.HostID,
		TempDir:             filepath.Join(cfg.StateDir, "tmp"),
	})
	if objErr != nil {
		rollbackPendingOnStartupError("init_objstore", objErr)
		return fmt.Errorf("stp-agent: init objstore client: %w", objErr)
	}
	pkgDownloader := opts.PackageDownloader
	if pkgDownloader == nil && strings.TrimSpace(cfg.ControlPlaneURL) != "" {
		pkgDownloader = objClient
	}
	pkgCache, err := pkgcache.NewCache(cfg.ScriptsRoot, pkgDownloader)
	if err != nil {
		rollbackPendingOnStartupError("init_pkgcache", err)
		return fmt.Errorf("stp-agent: init pkgcache: %w", err)
	}

	spoolDir := strings.TrimSpace(cfg.EvidenceSpoolDir)
	if spoolDir == "" && strings.TrimSpace(cfg.StateDir) != "" {
		spoolDir = filepath.Join(cfg.StateDir, "evidence_spool")
	}
	evidenceSpool := opts.EvidenceSpool
	if evidenceSpool == nil && spoolDir != "" {
		evidenceSpool, err = logfunnel.OpenSpool(spoolDir, logfunnel.DefaultSpoolRetention)
		if err != nil {
			rollbackPendingOnStartupError("init_evidence_spool", err)
			return fmt.Errorf("stp-agent: init evidence spool: %w", err)
		}
	}

	repUploader := opts.Uploader
	if repUploader == nil && evidenceSpool != nil {
		repUploader, err = logfunnel.NewRepresentativeUploader(logfunnel.UploaderConfig{
			HostID:  cfg.HostID,
			TempDir: filepath.Join(cfg.StateDir, "tmp"),
			Spool:   evidenceSpool,
			Putter:  objClient,
			Pub:     nc,
		})
		if err != nil {
			rollbackPendingOnStartupError("init_representative_uploader", err)
			return fmt.Errorf("stp-agent: init representative uploader: %w", err)
		}
	}

	collectorFactory := opts.CollectorFactory
	if collectorFactory == nil && cfg.LogFunnelEnabled {
		collectorFactory = logfunnel.NewPlatformCollectorFactory(logfunnel.RouterConfig{
			Device: adbClient,
			Spool:  evidenceSpool,
			Collector: logfunnel.CollectorConfig{
				PollInterval: cfg.LogFunnelPollInterval,
			},
		})
	}

	obDisp, err := outbox.NewDispatcher(obStore, nc, outbox.DispatcherConfig{
		OnError: func(cid string, err error) {
			logf("outbox publish retry cid=%s err=%v", cid, err)
		},
	})
	if err != nil {
		rollbackPendingOnStartupError("init_outbox_dispatcher", err)
		return fmt.Errorf("stp-agent: init outbox dispatcher: %w", err)
	}

	// Shared runtime context + outbox resume handoff coordinator are created
	// before the engine so terminal handoff lifecycle hooks can bind to them
	// (#4776 R4-B). The context only propagates cancellation before loops start.
	runCtx, cancelRun := context.WithCancel(ctx)
	defer cancelRun()
	var wg sync.WaitGroup
	resumeCoord := newOutboxResumeCoordinator(runCtx, nc, obStore, obDisp, cfg.HostID, &wg, logf)

	executor := opts.Executor
	if executor == nil {
		runner := &execrunner.Runner{
			BaseEnv: engine.SanitizedSubprocessEnv(os.Environ()),
		}
		defExec := engine.NewDefaultStepExecutor(adbClient, runner, cfg.ScriptsRoot)
		defExec.ADBAddr = cfg.ADBAddr
		defExec.ADBBin = cfg.ADBBin
		defExec.JobLogsRoot = filepath.Join(cfg.StateDir, "job_logs")
		defExec.PythonBin = cfg.PythonBin
		executor = defExec
	}

	engMgr, err := engine.NewManager(
		engine.ManagerConfig{
			HostID:                 cfg.HostID,
			FlashKLaneLimit:        cfg.FlashKLaneLimit,
			RequireBootCompleted4A: true,
			JobLogsRoot:            filepath.Join(cfg.StateDir, "job_logs"),
			CustomArtifactUploader: objClient,
			Custom4CProgressSink:   nc,
			OnError: func(jobID int64, stage string, err error) {
				logf("engine job=%d stage=%s err=%v", jobID, stage, err)
			},
			OnPrepareTerminalResumeHandoff: func(report *agentv2.JobCompletionReport, activeResumeRequestID string) {
				resumeCoord.RegisterHandoff(report, activeResumeRequestID)
			},
			OnCancelTerminalResumeHandoff: func(completionID string) {
				resumeCoord.ClearHandoff(completionID)
			},
			OnFinalizeTerminalResumeHandoff: func(report *agentv2.JobCompletionReport, activeResumeRequestID string, promotedEpoch uint64) {
				resumeCoord.FinalizeTerminalHandoff(report, activeResumeRequestID, promotedEpoch)
			},
		},
		executor,
		nc,
		obDisp,
		collectorFactory,
		obStore,
	)
	if err != nil {
		rollbackPendingOnStartupError("init_engine", err)
		return fmt.Errorf("stp-agent: init six-stage engine: %w", err)
	}

	buildCapsSnapshot := func() *agentv2.HostCapabilitiesSnapshot {
		caps := append([]string(nil), DefaultCapabilities...)
		if pkgDownloader != nil {
			caps = append(caps, "pkgcache_adr0051")
		}
		if cfg.LogFunnelEnabled || repUploader != nil {
			caps = append(caps, "log_funnel_4b")
		}
		return &agentv2.HostCapabilitiesSnapshot{
			HostId:            cfg.HostID,
			AgentVersion:      cfg.AgentVersion,
			PrivVersion:       cfg.PrivVersion,
			Capabilities:      caps,
			InstalledPackages: ScanInstalledPackages(cfg.ScriptsRoot),
			FlashKLaneLimit:   clampIntToUint32(cfg.FlashKLaneLimit),
			VbusSlotCount:     cfg.VBUSSlotCount,
			ReportedAtUnixMs:  time.Now().UnixMilli(),
		}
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
		buildCapsSnapshot(),
	)
	if err != nil {
		rollbackPendingOnStartupError("init_telemetry", err)
		return fmt.Errorf("stp-agent: init telemetry publisher: %w", err)
	}

	// ADR-0075 D4 startup health verification: verify NATS connection, optional local ADB
	// connectivity, and initial host_capabilities KV publication before promoting a pending
	// self-update (systemd mode) or signaling readiness to the parent supervisor (--supervise).
	verifyStartupHealth := func(hctx context.Context) (adbOK bool, err error) {
		if !nc.IsConnected() {
			return false, errors.New("nats disconnected during startup health check")
		}
		if _, adbErr := adbClient.HostVersion(hctx); adbErr == nil {
			adbOK = true
		} else if cfg.RequireADBHealth {
			return false, fmt.Errorf("adb unreachable: %w", adbErr)
		}
		if capErr := telPub.PublishCapabilitiesOnce(hctx); capErr != nil {
			return adbOK, fmt.Errorf("initial host_capabilities publish failed: %w", capErr)
		}
		return adbOK, nil
	}

	if !cfg.SupervisedChild && updMgr != nil {
		if res, rbErr := updMgr.ReconcilePendingOnStartup(ctx, 0, func(hctx context.Context) error {
			return verifyStartupHealthWithRetry(hctx, verifyStartupHealth, logf)
		}); rbErr != nil {
			logf("pending release startup reconcile failed: %v", rbErr)
			return rbErr
		} else if res != nil {
			logf("promoted pending release %s -> %s", res.GetReleaseId(), res.GetCurrentVersion())
		}
	} else if cfg.SupervisedChild && strings.TrimSpace(cfg.ReadyFile) != "" {
		// Align supervised child readiness window with supervisor's effective health window
		// (default 30s per ADR-0075 D4) instead of truncating at the 10s CLI health-check timeout.
		readyTimeout := cfg.SupervisedHealthWindow
		if readyTimeout <= 0 {
			readyTimeout = time.Duration(updater.DefaultHealthWindowSeconds) * time.Second
			if cfg.HealthTimeout > readyTimeout {
				readyTimeout = cfg.HealthTimeout
			}
		}
		readyCtx, cancelReady := context.WithTimeout(ctx, readyTimeout)
		var (
			adbOK bool
			hErr  error
		)
		for {
			adbOK, hErr = verifyStartupHealth(readyCtx)
			if hErr == nil || readyCtx.Err() != nil {
				break
			}
			timer := time.NewTimer(250 * time.Millisecond)
			select {
			case <-readyCtx.Done():
				timer.Stop()
			case <-timer.C:
			}
		}
		cancelReady()
		if hErr != nil {
			return fmt.Errorf("stp-agent: supervised startup health failed: %w", hErr)
		}
		if wErr := updater.WriteReadyMarker(cfg.ReadyFile, updater.ReadyMarker{
			PID:                   os.Getpid(),
			HostID:                cfg.HostID,
			AgentVersion:          cfg.AgentVersion,
			NATSOK:                true,
			ADBOK:                 adbOK,
			CapabilitiesPublished: true,
			ReadyAtUnixMs:         time.Now().UnixMilli(),
		}); wErr != nil {
			return fmt.Errorf("stp-agent: write supervised ready marker: %w", wErr)
		}
	}

	if updMgr != nil {
		if flushed, ferr := updMgr.FlushPendingResult(ctx, nc); ferr != nil {
			logf("pending release result flush deferred: %v", ferr)
		} else if flushed {
			logf("published persisted AgentReleaseResult to STP_EVENTS")
		}
	}

	// 4. Launch coordinated background loops: outbox replay, telemetry, release-result flush, and STP_COMMANDS consumer.
	errCh := make(chan error, 4)
	restartCh := make(chan struct{}, 1)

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
		runReconnectRecoveryLoop(
			runCtx,
			reconnectCh,
			engMgr.RefreshAllProgressKV,
			obDisp.Notify,
			func(c context.Context) { engMgr.ResumeActiveJobs(c, 0, 0, 0) },
			logf,
		)
	}()

	wg.Add(1)
	go func() {
		defer wg.Done()
		if err := telPub.Run(runCtx); err != nil && !errors.Is(err, context.Canceled) {
			errCh <- fmt.Errorf("telemetry publisher: %w", err)
		}
	}()

	if updMgr != nil {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ticker := time.NewTicker(2 * time.Second)
			defer ticker.Stop()
			for {
				select {
				case <-runCtx.Done():
					return
				case <-ticker.C:
					if flushed, ferr := updMgr.FlushPendingResult(runCtx, nc); ferr != nil && runCtx.Err() == nil {
						logf("periodic release result flush retry: %v", ferr)
					} else if flushed {
						logf("published persisted AgentReleaseResult to STP_EVENTS")
					}
				}
			}
		}()
	}

	cmdHandler := buildCommandHandler(
		engMgr,
		obStore,
		pkgCache,
		updMgr,
		repUploader,
		nc,
		func() { telPub.UpdateCapabilities(buildCapsSnapshot()) },
		func() {
			select {
			case restartCh <- struct{}{}:
			default:
			}
		},
		logf,
		withOutboxResumeCoordinator(resumeCoord),
	)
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
	case <-restartCh:
		runErr = ErrRestartForUpdate
		cancelRun()
	case runErr = <-errCh:
		cancelRun()
	}

	// 5. Graceful shutdown: stop accepting commands, run bounded 5A disarm on active
	//    jobs into the durable disk outbox, and run one final best-effort flush.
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

const (
	startupHealthRetryInitialBackoff = 250 * time.Millisecond
	startupHealthRetryMaxBackoff     = 2 * time.Second
)

// verifyStartupHealthWithRetry retries verifyStartupHealth with exponential
// backoff until it succeeds or hctx expires. The bound is the ADR-0075 D4
// health window so a single transient failure never triggers a false rollback.
func verifyStartupHealthWithRetry(
	hctx context.Context,
	verify func(context.Context) (bool, error),
	logf func(string, ...any),
) error {
	backoff := startupHealthRetryInitialBackoff
	for {
		_, err := verify(hctx)
		if err == nil {
			return nil
		}
		if hctx.Err() != nil {
			return fmt.Errorf("startup health window exhausted: %w (last error: %v)", hctx.Err(), err)
		}
		if logf != nil {
			logf("startup health check failed, retrying in %v: %v", backoff, err)
		}
		timer := time.NewTimer(backoff)
		select {
		case <-hctx.Done():
			timer.Stop()
			return fmt.Errorf("startup health window exhausted: %w (last error: %v)", hctx.Err(), err)
		case <-timer.C:
		}
		if backoff < startupHealthRetryMaxBackoff {
			backoff *= 2
			if backoff > startupHealthRetryMaxBackoff {
				backoff = startupHealthRetryMaxBackoff
			}
		}
	}
}

// releaseDispatchGate serializes fast-path StageDispatch with the final
// on-disk commit phase of AgentReleaseNotice (updater.CommitGuard). It closes
// the TOCTOU window where a job dispatched while the candidate binary was
// downloading in a slow worker would otherwise race ApplyRelease's backup /
// pending_release.json / os.Rename critical section.
type releaseDispatchGate struct {
	mu        sync.Mutex
	engMgr    *engine.Manager
	committed bool
}

func newReleaseDispatchGate(engMgr *engine.Manager) *releaseDispatchGate {
	return &releaseDispatchGate{engMgr: engMgr}
}

// acquireCommit implements updater.CommitGuard: it atomically checks that no
// job is active and, when idle, holds the gate across the caller's commit
// critical section. finish(true) keeps new dispatches rejected until restart;
// finish(false) reopens dispatch after an aborted commit.
func (g *releaseDispatchGate) acquireCommit() (func(committed bool), uint32) {
	g.mu.Lock()
	if g.committed {
		g.mu.Unlock()
		return nil, 0
	}
	if g.engMgr != nil {
		if active := g.engMgr.ActiveJobCount(); active > 0 {
			g.mu.Unlock()
			return nil, active
		}
	}
	var once sync.Once
	return func(committed bool) {
		once.Do(func() {
			if committed {
				g.committed = true
			}
			g.mu.Unlock()
		})
	}, 0
}

// dispatch runs engMgr.Dispatch while holding the gate so it cannot overlap
// the release commit critical section.
func (g *releaseDispatchGate) dispatch(fn func() error) error {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.committed {
		return errReleaseCommitInProgress
	}
	return fn()
}

const (
	defaultOutboxResumeMaxAttempts    = 3
	defaultOutboxResumeAttemptTimeout = 10 * time.Second
	defaultOutboxResumeInitialBackoff = 2 * time.Second
)

// outboxResumeHandoff tracks an unresolved active-job recovery request_id that
// must be inherited by the outbox coordinator across the active→outbox
// lifecycle transition (#4776 R4).
type outboxResumeHandoff struct {
	requestID  string
	jobID      int64
	epoch      uint64
	leaseToken uint64
}

// outboxResumeCoordinator resolves durable outbox entries whose terminal
// JobCompletionAck reported unknown_job_requires_resume_handshake or
// lease_expired, and absorbs late active-job grants / stale_epoch ACKs across
// the active→outbox handoff window. It runs at most one bounded
// JobResumeRequest/Response handshake per (job_id, completion_id), promotes the
// outbox entry to the granted epoch, deletes it only on a definitive Class 1
// rejection, and never deletes a report on transient failures, ambiguous
// stale-epoch rejections, or timeouts.
type outboxResumeCoordinator struct {
	ctx       context.Context
	pub       outbox.EnvelopePublisher
	store     *outbox.Store
	disp      *outbox.Dispatcher
	hostID    string
	wg        *sync.WaitGroup
	logf      func(string, ...any)
	bootNonce string
	pubSeq    atomic.Uint64

	maxAttempts    int
	attemptTimeout time.Duration
	initialBackoff time.Duration

	mu       sync.Mutex
	active   map[string]struct{}
	pending  map[string]chan *agentv2.JobResumeResponse
	handoffs map[string]outboxResumeHandoff
}

func newOutboxResumeCoordinator(
	ctx context.Context,
	pub outbox.EnvelopePublisher,
	store *outbox.Store,
	disp *outbox.Dispatcher,
	hostID string,
	wg *sync.WaitGroup,
	logf func(string, ...any),
) *outboxResumeCoordinator {
	if logf == nil {
		logf = func(string, ...any) {}
	}
	return &outboxResumeCoordinator{
		ctx:            ctx,
		pub:            pub,
		store:          store,
		disp:           disp,
		hostID:         hostID,
		wg:             wg,
		logf:           logf,
		bootNonce:      generateOutboxResumeBootNonce(),
		maxAttempts:    defaultOutboxResumeMaxAttempts,
		attemptTimeout: defaultOutboxResumeAttemptTimeout,
		initialBackoff: defaultOutboxResumeInitialBackoff,
		active:         make(map[string]struct{}),
		pending:        make(map[string]chan *agentv2.JobResumeResponse),
		handoffs:       make(map[string]outboxResumeHandoff),
	}
}

// Trigger starts a single-flight outbox resume handshake for rep. Repeated
// triggers for the same (job_id, completion_id) while one is running are
// ignored.
func (c *outboxResumeCoordinator) Trigger(rep *agentv2.JobCompletionReport) {
	if c == nil || rep == nil || rep.GetJobId() <= 0 || strings.TrimSpace(rep.GetCompletionId()) == "" {
		return
	}
	if c.ctx == nil || c.ctx.Err() != nil {
		return
	}
	key := fmt.Sprintf("%d|%s", rep.GetJobId(), rep.GetCompletionId())
	c.mu.Lock()
	if c.active == nil {
		c.active = make(map[string]struct{})
	}
	if _, busy := c.active[key]; busy {
		c.mu.Unlock()
		return
	}
	c.active[key] = struct{}{}
	c.mu.Unlock()

	cloned := proto.Clone(rep).(*agentv2.JobCompletionReport)
	run := func() {
		defer func() {
			c.mu.Lock()
			delete(c.active, key)
			c.mu.Unlock()
		}()
		c.run(cloned)
	}
	if c.wg != nil {
		c.wg.Add(1)
		go func() {
			defer c.wg.Done()
			run()
		}()
		return
	}
	go run()
}

// HandleResponse routes a JobResumeResponse delivered while the job is no
// longer active in the engine to the pending outbox resume attempt.
//
// If no waiter matches and the response is granted=true, the late grant is
// absorbed by promoting any matching lower-epoch outbox report by
// (job_id, lease_fencing_token) (R4-A). Unmatched granted=false responses are
// ignored with a log and never delete disk state (R1).
func (c *outboxResumeCoordinator) HandleResponse(resp *agentv2.JobResumeResponse) {
	if c == nil || resp == nil {
		return
	}
	requestID := strings.TrimSpace(resp.GetRequestId())
	if requestID != "" {
		c.mu.Lock()
		ch := c.pending[requestID]
		c.mu.Unlock()
		if ch != nil {
			select {
			case ch <- proto.Clone(resp).(*agentv2.JobResumeResponse):
			default:
			}
			return
		}
	}
	if !resp.GetGranted() {
		c.logf("ignoring unmatched JobResumeResponse granted=false request_id=%s job=%d reject_reason=%q; keeping outbox entry",
			requestID, resp.GetJobId(), strings.TrimSpace(resp.GetRejectReason()))
		return
	}
	if resp.GetJobId() <= 0 || resp.GetLeaseFencingToken() <= 0 || resp.GetGrantedExecutionEpoch() <= 0 || c.store == nil {
		return
	}
	oldID, promoted, changed, err := c.store.PromoteByJobFence(
		resp.GetJobId(),
		resp.GetLeaseFencingToken(),
		resp.GetGrantedExecutionEpoch(),
	)
	if err != nil {
		c.logf("WARN outbox late granted PromoteByJobFence failed job=%d token=%d epoch=%d err=%v",
			resp.GetJobId(), resp.GetLeaseFencingToken(), resp.GetGrantedExecutionEpoch(), err)
		return
	}
	if !changed || promoted == nil {
		return
	}
	c.ClearHandoff(oldID)
	c.logf("outbox late granted promoted cid=%s job=%d epoch->%d completion_id=%s request_id=%s",
		oldID, resp.GetJobId(), promoted.GetExecutionEpoch(), promoted.GetCompletionId(), requestID)
	if c.disp != nil {
		c.disp.Notify()
	}
}

// RegisterHandoff records an unresolved active-job recovery request_id for a
// terminal completion report before it is durably enqueued. run() inherits
// this request_id so Unit 2 branch A/A2 idempotent replay recognizes it.
func (c *outboxResumeCoordinator) RegisterHandoff(report *agentv2.JobCompletionReport, activeResumeRequestID string) {
	if c == nil || report == nil ||
		report.GetJobId() <= 0 ||
		strings.TrimSpace(report.GetCompletionId()) == "" ||
		strings.TrimSpace(activeResumeRequestID) == "" {
		return
	}
	completionID := report.GetCompletionId()
	c.mu.Lock()
	if c.handoffs == nil {
		c.handoffs = make(map[string]outboxResumeHandoff)
	}
	c.handoffs[completionID] = outboxResumeHandoff{
		requestID:  activeResumeRequestID,
		jobID:      report.GetJobId(),
		epoch:      report.GetExecutionEpoch(),
		leaseToken: report.GetLeaseFencingToken(),
	}
	c.mu.Unlock()
	c.logf("outbox terminal resume handoff registered cid=%s job=%d epoch=%d lease=%d request_id=%s",
		completionID, report.GetJobId(), report.GetExecutionEpoch(), report.GetLeaseFencingToken(), activeResumeRequestID)
}

// ClearHandoff removes the pending handoff marker for completionID.
func (c *outboxResumeCoordinator) ClearHandoff(completionID string) {
	if c == nil {
		return
	}
	cleanID := strings.TrimSpace(completionID)
	if cleanID == "" {
		return
	}
	c.mu.Lock()
	delete(c.handoffs, cleanID)
	c.mu.Unlock()
}

// InterceptStaleEpochAck reports whether a normal completion ACK with
// detail="stale_epoch" belongs to a pending active→outbox handoff whose
// inherited request_id is still being verified. Such an ACK must NOT delete the
// unsettled report; ordinary stale_epoch ACKs without a fence-matching handoff
// keep the existing ApplyAck cleanup path.
func (c *outboxResumeCoordinator) InterceptStaleEpochAck(ack *agentv2.JobCompletionAck) bool {
	if c == nil || ack == nil {
		return false
	}
	if ack.GetAckStatus() != agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE ||
		strings.TrimSpace(ack.GetDetail()) != "stale_epoch" {
		return false
	}
	completionID := strings.TrimSpace(ack.GetCompletionId())
	if completionID == "" {
		return false
	}
	c.mu.Lock()
	h, ok := c.handoffs[completionID]
	c.mu.Unlock()
	if !ok || strings.TrimSpace(h.requestID) == "" {
		return false
	}
	return h.jobID == ack.GetJobId() &&
		h.epoch == ack.GetExecutionEpoch() &&
		h.leaseToken == ack.GetLeaseFencingToken()
}

// requestIDFor returns the inherited R_active request_id for rep when a
// fence-matching handoff is registered.
func (c *outboxResumeCoordinator) requestIDFor(rep *agentv2.JobCompletionReport) (string, bool) {
	if c == nil || rep == nil {
		return "", false
	}
	c.mu.Lock()
	h, ok := c.handoffs[rep.GetCompletionId()]
	c.mu.Unlock()
	if !ok {
		return "", false
	}
	if strings.TrimSpace(h.requestID) == "" ||
		h.jobID != rep.GetJobId() ||
		h.epoch != rep.GetExecutionEpoch() ||
		h.leaseToken != rep.GetLeaseFencingToken() {
		return "", false
	}
	return h.requestID, true
}

// FinalizeTerminalHandoff runs after the terminal report has been durably
// enqueued and the active handle has been released. When the epoch advanced
// during enqueue (late granted=true), it promotes the freshly persisted report
// immediately; otherwise it triggers the single-flight coordinator using the
// inherited R_active handoff.
func (c *outboxResumeCoordinator) FinalizeTerminalHandoff(
	report *agentv2.JobCompletionReport,
	activeResumeRequestID string,
	promotedEpoch uint64,
) {
	if c == nil || report == nil {
		return
	}
	if promotedEpoch > report.GetExecutionEpoch() {
		if c.store != nil {
			promoted, changed, err := c.store.PromoteEpoch(
				report.GetCompletionId(),
				report.GetJobId(),
				report.GetLeaseFencingToken(),
				promotedEpoch,
			)
			if err != nil {
				c.logf("WARN outbox terminal handoff promote failed cid=%s job=%d epoch=%d->%d err=%v",
					report.GetCompletionId(), report.GetJobId(), report.GetExecutionEpoch(), promotedEpoch, err)
				return
			}
			c.ClearHandoff(report.GetCompletionId())
			if promoted != nil {
				c.logf("outbox terminal handoff promoted cid=%s job=%d epoch=%d->%d completion_id=%s changed=%t",
					report.GetCompletionId(), report.GetJobId(), report.GetExecutionEpoch(), promoted.GetExecutionEpoch(), promoted.GetCompletionId(), changed)
			} else {
				c.logf("outbox terminal handoff target already settled cid=%s job=%d epoch=%d->%d",
					report.GetCompletionId(), report.GetJobId(), report.GetExecutionEpoch(), promotedEpoch)
			}
		} else {
			c.ClearHandoff(report.GetCompletionId())
		}
		if c.disp != nil {
			c.disp.Notify()
		}
		return
	}
	if strings.TrimSpace(activeResumeRequestID) == "" {
		return
	}
	// OnPrepareTerminalResumeHandoff already registered handoffs[completionID];
	// Trigger starts the bounded handshake that inherits R_active.
	c.Trigger(report)
}

func (c *outboxResumeCoordinator) run(rep *agentv2.JobCompletionReport) {
	maxAttempts := c.maxAttempts
	if maxAttempts <= 0 {
		maxAttempts = defaultOutboxResumeMaxAttempts
	}
	attemptTimeout := c.attemptTimeout
	if attemptTimeout <= 0 {
		attemptTimeout = defaultOutboxResumeAttemptTimeout
	}
	backoff := c.initialBackoff
	if backoff <= 0 {
		backoff = defaultOutboxResumeInitialBackoff
	}
	if c.store == nil {
		c.logf("outbox resume skipped cid=%s job=%d: nil outbox store", rep.GetCompletionId(), rep.GetJobId())
		return
	}
	// Inherit an unresolved active R_active request_id across the active→outbox
	// handoff; otherwise fall back to the deterministic outbox request_id across
	// attempts, trigger waves and process restarts. Nats-Msg-Id stays unique per
	// publish.
	requestID, inherited := c.requestIDFor(rep)
	if !inherited {
		requestID = outboxResumeRequestID(rep)
	}

	for attempt := 1; attempt <= maxAttempts; attempt++ {
		if c.ctx == nil || c.ctx.Err() != nil {
			return
		}
		cur, ok := c.store.Get(rep.GetCompletionId())
		if !ok {
			return
		}
		if cur.GetJobId() != rep.GetJobId() ||
			cur.GetExecutionEpoch() != rep.GetExecutionEpoch() ||
			cur.GetLeaseFencingToken() != rep.GetLeaseFencingToken() {
			return
		}
		ch := make(chan *agentv2.JobResumeResponse, 1)
		c.registerPending(requestID, ch)
		resp, err := c.publishAndAwait(rep, requestID, attempt, attemptTimeout, ch)
		c.unregisterPending(requestID, ch)
		if err != nil {
			if c.ctx == nil || c.ctx.Err() != nil {
				c.logf("outbox resume interrupted by shutdown cid=%s job=%d", rep.GetCompletionId(), rep.GetJobId())
				return
			}
			c.logf("outbox resume attempt %d/%d cid=%s job=%d failed: %v",
				attempt, maxAttempts, rep.GetCompletionId(), rep.GetJobId(), err)
			if attempt >= maxAttempts {
				break
			}
			if !c.waitBackoff(backoff) {
				return
			}
			backoff *= 2
			continue
		}
		if resp == nil {
			continue
		}
		if resp.GetJobId() != rep.GetJobId() ||
			resp.GetLeaseFencingToken() != rep.GetLeaseFencingToken() ||
			strings.TrimSpace(resp.GetRequestId()) != requestID {
			c.logf("outbox resume response fencing mismatch cid=%s job=%d request_id=%s resp_job=%d resp_token=%d",
				rep.GetCompletionId(), rep.GetJobId(), requestID, resp.GetJobId(), resp.GetLeaseFencingToken())
			if attempt >= maxAttempts {
				break
			}
			if !c.waitBackoff(backoff) {
				return
			}
			backoff *= 2
			continue
		}
		if resp.GetGranted() {
			promoted, changed, promoteErr := c.store.PromoteEpoch(
				rep.GetCompletionId(),
				rep.GetJobId(),
				rep.GetLeaseFencingToken(),
				resp.GetGrantedExecutionEpoch(),
			)
			if promoteErr != nil {
				c.logf("outbox resume promote failed cid=%s job=%d err=%v", rep.GetCompletionId(), rep.GetJobId(), promoteErr)
				return
			}
			if promoted == nil {
				c.ClearHandoff(rep.GetCompletionId())
				c.logf("outbox resume granted target already promoted/settled cid=%s job=%d epoch=%d->%d inherited_active=%t",
					rep.GetCompletionId(), rep.GetJobId(), rep.GetExecutionEpoch(), resp.GetGrantedExecutionEpoch(), inherited)
				if c.disp != nil {
					c.disp.Notify()
				}
				return
			}
			c.ClearHandoff(rep.GetCompletionId())
			c.logf("outbox resume granted cid=%s job=%d epoch=%d->%d completion_id=%s changed=%t inherited_active=%t",
				rep.GetCompletionId(), rep.GetJobId(), rep.GetExecutionEpoch(), promoted.GetExecutionEpoch(), promoted.GetCompletionId(), changed, inherited)
			if c.disp != nil {
				c.disp.Notify()
			}
			return
		}
		// Rejection binding (R1/R2): only reject the still-persisted epoch that
		// sent the request. Re-check the outbox entry before any deletion.
		cur, ok = c.store.Get(rep.GetCompletionId())
		if !ok {
			return
		}
		if cur.GetJobId() != rep.GetJobId() ||
			cur.GetExecutionEpoch() != rep.GetExecutionEpoch() ||
			cur.GetLeaseFencingToken() != rep.GetLeaseFencingToken() {
			return
		}
		reason := strings.TrimSpace(resp.GetRejectReason())
		if !isDefinitiveOutboxRejectReason(reason) {
			if reason == "stale_execution_epoch" {
				// Even the inherited R_active is rejected: a real split-brain
				// actor has advanced the epoch. Clear the handoff marker (still
				// do NOT delete disk here) so the next normal stale_epoch ACK
				// converges through the authoritative completion/ACK chain.
				c.ClearHandoff(rep.GetCompletionId())
				c.logf("WARN outbox resume stale_execution_epoch cid=%s job=%d epoch=%d; cleared handoff, retaining durable outbox entry",
					rep.GetCompletionId(), rep.GetJobId(), rep.GetExecutionEpoch())
			} else {
				// Unknown/ambiguous reason: never delete a durable report from
				// the resume coordinator (one-way disk gate); keep handoff too.
				c.logf("WARN outbox resume non-definitive rejection cid=%s job=%d epoch=%d reason=%q; retaining durable outbox entry and handoff",
					rep.GetCompletionId(), rep.GetJobId(), rep.GetExecutionEpoch(), reason)
			}
			return
		}
		// Class 1 definitive rejection: the job is terminal or lost its lease.
		// Clear the handoff marker and safely settle the dead outbox entry to
		// prevent an endless resend loop.
		c.ClearHandoff(rep.GetCompletionId())
		settled, ackErr := c.store.ApplyAck(&agentv2.JobCompletionAck{
			CompletionId:      rep.GetCompletionId(),
			JobId:             rep.GetJobId(),
			ExecutionEpoch:    rep.GetExecutionEpoch(),
			LeaseFencingToken: rep.GetLeaseFencingToken(),
			AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
			Detail:            "resume_rejected:" + reason,
			AckedAtUnixMs:     time.Now().UnixMilli(),
		})
		c.logf("outbox resume rejected cid=%s job=%d reason=%q settled=%t err=%v",
			rep.GetCompletionId(), rep.GetJobId(), reason, settled, ackErr)
		return
	}
	c.logf("outbox resume exhausted cid=%s job=%d attempts=%d; keeping durable outbox entry",
		rep.GetCompletionId(), rep.GetJobId(), maxAttempts)
}

func (c *outboxResumeCoordinator) publishAndAwait(
	rep *agentv2.JobCompletionReport,
	requestID string,
	attempt int,
	attemptTimeout time.Duration,
	ch <-chan *agentv2.JobResumeResponse,
) (*agentv2.JobResumeResponse, error) {
	if c.pub == nil {
		return nil, errors.New("outbox resume publisher is nil")
	}
	nowMs := time.Now().UnixMilli()
	hostID := strings.TrimSpace(c.hostID)
	if hostID == "" {
		hostID = rep.GetHostId()
	}
	req := &agentv2.JobResumeRequest{
		RequestId:             requestID,
		JobId:                 rep.GetJobId(),
		HostId:                hostID,
		DeviceSerial:          rep.GetDeviceSerial(),
		CurrentExecutionEpoch: rep.GetExecutionEpoch(),
		LeaseFencingToken:     rep.GetLeaseFencingToken(),
		ResumeAttempt:         uint32(attempt),
		RequestedAtUnixMs:     nowMs,
	}
	env := &agentv2.Envelope{
		SchemaVersion:   2,
		TraceId:         fmt.Sprintf("outbox-resume:%d:%s", rep.GetJobId(), requestID),
		EmittedAtUnixMs: nowMs,
		Payload: &agentv2.Envelope_JobResumeRequest{
			JobResumeRequest: req,
		},
	}
	baseCtx := c.ctx
	if baseCtx == nil {
		baseCtx = context.Background()
	}
	attemptCtx, cancel := context.WithTimeout(baseCtx, attemptTimeout)
	defer cancel()
	// requestID is stable per outbox entry; Nats-Msg-Id must be unique per
	// publish so JetStream's 2-minute dedupe window never swallows retries.
	bootNonce := c.bootNonce
	if bootNonce == "" {
		bootNonce = "outbox"
	}
	msgID := fmt.Sprintf("resume:%s:a%d:%s:%d", requestID, attempt, bootNonce, c.pubSeq.Add(1))
	if _, err := c.pub.PublishEventEnvelope(
		attemptCtx,
		natsclient.JobEventSubject(rep.GetJobId(), "resume_request"),
		msgID,
		env,
	); err != nil {
		return nil, fmt.Errorf("publish JobResumeRequest: %w", err)
	}
	select {
	case resp := <-ch:
		return resp, nil
	case <-attemptCtx.Done():
		return nil, attemptCtx.Err()
	}
}

func (c *outboxResumeCoordinator) registerPending(requestID string, ch chan *agentv2.JobResumeResponse) {
	c.mu.Lock()
	if c.pending == nil {
		c.pending = make(map[string]chan *agentv2.JobResumeResponse)
	}
	c.pending[requestID] = ch
	c.mu.Unlock()
}

func (c *outboxResumeCoordinator) unregisterPending(requestID string, ch chan *agentv2.JobResumeResponse) {
	c.mu.Lock()
	if cur := c.pending[requestID]; cur == ch {
		delete(c.pending, requestID)
	}
	c.mu.Unlock()
}

func (c *outboxResumeCoordinator) waitBackoff(d time.Duration) bool {
	if c.ctx == nil {
		return false
	}
	if d <= 0 {
		return c.ctx.Err() == nil
	}
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-c.ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}

// outboxResumeRequestID returns the deterministic stable request_id for a
// persisted outbox entry. It is identical across retries, trigger waves, and
// process restarts so Unit 2 branch A/A2 idempotent replay recognizes it.
func outboxResumeRequestID(rep *agentv2.JobCompletionReport) string {
	return fmt.Sprintf("outbox-resume-%s-e%d-l%d",
		rep.GetCompletionId(), rep.GetExecutionEpoch(), rep.GetLeaseFencingToken())
}

// isDefinitiveOutboxRejectReason classifies Class 1 reject_reasons that are
// definitively unrecoverable (terminal job / lost lease / identity mismatch).
// Class 2 stale_execution_epoch and unknown reasons return false so the outbox
// coordinator never deletes a durable report on an ambiguous rejection.
func isDefinitiveOutboxRejectReason(reason string) bool {
	r := strings.TrimSpace(reason)
	if strings.HasPrefix(r, "job_already_terminal:") {
		return true
	}
	switch r {
	case "job_not_found",
		"stream_state_missing",
		"lease_missing",
		"lease_owned_by_other",
		"lease_fencing_token_mismatch",
		"stream_lease_token_mismatch",
		"host_mismatch",
		"device_serial_mismatch":
		return true
	default:
		return false
	}
}

func generateOutboxResumeBootNonce() string {
	var nonce [4]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return fmt.Sprintf("%x", uint32(time.Now().UnixNano()))
	}
	return fmt.Sprintf("%x", nonce[:])
}

// signalReconnect performs a non-blocking send so the NATS OnReconnect
// callback goroutine can never block on reconnect recovery.
func signalReconnect(reconnectCh chan<- struct{}) {
	select {
	case reconnectCh <- struct{}{}:
	default:
	}
}

// makeReconnectCallback builds the non-blocking NATS OnReconnect callback:
// it logs the redacted URL and coalesces signals into the buffered reconnect
// channel without ever blocking the NATS client callback goroutine.
func makeReconnectCallback(logf func(string, ...any), reconnectCh chan<- struct{}) func(string) {
	return func(redactedURL string) {
		if logf != nil {
			logf("nats reconnected: %s", redactedURL)
		}
		signalReconnect(reconnectCh)
	}
}

// runReconnectRecoveryLoop drains coalesced reconnect signals until ctx is
// canceled: refresh active job_progress KV immediately, wake the outbox
// dispatcher, then run the bounded single-flight active-job resume handshake.
func runReconnectRecoveryLoop(
	ctx context.Context,
	reconnectCh <-chan struct{},
	refresh func(context.Context),
	notifyOutbox func(),
	resume func(context.Context),
	logf func(string, ...any),
) {
	for {
		select {
		case <-ctx.Done():
			return
		case <-reconnectCh:
			if logf != nil {
				logf("nats reconnect recovery: refreshing job_progress KV, outbox, and active job resume handshakes")
			}
			if refresh != nil {
				refresh(ctx)
			}
			if notifyOutbox != nil {
				notifyOutbox()
			}
			if resume != nil {
				resume(ctx)
			}
		}
	}
}

type commandHandlerOptions struct {
	resumeCoordinator *outboxResumeCoordinator
}

type commandHandlerOption func(*commandHandlerOptions)

func withOutboxResumeCoordinator(c *outboxResumeCoordinator) commandHandlerOption {
	return func(opts *commandHandlerOptions) {
		opts.resumeCoordinator = c
	}
}

func buildCommandHandler(
	engMgr *engine.Manager,
	obStore *outbox.Store,
	pkgCache *pkgcache.Cache,
	updMgr *updater.Manager,
	repUploader *logfunnel.RepresentativeUploader,
	relPub updater.ReleasePublisher,
	refreshCapabilities func(),
	requestRestart func(),
	logf func(string, ...any),
	opts ...commandHandlerOption,
) natsclient.CommandHandler {
	var handlerOpts commandHandlerOptions
	for _, opt := range opts {
		if opt != nil {
			opt(&handlerOpts)
		}
	}
	resumeCoord := handlerOpts.resumeCoordinator
	releaseGate := newReleaseDispatchGate(engMgr)
	if updMgr != nil {
		updMgr.SetCommitGuard(releaseGate.acquireCommit)
	}
	return func(ctx context.Context, cmd natsclient.ReceivedCommand) natsclient.CommandOutcome {
		publishReleaseResult := func(outcome updater.ApplyOutcome) {
			if outcome.Result == nil || relPub == nil {
				return
			}
			pubCtx, cancelPub := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancelPub()
			if pubErr := updater.PublishReleaseResult(pubCtx, relPub, outcome.Result); pubErr != nil {
				logf("publish AgentReleaseResult failed: %v", pubErr)
			}
		}
		if cmd.SyncPackages != nil {
			if pkgCache == nil {
				logf("received sync_packages plan_run=%d but pkgcache is nil", cmd.SyncPackages.PlanRunID)
				return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
			}
			syncCtx, cancel := context.WithTimeout(ctx, 2*time.Minute)
			summary := pkgCache.SyncPackages(syncCtx, cmd.SyncPackages.Packages)
			cancel()
			logf("sync_packages plan_run=%d total=%d changed=%t failed=%d",
				cmd.SyncPackages.PlanRunID, len(cmd.SyncPackages.Packages), summary.Changed, summary.Failed)
			if (summary.Changed || (summary.Failed == 0 && len(cmd.SyncPackages.Packages) > 0)) && refreshCapabilities != nil {
				refreshCapabilities()
			}
			if summary.Failed > 0 && hasTransientSyncFailure(summary) {
				return natsclient.CommandOutcome{Disposition: natsclient.CommandNak, NakDelay: 5 * time.Second}
			}
			return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
		}
		if cmd.Envelope == nil {
			return natsclient.CommandOutcome{Disposition: natsclient.CommandTerm}
		}

		switch p := cmd.Envelope.Payload.(type) {
		case *agentv2.Envelope_StageDispatch:
			err := releaseGate.dispatch(func() error {
				return engMgr.Dispatch(p.StageDispatch)
			})
			switch {
			case err == nil:
				return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
			case errors.Is(err, errReleaseCommitInProgress):
				logf("deferring dispatch job=%d until restart: %v", p.StageDispatch.GetJobId(), err)
				return natsclient.CommandOutcome{Disposition: natsclient.CommandNak, NakDelay: 2 * time.Second}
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
			ack := p.JobCompletionAck
			staleEpochPendingHandoff := resumeCoord != nil && resumeCoord.InterceptStaleEpochAck(ack)
			if outbox.AckRequiresResumeHandshake(ack) || staleEpochPendingHandoff {
				// Retain the durable completion report: the control plane will
				// only accept it after a JobResumeRequest/Response handshake (or
				// a pending active→outbox handoff still verifying R_active).
				logf("completion ack cid=%s status=%v requires resume handshake/intercept (detail=%s stale_epoch_handoff=%t); retaining outbox entry",
					ack.GetCompletionId(), ack.GetAckStatus(), ack.GetDetail(), staleEpochPendingHandoff)
				if rep, ok := obStore.Get(ack.GetCompletionId()); ok {
					if rep.GetJobId() == ack.GetJobId() &&
						rep.GetExecutionEpoch() == ack.GetExecutionEpoch() &&
						rep.GetLeaseFencingToken() == ack.GetLeaseFencingToken() {
						if resumeCoord != nil {
							resumeCoord.Trigger(rep)
						}
					} else {
						logf("completion ack cid=%s requires resume but fencing mismatch (ack job=%d epoch=%d token=%d stored job=%d epoch=%d token=%d)",
							ack.GetCompletionId(),
							ack.GetJobId(), ack.GetExecutionEpoch(), ack.GetLeaseFencingToken(),
							rep.GetJobId(), rep.GetExecutionEpoch(), rep.GetLeaseFencingToken())
					}
				} else {
					logf("completion ack cid=%s requires resume but outbox entry not found", ack.GetCompletionId())
				}
				return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
			}
			settled, err := obStore.ApplyAck(ack)
			if err != nil {
				logf("completion ack cid=%s status=%v err=%v", ack.GetCompletionId(), ack.GetAckStatus(), err)
			} else if settled {
				if resumeCoord != nil {
					resumeCoord.ClearHandoff(ack.GetCompletionId())
				}
				logf("completion settled cid=%s status=%v disposition=%s", ack.GetCompletionId(), ack.GetAckStatus(), ack.GetLeaseDisposition())
			}
			return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}

		case *agentv2.Envelope_JobResumeResponse:
			if err := engMgr.HandleResumeResponse(p.JobResumeResponse); err != nil {
				if errors.Is(err, engine.ErrJobNotActive) {
					// The job already completed Stage 5C and its terminal report
					// lives in the outbox; route the response there.
					if resumeCoord != nil {
						resumeCoord.HandleResponse(p.JobResumeResponse)
					}
				} else {
					logf("resume response job=%d ignored: %v", p.JobResumeResponse.GetJobId(), err)
				}
			}
			return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}

		case *agentv2.Envelope_RepresentativeUploadGrant:
			if repUploader == nil {
				logf("ignoring RepresentativeUploadGrant grant=%s (uploader disabled)", p.RepresentativeUploadGrant.GetGrantId())
				return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
			}
			grantCtx, cancel := context.WithTimeout(ctx, 5*time.Minute)
			receipt, pubErr := repUploader.HandleGrant(grantCtx, p.RepresentativeUploadGrant)
			cancel()
			if pubErr != nil {
				logf("upload grant=%s receipt publish retry: %v", p.RepresentativeUploadGrant.GetGrantId(), pubErr)
				return natsclient.CommandOutcome{Disposition: natsclient.CommandNak, NakDelay: 3 * time.Second}
			}
			if receipt != nil && receipt.GetErrorMessage() != "" {
				logf("upload grant=%s occ=%s failed (receipt emitted): %s", receipt.GetGrantId(), receipt.GetOccurrenceKey(), receipt.GetErrorMessage())
			} else if receipt != nil {
				logf("upload grant=%s occ=%s verified bytes=%d sha=%s", receipt.GetGrantId(), receipt.GetOccurrenceKey(), receipt.GetSizeBytes(), receipt.GetSha256())
			}
			return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}

		case *agentv2.Envelope_AgentReleaseNotice:
			notice := p.AgentReleaseNotice
			if updMgr == nil {
				logf("ignoring AgentReleaseNotice release=%s (updater disabled: empty BinaryPath)", notice.GetReleaseId())
				return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
			}
			// Guard BEFORE ApplyRelease(): never replace the live binary or write
			// pending_release.json while any job is active on this host.
			if engMgr != nil {
				if active := engMgr.ActiveJobCount(); active > 0 {
					outcome, deferErr := updMgr.DeferRelease(notice, active)
					if deferErr != nil {
						logf("release notice %s rejected while %d active job(s) running: %v", notice.GetReleaseId(), active, deferErr)
					} else {
						logf("deferring release notice %s: %d active job(s) running; disk binary and pending state untouched", notice.GetReleaseId(), active)
					}
					publishReleaseResult(outcome)
					return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
				}
			}
			applyCtx, cancel := context.WithTimeout(ctx, 2*time.Minute)
			outcome, err := updMgr.ApplyRelease(applyCtx, notice)
			cancel()
			if err != nil {
				if errors.Is(err, updater.ErrReleaseDeferred) {
					logf("deferring release notice %s before commit: %v", notice.GetReleaseId(), err)
				} else {
					logf("release notice %s not applied: %v", notice.GetReleaseId(), err)
				}
			}
			publishReleaseResult(outcome)
			result := natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
			if outcome.RestartRequired && requestRestart != nil {
				logf("staged release %s (%s); initiating graceful restart after Ack", notice.GetReleaseId(), notice.GetTargetVersion())
				// Restart cancels the consumer itself; defer it until the
				// AgentReleaseNotice has been Ack'd so shutdown's slow-path
				// cleanup can never reclassify the swapped release as Nak.
				result.AfterAck = requestRestart
			}
			return result

		default:
			logf("unhandled envelope payload on subject=%s", cmd.Subject)
			return natsclient.CommandOutcome{Disposition: natsclient.CommandAck}
		}
	}
}

// ScanInstalledPackages delegates to pkgcache.ScanInstalled so ADR-0051
// `.stp-verified` package SHA-256 digests match control-plane admission_v2.py.
func ScanInstalledPackages(scriptsRoot string) []*agentv2.PackageDigest {
	return pkgcache.ScanInstalled(scriptsRoot)
}

func hasTransientSyncFailure(summary pkgcache.SyncSummary) bool {
	for _, r := range summary.Results {
		if r.Error == nil {
			continue
		}
		if errors.Is(r.Error, pkgcache.ErrInvalidPackageRef) ||
			errors.Is(r.Error, pkgcache.ErrUnsafeArchive) ||
			errors.Is(r.Error, pkgcache.ErrDownloaderNotConfigured) ||
			errors.Is(r.Error, objstore.ErrInvalidObjectKey) ||
			errors.Is(r.Error, objstore.ErrInvalidSHA256) ||
			errors.Is(r.Error, objstore.ErrChecksumMismatch) {
			continue
		}
		return true
	}
	return false
}
