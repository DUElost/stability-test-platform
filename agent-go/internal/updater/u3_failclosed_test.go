package updater

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"testing"
	"time"
)

// TestReconcilePendingOnStartupCorruptStateFailsClosed proves a corrupt
// pending_release.json never silently behaves like "no pending release" and
// never triggers a blind binary overwrite without a verifiable previous_sha256.
func TestReconcilePendingOnStartupCorruptStateFailsClosed(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("unix-only state corruption test")
	}
	stateDir := filepath.Join(t.TempDir(), "updater")
	binDir := t.TempDir()
	binPath := filepath.Join(binDir, "stp-agent")
	candidate := []byte("candidate-v2-binary")
	if err := os.WriteFile(binPath, candidate, 0o755); err != nil {
		t.Fatalf("write candidate binary: %v", err)
	}
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		t.Fatalf("mkdir state dir: %v", err)
	}
	if err := os.WriteFile(filepath.Join(stateDir, "pending_release.json"), []byte("{corrupt"), 0o600); err != nil {
		t.Fatalf("write corrupt pending state: %v", err)
	}

	mgr, err := NewManager(Config{
		HostID:         "host-corrupt-state",
		CurrentVersion: "2.1.0",
		BinaryPath:     binPath,
		StateDir:       stateDir,
	}, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	res, err := mgr.ReconcilePendingOnStartup(context.Background(), time.Second, func(context.Context) error {
		return nil
	})
	if err == nil {
		t.Fatalf("corrupt pending_release.json silently treated as no pending release: res=%+v", res)
	}
	if !errors.Is(err, ErrPendingReleaseState) {
		t.Fatalf("corrupt pending_release.json error = %v, want ErrPendingReleaseState", err)
	}
	if res != nil {
		t.Fatalf("expected nil result for corrupt pending state, got %+v", res)
	}
	got, _ := os.ReadFile(binPath)
	if !bytes.Equal(got, candidate) {
		t.Fatalf("corrupt pending state caused blind binary overwrite")
	}
}

// TestSupervisorCorruptPendingReleaseFailsClosed proves RunSupervisor does not
// swallow a corrupt pending_release.json and spawn the candidate unverified.
func TestSupervisorCorruptPendingReleaseFailsClosed(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell stub supervisor test runs on Unix")
	}
	binDir := t.TempDir()
	stateDir := filepath.Join(t.TempDir(), "updater")
	binPath := filepath.Join(binDir, "stp-agent")
	markerFile := filepath.Join(binDir, "child_ran")

	script := fmt.Sprintf("#!/bin/sh\necho ran > %q\nexit 0\n", markerFile)
	if err := os.WriteFile(binPath, []byte(script), 0o755); err != nil {
		t.Fatalf("write child script: %v", err)
	}
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		t.Fatalf("mkdir state dir: %v", err)
	}
	if err := os.WriteFile(filepath.Join(stateDir, "pending_release.json"), []byte("{not-valid-json"), 0o600); err != nil {
		t.Fatalf("write corrupt pending state: %v", err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	err := RunSupervisor(ctx, SupervisorConfig{
		BinaryPath:         binPath,
		StateDir:           stateDir,
		HealthPollInterval: 20 * time.Millisecond,
		ShutdownGrace:      300 * time.Millisecond,
		Logf:               func(string, ...any) {},
	})
	if err == nil {
		t.Fatalf("RunSupervisor silently ignored corrupt pending_release.json instead of failing closed")
	}
	if !errors.Is(err, ErrPendingReleaseState) {
		t.Fatalf("RunSupervisor corrupt-state error = %v, want ErrPendingReleaseState", err)
	}
	if _, statErr := os.Stat(markerFile); !errors.Is(statErr, os.ErrNotExist) {
		t.Fatalf("RunSupervisor spawned the candidate binary despite corrupt pending state (stat err=%v)", statErr)
	}
}
