//go:build linux

// Package priv implements the V2 zero-CGo Go privilege-boundary wrapper
// (`stp-agent-priv`), preserving 100% of the ADR-0037 D1-D10 security
// invariants and all 22 subcommands of `backend/agent/stp_agent_priv.py`
// (ADR-0075 D3).
package priv

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/user"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"golang.org/x/sys/unix"
)

// Production path, binary, size, timeout, and protocol constants (parity with
// backend/agent/stp_agent_priv.py).
const (
	DefaultWrapperPath   = "/usr/local/sbin/stp-agent-priv"
	DefaultConfPath      = "/etc/stp-agent-priv.conf"
	DefaultSudoersDir    = "/etc/sudoers.d"
	DefaultRsyncBin      = "/usr/bin/rsync"
	DefaultSystemctlBin  = "/usr/bin/systemctl"
	DefaultVisudoBin     = "/usr/sbin/visudo"
	DefaultUdevadmBin    = "/usr/bin/udevadm"
	DefaultJournalctlBin = "/usr/bin/journalctl"
	DefaultUhuhctlBin    = "/usr/sbin/uhubctl"
	DefaultIPBin         = "/usr/sbin/ip"
	DefaultBridgeBin     = "/usr/sbin/bridge"
	DefaultIPTablesBin   = "/usr/sbin/iptables"
	DefaultDnsmasqBin    = "/usr/sbin/dnsmasq"

	DefaultUdevRulePath      = "/etc/udev/rules.d/98-ttyacm-mtk.rules"
	DefaultUSBSysfsBase      = "/sys/bus/usb/devices"
	DefaultSysfsDevicesRoot  = "/sys/devices"
	DefaultNetSysfsBase      = "/sys/class/net"
	DefaultUSBDriversSysfs   = "/sys/bus/usb/drivers"
	DefaultXHCISysfsBase     = "/sys/bus/pci/drivers/xhci_hcd"
	DefaultUSBPowerSlotsPath = "/etc/stp-agent/usb-power-slots.json"
	DefaultUSBNetConfPath    = "/etc/stp-usbnet.conf"
	DefaultUSBNetRunDir      = "/run/stp-agent-priv"
	DefaultProcNetRoute      = "/proc/net/route"
	DefaultProcRoot          = "/proc"
	DefaultIPForwardPath     = "/proc/sys/net/ipv4/ip_forward"
	DefaultIPv6SysctlBase    = "/proc/sys/net/ipv6/conf"
	USBNetLedgerFilename     = "usbnet-bindings.json"
	USBNetLockFilename       = "usbnet-bindings.lock"

	MaxSchemaBytes          = 2 * 1024 * 1024
	MaxEnvPayloadBytes      = 64 * 1024
	MaxKernelLogBytes       = 8 * 1024 * 1024
	KernelLogTimeoutSeconds = 30
	MaxKernelLogLines       = 5000

	MaxUSBPowerSlotsBytes  = 64 * 1024
	USBPowerTimeoutSeconds = 60
	USBPowerMaxPort        = 16
	USBPowerMaxDelay       = 30

	XHCIRebindDelaySeconds   = 2.0
	XHCIRebindTimeoutSeconds = 30.0

	USBNetMaxConfBytes            = 64 * 1024
	USBNetMaxLedgerBytes          = 2 * 1024 * 1024
	USBNetMinMaxDevices           = 1
	USBNetMaxMaxDevices           = 32
	USBNetDefaultMaxDevices       = 8
	USBNetGrantMinTTLSeconds      = 300
	USBNetGrantMaxTTLSeconds      = 1800
	USBNetGrantFutureSkewSeconds  = 30
	USBNetRevokedGCAgeSeconds     = 3600
	USBNetTeardownCooldownSeconds = 30
	USBNetCmdTimeoutSeconds       = 30

	VisudoTimeoutSeconds    = 30
	ApplyCodeTimeoutSeconds = 300
	RestartTimeoutSeconds   = 60
	UdevadmTimeoutSeconds   = 30

	UdevRuleLine       = `KERNEL=="ttyACM*", ATTRS{idVendor}=="0e8d", GROUP="dialout", MODE="0660"` + "\n"
	UdevRuleLineLegacy = `KERNEL=="ttyACM*", ATTRS{idVendor}=="0e8d", MODE="0666"` + "\n"
	MTKVendorID        = "0e8d"

	XHCIMarkerNoPCIIDs    = "STP_XHCI_REBIND_NO_PCI_IDS"
	XHCIMarkerWriteFailed = "STP_XHCI_REBIND_WRITE_FAILED"
	XHCIMarkerPartial     = "STP_XHCI_REBIND_PARTIAL"
	XHCIMarkerTimeout     = "STP_XHCI_REBIND_TIMEOUT"
	XHCIMarkerProbeFailed = "STP_XHCI_REBIND_PROBE_FAILED"

	USBNetMarkerDisabled           = "STP_USBNET_DISABLED"
	USBNetMarkerGrantRevoked       = "STP_USBNET_GRANT_REVOKED"
	USBNetMarkerAttachRollback     = "STP_USBNET_ATTACH_ROLLBACK"
	USBNetMarkerBindingMismatch    = "STP_USBNET_BINDING_MISMATCH"
	USBNetMarkerActiveBindings     = "STP_USBNET_ACTIVE_BINDINGS"
	USBNetMarkerTeardownIncomplete = "STP_USBNET_TEARDOWN_INCOMPLETE"
)

