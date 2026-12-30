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
	"os"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"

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

	// DefaultArchiveSettleWindow is the bounded settle window for non-atomic UNISOC
	// uniview archive writes before emitting a pending occurrence (Issue #4707).
	// A value of 0 in CollectorConfig selects this default; a negative value disables settle.
	DefaultArchiveSettleWindow = 20 * time.Second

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
	if isPermissionDeniedError(err) {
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

var (
	// Matches exact POSIX EPERM (1) or EACCES (13) from adb.Client.Stat64
	// ("remote stat errno=13") without false-matching errno=12 / errno=130.
	permErrnoRe = regexp.MustCompile(`(?i)(?:^|[^0-9a-z_])errno=(?:1|13)(?:$|[^0-9])`)
	// Matches exact POSIX ENOENT (2) without false-matching errno=20.
	notFoundErrnoRe = regexp.MustCompile(`(?i)(?:^|[^0-9a-z_])errno=2(?:$|[^0-9])`)
)

func isPermissionDeniedError(err error) bool {
	if err == nil {
		return false
	}
	return errors.Is(err, os.ErrPermission) ||
		errors.Is(err, syscall.EACCES) ||
		errors.Is(err, syscall.EPERM) ||
		isPermissionDeniedText(err.Error())
}

func isPermissionDeniedText(text string) bool {
	low := strings.ToLower(text)
	return strings.Contains(low, "permission denied") ||
		strings.Contains(low, "operation not permitted") ||
		strings.Contains(low, "eacces") ||
		strings.Contains(low, "eperm") ||
		permErrnoRe.MatchString(low)
}

func isNotFoundError(err error) bool {
	if err == nil {
		return false
	}
	return errors.Is(err, os.ErrNotExist) ||
		errors.Is(err, syscall.ENOENT) ||
		isNotFoundText(err.Error())
}

func isNotFoundText(text string) bool {
	low := strings.ToLower(text)
	return strings.Contains(low, "no such file or directory") ||
		strings.Contains(low, "no such file") ||
		strings.Contains(low, "does not exist") ||
		strings.Contains(low, "not found") ||
		strings.Contains(low, "enoent") ||
		notFoundErrnoRe.MatchString(low)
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

// CanonicalPlatformName returns the uppercase platform identifier matching
// backend/agent/device_platform.py and backend/agent/contracts/occurrence_key.py.
func CanonicalPlatformName(p agentv2.DevicePlatform) string {
	switch p {
	case agentv2.DevicePlatform_DEVICE_PLATFORM_MTK:
		return "MTK"
	case agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC:
		return "UNISOC"
	case agentv2.DevicePlatform_DEVICE_PLATFORM_OTHER:
		return "OTHER"
	default:
		return "UNKNOWN"
	}
}

// ComputeOccurrenceKey computes the deterministic 64-char SHA-256 occurrence identity
// mirroring backend/agent/contracts/occurrence_key.py::compute_occurrence_key byte-for-byte
// (ADR-0062 §3 / ADR-0076 D3):
//
//	sha256("".join(f"{len(part)}:{part}" for part in (platform, serial, db_path, aee_ts, raw_event_type)))
//
// Including full db_path (e.g. /data/aee_exp/db.01 vs /data/vendor/aee_exp/db.01),
// raw device timestamp aee_ts (distinguishing wrapped db.NN slots and reused UNISOC
// event dirs), and raw_event_type prevents occurrence collisions across long runs.
// Returns "" if platform, serial, dbPath, or rawTimestamp is empty (fail-open contract).
func ComputeOccurrenceKey(
	platform agentv2.DevicePlatform,
	serial string,
	dbPath string,
	rawTimestamp string,
	rawEventType string,
) string {
	plat := CanonicalPlatformName(platform)
	ser := strings.TrimSpace(serial)
	dp := strings.TrimSpace(dbPath)
	ts := strings.TrimSpace(rawTimestamp)
	if plat == "" || ser == "" || dp == "" || ts == "" {
		return ""
	}
	return computeCanonicalOccurrenceKey(plat, ser, dp, ts, rawEventType)
}

func computeCanonicalOccurrenceKey(platform, serial, dbPath, rawTimestamp, rawEventType string) string {
	h := sha256.New()
	parts := [5]string{platform, serial, dbPath, rawTimestamp, rawEventType}
	for _, p := range parts {
		_, _ = io.WriteString(h, strconv.Itoa(utf8.RuneCountInString(p)))
		_, _ = io.WriteString(h, ":")
		_, _ = io.WriteString(h, p)
	}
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
		d = truncateUTF8Runes(d, 120)
		sig += "|" + d
	}
	return sig
}

var (
	singleEventRiskSRe = regexp.MustCompile(
		`(?i)(?:^|[^a-z0-9])(swt|fatal ne|fatal je|hwt|kernel \(ke\)|ke|hardware reboot|hw reboot|hang|modem ee|combo ee|ocp reboot|assert|kernel_panic|kernel_crash|watchdog|sysdump|minidump|ramdump)(?:$|[^a-z0-9])`,
	)
	singleEventRiskBRe = regexp.MustCompile(
		`(?i)(?:^|[^a-z0-9])(anr|java|je|native|ne|kernel api dump|system api dump|jank)(?:$|[^a-z0-9])`,
	)
)

// ClassifyRiskLevel maps a single anomaly occurrence's subtype/raw text to ADR-0045
// RiskLevel (S/A/B/UNKNOWN), mirroring backend/services/report_service.py::classify_single_event_risk_level.
// Unknown or unmatched events MUST return RISK_LEVEL_UNKNOWN (NEVER silently folded into B,
// per ADR-0045 D2/D4). Frequency-escalated A-level thresholds (e.g. ANR >= 10, JE >= 3, NE >= 2)
// are evaluated on aggregated PG counts in Slice 3 control plane.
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
	return agentv2.RiskLevel_RISK_LEVEL_UNKNOWN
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

// truncateUTF8Runes truncates s to at most maxRunes runes without splitting a
// multi-byte UTF-8 sequence, keeping proto3 string fields valid UTF-8 (#4624 U5).
// Mirrors exporter/extract.go truncateUTF8Runes.
func truncateUTF8Runes(s string, maxRunes int) string {
	if maxRunes <= 0 || len(s) <= maxRunes {
		return s
	}
	count := 0
	for idx := range s {
		if count == maxRunes {
			return s[:idx]
		}
		count++
	}
	return s
}

func truncateSummary(s string, maxLen int) string {
	trimmed := strings.TrimSpace(s)
	return truncateUTF8Runes(trimmed, maxLen)
}
