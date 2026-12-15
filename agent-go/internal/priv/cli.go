//go:build linux

package priv

import (
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"
)

type flagKind int

const (
	flagString flagKind = iota
	flagInt
	flagBool
)

type flagSpec struct {
	name       string // long option without leading "--", e.g. "since-epoch"
	kind       flagKind
	required   bool
	defaultStr string
	choices    []string
	mutexGroup string // non-empty for mutually exclusive flags
}

type subcommandSpec struct {
	name          string
	help          string
	flags         []flagSpec
	requiredMutex string // if non-empty, exactly one flag in this mutexGroup is required
}

type parsedArgs struct {
	command string
	strs    map[string]string
	ints    map[string]int64
	bools   map[string]bool
	present map[string]bool
}

func (p *parsedArgs) getString(name string) string {
	return p.strs[name]
}

func (p *parsedArgs) getOptionalString(name string) *string {
	if !p.present[name] {
		return nil
	}
	v := p.strs[name]
	return &v
}

func (p *parsedArgs) getInt(name string) int64 {
	return p.ints[name]
}

func (p *parsedArgs) getOptionalInt(name string) *int64 {
	if !p.present[name] {
		return nil
	}
	v := p.ints[name]
	return &v
}

func (p *parsedArgs) getBool(name string) bool {
	return p.bools[name]
}

// SubcommandContract defines the representative real argv for every supported
// subcommand, verified bidirectionally by selftest (ADR-0037 / #2011).
var SubcommandContract = map[string][]string{
	"selftest":     {},
	"capabilities": {},
	"bootstrap": {
		"--install-dir", "/opt/stability-test-agent",
		"--user", "android", "--group", "android",
		"--service", "stability-test-agent",
	},
	"apply-code":     {"--staged", "/tmp/staged"},
	"install-schema": {"--file", "/tmp/staged/pipeline_schema.json"},
	"write-version":  {"--version", "deadbeef"},
	"write-digest":   {"--digest", "sha256:" + strings.Repeat("0", 64)},
	"sync-env": {
		"--secret-b64", "AA==", "--overrides-b64", "AA==", "--path-keys-b64", "AA==",
		"--retired-keys-b64", "AA==",
	},
	"deps-marker":      {"--sha", strings.Repeat("0", 64)},
	"fix-ownership":    {},
	"restart":          {},
	"ensure-udev-rule": {},
	"usb-authorized":   {"--port", "1-5.3.1", "--value", "0"},
	"read-kernel-log":  {"--since-epoch", "1555555555"},
	"usb-power": {
		"--serial", "ABC123", "--expect-slot", "1-1.4:3",
		"--action", "cycle", "--delay", "12",
	},
	"xhci-rebind":          {},
	"usbnet-ensure-bridge": {"--egress", "direct"},
	"usbnet-attach": {
		"--grant", "eyJ0ZXN0IjoxfQ." + strings.Repeat("A", 86),
		"--iface", "usb0",
		"--expect-devpath", "1-1.2",
	},
	"usbnet-detach": {
		"--session-id", "sess-1",
		"--generation", "1",
		"--expect-iface", "usb0",
		"--expect-devpath", "1-1.2",
	},
	"usbnet-revoke": {
		"--session-id", "sess-1",
		"--generation", "1",
		"--serial", "MTK0001",
	},
	"usbnet-teardown": {"--egress", "direct", "--force"},
	"usbnet-status":   {},
}

// ExtraCapabilities lists parameter-level capability tokens printed after the
// sorted subcommand names by `capabilities` (#3356 / #3892 / #4212).
var ExtraCapabilities = []string{
	"sync-env/retired-keys",
	"usb-power/expect-slot",
	"usbnet",
	"usbnet/grant-v1",
}

