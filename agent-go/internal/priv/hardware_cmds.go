//go:build linux

package priv

import (
	"encoding/json"
	"errors"
	"fmt"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"golang.org/x/sys/unix"
)

func (rt *Runtime) userInDialout(username string, hasUser bool) bool {
	grpRec, err := rt.LookupGroup("dialout")
	if err != nil {
		return false
	}
	if !hasUser {
		return true
	}
	for _, member := range grpRec.Members {
		if member == username {
			return true
		}
	}
	uRec, err := rt.LookupUser(username)
	if err != nil {
		return false
	}
	return uRec.GID == grpRec.GID
}

func (rt *Runtime) udevRuleLine() string {
	u, ok := rt.invokingUser()
	if rt.userInDialout(u, ok) {
		return UdevRuleLine
	}
	return UdevRuleLineLegacy
}

func udevRulePresent(body string, line string) bool {
	if body == "" {
		return false
	}
	wanted := strings.TrimSpace(line)
	for _, seg := range splitEnvLines(body) {
		if strings.TrimSpace(seg) == wanted {
			return true
		}
	}
	return false
}

// cmdEnsureUdevRule writes the fixed MTK ttyACM udev rule and reloads udev
// (ADR-0037 D5 / #2133 / #2284 / #2353).
func cmdEnsureUdevRule(rt *Runtime, _ *parsedArgs, _ *Conf) (int, error) {
	if err := rt.requireRoot(); err != nil {
		return 0, err
	}
	if !isRegularOrResolvedFile(rt.UdevadmBin) {
		return 0, privFail("udevadm not found: %s", rt.UdevadmBin)
	}
	rulesDir := filepath.Dir(rt.UdevRulePath)
	name := filepath.Base(rt.UdevRulePath)
	line := rt.udevRuleLine()
	changed := 0

	dirFD, err := openDirectory(rulesDir, unix.AT_FDCWD, true)
	if err != nil {
		return 0, privFail("cannot open udev rules dir %s: %v", rulesDir, err)
	}
	writeErr := func() error {
		defer func() { _ = unix.Close(dirFD) }()
		var existing string
		if body, _, rErr := readRegularAt(dirFD, name, 4096, nil); rErr == nil {
			existing = string(body)
		}
		if !udevRulePresent(existing, line) {
			if wErr := atomicWriteAt(dirFD, name, []byte(line), 0o644, nil, nil, ".stp-priv-", false); wErr != nil {
				return privFail("cannot write udev rule %s: %v", rt.UdevRulePath, wErr)
			}
			changed = 1
		}
		return nil
	}()
	if writeErr != nil {
		return 0, writeErr
	}

	res := rt.RunCmd(CmdSpec{
		Argv:    []string{rt.UdevadmBin, "control", "--reload"},
		Env:     append([]string(nil), PrivilegedCmdEnv...),
		Timeout: UdevadmTimeoutSeconds * time.Second,
	})
	if res.ExecErr != nil {
		return 0, privFail("udevadm control --reload failed: %v", res.ExecErr)
	}
	if res.ExitCode != 0 {
		return 0, privFail("udevadm control --reload failed rc=%d: %s", res.ExitCode, truncatePrefix(res.Stderr, 300))
	}
	// Best-effort trigger, matching Python parity.
	_ = rt.RunCmd(CmdSpec{
		Argv:    []string{rt.UdevadmBin, "trigger"},
		Env:     append([]string(nil), PrivilegedCmdEnv...),
		Timeout: UdevadmTimeoutSeconds * time.Second,
	})

	fmt.Fprintf(rt.Stdout, "STP_ENSURE_UDEV_RULE_OK path=%s changed=%d\n", rt.UdevRulePath, changed)
	return 0, nil
}

