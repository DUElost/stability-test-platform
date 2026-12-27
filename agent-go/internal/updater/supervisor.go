package updater

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// SupervisorConfig configures the ADR-0075 D4 in-binary rollback supervisor
// (`stp-agent --supervise`).
type SupervisorConfig struct {
	BinaryPath         string
	ChildArgs          []string
	ChildEnv           []string
	StateDir           string
	RequireADBHealth   bool
	HealthPollInterval time.Duration
	WindowOverride     time.Duration
	ShutdownGrace      time.Duration
	RestartBackoff     time.Duration
	Stdout             io.Writer
	Stderr             io.Writer
	Logf               func(string, ...any)
	// HealthProbeFn overrides the default child ReadyMarker verification in tests.
	HealthProbeFn func(ctx context.Context, binaryPath string) error
}

// RunSupervisor runs the target binary as a supervised child process with
// automatic 30-second health-window rollback on crash or failed health readiness
// whenever `pending_release.json` is present (ADR-0075 D4, #3324).
func RunSupervisor(ctx context.Context, cfg SupervisorConfig) error {
	if cfg.BinaryPath == "" {
		return errors.New("updater: SupervisorConfig.BinaryPath is required")
	}
	store, err := OpenStateStore(cfg.StateDir)
	if err != nil {
		return err
	}
	if cfg.HealthPollInterval <= 0 {
		cfg.HealthPollInterval = 250 * time.Millisecond
	}
	if cfg.ShutdownGrace <= 0 {
		cfg.ShutdownGrace = 10 * time.Second
	}
	if cfg.RestartBackoff <= 0 {
		cfg.RestartBackoff = time.Second
	}
	if cfg.Logf == nil {
		cfg.Logf = func(string, ...any) {}
	}

	absStateDir, err := filepath.Abs(cfg.StateDir)
	if err != nil {
		absStateDir = cfg.StateDir
	}
	readyFilePath := filepath.Join(absStateDir, "ready.json")

	for {
		if ctx.Err() != nil {
			return ctx.Err()
		}

		pending, err := store.LoadPendingRelease()
		if err != nil {
			cfg.Logf("supervisor: fail-closed: unreadable pending_release.json: %v", err)
			return fmt.Errorf("%w: %w", ErrPendingReleaseState, err)
		}

		// Clear any prior child's ready marker before spawning a new process so
		// stale markers can never falsely promote a broken candidate.
		_ = os.Remove(readyFilePath)

		var effectiveWindow time.Duration
		if pending != nil {
			effectiveWindow = time.Duration(clampHealthWindow(pending.HealthWindowSeconds)) * time.Second
			if cfg.WindowOverride > 0 {
				effectiveWindow = cfg.WindowOverride
			}
		}

		cmd := exec.Command(cfg.BinaryPath, cfg.ChildArgs...)
		baseEnv := cfg.ChildEnv
		if len(baseEnv) == 0 {
			baseEnv = os.Environ()
		}
		envOverrides := map[string]string{
			"STP_SUPERVISED": "1",
			"STP_READY_FILE": readyFilePath,
		}
		if effectiveWindow > 0 {
			envOverrides["STP_HEALTH_WINDOW_MS"] = strconv.FormatInt(effectiveWindow.Milliseconds(), 10)
		}
		cmd.Env = withEnvOverrides(baseEnv, envOverrides)
		if cfg.Stdout != nil {
			cmd.Stdout = cfg.Stdout
		} else {
			cmd.Stdout = os.Stdout
		}
		if cfg.Stderr != nil {
			cmd.Stderr = cfg.Stderr
		} else {
			cmd.Stderr = os.Stderr
		}
		configureSupervisorChild(cmd)

		if err := cmd.Start(); err != nil {
			if pending != nil {
				cfg.Logf("supervisor: candidate %s failed to start (%v); rolling back to %s", pending.TargetVersion, err, pending.PreviousVersion)
				if rbErr := performSupervisorRollback(store, pending, "candidate_start_failed: "+err.Error()); rbErr != nil {
					return rbErr
				}
				continue
			}
			return fmt.Errorf("supervisor: start %q: %w", cfg.BinaryPath, err)
		}

		pid := cmd.Process.Pid
		waitCh := make(chan error, 1)
		go func() {
			waitCh <- cmd.Wait()
		}()

		if pending != nil {
			window := effectiveWindow
			probeFn := cfg.HealthProbeFn
			if probeFn == nil {
				probeFn = func(_ context.Context, _ string) error {
					return verifyChildReadyMarker(readyFilePath, pid, pending, cfg.RequireADBHealth)
				}
			}
			promoted, childExited, rollbackReason := watchCandidateHealthWindow(ctx, waitCh, cfg, probeFn, window)
			if ctx.Err() != nil {
				if !childExited {
					terminateChildGroup(pid, waitCh, cfg.ShutdownGrace)
				}
				return ctx.Err()
			}
			if !promoted {
				cfg.Logf("supervisor: candidate %s failed health window (%s); rolling back to %s", pending.TargetVersion, rollbackReason, pending.PreviousVersion)
				if !childExited {
					terminateChildGroup(pid, waitCh, cfg.ShutdownGrace)
				}
				if rbErr := performSupervisorRollback(store, pending, rollbackReason); rbErr != nil {
					return rbErr
				}
				continue
			}
			cfg.Logf("supervisor: candidate %s passed health window; promoting release %s", pending.TargetVersion, pending.ReleaseID)
			if err := store.SavePendingResult(&PendingResultRecord{
				ReleaseID:       pending.ReleaseID,
				HostID:          pending.HostID,
				Component:       pending.Component,
				PreviousVersion: pending.PreviousVersion,
				CurrentVersion:  pending.TargetVersion,
				RolledBack:      false,
				Detail:          "promoted",
				ReportedAtMs:    time.Now().UnixMilli(),
			}); err != nil {
				cfg.Logf("supervisor: failed to persist promotion result: %v", err)
				terminateChildGroup(pid, waitCh, cfg.ShutdownGrace)
				return fmt.Errorf("supervisor: persist promotion result: %w", err)
			}
			if err := store.ClearPendingRelease(); err != nil {
				cfg.Logf("supervisor: failed to clear pending_release.json after promotion: %v", err)
				terminateChildGroup(pid, waitCh, cfg.ShutdownGrace)
				return fmt.Errorf("supervisor: clear pending_release.json: %w", err)
			}
		}

		// Steady-state supervision: wait for child exit or parent shutdown signal.
		select {
		case <-ctx.Done():
			terminateChildGroup(pid, waitCh, cfg.ShutdownGrace)
			return ctx.Err()
		case waitErr := <-waitCh:
			if ctx.Err() != nil {
				return ctx.Err()
			}
			exitCode := extractExitCode(waitErr)
			if exitCode == ExitCodeRestartForUpdate {
				cfg.Logf("supervisor: child exited for staged update (code %d); relaunching immediately", exitCode)
				continue
			}
			if waitErr == nil {
				// Clean exit (code 0) with no pending update -> exit supervisor cleanly.
				p, pErr := store.LoadPendingRelease()
				if pErr != nil {
					cfg.Logf("supervisor: fail-closed: unreadable pending_release.json: %v", pErr)
					return fmt.Errorf("%w: %w", ErrPendingReleaseState, pErr)
				}
				if p != nil {
					continue
				}
				return nil
			}
			cfg.Logf("supervisor: child exited unexpectedly (code=%d err=%v); restarting in %v", exitCode, waitErr, cfg.RestartBackoff)
			timer := time.NewTimer(cfg.RestartBackoff)
			select {
			case <-ctx.Done():
				timer.Stop()
				return ctx.Err()
			case <-timer.C:
			}
		}
	}
}

