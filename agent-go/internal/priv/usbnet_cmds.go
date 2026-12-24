//go:build linux

package priv

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"

	"golang.org/x/sys/unix"
)

func (rt *Runtime) hostDefaultRouteIfaces() map[string]bool {
	out := make(map[string]bool)
	data, err := os.ReadFile(rt.ProcNetRoute)
	if err != nil {
		return out
	}
	lines := splitEnvLines(string(data))
	for i := 1; i < len(lines); i++ {
		parts := strings.Fields(lines[i])
		if len(parts) < 4 {
			continue
		}
		iface, dest, flagsHex := parts[0], parts[1], parts[3]
		if dest == "00000000" {
			flags, err := strconv.ParseUint(flagsHex, 16, 64)
			if err == nil && (flags&0x1) != 0 {
				out[iface] = true
			}
		}
	}
	return out
}

func (rt *Runtime) validateUSBNetIfaceName(iface string) (string, error) {
	if !reUSBNetIface.MatchString(iface) {
		return "", privFail("--iface must match ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,14}$, got %q", iface)
	}
	if iface == "lo" || iface == "docker0" || strings.HasPrefix(iface, "br-") {
		return "", privFail("--iface %q is a forbidden system/bridge interface", iface)
	}
	if rt.hostDefaultRouteIfaces()[iface] {
		return "", privFail("--iface %q is a host default-route uplink interface", iface)
	}
	return iface, nil
}

func readNetMaster(netReal string) (string, error) {
	masterPath := filepath.Join(netReal, "master")
	var st unix.Stat_t
	if err := unix.Lstat(masterPath, &st); err != nil {
		if errors.Is(err, unix.ENOENT) {
			return "", nil
		}
		return "", privFail("cannot lstat master for %s: %v", netReal, err)
	}
	if (st.Mode & unix.S_IFMT) != unix.S_IFLNK {
		return "", privFail("unexpected non-symlink master entry under %s", netReal)
	}
	return filepath.Base(realPath(masterPath)), nil
}

func readBrportIsolated(netReal string) (string, error) {
	netFD, err := openDirectory(netReal, unix.AT_FDCWD, false)
	if err != nil {
		return "", err
	}
	defer func() { _ = unix.Close(netFD) }()

	brportFD, err := unix.Openat(netFD, "brport", unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		return "", err
	}
	defer func() { _ = unix.Close(brportFD) }()

	val, err := readSysfsAttr(brportFD, "isolated", 16)
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(val), nil
}

func readNetIfindex(netReal string) (int64, error) {
	netFD, err := openDirectory(netReal, unix.AT_FDCWD, false)
	if err != nil {
		return 0, err
	}
	defer func() { _ = unix.Close(netFD) }()

	text, err := readSysfsAttr(netFD, "ifindex", 32)
	if err != nil {
		return 0, err
	}
	trimmed := strings.TrimSpace(text)
	if !reDigitsOnly.MatchString(trimmed) {
		return 0, privFail("invalid sysfs ifindex: %q", trimmed)
	}
	v, err := strconv.ParseInt(trimmed, 10, 64)
	if err != nil || v < 1 {
		return 0, privFail("invalid sysfs ifindex: %q", trimmed)
	}
	return v, nil
}

type liveUSBNetIface struct {
	Iface       string
	NetReal     string
	USBIntfReal string
	USBDevReal  string
	USBDevpath  string
	Driver      string
	IfIndex     int64
	MAC         string
	Serial      string
	IDVendor    string
	Master      string
}

func (rt *Runtime) inspectUSBNetIface(iface string, requireDriver bool) (*liveUSBNetIface, error) {
	if _, err := rt.validateUSBNetIfaceName(iface); err != nil {
		return nil, err
	}
	devicesRoot := strings.TrimRight(realPath(rt.SysfsDevicesRoot), "/")
	devicesPrefix := devicesRoot + "/"
	virtualRoot := filepath.Join(devicesRoot, "virtual")

	// (1) /sys/class/net/<iface> -> /sys/devices/.../net/<iface> (excluding /sys/devices/virtual/)
	netLink := filepath.Join(rt.NetSysfsBase, iface)
	if !lexists(netLink) {
		return nil, privFail("network interface not found in sysfs: %s", iface)
	}
	netReal := realPath(netLink)
	if !strings.HasPrefix(netReal, devicesPrefix) || IsWithin(netReal, virtualRoot) {
		return nil, privFail("interface %s does not resolve to a non-virtual /sys/devices path (got %s)", iface, netReal)
	}
	if filepath.Base(netReal) != iface || filepath.Base(filepath.Dir(netReal)) != "net" {
		return nil, privFail("interface %s sysfs path must end with /net/%s (got %s)", iface, iface, netReal)
	}
	if lexists(filepath.Join(netReal, "bridge")) {
		return nil, privFail("interface %s is a bridge interface and cannot be attached", iface)
	}

	// (2) <netReal>/device -> /sys/devices/.../usbN/.../<bus>-<port>/<bus>-<port>:<cfg>.<intf>
	devLink := filepath.Join(netReal, "device")
	if !lexists(devLink) {
		return nil, privFail("interface %s has no sysfs device link", iface)
	}
	usbIntfReal := realPath(devLink)
	if !strings.HasPrefix(usbIntfReal, devicesPrefix) || IsWithin(usbIntfReal, virtualRoot) {
		return nil, privFail("interface %s device does not resolve under /sys/devices (got %s)", iface, usbIntfReal)
	}
	m := reUSBNetIntf.FindStringSubmatch(filepath.Base(usbIntfReal))
	if m == nil {
		return nil, privFail("interface %s device is not a USB interface directory (got %s)", iface, usbIntfReal)
	}
	intfPort := m[1]
	usbDevReal := filepath.Dir(usbIntfReal)
	usbDevpath := filepath.Base(usbDevReal)
	if !reUSBPort.MatchString(usbDevpath) || usbDevpath != intfPort {
		return nil, privFail("interface %s USB parent dir %s mismatches interface port %s", iface, usbDevpath, intfPort)
	}
	if !IsKernelUSBDevicePath(rt.SysfsDevicesRoot, usbDevReal, usbDevpath) {
		return nil, privFail("interface %s USB device path invalid: %s", iface, usbDevReal)
	}
	relParts := strings.Split(strings.TrimPrefix(usbDevReal, devicesPrefix), "/")
	underUSBBus := false
	for _, part := range relParts {
		if reUSBNetBusPart.MatchString(part) {
			underUSBBus = true
			break
		}
	}
	if !underUSBBus {
		return nil, privFail("interface %s is not under a USB bus path: %s", iface, usbDevReal)
	}

	// (3) <usbIntfReal>/driver -> /sys/bus/usb/drivers/{rndis_host,cdc_ncm}
	driverName := ""
	driverLink := filepath.Join(usbIntfReal, "driver")
	if requireDriver || lexists(driverLink) {
		if !lexists(driverLink) {
			return nil, privFail("interface %s USB interface has no bound driver", iface)
		}
		driverReal := realPath(driverLink)
		driversRoot := strings.TrimRight(realPath(rt.USBDriversSysfs), "/")
		driverName = filepath.Base(driverReal)
		if filepath.Dir(driverReal) != driversRoot || !USBNetAllowedDrivers[driverName] {
			return nil, privFail("interface %s driver must be in [cdc_ncm, rndis_host] under %s (got %s)", iface, driversRoot, driverReal)
		}
	}

	// Leaf attributes opened via O_NOFOLLOW + S_ISREG.
	netFD, err := openDirectory(netReal, unix.AT_FDCWD, false)
	if err != nil {
		return nil, privFail("cannot open sysfs net dir %s: %v", netReal, err)
	}
	ifindexRaw, errIf := readSysfsAttr(netFD, "ifindex", 32)
	macRaw, errMAC := readSysfsAttr(netFD, "address", 64)
	_ = unix.Close(netFD)
	if errIf != nil {
		return nil, privFail("cannot read ifindex for %s: %v", iface, errIf)
	}
	if errMAC != nil {
		return nil, privFail("cannot read address for %s: %v", iface, errMAC)
	}
	ifindexText := strings.TrimSpace(ifindexRaw)
	if !reDigitsOnly.MatchString(ifindexText) {
		return nil, privFail("interface %s has invalid ifindex %q", iface, ifindexText)
	}
	ifindexVal, err := strconv.ParseInt(ifindexText, 10, 64)
	if err != nil || ifindexVal < 1 {
		return nil, privFail("interface %s has invalid ifindex %q", iface, ifindexText)
	}
	macText := strings.ToLower(strings.TrimSpace(macRaw))
	if !reUSBNetMAC.MatchString(macText) {
		return nil, privFail("interface %s has invalid MAC address %q", iface, macText)
	}

	usbDevFD, err := openDirectory(usbDevReal, unix.AT_FDCWD, false)
	if err != nil {
		return nil, privFail("cannot open sysfs USB device dir %s: %v", usbDevReal, err)
	}
	serialRaw, errSer := readSysfsAttr(usbDevFD, "serial", 128)
	vendorRaw, errVen := readSysfsAttr(usbDevFD, "idVendor", 32)
	_ = unix.Close(usbDevFD)
	if errSer != nil {
		return nil, privFail("cannot read serial for %s: %v", iface, errSer)
	}
	if errVen != nil {
		return nil, privFail("cannot read idVendor for %s: %v", iface, errVen)
	}
	serialText := strings.TrimSpace(serialRaw)
	vendorText := strings.ToLower(strings.TrimSpace(vendorRaw))
	if !reUSBNetSerial.MatchString(serialText) {
		return nil, privFail("interface %s USB device has invalid serial %q", iface, serialText)
	}
	if !reUSBNetVendor.MatchString(vendorText) {
		return nil, privFail("interface %s USB device has invalid idVendor %q", iface, vendorText)
	}

	master, err := readNetMaster(netReal)
	if err != nil {
		return nil, err
	}

	return &liveUSBNetIface{
		Iface:       iface,
		NetReal:     netReal,
		USBIntfReal: usbIntfReal,
		USBDevReal:  usbDevReal,
		USBDevpath:  usbDevpath,
		Driver:      driverName,
		IfIndex:     ifindexVal,
		MAC:         macText,
		Serial:      serialText,
		IDVendor:    vendorText,
		Master:      master,
	}, nil
}