// buildSubcommands constructs the strict parser schema for all 22 subcommands.
func buildSubcommands() map[string]*subcommandSpec {
	specs := []*subcommandSpec{
		{
			name: "selftest",
			help: "check wrapper/config integrity",
		},
		{
			name: "capabilities",
			help: "print supported subcommands (one per line)",
		},
		{
			name: "bootstrap",
			help: "write conf + sudoers (install time)",
			flags: []flagSpec{
				{name: "install-dir", kind: flagString, required: true},
				{name: "user", kind: flagString, required: true},
				{name: "group", kind: flagString, required: true},
				{name: "service", kind: flagString, required: true},
			},
		},
		{
			name: "apply-code",
			help: "sync staged agent tree into install dir",
			flags: []flagSpec{
				{name: "staged", kind: flagString, required: true},
			},
		},
		{
			name: "install-schema",
			help: "install pipeline schema",
			flags: []flagSpec{
				{name: "file", kind: flagString, required: true},
			},
		},
		{
			name: "write-version",
			help: "write agent/VERSION",
			flags: []flagSpec{
				{name: "version", kind: flagString, defaultStr: ""},
			},
		},
		{
			name: "write-digest",
			help: "write agent/ARTIFACT_DIGEST (ADR-0040)",
			flags: []flagSpec{
				{name: "digest", kind: flagString, defaultStr: ""},
			},
		},
		{
			name: "sync-env",
			help: "update .env secret/overrides",
			flags: []flagSpec{
				{name: "secret-b64", kind: flagString, defaultStr: ""},
				{name: "overrides-b64", kind: flagString, defaultStr: ""},
				{name: "path-keys-b64", kind: flagString, defaultStr: ""},
				{name: "retired-keys-b64", kind: flagString, defaultStr: ""},
			},
		},
		{
			name: "deps-marker",
			help: "write deps installed sha marker",
			flags: []flagSpec{
				{name: "sha", kind: flagString, required: true},
			},
		},
		{
			name: "fix-ownership",
			help: "restore install dir ownership",
		},
		{
			name: "restart",
			help: "restart the agent service",
		},
		{
			name: "ensure-udev-rule",
			help: "ensure the fixed MTK ttyACM udev rule and reload (ADR-0037 D5)",
		},
		{
			name: "usb-authorized",
			help: "toggle sysfs authorized for an MTK USB port (ADR-0037 D5)",
			flags: []flagSpec{
				{name: "port", kind: flagString, required: true},
				{name: "value", kind: flagString, required: true, choices: []string{"0", "1"}},
			},
		},
		{
			name:          "read-kernel-log",
			help:          "read the kernel log (journalctl -k) with a fixed argv (ADR-0037 D7)",
			requiredMutex: "window",
			flags: []flagSpec{
				{name: "boot", kind: flagBool, mutexGroup: "window"},
				{name: "since-epoch", kind: flagInt, mutexGroup: "window"},
				{name: "lines", kind: flagInt},
			},
		},
		{
			name: "usb-power",
			help: "power a registered USB hub slot on/off by device serial (ADR-0037 D8)",
			flags: []flagSpec{
				{name: "serial", kind: flagString, required: true},
				{name: "expect-slot", kind: flagString, required: true},
				{name: "action", kind: flagString, required: true, choices: USBPowerActions},
				{name: "delay", kind: flagInt},
			},
		},
		{
			name: "xhci-rebind",
			help: "unbind and rebind bound xhci_hcd PCI controllers without target args (ADR-0037 D9)",
		},
		{
			name: "usbnet-ensure-bridge",
			help: "ensure managed USB-net bridge, isolation chains, and DHCP-only dnsmasq (ADR-0037 D10)",
			flags: []flagSpec{
				{name: "egress", kind: flagString, required: true, choices: USBNetAllowedEgressChoices},
			},
		},
		{
			name: "usbnet-attach",
			help: "verify signed usbnet_grant and attach USB gadget iface with L2 isolation (ADR-0037 D10)",
			flags: []flagSpec{
				{name: "grant", kind: flagString, required: true},
				{name: "iface", kind: flagString, required: true},
				{name: "expect-devpath", kind: flagString, required: true},
			},
		},
		{
			name: "usbnet-detach",
			help: "safely detach a tracked USB-net session binding without requiring grant TTL (ADR-0037 D10)",
			flags: []flagSpec{
				{name: "session-id", kind: flagString, required: true},
				{name: "generation", kind: flagInt, required: true},
				{name: "expect-iface", kind: flagString},
				{name: "expect-devpath", kind: flagString},
			},
		},
		{
			name: "usbnet-revoke",
			help: "revoke a USB-net session and advance per-serial generation watermark (ADR-0037 D10)",
			flags: []flagSpec{
				{name: "session-id", kind: flagString, required: true},
				{name: "generation", kind: flagInt, required: true},
				{name: "serial", kind: flagString, required: true},
			},
		},
		{
			name: "usbnet-teardown",
			help: "tear down managed USB-net bridge, dnsmasq, and isolation chains with zero residue (ADR-0037 D10)",
			flags: []flagSpec{
				{name: "egress", kind: flagString, required: true, choices: USBNetAllowedEgressChoices},
				{name: "force", kind: flagBool},
			},
		},
		{
			name: "usbnet-status",
			help: "read-only USB-net authorization, bindings, revocation summary, and dnsmasq health (ADR-0037 D10)",
		},
	}
	out := make(map[string]*subcommandSpec, len(specs))
	for _, sp := range specs {
		out[sp.name] = sp
	}
	return out
}