var (
	// FixedExcludes mirrors backend/agent/stp_agent_priv.py::FIXED_EXCLUDES
	// and backend/agent/contracts/artifact_digest.py::PAYLOAD_EXCLUDES.
	FixedExcludes = []string{
		"__pycache__/",
		"scripts/",
		"*.pyc",
		"test_*.py",
		"tests/",
		"venv/",
		"logs/",
		"install_agent.sh",
		"agentctl.sh",
		"DEPLOY.md",
		".env.example",
		"stability-test-agent.service",
		"hosts.txt",
		"stp_schemas/",
		"stp_agent_priv.py",
		".deps_installed_sha",
	}

	HostLocalPaths      = []string{"resources/mtbf/"}
	ProtectOnlyPaths    = []string{"resources/***"}
	ProtectOnlyMetadata = []string{"VERSION", "ARTIFACT_DIGEST", "ARTIFACT_DIGEST_RESOURCES"}

	installDirForbiddenRoots = []string{
		"/etc", "/usr", "/var", "/bin", "/sbin", "/lib", "/lib64", "/boot",
		"/root", "/home", "/dev", "/proc", "/sys", "/run",
	}

	USBPowerActions = []string{"on", "off", "cycle"}

	USBNetAllowedDrivers = map[string]bool{
		"rndis_host": true,
		"cdc_ncm":    true,
	}

	USBNetAllowedEgressChoices = []string{"direct", "vpn"}

	USBNetEgressBridgeName = map[string]string{
		"direct": "br-stpusb-dir",
		"vpn":    "br-stpusb-vpn",
	}

	USBNetEgressChainSuffix = map[string]string{
		"direct": "DIRECT",
		"vpn":    "VPN",
	}

	USBNetBlockedDestCIDRs = []string{
		"10.0.0.0/8",
		"172.16.0.0/12",
		"192.168.0.0/16",
		"169.254.0.0/16",
		"100.64.0.0/10",
		"127.0.0.0/8",
		"224.0.0.0/4",
	}

	KernelLogEnv = []string{"LC_ALL=C", "PATH=/usr/bin:/bin"}
	USBPowerEnv  = []string{"LC_ALL=C", "PATH=/usr/bin:/bin"}
	USBNetCmdEnv = []string{"LC_ALL=C", "PATH=/usr/sbin:/usr/bin:/sbin:/bin"}
	// PrivilegedCmdEnv is the minimal environment for root helper binaries
	// (visudo, rsync, systemctl, udevadm): no inherited caller environment.
	PrivilegedCmdEnv = []string{"LC_ALL=C", "PATH=/usr/sbin:/usr/bin:/sbin:/bin"}

	// Anchored strict validation patterns matching Python's \Z anchors.
	reName          = regexp.MustCompile(`^[A-Za-z0-9_][A-Za-z0-9_.-]*\z`)
	reVersion       = regexp.MustCompile(`^[0-9a-fA-F]{7,40}\z`)
	reSHA256        = regexp.MustCompile(`^[0-9a-f]{64}\z`)
	reUSBPort       = regexp.MustCompile(`^[0-9]+-[0-9]+(?:\.[0-9]+)*\z`)
	reUSBPowerSer   = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,64}\z`)
	reUSBPowerPort  = regexp.MustCompile(`^[1-9][0-9]?\z`)
	rePCIBDF        = regexp.MustCompile(`^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]\z`)
	reUSBNetBridge  = regexp.MustCompile(`^br-stpusb-(dir|vpn)\z`)
	reUSBNetIface   = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9._-]{0,14}\z`)
	reUSBNetIntf    = regexp.MustCompile(`^([0-9]+-[0-9]+(?:\.[0-9]+)*):[0-9]+\.[0-9]+\z`)
	reUSBNetID      = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}\z`)
	reUSBNetSerial  = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,64}\z`)
	reUSBNetMAC     = regexp.MustCompile(`^[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}\z`)
	reUSBNetBusPart = regexp.MustCompile(`^usb[0-9]+\z`)
	reUSBNetB64URL  = regexp.MustCompile(`^[A-Za-z0-9_-]+\z`)
	reUSBNetVendor  = regexp.MustCompile(`^[0-9a-fA-F]{4}\z`)
	reStrictInt     = regexp.MustCompile(`^-?[0-9]+\z`)
	reDigitsOnly    = regexp.MustCompile(`^[0-9]+\z`)
)