func verifyChildReadyMarker(readyPath string, expectedPID int, pending *PendingReleaseState, requireADB bool) error {
	if pending == nil {
		return errors.New("nil pending release state")
	}
	m, err := ReadReadyMarker(readyPath)
	if err != nil {
		return err
	}
	if m == nil {
		return errors.New("waiting for candidate readiness marker")
	}
	if m.PID != expectedPID {
		return fmt.Errorf("ready marker pid=%d does not match candidate pid=%d", m.PID, expectedPID)
	}
	wantHost := strings.TrimSpace(pending.HostID)
	gotHost := strings.TrimSpace(m.HostID)
	if wantHost == "" || gotHost == "" || gotHost != wantHost {
		return fmt.Errorf("candidate host_id %q != expected %q", gotHost, wantHost)
	}
	wantVer := strings.TrimSpace(pending.TargetVersion)
	gotVer := strings.TrimSpace(m.AgentVersion)
	if wantVer == "" || gotVer == "" || gotVer != wantVer {
		return fmt.Errorf("candidate version %q != target %q", gotVer, wantVer)
	}
	if !m.NATSOK {
		return errors.New("candidate NATS connection not ready")
	}
	if !m.CapabilitiesPublished {
		return errors.New("candidate host_capabilities KV not yet published")
	}
	if requireADB && !m.ADBOK {
		return errors.New("candidate local ADB health check failed")
	}
	return nil
}

