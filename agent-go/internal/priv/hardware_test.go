//go:build linux

package priv

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestEnsureUdevRuleDialoutAndIdempotency(t *testing.T) {
	h := newTestHarness(t)
	h.rt.UdevRulePath = filepath.Join(h.root, "etc", "udev", "rules.d", "98-ttyacm-mtk.rules")

	// Caller in dialout -> 0660 + GROUP="dialout"
	h.envMap["SUDO_USER"] = "agentuser"
	rc, out, errOut := h.run("ensure-udev-rule")
	if rc != 0 || !strings.Contains(out, "changed=1") {
		t.Fatalf("ensure-udev-rule (dialout member) failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	body, _ := os.ReadFile(h.rt.UdevRulePath)
	if !strings.Contains(string(body), `GROUP="dialout", MODE="0660"`) {
		t.Fatalf("expected 0660+dialout rule, got %q", string(body))
	}

	// Second run is idempotent (changed=0), even with a leading comment.
	if err := os.WriteFile(h.rt.UdevRulePath, []byte("# rationale comment\n"+string(body)), 0o644); err != nil {
		t.Fatal(err)
	}
	rc, out, errOut = h.run("ensure-udev-rule")
	if rc != 0 || !strings.Contains(out, "changed=0") {
		t.Fatalf("expected idempotent changed=0, got rc=%d out=%q err=%q", rc, out, errOut)
	}

	// Caller NOT in dialout -> degrades to 0666 legacy rule (#2353).
	h.rt.LookupGroup = func(name string) (GroupRecord, error) {
		return GroupRecord{Name: name, GID: 9999, Members: []string{"someone_else"}}, nil
	}
	rc, out, errOut = h.run("ensure-udev-rule")
	if rc != 0 || !strings.Contains(out, "changed=1") {
		t.Fatalf("ensure-udev-rule (non-member) failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	body, _ = os.ReadFile(h.rt.UdevRulePath)
	if !strings.Contains(string(body), `MODE="0666"`) {
		t.Fatalf("expected 0666 fallback rule, got %q", string(body))
	}

	// udevadm control --reload failure must reject with exit 2.
	h.cmdHook = func(spec CmdSpec) CmdResult { return CmdResult{ExitCode: 1, Stderr: "reload error"} }
	rc, _, errOut = h.run("ensure-udev-rule")
	if rc != 2 || !strings.Contains(errOut, "udevadm control --reload failed") {
		t.Fatalf("expected reload error rejection, got rc=%d err=%q", rc, errOut)
	}
}

func TestUSBAuthorizedFakeSysfsBoundaries(t *testing.T) {
	h := newTestHarness(t)
	sysDevices := filepath.Join(h.root, "sys", "devices")
	usbBus := filepath.Join(h.root, "sys", "bus", "usb", "devices")
	h.rt.SysfsDevicesRoot = sysDevices
	h.rt.USBSysfsBase = usbBus

	mtkDev := filepath.Join(sysDevices, "pci0000:00", "usb1", "1-5.3.1")
	nonMtkDev := filepath.Join(sysDevices, "pci0000:00", "usb1", "1-2")
	outsideDev := filepath.Join(h.root, "outside", "1-9")
	for _, d := range []string{mtkDev, nonMtkDev, outsideDev, usbBus} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	_ = os.WriteFile(filepath.Join(mtkDev, "idVendor"), []byte("0e8d\n"), 0o644)
	_ = os.WriteFile(filepath.Join(mtkDev, "authorized"), []byte("1\n"), 0o644)
	_ = os.WriteFile(filepath.Join(nonMtkDev, "idVendor"), []byte("18d1\n"), 0o644)
	_ = os.WriteFile(filepath.Join(nonMtkDev, "authorized"), []byte("1\n"), 0o644)
	_ = os.WriteFile(filepath.Join(outsideDev, "idVendor"), []byte("0e8d\n"), 0o644)
	_ = os.WriteFile(filepath.Join(outsideDev, "authorized"), []byte("1\n"), 0o644)

	_ = os.Symlink(mtkDev, filepath.Join(usbBus, "1-5.3.1"))
	_ = os.Symlink(nonMtkDev, filepath.Join(usbBus, "1-2"))
	_ = os.Symlink(outsideDev, filepath.Join(usbBus, "1-9"))

	// Path traversal & trailing newline rejected before touching sysfs.
	for _, bad := range []string{"../../etc/passwd", "1-1\n", "usb1", ""} {
		rc, _, errOut := h.run("usb-authorized", "--port", bad, "--value", "0")
		if rc != 2 || !strings.Contains(errOut, "STP_AGENT_PRIV_ERROR") {
			t.Errorf("port %q: expected exit 2, got rc=%d err=%q", bad, rc, errOut)
		}
	}

	// Non-MTK device rejected.
	rc, _, errOut := h.run("usb-authorized", "--port", "1-2", "--value", "0")
	if rc != 2 || !strings.Contains(errOut, "not a MediaTek device") {
		t.Fatalf("expected non-MTK rejection, got rc=%d err=%q", rc, errOut)
	}

	// Symlink escaping /sys/devices rejected.
	rc, _, errOut = h.run("usb-authorized", "--port", "1-9", "--value", "0")
	if rc != 2 || !strings.Contains(errOut, "kernel sysfs USB device") {
		t.Fatalf("expected outside-/sys/devices rejection, got rc=%d err=%q", rc, errOut)
	}

	// Happy path writes "0\n".
	rc, out, errOut := h.run("usb-authorized", "--port", "1-5.3.1", "--value", "0")
	if rc != 0 || !strings.Contains(out, "STP_USB_AUTHORIZED_OK port=1-5.3.1 value=0") {
		t.Fatalf("usb-authorized happy path failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	got, _ := os.ReadFile(filepath.Join(mtkDev, "authorized"))
	if string(got) != "0\n" {
		t.Fatalf("authorized content = %q, want \"0\\n\"", string(got))
	}

	// Swapping authorized attribute to a symlink is blocked by O_NOFOLLOW.
	sentinel := filepath.Join(h.root, "sentinel")
	_ = os.WriteFile(sentinel, []byte("untouched"), 0o644)
	_ = os.Remove(filepath.Join(mtkDev, "authorized"))
	_ = os.Symlink(sentinel, filepath.Join(mtkDev, "authorized"))
	rc, _, errOut = h.run("usb-authorized", "--port", "1-5.3.1", "--value", "1")
	if rc != 2 || !strings.Contains(errOut, "cannot open authorized") {
		t.Fatalf("expected symlinked authorized rejection, got rc=%d err=%q", rc, errOut)
	}
	sBody, _ := os.ReadFile(sentinel)
	if string(sBody) != "untouched" {
		t.Fatalf("sentinel modified: %q", string(sBody))
	}
}

func TestReadKernelLogBoundariesAndRealSubprocessCap(t *testing.T) {
	h := newTestHarness(t)

	// Invalid ranges rejected with exit 2.
	for _, argv := range [][]string{
		{"read-kernel-log", "--since-epoch", "-5"},
		{"read-kernel-log", "--since-epoch", "1750000001"}, // 1s in future
		{"read-kernel-log", "--boot", "--lines", "0"},
		{"read-kernel-log", "--boot", "--lines", "5001"},
	} {
		rc, _, errOut := h.run(argv...)
		if rc != 2 || !strings.Contains(errOut, "STP_AGENT_PRIV_ERROR") {
			t.Errorf("argv %v: expected exit 2, got rc=%d err=%q", argv, rc, errOut)
		}
	}

	// Real subprocess happy path + clean env check.
	scriptOK := filepath.Join(h.root, "fake-journalctl-ok.sh")
	_ = os.WriteFile(scriptOK, []byte("#!/bin/sh\necho \"ARGV:$*\"\necho \"ENV:$SECRET_SHOULD_NOT_EXIST\"\n"), 0o755)
	h.rt.JournalctlBin = scriptOK
	h.rt.MaxKernelLogBytes = 1024
	h.rt.KernelLogTimeoutSeconds = 5

	rc, out, errOut := h.run("read-kernel-log", "--since-epoch", "1749999900", "--lines", "42")
	if rc != 0 || errOut != "" {
		t.Fatalf("read-kernel-log ok failed rc=%d err=%q", rc, errOut)
	}
	if !strings.Contains(out, "ARGV:-k --no-pager -o cat --since @1749999900 --lines=42") {
		t.Fatalf("unexpected journalctl argv: %q", out)
	}
	if !strings.Contains(out, "ENV:\n") {
		t.Fatalf("environment was not cleared: %q", out)
	}

	// Truncation (> maxBytes) returns exit 3, ZERO stdout, and STP_READ_KERNEL_LOG_TRUNCATED.
	scriptBig := filepath.Join(h.root, "fake-journalctl-big.sh")
	_ = os.WriteFile(scriptBig, []byte("#!/bin/sh\ndd if=/dev/zero bs=2048 count=1 2>/dev/null | tr '\\0' 'A'\n"), 0o755)
	h.rt.JournalctlBin = scriptBig
	rc, out, errOut = h.run("read-kernel-log", "--boot")
	if rc != 3 || out != "" || !strings.Contains(errOut, "STP_READ_KERNEL_LOG_TRUNCATED") {
		t.Fatalf("expected truncated exit 3 + empty stdout, got rc=%d out_len=%d err=%q", rc, len(out), errOut)
	}

	// Non-zero exit returns exit 3, ZERO stdout, and STP_READ_KERNEL_LOG_FAILED.
	scriptFail := filepath.Join(h.root, "fake-journalctl-fail.sh")
	_ = os.WriteFile(scriptFail, []byte("#!/bin/sh\necho partial\necho boom >&2\nexit 1\n"), 0o755)
	h.rt.JournalctlBin = scriptFail
	rc, out, errOut = h.run("read-kernel-log", "--boot")
	if rc != 3 || out != "" || !strings.Contains(errOut, "STP_READ_KERNEL_LOG_FAILED") {
		t.Fatalf("expected failed exit 3 + empty stdout, got rc=%d out=%q err=%q", rc, out, errOut)
	}

	// Timeout returns exit 3, ZERO stdout, and STP_READ_KERNEL_LOG_TIMEOUT.
	scriptSlow := filepath.Join(h.root, "fake-journalctl-slow.sh")
	_ = os.WriteFile(scriptSlow, []byte("#!/bin/sh\necho partial\nsleep 10\n"), 0o755)
	h.rt.JournalctlBin = scriptSlow
	h.rt.KernelLogTimeoutSeconds = 1
	rc, out, errOut = h.run("read-kernel-log", "--boot")
	if rc != 3 || out != "" || !strings.Contains(errOut, "STP_READ_KERNEL_LOG_TIMEOUT") {
		t.Fatalf("expected timeout exit 3 + empty stdout, got rc=%d out=%q err=%q", rc, out, errOut)
	}
}

func TestUSBPowerSlotsValidationExpectSlotAndExec(t *testing.T) {
	// Pure parser negative cases: extra keys, float/bool schema, duplicate serial/slot.
	badJSONs := []string{
		`not-json`,
		`{"schema":2,"slots":[]}`,
		`{"schema":true,"slots":[]}`,
		`{"schema":1.0,"slots":[]}`,
		`{"schema":1,"slots":[],"extra":1}`,
		`{"schema":1,"slots":[{"serial":"DEV-1","hub_location":"1-1","port":1,"x":2}]}`,
		`{"schema":1,"slots":[{"serial":"DEV-1","hub_location":"1-1","port":17}]}`,
		`{"schema":1,"slots":[{"serial":"DEV-1","hub_location":"1-1","port":true}]}`,
		`{"schema":1,"slots":[{"serial":"DEV-1","hub_location":"1-1","port":1},{"serial":"DEV-1","hub_location":"1-1","port":2}]}`,
		`{"schema":1,"slots":[{"serial":"DEV-1","hub_location":"1-1","port":1},{"serial":"DEV-2","hub_location":"1-1","port":1}]}`,
	}
	for _, body := range badJSONs {
		if _, err := ParseUSBPowerSlots([]byte(body)); err == nil {
			t.Errorf("ParseUSBPowerSlots(%s) unexpectedly succeeded", body)
		}
	}

	h := newTestHarness(t)
	slotsDir := filepath.Join(h.root, "etc-stp-agent")
	_ = os.MkdirAll(slotsDir, 0o755)
	slotsFile := filepath.Join(slotsDir, "usb-power-slots.json")
	_ = os.WriteFile(slotsFile, []byte(`{"schema":1,"slots":[{"serial":"DEV-1","hub_location":"1-1.4","port":3}]}`), 0o644)
	h.rt.USBPowerSlotsPath = slotsFile

	sysDevices := filepath.Join(h.root, "sys", "devices")
	usbBus := filepath.Join(h.root, "sys", "bus", "usb", "devices")
	hubDir := filepath.Join(sysDevices, "pci0000:00", "usb1", "1-1.4")
	_ = os.MkdirAll(hubDir, 0o755)
	_ = os.MkdirAll(usbBus, 0o755)
	_ = os.Symlink(hubDir, filepath.Join(usbBus, "1-1.4"))
	h.rt.SysfsDevicesRoot = sysDevices
	h.rt.USBSysfsBase = usbBus

	// --expect-slot mismatch must reject with exit 2 BEFORE invoking uhubctl.
	h.cmds = nil
	rc, _, errOut := h.run("usb-power", "--serial", "DEV-1", "--expect-slot", "1-1.4:4", "--action", "off")
	if rc != 2 || !strings.Contains(errOut, "STP_USB_POWER_SLOT_MISMATCH") || len(h.cmds) != 0 {
		t.Fatalf("expected slot mismatch before uhubctl, got rc=%d cmds=%d err=%q", rc, len(h.cmds), errOut)
	}

	// --delay with non-cycle rejected.
	rc, _, errOut = h.run("usb-power", "--serial", "DEV-1", "--expect-slot", "1-1.4:3", "--action", "off", "--delay", "5")
	if rc != 2 || !strings.Contains(errOut, "--delay is only valid with --action cycle") {
		t.Fatalf("expected delay-with-off rejection, got rc=%d err=%q", rc, errOut)
	}

	// Group-writable slots file rejected.
	_ = os.Chmod(slotsFile, 0o664)
	rc, _, errOut = h.run("usb-power", "--serial", "DEV-1", "--expect-slot", "1-1.4:3", "--action", "on")
	if rc != 2 || !strings.Contains(errOut, "group/other writable") {
		t.Fatalf("expected group-writable slots rejection, got rc=%d err=%q", rc, errOut)
	}
	_ = os.Chmod(slotsFile, 0o644)

	// Happy path invokes exact fixed argv with clean env.
	h.cmds = nil
	rc, out, errOut := h.run("usb-power", "--serial", "DEV-1", "--expect-slot", "1-1.4:3", "--action", "cycle", "--delay", "12")
	if rc != 0 || !strings.Contains(out, "STP_USB_POWER_OK serial=DEV-1 location=1-1.4 port=3 action=cycle") {
		t.Fatalf("usb-power happy path failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	wantArgv := h.rt.UhuhctlBin + " -l 1-1.4 -p 3 -a cycle -d 12"
	if len(h.cmds) != 1 || strings.Join(h.cmds[0].Argv, " ") != wantArgv {
		t.Fatalf("unexpected uhubctl argv: %+v", h.cmds)
	}

	// Timeout -> exit 3 + STP_USB_POWER_TIMEOUT; non-zero -> exit 3 + STP_USB_POWER_FAILED.
	h.cmdHook = func(CmdSpec) CmdResult { return CmdResult{ExitCode: 124, TimedOut: true} }
	rc, _, errOut = h.run("usb-power", "--serial", "DEV-1", "--expect-slot", "1-1.4:3", "--action", "on")
	if rc != 3 || !strings.Contains(errOut, "STP_USB_POWER_TIMEOUT") {
		t.Fatalf("expected timeout exit 3, got rc=%d err=%q", rc, errOut)
	}
	h.cmdHook = func(CmdSpec) CmdResult { return CmdResult{ExitCode: 1, Stderr: "hub error"} }
	rc, _, errOut = h.run("usb-power", "--serial", "DEV-1", "--expect-slot", "1-1.4:3", "--action", "on")
	if rc != 3 || !strings.Contains(errOut, "STP_USB_POWER_FAILED rc=1 hub error") {
		t.Fatalf("expected failed exit 3, got rc=%d err=%q", rc, errOut)
	}
}

func TestXHCIRebindLifecycleAndFailureMarkers(t *testing.T) {
	setupXHCI := func(t *testing.T, bdfs []string, enableVal string) (*testHarness, string, map[string]string) {
		t.Helper()
		h := newTestHarness(t)
		sysDevices := filepath.Join(h.root, "sys", "devices")
		driverDir := filepath.Join(h.root, "sys", "bus", "pci", "drivers", "xhci_hcd")
		_ = os.MkdirAll(sysDevices, 0o755)
		_ = os.MkdirAll(driverDir, 0o755)
		_ = os.WriteFile(filepath.Join(driverDir, "unbind"), []byte(""), 0o644)
		_ = os.WriteFile(filepath.Join(driverDir, "bind"), []byte(""), 0o644)

		pciDirs := make(map[string]string)
		for _, bdf := range bdfs {
			pDir := filepath.Join(sysDevices, "pci0000:00", bdf)
			_ = os.MkdirAll(pDir, 0o755)
			_ = os.WriteFile(filepath.Join(pDir, "enable"), []byte(enableVal+"\n"), 0o644)
			_ = os.Symlink(pDir, filepath.Join(driverDir, bdf))
			pciDirs[bdf] = pDir
		}
		h.rt.SysfsDevicesRoot = sysDevices
		h.rt.XHCISysfsBase = driverDir
		h.rt.XHCIRebindDelay = time.Millisecond
		h.rt.XHCIRebindTimeout = 2 * time.Second
		return h, driverDir, pciDirs
	}

	// 1) No PCI IDs -> exit 3 + STP_XHCI_REBIND_NO_PCI_IDS
	h, _, _ := setupXHCI(t, nil, "1")
	rc, _, errOut := h.run("xhci-rebind")
	if rc != 3 || !strings.Contains(errOut, XHCIMarkerNoPCIIDs) {
		t.Fatalf("expected NO_PCI_IDS, got rc=%d err=%q", rc, errOut)
	}

	// 2) Happy path -> exit 0 + STP_XHCI_REBIND_OK
	h, _, _ = setupXHCI(t, []string{"0000:00:14.0", "0000:03:00.0"}, "1")
	rc, out, errOut := h.run("xhci-rebind")
	if rc != 0 || !strings.Contains(out, "STP_XHCI_REBIND_OK count=2 bdfs=0000:00:14.0,0000:03:00.0") {
		t.Fatalf("expected OK, got rc=%d out=%q err=%q", rc, out, errOut)
	}

	// 3) enable==0 after bind -> exit 3 + STP_XHCI_REBIND_PROBE_FAILED
	h, _, _ = setupXHCI(t, []string{"0000:00:14.0"}, "0")
	rc, _, errOut = h.run("xhci-rebind")
	if rc != 3 || !strings.Contains(errOut, XHCIMarkerProbeFailed) || !strings.Contains(errOut, "enable_is_0") {
		t.Fatalf("expected PROBE_FAILED, got rc=%d err=%q", rc, errOut)
	}

	// 4) Partial failure (1st succeeds, 2nd fails unbind) -> exit 3 + STP_XHCI_REBIND_PARTIAL
	h, _, _ = setupXHCI(t, []string{"0000:00:14.0", "0000:03:00.0"}, "1")
	h.rt.WriteSysfsAttr = func(dirFD int, name, payload string) error {
		if payload == "0000:03:00.0" && name == "unbind" {
			return errors.New("EIO")
		}
		return writeSysfsAttrAt(dirFD, name, payload)
	}
	rc, _, errOut = h.run("xhci-rebind")
	if rc != 3 || !strings.Contains(errOut, XHCIMarkerPartial) {
		t.Fatalf("expected PARTIAL, got rc=%d err=%q", rc, errOut)
	}

	// 5) Blocking unbind exceeds timeout budget -> exit 3 + STP_XHCI_REBIND_TIMEOUT
	h, _, _ = setupXHCI(t, []string{"0000:00:14.0"}, "1")
	h.rt.XHCIRebindTimeout = 60 * time.Millisecond
	unblock := make(chan struct{})
	defer close(unblock)
	h.rt.WriteSysfsAttr = func(int, string, string) error {
		<-unblock
		return nil
	}
	rc, _, errOut = h.run("xhci-rebind")
	if rc != 3 || !strings.Contains(errOut, XHCIMarkerTimeout) {
		t.Fatalf("expected TIMEOUT, got rc=%d err=%q", rc, errOut)
	}

	// 6) Symlinked unbind attribute -> security boundary exit 2
	h, driverDir, _ := setupXHCI(t, []string{"0000:00:14.0"}, "1")
	_ = os.Remove(filepath.Join(driverDir, "unbind"))
	_ = os.Symlink(filepath.Join(h.root, "outside"), filepath.Join(driverDir, "unbind"))
	rc, _, errOut = h.run("xhci-rebind")
	if rc != 2 || !strings.Contains(errOut, "STP_AGENT_PRIV_ERROR") {
		t.Fatalf("expected symlinked unbind exit 2, got rc=%d err=%q", rc, errOut)
	}
}