var errHelpRequested = errors.New("help requested")

// parseCLI strictly parses argv with allow_abbrev=False semantics:
// - exact `--flag` names only (no prefix abbreviations, no single-dash long flags),
// - no unknown flags or trailing positional arguments,
// - strict choices, required flags, integer syntax, and mutually exclusive groups.
func parseCLI(specs map[string]*subcommandSpec, argv []string) (*parsedArgs, error) {
	if len(argv) == 0 {
		return nil, errors.New("no subcommand provided")
	}
	cmd := argv[0]
	if cmd == "-h" || cmd == "--help" {
		return nil, errHelpRequested
	}
	spec, ok := specs[cmd]
	if !ok {
		return nil, fmt.Errorf("invalid choice: %q", cmd)
	}

	flagByName := make(map[string]flagSpec, len(spec.flags))
	res := &parsedArgs{
		command: cmd,
		strs:    make(map[string]string),
		ints:    make(map[string]int64),
		bools:   make(map[string]bool),
		present: make(map[string]bool),
	}
	for _, f := range spec.flags {
		flagByName[f.name] = f
		if f.kind == flagString {
			res.strs[f.name] = f.defaultStr
		}
	}

	mutexSeen := make(map[string]string)
	rest := argv[1:]
	for i := 0; i < len(rest); i++ {
		tok := rest[i]
		if tok == "-h" || tok == "--help" {
			return &parsedArgs{command: cmd}, errHelpRequested
		}
		if !strings.HasPrefix(tok, "--") || len(tok) <= 2 {
			return nil, fmt.Errorf("unrecognized arguments: %s", tok)
		}
		rawOpt := tok[2:]
		name := rawOpt
		hasEq := false
		eqVal := ""
		if idx := strings.IndexByte(rawOpt, '='); idx >= 0 {
			name = rawOpt[:idx]
			eqVal = rawOpt[idx+1:]
			hasEq = true
		}
		fspec, known := flagByName[name]
		if !known {
			return nil, fmt.Errorf("unrecognized arguments: --%s", name)
		}
		if fspec.mutexGroup != "" {
			if prev, exists := mutexSeen[fspec.mutexGroup]; exists && prev != name {
				return nil, fmt.Errorf("argument --%s: not allowed with argument --%s", name, prev)
			}
			mutexSeen[fspec.mutexGroup] = name
		}

		switch fspec.kind {
		case flagBool:
			if hasEq {
				return nil, fmt.Errorf("argument --%s: ignored explicit argument %q", name, eqVal)
			}
			res.bools[name] = true
			res.present[name] = true
		case flagString:
			var val string
			if hasEq {
				val = eqVal
			} else {
				if i+1 >= len(rest) {
					return nil, fmt.Errorf("argument --%s: expected one argument", name)
				}
				i++
				val = rest[i]
			}
			if len(fspec.choices) > 0 && !containsStr(fspec.choices, val) {
				return nil, fmt.Errorf("argument --%s: invalid choice: %q (choose from %s)", name, val, strings.Join(fspec.choices, ", "))
			}
			res.strs[name] = val
			res.present[name] = true
		case flagInt:
			var rawVal string
			if hasEq {
				rawVal = eqVal
			} else {
				if i+1 >= len(rest) {
					return nil, fmt.Errorf("argument --%s: expected one argument", name)
				}
				i++
				rawVal = rest[i]
			}
			if !reStrictInt.MatchString(rawVal) {
				return nil, fmt.Errorf("argument --%s: invalid int value: %q", name, rawVal)
			}
			parsedInt, err := strconv.ParseInt(rawVal, 10, 64)
			if err != nil {
				return nil, fmt.Errorf("argument --%s: invalid int value: %q", name, rawVal)
			}
			res.ints[name] = parsedInt
			res.present[name] = true
		}
	}

	for _, f := range spec.flags {
		if f.required && !res.present[f.name] {
			return nil, fmt.Errorf("the following arguments are required: --%s", f.name)
		}
	}
	if spec.requiredMutex != "" {
		if _, ok := mutexSeen[spec.requiredMutex]; !ok {
			var names []string
			for _, f := range spec.flags {
				if f.mutexGroup == spec.requiredMutex {
					names = append(names, "--"+f.name)
				}
			}
			return nil, fmt.Errorf("one of the arguments %s is required", strings.Join(names, " "))
		}
	}
	return res, nil
}

