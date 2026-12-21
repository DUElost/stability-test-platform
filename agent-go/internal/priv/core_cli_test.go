//go:build linux

package priv

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

type testHarness struct {
	t          *testing.T
	root       string
	installDir string
	confPath   string
	wrapper    string
	sudoersDir string
	stdout     bytes.Buffer
	stderr     bytes.Buffer
	rt         *Runtime
	envMap     map[string]string
	cmds       []CmdSpec
	cmdHook    func(spec CmdSpec) CmdResult
}

func newTestHarness(t *testing.T) *testHarness {
	t.Helper()
	root := t.TempDir()
	// Make root non-group/other-writable so trusted-parent checks pass cleanly.
	if err := os.Chmod(root, 0o755); err != nil {
		t.Fatalf("chmod root: %v", err)
	}
	installDir := filepath.Join(root, "srv-stp")
	if err := os.MkdirAll(filepath.Join(installDir, "agent"), 0o755); err != nil {
		t.Fatalf("mkdir installDir: %v", err)
	}
	if err := os.MkdirAll(filepath.Join(installDir, "schemas"), 0o755); err != nil {
		t.Fatalf("mkdir schemas: %v", err)
	}
	confPath := filepath.Join(root, "stp-agent-priv.conf")
	wrapper := filepath.Join(root, "stp-agent-priv")
	sudoersDir := filepath.Join(root, "sudoers.d")

	if err := os.WriteFile(wrapper, []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatalf("write wrapper: %v", err)
	}
	confBody := "INSTALL_DIR=" + installDir + "\nAGENT_USER=agentuser\nAGENT_GROUP=agentgroup\nSERVICE_NAME=stp-test-agent\n"
	if err := os.WriteFile(confPath, []byte(confBody), 0o644); err != nil {
		t.Fatalf("write conf: %v", err)
	}

	uid := uint32(os.Getuid())
	gid := uint32(os.Getgid())
	// Ensure non-zero agent UID for apply-code checks when running tests as root vs non-root.
	agentUID := uid
	if agentUID == 0 {
		agentUID = 1000
	}

	h := &testHarness{
		t:          t,
		root:       root,
		installDir: installDir,
		confPath:   confPath,
		wrapper:    wrapper,
		sudoersDir: sudoersDir,
		envMap:     map[string]string{"STP_AGENT_PRIV_CONF": confPath},
	}

	rt := DefaultRuntime()
	rt.WrapperPath = wrapper
	rt.DefaultConfPath = confPath
	rt.SudoersDir = sudoersDir
	rt.ConfTrustedUID = uid
	rt.WrapperTrustedUID = uid
	rt.USBPowerTrustedUID = uid
	rt.USBNetTrustedUID = uid
	rt.USBNetTrustedGID = gid
	rt.Stdout = &h.stdout
	rt.Stderr = &h.stderr
	rt.Geteuid = func() int { return 0 }
	rt.Getenv = func(k string) string { return h.envMap[k] }
	rt.Now = func() time.Time { return time.Unix(1750000000, 0) }
	rt.Sleep = func(time.Duration) {}
	rt.LookupUser = func(name string) (UserRecord, error) {
		return UserRecord{Username: name, UID: agentUID, GID: gid, Groups: []uint32{gid}}, nil
	}
	rt.LookupUserUID = func(u uint32) (UserRecord, error) {
		return UserRecord{Username: "agentuser", UID: u, GID: gid, Groups: []uint32{gid}}, nil
	}
	rt.LookupGroup = func(name string) (GroupRecord, error) {
		return GroupRecord{Name: name, GID: gid, Members: []string{"agentuser"}}, nil
	}
	rt.RunCmd = func(spec CmdSpec) CmdResult {
		h.cmds = append(h.cmds, spec)
		if h.cmdHook != nil {
			return h.cmdHook(spec)
		}
		return CmdResult{ExitCode: 0}
	}

	// Create stub executable binaries inside root for existence/trust checks.
	for _, pair := range []struct {
		dst  *string
		name string
	}{
		{&rt.RsyncBin, "rsync"},
		{&rt.SystemctlBin, "systemctl"},
		{&rt.UdevadmBin, "udevadm"},
		{&rt.VisudoBin, "visudo"},
		{&rt.UhuhctlBin, "uhubctl"},
		{&rt.IPBin, "ip"},
		{&rt.BridgeBin, "bridge"},
		{&rt.IPTablesBin, "iptables"},
		{&rt.DnsmasqBin, "dnsmasq"},
	} {
		p := filepath.Join(root, "bin", pair.name)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatalf("mkdir bin: %v", err)
		}
		if err := os.WriteFile(p, []byte("#!/bin/sh\nexit 0\n"), 0o755); err != nil {
			t.Fatalf("write stub %s: %v", pair.name, err)
		}
		*pair.dst = p
	}
	h.rt = rt
	return h
}