// cmdUSBAuthorized toggles sysfs authorized for a verified MTK USB device
// (ADR-0037 D5 / #2133 / #2160).
func cmdUSBAuthorized(rt *Runtime, args *parsedArgs, _ *Conf) (int, error) {
	if err := rt.requireRoot(); err != nil {
		return 0, err
	}
	port, err := ValidateUSBPort(args.getString("port"))
	if err != nil {
		return 0, err
	}
	value := args.getString("value")
	if value != "0" && value != "1" {
		return 0, privFail("--value must be 0 or 1")
	}

	deviceDir := filepath.Join(rt.USBSysfsBase, port)
	resolved := realPath(deviceDir)
	if !IsKernelUSBDevicePath(rt.SysfsDevicesRoot, resolved, port) {
		return 0, privFail(
			"--port %s does not resolve to a kernel sysfs USB device (got %s)",
			port, resolved,
		)
	}
	dirFD, err := unix.Open(deviceDir, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_CLOEXEC, 0)
	if err != nil {
		return 0, privFail("cannot open USB device dir for %s: %v", port, err)
	}
	defer func() { _ = unix.Close(dirFD) }()

	vendor, err := readSysfsAttr(dirFD, "idVendor", 64)
	if err != nil {
		return 0, privFail("cannot read idVendor for %s: %v", port, err)
	}
	if strings.ToLower(strings.TrimSpace(vendor)) != MTKVendorID {
		return 0, privFail(
			"--port %s is not a MediaTek device (idVendor=%q)",
			port, truncatePrefix(vendor, 16),
		)
	}

	targetFD, err := unix.Openat(dirFD, "authorized", unix.O_WRONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		return 0, privFail("cannot open authorized for %s: %v", port, err)
	}
	defer func() { _ = unix.Close(targetFD) }()

	var targetSt unix.Stat_t
	if err := unix.Fstat(targetFD, &targetSt); err != nil || (targetSt.Mode&unix.S_IFMT) != unix.S_IFREG {
		return 0, privFail("authorized attribute for %s must be a regular file", port)
	}
	if err := writeAllFD(targetFD, []byte(value+"\n")); err != nil {
		return 0, privFail("cannot write authorized for %s: %v", port, err)
	}
	fmt.Fprintf(rt.Stdout, "STP_USB_AUTHORIZED_OK port=%s value=%s\n", port, value)
	return 0, nil
}

// BuildKernelLogArgv builds the fixed journalctl -k argv (ADR-0037 D7 / #2957).
func BuildKernelLogArgv(journalctlBin string, boot bool, sinceEpoch *int64, lines *int64) []string {
	if journalctlBin == "" {
		journalctlBin = DefaultJournalctlBin
	}
	argv := []string{journalctlBin, "-k", "--no-pager", "-o", "cat"}
	if boot {
		argv = append(argv, "--boot")
	} else if sinceEpoch != nil {
		argv = append(argv, "--since", "@"+strconv.FormatInt(*sinceEpoch, 10))
	}
	if lines != nil {
		argv = append(argv, "--lines="+strconv.FormatInt(*lines, 10))
	}
	return argv
}

// cmdReadKernelLog reads kernel logs via fixed journalctl argv with clean env,
// hard 30s timeout, and hard 8 MiB stdout ceiling (ADR-0037 D7 / #2957).
func cmdReadKernelLog(rt *Runtime, args *parsedArgs, _ *Conf) (int, error) {
	if err := rt.requireRoot(); err != nil {
		return 0, err
	}
	var sinceEpoch *int64
	if rawSince := args.getOptionalInt("since-epoch"); rawSince != nil {
		validated, err := ValidateSinceEpoch(*rawSince, rt.Now().Unix())
		if err != nil {
			return 0, err
		}
		sinceEpoch = &validated
	}
	lines, err := ValidateKernelLogLines(args.getOptionalInt("lines"))
	if err != nil {
		return 0, err
	}
	argv := BuildKernelLogArgv(rt.JournalctlBin, args.getBool("boot"), sinceEpoch, lines)
	timeout := time.Duration(rt.KernelLogTimeoutSeconds) * time.Second
	res := rt.RunKernelLog(argv, timeout, rt.MaxKernelLogBytes)

	switch res.Status {
	case "truncated":
		fmt.Fprintf(rt.Stderr, "STP_READ_KERNEL_LOG_TRUNCATED limit_bytes=%d\n", rt.MaxKernelLogBytes)
		return 3, nil
	case "timeout":
		fmt.Fprintf(rt.Stderr, "STP_READ_KERNEL_LOG_TIMEOUT seconds=%d\n", rt.KernelLogTimeoutSeconds)
		return 3, nil
	case "ok":
		_, _ = rt.Stdout.Write(res.Output)
		return 0, nil
	default:
		fmt.Fprintf(rt.Stderr, "STP_READ_KERNEL_LOG_FAILED %s\n", res.Detail)
		return 3, nil
	}
}

// USBPowerSlot identifies a hub location and port mapped to a device serial.
type USBPowerSlot struct {
	Location string
	Port     int
}

