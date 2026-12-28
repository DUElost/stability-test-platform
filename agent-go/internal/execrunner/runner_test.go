package execrunner

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestRunnerSuccessParamsFileInjectionAndCleanup(t *testing.T) {
	script := filepath.Join(t.TempDir(), "echo_params.sh")
	body := "#!/bin/sh\n" +
		"echo \"PATH=$STP_PARAMS_FILE\"\n" +
		"cat \"$STP_PARAMS_FILE\"\n" +
		"echo \"\"\n" +
		"echo \"SER=$STP_DEVICE_SERIAL\" >&2\n"
	if err := os.WriteFile(script, []byte(body), 0o755); err != nil {
		t.Fatalf("write script: %v", err)
	}

	r := NewRunner()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	res, err := r.Run(ctx, Spec{
		Command: script,
		Env:     map[string]string{"STP_DEVICE_SERIAL": "SER_EXEC_01"},
		Params:  map[string]any{"duration_sec": 3600, "specialty": "monkey"},
	})
	if err != nil {
		t.Fatalf("Run: %v", err)
	}
	if res.ExitCode != 0 {
		t.Fatalf("ExitCode = %d, want 0", res.ExitCode)
	}
	lines := strings.Split(strings.TrimSpace(string(res.Stdout)), "\n")
	if len(lines) < 2 || !strings.HasPrefix(lines[0], "PATH=") {
		t.Fatalf("unexpected stdout: %q", string(res.Stdout))
	}
	paramsFile := strings.TrimPrefix(lines[0], "PATH=")
	if !strings.Contains(lines[1], `"specialty":"monkey"`) {
		t.Fatalf("params JSON missing expected fields: %q", lines[1])
	}
	if strings.TrimSpace(string(res.Stderr)) != "SER=SER_EXEC_01" {
		t.Fatalf("stderr = %q, want SER=SER_EXEC_01", string(res.Stderr))
	}
	// Temp params file must be removed immediately after Run returns.
	if _, statErr := os.Stat(paramsFile); !errors.Is(statErr, os.ErrNotExist) {
		t.Fatalf("params temp file %q was not cleaned up (stat err=%v)", paramsFile, statErr)
	}
}

func paramsMapWithJSONLen(t *testing.T, want int) map[string]any {
	t.Helper()
	// {"padding":"..."} has 14 bytes of fixed JSON syntax.
	prefix := `{"padding":""}`
	padLen := want - len(prefix)
	if padLen < 0 {
		t.Fatalf("requested JSON length %d too small", want)
	}
	params := map[string]any{"padding": strings.Repeat("a", padLen)}
	raw, err := json.Marshal(params)
	if err != nil {
		t.Fatalf("marshal params: %v", err)
	}
	if len(raw) != want {
		t.Fatalf("params JSON len = %d, want %d", len(raw), want)
	}
	return params
}