func containsStr(slice []string, target string) bool {
	for _, s := range slice {
		if s == target {
			return true
		}
	}
	return false
}

// ValidateParserContract checks bidirectional parity between registered
// subcommands and SubcommandContract by parsing every contract argv (ADR-0037 / #2011).
func ValidateParserContract() []string {
	return validateParserContractFor(buildSubcommands(), SubcommandContract)
}

func validateParserContractFor(specs map[string]*subcommandSpec, contract map[string][]string) []string {
	var problems []string
	registered := make([]string, 0, len(specs))
	for name := range specs {
		registered = append(registered, name)
	}
	sort.Strings(registered)
	for _, cmd := range registered {
		if _, ok := contract[cmd]; !ok {
			problems = append(problems, fmt.Sprintf("subcommand %s not covered by contract table", cmd))
		}
	}
	contractNames := make([]string, 0, len(contract))
	for name := range contract {
		contractNames = append(contractNames, name)
	}
	sort.Strings(contractNames)
	for _, cmd := range contractNames {
		spec, ok := specs[cmd]
		if !ok {
			problems = append(problems, fmt.Sprintf("contract entry %s missing from parser", cmd))
			continue
		}
		argv := append([]string{cmd}, contract[cmd]...)
		ns, err := parseCLI(specs, argv)
		if err != nil {
			problems = append(problems, fmt.Sprintf("subcommand %s rejected contract argv: %s", cmd, truncatePrefix(err.Error(), 200)))
			continue
		}
		if ns.command != cmd {
			problems = append(problems, fmt.Sprintf("subcommand %s parsed to command=%q", cmd, ns.command))
			continue
		}
		flagSet := make(map[string]bool, len(spec.flags))
		for _, f := range spec.flags {
			flagSet[f.name] = true
		}
		for _, opt := range contract[cmd] {
			if !strings.HasPrefix(opt, "--") {
				continue
			}
			name := strings.TrimPrefix(opt, "--")
			if !flagSet[name] {
				problems = append(problems, fmt.Sprintf("subcommand %s does not wire %s", cmd, opt))
			}
		}
	}
	return problems
}

// Capabilities returns the exact ordered list of lines emitted by the
// `capabilities` subcommand: sorted subcommand names followed by ExtraCapabilities.
func Capabilities() []string {
	cmds := make([]string, 0, len(SubcommandContract)+len(ExtraCapabilities))
	for cmd := range SubcommandContract {
		cmds = append(cmds, cmd)
	}
	sort.Strings(cmds)
	cmds = append(cmds, ExtraCapabilities...)
	return cmds
}

func printUsage(rt *Runtime, specs map[string]*subcommandSpec, cmd string) {
	if cmd != "" {
		if sp, ok := specs[cmd]; ok {
			fmt.Fprintf(rt.Stdout, "usage: stp-agent-priv %s [options]\n\n%s\n", sp.name, sp.help)
			return
		}
	}
	names := make([]string, 0, len(specs))
	for name := range specs {
		names = append(names, name)
	}
	sort.Strings(names)
	fmt.Fprintf(rt.Stdout, "usage: stp-agent-priv {%s} ...\n", strings.Join(names, ","))
}

