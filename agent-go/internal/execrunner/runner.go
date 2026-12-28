// Package execrunner implements the standardized os/exec managed execution
// layer for existing Python/Shell scripts, vendor binaries (SPFlashTool,
// spd_dump, start_log_scan, Scan-Result-GT), and Stage 4C custom loops
// (ADR-0075 D2).
package execrunner

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	// DefaultMaxOutputBytes bounds combined captured stdout+stderr to prevent OOM.
	DefaultMaxOutputBytes = 16 * 1024 * 1024

	// DefaultGracePeriod is the SIGTERM -> SIGKILL escalation window for process groups.
	DefaultGracePeriod = 500 * time.Millisecond

	// DefaultWaitDelay bounds pipe drain wait after SIGKILL.
	DefaultWaitDelay = 500 * time.Millisecond

	// MaxStepParamsEnvBytes mirrors the V1 pipeline_engine STP_STEP_PARAMS
	// injection bound. Params JSON larger than this is only exposed via the
	// 0600 STP_PARAMS_FILE to avoid E2BIG and parent-env leftovers.
	MaxStepParamsEnvBytes = 65536
)

var (
	// ErrInvalidSpec indicates a malformed command specification (empty binary or NUL bytes).
	ErrInvalidSpec = errors.New("execrunner: invalid command spec")
)

// Spec describes one managed subprocess invocation. Commands are executed
// directly via os/exec (never through an implicit shell).
type Spec struct {
	Command        string
	Args           []string
	WorkDir        string
	Env            map[string]string
	Params         map[string]any // serialized to a 0600 JSON temp file and exposed as STP_PARAMS_FILE
	Timeout        time.Duration  // <=0 means inherit parent ctx deadline only
	GracePeriod    time.Duration  // <0 means immediate SIGKILL; 0 uses DefaultGracePeriod
	MaxOutputBytes int            // <=0 uses DefaultMaxOutputBytes
	CleanEnv       bool           // if true, omit Runner.BaseEnv and pass only Spec.Env + STP_PARAMS_FILE
}

// Result captures bounded structured execution output and termination metadata.
type Result struct {
	ExitCode       int
	Stdout         []byte
	Stderr         []byte
	Truncated      bool
	TimedOut       bool
	KilledByCancel bool
	StartedAt      time.Time
	FinishedAt     time.Time
	Duration       time.Duration
}

// Runner executes external scripts and vendor tools with process-group
// isolation, parameter-file injection, and bounded output capture.
type Runner struct {
	BaseEnv        []string
	DefaultWorkDir string
}

// NewRunner returns a Runner inheriting the current process environment.
func NewRunner() *Runner {
	return &Runner{
		BaseEnv: os.Environ(),
	}
}