// ParseUSBPowerSlots strictly parses the schema=1 usb-power-slots.json file,
// rejecting any duplicate serial, duplicate (hub_location, port), extra keys,
// or invalid types/ranges (ADR-0063 D1 / ADR-0037 D8).
func ParseUSBPowerSlots(body []byte) (map[string]USBPowerSlot, error) {
	raw, err := decodeJSONStrict(body)
	if err != nil {
		return nil, privFail("usb power slots file is not valid JSON: %v", err)
	}
	doc, ok := raw.(map[string]any)
	if !ok || !exactKeysMatch(doc, "schema", "slots") {
		return nil, privFail("usb power slots file must be an object with exactly schema=1 and slots")
	}
	schemaVer, isInt := strictJSONInt(doc["schema"])
	if !isInt || schemaVer != 1 {
		return nil, privFail("usb power slots file must be an object with exactly schema=1 and slots")
	}
	slotsRaw, ok := doc["slots"].([]any)
	if !ok {
		return nil, privFail("usb power slots file must have a slots list")
	}

	mapping := make(map[string]USBPowerSlot, len(slotsRaw))
	seenSlots := make(map[USBPowerSlot]bool, len(slotsRaw))
	for idx, item := range slotsRaw {
		entry, ok := item.(map[string]any)
		if !ok || !exactKeysMatch(entry, "serial", "hub_location", "port") {
			return nil, privFail("slot #%d must have exactly serial/hub_location/port", idx)
		}
		serial, okS := entry["serial"].(string)
		location, okL := entry["hub_location"].(string)
		portInt, okP := strictJSONInt(entry["port"])
		if !okS || !reUSBPowerSer.MatchString(serial) {
			return nil, privFail("slot #%d has an invalid serial", idx)
		}
		if !okL || !reUSBPort.MatchString(location) {
			return nil, privFail("slot #%d has an invalid hub_location", idx)
		}
		if !okP || portInt < 1 || portInt > USBPowerMaxPort {
			return nil, privFail("slot #%d port must be an integer within 1..%d", idx, USBPowerMaxPort)
		}
		if _, dup := mapping[serial]; dup {
			return nil, privFail("serial %s appears more than once in usb power slots file", serial)
		}
		slot := USBPowerSlot{Location: location, Port: int(portInt)}
		if seenSlots[slot] {
			return nil, privFail("slot %s port %d appears more than once in usb power slots file", location, slot.Port)
		}
		mapping[serial] = slot
		seenSlots[slot] = true
	}
	return mapping, nil
}

func (rt *Runtime) requireTrustedFile(st unix.Stat_t, trustedUID uint32, what string) error {
	if (st.Mode & unix.S_IFMT) != unix.S_IFREG {
		return privFail("%s must be a regular file", what)
	}
	if st.Uid != trustedUID {
		return privFail("%s must be owned by uid %d", what, trustedUID)
	}
	if (st.Mode & 0o022) != 0 {
		return privFail("%s must not be group/other writable", what)
	}
	return nil
}

func (rt *Runtime) loadUSBPowerSlots() (map[string]USBPowerSlot, error) {
	dir := filepath.Dir(rt.USBPowerSlotsPath)
	var dirMeta unix.Stat_t
	if err := unix.Lstat(dir, &dirMeta); err != nil {
		return nil, privFail("cannot stat usb power slots dir %s: %v", dir, err)
	}
	if (dirMeta.Mode & unix.S_IFMT) != unix.S_IFDIR {
		return nil, privFail("usb power slots dir must be a real directory")
	}
	if dirMeta.Uid != rt.USBPowerTrustedUID || (dirMeta.Mode&0o022) != 0 {
		return nil, privFail("usb power slots dir must be owned by uid %d and not group/other writable", rt.USBPowerTrustedUID)
	}
	fd, err := unix.Open(rt.USBPowerSlotsPath, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		return nil, privFail("cannot open usb power slots file %s: %v", rt.USBPowerSlotsPath, err)
	}
	defer func() { _ = unix.Close(fd) }()

	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		return nil, privFail("cannot fstat usb power slots file: %v", err)
	}
	if err := rt.requireTrustedFile(st, rt.USBPowerTrustedUID, "usb power slots file"); err != nil {
		return nil, err
	}
	if st.Size > MaxUSBPowerSlotsBytes {
		return nil, privFail("usb power slots file too large")
	}
	body, err := readBoundedFD(fd, MaxUSBPowerSlotsBytes)
	if err != nil {
		return nil, privFail("usb power slots file too large")
	}
	return ParseUSBPowerSlots(body)
}