func (h *testHarness) run(argv ...string) (int, string, string) {
	h.stdout.Reset()
	h.stderr.Reset()
	rc := Run(h.rt, argv)
	return rc, h.stdout.String(), h.stderr.String()
}

func TestParserContractAndCapabilitiesParity(t *testing.T) {
	if problems := ValidateParserContract(); len(problems) != 0 {
		t.Fatalf("ValidateParserContract returned problems: %v", problems)
	}
	if len(SubcommandContract) != 22 {
		t.Fatalf("expected 22 subcommands, got %d", len(SubcommandContract))
	}

	h := newTestHarness(t)
	rc, out, errOut := h.run("capabilities")
	if rc != 0 || errOut != "" {
		t.Fatalf("capabilities rc=%d err=%q", rc, errOut)
	}
	lines := strings.Split(strings.TrimSpace(out), "\n")
	if len(lines) != 26 {
		t.Fatalf("expected 26 capability lines (22 subcommands + 4 extras), got %d: %v", len(lines), lines)
	}
	wantExtras := []string{"sync-env/retired-keys", "usb-power/expect-slot", "usbnet", "usbnet/grant-v1"}
	gotExtras := lines[22:]
	for i, w := range wantExtras {
		if gotExtras[i] != w {
			t.Fatalf("extra capability[%d] = %q, want %q", i, gotExtras[i], w)
		}
	}

	// Retired commands and flags must be rejected with exit 2.
	rejectedCases := [][]string{
		{},
		{"apply-resources", "--staged", "/tmp/x"},
		{"write-digest", "--kind", "resources", "--digest", "sha256:" + strings.Repeat("0", 64)},
		// allow_abbrev=False prefix rejections:
		{"read-kernel-log", "--since", "100"},
		{"read-kernel-log", "--bo"},
		{"usb-power", "--serial", "X", "--expect", "1-1:1", "--action", "on"},
		{"usbnet-teardown", "--egress", "direct", "--f"},
		{"usbnet-attach", "--gr", "a.b", "--iface", "usb0", "--expect-devpath", "1-1"},
		// Unexpected positional / unknown flags:
		{"xhci-rebind", "0000:00:14.0"},
		{"xhci-rebind", "--bdf", "0000:00:14.0"},
		{"usbnet-status", "--egress", "direct"},
		{"read-kernel-log", "--boot", "--since-epoch", "10"},
		{"read-kernel-log"},
		{"read-kernel-log", "--boot", "--grep", "usb"},
		{"usb-power", "--serial", "X", "--expect-slot", "1-1:1", "--action", "on", "--location", "1-1"},
		{"usb-authorized", "--port", "1-1", "--value", "2"},
		{"usbnet-ensure-bridge", "--egress", "tor"},
		// Single-dash flags rejected:
		{"apply-code", "-staged", "/tmp/x"},
	}
	for _, argv := range rejectedCases {
		rc, _, _ := h.run(argv...)
		if rc != 2 {
			t.Errorf("argv %v: got rc=%d, want 2", argv, rc)
		}
	}

	// Verify validateParserContractFor catches missing wiring when mutated.
	brokenSpecs := buildSubcommands()
	delete(brokenSpecs, "write-digest")
	if probs := validateParserContractFor(brokenSpecs, SubcommandContract); len(probs) == 0 {
		t.Fatal("expected validateParserContractFor to detect missing subcommand")
	}
}