// isValidName enforces reName plus rejection of "..", leading "-" or ".",
// and the sudoers reserved word "ALL". Legitimate user/group/service/env
// override names (e.g. android, stp-agent.service, STP_FOO_BAR) still pass.
func isValidName(s string) bool {
	return reName.MatchString(s) &&
		!strings.Contains(s, "..") &&
		!strings.HasPrefix(s, "-") &&
		!strings.HasPrefix(s, ".") &&
		s != "ALL"
}

// PrivError represents an ADR-0037 security or validation rejection (exit 2 +
// STP_AGENT_PRIV_ERROR on stderr).
type PrivError struct {
	Msg string
}

func (e *PrivError) Error() string {
	return e.Msg
}

func privFail(format string, args ...any) error {
	return &PrivError{Msg: fmt.Sprintf(format, args...)}
}

// USBNetDisabledError signals /etc/stp-usbnet.conf has usbnet_enabled != true
// (exit 2 + STP_USBNET_DISABLED on stderr).
type USBNetDisabledError struct {
	Msg string
}

func (e *USBNetDisabledError) Error() string {
	return e.Msg
}

// usbnetCmdError represents an external system command failure during usbnet-*.
type usbnetCmdError struct {
	Msg string
}

func (e *usbnetCmdError) Error() string {
	return e.Msg
}

// Conf holds the validated contents of /etc/stp-agent-priv.conf.
type Conf struct {
	InstallDir  string
	AgentUser   string
	AgentGroup  string
	ServiceName string
}

// UserRecord is a minimal passwd record for dependency injection in tests.
type UserRecord struct {
	Username string
	UID      uint32
	GID      uint32
	Groups   []uint32
}

// GroupRecord is a minimal group record for dependency injection in tests.
type GroupRecord struct {
	Name    string
	GID     uint32
	Members []string
}

// CmdSpec describes an external process invocation.
type CmdSpec struct {
	Argv       []string
	Env        []string
	Timeout    time.Duration
	ExtraFiles []*os.File
	DropUID    *uint32
	DropGID    *uint32
	DropGroups []uint32
}

// CmdResult holds the captured outcome of an external process invocation.
type CmdResult struct {
	ExitCode int
	Stdout   string
	Stderr   string
	TimedOut bool
	ExecErr  error
}

// KernelLogResult holds the bounded kernel log read result.
type KernelLogResult struct {
	Status string // "ok", "truncated", "timeout", "failed"
	Output []byte
	Detail string
}

