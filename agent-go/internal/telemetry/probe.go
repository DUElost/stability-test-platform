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
// roundtrip per device (zero CLI subprocess fork).
type ADBProber struct {
	Shell   ShellExecutor
	Timeout time.Duration
}

// batchedProbeScript emits key=value lines in a single lightweight POSIX shell
// invocation (~5ms over native TCP shell,v2, avoiding expensive dumpsys unless sysfs is missing).
const batchedProbeScript = `
echo "boot=$(getprop sys.boot_completed)"
echo "model=$(getprop ro.product.model)"
echo "product=$(getprop ro.product.name)"
echo "build=$(getprop ro.build.display.id)"
echo "hw=$(getprop ro.hardware)"
echo "plat=$(getprop ro.board.platform)"
cap=$(cat /sys/class/power_supply/battery/capacity 2>/dev/null)
tmp=$(cat /sys/class/power_supply/battery/temp 2>/dev/null)
if [ -z "$cap" ]; then
  bat=$(dumpsys battery 2>/dev/null)
  cap=$(printf '%s\n' "$bat" | awk '/level:/{print $2; exit}')
  tmp=$(printf '%s\n' "$bat" | awk '/temperature:/{print $2; exit}')
fi
echo "bat=$cap"
echo "temp=$tmp"
df_kb=$(df -k /data 2>/dev/null | awk 'NR==2{print $4}')
echo "data_kb=$df_kb"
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

// ParseProbeOutput parses key=value lines produced by batchedProbeScript.
func ParseProbeOutput(raw string, fallback adb.DeviceInfo) DeviceProbeResult {
	kv := make(map[string]string, 10)
	for _, line := range strings.Split(raw, "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		k, v, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		kv[strings.TrimSpace(k)] = strings.TrimSpace(v)
	}

	out := DeviceProbeResult{
		BootCompleted: kv["boot"] == "1",
		Model:         firstNonEmpty(kv["model"], fallback.Model),
		Product:       firstNonEmpty(kv["product"], fallback.Product),
		BuildVersion:  kv["build"],
		Platform:      DetectPlatform(kv["hw"], kv["plat"], kv["model"], kv["product"]),
		BatteryLevel:  -1,
	}

	if v, err := strconv.Atoi(kv["bat"]); err == nil && v >= 0 && v <= 100 {
		out.BatteryLevel = int32(v)
	}
	if rawTemp, err := strconv.ParseFloat(kv["temp"], 64); err == nil && rawTemp > -500 && rawTemp < 2000 {
		// Android sysfs & dumpsys report battery temperature in tenths of °C (e.g. 345 => 34.5°C).
		if rawTemp > 100 || rawTemp < -100 {
			out.TemperatureC = float32(rawTemp / 10.0)
		} else {
			out.TemperatureC = float32(rawTemp)
		}
	}
	if kb, err := strconv.ParseUint(kv["data_kb"], 10, 64); err == nil {
		out.DataFreeMB = kb / 1024
	}
	return out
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