func TestSelftestChecksWrapperAndConf(t *testing.T) {
	h := newTestHarness(t)
	rc, out, _ := h.run("selftest")
	if rc != 0 || !strings.Contains(out, "STP_AGENT_PRIV_SELFTEST_OK") {
		t.Fatalf("expected selftest ok, got rc=%d out=%q", rc, out)
	}

	// Group-writable wrapper fails selftest with exit 1.
	if err := os.Chmod(h.wrapper, 0o775); err != nil {
		t.Fatal(err)
	}
	rc, out, _ = h.run("selftest")
	if rc != 1 || !strings.Contains(out, "STP_AGENT_PRIV_SELFTEST_FAIL") {
		t.Fatalf("expected selftest fail for 0775 wrapper, got rc=%d out=%q", rc, out)
	}
	_ = os.Chmod(h.wrapper, 0o755)

	// Missing conf fails selftest with exit 1 on stdout (and other commands with exit 2 on stderr).
	h.envMap["STP_AGENT_PRIV_CONF"] = filepath.Join(h.root, "missing.conf")
	rc, out, _ = h.run("selftest")
	if rc != 1 || !strings.Contains(out, "STP_AGENT_PRIV_SELFTEST_FAIL") {
		t.Fatalf("expected selftest exit 1 on missing conf, got rc=%d out=%q", rc, out)
	}
	rc, _, errOut := h.run("capabilities")
	if rc != 2 || !strings.Contains(errOut, "STP_AGENT_PRIV_ERROR") {
		t.Fatalf("expected capabilities exit 2 on missing conf, got rc=%d err=%q", rc, errOut)
	}
}

