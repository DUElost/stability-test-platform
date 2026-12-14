// Package telemetry bridges native ADB hotplug tracking and fast shell,v2
// device probes to V2 NATS JetStream KV buckets (device_presence and
// host_capabilities), delivering steady-state zero-PG-write telemetry (ADR-0074 D3, ADR-0075 D1).
package telemetry

import (
	"context"
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

const (
	DefaultProbeTimeout = 3 * time.Second
	probeMaxOutputBytes = 64 * 1024
)

// DeviceProbeResult holds volatile + identity fields gathered from one online device.
type DeviceProbeResult struct {
	BootCompleted bool
	Product       string
	Model         string
	BuildVersion  string
	Platform      agentv2.DevicePlatform
	BatteryLevel  int32 // -1 when unavailable
	TemperatureC  float32
	DataFreeMB    uint64
}

// Prober queries live properties from one ADB-online device.
type Prober interface {
	Probe(ctx context.Context, dev adb.DeviceInfo) (DeviceProbeResult, error)
}

// ShellExecutor is the narrow subset of *adb.Client required by ADBProber.
type ShellExecutor interface {
	ShellV2(ctx context.Context, serial, command string, opts adb.ShellOptions) (adb.ShellResult, error)
}

// ADBProber gathers boot/identity/battery/storage fields in ONE batched shell,v2
// roundtrip per device (zero CLI subprocess fork, zero device-side awk dependency).
type ADBProber struct {
	Shell   ShellExecutor
	Timeout time.Duration
}

// batchedProbeScript relies ONLY on standard Android toybox/sh primitives
// (echo, getprop, cat, dumpsys, df) — never awk/sed — so it works across
// stripped AOSP/MTK/UNISOC ROMs. All structured parsing happens in Go.
const batchedProbeScript = `
echo "__STP_PROP__boot=$(getprop sys.boot_completed)"
echo "__STP_PROP__model=$(getprop ro.product.model)"
echo "__STP_PROP__product=$(getprop ro.product.name)"
echo "__STP_PROP__build=$(getprop ro.build.display.id)"
echo "__STP_PROP__hw=$(getprop ro.hardware)"
echo "__STP_PROP__plat=$(getprop ro.board.platform)"
cap=$(cat /sys/class/power_supply/battery/capacity 2>/dev/null)
tmp=$(cat /sys/class/power_supply/battery/temp 2>/dev/null)
echo "__STP_PROP__sysfs_bat=$cap"
echo "__STP_PROP__sysfs_temp=$tmp"
if [ -z "$cap" ]; then
  echo "__STP_DUMPSYS_BEGIN__"
  dumpsys battery 2>/dev/null
  echo "__STP_DUMPSYS_END__"
fi
echo "__STP_DF_BEGIN__"
df -k /data 2>/dev/null
echo "__STP_DF_END__"
`

// Probe executes a single batched shell,v2 probe against dev.Serial.
func (p *ADBProber) Probe(ctx context.Context, dev adb.DeviceInfo) (DeviceProbeResult, error) {
	if p == nil || p.Shell == nil {
		return DeviceProbeResult{BatteryLevel: -1}, fmt.Errorf("telemetry: nil ADBProber shell")
	}
	timeout := p.Timeout
	if timeout <= 0 {
		timeout = DefaultProbeTimeout
	}
	pctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	res, err := p.Shell.ShellV2(pctx, dev.Serial, batchedProbeScript, adb.ShellOptions{
		MaxOutputBytes: probeMaxOutputBytes,
	})
	if err != nil {
		return DeviceProbeResult{BatteryLevel: -1}, err
	}
	return ParseProbeOutput(string(res.Stdout), dev), nil
}

// ParseProbeOutput parses the structured section output of batchedProbeScript
// (including toybox dumpsys battery fallback and multi-line wrapped df -k /data).
func ParseProbeOutput(raw string, fallback adb.DeviceInfo) DeviceProbeResult {
	props := make(map[string]string, 10)
	var dumpsysLines []string
	var dfLines []string

	section := ""
	for _, rawLine := range strings.Split(raw, "\n") {
		line := strings.TrimSpace(rawLine)
		if line == "" {
			continue
		}
		switch line {
		case "__STP_DUMPSYS_BEGIN__":
			section = "dumpsys"
			continue
		case "__STP_DUMPSYS_END__":
			section = ""
			continue
		case "__STP_DF_BEGIN__":
			section = "df"
			continue
		case "__STP_DF_END__":
			section = ""
			continue
		}

		switch section {
		case "dumpsys":
			dumpsysLines = append(dumpsysLines, line)
		case "df":
			dfLines = append(dfLines, line)
		default:
			if strings.HasPrefix(line, "__STP_PROP__") {
				body := strings.TrimPrefix(line, "__STP_PROP__")
				if k, v, ok := strings.Cut(body, "="); ok {
					props[strings.TrimSpace(k)] = strings.TrimSpace(v)
				}
			} else if k, v, ok := strings.Cut(line, "="); ok {
				// Accept simple key=value lines for unit tests/backward compatibility.
				props[strings.TrimSpace(k)] = strings.TrimSpace(v)
			}
		}
	}

	out := DeviceProbeResult{
		BootCompleted: props["boot"] == "1",
		Model:         firstNonEmpty(props["model"], fallback.Model),
		Product:       firstNonEmpty(props["product"], fallback.Product),
		BuildVersion:  props["build"],
		Platform:      DetectPlatform(props["hw"], props["plat"], props["model"], props["product"]),
		BatteryLevel:  -1,
	}

	batRaw := firstNonEmpty(props["sysfs_bat"], props["bat"])
	tempRaw := firstNonEmpty(props["sysfs_temp"], props["temp"])
	if batRaw == "" || tempRaw == "" {
		dsBat, dsTemp := parseDumpsysBattery(dumpsysLines)
		if batRaw == "" {
			batRaw = dsBat
		}
		if tempRaw == "" {
			tempRaw = dsTemp
		}
	}

	if v, err := strconv.Atoi(batRaw); err == nil && v >= 0 && v <= 100 {
		out.BatteryLevel = int32(v)
	}
	if tempC, ok := parseAndroidTempTenths(tempRaw); ok {
		out.TemperatureC = tempC
	}

	if availKB, ok := parseDFDataAvailKB(dfLines); ok {
		out.DataFreeMB = availKB / 1024
	} else if kb, err := strconv.ParseUint(props["data_kb"], 10, 64); err == nil {
		out.DataFreeMB = kb / 1024
	}
	return out
}

func parseDumpsysBattery(lines []string) (level string, temp string) {
	for _, line := range lines {
		k, v, ok := strings.Cut(line, ":")
		if !ok {
			continue
		}
		key := strings.ToLower(strings.TrimSpace(k))
		val := strings.TrimSpace(v)
		switch key {
		case "level":
			if level == "" {
				level = val
			}
		case "temperature":
			if temp == "" {
				temp = val
			}
		}
	}
	return level, temp
}

// parseAndroidTempTenths parses Android sysfs power_supply/battery/temp and
// dumpsys battery temperature values. Both Android interfaces report integer
// tenths of °C (e.g. 50 => 5.0°C, 345 => 34.5°C, -25 => -2.5°C). Explicit
// decimal strings (e.g. "34.5") are parsed directly in °C.
func parseAndroidTempTenths(raw string) (float32, bool) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return 0, false
	}
	if strings.Contains(s, ".") {
		f, err := strconv.ParseFloat(s, 64)
		if err != nil || f < -50 || f > 200 {
			return 0, false
		}
		return float32(f), true
	}
	tenths, err := strconv.ParseInt(s, 10, 64)
	if err != nil || tenths < -500 || tenths > 2000 {
		return 0, false
	}
	return float32(tenths) / 10.0, true
}