// Run executes spec under ctx. On timeout or parent cancellation, it sends
// SIGTERM to the entire process group, waits GracePeriod for clean exit,
// escalates to SIGKILL on the process group, and always returns the context
// error (context.DeadlineExceeded or context.Canceled) rather than masking it
// behind *exec.ExitError.
func (r *Runner) Run(ctx context.Context, spec Spec) (Result, error) {
	if err := validateSpec(spec); err != nil {
		return Result{ExitCode: -1}, err
	}
	if ctxErr := ctx.Err(); ctxErr != nil {
		return Result{
			ExitCode:       -1,
			TimedOut:       errors.Is(ctxErr, context.DeadlineExceeded),
			KilledByCancel: errors.Is(ctxErr, context.Canceled),
		}, ctxErr
	}

	var paramsPath string
	var stepParams string
	injectStepParams := false
	if spec.Params != nil {
		raw, err := json.Marshal(spec.Params)
		if err != nil {
			return Result{ExitCode: -1}, fmt.Errorf("execrunner: marshal params JSON: %w", err)
		}
		paramsPath, err = writeParamsFileRaw(raw)
		if err != nil {
			return Result{ExitCode: -1}, err
		}
		defer os.Remove(paramsPath)
		if len(raw) <= MaxStepParamsEnvBytes {
			stepParams = string(raw)
			injectStepParams = true
		}
	}

	runCtx := ctx
	var cancelTimeout context.CancelFunc
	if spec.Timeout > 0 {
		runCtx, cancelTimeout = context.WithTimeout(ctx, spec.Timeout)
		defer cancelTimeout()
	}

	// Separate killCtx drives os/exec WaitDelay pipe teardown ONLY once we escalate to SIGKILL.
	killCtx, cancelKill := context.WithCancel(context.Background())
	defer cancelKill()

	cmd := exec.CommandContext(killCtx, spec.Command, spec.Args...)
	configureProcessGroup(cmd)
	cmd.WaitDelay = DefaultWaitDelay

	workDir := strings.TrimSpace(spec.WorkDir)
	if workDir == "" {
		workDir = r.DefaultWorkDir
	}
	cmd.Dir = workDir
	cmd.Env = r.buildEnv(spec.Env, paramsPath, stepParams, injectStepParams, spec.CleanEnv)

	maxOut := spec.MaxOutputBytes
	if maxOut <= 0 {
		maxOut = DefaultMaxOutputBytes
	}
	var outBuf, errBuf bytes.Buffer
	lim := &cappedPairWriter{remaining: maxOut}
	cmd.Stdout = &cappedChildWriter{parent: lim, dst: &outBuf}
	cmd.Stderr = &cappedChildWriter{parent: lim, dst: &errBuf}

	startedAt := time.Now()
	if err := cmd.Start(); err != nil {
		return Result{
			ExitCode:   -1,
			StartedAt:  startedAt,
			FinishedAt: time.Now(),
		}, fmt.Errorf("execrunner: start %q: %w", spec.Command, err)
	}

	pid := cmd.Process.Pid
	waitCh := make(chan error, 1)
	go func() {
		waitCh <- cmd.Wait()
	}()

	var waitErr error
	var interruptedErr error
	select {
	case waitErr = <-waitCh:
		// Completed before timeout or cancellation.
	case <-runCtx.Done():
		interruptedErr = runCtx.Err()
		grace := spec.GracePeriod
		if grace == 0 {
			grace = DefaultGracePeriod
		}
		if grace > 0 {
			signalProcessGroup(pid, true) // SIGTERM entire process group first
			timer := time.NewTimer(grace)
			select {
			case waitErr = <-waitCh:
				timer.Stop()
			case <-timer.C:
				signalProcessGroup(pid, false) // SIGKILL entire process group
				cancelKill()                   // engage cmd.WaitDelay for lingering pipes
				waitErr = <-waitCh
			}
		} else {
			signalProcessGroup(pid, false)
			cancelKill()
			waitErr = <-waitCh
		}
	}

	finishedAt := time.Now()
	res := Result{
		Stdout:     outBuf.Bytes(),
		Stderr:     errBuf.Bytes(),
		Truncated:  lim.isTruncated(),
		StartedAt:  startedAt,
		FinishedAt: finishedAt,
		Duration:   finishedAt.Sub(startedAt),
	}

	var exitErr *exec.ExitError
	if waitErr != nil && errors.As(waitErr, &exitErr) {
		res.ExitCode = exitErr.ExitCode()
	}

	if interruptedErr != nil {
		if waitErr == nil && res.ExitCode == 0 {
			res.ExitCode = -1
		}
		res.TimedOut = errors.Is(interruptedErr, context.DeadlineExceeded)
		res.KilledByCancel = errors.Is(interruptedErr, context.Canceled)
		return res, interruptedErr
	}

	if waitErr != nil {
		if exitErr != nil {
			return res, nil
		}
		res.ExitCode = -1
		return res, waitErr
	}
	return res, nil
}

// LoopOptions configures Stage 4C custom script loops (ADR-0073 D1, ADR-0075 D2).
type LoopOptions struct {
	Interval       time.Duration
	NonFatal       bool
	RunImmediately bool
	OnTick         func(tick int, res Result, err error)
}

