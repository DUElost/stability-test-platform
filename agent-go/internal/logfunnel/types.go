// Package logfunnel implements the V2 single-track Stage 4B real-time device
// log funnel for Go stp-agent (ADR-0076 D2/D3, ADR-0062 I1/I4):
//   - strict baseline freeze AFTER Stage 2 (PRE_TEST) and BEFORE Stage 3 (TEST_LAUNCH)
//   - single-reconciler per platform (MTK AEE db_history / UNISOC uniview_exception)
//   - explicit fenced CollectorHealthReport (never swallows permission/storage errors)
//   - local HDD spool original protection (never deletes unverified originals)
//   - pure-Go streaming tar+zstd+SHA-256 direct PUT to presigned SeaweedFS/S3 URLs
package logfunnel

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"regexp"
	"strings"
	"syscall"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats.go/jetstream"
)

const (
	// DefaultPollInterval is the default Stage 4B device log polling cadence.
	DefaultPollInterval = 5 * time.Second

	// DefaultHealthInterval is the default periodic CollectorHealthReport cadence.
	DefaultHealthInterval = 30 * time.Second

	// DefaultMaxPullBytes bounds a single pulled event directory (512 MiB).
	DefaultMaxPullBytes int64 = 512 * 1024 * 1024

	// DefaultMaxPullFiles bounds file count inside one pulled event directory.
	DefaultMaxPullFiles = 2000

	// DefaultMaxPullDepth bounds subdirectory recursion inside one event directory.
	DefaultMaxPullDepth = 8

	// DefaultMaxUploadBytes bounds compressed representative tar.zst archive uploads
	// when a grant omits max_bytes (512 MiB).
	DefaultMaxUploadBytes uint64 = 512 * 1024 * 1024

	// DefaultSpoolRetention is the minimum local retention period AFTER remote verification.
	DefaultSpoolRetention = 7 * 24 * time.Hour

	// maxSummaryExcerptLen caps LogOccurrenceSummary.summary_excerpt length.
	maxSummaryExcerptLen = 512
)

// DeviceClient captures the narrow native ADB TCP 5037 methods required by 4B collectors.
type DeviceClient interface {
	ShellV2(ctx context.Context, serial, command string, opts adb.ShellOptions) (adb.ShellResult, error)
	List(ctx context.Context, serial, remoteDir string) ([]adb.DirEntry, error)
	Pull(ctx context.Context, serial, remotePath string, dst io.Writer) (adb.PullResult, error)
	Stat64(ctx context.Context, serial, remotePath string) (adb.FileStat, error)
}

// PresignedPutter uploads a compressed stream directly to a presigned object-store URL.
type PresignedPutter interface {
	PutStream(ctx context.Context, uploadURL string, body io.Reader, contentLength int64, contentType string) (string, error)
}

// ReceiptPublisher publishes Envelope_RepresentativeUploadReceipt to STP_EVENTS.
type ReceiptPublisher interface {
	PublishEventEnvelope(ctx context.Context, subject, msgID string, env *agentv2.Envelope) (*jetstream.PubAck, error)
}

// HealthError wraps an underlying error with an explicit CollectorHealthStatus
// so engine/collector callers never downgrade permission or disk-full failures
// into generic errors or silent blindness (ADR-0076 D2.3 / #3786).
type HealthError struct {
	Status agentv2.CollectorHealthStatus
	Detail string
	Err    error
}

func (e *HealthError) Error() string {
	if e == nil {
		return ""
	}
	if e.Err != nil {
		if e.Detail != "" {
			return fmt.Sprintf("%s (%s): %v", e.Status.String(), e.Detail, e.Err)
		}
		return fmt.Sprintf("%s: %v", e.Status.String(), e.Err)
	}
	if e.Detail != "" {
		return fmt.Sprintf("%s: %s", e.Status.String(), e.Detail)
	}
	return e.Status.String()
}

func (e *HealthError) Unwrap() error {
	if e == nil {
		return nil
	}
	return e.Err
}

// CollectorHealthStatus implements engine.HealthStatusCarrier.
func (e *HealthError) CollectorHealthStatus() agentv2.CollectorHealthStatus {
	if e == nil || e.Status == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_UNSPECIFIED {
		return agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_ERROR
	}
	return e.Status
}