func TestBootstrapGuardsAndSudoers(t *testing.T) {
	h := newTestHarness(t)
	// Start with no conf yet.
	_ = os.Remove(h.confPath)

	// Forbidden system directories must be rejected (#1553).
	for _, bad := range []string{"/", "/etc", "/etc/stp", "/usr/local", "/usr/local/sbin", "/var/lib/stp", "/home/android"} {
		if err := ValidateInstallDir(bad); err == nil {
			t.Errorf("ValidateInstallDir(%q) unexpectedly succeeded", bad)
		}
	}
	if err := ValidateInstallDir("/srv/stp"); err != nil {
		t.Errorf("/srv/stp must be allowed, got: %v", err)
	}
	if err := ValidateInstallDir("/opt/stability-test-agent"); err != nil {
		t.Errorf("/opt/stability-test-agent must be allowed, got: %v", err)
	}
	if err := ValidateInstallDir("//srv/stp"); err == nil {
		t.Error("//srv/stp must be rejected")
	}

	// Happy path bootstrap.
	rc, out, errOut := h.run(
		"bootstrap",
		"--install-dir", h.installDir,
		"--user", "agentuser",
		"--group", "agentgroup",
		"--service", "stp-test-agent",
	)
	if rc != 0 || !strings.Contains(out, "STP_AGENT_PRIV_BOOTSTRAP_OK") {
		t.Fatalf("bootstrap failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	sudoersPath := filepath.Join(h.sudoersDir, "stp-test-agent")
	sudoersBytes, err := os.ReadFile(sudoersPath)
	if err != nil {
		t.Fatalf("read sudoers: %v", err)
	}
	sudoers := string(sudoersBytes)
	if !strings.Contains(sudoers, "agentuser ALL=(root) NOPASSWD: "+h.wrapper) {
		t.Fatalf("missing wrapper NOPASSWD line in sudoers:\n%s", sudoers)
	}
	for _, forbidden := range []string{"/usr/bin/rsync", "/usr/bin/cp", "/usr/bin/chmod", "/usr/bin/chown", "/usr/bin/ln"} {
		if strings.Contains(sudoers, forbidden) {
			t.Fatalf("sudoers must not contain broad rule %s", forbidden)
		}
	}

	// Idempotent re-bootstrap with identical anchors succeeds.
	rc, _, errOut = h.run(
		"bootstrap",
		"--install-dir", h.installDir,
		"--user", "agentuser",
		"--group", "agentgroup",
		"--service", "stp-test-agent",
	)
	if rc != 0 {
		t.Fatalf("idempotent bootstrap failed rc=%d err=%q", rc, errOut)
	}

	// Anchor drift must be rejected even if new dir is valid.
	otherDir := filepath.Join(h.root, "other-stp")
	if err := os.MkdirAll(otherDir, 0o755); err != nil {
		t.Fatal(err)
	}
	rc, _, errOut = h.run(
		"bootstrap",
		"--install-dir", otherDir,
		"--user", "agentuser",
		"--group", "agentgroup",
		"--service", "stp-test-agent",
	)
	if rc != 2 || !strings.Contains(errOut, "re-point an existing install") {
		t.Fatalf("expected anchor drift rejection, got rc=%d err=%q", rc, errOut)
	}
}

func TestApplyCodeBoundariesAndFilters(t *testing.T) {
	filters := BuildApplyCodeFilters()
	joined := strings.Join(filters, "\n")
	for _, want := range []string{
		"--exclude=scripts/",
		"--exclude=resources/mtbf/",
		"--filter=protect resources/mtbf/",
		"--filter=protect resources/***",
		"--filter=protect VERSION",
		"--filter=protect ARTIFACT_DIGEST",
		"--filter=protect ARTIFACT_DIGEST_RESOURCES",
	} {
		if !strings.Contains(joined, want) {
			t.Errorf("BuildApplyCodeFilters missing %q", want)
		}
	}

	h := newTestHarness(t)
	staged := filepath.Join(h.root, "staged")
	if err := os.MkdirAll(staged, 0o755); err != nil {
		t.Fatal(err)
	}

	// Non-root caller rejected.
	h.rt.Geteuid = func() int { return 1000 }
	rc, _, errOut := h.run("apply-code", "--staged", staged)
	if rc != 2 || !strings.Contains(errOut, "must run as root") {
		t.Fatalf("expected non-root rejection, got rc=%d err=%q", rc, errOut)
	}
	h.rt.Geteuid = func() int { return 0 }

	// Staged inside INSTALL_DIR rejected.
	rc, _, errOut = h.run("apply-code", "--staged", filepath.Join(h.installDir, "agent"))
	if rc != 2 || !strings.Contains(errOut, "outside INSTALL_DIR") {
		t.Fatalf("expected inside-INSTALL_DIR rejection, got rc=%d err=%q", rc, errOut)
	}

	// Foreign SUDO_UID rejected.
	h.envMap["SUDO_UID"] = "65432"
	rc, _, errOut = h.run("apply-code", "--staged", staged)
	if rc != 2 || !strings.Contains(errOut, "owned by the calling user") {
		t.Fatalf("expected foreign staged rejection, got rc=%d err=%q", rc, errOut)
	}
	delete(h.envMap, "SUDO_UID")

	// Destination symlink rejected without touching target outside INSTALL_DIR.
	outside := filepath.Join(h.root, "outside")
	if err := os.MkdirAll(outside, 0o755); err != nil {
		t.Fatal(err)
	}
	origAgent := filepath.Join(h.installDir, "agent")
	backupAgent := filepath.Join(h.installDir, "agent-bak")
	if err := os.Rename(origAgent, backupAgent); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, origAgent); err != nil {
		t.Fatal(err)
	}
	rc, _, errOut = h.run("apply-code", "--staged", staged)
	if rc != 2 || !strings.Contains(errOut, "STP_AGENT_PRIV_ERROR") {
		t.Fatalf("expected symlink target dir rejection, got rc=%d err=%q", rc, errOut)
	}
	_ = os.Remove(origAgent)
	_ = os.Rename(backupAgent, origAgent)

	// Happy path verifies /proc/self/fd/3/ and /proc/self/fd/4/ + ExtraFiles + DropUID.
	h.cmds = nil
	rc, out, errOut := h.run("apply-code", "--staged", staged)
	if rc != 0 || !strings.Contains(out, "STP_APPLY_CODE_OK") {
		t.Fatalf("apply-code happy path failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	if len(h.cmds) != 1 {
		t.Fatalf("expected 1 rsync invocation, got %d", len(h.cmds))
	}
	spec := h.cmds[0]
	if len(spec.ExtraFiles) != 2 || spec.DropUID == nil || *spec.DropUID == 0 {
		t.Fatalf("rsync invocation missing ExtraFiles or non-root DropUID: %+v", spec)
	}
	n := len(spec.Argv)
	if spec.Argv[n-2] != "/proc/self/fd/3/" || spec.Argv[n-1] != "/proc/self/fd/4/" {
		t.Fatalf("unexpected rsync fd args: %v", spec.Argv[n-2:])
	}
}

func TestInstallSchemaVersionDigestDepsMarker(t *testing.T) {
	h := newTestHarness(t)

	// Valid schema
	schemaFile := filepath.Join(h.root, "schema.json")
	validSchema := `{"$schema":"https://json-schema.org/draft/2020-12/schema","properties":{"lifecycle":{}}}`
	if err := os.WriteFile(schemaFile, []byte(validSchema), 0o644); err != nil {
		t.Fatal(err)
	}
	rc, out, errOut := h.run("install-schema", "--file", schemaFile)
	if rc != 0 || !strings.Contains(out, "STP_INSTALL_SCHEMA_OK") {
		t.Fatalf("install-schema failed rc=%d err=%q", rc, errOut)
	}
	got, err := os.ReadFile(filepath.Join(h.installDir, "schemas", "pipeline_schema.json"))
	if err != nil || string(got) != validSchema {
		t.Fatalf("installed schema mismatch: %v %q", err, string(got))
	}

	// Non-pipeline JSON rejected.
	badSchema := filepath.Join(h.root, "bad.json")
	if err := os.WriteFile(badSchema, []byte(`{"hello":"world"}`), 0o644); err != nil {
		t.Fatal(err)
	}
	rc, _, errOut = h.run("install-schema", "--file", badSchema)
	if rc != 2 || !strings.Contains(errOut, "$schema/lifecycle") {
		t.Fatalf("expected schema validation rejection, got rc=%d err=%q", rc, errOut)
	}

	// write-version & write-digest skip when empty, reject injection, write valid values.
	rc, out, _ = h.run("write-version")
	if rc != 0 || !strings.Contains(out, "STP_WRITE_VERSION_SKIPPED") {
		t.Fatalf("expected skipped version, got rc=%d out=%q", rc, out)
	}
	rc, _, _ = h.run("write-version", "--version", "abc;rm -rf /")
	if rc != 2 {
		t.Fatalf("expected injection rejected, got rc=%d", rc)
	}
	rc, out, errOut = h.run("write-version", "--version", "deadbeef")
	if rc != 0 || !strings.Contains(out, "STP_WRITE_VERSION_OK version=deadbeef") {
		t.Fatalf("write-version failed rc=%d out=%q err=%q", rc, out, errOut)
	}

	rc, out, _ = h.run("write-digest")
	if rc != 0 || !strings.Contains(out, "STP_WRITE_DIGEST_SKIPPED") {
		t.Fatalf("expected skipped digest, got rc=%d out=%q", rc, out)
	}
	goodDigest := "sha256:" + strings.Repeat("a", 64)
	rc, out, errOut = h.run("write-digest", "--digest", goodDigest)
	if rc != 0 || !strings.Contains(out, "STP_WRITE_DIGEST_OK digest="+goodDigest) {
		t.Fatalf("write-digest failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	rc, _, _ = h.run("write-digest", "--digest", "md5:"+strings.Repeat("a", 64))
	if rc != 2 {
		t.Fatalf("expected bad digest rejected, got rc=%d", rc)
	}

	// deps-marker
	goodSHA := strings.Repeat("b", 64)
	rc, out, errOut = h.run("deps-marker", "--sha", goodSHA)
	if rc != 0 || !strings.Contains(out, "STP_DEPS_MARKER_OK") {
		t.Fatalf("deps-marker failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	rc, _, _ = h.run("deps-marker", "--sha", "not-a-sha")
	if rc != 2 {
		t.Fatalf("expected bad sha rejected, got rc=%d", rc)
	}
}

func TestSyncEnvControlCharsAndRetiredKeys(t *testing.T) {
	h := newTestHarness(t)
	envPath := filepath.Join(h.installDir, ".env")
	if err := os.WriteFile(envPath, []byte("# comment\nHOST_ID=h1\nLEGACY_OLD=1\n"), 0o640); err != nil {
		t.Fatal(err)
	}

	b64 := func(s string) string { return base64.StdEncoding.EncodeToString([]byte(s)) }

	// Secret sync preserves mode and rejects newline injection without leaking secret.
	rc, out, errOut := h.run("sync-env", "--secret-b64", b64("topsecret"))
	if rc != 0 || !strings.Contains(out, "STP_ENV_SECRET_SYNCED=1") {
		t.Fatalf("sync-env secret failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	st, err := os.Stat(envPath)
	if err != nil || st.Mode().Perm() != 0o640 {
		t.Fatalf("expected 0640 mode preserved, got %v %o", err, st.Mode().Perm())
	}

	rc, _, errOut = h.run("sync-env", "--secret-b64", b64("bad\nLD_PRELOAD=/evil.so"))
	if rc != 2 || !strings.Contains(errOut, "forbidden control character (LF)") {
		t.Fatalf("expected LF rejection in secret, got rc=%d err=%q", rc, errOut)
	}
	if strings.Contains(errOut, "LD_PRELOAD") {
		t.Fatalf("error message must not echo secret value: %q", errOut)
	}

	// Override value with CR/NUL rejected without echoing value.
	badOverrides, _ := json.Marshal(map[string]string{"LOG_LEVEL": "INFO\rINJECTED=1"})
	rc, _, errOut = h.run(
		"sync-env",
		"--overrides-b64", b64(string(badOverrides)),
		"--path-keys-b64", b64(`[]`),
	)
	if rc != 2 || !strings.Contains(errOut, "forbidden control character (CR)") || strings.Contains(errOut, "INJECTED") {
		t.Fatalf("expected CR rejection without echoing value, got rc=%d err=%q", rc, errOut)
	}

	// Conflict between overrides and retired_keys rejected (#3356).
	rc, _, errOut = h.run(
		"sync-env",
		"--overrides-b64", b64(`{"LEGACY_OLD":"2"}`),
		"--path-keys-b64", b64(`[]`),
		"--retired-keys-b64", b64(`["LEGACY_OLD"]`),
	)
	if rc != 2 || !strings.Contains(errOut, "retired keys also in overrides") {
		t.Fatalf("expected retired/override conflict rejection, got rc=%d err=%q", rc, errOut)
	}

	// Happy path merge + retired removal + path_keys missing detection.
	missingPath := filepath.Join(h.root, "does-not-exist")
	ov, _ := json.Marshal(map[string]string{"LOG_LEVEL": "DEBUG", "DATA_DIR": missingPath})
	rc, out, errOut = h.run(
		"sync-env",
		"--overrides-b64", b64(string(ov)),
		"--path-keys-b64", b64(`["DATA_DIR"]`),
		"--retired-keys-b64", b64(`["LEGACY_OLD"]`),
	)
	if rc != 0 {
		t.Fatalf("sync-env overrides+retired failed rc=%d err=%q", rc, errOut)
	}
	if !strings.Contains(out, "STP_ENV_SYNCED=DATA_DIR,LOG_LEVEL\n") ||
		!strings.Contains(out, "STP_ENV_RETIRED_REMOVED=LEGACY_OLD\n") {
		t.Fatalf("unexpected sync-env stdout:\n%s", out)
	}
	envAfter, _ := os.ReadFile(envPath)
	if strings.Contains(string(envAfter), "LEGACY_OLD") || !strings.Contains(string(envAfter), "LOG_LEVEL=DEBUG") {
		t.Fatalf("unexpected .env content:\n%s", string(envAfter))
	}
	for _, line := range strings.Split(strings.TrimSpace(out), "\n") {
		if strings.HasPrefix(line, "STP_ENV_PATH_MISSING=") {
			raw, err := base64.StdEncoding.DecodeString(strings.TrimPrefix(line, "STP_ENV_PATH_MISSING="))
			if err != nil {
				t.Fatalf("decode missing paths: %v", err)
			}
			var decoded map[string]string
			if err := json.Unmarshal(raw, &decoded); err != nil || decoded["DATA_DIR"] != missingPath {
				t.Fatalf("unexpected missing paths payload: %s", string(raw))
			}
		}
	}
}

func TestFixOwnershipAndRestart(t *testing.T) {
	h := newTestHarness(t)
	outside := filepath.Join(h.root, "outside-sentinel")
	if err := os.WriteFile(outside, []byte("keep"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(h.installDir, "agent", "evil-link")); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(h.installDir, "agent", "ok.txt"), []byte("ok"), 0o644); err != nil {
		t.Fatal(err)
	}

	rc, out, errOut := h.run("fix-ownership")
	if rc != 0 || !strings.Contains(out, "STP_FIX_OWNERSHIP_OK") {
		t.Fatalf("fix-ownership failed rc=%d out=%q err=%q", rc, out, errOut)
	}

	h.cmds = nil
	rc, out, errOut = h.run("restart")
	if rc != 0 || !strings.Contains(out, "STP_RESTART_OK") {
		t.Fatalf("restart failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	if len(h.cmds) != 1 || strings.Join(h.cmds[0].Argv, " ") != h.rt.SystemctlBin+" restart stp-test-agent" {
		t.Fatalf("unexpected systemctl argv: %+v", h.cmds)
	}
}

func TestRunRecoversUnexpectedPanicWithSentinel(t *testing.T) {
	h := newTestHarness(t)
	h.rt.Geteuid = func() int { panic("simulated unexpected failure") }
	rc, _, errOut := h.run("restart")
	if rc != 2 || !strings.Contains(errOut, "STP_AGENT_PRIV_ERROR: unexpected: simulated unexpected failure") {
		t.Fatalf("expected recovered exit 2 + sentinel, got rc=%d err=%q", rc, errOut)
	}
}