// BuildUSBPowerArgv constructs the fixed uhubctl argv (ADR-0037 D8 / #3892).
func BuildUSBPowerArgv(uhubctlBin, location string, port int, action string, delay *int64) []string {
	if uhubctlBin == "" {
		uhubctlBin = DefaultUhuhctlBin
	}
	argv := []string{uhubctlBin, "-l", location, "-p", strconv.Itoa(port), "-a", action}
	if delay != nil {
		argv = append(argv, "-d", strconv.FormatInt(*delay, 10))
	}
	return argv
}

// cmdUSBPower switches power on a registered USB hub slot looked up strictly
// from the root-owned slot table (ADR-0037 D8 / #3892).
func cmdUSBPower(rt *Runtime, args *parsedArgs, _ *Conf) (int, error) {
	if err := rt.requireRoot(); err != nil {
		return 0, err
	}
	serial, err := ValidateUSBPowerSerial(args.getString("serial"))
	if err != nil {
		return 0, err
	}
	expLoc, expPort, err := ValidateUSBPowerExpectSlot(args.getString("expect-slot"))
	if err != nil {
		return 0, err
	}
	action, delay, err := ValidateUSBPowerRequest(args.getString("action"), args.getOptionalInt("delay"))
	if err != nil {
		return 0, err
	}

	slots, err := rt.loadUSBPowerSlots()
	if err != nil {
		return 0, err
	}
	slot, exists := slots[serial]
	if !exists {
		return 0, privFail("serial %s has no slot in %s", serial, rt.USBPowerSlotsPath)
	}
	if slot.Location != expLoc || slot.Port != expPort {
		return 0, privFail(
			"STP_USB_POWER_SLOT_MISMATCH serial=%s expected=%s:%d mapped=%s:%d",
			serial, expLoc, expPort, slot.Location, slot.Port,
		)
	}

	resolved := realPath(filepath.Join(rt.USBSysfsBase, slot.Location))
	if !IsKernelUSBDevicePath(rt.SysfsDevicesRoot, resolved, slot.Location) || !isDir(resolved) {
		return 0, privFail(
			"hub_location %s does not resolve to a kernel sysfs USB device (got %s)",
			slot.Location, resolved,
		)
	}

	var binMeta unix.Stat_t
	if err := unix.Lstat(rt.UhuhctlBin, &binMeta); err != nil {
		return 0, privFail("cannot stat %s: %v", rt.UhuhctlBin, err)
	}
	if err := rt.requireTrustedFile(binMeta, rt.USBPowerTrustedUID, rt.UhuhctlBin); err != nil {
		return 0, err
	}

	argv := BuildUSBPowerArgv(rt.UhuhctlBin, slot.Location, slot.Port, action, delay)
	res := rt.RunCmd(CmdSpec{
		Argv:    argv,
		Env:     append([]string(nil), USBPowerEnv...),
		Timeout: time.Duration(rt.USBPowerTimeoutSeconds) * time.Second,
	})
	if res.TimedOut {
		fmt.Fprintf(rt.Stderr, "STP_USB_POWER_TIMEOUT seconds=%d\n", rt.USBPowerTimeoutSeconds)
		return 3, nil
	}
	if res.ExecErr != nil {
		fmt.Fprintf(rt.Stderr, "STP_USB_POWER_FAILED cannot exec %s: %v\n", rt.UhuhctlBin, res.ExecErr)
		return 3, nil
	}
	if res.ExitCode != 0 {
		fmt.Fprintf(rt.Stderr, "STP_USB_POWER_FAILED rc=%d %s\n", res.ExitCode, truncateTail(res.Stderr, 400))
		return 3, nil
	}
	fmt.Fprintf(
		rt.Stdout,
		"STP_USB_POWER_OK serial=%s location=%s port=%d action=%s\n",
		serial, slot.Location, slot.Port, action,
	)
	return 0, nil
}

type xhciTarget struct {
	bdf        string
	realPCIDir string
}

type xhciResult struct {
	BDF    string `json:"bdf"`
	Status string `json:"status"`
	Detail string `json:"detail"`
}

var errXHCITimeout = errors.New("xhci-rebind timeout budget exhausted")