func TestRunnerStepParamsEnvInjectionBoundaryAndCleanup(t *testing.T) {
	script := filepath.Join(t.TempDir(), "dump_params.sh")
	body := "#!/bin/sh\n" +
		"echo \"MODE=$(stat -c '%a' \"$STP_PARAMS_FILE\")\"\n" +
		"echo \"SIZE=$(wc -c < \"$STP_PARAMS_FILE\" | tr -d ' ')\"\n" +
		"if [ \"${STP_STEP_PARAMS+x}\" = \"x\" ]; then\n" +
		"  echo \"ENV_SET=1\"\n" +
		"  echo \"ENV_LEN=${#STP_STEP_PARAMS}\"\n" +
		"  echo \"ENV_BEGIN\"\n" +
		"  printf '%s' \"$STP_STEP_PARAMS\"\n" +
		"  echo \"\"\n" +
		"  echo \"ENV_END\"\n" +
		"else\n" +
		"  echo \"ENV_SET=0\"\n" +
		"fi\n" +
		"echo \"FILE_BEGIN\"\n" +
		"cat \"$STP_PARAMS_FILE\"\n" +
		"echo \"\"\n" +
		"echo \"FILE_END\"\n"
	if err := os.WriteFile(script, []byte(body), 0o755); err != nil {
		t.Fatalf("write script: %v", err)
	}

	extract := func(stdout string) (mode string, size int, envSet bool, envLen int, envVal, fileVal string) {
		t.Helper()
		lines := strings.Split(stdout, "\n")
		for _, line := range lines {
			switch {
			case strings.HasPrefix(line, "MODE="):
				mode = strings.TrimPrefix(line, "MODE=")
			case strings.HasPrefix(line, "SIZE="):
				size, _ = strconv.Atoi(strings.TrimPrefix(line, "SIZE="))
			case strings.HasPrefix(line, "ENV_SET="):
				envSet = strings.TrimPrefix(line, "ENV_SET=") == "1"
			case strings.HasPrefix(line, "ENV_LEN="):
				envLen, _ = strconv.Atoi(strings.TrimPrefix(line, "ENV_LEN="))
			}
		}
		if begin := strings.Index(stdout, "ENV_BEGIN\n"); begin >= 0 {
			rest := stdout[begin+len("ENV_BEGIN\n"):]
			if end := strings.Index(rest, "\nENV_END\n"); end >= 0 {
				envVal = rest[:end]
			}
		}
		if begin := strings.Index(stdout, "FILE_BEGIN\n"); begin >= 0 {
			rest := stdout[begin+len("FILE_BEGIN\n"):]
			if end := strings.Index(rest, "\nFILE_END\n"); end >= 0 {
				fileVal = rest[:end]
			}
		}
		return mode, size, envSet, envLen, envVal, fileVal
	}

	// 1. <= 64 KiB: inject both 0600 STP_PARAMS_FILE and STP_STEP_PARAMS.
	small := map[string]any{"duration_sec": 3600, "specialty": "monkey"}
	r := &Runner{BaseEnv: []string{"STP_STEP_PARAMS=stale-parent", "PATH=/usr/bin:/bin"}}
	res, err := r.Run(context.Background(), Spec{Command: script, Params: small})
	if err != nil {
		t.Fatalf("Run(small): %v", err)
	}
	mode, size, envSet, envLen, envVal, fileVal := extract(string(res.Stdout))
	if mode != "600" {
		t.Fatalf("small STP_PARAMS_FILE mode = %q, want 600", mode)
	}
	if !envSet || envVal == "stale-parent" {
		t.Fatalf("small STP_STEP_PARAMS not injected: envSet=%v envVal=%q", envSet, envVal)
	}
	if envLen != len(envVal) || size != len(envVal) || fileVal != envVal {
		t.Fatalf("small params mismatch: envLen=%d size=%d env=%q file=%q", envLen, size, envVal, fileVal)
	}
	if !strings.Contains(envVal, `"specialty":"monkey"`) || !strings.Contains(envVal, `"duration_sec":3600`) {
		t.Fatalf("small STP_STEP_PARAMS JSON missing fields: %q", envVal)
	}

	// 2. Exactly 64 KiB is still injected.
	boundary := paramsMapWithJSONLen(t, MaxStepParamsEnvBytes)
	res, err = r.Run(context.Background(), Spec{Command: script, Params: boundary})
	if err != nil {
		t.Fatalf("Run(boundary): %v", err)
	}
	mode, size, envSet, envLen, envVal, fileVal = extract(string(res.Stdout))
	if mode != "600" || size != MaxStepParamsEnvBytes || len(fileVal) != MaxStepParamsEnvBytes {
		t.Fatalf("boundary file: mode=%q size=%d fileLen=%d", mode, size, len(fileVal))
	}
	if !envSet || envLen != MaxStepParamsEnvBytes || len(envVal) != MaxStepParamsEnvBytes {
		t.Fatalf("boundary env: envSet=%v envLen=%d len=%d, want %d", envSet, envLen, len(envVal), MaxStepParamsEnvBytes)
	}
	if envVal != fileVal {
		t.Fatalf("boundary STP_STEP_PARAMS != STP_PARAMS_FILE content")
	}

	// 3. > 64 KiB: omit STP_STEP_PARAMS (even when the parent env carried a stale
	// value with CleanEnv=false) while keeping the complete 0600 params file.
	oversized := paramsMapWithJSONLen(t, MaxStepParamsEnvBytes+1)
	res, err = r.Run(context.Background(), Spec{Command: script, Params: oversized})
	if err != nil {
		t.Fatalf("Run(oversized): %v", err)
	}
	mode, size, envSet, envLen, envVal, fileVal = extract(string(res.Stdout))
	if mode != "600" || size != MaxStepParamsEnvBytes+1 || len(fileVal) != MaxStepParamsEnvBytes+1 {
		t.Fatalf("oversized file: mode=%q size=%d fileLen=%d, want 0600 + %d bytes", mode, size, len(fileVal), MaxStepParamsEnvBytes+1)
	}
	if envSet {
		t.Fatalf("oversized STP_STEP_PARAMS must be deleted (parent residue not inherited), envLen=%d envVal prefix=%q", envLen, truncateForTest(envVal))
	}
	raw, _ := json.Marshal(oversized)
	if fileVal != string(raw) {
		t.Fatalf("oversized STP_PARAMS_FILE content mismatch: got len=%d want len=%d", len(fileVal), len(raw))
	}
}