func watchCandidateHealthWindow(
	ctx context.Context,
	waitCh <-chan error,
	cfg SupervisorConfig,
	probeFn func(ctx context.Context, binaryPath string) error,
	window time.Duration,
) (promoted bool, childExited bool, failReason string) {
	deadline := time.NewTimer(window)
	defer deadline.Stop()

	probeTicker := time.NewTicker(cfg.HealthPollInterval)
	defer probeTicker.Stop()

	probeCtx, cancelProbe := context.WithTimeout(ctx, window)
	defer cancelProbe()

	var lastProbeErr error
	probeResCh := make(chan error, 1)
	probeInFlight := false

	startProbe := func() {
		if probeInFlight {
			return
		}
		probeInFlight = true
		go func() {
			probeResCh <- probeFn(probeCtx, cfg.BinaryPath)
		}()
	}

	drainProbe := func() {
		cancelProbe()
		if !probeInFlight {
			return
		}
		select {
		case <-probeResCh:
		case <-time.After(100 * time.Millisecond):
		}
	}

	for {
		select {
		case <-ctx.Done():
			drainProbe()
			return false, false, "supervisor_shutdown"
		case waitErr := <-waitCh:
			drainProbe()
			return false, true, fmt.Sprintf("candidate_exited_during_health_window: %v", waitErr)
		case <-deadline.C:
			drainProbe()
			if lastProbeErr != nil {
				return false, false, fmt.Sprintf("health_window_timeout: %v", lastProbeErr)
			}
			return false, false, "health_window_timeout"
		case <-probeTicker.C:
			startProbe()
		case err := <-probeResCh:
			probeInFlight = false
			if err == nil {
				// Confirm child did not simultaneously crash right as readiness passed.
				select {
				case waitErr := <-waitCh:
					return false, true, fmt.Sprintf("candidate_crashed_after_probe: %v", waitErr)
				default:
					return true, false, ""
				}
			}
			lastProbeErr = err
		}
	}
}

func performSupervisorRollback(store *StateStore, pending *PendingReleaseState, reason string) error {
	if err := restoreBackupAtomic(pending); err != nil {
		return err
	}
	if err := store.SavePendingResult(&PendingResultRecord{
		ReleaseID:       pending.ReleaseID,
		HostID:          pending.HostID,
		Component:       pending.Component,
		PreviousVersion: pending.PreviousVersion,
		CurrentVersion:  pending.PreviousVersion,
		RolledBack:      true,
		Detail:          reason,
		ReportedAtMs:    time.Now().UnixMilli(),
	}); err != nil {
		return err
	}
	return store.ClearPendingRelease()
}

func terminateChildGroup(pid int, waitCh <-chan error, grace time.Duration) {
	signalChildGroup(pid, true)
	timer := time.NewTimer(grace)
	defer timer.Stop()
	select {
	case <-waitCh:
		return
	case <-timer.C:
		signalChildGroup(pid, false)
		select {
		case <-waitCh:
		case <-time.After(2 * time.Second):
		}
	}
}

func extractExitCode(err error) int {
	if err == nil {
		return 0
	}
	var exitErr *exec.ExitError
	if errors.As(err, &exitErr) {
		return exitErr.ExitCode()
	}
	return -1
}

func withEnvOverrides(base []string, overrides map[string]string) []string {
	out := make([]string, 0, len(base)+len(overrides))
	for _, kv := range base {
		key := kv
		if idx := indexByte(kv, '='); idx >= 0 {
			key = kv[:idx]
		}
		if _, replaced := overrides[key]; replaced {
			continue
		}
		out = append(out, kv)
	}
	for k, v := range overrides {
		out = append(out, k+"="+v)
	}
	return out
}

func indexByte(s string, b byte) int {
	for i := 0; i < len(s); i++ {
		if s[i] == b {
			return i
		}
	}
	return -1
}
