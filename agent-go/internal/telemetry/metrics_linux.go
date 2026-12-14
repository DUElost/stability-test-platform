//go:build linux

package telemetry

import (
	"os"
	"strconv"
	"strings"
	"syscall"
)

// HostMetrics captures lightweight local host resource counters for HostTelemetrySnapshot.
type HostMetrics struct {
	CPUPercent    float32
	MemoryPercent float32
	HDDFreeGB     uint64
	ActiveJobs    uint32
}

// DefaultHostMetrics reads Linux /proc/meminfo and Statfs(diskPath) without spawning subprocesses.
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