// Runtime carries all paths, thresholds, and OS hooks for stp-agent-priv so
// production uses fixed constants while unit tests can inject fake sysfs trees,
// fake binaries, clocks, and identities without requiring root.
type Runtime struct {
	WrapperPath       string
	DefaultConfPath   string
	SudoersDir        string
	RsyncBin          string
	SystemctlBin      string
	UdevadmBin        string
	VisudoBin         string
	JournalctlBin     string
	UhuhctlBin        string
	IPBin             string
	BridgeBin         string
	IPTablesBin       string
	DnsmasqBin        string
	UdevRulePath      string
	USBSysfsBase      string
	SysfsDevicesRoot  string
	NetSysfsBase      string
	USBDriversSysfs   string
	XHCISysfsBase     string
	USBPowerSlotsPath string
	USBNetConfPath    string
	USBNetRunDir      string
	ProcNetRoute      string
	ProcRoot          string
	IPForwardPath     string
	IPv6SysctlBase    string

	ConfTrustedUID     uint32
	WrapperTrustedUID  uint32
	USBPowerTrustedUID uint32
	USBNetTrustedUID   uint32
	USBNetTrustedGID   uint32

	MaxKernelLogBytes       int
	KernelLogTimeoutSeconds int
	USBPowerTimeoutSeconds  int
	XHCIRebindDelay         time.Duration
	XHCIRebindTimeout       time.Duration
	USBNetCmdTimeout        time.Duration

	Stdout io.Writer
	Stderr io.Writer

	Geteuid        func() int
	Getenv         func(string) string
	Now            func() time.Time
	Sleep          func(time.Duration)
	LookupUser     func(name string) (UserRecord, error)
	LookupUserUID  func(uid uint32) (UserRecord, error)
	LookupGroup    func(name string) (GroupRecord, error)
	RunCmd         func(spec CmdSpec) CmdResult
	RunKernelLog   func(argv []string, timeout time.Duration, maxBytes int) KernelLogResult
	KillProc       func(pid int, sig unix.Signal) error
	WriteSysfsAttr func(dirFD int, name string, payload string) error
}

// DefaultRuntime returns the hardened production Runtime configuration.
func DefaultRuntime() *Runtime {
	rt := &Runtime{
		WrapperPath:       DefaultWrapperPath,
		DefaultConfPath:   DefaultConfPath,
		SudoersDir:        DefaultSudoersDir,
		RsyncBin:          DefaultRsyncBin,
		SystemctlBin:      DefaultSystemctlBin,
		UdevadmBin:        DefaultUdevadmBin,
		VisudoBin:         DefaultVisudoBin,
		JournalctlBin:     DefaultJournalctlBin,
		UhuhctlBin:        DefaultUhuhctlBin,
		IPBin:             DefaultIPBin,
		BridgeBin:         DefaultBridgeBin,
		IPTablesBin:       DefaultIPTablesBin,
		DnsmasqBin:        DefaultDnsmasqBin,
		UdevRulePath:      DefaultUdevRulePath,
		USBSysfsBase:      DefaultUSBSysfsBase,
		SysfsDevicesRoot:  DefaultSysfsDevicesRoot,
		NetSysfsBase:      DefaultNetSysfsBase,
		USBDriversSysfs:   DefaultUSBDriversSysfs,
		XHCISysfsBase:     DefaultXHCISysfsBase,
		USBPowerSlotsPath: DefaultUSBPowerSlotsPath,
		USBNetConfPath:    DefaultUSBNetConfPath,
		USBNetRunDir:      DefaultUSBNetRunDir,
		ProcNetRoute:      DefaultProcNetRoute,
		ProcRoot:          DefaultProcRoot,
		IPForwardPath:     DefaultIPForwardPath,
		IPv6SysctlBase:    DefaultIPv6SysctlBase,

		ConfTrustedUID:     0,
		WrapperTrustedUID:  0,
		USBPowerTrustedUID: 0,
		USBNetTrustedUID:   0,
		USBNetTrustedGID:   0,

		MaxKernelLogBytes:       MaxKernelLogBytes,
		KernelLogTimeoutSeconds: KernelLogTimeoutSeconds,
		USBPowerTimeoutSeconds:  USBPowerTimeoutSeconds,
		XHCIRebindDelay:         time.Duration(XHCIRebindDelaySeconds * float64(time.Second)),
		XHCIRebindTimeout:       time.Duration(XHCIRebindTimeoutSeconds * float64(time.Second)),
		USBNetCmdTimeout:        time.Duration(USBNetCmdTimeoutSeconds) * time.Second,

		Stdout: os.Stdout,
		Stderr: os.Stderr,

		Geteuid:       os.Geteuid,
		Getenv:        os.Getenv,
		Now:           time.Now,
		Sleep:         time.Sleep,
		LookupUser:    defaultLookupUser,
		LookupUserUID: defaultLookupUserUID,
		LookupGroup:   defaultLookupGroup,
		RunCmd:        defaultRunCmd,
		RunKernelLog:  defaultRunKernelLog,
		KillProc:      unix.Kill,
	}
	rt.WriteSysfsAttr = writeSysfsAttrAt
	return rt
}