// Run executes the stp-agent-priv CLI against rt and returns the exact exit
// code: 0 (success), 1 (selftest failure), 2 (validation/security/disabled
// rejection), or 3 (runtime execution failure with structured stderr marker).
func Run(rt *Runtime, argv []string) (exitCode int) {
	if rt == nil {
		rt = DefaultRuntime()
	}
	defer func() {
		if r := recover(); r != nil {
			fmt.Fprintf(rt.Stderr, "STP_AGENT_PRIV_ERROR: unexpected: %v\n", r)
			exitCode = 2
		}
	}()
	specs := buildSubcommands()
	args, err := parseCLI(specs, argv)
	if err != nil {
		if errors.Is(err, errHelpRequested) {
			cmd := ""
			if args != nil {
				cmd = args.command
			}
			printUsage(rt, specs, cmd)
			return 0
		}
		if len(argv) == 0 {
			printUsage(rt, specs, "")
			return 2
		}
		fmt.Fprintf(rt.Stderr, "stp-agent-priv: error: %s\n", err.Error())
		return 2
	}

	var conf *Conf
	if args.command != "bootstrap" {
		var confErr error
		conf, confErr = rt.loadConf(rt.confPath())
		if confErr != nil {
			if args.command == "selftest" {
				fmt.Fprintf(rt.Stdout, "STP_AGENT_PRIV_SELFTEST_FAIL: %s\n", confErr.Error())
				return 1
			}
			fmt.Fprintf(rt.Stderr, "STP_AGENT_PRIV_ERROR: %s\n", confErr.Error())
			return 2
		}
	}

	var rc int
	var runErr error
	switch args.command {
	case "selftest":
		rc, runErr = cmdSelftest(rt, args, conf)
	case "capabilities":
		rc, runErr = cmdCapabilities(rt, args, conf)
	case "bootstrap":
		rc, runErr = cmdBootstrap(rt, args, conf)
	case "apply-code":
		rc, runErr = cmdApplyCode(rt, args, conf)
	case "install-schema":
		rc, runErr = cmdInstallSchema(rt, args, conf)
	case "write-version":
		rc, runErr = cmdWriteVersion(rt, args, conf)
	case "write-digest":
		rc, runErr = cmdWriteDigest(rt, args, conf)
	case "sync-env":
		rc, runErr = cmdSyncEnv(rt, args, conf)
	case "deps-marker":
		rc, runErr = cmdDepsMarker(rt, args, conf)
	case "fix-ownership":
		rc, runErr = cmdFixOwnership(rt, args, conf)
	case "restart":
		rc, runErr = cmdRestart(rt, args, conf)
	case "ensure-udev-rule":
		rc, runErr = cmdEnsureUdevRule(rt, args, conf)
	case "usb-authorized":
		rc, runErr = cmdUSBAuthorized(rt, args, conf)
	case "read-kernel-log":
		rc, runErr = cmdReadKernelLog(rt, args, conf)
	case "usb-power":
		rc, runErr = cmdUSBPower(rt, args, conf)
	case "xhci-rebind":
		rc, runErr = cmdXHCIRebind(rt, args, conf)
	case "usbnet-ensure-bridge":
		rc, runErr = cmdUSBNetEnsureBridge(rt, args, conf)
	case "usbnet-attach":
		rc, runErr = cmdUSBNetAttach(rt, args, conf)
	case "usbnet-detach":
		rc, runErr = cmdUSBNetDetach(rt, args, conf)
	case "usbnet-revoke":
		rc, runErr = cmdUSBNetRevoke(rt, args, conf)
	case "usbnet-teardown":
		rc, runErr = cmdUSBNetTeardown(rt, args, conf)
	case "usbnet-status":
		rc, runErr = cmdUSBNetStatus(rt, args, conf)
	default:
		fmt.Fprintf(rt.Stderr, "STP_AGENT_PRIV_ERROR: unknown command: %s\n", args.command)
		return 2
	}

	if runErr != nil {
		var disabledErr *USBNetDisabledError
		if errors.As(runErr, &disabledErr) {
			fmt.Fprintf(rt.Stderr, "%s: %s\n", USBNetMarkerDisabled, disabledErr.Msg)
			return 2
		}
		var pErr *PrivError
		if errors.As(runErr, &pErr) {
			fmt.Fprintf(rt.Stderr, "STP_AGENT_PRIV_ERROR: %s\n", pErr.Msg)
			return 2
		}
		fmt.Fprintf(rt.Stderr, "STP_AGENT_PRIV_ERROR: unexpected: %s\n", runErr.Error())
		return 2
	}
	return rc
}