// RunLoop repeatedly invokes spec on Interval until ctx cancels (or until a
// fatal failure when opts.NonFatal is false).
func (r *Runner) RunLoop(ctx context.Context, spec Spec, opts LoopOptions) error {
	if opts.Interval <= 0 {
		return errors.New("execrunner: loop interval must be positive")
	}
	if err := validateSpec(spec); err != nil {
		return err
	}

	tick := 0
	execOne := func() error {
		tick++
		res, err := r.Run(ctx, spec)
		if opts.OnTick != nil {
			opts.OnTick(tick, res, err)
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if err != nil {
			if opts.NonFatal {
				return nil
			}
			return err
		}
		if res.ExitCode != 0 && !opts.NonFatal {
			return fmt.Errorf("execrunner: loop command %q exited with code %d", spec.Command, res.ExitCode)
		}
		return nil
	}

	if opts.RunImmediately {
		if err := execOne(); err != nil {
			return err
		}
	}

	ticker := time.NewTicker(opts.Interval)
	defer ticker.Stop()

	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-ticker.C:
			if err := execOne(); err != nil {
				return err
			}
		}
	}
}

func validateSpec(spec Spec) error {
	if strings.TrimSpace(spec.Command) == "" || strings.IndexByte(spec.Command, 0) >= 0 {
		return fmt.Errorf("%w: empty or NUL command", ErrInvalidSpec)
	}
	if strings.IndexByte(spec.WorkDir, 0) >= 0 {
		return fmt.Errorf("%w: NUL in workdir", ErrInvalidSpec)
	}
	for _, a := range spec.Args {
		if strings.IndexByte(a, 0) >= 0 {
			return fmt.Errorf("%w: NUL in argument", ErrInvalidSpec)
		}
	}
	for k, v := range spec.Env {
		if k == "" || strings.ContainsAny(k, "=\x00") || strings.IndexByte(v, 0) >= 0 {
			return fmt.Errorf("%w: invalid env key/value %q", ErrInvalidSpec, k)
		}
	}
	return nil
}

func writeParamsFileRaw(raw []byte) (string, error) {
	f, err := os.CreateTemp("", "stp-params-*.json")
	if err != nil {
		return "", fmt.Errorf("execrunner: create params temp file: %w", err)
	}
	path := f.Name()
	if err := f.Chmod(0o600); err != nil {
		_ = f.Close()
		_ = os.Remove(path)
		return "", fmt.Errorf("execrunner: chmod params file: %w", err)
	}
	if _, err := f.Write(raw); err != nil {
		_ = f.Close()
		_ = os.Remove(path)
		return "", fmt.Errorf("execrunner: write params file: %w", err)
	}
	if err := f.Close(); err != nil {
		_ = os.Remove(path)
		return "", fmt.Errorf("execrunner: close params file: %w", err)
	}
	return path, nil
}

func (r *Runner) buildEnv(overrides map[string]string, paramsPath, stepParams string, injectStepParams, cleanEnv bool) []string {
	merged := make(map[string]string, len(r.BaseEnv)+len(overrides)+2)
	if !cleanEnv {
		for _, kv := range r.BaseEnv {
			if k, v, ok := strings.Cut(kv, "="); ok {
				merged[k] = v
			}
		}
	}
	for k, v := range overrides {
		merged[k] = v
	}
	if paramsPath != "" {
		merged["STP_PARAMS_FILE"] = paramsPath
		if injectStepParams {
			merged["STP_STEP_PARAMS"] = stepParams
		} else {
			// Oversized params are exposed only via STP_PARAMS_FILE: explicitly
			// delete any parent/override STP_STEP_PARAMS so CleanEnv=false cannot
			// leak a stale value or exceed ARG_MAX.
			delete(merged, "STP_STEP_PARAMS")
		}
	}
	keys := make([]string, 0, len(merged))
	for k := range merged {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	out := make([]string, 0, len(keys))
	for _, k := range keys {
		out = append(out, k+"="+merged[k])
	}
	return out
}

type cappedPairWriter struct {
	mu        sync.Mutex
	remaining int
	truncated bool
}

func (c *cappedPairWriter) isTruncated() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.truncated
}

type cappedChildWriter struct {
	parent *cappedPairWriter
	dst    *bytes.Buffer
}

func (w *cappedChildWriter) Write(p []byte) (int, error) {
	w.parent.mu.Lock()
	defer w.parent.mu.Unlock()
	if w.parent.remaining <= 0 {
		w.parent.truncated = true
		return len(p), nil
	}
	if len(p) <= w.parent.remaining {
		w.parent.remaining -= len(p)
		_, _ = w.dst.Write(p)
		return len(p), nil
	}
	_, _ = w.dst.Write(p[:w.parent.remaining])
	w.parent.remaining = 0
	w.parent.truncated = true
	return len(p), nil
}