// ClassifyIOError inspects an OS / ADB error and returns the appropriate HealthError.
func ClassifyIOError(err error, detail string) *HealthError {
	if err == nil {
		return nil
	}
	var existing *HealthError
	if errors.As(err, &existing) {
		return existing
	}
	if errors.Is(err, syscall.ENOSPC) || strings.Contains(strings.ToLower(err.Error()), "no space left on device") {
		return &HealthError{
			Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL,
			Detail: detail,
			Err:    err,
		}
	}
	if isPermissionDeniedText(err.Error()) {
		return &HealthError{
			Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED,
			Detail: detail,
			Err:    err,
		}
	}
	return &HealthError{
		Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_ERROR,
		Detail: detail,
		Err:    err,
	}
}

func isPermissionDeniedText(text string) bool {
	low := strings.ToLower(text)
	return strings.Contains(low, "permission denied") ||
		strings.Contains(low, "operation not permitted") ||
		strings.Contains(low, "eacces") ||
		strings.Contains(low, "eperm")
}

func isNotFoundText(text string) bool {
	low := strings.ToLower(text)
	return strings.Contains(low, "no such file or directory") ||
		strings.Contains(low, "not found") ||
		strings.Contains(low, "enoent")
}

// PlatformTag returns the canonical lowercase platform token used in signatures and keys.
func PlatformTag(p agentv2.DevicePlatform) string {
	switch p {
	case agentv2.DevicePlatform_DEVICE_PLATFORM_MTK:
		return "mtk"
	case agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC:
		return "unisoc"
	case agentv2.DevicePlatform_DEVICE_PLATFORM_OTHER:
		return "other"
	default:
		return "unknown"
	}
}

// ComputeOccurrenceKey computes the deterministic 64-char SHA-256 occurrence identity
// per ADR-0062 I1 / ADR-0076 D3: uniquely identifies one anomaly directory on one device.
func ComputeOccurrenceKey(platform agentv2.DevicePlatform, serial, eventDirName string) string {
	h := sha256.New()
	_, _ = io.WriteString(h, "v2|")
	_, _ = io.WriteString(h, PlatformTag(platform))
	_, _ = io.WriteString(h, "|")
	_, _ = io.WriteString(h, strings.TrimSpace(serial))
	_, _ = io.WriteString(h, "|")
	_, _ = io.WriteString(h, strings.TrimSpace(eventDirName))
	return hex.EncodeToString(h.Sum(nil))
}

// BuildIssueSignature produces a deterministic normalized issue signature for PG real-time
// grouping across devices within a (platform, build_version) slice.
func BuildIssueSignature(platform agentv2.DevicePlatform, subtype, processOrPkg, detail string) string {
	st := strings.TrimSpace(subtype)
	if st == "" {
		st = "UNKNOWN"
	}
	proc := strings.TrimSpace(processOrPkg)
	if proc == "" {
		proc = "PROCESS_UNKNOWN"
	}
	sig := fmt.Sprintf("%s|%s|%s", PlatformTag(platform), st, proc)
	if d := strings.TrimSpace(detail); d != "" {
		if len(d) > 120 {
			d = d[:120]
		}
		sig += "|" + d
	}
	return sig
}

var (
	singleEventRiskSRe = regexp.MustCompile(
		`(?i)(?:^|[^a-z0-9])(swt|fatal ne|fatal je|hwt|kernel \(ke\)|ke|hardware reboot|hw reboot|hang|modem ee|combo ee|ocp reboot|assert|kernel_panic|kernel_crash|watchdog|sysdump|minidump|ramdump)(?:$|[^a-z0-9])`,
	)
	singleEventRiskBRe = regexp.MustCompile(
		`(?i)(?:^|[^a-z0-9])(anr|java|je|native|ne|kernel api dump|system api dump|jank|reboot)(?:$|[^a-z0-9])`,
	)
)

// ClassifyRiskLevel maps a single anomaly occurrence's subtype/raw text to ADR-0045
// RiskLevel (S/A/B), mirroring backend/services/report_service.py::_SINGLE_EVENT_RISK_PATTERNS.
// Frequency-escalated A-level thresholds (e.g. ANR >= 10, JE >= 3, NE >= 2) are evaluated
// on aggregated PG counts in Slice 3 control plane.
func ClassifyRiskLevel(subtype, rawType, detail string) agentv2.RiskLevel {
	for _, text := range []string{subtype, rawType, detail} {
		if strings.TrimSpace(text) == "" {
			continue
		}
		if singleEventRiskSRe.MatchString(text) {
			return agentv2.RiskLevel_RISK_LEVEL_S
		}
	}
	for _, text := range []string{subtype, rawType, detail} {
		if strings.TrimSpace(text) == "" {
			continue
		}
		if singleEventRiskBRe.MatchString(text) {
			return agentv2.RiskLevel_RISK_LEVEL_B
		}
	}
	return agentv2.RiskLevel_RISK_LEVEL_B
}

