//go:build linux

package telemetry

import (
	"math"
	"os"
	"strconv"
	"strings"
	"sync"
	"syscall"
)

// HostMetrics captures lightweight local host resource counters for HostTelemetrySnapshot.
type HostMetrics struct {
	CPUPercent    float32
	MemoryPercent float32
	HDDFreeGB     uint64
	ActiveJobs    uint32
}

var (
	procStatPath = "/proc/stat"
	cpuSampleMu  sync.Mutex
	lastCPUTotal uint64
	lastCPUIdle  uint64
	hasCPUSample bool
)

// DefaultHostMetrics reads Linux /proc/stat, /proc/meminfo and Statfs(diskPath) without spawning subprocesses.
func DefaultHostMetrics(diskPath string, activeJobs func() uint32) HostMetrics {
	var m HostMetrics
	if activeJobs != nil {
		m.ActiveJobs = activeJobs()
	}
	if diskPath == "" {
		diskPath = "/"
	}
	var st syscall.Statfs_t
	if err := syscall.Statfs(diskPath, &st); err == nil {
		freeBytes := st.Bavail * uint64(st.Bsize)
		m.HDDFreeGB = freeBytes / (1024 * 1024 * 1024)
	}
	m.CPUPercent = sampleCPUPercent()
	if data, err := os.ReadFile("/proc/meminfo"); err == nil {
		var totalKB, availKB uint64
		for _, line := range strings.Split(string(data), "\n") {
			fields := strings.Fields(line)
			if len(fields) < 2 {
				continue
			}
			switch fields[0] {
			case "MemTotal:":
				totalKB, _ = strconv.ParseUint(fields[1], 10, 64)
			case "MemAvailable:":
				availKB, _ = strconv.ParseUint(fields[1], 10, 64)
			}
		}
		if totalKB > 0 && availKB <= totalKB {
			m.MemoryPercent = float32(float64(totalKB-availKB) * 100.0 / float64(totalKB))
		}
	}
	return m
}

// sampleCPUPercent computes host CPU busy percentage from successive aggregate
// /proc/stat snapshots. The first sample records the baseline and returns 0.
func sampleCPUPercent() float32 {
	cpuSampleMu.Lock()
	defer cpuSampleMu.Unlock()

	data, err := os.ReadFile(procStatPath)
	if err != nil {
		return 0
	}
	total, idle, ok := parseAggregateCPUTimes(string(data))
	if !ok {
		return 0
	}
	if !hasCPUSample {
		hasCPUSample = true
		lastCPUTotal = total
		lastCPUIdle = idle
		return 0
	}
	prevTotal, prevIdle := lastCPUTotal, lastCPUIdle
	lastCPUTotal = total
	lastCPUIdle = idle
	if total <= prevTotal || idle < prevIdle {
		return 0
	}
	totalDelta := total - prevTotal
	idleDelta := idle - prevIdle
	if idleDelta > totalDelta || totalDelta == 0 {
		return 0
	}
	usage := float64(totalDelta-idleDelta) * 100.0 / float64(totalDelta)
	if math.IsNaN(usage) || usage < 0 {
		return 0
	}
	if usage > 100 {
		return 100
	}
	return float32(usage)
}

func parseAggregateCPUTimes(content string) (total, idle uint64, ok bool) {
	for _, line := range strings.Split(content, "\n") {
		fields := strings.Fields(line)
		if len(fields) < 5 || fields[0] != "cpu" {
			continue
		}
		// Fields: "cpu" user nice system idle iowait irq softirq steal ...
		// guest and guest_nice are already included in user and nice.
		limit := len(fields)
		if limit > 9 {
			limit = 9
		}
		var vals [8]uint64
		for i := 1; i < limit; i++ {
			v, err := strconv.ParseUint(fields[i], 10, 64)
			if err != nil {
				return 0, 0, false
			}
			vals[i-1] = v
			total += v
		}
		idle = vals[3] + vals[4] // idle + iowait
		return total, idle, true
	}
	return 0, 0, false
}
