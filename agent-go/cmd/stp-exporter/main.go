// Command stp-exporter is the zero-CGo V2 Stage B controlled delivery exporter
// running locally on the storage host (15.4 production / 8.31 staging, ADR-0076 D4
// & ADR-0077 D3). It consumes stp.jobs.delivery.export jobs from NATS JetStream,
// fetches verified stp-evidence .tar.zst archives over loopback S3 presigned URLs
// (zero long-lived S3 root credentials), verifies SHA-256, extracts safely without
// overwriting divergent directories, verifies local Path reachability, pulls
// authoritative 15-column xlwt final .xls payloads from Control Plane, backs up
// existing Result_*.xls, and atomically writes final .xls + export_receipt.json.
package main

import (
	"context"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/exporter"
	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
)

var (
	version = "2.0.0-s3-u4"
	commit  = "dev"
)

type cliConfig struct {
	HostID          string
	ExportRoot      string
	WorkDir         string
	ControlPlaneURL string
	ExporterToken   string
	S3DialAddr      string
	AEEExtractTool  string
	DecLockDir      string

	NATSURL          string
	NATSToken        string
	NATSCredsFile    string
	NATSNKeySeedFile string
	NATSTLSCertFile  string
	NATSTLSKeyFile   string
	NATSTLSCAFile    string
	NATSSubject      string
	NATSDurable      string
	AckWaitSeconds   int

	OneshotExportID string
	Healthcheck     bool
	ShowVersion     bool
}

func envOrDefault(key, def string) string {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		return v
	}
	return def
}

func envIntOrDefault(key string, def int) int {
	v := strings.TrimSpace(os.Getenv(key))
	if v == "" {
		return def
	}
	n, err := strconv.Atoi(v)
	if err != nil || n <= 0 {
		return def
	}
	return n
}