// DeviceMetadata holds the device platform and build version captured at baseline freeze.
type DeviceMetadata struct {
	Platform     agentv2.DevicePlatform
	BuildVersion string
}

// ProbeDeviceMetadata queries SoC platform and build version in a single ADB shell round-trip.
// If build_version is unavailable, BuildVersion is returned as "" (NEVER fabricated as "unknown",
// per ADR-0077 D2 / #4417).
func ProbeDeviceMetadata(ctx context.Context, dev DeviceClient, serial string) (DeviceMetadata, error) {
	if dev == nil {
		return DeviceMetadata{}, errors.New("logfunnel: nil DeviceClient")
	}
	cmd := "printf 'SOC=%s\\nPLAT=%s\\nHW=%s\\nDISP=%s\\nFP=%s\\n' " +
		"\"$(getprop ro.soc.manufacturer)\" " +
		"\"$(getprop ro.board.platform)\" " +
		"\"$(getprop ro.hardware)\" " +
		"\"$(getprop ro.build.display.id)\" " +
		"\"$(getprop ro.build.fingerprint)\""
	sh, err := dev.ShellV2(ctx, serial, cmd, adb.ShellOptions{})
	if err != nil {
		return DeviceMetadata{}, ClassifyIOError(err, "probe_device_metadata")
	}
	if sh.ExitCode != 0 && len(sh.Stdout) == 0 {
		return DeviceMetadata{}, ClassifyIOError(
			fmt.Errorf("getprop exited %d: %s", sh.ExitCode, strings.TrimSpace(string(sh.Stderr))),
			"probe_device_metadata",
		)
	}

	props := make(map[string]string, 5)
	for _, line := range strings.Split(strings.ReplaceAll(string(sh.Stdout), "\r\n", "\n"), "\n") {
		if idx := strings.IndexByte(line, '='); idx > 0 {
			props[strings.TrimSpace(line[:idx])] = strings.TrimSpace(line[idx+1:])
		}
	}
	platform := detectPlatformFromProps(props["SOC"], props["PLAT"], props["HW"])
	buildVersion := props["DISP"]
	if buildVersion == "" {
		buildVersion = props["FP"]
	}
	if strings.EqualFold(buildVersion, "unknown") {
		buildVersion = ""
	}
	return DeviceMetadata{
		Platform:     platform,
		BuildVersion: buildVersion,
	}, nil
}

func detectPlatformFromProps(socManufacturer, boardPlatform, hardware string) agentv2.DevicePlatform {
	combined := strings.ToLower(strings.TrimSpace(socManufacturer + " " + boardPlatform + " " + hardware))
	switch {
	case strings.Contains(combined, "mediatek") ||
		strings.HasPrefix(strings.ToLower(boardPlatform), "mt") ||
		strings.HasPrefix(strings.ToLower(hardware), "mt"):
		return agentv2.DevicePlatform_DEVICE_PLATFORM_MTK
	case strings.Contains(combined, "unisoc") ||
		strings.Contains(combined, "sprd") ||
		strings.Contains(combined, "spreadtrum") ||
		strings.HasPrefix(strings.ToLower(boardPlatform), "ums") ||
		strings.HasPrefix(strings.ToLower(boardPlatform), "ud") ||
		strings.HasPrefix(strings.ToLower(boardPlatform), "sc") ||
		strings.HasPrefix(strings.ToLower(boardPlatform), "sp"):
		return agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC
	case strings.Contains(combined, "qualcomm") ||
		strings.Contains(combined, "qcom") ||
		strings.HasPrefix(strings.ToLower(boardPlatform), "sm") ||
		strings.HasPrefix(strings.ToLower(boardPlatform), "sdm") ||
		strings.HasPrefix(strings.ToLower(boardPlatform), "msm") ||
		strings.HasPrefix(strings.ToLower(boardPlatform), "taro") ||
		strings.HasPrefix(strings.ToLower(boardPlatform), "kalama"):
		return agentv2.DevicePlatform_DEVICE_PLATFORM_OTHER
	default:
		return agentv2.DevicePlatform_DEVICE_PLATFORM_UNSPECIFIED
	}
}

func truncateSummary(s string, maxLen int) string {
	trimmed := strings.TrimSpace(s)
	if len(trimmed) <= maxLen {
		return trimmed
	}
	return trimmed[:maxLen]
}
