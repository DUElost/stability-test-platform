package main

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	"github.com/DUElost/stability-test-platform/agent-go/internal/logfunnel"
	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/telemetry"
)

// Version is overridden at link time via -ldflags "-X main.Version=...".
var Version = "2.0.0-dev"

// isReleaseBuildVersion reports whether Version was pinned at link time to a
// non-development release version. Empty, "dev" and "*-dev" development builds
// keep the historical STP_AGENT_VERSION env override; release builds ignore
// residual host env values so startup health verification cannot force every
// self-update to roll back.
func isReleaseBuildVersion(v string) bool {
	v = strings.TrimSpace(v)
	if v == "" || v == "dev" {
		return false
	}
	return !strings.HasSuffix(v, "-dev")
}

// Config holds runtime configuration for the stp-agent V2 Go daemon.
type Config struct {
	HostID                 string
	AgentInstanceID        string
	AgentVersion           string
	PrivVersion            string
	NATSURL                string
	NATSAuth               natsclient.AuthConfig
	NATSStreamMaxBytes     int64
	ReadOnlyTopology       bool
	DurableConsumer        string
	ControlPlaneURL        string
	AgentSecret            string
	BinaryPath             string
	ADBAddr                string
	ADBBin                 string
	StateDir               string
	ScriptsRoot            string
	EvidenceSpoolDir       string
	LogFunnelEnabled       bool
	LogFunnelPollInterval  time.Duration
	PythonBin              string
	DiskPath               string
	FlashKLaneLimit        int
	VBUSSlotCount          uint32
	HeartbeatInterval      time.Duration
	CapabilitiesInterval   time.Duration
	HealthTimeout          time.Duration
	ShutdownGrace          time.Duration
	RequireADBHealth       bool
	ShowVersion            bool
	HealthCheck            bool
	Supervise              bool
	SupervisedChild        bool
	ReadyFile              string
	SupervisedHealthWindow time.Duration
}