func (rt *Runtime) confPath() string {
	if v := rt.Getenv("STP_AGENT_PRIV_CONF"); v != "" {
		return v
	}
	return rt.DefaultConfPath
}

func (rt *Runtime) requireRoot() error {
	if rt.Geteuid() != 0 {
		return privFail("must run as root (sudo)")
	}
	return nil
}

func (rt *Runtime) callerUID() (*uint32, *uint32, error) {
	raw := strings.TrimSpace(rt.Getenv("SUDO_UID"))
	if raw == "" {
		return nil, nil, nil
	}
	parsed, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || parsed < 0 || parsed > int64(^uint32(0)) {
		return nil, nil, privFail("SUDO_UID is not an integer")
	}
	uid := uint32(parsed)
	var gidPtr *uint32
	gidRaw := strings.TrimSpace(rt.Getenv("SUDO_GID"))
	if gidRaw != "" && reDigitsOnly.MatchString(gidRaw) {
		if g, gErr := strconv.ParseUint(gidRaw, 10, 32); gErr == nil {
			gv := uint32(g)
			gidPtr = &gv
		}
	}
	if uid == 0 {
		return nil, nil, nil
	}
	return &uid, gidPtr, nil
}

func (rt *Runtime) invokingUser() (string, bool) {
	raw := rt.Getenv("SUDO_UID")
	if raw != "" {
		parsed, err := strconv.ParseInt(raw, 10, 64)
		if err != nil || parsed < 0 || parsed > int64(^uint32(0)) {
			return "", false
		}
		rec, err := rt.LookupUserUID(uint32(parsed))
		if err != nil {
			return "", false
		}
		return rec.Username, true
	}
	if su := rt.Getenv("SUDO_USER"); su != "" {
		return su, true
	}
	return "", false
}

func (rt *Runtime) agentIdentity(conf *Conf) (uint32, uint32, []uint32, error) {
	uRec, err := rt.LookupUser(conf.AgentUser)
	if err != nil {
		return 0, 0, nil, privFail("unknown AGENT_USER %q: %v", conf.AgentUser, err)
	}
	gRec, err := rt.LookupGroup(conf.AgentGroup)
	if err != nil {
		return 0, 0, nil, privFail("unknown AGENT_GROUP %q: %v", conf.AgentGroup, err)
	}
	groups := append([]uint32(nil), uRec.Groups...)
	hasGID := false
	for _, g := range groups {
		if g == gRec.GID {
			hasGID = true
			break
		}
	}
	if !hasGID {
		groups = append(groups, gRec.GID)
	}
	return uRec.UID, gRec.GID, groups, nil
}

func defaultLookupUser(name string) (UserRecord, error) {
	u, err := user.Lookup(name)
	if err != nil {
		return UserRecord{}, err
	}
	return userToRecord(u)
}

func defaultLookupUserUID(uid uint32) (UserRecord, error) {
	u, err := user.LookupId(strconv.FormatUint(uint64(uid), 10))
	if err != nil {
		return UserRecord{}, err
	}
	return userToRecord(u)
}