// parseDFDataAvailKB parses POSIX/toybox `df -k /data` output, handling both
// single-line rows and wrapped rows where a long block device path occupies its
// own line ahead of the 1K-blocks / Used / Available columns.
func parseDFDataAvailKB(lines []string) (uint64, bool) {
	if len(lines) < 2 {
		return 0, false
	}
	// Skip header line ("Filesystem 1K-blocks Used Available Use% Mounted on");
	// flatten remaining tokens so wrapped device paths parse identically.
	var tokens []string
	for _, line := range lines[1:] {
		tokens = append(tokens, strings.Fields(line)...)
	}
	// Expected layout: <filesystem> <1K-blocks> <used> <available> <use%> <mountpoint>
	if len(tokens) < 4 {
		return 0, false
	}
	avail, err := strconv.ParseUint(tokens[3], 10, 64)
	if err != nil {
		return 0, false
	}
	return avail, true
}

// DetectPlatform classifies MTK / UNISOC / OTHER chipsets from Android build/hardware properties.
func DetectPlatform(hardware, boardPlatform, model, product string) agentv2.DevicePlatform {
	combined := strings.ToLower(strings.Join([]string{hardware, boardPlatform, model, product}, " "))
	combined = strings.TrimSpace(combined)
	if combined == "" {
		return agentv2.DevicePlatform_DEVICE_PLATFORM_UNSPECIFIED
	}
	for _, mtk := range []string{"mt6", "mt8", "mtk", "mediatek"} {
		if strings.Contains(combined, mtk) {
			return agentv2.DevicePlatform_DEVICE_PLATFORM_MTK
		}
	}
	for _, uni := range []string{"sp9", "ums", "ud7", "unisoc", "sprd", "sc9", "s98"} {
		if strings.Contains(combined, uni) {
			return agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC
		}
	}
	return agentv2.DevicePlatform_DEVICE_PLATFORM_OTHER
}

func firstNonEmpty(a, b string) string {
	if strings.TrimSpace(a) != "" {
		return strings.TrimSpace(a)
	}
	return strings.TrimSpace(b)
}