// ParseConfig loads Config from envLookup + CLI args without mutating global flags.
func ParseConfig(args []string, envLookup func(string) string, errOut io.Writer) (Config, error) {
	if envLookup == nil {
		envLookup = os.Getenv
	}
	getEnv := func(key, fallback string) string {
		if v := strings.TrimSpace(envLookup(key)); v != "" {
			return v
		}
		return fallback
	}
	getInt := func(key string, fallback int) int {
		if v := strings.TrimSpace(envLookup(key)); v != "" {
			if n, err := strconv.ParseInt(v, 10, 32); err == nil {
				return int(n)
			}
		}
		return fallback
	}
	getInt64 := func(key string, fallback int64) int64 {
		if v := strings.TrimSpace(envLookup(key)); v != "" {
			if n, err := strconv.ParseInt(v, 10, 64); err == nil {
				return n
			}
		}
		return fallback
	}
	getUint32 := func(key string, fallback uint32) uint32 {
		if v := strings.TrimSpace(envLookup(key)); v != "" {
			if n, err := strconv.ParseUint(v, 10, 32); err == nil {
				return uint32(n)
			}
		}
		return fallback
	}

	getBool := func(key string, fallback bool) bool {
		v := strings.ToLower(strings.TrimSpace(envLookup(key)))
		switch v {
		case "1", "true", "yes", "on":
			return true
		case "0", "false", "no", "off":
			return false
		default:
			return fallback
		}
	}

	defaultHost, _ := os.Hostname()
	defaultBinPath, _ := os.Executable()
	defaultStateDir := filepath.Join(os.TempDir(), "stp-agent-state")
	if home, err := os.UserHomeDir(); err == nil && strings.TrimSpace(home) != "" {
		defaultStateDir = filepath.Join(home, ".local", "state", "stp-agent")
	}

	agentVersion := getEnv("STP_AGENT_VERSION", Version)
	if isReleaseBuildVersion(Version) {
		agentVersion = strings.TrimSpace(Version)
	}

	cfg := Config{
		HostID:          getEnv("STP_HOST_ID", defaultHost),
		AgentInstanceID: getEnv("STP_AGENT_INSTANCE_ID", ""),
		AgentVersion:    agentVersion,
		PrivVersion:     getEnv("STP_PRIV_VERSION", ""),
		NATSURL:         getEnv("STP_NATS_URL", ""),
		NATSAuth: natsclient.AuthConfig{
			CredsFile:    getEnv("STP_NATS_CREDS_FILE", ""),
			NKeySeedFile: getEnv("STP_NATS_NKEY_SEED_FILE", ""),
			Username:     getEnv("STP_NATS_USER", ""),
			Password:     getEnv("STP_NATS_PASSWORD", ""),
			Token:        getEnv("STP_NATS_TOKEN", ""),
			TLSCAFile:    getEnv("STP_NATS_TLS_CA_FILE", ""),
			TLSCertFile:  getEnv("STP_NATS_TLS_CERT_FILE", ""),
			TLSKeyFile:   getEnv("STP_NATS_TLS_KEY_FILE", ""),
		},
		NATSStreamMaxBytes:     getInt64("STP_NATS_STREAM_MAX_BYTES", natsclient.DefaultStreamMaxBytes),
		ReadOnlyTopology:       getBool("STP_NATS_READONLY_TOPOLOGY", false),
		DurableConsumer:        getEnv("STP_NATS_DURABLE_CONSUMER", ""),
		ControlPlaneURL:        getEnv("STP_CONTROL_PLANE_URL", ""),
		AgentSecret:            getEnv("STP_AGENT_SECRET", ""),
		BinaryPath:             getEnv("STP_BINARY_PATH", defaultBinPath),
		ADBAddr:                getEnv("STP_ADB_ADDR", adb.DefaultServerAddr),
		ADBBin:                 getEnv("STP_ADB_BIN", "adb"),
		StateDir:               getEnv("STP_STATE_DIR", defaultStateDir),
		ScriptsRoot:            getEnv("STP_SCRIPTS_ROOT", ""),
		EvidenceSpoolDir:       getEnv("STP_EVIDENCE_SPOOL_DIR", ""),
		LogFunnelEnabled:       getBool("STP_LOG_FUNNEL_ENABLED", false),
		LogFunnelPollInterval:  time.Duration(maxInt(1, getInt("STP_LOG_FUNNEL_POLL_SECONDS", int(logfunnel.DefaultPollInterval/time.Second)))) * time.Second,
		PythonBin:              getEnv("STP_PYTHON_BIN", "python3"),
		DiskPath:               getEnv("STP_DISK_PATH", "/"),
		FlashKLaneLimit:        getInt("STP_FLASH_K_LANE_LIMIT", engine.DefaultFlashKLaneLimit),
		VBUSSlotCount:          getUint32("STP_VBUS_SLOT_COUNT", 0),
		HeartbeatInterval:      time.Duration(maxInt(1, getInt("STP_HEARTBEAT_INTERVAL_SECONDS", int(telemetry.DefaultHeartbeatInterval/time.Second)))) * time.Second,
		CapabilitiesInterval:   time.Duration(maxInt(1, getInt("STP_CAPABILITIES_INTERVAL_SECONDS", int(telemetry.DefaultCapabilitiesInterval/time.Second)))) * time.Second,
		HealthTimeout:          time.Duration(maxInt(1, getInt("STP_HEALTH_TIMEOUT_SECONDS", 10))) * time.Second,
		ShutdownGrace:          time.Duration(maxInt(1, getInt("STP_SHUTDOWN_GRACE_SECONDS", 15))) * time.Second,
		SupervisedChild:        getBool("STP_SUPERVISED", false),
		ReadyFile:              getEnv("STP_READY_FILE", ""),
		SupervisedHealthWindow: time.Duration(maxInt64(0, getInt64("STP_HEALTH_WINDOW_MS", 0))) * time.Millisecond,
	}

	fs := flag.NewFlagSet("stp-agent", flag.ContinueOnError)
	if errOut != nil {
		fs.SetOutput(errOut)
	}
	fs.BoolVar(&cfg.ShowVersion, "version", false, "print stp-agent version and exit")
	fs.BoolVar(&cfg.HealthCheck, "health-check", false, "verify NATS (+ optional ADB) connectivity and exit")
	fs.BoolVar(&cfg.RequireADBHealth, "require-adb", false, "fail --health-check if local ADB server is unreachable")
	fs.BoolVar(&cfg.ReadOnlyTopology, "readonly-topology", cfg.ReadOnlyTopology, "verify NATS topology read-only without CreateStream/CreateKeyValue (env: STP_NATS_READONLY_TOPOLOGY)")
	fs.BoolVar(&cfg.Supervise, "supervise", false, "run as rollback-capable parent supervisor for stp-agent (ADR-0075 D4)")
	fs.StringVar(&cfg.HostID, "host-id", cfg.HostID, "host identifier (env: STP_HOST_ID)")
	fs.StringVar(&cfg.NATSURL, "nats-url", cfg.NATSURL, "NATS JetStream URL (env: STP_NATS_URL)")
	fs.StringVar(&cfg.ControlPlaneURL, "control-plane-url", cfg.ControlPlaneURL, "control plane base URL for V2 presign APIs (env: STP_CONTROL_PLANE_URL)")
	fs.StringVar(&cfg.BinaryPath, "binary-path", cfg.BinaryPath, "path to stp-agent binary for atomic self-update (env: STP_BINARY_PATH)")
	fs.StringVar(&cfg.ADBAddr, "adb-addr", cfg.ADBAddr, "local ADB server TCP addr (env: STP_ADB_ADDR)")
	fs.StringVar(&cfg.StateDir, "state-dir", cfg.StateDir, "persistent local state/outbox directory (env: STP_STATE_DIR)")
	fs.StringVar(&cfg.ScriptsRoot, "scripts-root", cfg.ScriptsRoot, "external script packages root (env: STP_SCRIPTS_ROOT)")
	fs.StringVar(&cfg.EvidenceSpoolDir, "evidence-spool-dir", cfg.EvidenceSpoolDir, "local HDD spool directory for Stage 4B original device logs (env: STP_EVIDENCE_SPOOL_DIR)")
	fs.BoolVar(&cfg.LogFunnelEnabled, "log-funnel", cfg.LogFunnelEnabled, "enable native Stage 4B single-track MTK/UNISOC real-time log funnel (env: STP_LOG_FUNNEL_ENABLED)")
	fs.IntVar(&cfg.FlashKLaneLimit, "flash-k-lane-limit", cfg.FlashKLaneLimit, "Stage 1 flash K-Lane concurrency limit")

	if err := fs.Parse(args); err != nil {
		return Config{}, err
	}

	if cfg.ScriptsRoot == "" && cfg.StateDir != "" {
		cfg.ScriptsRoot = filepath.Join(cfg.StateDir, "scripts")
	}
	if cfg.EvidenceSpoolDir == "" && cfg.StateDir != "" {
		cfg.EvidenceSpoolDir = filepath.Join(cfg.StateDir, "evidence_spool")
	}
	if cfg.AgentInstanceID == "" {
		cfg.AgentInstanceID = generateInstanceID(cfg.HostID)
	}
	if cfg.FlashKLaneLimit <= 0 {
		cfg.FlashKLaneLimit = engine.DefaultFlashKLaneLimit
	} else if cfg.FlashKLaneLimit > math.MaxUint32 {
		cfg.FlashKLaneLimit = math.MaxUint32
	}
	return cfg, nil
}