func (rt *Runtime) requireTrustedUSBNetBinary(path string) error {
	if !strings.HasPrefix(path, "/") {
		return privFail("external binary must be an absolute path: %q", path)
	}
	var meta unix.Stat_t
	if err := unix.Stat(path, &meta); err != nil {
		return privFail("required binary missing: %s (%v)", path, err)
	}
	if (meta.Mode & unix.S_IFMT) != unix.S_IFREG {
		return privFail("binary must resolve to a regular file: %s", path)
	}
	if meta.Uid != rt.USBNetTrustedUID {
		return privFail("binary must be owned by uid %d: %s", rt.USBNetTrustedUID, path)
	}
	if (meta.Mode & 0o022) != 0 {
		return privFail("binary must not be group/other writable: %s", path)
	}
	return nil
}

func (rt *Runtime) runUSBNetCmd(argv []string, check bool) (int, string, string, error) {
	if err := rt.requireTrustedUSBNetBinary(argv[0]); err != nil {
		return -1, "", err.Error(), err
	}
	limit := rt.USBNetCmdTimeout
	maxLimit := time.Duration(USBNetCmdTimeoutSeconds) * time.Second
	if limit <= 0 || limit > maxLimit {
		limit = maxLimit
	}
	res := rt.RunCmd(CmdSpec{
		Argv:    argv,
		Env:     append([]string(nil), USBNetCmdEnv...),
		Timeout: limit,
	})
	if res.TimedOut {
		if check {
			return 124, "", "timeout", &usbnetCmdError{Msg: fmt.Sprintf("timeout(%ds): %s", int(limit.Seconds()), strings.Join(argv, " "))}
		}
		return 124, "", "timeout", nil
	}
	if res.ExecErr != nil {
		if check {
			return 127, "", res.ExecErr.Error(), &usbnetCmdError{Msg: fmt.Sprintf("exec failed %s: %v", argv[0], res.ExecErr)}
		}
		return 127, "", res.ExecErr.Error(), nil
	}
	if check && res.ExitCode != 0 {
		return res.ExitCode, res.Stdout, res.Stderr, &usbnetCmdError{
			Msg: fmt.Sprintf("rc=%d cmd=%s err=%s", res.ExitCode, strings.Join(argv, " "), truncatePrefix(res.Stderr, 240)),
		}
	}
	return res.ExitCode, res.Stdout, res.Stderr, nil
}

func usbnetChainNames(egress string) (string, string, string) {
	suffix := USBNetEgressChainSuffix[egress]
	return "STP_USBNET_IN_" + suffix, "STP_USBNET_FWD_" + suffix, "STP_USBNET_NAT_" + suffix
}

func (rt *Runtime) usbnetDnsmasqPaths(egress string) (string, string) {
	return filepath.Join(rt.USBNetRunDir, "dnsmasq-"+egress+".pid"),
		filepath.Join(rt.USBNetRunDir, "dnsmasq-"+egress+".leases")
}

type dnsmasqStatus struct {
	Running   bool   `json:"running"`
	PID       *int   `json:"pid"`
	PIDFile   string `json:"pid_file"`
	LeaseFile string `json:"lease_file"`
}

func (rt *Runtime) usbnetDnsmasqStatus(dirFD int, egress, bridge string) dnsmasqStatus {
	pidPath, leasePath := rt.usbnetDnsmasqPaths(egress)
	info := dnsmasqStatus{
		Running:   false,
		PID:       nil,
		PIDFile:   pidPath,
		LeaseFile: leasePath,
	}
	if dirFD < 0 {
		return info
	}
	pidName := "dnsmasq-" + egress + ".pid"
	fd, err := unix.Openat(dirFD, pidName, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		return info
	}
	defer func() { _ = unix.Close(fd) }()

	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil || (st.Mode&unix.S_IFMT) != unix.S_IFREG {
		return info
	}
	raw, err := readBoundedFD(fd, 32)
	if err != nil {
		return info
	}
	rawPID := strings.TrimSpace(string(raw))
	if !reDigitsOnly.MatchString(rawPID) {
		return info
	}
	pid64, err := strconv.ParseInt(rawPID, 10, 32)
	if err != nil || pid64 <= 1 {
		return info
	}
	pid := int(pid64)
	cmdlinePath := filepath.Join(rt.ProcRoot, strconv.Itoa(pid), "cmdline")
	cmdData, err := os.ReadFile(cmdlinePath)
	if err != nil || len(cmdData) == 0 {
		return info
	}
	if len(cmdData) > 4096 {
		cmdData = cmdData[:4096]
	}
	rawParts := bytes.Split(cmdData, []byte{0})
	var parts []string
	for _, p := range rawParts {
		if len(p) > 0 {
			parts = append(parts, string(p))
		}
	}
	if len(parts) == 0 || filepath.Base(parts[0]) != "dnsmasq" {
		return info
	}
	wantIfaceFlag := "--interface=" + bridge
	if !containsStr(parts, wantIfaceFlag) {
		return info
	}
	info.Running = true
	info.PID = &pid
	return info
}

func (rt *Runtime) iptablesChainExists(table, chain string) (bool, error) {
	rc, _, _, err := rt.runUSBNetCmd([]string{rt.IPTablesBin, "-w", "-t", table, "-L", chain, "-n"}, false)
	if err != nil {
		return false, err
	}
	return rc == 0, nil
}

type usbnetJump struct {
	table    string
	parent   string
	ruleArgs []string
}

