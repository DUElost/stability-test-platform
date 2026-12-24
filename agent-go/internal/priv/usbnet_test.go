//go:build linux

package priv

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

type usbnetTestFixture struct {
	*testHarness
	pub         ed25519.PublicKey
	priv        ed25519.PrivateKey
	now         int64
	sysDevices  string
	netSysfs    string
	driversRoot string
	ipForward   string
	procRoute   string
	procRoot    string
}

func newUSBNetFixture(t *testing.T, enabled bool) *usbnetTestFixture {
	t.Helper()
	h := newTestHarness(t)
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatalf("ed25519.GenerateKey: %v", err)
	}
	now := int64(1750000000)

	confDir := filepath.Join(h.root, "etc")
	runParent := filepath.Join(h.root, "run")
	sysDevices := filepath.Join(h.root, "sys", "devices")
	netSysfs := filepath.Join(h.root, "sys", "class", "net")
	driversRoot := filepath.Join(h.root, "sys", "bus", "usb", "drivers")
	procRoot := filepath.Join(h.root, "proc")
	for _, d := range []string{
		confDir, runParent, sysDevices, netSysfs, procRoot,
		filepath.Join(driversRoot, "rndis_host"),
		filepath.Join(driversRoot, "cdc_ncm"),
		filepath.Join(driversRoot, "asix"),
	} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	ipForward := filepath.Join(h.root, "ip_forward")
	_ = os.WriteFile(ipForward, []byte("0\n"), 0o644)
	ipv6Sysctl := filepath.Join(h.root, "proc-sys-net-ipv6-conf")
	for _, bridge := range []string{"br-stpusb-dir", "br-stpusb-vpn"} {
		bridgeDir := filepath.Join(ipv6Sysctl, bridge)
		if err := os.MkdirAll(bridgeDir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(bridgeDir, "disable_ipv6"), []byte("0\n"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	procRoute := filepath.Join(h.root, "proc_net_route")
	_ = os.WriteFile(procRoute, []byte("Iface\tDestination\tGateway\tFlags\neth0\t00000000\t0100000A\t0003\n"), 0o644)

	f := &usbnetTestFixture{
		testHarness: h,
		pub:         pub,
		priv:        priv,
		now:         now,
		sysDevices:  sysDevices,
		netSysfs:    netSysfs,
		driversRoot: driversRoot,
		ipForward:   ipForward,
		procRoute:   procRoute,
		procRoot:    procRoot,
	}

	h.rt.Now = func() time.Time { return time.Unix(f.now, 0) }
	h.rt.SysfsDevicesRoot = sysDevices
	h.rt.NetSysfsBase = netSysfs
	h.rt.USBDriversSysfs = driversRoot
	h.rt.USBNetConfPath = filepath.Join(confDir, "stp-usbnet.conf")
	h.rt.USBNetRunDir = filepath.Join(runParent, "stp-agent-priv")
	h.rt.IPForwardPath = ipForward
	h.rt.IPv6SysctlBase = ipv6Sysctl
	h.rt.ProcNetRoute = procRoute
	h.rt.ProcRoot = procRoot

	f.writeUSBNetConf(enabled)
	return f
}

func (f *usbnetTestFixture) spkiPEM() string {
	der := append(append([]byte(nil), ed25519SPKIPrefix...), f.pub...)
	return "-----BEGIN PUBLIC KEY-----\n" + base64.StdEncoding.EncodeToString(der) + "\n-----END PUBLIC KEY-----\n"
}

func (f *usbnetTestFixture) writeUSBNetConf(enabled bool) {
	doc := map[string]any{
		"usbnet_enabled":              enabled,
		"host_id":                     "host-lab-01",
		"control_plane_verify_pubkey": f.spkiPEM(),
		"allowed_usb_ports":           []string{"1-1.2", "1-1.3"},
		"allowed_egresses":            []string{"direct", "vpn"},
		"usbnet_max_devices":          2,
		"egress_profiles": map[string]any{
			"direct": map[string]any{
				"bridge":            "br-stpusb-dir",
				"subnet_cidr":       "10.200.1.0/24",
				"upstream_dns":      []string{"198.51.100.53"},
				"uplink_iface":      "eth0",
				"local_dns_forward": false,
				"vpn_gateway_ips":   []string{},
			},
			"vpn": map[string]any{
				"bridge":            "br-stpusb-vpn",
				"subnet_cidr":       "10.200.2.0/24",
				"upstream_dns":      []string{"203.0.113.53"},
				"uplink_iface":      "tun0",
				"local_dns_forward": true,
				"vpn_gateway_ips":   []string{"198.51.100.10"},
			},
		},
	}
	raw, _ := json.Marshal(doc)
	if err := os.WriteFile(f.rt.USBNetConfPath, raw, 0o644); err != nil {
		f.t.Fatalf("write usbnet conf: %v", err)
	}
}

func (f *usbnetTestFixture) signGrant(payload map[string]any) string {
	raw, _ := json.Marshal(payload)
	payloadSeg := base64.RawURLEncoding.EncodeToString(raw)
	sig := ed25519.Sign(f.priv, []byte(payloadSeg))
	return payloadSeg + "." + base64.RawURLEncoding.EncodeToString(sig)
}

func (f *usbnetTestFixture) makeGrant(sid string, gen int64, serial, devpath, egress string, iat, exp int64) string {
	return f.signGrant(map[string]any{
		"session_id":    sid,
		"generation":    gen,
		"host_id":       "host-lab-01",
		"device_serial": serial,
		"usb_devpath":   devpath,
		"egress":        egress,
		"iat":           iat,
		"exp":           exp,
	})
}

func (f *usbnetTestFixture) addFakeUSBIface(iface, devpath, driver, serial, mac string, ifindex string, isolatedVal string) string {
	usbDevDir := filepath.Join(f.sysDevices, "pci0000:00", "0000:00:14.0", "usb1", devpath)
	intfDir := filepath.Join(usbDevDir, devpath+":1.0")
	netReal := filepath.Join(intfDir, "net", iface)
	_ = os.MkdirAll(filepath.Join(netReal, "brport"), 0o755)
	_ = os.WriteFile(filepath.Join(usbDevDir, "serial"), []byte(serial+"\n"), 0o644)
	_ = os.WriteFile(filepath.Join(usbDevDir, "idVendor"), []byte("0e8d\n"), 0o644)
	_ = os.WriteFile(filepath.Join(netReal, "ifindex"), []byte(ifindex+"\n"), 0o644)
	_ = os.WriteFile(filepath.Join(netReal, "address"), []byte(mac+"\n"), 0o644)
	if isolatedVal != "" {
		_ = os.WriteFile(filepath.Join(netReal, "brport", "isolated"), []byte(isolatedVal+"\n"), 0o644)
	}
	_ = os.Remove(filepath.Join(netReal, "device"))
	_ = os.Symlink(intfDir, filepath.Join(netReal, "device"))
	_ = os.Remove(filepath.Join(intfDir, "driver"))
	if driver != "" {
		_ = os.Symlink(filepath.Join(f.driversRoot, driver), filepath.Join(intfDir, "driver"))
	}
	_ = os.Remove(filepath.Join(f.netSysfs, iface))
	_ = os.Symlink(netReal, filepath.Join(f.netSysfs, iface))
	return netReal
}

func TestEd25519PubkeyParsingAndRFC8032Vector(t *testing.T) {
	// RFC 8032 §7.1 Test Vector 1 (empty message).
	pubHex := "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
	sigHex := "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
	pubBytes, _ := hex.DecodeString(pubHex)
	sigBytes, _ := hex.DecodeString(sigHex)

	// Raw base64url, raw base64 with prefix, and SPKI PEM must all parse to the same 32 bytes.
	der := append(append([]byte(nil), ed25519SPKIPrefix...), pubBytes...)
	variants := []string{
		base64.RawURLEncoding.EncodeToString(pubBytes),
		"ed25519:" + base64.StdEncoding.EncodeToString(pubBytes),
		"-----BEGIN PUBLIC KEY-----\n" + base64.StdEncoding.EncodeToString(der) + "\n-----END PUBLIC KEY-----",
	}
	for _, v := range variants {
		parsed, err := ParseEd25519Pubkey(v)
		if err != nil {
			t.Fatalf("ParseEd25519Pubkey(%q) failed: %v", v, err)
		}
		if !ed25519.Verify(parsed, []byte{}, sigBytes) {
			t.Fatalf("RFC 8032 verify failed for variant %q", v)
		}
	}

	// Non-curve point (all 0xff -> y >= p) must be rejected at config-load time.
	badPoint := base64.RawURLEncoding.EncodeToString([]byte(strings.Repeat("\xff", 32)))
	if _, err := ParseEd25519Pubkey(badPoint); err == nil {
		t.Fatal("expected invalid curve point to be rejected")
	}
}

func TestUSBNetDisabledFailsClosedOnAllSixSubcommands(t *testing.T) {
	f := newUSBNetFixture(t, false)
	grant := f.makeGrant("sess-1", 1, "MTK0001", "1-1.2", "direct", f.now-10, f.now+600)

	cases := [][]string{
		{"usbnet-status"},
		{"usbnet-ensure-bridge", "--egress", "direct"},
		{"usbnet-attach", "--grant", grant, "--iface", "usb0", "--expect-devpath", "1-1.2"},
		{"usbnet-detach", "--session-id", "sess-1", "--generation", "1"},
		{"usbnet-revoke", "--session-id", "sess-1", "--generation", "1", "--serial", "MTK0001"},
		{"usbnet-teardown", "--egress", "direct"},
	}
	for _, argv := range cases {
		f.cmds = nil
		rc, _, errOut := f.run(argv...)
		if rc != 2 || !strings.Contains(errOut, USBNetMarkerDisabled) {
			t.Errorf("%v: expected exit 2 + %s, got rc=%d err=%q", argv, USBNetMarkerDisabled, rc, errOut)
		}
		if len(f.cmds) != 0 {
			t.Errorf("%v: disabled usbnet must execute zero commands, ran %d", argv, len(f.cmds))
		}
	}
	if _, err := os.Lstat(f.rt.USBNetRunDir); !os.IsNotExist(err) {
		t.Fatalf("disabled usbnet must not create run dir %s", f.rt.USBNetRunDir)
	}
}

func TestUSBNetGrantAndSysfsIdentityRejections(t *testing.T) {
	f := newUSBNetFixture(t, true)
	f.addFakeUSBIface("usb0", "1-1.2", "rndis_host", "MTK0001", "02:11:22:33:44:55", "11", "1")
	f.addFakeUSBIface("usb1", "1-1.3", "asix", "MTK0002", "02:11:22:33:44:56", "12", "1")

	// Tampered signature rejected (deterministic flip, never no-op when sig starts with 'A').
	good := f.makeGrant("sess-1", 1, "MTK0001", "1-1.2", "direct", f.now-10, f.now+600)
	parts := strings.Split(good, ".")
	flipChar := "A"
	if parts[1][0] == 'A' {
		flipChar = "B"
	}
	tampered := parts[0] + "." + flipChar + parts[1][1:]
	rc, _, errOut := f.run("usbnet-attach", "--grant", tampered, "--iface", "usb0", "--expect-devpath", "1-1.2")
	if rc != 2 || !strings.Contains(errOut, "signature verification failed") {
		t.Fatalf("expected tampered grant rejection, got rc=%d err=%q", rc, errOut)
	}

	// Expired grant, future iat (>30s), TTL < 300, TTL > 1800, wrong host_id rejected.
	badGrants := []string{
		f.makeGrant("sess-1", 1, "MTK0001", "1-1.2", "direct", f.now-700, f.now-1),
		f.makeGrant("sess-1", 1, "MTK0001", "1-1.2", "direct", f.now+31, f.now+631),
		f.makeGrant("sess-1", 1, "MTK0001", "1-1.2", "direct", f.now-10, f.now+200),
		f.makeGrant("sess-1", 1, "MTK0001", "1-1.2", "direct", f.now-10, f.now+1900),
		f.signGrant(map[string]any{
			"session_id": "sess-1", "generation": 1, "host_id": "other-host",
			"device_serial": "MTK0001", "usb_devpath": "1-1.2", "egress": "direct",
			"iat": f.now - 10, "exp": f.now + 600,
		}),
	}
	for i, tok := range badGrants {
		rc, _, _ = f.run("usbnet-attach", "--grant", tok, "--iface", "usb0", "--expect-devpath", "1-1.2")
		if rc != 2 {
			t.Errorf("badGrant[%d]: expected exit 2, got rc=%d", i, rc)
		}
	}

	// Disallowed driver (asix) on isolated devpath 1-1.3 rejected.
	goodUSB1 := f.makeGrant("sess-asix", 1, "MTK0002", "1-1.3", "direct", f.now-10, f.now+600)
	rc, _, errOut = f.run("usbnet-attach", "--grant", goodUSB1, "--iface", "usb1", "--expect-devpath", "1-1.3")
	if rc != 2 || !strings.Contains(errOut, "driver must be in") {
		t.Fatalf("expected disallowed driver rejection, got rc=%d err=%q", rc, errOut)
	}

	// Host default-route interface (eth0) and system bridges rejected.
	for _, badIf := range []string{"eth0", "lo", "docker0", "br-stpusb-dir"} {
		rc, _, _ = f.run("usbnet-attach", "--grant", good, "--iface", badIf, "--expect-devpath", "1-1.2")
		if rc != 2 {
			t.Errorf("iface %q: expected exit 2, got rc=%d", badIf, rc)
		}
	}

	// /sys/devices/virtual interface rejected.
	virtNet := filepath.Join(f.sysDevices, "virtual", "net", "veth0")
	_ = os.MkdirAll(virtNet, 0o755)
	_ = os.Symlink(virtNet, filepath.Join(f.netSysfs, "veth0"))
	rc, _, errOut = f.run("usbnet-attach", "--grant", good, "--iface", "veth0", "--expect-devpath", "1-1.2")
	if rc != 2 || !strings.Contains(errOut, "non-virtual") {
		t.Fatalf("expected virtual iface rejection, got rc=%d err=%q", rc, errOut)
	}
}

func TestUSBNetAttachRevocationDomainDetachBranchesAndRollback(t *testing.T) {
	f := newUSBNetFixture(t, true)
	netReal := f.addFakeUSBIface("usb0", "1-1.2", "rndis_host", "MTK0001", "02:11:22:33:44:55", "11", "1")
	bridgeDir := filepath.Join(f.netSysfs, "br-stpusb-dir")
	_ = os.MkdirAll(bridgeDir, 0o755)

	// Simulate kernel master symlink being created when `ip link set dev usb0 master br-stpusb-dir` runs.
	f.cmdHook = func(spec CmdSpec) CmdResult {
		joined := strings.Join(spec.Argv, " ")
		if strings.Contains(joined, "master br-stpusb-dir") {
			_ = os.Remove(filepath.Join(netReal, "master"))
			_ = os.Symlink(bridgeDir, filepath.Join(netReal, "master"))
		} else if strings.Contains(joined, "nomaster") {
			_ = os.Remove(filepath.Join(netReal, "master"))
		}
		return CmdResult{ExitCode: 0}
	}

	// 1) Attach generation=5 for MTK0001 on port 1-1.2.
	g5 := f.makeGrant("sess-a", 5, "MTK0001", "1-1.2", "direct", f.now-10, f.now+600)
	f.cmds = nil
	rc, out, errOut := f.run("usbnet-attach", "--grant", g5, "--iface", "usb0", "--expect-devpath", "1-1.2")
	if rc != 0 || !strings.Contains(out, `"result":"attached"`) {
		t.Fatalf("attach failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	// Verify strict order: down -> master -> isolated on -> up.
	if len(f.cmds) != 4 ||
		!strings.HasSuffix(strings.Join(f.cmds[0].Argv, " "), "link set dev usb0 down") ||
		!strings.HasSuffix(strings.Join(f.cmds[1].Argv, " "), "link set dev usb0 master br-stpusb-dir") ||
		!strings.HasSuffix(strings.Join(f.cmds[2].Argv, " "), "link set dev usb0 isolated on") ||
		!strings.HasSuffix(strings.Join(f.cmds[3].Argv, " "), "link set dev usb0 up") {
		t.Fatalf("attach command order violated: %+v", f.cmds)
	}

	// 2) usbnet-revoke records revocation without removing active_bindings.
	rc, out, errOut = f.run("usbnet-revoke", "--session-id", "sess-a", "--generation", "5", "--serial", "MTK0001")
	if rc != 0 || !strings.Contains(out, `"result":"revoked"`) {
		t.Fatalf("revoke failed rc=%d err=%q", rc, errOut)
	}
	// Detach with mismatched --expect-iface fails with exit 2 + STP_USBNET_BINDING_MISMATCH.
	rc, _, errOut = f.run("usbnet-detach", "--session-id", "sess-a", "--generation", "5", "--expect-iface", "usb9")
	if rc != 2 || !strings.Contains(errOut, USBNetMarkerBindingMismatch) {
		t.Fatalf("expected binding mismatch exit 2, got rc=%d err=%q", rc, errOut)
	}
	// Advance time past grant expiry: detach must STILL succeed using ledger without needing grant TTL!
	f.now += 1000
	rc, out, errOut = f.run("usbnet-detach", "--session-id", "sess-a", "--generation", "5", "--expect-iface", "usb0", "--expect-devpath", "1-1.2")
	if rc != 0 || !strings.Contains(out, `"result":"detached"`) {
		t.Fatalf("detach after expiry failed rc=%d out=%q err=%q", rc, out, errOut)
	}

	// 3) Same device MTK0001 with lower generation (gen=4 < watermark 5) is rejected with STP_USBNET_GRANT_REVOKED.
	g4Same := f.makeGrant("sess-b", 4, "MTK0001", "1-1.2", "direct", f.now-10, f.now+600)
	rc, _, errOut = f.run("usbnet-attach", "--grant", g4Same, "--iface", "usb0", "--expect-devpath", "1-1.2")
	if rc != 3 || !strings.Contains(errOut, USBNetMarkerGrantRevoked) {
		t.Fatalf("expected revoked generation for same serial, got rc=%d err=%q", rc, errOut)
	}

	// 4) DIFFERENT device serial (MTK0002) plugged into the SAME physical USB port 1-1.2 with gen=1 MUST succeed!
	netReal2 := f.addFakeUSBIface("usb0", "1-1.2", "cdc_ncm", "MTK0002", "02:aa:bb:cc:dd:ee", "22", "1")
	netReal = netReal2
	g1Other := f.makeGrant("sess-c", 1, "MTK0002", "1-1.2", "direct", f.now-10, f.now+600)
	rc, out, errOut = f.run("usbnet-attach", "--grant", g1Other, "--iface", "usb0", "--expect-devpath", "1-1.2")
	if rc != 0 || !strings.Contains(out, `"result":"attached"`) {
		t.Fatalf("different serial on same port with lower gen must succeed, got rc=%d out=%q err=%q", rc, out, errOut)
	}

	// 5) Interface name reused by new device (different ifindex) -> detach MUST NOT run ip link commands on new iface!
	_ = os.WriteFile(filepath.Join(netReal2, "ifindex"), []byte("99\n"), 0o644)
	f.cmds = nil
	rc, out, errOut = f.run("usbnet-detach", "--session-id", "sess-c", "--generation", "1")
	if rc != 0 || !strings.Contains(out, `"result":"already_gone_or_reused"`) || len(f.cmds) != 0 {
		t.Fatalf("reused iface detach must not touch live iface: rc=%d cmds=%d out=%q err=%q", rc, len(f.cmds), out, errOut)
	}

	// 6) Isolation readback != "1" forces DOWN + nomaster rollback (exit 3 + STP_USBNET_ATTACH_ROLLBACK).
	_ = os.WriteFile(filepath.Join(netReal2, "brport", "isolated"), []byte("0\n"), 0o644)
	g2Other := f.makeGrant("sess-d", 2, "MTK0002", "1-1.2", "direct", f.now-10, f.now+600)
	f.cmds = nil
	rc, _, errOut = f.run("usbnet-attach", "--grant", g2Other, "--iface", "usb0", "--expect-devpath", "1-1.2")
	if rc != 3 || !strings.Contains(errOut, USBNetMarkerAttachRollback) || !strings.Contains(errOut, "rollback=complete") {
		t.Fatalf("expected rollback=complete on isolated!=1, got rc=%d err=%q", rc, errOut)
	}
	// Verify UP was never invoked.
	for _, c := range f.cmds {
		if strings.HasSuffix(strings.Join(c.Argv, " "), "link set dev usb0 up") {
			t.Fatalf("interface must NEVER be brought UP when isolated!=1: %+v", f.cmds)
		}
	}
}

func TestUSBNetEnsureBridgeFirewallDnsmasqAndTeardownZeroResidue(t *testing.T) {
	f := newUSBNetFixture(t, true)
	bridgeSysfs := filepath.Join(f.netSysfs, "br-stpusb-dir")
	chains := map[string]bool{"filter/DOCKER-USER": true}
	var killedPIDs []int
	f.rt.KillProc = func(pid int, _ unix.Signal) error {
		killedPIDs = append(killedPIDs, pid)
		_ = os.RemoveAll(filepath.Join(f.procRoot, "4242"))
		return nil
	}

	f.cmdHook = func(spec CmdSpec) CmdResult {
		joined := strings.Join(spec.Argv, " ")
		switch {
		case strings.Contains(joined, "link show dev br-stpusb-dir"):
			if _, err := os.Lstat(bridgeSysfs); err != nil {
				return CmdResult{ExitCode: 1}
			}
			return CmdResult{ExitCode: 0}
		case strings.Contains(joined, "link add name br-stpusb-dir type bridge"):
			_ = os.MkdirAll(bridgeSysfs, 0o755)
			return CmdResult{ExitCode: 0}
		case strings.Contains(joined, "link delete dev br-stpusb-dir type bridge"):
			_ = os.RemoveAll(bridgeSysfs)
			return CmdResult{ExitCode: 0}
		case strings.Contains(joined, " -L "):
			// -w -t <table> -L <chain> -n
			if len(spec.Argv) >= 6 && chains[spec.Argv[3]+"/"+spec.Argv[5]] {
				return CmdResult{ExitCode: 0}
			}
			return CmdResult{ExitCode: 1}
		case strings.Contains(joined, " -N "):
			if len(spec.Argv) >= 6 {
				chains[spec.Argv[3]+"/"+spec.Argv[5]] = true
			}
			return CmdResult{ExitCode: 0}
		case strings.Contains(joined, " -X "):
			if len(spec.Argv) >= 6 {
				delete(chains, spec.Argv[3]+"/"+spec.Argv[5])
			}
			return CmdResult{ExitCode: 0}
		case strings.Contains(joined, " -E "):
			if len(spec.Argv) >= 7 && chains[spec.Argv[3]+"/"+spec.Argv[5]] {
				delete(chains, spec.Argv[3]+"/"+spec.Argv[5])
				chains[spec.Argv[3]+"/"+spec.Argv[6]] = true
				return CmdResult{ExitCode: 0}
			}
			return CmdResult{ExitCode: 1}
		case strings.Contains(joined, " -C "):
			return CmdResult{ExitCode: 1}
		case spec.Argv[0] == f.rt.DnsmasqBin:
			_ = os.WriteFile(filepath.Join(f.rt.USBNetRunDir, "dnsmasq-direct.pid"), []byte("4242\n"), 0o644)
			_ = os.WriteFile(filepath.Join(f.rt.USBNetRunDir, "dnsmasq-direct.leases"), []byte(""), 0o644)
			_ = os.MkdirAll(filepath.Join(f.procRoot, "4242"), 0o755)
			_ = os.WriteFile(
				filepath.Join(f.procRoot, "4242", "cmdline"),
				[]byte("/usr/sbin/dnsmasq\x00--port=0\x00--interface=br-stpusb-dir\x00"),
				0o644,
			)
			return CmdResult{ExitCode: 0}
		}
		return CmdResult{ExitCode: 0}
	}

	// 1) ensure-bridge installs INPUT/FORWARD/DOCKER-USER/NAT chains, enables ip_forward, and starts DHCP-only dnsmasq.
	f.cmds = nil
	rc, out, errOut := f.run("usbnet-ensure-bridge", "--egress", "direct")
	if rc != 0 || !strings.Contains(out, `"result":"ok"`) {
		t.Fatalf("ensure-bridge failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	wantGW := netip.AddrFrom4([4]byte{10, 200, 1, 1}).String()
	if !strings.Contains(out, `"gateway_ip":"`+wantGW+`"`) {
		t.Fatalf("unexpected gateway_ip in output: %s", out)
	}
	fwdVal, _ := os.ReadFile(f.ipForward)
	if strings.TrimSpace(string(fwdVal)) != "1" {
		t.Fatalf("expected ip_forward=1, got %q", string(fwdVal))
	}
	ipv6Val, err := os.ReadFile(filepath.Join(f.rt.IPv6SysctlBase, "br-stpusb-dir", "disable_ipv6"))
	if err != nil || strings.TrimSpace(string(ipv6Val)) != "1" {
		t.Fatalf("expected br-stpusb-dir disable_ipv6=1, got %q err=%v", string(ipv6Val), err)
	}
	sawDnsmasqPort0 := false
	sawBlockedRFC1918 := false
	sawDockerUser := false
	for _, c := range f.cmds {
		j := strings.Join(c.Argv, " ")
		if c.Argv[0] == f.rt.DnsmasqBin && strings.Contains(j, "--port=0") && strings.Contains(j, "--bind-interfaces") && strings.Contains(j, "--interface=br-stpusb-dir") {
			sawDnsmasqPort0 = true
		}
		if strings.Contains(j, "-d 172.16.0.0/12 -j DROP") {
			sawBlockedRFC1918 = true
		}
		if strings.Contains(j, "-I DOCKER-USER 1") {
			sawDockerUser = true
		}
	}
	if !sawDnsmasqPort0 || !sawBlockedRFC1918 || !sawDockerUser {
		t.Fatalf("missing isolation requirements: dnsmasq=%v blocked=%v dockerUser=%v", sawDnsmasqPort0, sawBlockedRFC1918, sawDockerUser)
	}

	// 2) Attach one device, then verify teardown without --force fails with STP_USBNET_ACTIVE_BINDINGS.
	netReal := f.addFakeUSBIface("usb0", "1-1.2", "rndis_host", "MTK0001", "02:11:22:33:44:55", "11", "1")
	_ = os.Symlink(bridgeSysfs, filepath.Join(netReal, "master"))
	preTeardownGrant := f.makeGrant("sess-pre", 1, "MTK0001", "1-1.2", "direct", f.now-5, f.now+600)
	unusedPreGrant := f.makeGrant("sess-unused", 2, "MTK0002", "1-1.3", "direct", f.now-2, f.now+600)
	rc, _, errOut = f.run("usbnet-attach", "--grant", preTeardownGrant, "--iface", "usb0", "--expect-devpath", "1-1.2")
	if rc != 0 {
		t.Fatalf("attach failed rc=%d err=%q", rc, errOut)
	}

	rc, _, errOut = f.run("usbnet-teardown", "--egress", "direct")
	if rc != 3 || !strings.Contains(errOut, USBNetMarkerActiveBindings) {
		t.Fatalf("expected ACTIVE_BINDINGS without --force, got rc=%d err=%q", rc, errOut)
	}

	// 3) Teardown with --force removes everything cleanly and advances min_allowed_iat_by_egress.
	rc, out, errOut = f.run("usbnet-teardown", "--egress", "direct", "--force")
	if rc != 0 || !strings.Contains(out, `"result":"teardown_ok"`) {
		t.Fatalf("teardown --force failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	if len(killedPIDs) == 0 || killedPIDs[0] != 4242 {
		t.Fatalf("expected dnsmasq pid 4242 killed, got %v", killedPIDs)
	}

	// 4) Even an unused grant issued BEFORE teardown is rejected by min_allowed_iat_by_egress!
	f.addFakeUSBIface("usb2", "1-1.3", "rndis_host", "MTK0002", "02:aa:bb:cc:dd:ff", "33", "1")
	rc, _, errOut = f.run("usbnet-attach", "--grant", unusedPreGrant, "--iface", "usb2", "--expect-devpath", "1-1.3")
	if rc != 3 || !strings.Contains(errOut, USBNetMarkerGrantRevoked) || !strings.Contains(errOut, "iat_below_egress_barrier") {
		t.Fatalf("expected pre-teardown grant rejected by iat barrier, got rc=%d err=%q", rc, errOut)
	}

	// 5) After cooldown, a newly issued grant (iat > barrier) attaches cleanly, and usbnet-status exposes revocation_state.
	f.now += USBNetTeardownCooldownSeconds + 5
	postGrant := f.makeGrant("sess-post", 1, "MTK0002", "1-1.3", "direct", f.now, f.now+600)
	rc, out, errOut = f.run("usbnet-attach", "--grant", postGrant, "--iface", "usb2", "--expect-devpath", "1-1.3")
	if rc != 0 || !strings.Contains(out, `"result":"attached"`) {
		t.Fatalf("post-cooldown grant must attach cleanly, got rc=%d out=%q err=%q", rc, out, errOut)
	}

	rc, out, errOut = f.run("usbnet-status")
	if rc != 0 || !strings.Contains(out, `"min_allowed_iat_by_egress"`) || !strings.Contains(out, `"usbnet_enabled":true`) {
		t.Fatalf("usbnet-status failed rc=%d out=%q err=%q", rc, out, errOut)
	}
}

func TestUSBNetAttachingCrashRecoveryAndTeardownIncompleteBarrier(t *testing.T) {
	f := newUSBNetFixture(t, true)
	f.addFakeUSBIface("usb0", "1-1.2", "rndis_host", "MTK0001", "02:11:22:33:44:55", "11", "1")
	f.addFakeUSBIface("usb1", "1-1.3", "cdc_ncm", "MTK0002", "02:11:22:33:44:66", "12", "1")

	// Pre-populate ledger at max_devices=2 with one attaching (unbridged) + one attached.
	if _, err := f.rt.withLockedUSBNetLedger(func(dirFD int, ledger *USBNetLedger) (int, error) {
		ledger.ActiveBindings["sess-att#1"] = &USBNetBinding{
			SessionID: "sess-att", Generation: 1, State: "attaching", Egress: "direct",
			DeviceSerial: "MTK0001", Iface: "usb0", IfIndex: 11, USBDevpath: "1-1.2",
			MAC: "02:11:22:33:44:55", AttachedAt: f.now - 5,
		}
		ledger.ActiveBindings["sess-other#1"] = &USBNetBinding{
			SessionID: "sess-other", Generation: 1, State: "attached", Egress: "vpn",
			DeviceSerial: "MTK0002", Iface: "usb1", IfIndex: 12, USBDevpath: "1-1.3",
			MAC: "02:11:22:33:44:66", AttachedAt: f.now - 5,
		}
		return 0, f.rt.writeUSBNetLedgerAt(dirFD, ledger)
	}); err != nil {
		t.Fatalf("seed ledger: %v", err)
	}

	// Re-entering attach for the same attaching session must NOT self-block at max_devices=2.
	gSame := f.makeGrant("sess-att", 1, "MTK0001", "1-1.2", "direct", f.now-10, f.now+600)
	rc, out, errOut := f.run("usbnet-attach", "--grant", gSame, "--iface", "usb0", "--expect-devpath", "1-1.2")
	if rc != 0 || !strings.Contains(out, `"result":"attached"`) {
		t.Fatalf("re-entry attach failed rc=%d out=%q err=%q", rc, out, errOut)
	}

	// Detaching an unbridged matching interface returns detached_unbridged.
	rc, out, errOut = f.run("usbnet-detach", "--session-id", "sess-att", "--generation", "1")
	if rc != 0 || !strings.Contains(out, `"result":"detached_unbridged"`) {
		t.Fatalf("expected detached_unbridged, got rc=%d out=%q err=%q", rc, out, errOut)
	}

	// Teardown residue (bridge fails to delete) exits 3 with STP_USBNET_TEARDOWN_INCOMPLETE
	// while still keeping the persisted min_allowed_iat_by_egress barrier intact.
	bridgeSysfs := filepath.Join(f.netSysfs, "br-stpusb-dir")
	_ = os.MkdirAll(bridgeSysfs, 0o755)
	f.cmdHook = func(spec CmdSpec) CmdResult {
		if strings.Contains(strings.Join(spec.Argv, " "), "link delete") {
			return CmdResult{ExitCode: 1, Stderr: "device busy"}
		}
		if strings.Contains(strings.Join(spec.Argv, " "), " -L ") || strings.Contains(strings.Join(spec.Argv, " "), " -C ") {
			return CmdResult{ExitCode: 1}
		}
		return CmdResult{ExitCode: 0}
	}
	preGrant := f.makeGrant("sess-before-fail", 2, "MTK0001", "1-1.2", "direct", f.now, f.now+600)
	rc, _, errOut = f.run("usbnet-teardown", "--egress", "direct")
	if rc != 3 || !strings.Contains(errOut, USBNetMarkerTeardownIncomplete) || !strings.Contains(errOut, "residue_bridge_exists") {
		t.Fatalf("expected TEARDOWN_INCOMPLETE, got rc=%d err=%q", rc, errOut)
	}

	// Even after incomplete teardown, pre-teardown grant MUST be rejected by persisted barrier.
	rc, _, errOut = f.run("usbnet-attach", "--grant", preGrant, "--iface", "usb0", "--expect-devpath", "1-1.2")
	if rc != 3 || !strings.Contains(errOut, USBNetMarkerGrantRevoked) || !strings.Contains(errOut, "iat_below_egress_barrier") {
		t.Fatalf("expected persisted iat barrier after incomplete teardown, got rc=%d err=%q", rc, errOut)
	}
}

func TestUSBNetMissingConfContractMatchesHostCapabilities(t *testing.T) {
	f := newUSBNetFixture(t, true)
	if err := os.Remove(f.rt.USBNetConfPath); err != nil {
		t.Fatalf("remove usbnet conf: %v", err)
	}
	rc, out, errOut := f.run("usbnet-status")
	if rc != 2 {
		t.Fatalf("expected exit 2 on missing usbnet conf, got rc=%d out=%q err=%q", rc, out, errOut)
	}
	combined := out + " " + errOut
	wantPrefix := "cannot open usbnet config " + f.rt.USBNetConfPath
	if !strings.Contains(combined, "STP_AGENT_PRIV_ERROR:") ||
		!strings.Contains(combined, wantPrefix) ||
		!strings.Contains(combined, "No such file or directory") ||
		!strings.Contains(combined, "Errno 2") {
		t.Fatalf("missing-conf stderr breaks host_capabilities/ansible contract: %q", combined)
	}
}

func TestUSBNetAttachRollbackUntrustedIPBinKeepsAttachingLedger(t *testing.T) {
	f := newUSBNetFixture(t, true)
	// isolated="0" triggers rollback AFTER `ip link set dev usb0 master br-stpusb-dir`.
	netReal := f.addFakeUSBIface("usb0", "1-1.2", "rndis_host", "MTK0001", "02:11:22:33:44:55", "11", "0")
	bridgeDir := filepath.Join(f.netSysfs, "br-stpusb-dir")
	_ = os.MkdirAll(bridgeDir, 0o755)

	f.cmdHook = func(spec CmdSpec) CmdResult {
		joined := strings.Join(spec.Argv, " ")
		if strings.Contains(joined, "master br-stpusb-dir") {
			_ = os.Symlink(bridgeDir, filepath.Join(netReal, "master"))
			// Tamper IPBin permissions mid-flight so rollback's `nomaster` fails requireTrustedUSBNetBinary.
			_ = os.Chmod(f.rt.IPBin, 0o777)
		}
		return CmdResult{ExitCode: 0}
	}
	defer func() { _ = os.Chmod(f.rt.IPBin, 0o755) }()

	grant := f.makeGrant("sess-r2", 1, "MTK0001", "1-1.2", "direct", f.now-10, f.now+600)
	rc, _, errOut := f.run("usbnet-attach", "--grant", grant, "--iface", "usb0", "--expect-devpath", "1-1.2")
	if rc != 3 || !strings.Contains(errOut, USBNetMarkerAttachRollback) || !strings.Contains(errOut, "rollback=incomplete_port_down") {
		t.Fatalf("expected rollback=incomplete_port_down when nomaster cannot run, got rc=%d err=%q", rc, errOut)
	}
	if _, err := os.Lstat(filepath.Join(netReal, "master")); err != nil {
		t.Fatalf("expected master symlink to still exist: %v", err)
	}
	// Verify runUSBNetCmd itself returns non-zero rc when binary trust check fails.
	if cmdRC, _, _, cmdErr := f.rt.runUSBNetCmd([]string{f.rt.IPBin, "link"}, false); cmdRC == 0 || cmdErr == nil {
		t.Fatalf("runUSBNetCmd on untrusted binary must return non-zero rc and error, got rc=%d err=%v", cmdRC, cmdErr)
	}
	// Verify on-disk ledger preserves the attaching record for subsequent cleanup.
	rawLedger, err := os.ReadFile(filepath.Join(f.rt.USBNetRunDir, USBNetLedgerFilename))
	if err != nil {
		t.Fatalf("read ledger: %v", err)
	}
	var ledger USBNetLedger
	if err := json.Unmarshal(rawLedger, &ledger); err != nil {
		t.Fatalf("unmarshal ledger: %v", err)
	}
	b, ok := ledger.ActiveBindings["sess-r2#1"]
	if !ok || b.State != "attaching" {
		t.Fatalf("expected attaching binding retained in ledger after incomplete rollback, got %+v", ledger.ActiveBindings)
	}
}

func TestUSBNetDetachLegacyEgressRemovedFromConfDoesNotPanic(t *testing.T) {
	f := newUSBNetFixture(t, true)
	netReal := f.addFakeUSBIface("usb0", "1-1.2", "rndis_host", "MTK0001", "02:11:22:33:44:55", "11", "1")
	vpnBridgeDir := filepath.Join(f.netSysfs, "br-stpusb-vpn")
	_ = os.MkdirAll(vpnBridgeDir, 0o755)
	_ = os.Symlink(vpnBridgeDir, filepath.Join(netReal, "master"))

	// Seed an active vpn binding while vpn was enabled.
	if _, err := f.rt.withLockedUSBNetLedger(func(dirFD int, ledger *USBNetLedger) (int, error) {
		ledger.ActiveBindings["sess-vpn#1"] = &USBNetBinding{
			SessionID: "sess-vpn", Generation: 1, State: "attached", Egress: "vpn",
			DeviceSerial: "MTK0001", Iface: "usb0", IfIndex: 11, USBDevpath: "1-1.2",
			MAC: "02:11:22:33:44:55", AttachedAt: f.now - 5,
		}
		return 0, f.rt.writeUSBNetLedgerAt(dirFD, ledger)
	}); err != nil {
		t.Fatalf("seed vpn binding: %v", err)
	}

	// Rewrite /etc/stp-usbnet.conf removing vpn from allowed_egresses and egress_profiles.
	directOnlyConf := map[string]any{
		"usbnet_enabled":              true,
		"host_id":                     "host-lab-01",
		"control_plane_verify_pubkey": f.spkiPEM(),
		"allowed_usb_ports":           []string{"1-1.2"},
		"allowed_egresses":            []string{"direct"},
		"usbnet_max_devices":          2,
		"egress_profiles": map[string]any{
			"direct": map[string]any{
				"bridge":            "br-stpusb-dir",
				"subnet_cidr":       "10.200.1.0/24",
				"upstream_dns":      []string{"198.51.100.53"},
				"uplink_iface":      "eth0",
				"local_dns_forward": false,
				"vpn_gateway_ips":   []string{},
			},
		},
	}
	rawConf, _ := json.Marshal(directOnlyConf)
	if err := os.WriteFile(f.rt.USBNetConfPath, rawConf, 0o644); err != nil {
		t.Fatalf("write direct-only conf: %v", err)
	}

	f.cmds = nil
	rc, out, errOut := f.run("usbnet-detach", "--session-id", "sess-vpn", "--generation", "1")
	if rc != 0 || !strings.Contains(out, `"result":"detached"`) {
		t.Fatalf("detach of legacy vpn binding failed (expected clean detach, no panic): rc=%d out=%q err=%q", rc, out, errOut)
	}
	if len(f.cmds) != 2 ||
		!strings.HasSuffix(strings.Join(f.cmds[0].Argv, " "), "link set dev usb0 down") ||
		!strings.HasSuffix(strings.Join(f.cmds[1].Argv, " "), "link set dev usb0 nomaster") {
		t.Fatalf("expected down+nomaster on legacy vpn iface, got %+v", f.cmds)
	}
}