func userToRecord(u *user.User) (UserRecord, error) {
	uid64, err := strconv.ParseUint(u.Uid, 10, 32)
	if err != nil {
		return UserRecord{}, err
	}
	gid64, err := strconv.ParseUint(u.Gid, 10, 32)
	if err != nil {
		return UserRecord{}, err
	}
	var groups []uint32
	if gids, gErr := u.GroupIds(); gErr == nil {
		for _, gs := range gids {
			if g, parseErr := strconv.ParseUint(gs, 10, 32); parseErr == nil {
				groups = append(groups, uint32(g))
			}
		}
	}
	return UserRecord{
		Username: u.Username,
		UID:      uint32(uid64),
		GID:      uint32(gid64),
		Groups:   groups,
	}, nil
}

func defaultLookupGroup(name string) (GroupRecord, error) {
	g, err := user.LookupGroup(name)
	if err != nil {
		return GroupRecord{}, err
	}
	gid64, err := strconv.ParseUint(g.Gid, 10, 32)
	if err != nil {
		return GroupRecord{}, err
	}
	members := parseEtcGroupMembers(name)
	return GroupRecord{
		Name:    g.Name,
		GID:     uint32(gid64),
		Members: members,
	}, nil
}

// parseEtcGroupMembers reads /etc/group to retrieve supplementary members of a
// group because Go's os/user.Group does not expose gr_mem directly.
func parseEtcGroupMembers(groupName string) []string {
	data, err := os.ReadFile("/etc/group")
	if err != nil {
		return nil
	}
	for _, line := range strings.Split(string(data), "\n") {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		parts := strings.Split(line, ":")
		if len(parts) < 4 || parts[0] != groupName {
			continue
		}
		if parts[3] == "" {
			return nil
		}
		rawMembers := strings.Split(parts[3], ",")
		members := make([]string, 0, len(rawMembers))
		for _, m := range rawMembers {
			if trimmed := strings.TrimSpace(m); trimmed != "" {
				members = append(members, trimmed)
			}
		}
		return members
	}
	return nil
}

// ValidateUSBPort validates a sysfs USB port name like "1-1" or "1-5.3.1".
func ValidateUSBPort(port string) (string, error) {
	if !reUSBPort.MatchString(port) {
		return "", privFail("--port must be a sysfs USB port name like '1-1' or '1-5.3.1', got %q", port)
	}
	return port, nil
}

// ValidateSinceEpoch validates --since-epoch (non-negative, not in the future).
func ValidateSinceEpoch(value, now int64) (int64, error) {
	if value < 0 {
		return 0, privFail("--since-epoch must be >= 0, got %d", value)
	}
	if value > now {
		return 0, privFail("--since-epoch must not be in the future (got %d, now=%d)", value, now)
	}
	return value, nil
}

// ValidateKernelLogLines validates optional --lines within 1..MaxKernelLogLines.
func ValidateKernelLogLines(value *int64) (*int64, error) {
	if value == nil {
		return nil, nil
	}
	if *value < 1 || *value > MaxKernelLogLines {
		return nil, privFail("--lines must be within 1..%d, got %d", MaxKernelLogLines, *value)
	}
	v := *value
	return &v, nil
}

// ValidateUSBPowerSerial validates --serial against the adb serial charset.
func ValidateUSBPowerSerial(serial string) (string, error) {
	if !reUSBPowerSer.MatchString(serial) {
		return "", privFail("--serial must match [A-Za-z0-9._:-]{1,64}, got %q", serial)
	}
	return serial, nil
}

