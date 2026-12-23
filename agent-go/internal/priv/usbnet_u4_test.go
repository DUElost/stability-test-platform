//go:build linux

package priv

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

type fakeIptablesState struct {
	t                *testing.T
	chains           map[string]map[string][][]string
	failAppend       func(table, chain string, rule []string) bool
	assertFailClosed bool
}

func newFakeIptablesState(t *testing.T) *fakeIptablesState {
	t.Helper()
	return &fakeIptablesState{
		t: t,
		chains: map[string]map[string][][]string{
			"filter": {
				"INPUT":       {},
				"FORWARD":     {},
				"DOCKER-USER": {},
			},
			"nat": {
				"POSTROUTING": {},
			},
		},
	}
}

func fakeIptablesRuleTarget(rule []string) string {
	for i := 0; i+1 < len(rule); i++ {
		if rule[i] == "-j" {
			return rule[i+1]
		}
	}
	return ""
}

func fakeIptablesTerminalDrop(rule []string) bool {
	return len(rule) == 2 && rule[0] == "-j" && rule[1] == "DROP"
}

func fakeIptablesRulesEqual(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

func (s *fakeIptablesState) chainReferenced(tbl map[string][][]string, chain string) bool {
	for _, rules := range tbl {
		for _, rule := range rules {
			if fakeIptablesRuleTarget(rule) == chain {
				return true
			}
		}
	}
	return false
}

// assertNoFailOpen treats any parent jump into a managed STP_USBNET_* chain
// as fail-open unless that chain ends with an unconditional terminal DROP.
func (s *fakeIptablesState) assertNoFailOpen(context string) {
	if !s.assertFailClosed {
		return
	}
	tbl := s.chains["filter"]
	for _, parent := range []string{"INPUT", "FORWARD", "DOCKER-USER"} {
		for _, rule := range tbl[parent] {
			target := fakeIptablesRuleTarget(rule)
			if !strings.HasPrefix(target, "STP_USBNET_") {
				continue
			}
			chainRules, exists := tbl[target]
			if !exists || len(chainRules) == 0 || !fakeIptablesTerminalDrop(chainRules[len(chainRules)-1]) {
				s.t.Fatalf(
					"%s: fail-open window: %s/%s jumps to %s without terminal DROP (rules=%v)",
					context, "filter", parent, target, chainRules,
				)
			}
		}
	}
}

func (s *fakeIptablesState) hook(spec CmdSpec) CmdResult {
	argv := spec.Argv
	if len(argv) < 6 || argv[1] != "-w" || argv[2] != "-t" {
		s.t.Fatalf("unexpected command in firewall simulator: %v", argv)
	}
	table, op := argv[3], argv[4]
	tbl := s.chains[table]
	if tbl == nil {
		tbl = map[string][][]string{}
		s.chains[table] = tbl
	}
	switch op {
	case "-L":
		_, exists := tbl[argv[5]]
		if exists {
			return CmdResult{ExitCode: 0}
		}
		return CmdResult{ExitCode: 1}
	case "-N":
		if _, exists := tbl[argv[5]]; exists {
			return CmdResult{ExitCode: 1, Stderr: "Chain already exists"}
		}
		tbl[argv[5]] = [][]string{}
	case "-F":
		if _, exists := tbl[argv[5]]; !exists {
			return CmdResult{ExitCode: 1, Stderr: "No chain"}
		}
		tbl[argv[5]] = [][]string{}
	case "-X":
		if _, exists := tbl[argv[5]]; !exists {
			return CmdResult{ExitCode: 1, Stderr: "No chain"}
		}
		if s.chainReferenced(tbl, argv[5]) {
			return CmdResult{ExitCode: 1, Stderr: "chain referenced"}
		}
		delete(tbl, argv[5])
	case "-A":
		chain := argv[5]
		rest := append([]string(nil), argv[6:]...)
		if s.failAppend != nil && s.failAppend(table, chain, rest) {
			return CmdResult{ExitCode: 1, Stderr: "injected -A failure"}
		}
		rules, exists := tbl[chain]
		if !exists {
			return CmdResult{ExitCode: 1, Stderr: "No chain"}
		}
		tbl[chain] = append(rules, rest)
	case "-I":
		parent := argv[5]
		rest := append([]string(nil), argv[7:]...)
		rules, exists := tbl[parent]
		if !exists {
			return CmdResult{ExitCode: 1, Stderr: "No chain"}
		}
		tbl[parent] = append([][]string{rest}, rules...)
	case "-C":
		parent := argv[5]
		rest := append([]string(nil), argv[6:]...)
		for _, rule := range tbl[parent] {
			if fakeIptablesRulesEqual(rule, rest) {
				return CmdResult{ExitCode: 0}
			}
		}
		return CmdResult{ExitCode: 1}
	case "-D":
		parent := argv[5]
		rest := append([]string(nil), argv[6:]...)
		rules := tbl[parent]
		for i, rule := range rules {
			if fakeIptablesRulesEqual(rule, rest) {
				tbl[parent] = append(rules[:i:i], rules[i+1:]...)
				return CmdResult{ExitCode: 0}
			}
		}
		return CmdResult{ExitCode: 1, Stderr: "No rule"}
	case "-E":
		oldName, newName := argv[5], argv[6]
		if _, exists := tbl[oldName]; !exists {
			return CmdResult{ExitCode: 1, Stderr: "No chain"}
		}
		if _, exists := tbl[newName]; exists {
			return CmdResult{ExitCode: 1, Stderr: "Chain already exists"}
		}
		tbl[newName] = tbl[oldName]
		delete(tbl, oldName)
		for _, rules := range tbl {
			for _, rule := range rules {
				for i := 0; i+1 < len(rule); i++ {
					if rule[i] == "-j" && rule[i+1] == oldName {
						rule[i+1] = newName
					}
				}
			}
		}
	default:
		s.t.Fatalf("unexpected iptables op: %v", argv)
	}
	s.assertNoFailOpen(strings.Join(argv, " "))
	return CmdResult{ExitCode: 0}
}

func TestUSBNetFirewallReinstallIsAtomicAndFailClosed(t *testing.T) {
	f := newUSBNetFixture(t, true)
	uconf, err := f.rt.loadUSBNetConf()
	if err != nil {
		t.Fatalf("loadUSBNetConf: %v", err)
	}
	profile := uconf.EgressProfiles["direct"]
	fake := newFakeIptablesState(t)
	fake.assertFailClosed = true
	f.cmdHook = fake.hook

	if err := f.rt.installUSBNetFirewall("direct", profile); err != nil {
		t.Fatalf("first install failed: %v", err)
	}
	// Idempotent rerun must never flush a live chain still referenced from
	// INPUT/FORWARD (old code issued `iptables -F` on the live chain, removing
	// its terminal DROP and opening a fail-open window).
	if err := f.rt.installUSBNetFirewall("direct", profile); err != nil {
		t.Fatalf("second install failed: %v", err)
	}
	fake.assertNoFailOpen("final state")

	for _, chain := range []string{"STP_USBNET_IN_DIRECT", "STP_USBNET_FWD_DIRECT"} {
		rules, ok := fake.chains["filter"][chain]
		if !ok || len(rules) == 0 || !fakeIptablesTerminalDrop(rules[len(rules)-1]) {
			t.Fatalf("live chain %s missing terminal DROP: %v", chain, rules)
		}
	}
	for chain := range fake.chains["filter"] {
		if strings.HasSuffix(chain, "_STG") {
			t.Fatalf("staging chain residue after successful rerun: %s", chain)
		}
	}
}

func TestUSBNetFirewallMidBuildFailureLeavesLiveChainClosed(t *testing.T) {
	f := newUSBNetFixture(t, true)
	uconf, err := f.rt.loadUSBNetConf()
	if err != nil {
		t.Fatalf("loadUSBNetConf: %v", err)
	}
	profile := uconf.EgressProfiles["direct"]
	fake := newFakeIptablesState(t)
	fake.assertFailClosed = true
	f.cmdHook = fake.hook

	if err := f.rt.installUSBNetFirewall("direct", profile); err != nil {
		t.Fatalf("initial install failed: %v", err)
	}
	liveInputBefore := append([][]string(nil), fake.chains["filter"]["STP_USBNET_IN_DIRECT"]...)
	liveFwdBefore := append([][]string(nil), fake.chains["filter"]["STP_USBNET_FWD_DIRECT"]...)

	fake.failAppend = func(_ string, _ string, rule []string) bool {
		return strings.Join(rule, " ") == "-i br-stpusb-dir -d 169.254.0.0/16 -j DROP"
	}
	if err := f.rt.installUSBNetFirewall("direct", profile); err == nil {
		t.Fatal("expected injected -A failure to abort reinstall")
	}
	fake.failAppend = nil
	fake.assertNoFailOpen("after failed reinstall")

	if len(fake.chains["filter"]["STP_USBNET_IN_DIRECT"]) != len(liveInputBefore) {
		t.Fatalf("INPUT live chain mutated after failed reinstall: %v", fake.chains["filter"]["STP_USBNET_IN_DIRECT"])
	}
	if len(fake.chains["filter"]["STP_USBNET_FWD_DIRECT"]) != len(liveFwdBefore) {
		t.Fatalf("FORWARD live chain mutated after failed reinstall: %v", fake.chains["filter"]["STP_USBNET_FWD_DIRECT"])
	}
	for chain := range fake.chains["filter"] {
		if strings.HasSuffix(chain, "_STG") {
			t.Fatalf("staging chain residue after failed reinstall: %s", chain)
		}
	}
	for _, parent := range []string{"INPUT", "FORWARD"} {
		referenced := false
		for _, rule := range fake.chains["filter"][parent] {
			if strings.HasPrefix(fakeIptablesRuleTarget(rule), "STP_USBNET_") {
				referenced = true
			}
		}
		if !referenced {
			t.Fatalf("failed reinstall dropped %s jump to managed chain", parent)
		}
	}
}

func TestUSBNetFirewallResumesInterruptedSwapAndAppliesCurrentRules(t *testing.T) {
	f := newUSBNetFixture(t, true)
	uconf, err := f.rt.loadUSBNetConf()
	if err != nil {
		t.Fatalf("loadUSBNetConf: %v", err)
	}
	profile := uconf.EgressProfiles["direct"]
	fake := newFakeIptablesState(t)
	fake.assertFailClosed = true
	f.cmdHook = fake.hook

	if err := f.rt.installUSBNetFirewall("direct", profile); err != nil {
		t.Fatalf("initial install failed: %v", err)
	}
	expectedInputRules := append([][]string(nil), fake.chains["filter"]["STP_USBNET_IN_DIRECT"]...)

	// Simulate a crash after the staging jump was inserted but before the old
	// live jump was removed: staging holds a complete (older) rule set.
	fake.chains["filter"]["STP_USBNET_IN_DIRECT_STG"] = [][]string{{"-j", "DROP"}}
	fake.chains["filter"]["INPUT"] = append(
		[][]string{{"-i", "br-stpusb-dir", "-j", "STP_USBNET_IN_DIRECT_STG"}},
		fake.chains["filter"]["INPUT"]...,
	)
	if err := f.rt.installUSBNetFirewall("direct", profile); err != nil {
		t.Fatalf("resumed install failed: %v", err)
	}
	fake.assertNoFailOpen("after resumed install")

	gotInputRules := fake.chains["filter"]["STP_USBNET_IN_DIRECT"]
	if len(gotInputRules) != len(expectedInputRules) {
		t.Fatalf("resumed install kept stale staging rules: got %v, want %v", gotInputRules, expectedInputRules)
	}
	for chain := range fake.chains["filter"] {
		if strings.HasSuffix(chain, "_STG") {
			t.Fatalf("staging chain residue after resumed install: %s", chain)
		}
	}
	for _, rule := range fake.chains["filter"]["INPUT"] {
		if strings.HasSuffix(fakeIptablesRuleTarget(rule), "_STG") {
			t.Fatalf("stale staging jump left in INPUT: %v", rule)
		}
	}
}

func TestUSBNetFirewallDisablesIPv6OnManagedBridge(t *testing.T) {
	f := newUSBNetFixture(t, true)
	uconf, err := f.rt.loadUSBNetConf()
	if err != nil {
		t.Fatalf("loadUSBNetConf: %v", err)
	}
	profile := uconf.EgressProfiles["direct"]
	fake := newFakeIptablesState(t)
	f.cmdHook = fake.hook

	if err := f.rt.installUSBNetFirewall("direct", profile); err != nil {
		t.Fatalf("install failed: %v", err)
	}
	path := filepath.Join(f.rt.IPv6SysctlBase, profile.Bridge, "disable_ipv6")
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read %s: %v", path, err)
	}
	if strings.TrimSpace(string(data)) != "1" {
		t.Fatalf("expected %s to disable IPv6 (1), got %q", path, string(data))
	}
}