func parseArgs(args []string, stderr io.Writer) (cliConfig, error) {
	defaultHost, _ := os.Hostname()
	if defaultHost == "" {
		defaultHost = "storage-exporter"
	}
	fs := flag.NewFlagSet("stp-exporter", flag.ContinueOnError)
	fs.SetOutput(stderr)

	var cfg cliConfig
	fs.StringVar(&cfg.HostID, "host-id", envOrDefault("STP_EXPORTER_HOST_ID", defaultHost), "Exporter host identifier")
	fs.StringVar(&cfg.ExportRoot, "export-root", envOrDefault("STP_EXPORT_ROOT", ""), "Local SMB/export root directory (required)")
	fs.StringVar(&cfg.WorkDir, "work-dir", envOrDefault("STP_EXPORTER_WORK_DIR", ""), "Optional scratch directory for archive extraction")
	fs.StringVar(&cfg.ControlPlaneURL, "cp-url", envOrDefault("STP_CP_URL", ""), "Control plane base URL (required)")
	fs.StringVar(&cfg.ExporterToken, "exporter-token", envOrDefault("STP_EXPORTER_TOKEN", ""), "X-STP-Exporter-Token shared secret (required)")
	fs.StringVar(&cfg.S3DialAddr, "s3-dial-addr", envOrDefault("STP_EXPORTER_S3_DIAL_ADDR", "127.0.0.1:9000"), "Optional local TCP dial override for presigned S3 GET (preserves SigV4 Host header)")
	fs.StringVar(&cfg.AEEExtractTool, "aee-extract-tool", envOrDefault("STP_EXPORTER_AEE_EXTRACT_TOOL", ""), "Optional local aee_extract binary path for transitional MTK .dbg extraction")
	fs.StringVar(&cfg.DecLockDir, "dec-lock-dir", envOrDefault("STP_EXPORTER_DEC_LOCK_DIR", ""), "Optional global flock directory for single-concurrency MTK aee_extract")

	fs.StringVar(&cfg.NATSURL, "nats-url", envOrDefault("STP_NATS_URL", "nats://127.0.0.1:4222"), "NATS JetStream server URL")
	fs.StringVar(&cfg.NATSToken, "nats-token", envOrDefault("STP_NATS_TOKEN", ""), "Optional NATS auth token")
	fs.StringVar(&cfg.NATSCredsFile, "nats-creds-file", envOrDefault("STP_NATS_CREDS_FILE", ""), "Optional NATS .creds file")
	fs.StringVar(&cfg.NATSNKeySeedFile, "nats-nkey-seed-file", envOrDefault("STP_NATS_NKEY_SEED_FILE", ""), "Optional NATS NKey seed file")
	fs.StringVar(&cfg.NATSTLSCertFile, "nats-tls-cert", envOrDefault("STP_NATS_TLS_CERT_FILE", ""), "Optional NATS mTLS cert file")
	fs.StringVar(&cfg.NATSTLSKeyFile, "nats-tls-key", envOrDefault("STP_NATS_TLS_KEY_FILE", ""), "Optional NATS mTLS key file")
	fs.StringVar(&cfg.NATSTLSCAFile, "nats-tls-ca", envOrDefault("STP_NATS_TLS_CA_FILE", ""), "Optional NATS TLS CA file")
	fs.StringVar(&cfg.NATSSubject, "nats-subject", envOrDefault("STP_EXPORTER_NATS_SUBJECT", exporter.DefaultExportSubject), "NATS STP_JOBS subject for Stage B exports")
	fs.StringVar(&cfg.NATSDurable, "nats-durable", envOrDefault("STP_EXPORTER_NATS_DURABLE", exporter.DefaultDurableConsumer), "NATS durable pull consumer name")
	fs.IntVar(&cfg.AckWaitSeconds, "ack-wait-seconds", envIntOrDefault("STP_EXPORTER_ACK_WAIT_SECONDS", 60), "JetStream AckWait in seconds")

	fs.StringVar(&cfg.OneshotExportID, "oneshot-export-id", "", "Run a single export_id directly via CP claim without connecting to NATS")
	fs.BoolVar(&cfg.Healthcheck, "healthcheck", false, "Verify export root and NATS STP_JOBS stream accessibility, then exit")
	fs.BoolVar(&cfg.ShowVersion, "version", false, "Print version and exit")

	if err := fs.Parse(args); err != nil {
		return cliConfig{}, err
	}
	return cfg, nil
}