func usbnetStagingChainName(chain string) string {
	return chain + "_STG"
}

func (rt *Runtime) iptablesJumpExists(table, parentChain string, ruleArgs []string, targetChain string) (bool, error) {
	checkArgv := append([]string{rt.IPTablesBin, "-w", "-t", table, "-C", parentChain}, ruleArgs...)
	checkArgv = append(checkArgv, "-j", targetChain)
	rc, _, _, err := rt.runUSBNetCmd(checkArgv, false)
	if err != nil {
		return false, err
	}
	return rc == 0, nil
}

func (rt *Runtime) cleanupUSBNetChain(table, chain string) {
	exists, err := rt.iptablesChainExists(table, chain)
	if err != nil || !exists {
		return
	}
	_, _, _, _ = rt.runUSBNetCmd([]string{rt.IPTablesBin, "-w", "-t", table, "-F", chain}, false)
	_, _, _, _ = rt.runUSBNetCmd([]string{rt.IPTablesBin, "-w", "-t", table, "-X", chain}, false)
}

// installUSBNetChainAtomic replaces liveChain rules without ever leaving a
// parent jump pointing at an empty/partial chain. Rules are built in a staging
// chain first; an existing live chain is only flushed/deleted after every
// parent jump has been switched to the complete staging chain, then the
// staging chain is renamed in place (kernel updates jump references).
func (rt *Runtime) installUSBNetChainAtomic(table, liveChain string, rules [][]string, jumps []usbnetJump) error {
	staging := usbnetStagingChainName(liveChain)
	liveExists, err := rt.iptablesChainExists(table, liveChain)
	if err != nil {
		return err
	}
	stagingExists, err := rt.iptablesChainExists(table, staging)
	if err != nil {
		return err
	}
	stagingReferenced := false
	if stagingExists {
		for _, j := range jumps {
			present, err := rt.iptablesJumpExists(j.table, j.parent, j.ruleArgs, staging)
			if err != nil {
				return err
			}
			if present {
				stagingReferenced = true
				break
			}
		}
	}
	resumed := stagingReferenced
	if !stagingReferenced {
		// Staging is unreferenced, so flushing/rebuilding it cannot open a fail-open window.
		if !stagingExists {
			if _, _, _, err := rt.runUSBNetCmd([]string{rt.IPTablesBin, "-w", "-t", table, "-N", staging}, true); err != nil {
				return err
			}
		} else if _, _, _, err := rt.runUSBNetCmd([]string{rt.IPTablesBin, "-w", "-t", table, "-F", staging}, true); err != nil {
			return err
		}
		for _, argv := range rules {
			if len(argv) < 6 || argv[4] != "-A" || argv[5] != liveChain {
				rt.cleanupUSBNetChain(table, staging)
				return privFail("malformed iptables rule argv for %s: %v", liveChain, argv)
			}
			stagingArgv := append([]string{argv[0], argv[1], argv[2], argv[3], "-A", staging}, argv[6:]...)
			if _, _, _, err := rt.runUSBNetCmd(stagingArgv, true); err != nil {
				rt.cleanupUSBNetChain(table, staging)
				return err
			}
		}
	}
	// staging now holds a complete rule set (freshly built, or resumed from an
	// interrupted swap where jumps already reference it).
	for _, j := range jumps {
		if err := rt.iptablesEnsureJump(j.table, j.parent, j.ruleArgs, staging); err != nil {
			return err
		}
	}
	if liveExists {
		for _, j := range jumps {
			if err := rt.iptablesDeleteJumps(j.table, j.parent, j.ruleArgs, liveChain); err != nil {
				return err
			}
		}
		if _, _, _, err := rt.runUSBNetCmd([]string{rt.IPTablesBin, "-w", "-t", table, "-F", liveChain}, true); err != nil {
			return err
		}
		if _, _, _, err := rt.runUSBNetCmd([]string{rt.IPTablesBin, "-w", "-t", table, "-X", liveChain}, true); err != nil {
			return err
		}
	}
	if _, _, _, err := rt.runUSBNetCmd([]string{rt.IPTablesBin, "-w", "-t", table, "-E", staging, liveChain}, true); err != nil {
		return err
	}
	for _, j := range jumps {
		if err := rt.iptablesEnsureJump(j.table, j.parent, j.ruleArgs, liveChain); err != nil {
			return err
		}
	}
	if resumed {
		// The interrupted staging chain may carry an older configuration; once
		// the live chain is safely restored, rebuild it from the current rules.
		return rt.installUSBNetChainAtomic(table, liveChain, rules, jumps)
	}
	return nil
}

func (rt *Runtime) iptablesEnsureJump(table, parentChain string, ruleArgs []string, targetChain string) error {
	checkArgv := append([]string{rt.IPTablesBin, "-w", "-t", table, "-C", parentChain}, ruleArgs...)
	checkArgv = append(checkArgv, "-j", targetChain)
	rc, _, _, err := rt.runUSBNetCmd(checkArgv, false)
	if err != nil {
		return err
	}
	if rc != 0 {
		insArgv := append([]string{rt.IPTablesBin, "-w", "-t", table, "-I", parentChain, "1"}, ruleArgs...)
		insArgv = append(insArgv, "-j", targetChain)
		if _, _, _, err := rt.runUSBNetCmd(insArgv, true); err != nil {
			return err
		}
	}
	return nil
}

func (rt *Runtime) iptablesDeleteJumps(table, parentChain string, ruleArgs []string, targetChain string) error {
	checkArgv := append([]string{rt.IPTablesBin, "-w", "-t", table, "-C", parentChain}, ruleArgs...)
	checkArgv = append(checkArgv, "-j", targetChain)
	delArgv := append([]string{rt.IPTablesBin, "-w", "-t", table, "-D", parentChain}, ruleArgs...)
	delArgv = append(delArgv, "-j", targetChain)
	for i := 0; i < 16; i++ {
		rc, _, _, err := rt.runUSBNetCmd(checkArgv, false)
		if err != nil {
			return err
		}
		if rc != 0 {
			break
		}
		if _, _, _, err := rt.runUSBNetCmd(delArgv, false); err != nil {
			return err
		}
	}
	return nil
}