func enumerateXHCIBDFs(rt *Runtime, driverFD int) ([]xhciTarget, error) {
	names, err := listDirNamesAt(driverFD)
	if err != nil {
		return nil, privFail("cannot list xhci driver dir: %v", err)
	}
	var targets []xhciTarget
	for _, name := range names {
		if !rePCIBDF.MatchString(name) {
			continue
		}
		var st unix.Stat_t
		if err := unix.Fstatat(driverFD, name, &st, unix.AT_SYMLINK_NOFOLLOW); err != nil {
			return nil, privFail("cannot lstat xhci entry %s: %v", name, err)
		}
		if (st.Mode & unix.S_IFMT) != unix.S_IFLNK {
			return nil, privFail("xhci BDF entry %s must be a kernel symlink", name)
		}
		resolved := realPath(filepath.Join(rt.XHCISysfsBase, name))
		if !IsKernelPCIDevicePath(rt.SysfsDevicesRoot, resolved, name) {
			return nil, privFail("xhci BDF %s does not resolve under %s (got %s)", name, rt.SysfsDevicesRoot, resolved)
		}
		targets = append(targets, xhciTarget{bdf: name, realPCIDir: resolved})
	}
	return targets, nil
}

func verifyXHCIRebound(driverFD int, bdf, realPCIDir string) (bool, string) {
	var st unix.Stat_t
	if err := unix.Fstatat(driverFD, bdf, &st, unix.AT_SYMLINK_NOFOLLOW); err != nil {
		return false, fmt.Sprintf("driver_link_missing:%v", err)
	}
	if (st.Mode & unix.S_IFMT) != unix.S_IFLNK {
		return false, "driver_entry_not_symlink"
	}
	pciFD, err := openDirectory(realPCIDir, unix.AT_FDCWD, false)
	if err != nil {
		return false, fmt.Sprintf("pci_dir_open_failed:%v", err)
	}
	defer func() { _ = unix.Close(pciFD) }()

	enableText, err := readSysfsAttr(pciFD, "enable", 32)
	if err != nil {
		return false, fmt.Sprintf("enable_read_failed:%v", err)
	}
	if strings.TrimSpace(enableText) == "0" {
		return false, "enable_is_0"
	}
	return true, "ok"
}

func writeXHCIAttrWithBudget(rt *Runtime, driverFD int, attr, bdf string, remaining time.Duration) error {
	if remaining <= 0 {
		return errXHCITimeout
	}
	dupFD, err := unix.FcntlInt(uintptr(driverFD), unix.F_DUPFD_CLOEXEC, 0)
	if err != nil {
		return err
	}
	errCh := make(chan error, 1)
	go func() {
		defer func() { _ = unix.Close(dupFD) }()
		errCh <- rt.WriteSysfsAttr(dupFD, attr, bdf)
	}()

	timer := time.NewTimer(remaining)
	defer timer.Stop()
	select {
	case wErr := <-errCh:
		return wErr
	case <-timer.C:
		return errXHCITimeout
	}
}