func truncateForTest(s string) string {
	if len(s) > 80 {
		return s[:80] + "..."
	}
	return s
}

func TestRunnerTimeoutSIGTERMGracefulAndSIGKILLGrandchildCleanup(t *testing.T) {
	r := NewRunner()

	// 1. Stubborn process ignoring SIGTERM + grandchild inheriting stdout/stderr must be
	// killed via SIGKILL on process group without hanging past GracePeriod + WaitDelay.
	stubborn := filepath.Join(t.TempDir(), "stubborn.sh")
	stubbornBody := "#!/bin/sh\ntrap '' TERM\nsleep 10 &\nwait\n"
	if err := os.WriteFile(stubborn, []byte(stubbornBody), 0o755); err != nil {
		t.Fatalf("write stubborn script: %v", err)
	}

	t0 := time.Now()
	res, err := r.Run(context.Background(), Spec{
		Command:     stubborn,
		Timeout:     80 * time.Millisecond,
		GracePeriod: 60 * time.Millisecond,
	})
	elapsed := time.Since(t0)
	if !errors.Is(err, context.DeadlineExceeded) || !res.TimedOut || res.KilledByCancel {
		t.Fatalf("stubborn timeout = (%+v, %v), want DeadlineExceeded + TimedOut=true", res, err)
	}
	if elapsed > 2*time.Second {
		t.Fatalf("stubborn grandchild hung for %v", elapsed)
	}

	// 2. Parent context cancellation must classify as KilledByCancel=true and return context.Canceled.
	ctx, cancel := context.WithCancel(context.Background())
	go func() {
		time.Sleep(60 * time.Millisecond)
		cancel()
	}()
	res2, err2 := r.Run(ctx, Spec{
		Command:     "/bin/sleep",
		Args:        []string{"10"},
		GracePeriod: 40 * time.Millisecond,
	})
	if !errors.Is(err2, context.Canceled) || !res2.KilledByCancel || res2.TimedOut {
		t.Fatalf("parent cancel = (%+v, %v), want Canceled + KilledByCancel=true", res2, err2)
	}

	// 3. Process catching SIGTERM cleanly flushes final line within GracePeriod, yet
	// Run still reports DeadlineExceeded + TimedOut=true and never returns ExitCode 0.
	graceful := filepath.Join(t.TempDir(), "graceful.sh")
	gracefulBody := "#!/bin/sh\ntrap 'echo flushed_on_term; exit 0' TERM\nwhile true; do sleep 0.02; done\n"
	if err := os.WriteFile(graceful, []byte(gracefulBody), 0o755); err != nil {
		t.Fatalf("write graceful script: %v", err)
	}
	res3, err3 := r.Run(context.Background(), Spec{
		Command:     graceful,
		Timeout:     80 * time.Millisecond,
		GracePeriod: 500 * time.Millisecond,
	})
	if !errors.Is(err3, context.DeadlineExceeded) || !res3.TimedOut || res3.ExitCode == 0 {
		t.Fatalf("graceful term = (%+v, %v), want DeadlineExceeded + non-zero ExitCode", res3, err3)
	}
	if !strings.Contains(string(res3.Stdout), "flushed_on_term") {
		t.Fatalf("expected SIGTERM handler output before exit, got %q", string(res3.Stdout))
	}

	// 4. CleanEnv=true strips parent environment variables while keeping Spec.Env.
	t.Setenv("STP_SHOULD_NOT_LEAK", "secret_val")
	cleanScript := filepath.Join(t.TempDir(), "clean.sh")
	if err := os.WriteFile(cleanScript, []byte("#!/bin/sh\necho \"LEAK=$STP_SHOULD_NOT_LEAK KEEP=$STP_KEEP\"\n"), 0o755); err != nil {
		t.Fatalf("write clean script: %v", err)
	}
	res4, err4 := r.Run(context.Background(), Spec{
		Command:  cleanScript,
		CleanEnv: true,
		Env:      map[string]string{"STP_KEEP": "ok"},
	})
	if err4 != nil || strings.TrimSpace(string(res4.Stdout)) != "LEAK= KEEP=ok" {
		t.Fatalf("CleanEnv = (%q, %v), want 'LEAK= KEEP=ok'", string(res4.Stdout), err4)
	}
}