func (rt *Runtime) installUSBNetFirewall(egress string, profile *USBNetProfile) error {
	bridge := profile.Bridge
	inChain, fwdChain, natChain := usbnetChainNames(egress)

	// (0) Disable IPv6 on the managed bridge (ADR-0037 D10.6 / #4607 P1 #4).
	if err := rt.disableUSBNetIPv6(bridge); err != nil {
		return err
	}

	// (1) INPUT chain
	inputRules := [][]string{
		{rt.IPTablesBin, "-w", "-t", "filter", "-A", inChain, "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"},
		{rt.IPTablesBin, "-w", "-t", "filter", "-A", inChain, "-p", "udp", "--sport", "68", "--dport", "67", "-j", "ACCEPT"},
		{rt.IPTablesBin, "-w", "-t", "filter", "-A", inChain, "-p", "udp", "--sport", "67", "--dport", "68", "-j", "ACCEPT"},
		{rt.IPTablesBin, "-w", "-t", "filter", "-A", inChain, "-p", "icmp", "--icmp-type", "echo-request", "-j", "ACCEPT"},
	}
	if profile.LocalDNSForward {
		for _, proto := range []string{"udp", "tcp"} {
			inputRules = append(inputRules, []string{
				rt.IPTablesBin, "-w", "-t", "filter", "-A", inChain,
				"-d", profile.GatewayIP + "/32", "-p", proto, "--dport", "53", "-j", "ACCEPT",
			})
		}
	}
	inputRules = append(inputRules, []string{rt.IPTablesBin, "-w", "-t", "filter", "-A", inChain, "-j", "DROP"})
	if err := rt.installUSBNetChainAtomic("filter", inChain, inputRules, []usbnetJump{
		{table: "filter", parent: "INPUT", ruleArgs: []string{"-i", bridge}},
	}); err != nil {
		return err
	}

	// (2) FORWARD / DOCKER-USER chain
	fwdRules := [][]string{
		{rt.IPTablesBin, "-w", "-t", "filter", "-A", fwdChain, "-m", "conntrack", "--ctstate", "RELATED,ESTABLISHED", "-j", "ACCEPT"},
		{rt.IPTablesBin, "-w", "-t", "filter", "-A", fwdChain, "-i", bridge, "-o", bridge, "-j", "DROP"},
	}
	for _, dnsIP := range profile.UpstreamDNS {
		for _, proto := range []string{"udp", "tcp"} {
			fwdRules = append(fwdRules, []string{
				rt.IPTablesBin, "-w", "-t", "filter", "-A", fwdChain,
				"-i", bridge, "-d", dnsIP + "/32", "-p", proto, "--dport", "53", "-j", "ACCEPT",
			})
		}
	}
	for _, gwIP := range profile.VPNGatewayIPs {
		fwdRules = append(fwdRules, []string{
			rt.IPTablesBin, "-w", "-t", "filter", "-A", fwdChain,
			"-i", bridge, "-d", gwIP + "/32", "-j", "ACCEPT",
		})
	}
	for _, blocked := range USBNetBlockedDestCIDRs {
		fwdRules = append(fwdRules, []string{
			rt.IPTablesBin, "-w", "-t", "filter", "-A", fwdChain,
			"-i", bridge, "-d", blocked, "-j", "DROP",
		})
	}
	fwdRules = append(fwdRules, []string{
		rt.IPTablesBin, "-w", "-t", "filter", "-A", fwdChain,
		"-i", bridge, "-o", "docker0", "-j", "DROP",
	})
	if profile.UplinkIface != "" {
		fwdRules = append(fwdRules, []string{
			rt.IPTablesBin, "-w", "-t", "filter", "-A", fwdChain,
			"-i", bridge, "-o", profile.UplinkIface, "-j", "ACCEPT",
		})
	} else {
		fwdRules = append(fwdRules, []string{
			rt.IPTablesBin, "-w", "-t", "filter", "-A", fwdChain,
			"-i", bridge, "-j", "ACCEPT",
		})
	}
	fwdRules = append(fwdRules, []string{rt.IPTablesBin, "-w", "-t", "filter", "-A", fwdChain, "-j", "DROP"})
	fwdJumps := []usbnetJump{
		{table: "filter", parent: "FORWARD", ruleArgs: []string{"-o", bridge}},
		{table: "filter", parent: "FORWARD", ruleArgs: []string{"-i", bridge}},
	}
	hasDockerUser, err := rt.iptablesChainExists("filter", "DOCKER-USER")
	if err != nil {
		return err
	}
	if hasDockerUser {
		fwdJumps = append(fwdJumps,
			usbnetJump{table: "filter", parent: "DOCKER-USER", ruleArgs: []string{"-o", bridge}},
			usbnetJump{table: "filter", parent: "DOCKER-USER", ruleArgs: []string{"-i", bridge}},
		)
	}
	if err := rt.installUSBNetChainAtomic("filter", fwdChain, fwdRules, fwdJumps); err != nil {
		return err
	}

	// (3) NAT chain
	var natRule []string
	if profile.UplinkIface != "" {
		natRule = []string{
			rt.IPTablesBin, "-w", "-t", "nat", "-A", natChain,
			"-s", profile.SubnetCIDR, "-o", profile.UplinkIface, "-j", "MASQUERADE",
		}
	} else {
		natRule = []string{
			rt.IPTablesBin, "-w", "-t", "nat", "-A", natChain,
			"-s", profile.SubnetCIDR, "!", "-o", bridge, "-j", "MASQUERADE",
		}
	}
	return rt.installUSBNetChainAtomic("nat", natChain, [][]string{natRule}, []usbnetJump{
		{table: "nat", parent: "POSTROUTING", ruleArgs: []string{"-s", profile.SubnetCIDR, "!", "-o", bridge}},
	})
}

func (rt *Runtime) disableUSBNetIPv6(bridge string) error {
	if !reUSBNetBridge.MatchString(bridge) {
		return privFail("invalid usbnet bridge name %q", bridge)
	}
	base := rt.IPv6SysctlBase
	if base == "" {
		base = DefaultIPv6SysctlBase
	}
	if _, err := os.Stat(base); err != nil {
		if errors.Is(err, os.ErrNotExist) {
			// Kernel without IPv6 support: nothing to disable on the bridge.
			return nil
		}
		return &usbnetCmdError{Msg: fmt.Sprintf("cannot stat %s: %v", base, err)}
	}
	path := filepath.Join(base, bridge, "disable_ipv6")
	fd, err := unix.Open(path, unix.O_WRONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		return &usbnetCmdError{Msg: fmt.Sprintf("cannot open %s: %v", path, err)}
	}
	defer func() { _ = unix.Close(fd) }()
	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil || (st.Mode&unix.S_IFMT) != unix.S_IFREG {
		return &usbnetCmdError{Msg: fmt.Sprintf("%s is not a regular file", path)}
	}
	if err := writeAllFD(fd, []byte("1\n")); err != nil {
		return &usbnetCmdError{Msg: fmt.Sprintf("cannot write %s: %v", path, err)}
	}
	return nil
}

func (rt *Runtime) removeUSBNetFirewall(egress string, profile *USBNetProfile) error {
	bridge := profile.Bridge
	inChain, fwdChain, natChain := usbnetChainNames(egress)

	if err := rt.iptablesDeleteJumps("filter", "INPUT", []string{"-i", bridge}, inChain); err != nil {
		return err
	}
	if err := rt.iptablesDeleteJumps("filter", "FORWARD", []string{"-i", bridge}, fwdChain); err != nil {
		return err
	}
	if err := rt.iptablesDeleteJumps("filter", "FORWARD", []string{"-o", bridge}, fwdChain); err != nil {
		return err
	}
	hasDockerUser, err := rt.iptablesChainExists("filter", "DOCKER-USER")
	if err != nil {
		return err
	}
	if hasDockerUser {
		if err := rt.iptablesDeleteJumps("filter", "DOCKER-USER", []string{"-i", bridge}, fwdChain); err != nil {
			return err
		}
		if err := rt.iptablesDeleteJumps("filter", "DOCKER-USER", []string{"-o", bridge}, fwdChain); err != nil {
			return err
		}
	}
	if err := rt.iptablesDeleteJumps("nat", "POSTROUTING", []string{"-s", profile.SubnetCIDR, "!", "-o", bridge}, natChain); err != nil {
		return err
	}
	inStaging := usbnetStagingChainName(inChain)
	fwdStaging := usbnetStagingChainName(fwdChain)
	natStaging := usbnetStagingChainName(natChain)
	if err := rt.iptablesDeleteJumps("filter", "INPUT", []string{"-i", bridge}, inStaging); err != nil {
		return err
	}
	if err := rt.iptablesDeleteJumps("filter", "FORWARD", []string{"-i", bridge}, fwdStaging); err != nil {
		return err
	}
	if err := rt.iptablesDeleteJumps("filter", "FORWARD", []string{"-o", bridge}, fwdStaging); err != nil {
		return err
	}
	if hasDockerUser {
		if err := rt.iptablesDeleteJumps("filter", "DOCKER-USER", []string{"-i", bridge}, fwdStaging); err != nil {
			return err
		}
		if err := rt.iptablesDeleteJumps("filter", "DOCKER-USER", []string{"-o", bridge}, fwdStaging); err != nil {
			return err
		}
	}
	if err := rt.iptablesDeleteJumps("nat", "POSTROUTING", []string{"-s", profile.SubnetCIDR, "!", "-o", bridge}, natStaging); err != nil {
		return err
	}

	for _, item := range []struct{ table, chain string }{
		{"filter", inChain},
		{"filter", fwdChain},
		{"nat", natChain},
		{"filter", inStaging},
		{"filter", fwdStaging},
		{"nat", natStaging},
	} {
		exists, err := rt.iptablesChainExists(item.table, item.chain)
		if err != nil {
			return err
		}
		if exists {
			_, _, _, _ = rt.runUSBNetCmd([]string{rt.IPTablesBin, "-w", "-t", item.table, "-F", item.chain}, false)
			_, _, _, _ = rt.runUSBNetCmd([]string{rt.IPTablesBin, "-w", "-t", item.table, "-X", item.chain}, false)
		}
	}
	return nil
}

