//go:build linux

package main

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestBinaryHelpAndMissingConfBehavior(t *testing.T) {
	bin := filepath.Join(t.TempDir(), "stp-agent-priv")
	build := exec.Command("go", "build", "-o", bin, ".")
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("go build failed: %v\n%s", err, string(out))
	}

	// --help exits 0
	cmd := exec.Command(bin, "--help")
	out, err := cmd.CombinedOutput()
	if err != nil || !strings.Contains(string(out), "usage: stp-agent-priv") {
		t.Fatalf("--help failed: err=%v out=%q", err, string(out))
	}

	// Unknown subcommand exits 2
	cmd = exec.Command(bin, "apply-resources")
	if err := cmd.Run(); err == nil {
		t.Fatal("expected retired subcommand to fail")
	} else if exitErr, ok := err.(*exec.ExitError); !ok || exitErr.ExitCode() != 2 {
		t.Fatalf("expected exit 2 for retired subcommand, got %v", err)
	}

	// selftest with nonexistent conf exits 1 with STP_AGENT_PRIV_SELFTEST_FAIL on stdout
	cmd = exec.Command(bin, "selftest")
	cmd.Env = append(os.Environ(), "STP_AGENT_PRIV_CONF="+filepath.Join(t.TempDir(), "missing.conf"))
	out, err = cmd.Output()
	if err == nil {
		t.Fatal("expected selftest with missing conf to fail")
	}
	if exitErr, ok := err.(*exec.ExitError); !ok || exitErr.ExitCode() != 1 {
		t.Fatalf("expected selftest exit 1, got %v", err)
	}
	if !strings.Contains(string(out), "STP_AGENT_PRIV_SELFTEST_FAIL:") {
		t.Fatalf("expected STP_AGENT_PRIV_SELFTEST_FAIL on stdout, got %q", string(out))
	}
}
