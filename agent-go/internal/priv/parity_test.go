//go:build linux

package priv

import (
	"bytes"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func TestParityWithPythonWrapperConstantsAndEd25519(t *testing.T) {
	pyWrapper := filepath.Join("..", "..", "..", "backend", "agent", "stp_agent_priv.py")
	if _, err := os.Stat(pyWrapper); err != nil {
		t.Skipf("python wrapper not present at %s: %v", pyWrapper, err)
	}
	pythonBin, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("python3 not found in PATH")
	}

	pub, privKey, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatalf("ed25519.GenerateKey: %v", err)
	}
	msg := []byte("eyJ0ZXN0IjoicGFyaXR5In0")
	sig := ed25519.Sign(privKey, msg)

	pyScript := `
import base64, importlib.util, json, sys
spec = importlib.util.spec_from_file_location("stp_priv", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
pub = base64.b64decode(sys.argv[2])
msg = base64.b64decode(sys.argv[3])
sig = base64.b64decode(sys.argv[4])
out = {
    "capabilities": sorted(mod._SUBCOMMAND_CONTRACT) + list(mod._EXTRA_CAPABILITIES),
    "apply_code_filters": mod.build_apply_code_filters(),
    "sudoers_lines": mod.build_sudoers_lines("android", "stability-test-agent"),
    "blocked_cidrs": list(mod.USBNET_BLOCKED_DEST_CIDRS),
    "kernel_log_argv_boot": mod.build_kernel_log_argv(boot=True, since_epoch=None, lines=100),
    "kernel_log_argv_since": mod.build_kernel_log_argv(boot=False, since_epoch=1700000000, lines=None),
    "usb_power_argv": mod.build_usb_power_argv("1-1.4", 3, "cycle", 12),
    "ed25519_verify_go_sig": mod.ed25519_verify(pub, msg, sig),
    "ed25519_verify_bad_sig": mod.ed25519_verify(pub, msg, bytes([sig[0] ^ 1]) + sig[1:]),
}
print(json.dumps(out))
`
	cmd := exec.Command(
		pythonBin, "-c", pyScript, pyWrapper,
		base64.StdEncoding.EncodeToString(pub),
		base64.StdEncoding.EncodeToString(msg),
		base64.StdEncoding.EncodeToString(sig),
	)
	outBytes, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("python parity script failed: %v\n%s", err, string(outBytes))
	}

	var py struct {
		Capabilities       []string `json:"capabilities"`
		ApplyCodeFilters   []string `json:"apply_code_filters"`
		SudoersLines       []string `json:"sudoers_lines"`
		BlockedCIDRs       []string `json:"blocked_cidrs"`
		KernelLogArgvBoot  []string `json:"kernel_log_argv_boot"`
		KernelLogArgvSince []string `json:"kernel_log_argv_since"`
		USBPowerArgv       []string `json:"usb_power_argv"`
		Ed25519VerifyGoSig bool     `json:"ed25519_verify_go_sig"`
		Ed25519VerifyBad   bool     `json:"ed25519_verify_bad_sig"`
	}
	if err := json.Unmarshal(outBytes, &py); err != nil {
		t.Fatalf("unmarshal python output: %v\n%s", err, string(outBytes))
	}

	if got := Capabilities(); !reflect.DeepEqual(got, py.Capabilities) {
		t.Errorf("Capabilities drift:\n got: %v\nwant: %v", got, py.Capabilities)
	}
	if got := BuildApplyCodeFilters(); !reflect.DeepEqual(got, py.ApplyCodeFilters) {
		t.Errorf("BuildApplyCodeFilters drift:\n got: %v\nwant: %v", got, py.ApplyCodeFilters)
	}
	if got := BuildSudoersLines("android", "stability-test-agent", DefaultWrapperPath); !reflect.DeepEqual(got, py.SudoersLines) {
		t.Errorf("BuildSudoersLines drift:\n got: %v\nwant: %v", got, py.SudoersLines)
	}
	if !reflect.DeepEqual(USBNetBlockedDestCIDRs, py.BlockedCIDRs) {
		t.Errorf("USBNetBlockedDestCIDRs drift:\n got: %v\nwant: %v", USBNetBlockedDestCIDRs, py.BlockedCIDRs)
	}
	lines100 := int64(100)
	if got := BuildKernelLogArgv(DefaultJournalctlBin, true, nil, &lines100); !reflect.DeepEqual(got, py.KernelLogArgvBoot) {
		t.Errorf("BuildKernelLogArgv(boot) drift:\n got: %v\nwant: %v", got, py.KernelLogArgvBoot)
	}
	since := int64(1700000000)
	if got := BuildKernelLogArgv(DefaultJournalctlBin, false, &since, nil); !reflect.DeepEqual(got, py.KernelLogArgvSince) {
		t.Errorf("BuildKernelLogArgv(since) drift:\n got: %v\nwant: %v", got, py.KernelLogArgvSince)
	}
	delay12 := int64(12)
	if got := BuildUSBPowerArgv(DefaultUhuhctlBin, "1-1.4", 3, "cycle", &delay12); !reflect.DeepEqual(got, py.USBPowerArgv) {
		t.Errorf("BuildUSBPowerArgv drift:\n got: %v\nwant: %v", got, py.USBPowerArgv)
	}
	if !py.Ed25519VerifyGoSig {
		t.Error("Python ed25519_verify failed to verify Go Ed25519 signature")
	}
	if py.Ed25519VerifyBad {
		t.Error("Python ed25519_verify unexpectedly accepted tampered Go Ed25519 signature")
	}

	// Verify Go usbnet-status missing-conf stderr satisfies the exact predicate
	// used by backend/services/host_capabilities.py & converge_host_capabilities.yml (#4392 / PR #4499).
	missingDir := t.TempDir()
	_ = os.Chmod(missingDir, 0o755)
	missingConf := filepath.Join(missingDir, "stp-usbnet.conf")
	rt := DefaultRuntime()
	rt.USBNetConfPath = missingConf
	rt.USBNetTrustedUID = uint32(os.Getuid())
	rt.USBNetTrustedGID = uint32(os.Getgid())
	rt.ConfTrustedUID = uint32(os.Getuid())
	rt.Geteuid = func() int { return 0 }
	privConf := filepath.Join(missingDir, "stp-agent-priv.conf")
	_ = os.WriteFile(privConf, []byte("INSTALL_DIR=/srv/stp\nAGENT_USER=android\nAGENT_GROUP=android\nSERVICE_NAME=stp-agent\n"), 0o644)
	rt.DefaultConfPath = privConf
	rt.Getenv = func(string) string { return "" }
	var outBuf, errBuf bytes.Buffer
	rt.Stdout = &outBuf
	rt.Stderr = &errBuf

	rc := Run(rt, []string{"usbnet-status"})
	if rc != 2 {
		t.Fatalf("missing usbnet conf expected exit 2, got %d", rc)
	}
	combined := outBuf.String() + " " + errBuf.String()
	wantPrefix := "cannot open usbnet config " + missingConf
	if !strings.Contains(combined, wantPrefix) ||
		(!strings.Contains(combined, "No such file or directory") && !strings.Contains(combined, "Errno 2")) {
		t.Fatalf("Go missing-conf output does not satisfy host_capabilities/ansible predicate: %q", combined)
	}
}