// BuildDnsmasqArgv constructs the fixed DHCP-only dnsmasq argv (ADR-0037 D10.6).
func BuildDnsmasqArgv(rt *Runtime, egress string, profile *USBNetProfile) []string {
	pidPath, leasePath := rt.usbnetDnsmasqPaths(egress)
	return []string{
		rt.DnsmasqBin,
		"--port=0",
		"--bind-interfaces",
		"--interface=" + profile.Bridge,
		"--except-interface=lo",
		"--listen-address=" + profile.GatewayIP,
		fmt.Sprintf("--dhcp-range=%s,%s,%s,12h", profile.DHCPStart, profile.DHCPEnd, profile.Netmask),
		"--dhcp-option=option:router," + profile.GatewayIP,
		"--dhcp-option=option:dns-server," + strings.Join(profile.UpstreamDNS, ","),
		"--dhcp-leasefile=" + leasePath,
		"--pid-file=" + pidPath,
		"--conf-file=/dev/null",
		"--no-hosts",
		"--no-resolv",
	}
}

func (rt *Runtime) enableIPv4Forwarding() error {
	fd, err := unix.Open(rt.IPForwardPath, unix.O_WRONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		return &usbnetCmdError{Msg: fmt.Sprintf("cannot open %s: %v", rt.IPForwardPath, err)}
	}
	defer func() { _ = unix.Close(fd) }()

	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil || (st.Mode&unix.S_IFMT) != unix.S_IFREG {
		return &usbnetCmdError{Msg: fmt.Sprintf("%s is not a regular file", rt.IPForwardPath)}
	}
	if err := writeAllFD(fd, []byte("1\n")); err != nil {
		return &usbnetCmdError{Msg: fmt.Sprintf("cannot write %s: %v", rt.IPForwardPath, err)}
	}
	return nil
}

func (rt *Runtime) detachSingleBindingLocked(ledger *USBNetLedger, binding *USBNetBinding, uconf *USBNetConf, now int64) (string, error) {
	sid := binding.SessionID
	gen := binding.Generation
	serial := binding.DeviceSerial
	boundIface := binding.Iface
	expectedBridge := USBNetEgressBridgeName[binding.Egress]
	if prof, ok := uconf.EgressProfiles[binding.Egress]; ok && prof != nil {
		expectedBridge = prof.Bridge
	}
	if expectedBridge == "" {
		return "", privFail("unknown egress %q for binding %s#%d", binding.Egress, sid, gen)
	}
	key := usbnetBindingKey(sid, gen)

	live, liveErr := rt.inspectUSBNetIface(boundIface, false)
	if liveErr != nil {
		live = nil
	}

	// Branch 1: interface vanished, identity reused by another device/session, or enslaved to another bridge.
	if live == nil ||
		live.IfIndex != binding.IfIndex ||
		live.USBDevpath != binding.USBDevpath ||
		live.MAC != binding.MAC ||
		(live.Master != "" && live.Master != expectedBridge) {
		delete(ledger.ActiveBindings, key)
		recordRevocation(ledger, sid, gen, serial, now, true)
		return "already_gone_or_reused", nil
	}

	// Branch 2: identity matches, not enslaved to any bridge (including attaching-state crash recovery).
	if live.Master == "" {
		if _, _, _, err := rt.runUSBNetCmd([]string{rt.IPBin, "link", "set", "dev", boundIface, "down"}, true); err != nil {
			var pErr *PrivError
			if errors.As(err, &pErr) {
				return "", pErr
			}
			return "error", err
		}
		delete(ledger.ActiveBindings, key)
		recordRevocation(ledger, sid, gen, serial, now, true)
		return "detached_unbridged", nil
	}

	// Branch 3: identity and managed bridge membership match.
	if _, _, _, err := rt.runUSBNetCmd([]string{rt.IPBin, "link", "set", "dev", boundIface, "down"}, true); err != nil {
		var pErr *PrivError
		if errors.As(err, &pErr) {
			return "", pErr
		}
		return "error", err
	}
	if _, _, _, err := rt.runUSBNetCmd([]string{rt.IPBin, "link", "set", "dev", boundIface, "nomaster"}, true); err != nil {
		var pErr *PrivError
		if errors.As(err, &pErr) {
			return "", pErr
		}
		return "error", err
	}
	delete(ledger.ActiveBindings, key)
	recordRevocation(ledger, sid, gen, serial, now, true)
	return "detached", nil
}

func (rt *Runtime) stopUSBNetDnsmasq(dirFD int, egress, bridge string) []string {
	var errs []string
	st := rt.usbnetDnsmasqStatus(dirFD, egress, bridge)
	if st.Running && st.PID != nil {
		pid := *st.PID
		if err := rt.KillProc(pid, unix.SIGTERM); err != nil && !errors.Is(err, unix.ESRCH) {
			errs = append(errs, fmt.Sprintf("dnsmasq_sigterm:%v", err))
		}
		for i := 0; i < 30; i++ {
			if !rt.usbnetDnsmasqStatus(dirFD, egress, bridge).Running {
				break
			}
			rt.Sleep(100 * time.Millisecond)
		}
		if rt.usbnetDnsmasqStatus(dirFD, egress, bridge).Running {
			if err := rt.KillProc(pid, unix.SIGKILL); err != nil && !errors.Is(err, unix.ESRCH) {
				errs = append(errs, fmt.Sprintf("dnsmasq_sigkill:%v", err))
			}
			for i := 0; i < 20; i++ {
				if !rt.usbnetDnsmasqStatus(dirFD, egress, bridge).Running {
					break
				}
				rt.Sleep(100 * time.Millisecond)
			}
		}
	}
	for _, fname := range []string{"dnsmasq-" + egress + ".pid", "dnsmasq-" + egress + ".leases"} {
		if err := unix.Unlinkat(dirFD, fname, 0); err != nil && !errors.Is(err, unix.ENOENT) {
			errs = append(errs, fmt.Sprintf("unlink_%s:%v", fname, err))
		}
	}
	return errs
}

func writeJSONLine(rt *Runtime, v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	_, err = fmt.Fprintln(rt.Stdout, string(b))
	return err
}