// ValidateUSBPowerExpectSlot validates `<hub_location>:<port>`.
func ValidateUSBPowerExpectSlot(value string) (string, int, error) {
	if strings.Count(value, ":") != 1 {
		return "", 0, privFail("--expect-slot must be <hub_location>:<port>, got %q", value)
	}
	location, portText, _ := strings.Cut(value, ":")
	if !reUSBPort.MatchString(location) {
		return "", 0, privFail("--expect-slot has an invalid hub_location %q", location)
	}
	if !reUSBPowerPort.MatchString(portText) {
		return "", 0, privFail("--expect-slot port must be an integer within 1..%d", USBPowerMaxPort)
	}
	port, err := strconv.Atoi(portText)
	if err != nil || port < 1 || port > USBPowerMaxPort {
		return "", 0, privFail("--expect-slot port must be an integer within 1..%d", USBPowerMaxPort)
	}
	return location, port, nil
}

// ValidateUSBPowerRequest validates --action and optional --delay.
func ValidateUSBPowerRequest(action string, delay *int64) (string, *int64, error) {
	valid := false
	for _, a := range USBPowerActions {
		if action == a {
			valid = true
			break
		}
	}
	if !valid {
		return "", nil, privFail("--action must be one of %s, got %q", strings.Join(USBPowerActions, "/"), action)
	}
	if delay == nil {
		return action, nil, nil
	}
	if action != "cycle" {
		return "", nil, privFail("--delay is only valid with --action cycle")
	}
	d := *delay
	if d < 1 || d > USBPowerMaxDelay {
		return "", nil, privFail("--delay must be within 1..%d, got %d", USBPowerMaxDelay, d)
	}
	return action, &d, nil
}

// decodeJSONStrict decodes a single JSON value using json.Number to preserve
// strict integer vs float distinction (matching Python's `type(x) is int`).
func decodeJSONStrict(raw []byte) (any, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var val any
	if err := dec.Decode(&val); err != nil {
		return nil, err
	}
	var trailing any
	if err := dec.Decode(&trailing); err != io.EOF {
		return nil, errors.New("unexpected trailing JSON content")
	}
	return val, nil
}

func strictJSONInt(v any) (int64, bool) {
	n, ok := v.(json.Number)
	if !ok {
		return 0, false
	}
	s := string(n)
	if !reStrictInt.MatchString(s) {
		return 0, false
	}
	parsed, err := strconv.ParseInt(s, 10, 64)
	if err != nil {
		return 0, false
	}
	return parsed, true
}

func decodeB64Payload(raw, label string) (string, error) {
	if raw == "" || len(raw) > MaxEnvPayloadBytes {
		return "", privFail("%s payload missing or too large", label)
	}
	decoded, err := base64.StdEncoding.DecodeString(raw)
	if err != nil {
		return "", privFail("%s payload is not valid base64/utf-8: %v", label, err)
	}
	if !utf8.Valid(decoded) {
		return "", privFail("%s payload is not valid base64/utf-8: invalid utf-8", label)
	}
	return string(decoded), nil
}

func b64URLDecodeNoPad(segment, label string) ([]byte, error) {
	if segment == "" || !reUSBNetB64URL.MatchString(segment) {
		return nil, privFail("%s is not valid base64url", label)
	}
	decoded, err := base64.RawURLEncoding.DecodeString(segment)
	if err != nil {
		return nil, privFail("%s base64url decode failed: %v", label, err)
	}
	return decoded, nil
}

func truncatePrefix(s string, max int) string {
	s = strings.TrimSpace(s)
	if len(s) <= max {
		return s
	}
	return s[:max]
}

func truncateTail(s string, max int) string {
	s = strings.TrimSpace(s)
	if len(s) <= max {
		return s
	}
	return s[len(s)-max:]
}

func splitEnvLines(body string) []string {
	if body == "" {
		return nil
	}
	var lines []string
	start := 0
	for i := 0; i < len(body); i++ {
		if body[i] == '\r' {
			lines = append(lines, body[start:i])
			if i+1 < len(body) && body[i+1] == '\n' {
				i++
			}
			start = i + 1
		} else if body[i] == '\n' {
			lines = append(lines, body[start:i])
			start = i + 1
		}
	}
	if start < len(body) {
		lines = append(lines, body[start:])
	}
	return lines
}

func exactKeysMatch(m map[string]any, want ...string) bool {
	if len(m) != len(want) {
		return false
	}
	for _, k := range want {
		if _, ok := m[k]; !ok {
			return false
		}
	}
	return true
}
