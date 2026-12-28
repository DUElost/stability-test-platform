//go:build linux

package telemetry

import (
	"fmt"
	"math"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func resetCPUStateForTest() {
	cpuSampleMu.Lock()
	defer cpuSampleMu.Unlock()
	hasCPUSample = false
	lastCPUTotal = 0
	lastCPUIdle = 0
}

func setProcStatPathForTest(t *testing.T, path string) {
	t.Helper()
	cpuSampleMu.Lock()
	prev := procStatPath
	procStatPath = path
	cpuSampleMu.Unlock()
	t.Cleanup(func() {
		cpuSampleMu.Lock()
		procStatPath = prev
		cpuSampleMu.Unlock()
		resetCPUStateForTest()
	})
	resetCPUStateForTest()
}

func TestDefaultHostMetricsProcStatSnapshots(t *testing.T) {
	dir := t.TempDir()
	statPath := filepath.Join(dir, "proc_stat")
	// total1 = 100+0+100+600+50+10+10+30 = 900, idleAll1 = 600+50 = 650
	snap1 := "cpu  100 0 100 600 50 10 10 30 0 0\ncpu0 100 0 100 600 50 10 10 30 0 0\n"
	if err := os.WriteFile(statPath, []byte(snap1), 0o644); err != nil {
		t.Fatalf("write snap1: %v", err)
	}
	setProcStatPathForTest(t, statPath)

	m1 := DefaultHostMetrics(dir, func() uint32 { return 5 })
	if m1.CPUPercent != 0 {
		t.Fatalf("first sample CPUPercent = %v, want 0 before a prior baseline exists", m1.CPUPercent)
	}
	if m1.ActiveJobs != 5 {
		t.Fatalf("ActiveJobs = %d, want 5", m1.ActiveJobs)
	}

	// total2 = 180+0+140+700+70+20+20+70 = 1200, idleAll2 = 700+70 = 770
	// deltaTotal = 300, deltaIdle = 120 -> busy = 180/300 = 60.0%
	snap2 := "cpu  180 0 140 700 70 20 20 70 0 0\ncpu0 180 0 140 700 70 20 20 70 0 0\n"
	if err := os.WriteFile(statPath, []byte(snap2), 0o644); err != nil {
		t.Fatalf("write snap2: %v", err)
	}
	m2 := DefaultHostMetrics(dir, nil)
	if m2.CPUPercent <= 0 || math.Abs(float64(m2.CPUPercent-60.0)) > 0.01 {
		t.Fatalf("second sample CPUPercent = %v, want ~60.0", m2.CPUPercent)
	}

	// Counter reset / wrap must never yield NaN or leave [0, 100].
	if err := os.WriteFile(statPath, []byte("cpu  10 0 10 50 5 0 0 0 0 0\n"), 0o644); err != nil {
		t.Fatalf("write reset snap: %v", err)
	}
	m3 := DefaultHostMetrics(dir, nil)
	if math.IsNaN(float64(m3.CPUPercent)) || m3.CPUPercent < 0 || m3.CPUPercent > 100 {
		t.Fatalf("CPUPercent after counter reset out of [0,100]: %v", m3.CPUPercent)
	}
}

func TestDefaultHostMetricsConcurrentRace(t *testing.T) {
	dir := t.TempDir()
	statPath := filepath.Join(dir, "proc_stat")
	writeAtomic := func(total, idle uint64) {
		tmp := filepath.Join(dir, "proc_stat.tmp")
		user := total - idle
		content := fmt.Sprintf("cpu  %d 0 0 %d 0 0 0 0 0 0\n", user, idle)
		if err := os.WriteFile(tmp, []byte(content), 0o644); err != nil {
			t.Errorf("write tmp stat: %v", err)
			return
		}
		if err := os.Rename(tmp, statPath); err != nil {
			t.Errorf("rename stat: %v", err)
		}
	}
	writeAtomic(1000, 600)
	setProcStatPathForTest(t, statPath)

	stopWriter := make(chan struct{})
	var writerWG sync.WaitGroup
	writerWG.Add(1)
	go func() {
		defer writerWG.Done()
		var seq uint64
		for {
			select {
			case <-stopWriter:
				return
			default:
			}
			seq++
			writeAtomic(1000+seq*40, 600+seq*30)
			time.Sleep(200 * time.Microsecond)
		}
	}()

	var badCount atomic.Int32
	var wg sync.WaitGroup
	for g := 0; g < 16; g++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 60; i++ {
				m := DefaultHostMetrics(dir, func() uint32 { return 1 })
				if math.IsNaN(float64(m.CPUPercent)) || m.CPUPercent < 0 || m.CPUPercent > 100 {
					badCount.Add(1)
				}
			}
		}()
	}
	wg.Wait()
	close(stopWriter)
	writerWG.Wait()
	if badCount.Load() != 0 {
		t.Fatalf("observed %d out-of-range CPUPercent values under concurrency", badCount.Load())
	}
}