func cmdUSBNetStatus(rt *Runtime, _ *parsedArgs, _ *Conf) (int, error) {
	if err := rt.requireRoot(); err != nil {
		return 0, err
	}
	uconf, err := rt.loadUSBNetConf()
	if err != nil {
		return 0, err
	}
	for _, bin := range []string{rt.IPBin, rt.BridgeBin, rt.IPTablesBin, rt.DnsmasqBin} {
		if err := rt.requireTrustedUSBNetBinary(bin); err != nil {
			return 0, err
		}
	}

	dirFD, err := rt.openUSBNetRunDir(false)
	if err != nil {
		return 0, err
	}
	if dirFD >= 0 {
		defer func() { _ = unix.Close(dirFD) }()
	}

	var ledger *USBNetLedger
	if dirFD >= 0 {
		ledger, err = rt.readUSBNetLedgerAt(dirFD)
		if err != nil {
			return 0, err
		}
	} else {
		ledger = emptyUSBNetLedger()
	}

	managedBridges := make(map[string]map[string]any, len(uconf.AllowedEgresses))
	dnsmasqMap := make(map[string]dnsmasqStatus, len(uconf.AllowedEgresses))
	for _, egress := range uconf.AllowedEgresses {
		prof := uconf.EgressProfiles[egress]
		managedBridges[egress] = map[string]any{
			"bridge":      prof.Bridge,
			"subnet_cidr": prof.SubnetCIDR,
			"exists":      lexists(filepath.Join(rt.NetSysfsBase, prof.Bridge)),
		}
		dnsmasqMap[egress] = rt.usbnetDnsmasqStatus(dirFD, egress, prof.Bridge)
	}

	minIAT := make(map[string]int64, len(uconf.AllowedEgresses))
	for _, egress := range uconf.AllowedEgresses {
		minIAT[egress] = ledger.RevocationState.MinAllowedIATByEgress[egress]
	}
	for egress, val := range ledger.RevocationState.MinAllowedIATByEgress {
		if _, ok := minIAT[egress]; !ok {
			minIAT[egress] = val
		}
	}

	activeKeys := make([]string, 0, len(ledger.ActiveBindings))
	for k := range ledger.ActiveBindings {
		activeKeys = append(activeKeys, k)
	}
	sort.Strings(activeKeys)
	activeList := make([]*USBNetBinding, 0, len(activeKeys))
	for _, k := range activeKeys {
		activeList = append(activeList, ledger.ActiveBindings[k])
	}

	minGenCopy := make(map[string]int64, len(ledger.RevocationState.MinAllowedGenerationBySerial))
	for k, v := range ledger.RevocationState.MinAllowedGenerationBySerial {
		minGenCopy[k] = v
	}

	payload := map[string]any{
		"usbnet_enabled":     true,
		"host_id":            uconf.HostID,
		"usbnet_max_devices": uconf.USBNetMaxDevices,
		"allowed_egresses":   uconf.AllowedEgresses,
		"allowed_usb_ports":  uconf.AllowedUSBPorts,
		"managed_bridges":    managedBridges,
		"active_bindings":    activeList,
		"revocation_state": map[string]any{
			"min_allowed_iat_by_egress":        minIAT,
			"min_allowed_generation_by_serial": minGenCopy,
			"revoked_sessions_count":           len(ledger.RevocationState.RevokedSessions),
		},
		"dnsmasq": dnsmasqMap,
	}
	if err := writeJSONLine(rt, payload); err != nil {
		return 0, err
	}
	return 0, nil
}

func cmdUSBNetEnsureBridge(rt *Runtime, args *parsedArgs, _ *Conf) (int, error) {
	if err := rt.requireRoot(); err != nil {
		return 0, err
	}
	uconf, err := rt.loadUSBNetConf()
	if err != nil {
		return 0, err
	}
	egress := args.getString("egress")
	if !containsStr(uconf.AllowedEgresses, egress) {
		return 0, privFail("egress %q is not enabled in allowed_egresses", egress)
	}
	profile := uconf.EgressProfiles[egress]
	bridge := profile.Bridge

	rc, err := rt.withLockedUSBNetLedger(func(dirFD int, _ *USBNetLedger) (int, error) {
		stepErr := func() error {
			showRC, _, _, err := rt.runUSBNetCmd([]string{rt.IPBin, "link", "show", "dev", bridge}, false)
			if err != nil {
				return err
			}
			if showRC != 0 {
				if _, _, _, err := rt.runUSBNetCmd([]string{rt.IPBin, "link", "add", "name", bridge, "type", "bridge"}, true); err != nil {
					return err
				}
			}
			if _, _, _, err := rt.runUSBNetCmd([]string{
				rt.IPBin, "addr", "replace",
				fmt.Sprintf("%s/%d", profile.GatewayIP, profile.PrefixLen),
				"dev", bridge,
			}, true); err != nil {
				return err
			}
			if _, _, _, err := rt.runUSBNetCmd([]string{rt.IPBin, "link", "set", "dev", bridge, "up"}, true); err != nil {
				return err
			}
			if err := rt.enableIPv4Forwarding(); err != nil {
				return err
			}
			if err := rt.installUSBNetFirewall(egress, profile); err != nil {
				return err
			}
			dmStatus := rt.usbnetDnsmasqStatus(dirFD, egress, bridge)
			if !dmStatus.Running {
				if _, _, _, err := rt.runUSBNetCmd(BuildDnsmasqArgv(rt, egress, profile), true); err != nil {
					return err
				}
			}
			return nil
		}()
		if stepErr != nil {
			var cmdErr *usbnetCmdError
			if errors.As(stepErr, &cmdErr) {
				fmt.Fprintf(rt.Stderr, "STP_USBNET_ENSURE_BRIDGE_FAILED egress=%s detail=%s\n", egress, cmdErr.Msg)
				return 3, nil
			}
			return 0, stepErr
		}
		return 0, nil
	})
	if err != nil || rc != 0 {
		return rc, err
	}

	if err := writeJSONLine(rt, map[string]any{
		"result":      "ok",
		"egress":      egress,
		"bridge":      bridge,
		"subnet_cidr": profile.SubnetCIDR,
		"gateway_ip":  profile.GatewayIP,
	}); err != nil {
		return 0, err
	}
	return 0, nil
}