// cmdXHCIRebind performs zero-argument xhci_hcd unbind -> delay -> bind with
// total timeout budget and post-bind probe verification (ADR-0037 D9 / #2972).
func cmdXHCIRebind(rt *Runtime, _ *parsedArgs, _ *Conf) (int, error) {
	if err := rt.requireRoot(); err != nil {
		return 0, err
	}
	driverFD, err := openDirectory(rt.XHCISysfsBase, unix.AT_FDCWD, false)
	if err != nil {
		return 0, privFail("cannot open xhci driver dir %s: %v", rt.XHCISysfsBase, err)
	}
	defer func() { _ = unix.Close(driverFD) }()

	for _, attr := range []string{"unbind", "bind"} {
		var st unix.Stat_t
		if err := unix.Fstatat(driverFD, attr, &st, unix.AT_SYMLINK_NOFOLLOW); err != nil {
			return 0, privFail("missing xhci driver attribute %s: %v", attr, err)
		}
		if (st.Mode & unix.S_IFMT) != unix.S_IFREG {
			return 0, privFail("xhci driver attribute %s must be a regular file", attr)
		}
	}

	targets, err := enumerateXHCIBDFs(rt, driverFD)
	if err != nil {
		return 0, err
	}
	if len(targets) == 0 {
		fmt.Fprintf(rt.Stderr, "%s summary=[]\n", XHCIMarkerNoPCIIDs)
		return 3, nil
	}

	deadline := rt.Now().Add(rt.XHCIRebindTimeout)
	results := make([]xhciResult, 0, len(targets))
	timedOut := false

	appendRemainingTimeout := func(startIdx int, detail string) {
		for _, rem := range targets[startIdx:] {
			results = append(results, xhciResult{BDF: rem.bdf, Status: "timeout", Detail: detail})
		}
	}

	for idx, target := range targets {
		remaining := deadline.Sub(rt.Now())
		if remaining <= 0 {
			timedOut = true
			appendRemainingTimeout(idx, "budget_exhausted")
			break
		}

		if wErr := writeXHCIAttrWithBudget(rt, driverFD, "unbind", target.bdf, remaining); wErr != nil {
			var pErr *PrivError
			if errors.As(wErr, &pErr) {
				return 0, pErr
			}
			if errors.Is(wErr, errXHCITimeout) {
				timedOut = true
				results = append(results, xhciResult{BDF: target.bdf, Status: "timeout", Detail: wErr.Error()})
				appendRemainingTimeout(idx+1, wErr.Error())
				break
			}
			results = append(results, xhciResult{BDF: target.bdf, Status: "write_failed", Detail: fmt.Sprintf("unbind:%v", wErr)})
			continue
		}

		remaining = deadline.Sub(rt.Now())
		if remaining <= 0 {
			timedOut = true
			results = append(results, xhciResult{BDF: target.bdf, Status: "timeout", Detail: "after_unbind"})
			appendRemainingTimeout(idx+1, "budget_exhausted")
			break
		}
		if rt.XHCIRebindDelay > 0 {
			sleepDur := rt.XHCIRebindDelay
			if sleepDur > remaining {
				sleepDur = remaining
			}
			rt.Sleep(sleepDur)
			if !rt.Now().Before(deadline) {
				timedOut = true
				results = append(results, xhciResult{BDF: target.bdf, Status: "timeout", Detail: "during_delay"})
				appendRemainingTimeout(idx+1, "budget_exhausted")
				break
			}
		}

		remaining = deadline.Sub(rt.Now())
		if wErr := writeXHCIAttrWithBudget(rt, driverFD, "bind", target.bdf, remaining); wErr != nil {
			var pErr *PrivError
			if errors.As(wErr, &pErr) {
				return 0, pErr
			}
			if errors.Is(wErr, errXHCITimeout) {
				timedOut = true
				results = append(results, xhciResult{BDF: target.bdf, Status: "timeout", Detail: wErr.Error()})
				appendRemainingTimeout(idx+1, wErr.Error())
				break
			}
			okAfter, detailAfter := verifyXHCIRebound(driverFD, target.bdf, target.realPCIDir)
			if !okAfter && (detailAfter == "enable_is_0" || strings.Contains(detailAfter, "driver_link_missing")) {
				results = append(results, xhciResult{
					BDF:    target.bdf,
					Status: "probe_failed",
					Detail: fmt.Sprintf("bind:%v;%s", wErr, detailAfter),
				})
			} else {
				results = append(results, xhciResult{
					BDF:    target.bdf,
					Status: "write_failed",
					Detail: fmt.Sprintf("bind:%v", wErr),
				})
			}
			continue
		}

		okAfter, detailAfter := verifyXHCIRebound(driverFD, target.bdf, target.realPCIDir)
		if !okAfter {
			results = append(results, xhciResult{BDF: target.bdf, Status: "probe_failed", Detail: detailAfter})
		} else {
			results = append(results, xhciResult{BDF: target.bdf, Status: "ok", Detail: "ok"})
		}
	}

	allOK := len(results) > 0
	hasTimeout := timedOut
	hasProbeFailed := false
	hasOK := false
	for _, r := range results {
		switch r.Status {
		case "ok":
			hasOK = true
		case "timeout":
			allOK = false
			hasTimeout = true
		case "probe_failed":
			allOK = false
			hasProbeFailed = true
		default:
			allOK = false
		}
	}
	if allOK {
		bdfs := make([]string, 0, len(results))
		for _, r := range results {
			bdfs = append(bdfs, r.BDF)
		}
		fmt.Fprintf(rt.Stdout, "STP_XHCI_REBIND_OK count=%d bdfs=%s\n", len(results), strings.Join(bdfs, ","))
		return 0, nil
	}

	marker := XHCIMarkerWriteFailed
	switch {
	case hasTimeout:
		marker = XHCIMarkerTimeout
	case hasProbeFailed:
		marker = XHCIMarkerProbeFailed
	case hasOK:
		marker = XHCIMarkerPartial
	}
	summaryJSON, _ := json.Marshal(results)
	fmt.Fprintf(rt.Stderr, "%s summary=%s\n", marker, string(summaryJSON))
	return 3, nil
}