func run(ctx context.Context, args []string, stdout, stderr io.Writer) int {
	cfg, err := parseArgs(args, stderr)
	if err != nil {
		return 2
	}
	if cfg.ShowVersion {
		_, _ = fmt.Fprintf(stdout, "stp-exporter %s (%s)\n", version, commit)
		return 0
	}

	logger := slog.New(slog.NewTextHandler(stderr, &slog.HandlerOptions{Level: slog.LevelInfo}))

	if strings.TrimSpace(cfg.ExportRoot) == "" {
		logger.Error("exporter_missing_config", "field", "export-root / STP_EXPORT_ROOT")
		return 2
	}
	if err := exporter.AssertNoSymlinkInAncestors(cfg.ExportRoot); err != nil {
		logger.Error("exporter_invalid_export_root", "err", err)
		return 1
	}

	if cfg.OneshotExportID != "" {
		if strings.TrimSpace(cfg.ControlPlaneURL) == "" || strings.TrimSpace(cfg.ExporterToken) == "" {
			logger.Error("exporter_missing_cp_config", "detail", "cp-url and exporter-token are required")
			return 2
		}
		cpClient := exporter.NewControlPlaneClient(cfg.ControlPlaneURL, cfg.ExporterToken, nil)
		s3HTTP := exporter.NewLoopbackHTTPClient(cfg.S3DialAddr, 15*time.Minute)
		runner, err := exporter.NewRunner(exporter.RunnerConfig{
			HostID:         cfg.HostID,
			ExportRoot:     cfg.ExportRoot,
			WorkDir:        cfg.WorkDir,
			AEEExtractTool: cfg.AEEExtractTool,
			DecLockDir:     cfg.DecLockDir,
		}, cpClient, s3HTTP)
		if err != nil {
			logger.Error("exporter_init_failed", "err", err)
			return 1
		}
		res, err := runner.Execute(ctx, cfg.OneshotExportID)
		if err != nil {
			logger.Error("exporter_oneshot_failed", "export_id", cfg.OneshotExportID, "err", err)
			return 1
		}
		logger.Info("exporter_oneshot_succeeded", "export_id", cfg.OneshotExportID, "already_succeeded", res.AlreadySucceeded)
		return 0
	}

	natsClient, err := natsclient.Connect(ctx, natsclient.Config{
		URL:    cfg.NATSURL,
		Name:   "stp-exporter-" + cfg.HostID,
		HostID: cfg.HostID,
		Auth: natsclient.AuthConfig{
			Token:        cfg.NATSToken,
			CredsFile:    cfg.NATSCredsFile,
			NKeySeedFile: cfg.NATSNKeySeedFile,
			TLSCertFile:  cfg.NATSTLSCertFile,
			TLSKeyFile:   cfg.NATSTLSKeyFile,
			TLSCAFile:    cfg.NATSTLSCAFile,
		},
	})
	if err != nil {
		logger.Error("exporter_nats_connect_failed", "url", natsclient.RedactURL(cfg.NATSURL), "err", err)
		return 1
	}
	defer func() { _ = natsClient.Drain() }()

	if cfg.Healthcheck {
		if err := exporter.VerifyExportStreamReadOnly(ctx, natsClient, natsclient.StreamJobs); err != nil {
			logger.Error("exporter_healthcheck_failed", "err", err)
			return 1
		}
		logger.Info("exporter_healthcheck_ok", "nats_url", natsclient.RedactURL(cfg.NATSURL), "export_root", cfg.ExportRoot)
		return 0
	}

	if strings.TrimSpace(cfg.ControlPlaneURL) == "" || strings.TrimSpace(cfg.ExporterToken) == "" {
		logger.Error("exporter_missing_cp_config", "detail", "cp-url and exporter-token are required")
		return 2
	}

	cpClient := exporter.NewControlPlaneClient(cfg.ControlPlaneURL, cfg.ExporterToken, nil)
	s3HTTP := exporter.NewLoopbackHTTPClient(cfg.S3DialAddr, 15*time.Minute)
	runner, err := exporter.NewRunner(exporter.RunnerConfig{
		HostID:         cfg.HostID,
		ExportRoot:     cfg.ExportRoot,
		WorkDir:        cfg.WorkDir,
		AEEExtractTool: cfg.AEEExtractTool,
		DecLockDir:     cfg.DecLockDir,
	}, cpClient, s3HTTP)
	if err != nil {
		logger.Error("exporter_init_failed", "err", err)
		return 1
	}

	logger.Info(
		"stp_exporter_started",
		"version", version,
		"host_id", cfg.HostID,
		"export_root", cfg.ExportRoot,
		"s3_dial_addr", cfg.S3DialAddr,
		"nats_url", natsclient.RedactURL(cfg.NATSURL),
		"subject", cfg.NATSSubject,
	)

	if err := exporter.ConsumeExportJobs(ctx, natsClient, runner, exporter.DaemonConfig{
		StreamName:  natsclient.StreamJobs,
		Subject:     cfg.NATSSubject,
		DurableName: cfg.NATSDurable,
		AckWait:     time.Duration(cfg.AckWaitSeconds) * time.Second,
		Logger:      logger,
	}); err != nil {
		logger.Error("stp_exporter_stopped_with_error", "err", err)
		return 1
	}
	logger.Info("stp_exporter_stopped_cleanly")
	return 0
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	os.Exit(run(ctx, os.Args[1:], os.Stdout, os.Stderr))
}