func cmdUSBNetAttach(rt *Runtime, args *parsedArgs, _ *Conf) (int, error) {
	if err := rt.requireRoot(); err != nil {
		return 0, err
	}
	uconf, err := rt.loadUSBNetConf()
	if err != nil {
		return 0, err
	}
	expectDevpath, err := ValidateUSBPort(args.getString("expect-devpath"))
	if err != nil {
		return 0, err
	}
	iface, err := rt.validateUSBNetIfaceName(args.getString("iface"))
	if err != nil {
		return 0, err
	}
	now := rt.Now().Unix()
	grant, err := VerifyUSBNetGrant(args.getString("grant"), uconf, expectDevpath, now)
	if err != nil {
		return 0, err
	}

	sid := grant.SessionID
	gen := grant.Generation
	serial := grant.DeviceSerial
	egress := grant.Egress
	bridge := uconf.EgressProfiles[egress].Bridge
	key := usbnetBindingKey(sid, gen)

	var attachedLive *liveUSBNetIface
	rc, err := rt.withLockedUSBNetLedger(func(dirFD int, ledger *USBNetLedger) (int, error) {
		gcRevokedSessions(ledger, now)
		if reason := checkGrantRevocationBarriers(ledger, grant); reason != "" {
			fmt.Fprintf(rt.Stderr, "%s session_id=%s generation=%d reason=%s\n", USBNetMarkerGrantRevoked, sid, gen, reason)
			return 3, nil
		}

		live, err := rt.inspectUSBNetIface(iface, true)
		if err != nil {
			return 0, err
		}
		if !containsStr(uconf.AllowedUSBPorts, live.USBDevpath) {
			return 0, privFail("sysfs usb_devpath %s is not in allowed_usb_ports", live.USBDevpath)
		}
		if live.USBDevpath != expectDevpath || live.USBDevpath != grant.USBDevpath {
			return 0, privFail("sysfs usb_devpath %s mismatches expect/grant %s", live.USBDevpath, expectDevpath)
		}
		if live.Serial != serial {
			return 0, privFail("sysfs USB serial %q mismatches grant device_serial %q", live.Serial, serial)
		}

		active := ledger.ActiveBindings
		if existing, exists := active[key]; exists {
			if existing.USBDevpath != live.USBDevpath ||
				existing.DeviceSerial != serial ||
				existing.Egress != egress {
				return 0, privFail("binding identity conflict for %s", key)
			}
		}
		otherCount := 0
		for k, other := range active {
			if k == key {
				continue
			}
			otherCount++
			if other.USBDevpath == live.USBDevpath {
				return 0, privFail("usb_devpath %s is already bound by %s", live.USBDevpath, other.SessionID)
			}
			if other.Iface == iface {
				return 0, privFail("iface %s is already bound by %s", iface, other.SessionID)
			}
		}
		if otherCount >= uconf.USBNetMaxDevices {
			return 0, privFail("usbnet_max_devices limit reached (%d)", uconf.USBNetMaxDevices)
		}

		// (1) Persist attaching pre-commit record.
		active[key] = &USBNetBinding{
			SessionID:    sid,
			Generation:   gen,
			State:        "attaching",
			Egress:       egress,
			DeviceSerial: serial,
			Iface:        iface,
			IfIndex:      live.IfIndex,
			USBDevpath:   live.USBDevpath,
			MAC:          live.MAC,
			AttachedAt:   now,
		}
		if err := rt.writeUSBNetLedgerAt(dirFD, ledger); err != nil {
			return 0, err
		}

		// (2) down -> (3) master -> (4) isolated on + readback "1" -> (5) recheck ifindex & isolated=="1" -> up
		attachErr := func() error {
			if _, _, _, err := rt.runUSBNetCmd([]string{rt.IPBin, "link", "set", "dev", iface, "down"}, true); err != nil {
				return err
			}
			if _, _, _, err := rt.runUSBNetCmd([]string{rt.IPBin, "link", "set", "dev", iface, "master", bridge}, true); err != nil {
				return err
			}
			if _, _, _, err := rt.runUSBNetCmd([]string{rt.BridgeBin, "link", "set", "dev", iface, "isolated", "on"}, true); err != nil {
				return err
			}
			isoVal, err := readBrportIsolated(live.NetReal)
			if err != nil {
				return &usbnetCmdError{Msg: fmt.Sprintf("brport/isolated readback failed: %v", err)}
			}
			if isoVal != "1" {
				return &usbnetCmdError{Msg: fmt.Sprintf("brport/isolated readback expected '1', got %q", isoVal)}
			}

			curIfindex, err := readNetIfindex(live.NetReal)
			if err != nil {
				return &usbnetCmdError{Msg: fmt.Sprintf("pre-UP sysfs recheck failed: %v", err)}
			}
			isoRecheck, err := readBrportIsolated(live.NetReal)
			if err != nil {
				return &usbnetCmdError{Msg: fmt.Sprintf("pre-UP sysfs recheck failed: %v", err)}
			}
			if curIfindex != live.IfIndex || isoRecheck != "1" {
				return &usbnetCmdError{Msg: fmt.Sprintf("pre-UP recheck mismatch ifindex=%d(want %d) isolated=%q", curIfindex, live.IfIndex, isoRecheck)}
			}

			_, _, _, err = rt.runUSBNetCmd([]string{rt.IPBin, "link", "set", "dev", iface, "up"}, true)
			return err
		}()
		if attachErr != nil {
			var cmdErr *usbnetCmdError
			if !errors.As(attachErr, &cmdErr) {
				return 0, attachErr
			}
			// Fail closed: force DOWN first, then best-effort nomaster.
			_, _, _, _ = rt.runUSBNetCmd([]string{rt.IPBin, "link", "set", "dev", iface, "down"}, false)
			nomasterRC, _, _, nomasterErr := rt.runUSBNetCmd([]string{rt.IPBin, "link", "set", "dev", iface, "nomaster"}, false)
			unbridged := nomasterErr == nil && nomasterRC == 0
			if !unbridged {
				if m, mErr := readNetMaster(live.NetReal); mErr == nil && m == "" {
					unbridged = true
				}
			}
			rollbackState := "incomplete_port_down"
			if unbridged {
				delete(active, key)
				if err := rt.writeUSBNetLedgerAt(dirFD, ledger); err != nil {
					return 0, err
				}
				rollbackState = "complete"
			}
			fmt.Fprintf(
				rt.Stderr,
				"%s rollback=%s session_id=%s generation=%d reason=%s\n",
				USBNetMarkerAttachRollback, rollbackState, sid, gen, cmdErr.Msg,
			)
			return 3, nil
		}

		active[key].State = "attached"
		active[key].AttachedAt = rt.Now().Unix()
		if gen > ledger.RevocationState.MinAllowedGenerationBySerial[serial] {
			ledger.RevocationState.MinAllowedGenerationBySerial[serial] = gen
		}
		if err := rt.writeUSBNetLedgerAt(dirFD, ledger); err != nil {
			return 0, err
		}
		attachedLive = live
		return 0, nil
	})
	if err != nil || rc != 0 {
		return rc, err
	}

	if err := writeJSONLine(rt, map[string]any{
		"result":        "attached",
		"session_id":    sid,
		"generation":    gen,
		"egress":        egress,
		"bridge":        bridge,
		"iface":         iface,
		"ifindex":       attachedLive.IfIndex,
		"usb_devpath":   attachedLive.USBDevpath,
		"device_serial": serial,
	}); err != nil {
		return 0, err
	}
	return 0, nil
}

func cmdUSBNetDetach(rt *Runtime, args *parsedArgs, _ *Conf) (int, error) {
	if err := rt.requireRoot(); err != nil {
		return 0, err
	}
	uconf, err := rt.loadUSBNetConf()
	if err != nil {
		return 0, err
	}
	sid := args.getString("session-id")
	gen := args.getInt("generation")
	if !reUSBNetID.MatchString(sid) {
		return 0, privFail("--session-id invalid")
	}
	if gen < 1 {
		return 0, privFail("--generation must be an integer >= 1")
	}
	expectIface := args.getOptionalString("expect-iface")
	if expectIface != nil && !reUSBNetIface.MatchString(*expectIface) {
		return 0, privFail("--expect-iface invalid: %q", *expectIface)
	}
	var expectDevpath *string
	if rawDev := args.getOptionalString("expect-devpath"); rawDev != nil {
		v, err := ValidateUSBPort(*rawDev)
		if err != nil {
			return 0, err
		}
		expectDevpath = &v
	}

	key := usbnetBindingKey(sid, gen)
	now := rt.Now().Unix()

	var outPayload map[string]any
	rc, err := rt.withLockedUSBNetLedger(func(dirFD int, ledger *USBNetLedger) (int, error) {
		gcRevokedSessions(ledger, now)
		binding, exists := ledger.ActiveBindings[key]
		if !exists {
			recordRevocation(ledger, sid, gen, "", now, false)
			if err := rt.writeUSBNetLedgerAt(dirFD, ledger); err != nil {
				return 0, err
			}
			outPayload = map[string]any{
				"result":     "already_gone_or_reused",
				"reason":     "not_in_ledger",
				"session_id": sid,
				"generation": gen,
			}
			return 0, nil
		}

		if expectIface != nil && *expectIface != binding.Iface {
			return 0, privFail("%s expect_iface=%s bound_iface=%s", USBNetMarkerBindingMismatch, *expectIface, binding.Iface)
		}
		if expectDevpath != nil && *expectDevpath != binding.USBDevpath {
			return 0, privFail("%s expect_devpath=%s bound_devpath=%s", USBNetMarkerBindingMismatch, *expectDevpath, binding.USBDevpath)
		}

		boundCopy := *binding
		result, detErr := rt.detachSingleBindingLocked(ledger, &boundCopy, uconf, now)
		if detErr != nil {
			var pErr *PrivError
			if errors.As(detErr, &pErr) {
				return 0, pErr
			}
			fmt.Fprintf(rt.Stderr, "STP_USBNET_DETACH_FAILED session_id=%s generation=%d reason=%s\n", sid, gen, detErr.Error())
			return 3, nil
		}
		if err := rt.writeUSBNetLedgerAt(dirFD, ledger); err != nil {
			return 0, err
		}
		outPayload = map[string]any{
			"result":      result,
			"session_id":  sid,
			"generation":  gen,
			"iface":       boundCopy.Iface,
			"usb_devpath": boundCopy.USBDevpath,
		}
		return 0, nil
	})
	if err != nil || rc != 0 {
		return rc, err
	}
	if err := writeJSONLine(rt, outPayload); err != nil {
		return 0, err
	}
	return 0, nil
}