func clampIntToUint32(v int) uint32 {
	if v <= 0 {
		return 0
	}
	if v > math.MaxUint32 {
		return math.MaxUint32
	}
	return uint32(v)
}

// Validate checks mandatory fields before starting the daemon or health check.
func (c Config) Validate() error {
	if c.ShowVersion {
		return nil
	}
	if strings.TrimSpace(c.HostID) == "" {
		return errors.New("stp-agent: STP_HOST_ID / --host-id must not be empty")
	}
	if strings.TrimSpace(c.NATSURL) == "" {
		return errors.New("stp-agent: STP_NATS_URL / --nats-url must not be empty")
	}
	if !c.HealthCheck && strings.TrimSpace(c.StateDir) == "" {
		return errors.New("stp-agent: STP_STATE_DIR / --state-dir must not be empty")
	}
	return nil
}

// RedactedSummary returns a safe diagnostic summary with zero credentials.
func (c Config) RedactedSummary() string {
	return fmt.Sprintf(
		"host_id=%s instance=%s version=%s nats=%s readonly_topology=%t adb=%s state_dir=%s k_lane=%d",
		c.HostID,
		c.AgentInstanceID,
		c.AgentVersion,
		natsclient.RedactURL(c.NATSURL),
		c.ReadOnlyTopology,
		c.ADBAddr,
		c.StateDir,
		c.FlashKLaneLimit,
	)
}

func generateInstanceID(hostID string) string {
	var b [4]byte
	_, _ = rand.Read(b[:])
	prefix := strings.TrimSpace(hostID)
	if prefix == "" {
		prefix = "agent"
	}
	return fmt.Sprintf("%s-%d-%s", prefix, os.Getpid(), hex.EncodeToString(b[:]))
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}

func maxInt64(a, b int64) int64 {
	if a > b {
		return a
	}
	return b
}
