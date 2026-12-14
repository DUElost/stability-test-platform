//go:build !linux

package telemetry

// HostMetrics captures lightweight local host resource counters for HostTelemetrySnapshot.
type HostMetrics struct {
	CPUPercent    float32
	MemoryPercent float32
	HDDFreeGB     uint64
	ActiveJobs    uint32
}

// DefaultHostMetrics returns zeroed host resource counters on non-Linux hosts.
func DefaultHostMetrics(_ string, activeJobs func() uint32) HostMetrics {
	var m HostMetrics
	if activeJobs != nil {
		m.ActiveJobs = activeJobs()
	}
	return m
}