func cmdUSBNetRevoke(rt *Runtime, args *parsedArgs, _ *Conf) (int, error) {
	if err := rt.requireRoot(); err != nil {
		return 0, err
	}
	if _, err := rt.loadUSBNetConf(); err != nil {
		return 0, err
	}
	sid := args.getString("session-id")
	gen := args.getInt("generation")
	serial := args.getString("serial")
	if !reUSBNetID.MatchString(sid) {
		return 0, privFail("--session-id invalid")
	}
	if gen < 1 {
		return 0, privFail("--generation must be an integer >= 1")
	}
	if !reUSBNetSerial.MatchString(serial) {
		return 0, privFail("--serial invalid")
	}

	now := rt.Now().Unix()
	rc, err := rt.withLockedUSBNetLedger(func(dirFD int, ledger *USBNetLedger) (int, error) {
		gcRevokedSessions(ledger, now)
		recordRevocation(ledger, sid, gen, serial, now, true)
		if err := rt.writeUSBNetLedgerAt(dirFD, ledger); err != nil {
			return 0, err
		}
		return 0, nil
	})
	if err != nil || rc != 0 {
		return rc, err
	}
	if err := writeJSONLine(rt, map[string]any{
		"result":     "revoked",
		"session_id": sid,
		"generation": gen,
		"serial":     serial,
	}); err != nil {
		return 0, err
	}
	return 0, nil
}

func cmdUSBNetTeardown(rt *Runtime, args *parsedArgs, _ *Conf) (int, error) {
	if err := rt.requireRoot(); err != nil {
		return 0, err
	}
	uconf, err := rt.loadUSBNetConf()
	if err != nil {
		return 0, err
	}
	egress := args.getString("egress")
	if !containsStr(uconf.AllowedEgresses, egress) {
		return 0, privFail("egress %q is not enabled in allowed_egresses", egress)
	}
	profile := uconf.EgressProfiles[egress]
	bridge := profile.Bridge
	force := args.getBool("force")

	var newIATBarrier int64
	rc, err := rt.withLockedUSBNetLedger(func(dirFD int, ledger *USBNetLedger) (int, error) {
		now := rt.Now().Unix()
		gcRevokedSessions(ledger, now)

		activeKeys := make([]string, 0, len(ledger.ActiveBindings))
		for k := range ledger.ActiveBindings {
			activeKeys = append(activeKeys, k)
		}
		sort.Strings(activeKeys)
		var egressBindings []*USBNetBinding
		for _, k := range activeKeys {
			b := ledger.ActiveBindings[k]
			if b.Egress == egress {
				cp := *b
				egressBindings = append(egressBindings, &cp)
			}
		}

		if len(egressBindings) > 0 && !force {
			fmt.Fprintf(rt.Stderr, "%s egress=%s count=%d\n", USBNetMarkerActiveBindings, egress, len(egressBindings))
			return 3, nil
		}

		// (1) Unconditionally persist revocation barrier FIRST before touching system state.
		curBarrier := ledger.RevocationState.MinAllowedIATByEgress[egress]
		candidate := now + USBNetTeardownCooldownSeconds
		if candidate > curBarrier {
			newIATBarrier = candidate
		} else {
			newIATBarrier = curBarrier
		}
		ledger.RevocationState.MinAllowedIATByEgress[egress] = newIATBarrier
		for _, b := range egressBindings {
			recordRevocation(ledger, b.SessionID, b.Generation, b.DeviceSerial, now, true)
		}
		if err := rt.writeUSBNetLedgerAt(dirFD, ledger); err != nil {
			return 0, err
		}

		var errs []string
		// (2) Safely detach all egress bindings.
		for _, b := range egressBindings {
			_, detErr := rt.detachSingleBindingLocked(ledger, b, uconf, now)
			if detErr != nil {
				var pErr *PrivError
				if errors.As(detErr, &pErr) {
					return 0, pErr
				}
				errs = append(errs, fmt.Sprintf("detach_%s#%d:%s", b.SessionID, b.Generation, detErr.Error()))
			}
		}
		if err := rt.writeUSBNetLedgerAt(dirFD, ledger); err != nil {
			return 0, err
		}

		// (3) Stop dnsmasq and unlink pid/lease files.
		errs = append(errs, rt.stopUSBNetDnsmasq(dirFD, egress, bridge)...)

		// (4) Remove egress-scoped firewall chains.
		if fwErr := rt.removeUSBNetFirewall(egress, profile); fwErr != nil {
			var pErr *PrivError
			if errors.As(fwErr, &pErr) {
				return 0, pErr
			}
			errs = append(errs, "firewall:"+fwErr.Error())
		}

		// (5) Delete managed bridge.
		bridgeSysfs := filepath.Join(rt.NetSysfsBase, bridge)
		if lexists(bridgeSysfs) {
			rcDown, _, errDown, cmdErr := rt.runUSBNetCmd([]string{rt.IPBin, "link", "set", "dev", bridge, "down"}, false)
			if cmdErr != nil {
				return 0, cmdErr
			}
			if rcDown != 0 {
				errs = append(errs, "bridge_down:"+truncatePrefix(errDown, 120))
			}
			rcDel, _, errDel, cmdErr := rt.runUSBNetCmd([]string{rt.IPBin, "link", "delete", "dev", bridge, "type", "bridge"}, false)
			if cmdErr != nil {
				return 0, cmdErr
			}
			if rcDel != 0 {
				errs = append(errs, "bridge_delete:"+truncatePrefix(errDel, 120))
			}
		}

		// (6) Zero-residue verification.
		if lexists(bridgeSysfs) {
			errs = append(errs, "residue_bridge_exists:"+bridge)
		}
		if rt.usbnetDnsmasqStatus(dirFD, egress, bridge).Running {
			errs = append(errs, "residue_dnsmasq_running")
		}
		for _, fname := range []string{"dnsmasq-" + egress + ".pid", "dnsmasq-" + egress + ".leases"} {
			var st unix.Stat_t
			if statErr := unix.Fstatat(dirFD, fname, &st, unix.AT_SYMLINK_NOFOLLOW); statErr == nil {
				errs = append(errs, "residue_file:"+fname)
			} else if !errors.Is(statErr, unix.ENOENT) {
				errs = append(errs, fmt.Sprintf("residue_stat_%s:%v", fname, statErr))
			}
		}
		inChain, fwdChain, natChain := usbnetChainNames(egress)
		for _, item := range []struct{ table, chain string }{
			{"filter", inChain},
			{"filter", fwdChain},
			{"nat", natChain},
			{"filter", usbnetStagingChainName(inChain)},
			{"filter", usbnetStagingChainName(fwdChain)},
			{"nat", usbnetStagingChainName(natChain)},
		} {
			exists, cErr := rt.iptablesChainExists(item.table, item.chain)
			if cErr != nil {
				return 0, cErr
			}
			if exists {
				errs = append(errs, fmt.Sprintf("residue_chain:%s/%s", item.table, item.chain))
			}
		}
		remaining := 0
		for _, b := range ledger.ActiveBindings {
			if b.Egress == egress {
				remaining++
			}
		}
		if remaining > 0 {
			errs = append(errs, fmt.Sprintf("residue_active_bindings:%d", remaining))
		}

		if len(errs) > 0 {
			errJSON, _ := json.Marshal(errs)
			fmt.Fprintf(rt.Stderr, "%s egress=%s errors=%s\n", USBNetMarkerTeardownIncomplete, egress, string(errJSON))
			return 3, nil
		}
		return 0, nil
	})
	if err != nil || rc != 0 {
		return rc, err
	}

	if err := writeJSONLine(rt, map[string]any{
		"result":          "teardown_ok",
		"egress":          egress,
		"bridge":          bridge,
		"min_allowed_iat": newIATBarrier,
	}); err != nil {
		return 0, err
	}
	return 0, nil
}