func TestRunnerNonZeroExitAndConcurrentOutputCap(t *testing.T) {
	noisy := filepath.Join(t.TempDir(), "noisy.sh")
	body := "#!/bin/sh\n" +
		"head -c 2048 /dev/zero | tr '\\0' 'A' &\n" +
		"head -c 2048 /dev/zero | tr '\\0' 'B' >&2 &\n" +
		"wait\n" +
		"exit 9\n"
	if err := os.WriteFile(noisy, []byte(body), 0o755); err != nil {
		t.Fatalf("write noisy script: %v", err)
	}

	r := NewRunner()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	res, err := r.Run(ctx, Spec{
		Command:        noisy,
		MaxOutputBytes: 512,
	})
	if err != nil {
		t.Fatalf("Run(noisy) err = %v, want nil on normal non-zero exit", err)
	}
	if res.ExitCode != 9 || !res.Truncated || len(res.Stdout)+len(res.Stderr) != 512 {
		t.Fatalf("noisy result unexpected: exit=%d trunc=%v total=%d", res.ExitCode, res.Truncated, len(res.Stdout)+len(res.Stderr))
	}
}

func TestRunLoopStage4CNonFatalAndFatalModes(t *testing.T) {
	failScript := filepath.Join(t.TempDir(), "fail.sh")
	if err := os.WriteFile(failScript, []byte("#!/bin/sh\necho tick\nexit 3\n"), 0o755); err != nil {
		t.Fatalf("write fail script: %v", err)
	}

	r := NewRunner()

	// 1. NonFatal=true (ADR-0073 4C isolation): loop survives non-zero exit codes until ctx cancels.
	ctx, cancel := context.WithCancel(context.Background())
	var ticks atomic.Int32
	err := r.RunLoop(ctx, Spec{Command: failScript, Timeout: 2 * time.Second}, LoopOptions{
		Interval:       20 * time.Millisecond,
		NonFatal:       true,
		RunImmediately: true,
		OnTick: func(tick int, res Result, _ error) {
			if res.ExitCode == 3 && ticks.Add(1) >= 3 {
				cancel()
			}
		},
	})
	if !errors.Is(err, context.Canceled) || ticks.Load() < 3 {
		t.Fatalf("NonFatal loop = (ticks=%d, err=%v), want >=3 ticks & Canceled", ticks.Load(), err)
	}

	// 2. NonFatal=false: stops immediately on first non-zero exit.
	ctx2, cancel2 := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel2()
	var fatalTicks atomic.Int32
	err2 := r.RunLoop(ctx2, Spec{Command: failScript, Timeout: 2 * time.Second}, LoopOptions{
		Interval:       20 * time.Millisecond,
		NonFatal:       false,
		RunImmediately: true,
		OnTick: func(_ int, _ Result, _ error) {
			fatalTicks.Add(1)
		},
	})
	if err2 == nil || fatalTicks.Load() != 1 {
		t.Fatalf("Fatal loop = (ticks=%d, err=%v), want 1 tick + non-nil error", fatalTicks.Load(), err2)
	}
}