func TestUSBNetFirewallFailsClosedWhenIPv6SysctlMissing(t *testing.T) {
	f := newUSBNetFixture(t, true)
	uconf, err := f.rt.loadUSBNetConf()
	if err != nil {
		t.Fatalf("loadUSBNetConf: %v", err)
	}
	profile := uconf.EgressProfiles["direct"]
	if err := os.Remove(filepath.Join(f.rt.IPv6SysctlBase, profile.Bridge, "disable_ipv6")); err != nil {
		t.Fatal(err)
	}
	fake := newFakeIptablesState(t)
	f.cmdHook = fake.hook

	if err := f.rt.installUSBNetFirewall("direct", profile); err == nil {
		t.Fatal("expected missing IPv6 sysctl entry to abort install")
	}
	for chain := range fake.chains["filter"] {
		if strings.HasPrefix(chain, "STP_USBNET_") {
			t.Fatalf("unexpected firewall chain installed after IPv6 sysctl failure: %s", chain)
		}
	}
}

func writeUSBNetConfDoc(t *testing.T, f *usbnetTestFixture, allowed []string, profiles map[string]any) {
	t.Helper()
	doc := map[string]any{
		"usbnet_enabled":              true,
		"host_id":                     "host-lab-01",
		"control_plane_verify_pubkey": f.spkiPEM(),
		"allowed_usb_ports":           []string{"1-1.2"},
		"allowed_egresses":            allowed,
		"usbnet_max_devices":          2,
		"egress_profiles":             profiles,
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(f.rt.USBNetConfPath, raw, 0o644); err != nil {
		t.Fatalf("write usbnet conf: %v", err)
	}
}

func usbnetTestProfileDoc(bridge, subnet string, uplink any) map[string]any {
	return map[string]any{
		"bridge":            bridge,
		"subnet_cidr":       subnet,
		"upstream_dns":      []string{"223.5.5.5"},
		"uplink_iface":      uplink,
		"local_dns_forward": false,
		"vpn_gateway_ips":   []string{},
	}
}

func TestUSBNetConfRejectsNonRFC1918AndOverlappingSubnets(t *testing.T) {
	f := newUSBNetFixture(t, true)
	cases := []struct {
		name     string
		allowed  []string
		profiles map[string]any
	}{
		{
			name:    "documentation_range",
			allowed: []string{"direct"},
			profiles: map[string]any{
				"direct": usbnetTestProfileDoc("br-stpusb-dir", "192.0.2.0/24", "eth0"),
			},
		},
		{
			name:    "benchmark_range",
			allowed: []string{"direct"},
			profiles: map[string]any{
				"direct": usbnetTestProfileDoc("br-stpusb-dir", "198.18.0.0/24", "eth0"),
			},
		},
		{
			name:    "class_e_reserved",
			allowed: []string{"direct"},
			profiles: map[string]any{
				"direct": usbnetTestProfileDoc("br-stpusb-dir", "240.0.0.0/16", "eth0"),
			},
		},
		{
			name:    "broadcast_range",
			allowed: []string{"direct"},
			profiles: map[string]any{
				"direct": usbnetTestProfileDoc("br-stpusb-dir", "255.255.255.0/24", "eth0"),
			},
		},
		{
			name:    "overlapping_direct_vpn",
			allowed: []string{"direct", "vpn"},
			profiles: map[string]any{
				"direct": usbnetTestProfileDoc("br-stpusb-dir", "10.200.0.0/22", "eth0"),
				"vpn":    usbnetTestProfileDoc("br-stpusb-vpn", "10.200.2.0/24", "tun0"),
			},
		},
	}
	for _, tc := range cases {
		writeUSBNetConfDoc(t, f, tc.allowed, tc.profiles)
		if _, err := f.rt.loadUSBNetConf(); err == nil {
			t.Errorf("%s: expected usbnet conf rejection for subnet_cidr", tc.name)
		}
	}

	// Disjoint RFC 1918 profiles remain valid.
	writeUSBNetConfDoc(t, f, []string{"direct", "vpn"}, map[string]any{
		"direct": usbnetTestProfileDoc("br-stpusb-dir", "10.200.0.0/22", "eth0"),
		"vpn":    usbnetTestProfileDoc("br-stpusb-vpn", "10.200.4.0/22", "tun0"),
	})
	if _, err := f.rt.loadUSBNetConf(); err != nil {
		t.Fatalf("valid disjoint RFC 1918 profiles rejected: %v", err)
	}
}

func TestUSBNetUnicastRejectsReservedAndBroadcast(t *testing.T) {
	for _, addr := range []string{"240.0.0.1", "255.255.255.255"} {
		if _, err := validateIPv4Unicast(addr, "upstream_dns"); err == nil {
			t.Errorf("expected reserved/broadcast address %s to be rejected", addr)
		}
	}
	for _, addr := range []string{"223.5.5.5", "198.51.100.53", "192.168.1.10"} {
		if _, err := validateIPv4Unicast(addr, "upstream_dns"); err != nil {
			t.Errorf("expected plain IPv4 unicast %s accepted, got %v", addr, err)
		}
	}
}

type usbnetEgressVectors struct {
	SubnetCIDRCases []struct {
		CIDR  string `json:"cidr"`
		Valid bool   `json:"valid"`
	} `json:"subnet_cidr_cases"`
	UnicastCases []struct {
		Address string `json:"address"`
		Valid   bool   `json:"valid"`
	} `json:"unicast_cases"`
	EgressOverlapCases []struct {
		Profiles map[string]string `json:"profiles"`
		Valid    bool              `json:"valid"`
	} `json:"egress_overlap_cases"`
}

func TestUSBNetEgressContractVectorsMatchSharedJSON(t *testing.T) {
	vectorPath := filepath.Join("..", "..", "..", "backend", "agent", "contracts", "usb_net_egress_vectors.json")
	raw, err := os.ReadFile(vectorPath)
	if err != nil {
		t.Fatalf("read shared vectors %s: %v", vectorPath, err)
	}
	var vectors usbnetEgressVectors
	if err := json.Unmarshal(raw, &vectors); err != nil {
		t.Fatalf("parse shared vectors: %v", err)
	}
	if len(vectors.SubnetCIDRCases) == 0 || len(vectors.UnicastCases) == 0 || len(vectors.EgressOverlapCases) == 0 {
		t.Fatalf("shared vector file has empty section: %+v", vectors)
	}
	for _, tc := range vectors.SubnetCIDRCases {
		_, err := validateUSBNetSubnetCIDR(tc.CIDR)
		if got := err == nil; got != tc.Valid {
			t.Errorf("subnet_cidr %q: valid=%v, want %v (err=%v)", tc.CIDR, got, tc.Valid, err)
		}
	}
	for _, tc := range vectors.UnicastCases {
		_, err := validateIPv4Unicast(tc.Address, "vector")
		if got := err == nil; got != tc.Valid {
			t.Errorf("unicast %q: valid=%v, want %v (err=%v)", tc.Address, got, tc.Valid, err)
		}
	}
	for _, tc := range vectors.EgressOverlapCases {
		err := validateUSBNetSubnetsDisjoint(tc.Profiles)
		if got := err == nil; got != tc.Valid {
			t.Errorf("egress overlap %v: valid=%v, want %v (err=%v)", tc.Profiles, got, tc.Valid, err)
		}
	}
}
