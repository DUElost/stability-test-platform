//go:build linux

package priv

import (
	"encoding/base64"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func u1ReadFile(t *testing.T, path string) string {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("ReadFile(%s): %v", path, err)
	}
	return string(b)
}

func u1AssertNoTempResidue(t *testing.T, dirs ...string) {
	t.Helper()
	for _, dir := range dirs {
		entries, err := os.ReadDir(dir)
		if err != nil {
			if errors.Is(err, os.ErrNotExist) {
				continue
			}
			t.Fatalf("ReadDir(%s): %v", dir, err)
		}
		for _, e := range entries {
			name := e.Name()
			if strings.HasPrefix(name, ".stp-") || strings.HasPrefix(name, ".tmp") || strings.HasSuffix(name, ".tmp") {
				t.Fatalf("temporary residue left in %s: %s", dir, name)
			}
		}
	}
}

func u1BootstrapArgs(installDir string) []string {
	return []string{
		"bootstrap",
		"--install-dir", installDir,
		"--user", "agentuser",
		"--group", "agentgroup",
		"--service", "stp-test-agent",
	}
}

func TestU1DefaultRuntimeVisudoBinAbsolute(t *testing.T) {
	rt := DefaultRuntime()
	if rt.VisudoBin != "/usr/sbin/visudo" {
		t.Fatalf("DefaultRuntime().VisudoBin = %q, want /usr/sbin/visudo (no PATH search)", rt.VisudoBin)
	}
}

func TestU1BootstrapVisudoMissingFailClosed(t *testing.T) {
	// Fresh install: visudo missing must not create conf or sudoers.
	h := newTestHarness(t)
	_ = os.Remove(h.confPath)
	h.rt.VisudoBin = filepath.Join(h.root, "missing", "visudo")
	rc, _, errOut := h.run(u1BootstrapArgs(h.installDir)...)
	if rc != 2 || !strings.Contains(errOut, "STP_AGENT_PRIV_ERROR") {
		t.Fatalf("missing visudo: got rc=%d err=%q, want rc=2", rc, errOut)
	}
	if _, err := os.Lstat(h.confPath); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("conf created on missing visudo (err=%v)", err)
	}
	sudoersPath := filepath.Join(h.sudoersDir, "stp-test-agent")
	if _, err := os.Lstat(sudoersPath); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("sudoers created on missing visudo (err=%v)", err)
	}
	u1AssertNoTempResidue(t, h.sudoersDir, h.root)

	// Existing install: neither conf nor sudoers may be modified.
	h2 := newTestHarness(t)
	origConf := u1ReadFile(t, h2.confPath) + "# pre-existing conf sentinel\n"
	if err := os.WriteFile(h2.confPath, []byte(origConf), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(h2.sudoersDir, 0o755); err != nil {
		t.Fatal(err)
	}
	sudoersPath2 := filepath.Join(h2.sudoersDir, "stp-test-agent")
	origSudoers := "# pre-existing sudoers sentinel\n"
	if err := os.WriteFile(sudoersPath2, []byte(origSudoers), 0o440); err != nil {
		t.Fatal(err)
	}
	h2.rt.VisudoBin = filepath.Join(h2.root, "missing", "visudo")
	h2.cmds = nil
	rc, _, _ = h2.run(u1BootstrapArgs(h2.installDir)...)
	if rc != 2 {
		t.Fatalf("existing install + missing visudo: got rc=%d, want 2", rc)
	}
	if got := u1ReadFile(t, h2.confPath); got != origConf {
		t.Fatalf("conf modified despite missing visudo:\n%s", got)
	}
	if got := u1ReadFile(t, sudoersPath2); got != origSudoers {
		t.Fatalf("sudoers modified/deleted despite missing visudo:\n%s", got)
	}
	u1AssertNoTempResidue(t, h2.sudoersDir, h2.root)
}

func TestU1BootstrapVisudoRejectsAndExecErrorFailClosed(t *testing.T) {
	cases := []struct {
		name string
		res  CmdResult
	}{
		{name: "visudo non-zero exit", res: CmdResult{ExitCode: 1, Stderr: "visudo: syntax error, line 3"}},
		{name: "visudo exec error", res: CmdResult{ExitCode: -1, ExecErr: errors.New("fork/exec /usr/sbin/visudo: no such file or directory")}},
		{name: "visudo timed out", res: CmdResult{ExitCode: 124, TimedOut: true}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			h := newTestHarness(t)
			origConf := u1ReadFile(t, h.confPath) + "# pre-existing conf sentinel\n"
			if err := os.WriteFile(h.confPath, []byte(origConf), 0o644); err != nil {
				t.Fatal(err)
			}
			if err := os.MkdirAll(h.sudoersDir, 0o755); err != nil {
				t.Fatal(err)
			}
			sudoersPath := filepath.Join(h.sudoersDir, "stp-test-agent")
			origSudoers := "# pre-existing sudoers sentinel\n"
			if err := os.WriteFile(sudoersPath, []byte(origSudoers), 0o440); err != nil {
				t.Fatal(err)
			}

			sawVisudo := false
			h.cmdHook = func(spec CmdSpec) CmdResult {
				if spec.Argv[0] == h.rt.VisudoBin {
					sawVisudo = true
					if len(spec.Argv) != 3 || spec.Argv[1] != "-cf" {
						t.Fatalf("unexpected visudo argv: %v", spec.Argv)
					}
					cand := spec.Argv[2]
					if filepath.Dir(cand) != h.sudoersDir || cand == sudoersPath {
						t.Fatalf("visudo must check a same-dir temp candidate, got %q (final %q)", cand, sudoersPath)
					}
				}
				return tc.res
			}

			rc, _, _ := h.run(u1BootstrapArgs(h.installDir)...)
			if rc != 2 {
				t.Fatalf("expected rc=2 on visudo failure, got %d", rc)
			}
			if !sawVisudo {
				t.Fatal("visudo RunCmd was never invoked")
			}
			if got := u1ReadFile(t, h.confPath); got != origConf {
				t.Fatalf("conf modified after visudo failure:\n%s", got)
			}
			if got := u1ReadFile(t, sudoersPath); got != origSudoers {
				t.Fatalf("sudoers modified after visudo failure:\n%s", got)
			}
			u1AssertNoTempResidue(t, h.sudoersDir, h.root)
		})
	}
}

func TestU1BootstrapHappyPathWritesAfterVisudo(t *testing.T) {
	h := newTestHarness(t)
	_ = os.Remove(h.confPath)
	var validatedBody string
	h.cmdHook = func(spec CmdSpec) CmdResult {
		if spec.Argv[0] == h.rt.VisudoBin {
			b, err := os.ReadFile(spec.Argv[2])
			if err != nil {
				return CmdResult{ExitCode: 1, Stderr: err.Error()}
			}
			if _, err := os.Lstat(h.confPath); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("conf written before visudo validation")
			}
			validatedBody = string(b)
		}
		return CmdResult{ExitCode: 0}
	}
	rc, out, errOut := h.run(u1BootstrapArgs(h.installDir)...)
	if rc != 0 || !strings.Contains(out, "STP_AGENT_PRIV_BOOTSTRAP_OK") {
		t.Fatalf("bootstrap happy path failed rc=%d out=%q err=%q", rc, out, errOut)
	}
	if validatedBody == "" {
		t.Fatal("visudo was never called")
	}
	sudoersPath := filepath.Join(h.sudoersDir, "stp-test-agent")
	if got := u1ReadFile(t, sudoersPath); got != validatedBody {
		t.Fatalf("installed sudoers differs from visudo-validated bytes")
	}
	if fi, err := os.Stat(sudoersPath); err != nil || fi.Mode().Perm() != 0o440 {
		t.Fatalf("sudoers mode not 0440: %v %v", fi, err)
	}
	if !strings.Contains(u1ReadFile(t, h.confPath), "SERVICE_NAME=stp-test-agent") {
		t.Fatal("conf content incomplete")
	}
	u1AssertNoTempResidue(t, h.sudoersDir, h.root)
}

func TestU1NameValidationRejectsReservedAndUnsafe(t *testing.T) {
	badFlags := []struct{ flag, val string }{
		{"--user", "ALL"},
		{"--user", "-foo"},
		{"--user", ".."},
		{"--user", ".hidden"},
		{"--user", "a..b"},
		{"--group", "ALL"},
		{"--group", ".."},
		{"--group", "-grp"},
		{"--service", "../evil"},
		{"--service", "ALL"},
		{"--service", ".hidden"},
		{"--service", "-svc"},
	}
	for _, bf := range badFlags {
		h := newTestHarness(t)
		_ = os.Remove(h.confPath)
		argv := u1BootstrapArgs(h.installDir)
		replaced := false
		for i := 0; i < len(argv)-1; i++ {
			if argv[i] == bf.flag {
				argv[i+1] = bf.val
				replaced = true
			}
		}
		if !replaced {
			t.Fatalf("flag %s not found in bootstrap argv %v", bf.flag, argv)
		}
		h.cmds = nil
		rc, _, _ := h.run(argv...)
		if rc != 2 {
			t.Errorf("bootstrap with %s=%q got rc=%d, want 2", bf.flag, bf.val, rc)
		}
		if len(h.cmds) != 0 {
			t.Errorf("bootstrap with %s=%q executed external commands: %v", bf.flag, bf.val, h.cmds)
		}
		if _, err := os.Lstat(h.confPath); !errors.Is(err, os.ErrNotExist) {
			t.Errorf("bootstrap with %s=%q created conf", bf.flag, bf.val)
		}
	}

	for _, badLine := range []string{
		"AGENT_USER=ALL", "AGENT_USER=-foo", "AGENT_USER=..", "AGENT_USER=.hidden",
		"AGENT_GROUP=..", "SERVICE_NAME=../evil", "SERVICE_NAME=ALL",
	} {
		h := newTestHarness(t)
		parts := strings.SplitN(badLine, "=", 2)
		kv := map[string]string{
			"INSTALL_DIR":  h.installDir,
			"AGENT_USER":   "agentuser",
			"AGENT_GROUP":  "agentgroup",
			"SERVICE_NAME": "stp-test-agent",
		}
		kv[parts[0]] = parts[1]
		body := "INSTALL_DIR=" + kv["INSTALL_DIR"] + "\nAGENT_USER=" + kv["AGENT_USER"] +
			"\nAGENT_GROUP=" + kv["AGENT_GROUP"] + "\nSERVICE_NAME=" + kv["SERVICE_NAME"] + "\n"
		if err := os.WriteFile(h.confPath, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
		if _, err := h.rt.loadConf(h.confPath); err == nil {
			t.Errorf("loadConf accepted %s", badLine)
		}
		if rc, _, _ := h.run("capabilities"); rc != 2 {
			t.Errorf("capabilities with %s got rc=%d, want 2", badLine, rc)
		}
	}

	h := newTestHarness(t)
	_ = os.Remove(h.confPath)
	argv := u1BootstrapArgs(h.installDir)
	for i := 0; i < len(argv)-1; i++ {
		switch argv[i] {
		case "--user":
			argv[i+1] = "android"
		case "--group":
			argv[i+1] = "android.group-1"
		case "--service":
			argv[i+1] = "my-service.service"
		}
	}
	if rc, _, errOut := h.run(argv...); rc != 0 {
		t.Fatalf("legitimate names rejected rc=%d err=%s", rc, errOut)
	}
}

func TestU1SyncEnvRejectsUnsafeKeys(t *testing.T) {
	enc := func(s string) string { return base64.StdEncoding.EncodeToString([]byte(s)) }

	for _, badKey := range []string{"ALL", "..", "-foo", ".hidden"} {
		h := newTestHarness(t)
		if err := os.WriteFile(filepath.Join(h.installDir, ".env"), []byte("KEEP=1\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		ov := fmt.Sprintf("{\"%s\":\"1\"}", badKey)
		rv := fmt.Sprintf("[\"%s\"]", badKey)
		rc, _, errOut := h.run("sync-env", "--overrides-b64", enc(ov), "--path-keys-b64", enc("[]"))
		if rc != 2 || !strings.Contains(errOut, "override entry invalid") {
			t.Errorf("sync-env override key %q got rc=%d err=%q, want key rejection", badKey, rc, errOut)
		}
		rc, _, errOut = h.run("sync-env", "--overrides-b64", enc("{}"), "--path-keys-b64", enc("[]"), "--retired-keys-b64", enc(rv))
		if rc != 2 || !strings.Contains(errOut, "retired key invalid") {
			t.Errorf("sync-env retired key %q got rc=%d err=%q, want key rejection", badKey, rc, errOut)
		}
	}

	h := newTestHarness(t)
	if err := os.WriteFile(filepath.Join(h.installDir, ".env"), []byte("STP_LOG_FUNNEL_ENABLED=1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	rc, _, errOut := h.run("sync-env", "--overrides-b64", enc("{\"STP_LOG_FUNNEL_ENABLED\":\"0\",\"AGENT_SECRET_2\":\"x.y-z\"}"), "--path-keys-b64", enc("[]"))
	if rc != 0 {
		t.Fatalf("legitimate sync-env keys rejected: rc=%d err=%s", rc, errOut)
	}
}

func TestU1RejectAnchorDriftAndLoadConfNoFollow(t *testing.T) {
	h := newTestHarness(t)
	missing := filepath.Join(h.root, "absent.conf")
	if err := rejectAnchorDrift(missing, h.installDir, "agentuser", "agentgroup", "stp-test-agent"); err != nil {
		t.Fatalf("rejectAnchorDrift on missing conf should be nil, got %v", err)
	}

	validBody := "INSTALL_DIR=" + h.installDir + "\nAGENT_USER=agentuser\nAGENT_GROUP=agentgroup\nSERVICE_NAME=stp-test-agent\n"
	target := filepath.Join(h.root, "target.conf")
	if err := os.WriteFile(target, []byte(validBody), 0o644); err != nil {
		t.Fatal(err)
	}

	t.Run("symlink conf rejected by both guards", func(t *testing.T) {
		h := newTestHarness(t)
		if err := os.Remove(h.confPath); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(target, h.confPath); err != nil {
			t.Fatal(err)
		}
		if err := rejectAnchorDrift(h.confPath, h.installDir, "agentuser", "agentgroup", "stp-test-agent"); err == nil {
			t.Fatal("rejectAnchorDrift followed symlink conf")
		}
		if _, err := h.rt.loadConf(h.confPath); err == nil {
			t.Fatal("loadConf followed symlink conf")
		}
		if rc, _, _ := h.run(u1BootstrapArgs(h.installDir)...); rc != 2 {
			t.Fatalf("bootstrap on symlink conf got rc=%d, want 2", rc)
		}
		if rc, _, _ := h.run("capabilities"); rc != 2 {
			t.Fatalf("capabilities on symlink conf got rc=%d, want 2", rc)
		}
		if got := u1ReadFile(t, target); got != validBody {
			t.Fatal("symlink target conf was modified")
		}
	})

	t.Run("dangling symlink conf is not first install", func(t *testing.T) {
		h := newTestHarness(t)
		_ = os.Remove(h.confPath)
		if err := os.Symlink(filepath.Join(h.root, "does-not-exist-target"), h.confPath); err != nil {
			t.Fatal(err)
		}
		if err := rejectAnchorDrift(h.confPath, h.installDir, "agentuser", "agentgroup", "stp-test-agent"); err == nil {
			t.Fatal("rejectAnchorDrift treated dangling symlink as first install")
		}
		if _, err := h.rt.loadConf(h.confPath); err == nil {
			t.Fatal("loadConf accepted dangling symlink")
		}
		if rc, _, _ := h.run(u1BootstrapArgs(h.installDir)...); rc != 2 {
			t.Fatalf("bootstrap on dangling symlink got rc=%d, want 2", rc)
		}
	})

	t.Run("non-regular conf rejected", func(t *testing.T) {
		h := newTestHarness(t)
		_ = os.Remove(h.confPath)
		if err := os.Mkdir(h.confPath, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := rejectAnchorDrift(h.confPath, h.installDir, "agentuser", "agentgroup", "stp-test-agent"); err == nil {
			t.Fatal("rejectAnchorDrift accepted directory conf")
		}
		if _, err := h.rt.loadConf(h.confPath); err == nil {
			t.Fatal("loadConf accepted directory conf")
		}
	})

	t.Run("unreadable conf fail-closed", func(t *testing.T) {
		if os.Geteuid() == 0 {
			t.Skip("root bypasses 0000 file mode; ELOOP/non-regular cases cover non-ENOENT errors")
		}
		h := newTestHarness(t)
		before := u1ReadFile(t, h.confPath)
		if err := os.Chmod(h.confPath, 0o000); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = os.Chmod(h.confPath, 0o644) })
		if err := rejectAnchorDrift(h.confPath, h.installDir, "agentuser", "agentgroup", "stp-test-agent"); err == nil {
			t.Fatal("rejectAnchorDrift ignored EACCES on unreadable conf")
		}
		if _, err := h.rt.loadConf(h.confPath); err == nil {
			t.Fatal("loadConf read unreadable conf")
		}
		if rc, _, _ := h.run(u1BootstrapArgs(h.installDir)...); rc != 2 {
			t.Fatalf("bootstrap on unreadable conf got rc=%d, want 2", rc)
		}
		_ = os.Chmod(h.confPath, 0o644)
		if got := u1ReadFile(t, h.confPath); got != before {
			t.Fatal("unreadable pre-existing conf was overwritten by bootstrap")
		}
	})
}

func u1AssertSpecEnvTimeout(t *testing.T, label string, spec CmdSpec) {
	t.Helper()
	if len(spec.Env) == 0 {
		t.Fatalf("%s: RunCmd missing explicit Env: %+v", label, spec)
	}
	if spec.Timeout <= 0 {
		t.Fatalf("%s: RunCmd missing Timeout > 0: %+v", label, spec)
	}
	if len(spec.Env) > 6 {
		t.Fatalf("%s: Env is not minimal (%d entries): %v", label, len(spec.Env), spec.Env)
	}
	for _, kv := range spec.Env {
		if !strings.Contains(kv, "=") {
			t.Fatalf("%s: malformed env entry %q", label, kv)
		}
	}
}

func TestU1AllFiveRootRunCmdHaveEnvAndTimeout(t *testing.T) {
	t.Run("visudo bootstrap", func(t *testing.T) {
		h := newTestHarness(t)
		_ = os.Remove(h.confPath)
		h.cmds = nil
		rc, _, errOut := h.run(u1BootstrapArgs(h.installDir)...)
		if rc != 0 {
			t.Fatalf("bootstrap failed rc=%d err=%s", rc, errOut)
		}
		found := 0
		for _, spec := range h.cmds {
			if spec.Argv[0] == h.rt.VisudoBin {
				found++
				u1AssertSpecEnvTimeout(t, "visudo", spec)
			}
		}
		if found != 1 {
			t.Fatalf("expected 1 visudo RunCmd, got %d", found)
		}
	})

	t.Run("rsync apply-code", func(t *testing.T) {
		h := newTestHarness(t)
		staged := filepath.Join(h.root, "staged-u1")
		if err := os.MkdirAll(staged, 0o755); err != nil {
			t.Fatal(err)
		}
		h.cmds = nil
		rc, _, errOut := h.run("apply-code", "--staged", staged)
		if rc != 0 {
			t.Fatalf("apply-code failed rc=%d err=%s", rc, errOut)
		}
		found := 0
		for _, spec := range h.cmds {
			if spec.Argv[0] == h.rt.RsyncBin {
				found++
				u1AssertSpecEnvTimeout(t, "rsync", spec)
				if spec.DropUID == nil || *spec.DropUID == 0 {
					t.Fatal("rsync must still drop privileges to non-root agent UID")
				}
			}
		}
		if found != 1 {
			t.Fatalf("expected 1 rsync RunCmd, got %d", found)
		}
	})

	t.Run("systemctl restart", func(t *testing.T) {
		h := newTestHarness(t)
		h.cmds = nil
		rc, _, errOut := h.run("restart")
		if rc != 0 {
			t.Fatalf("restart failed rc=%d err=%s", rc, errOut)
		}
		found := 0
		for _, spec := range h.cmds {
			if spec.Argv[0] == h.rt.SystemctlBin {
				found++
				u1AssertSpecEnvTimeout(t, "systemctl restart", spec)
			}
		}
		if found != 1 {
			t.Fatalf("expected 1 systemctl RunCmd, got %d", found)
		}
	})

	t.Run("udevadm reload and trigger", func(t *testing.T) {
		h := newTestHarness(t)
		h.rt.UdevRulePath = filepath.Join(h.root, "etc", "udev", "rules.d", "98-ttyacm-mtk.rules")
		h.cmds = nil
		rc, _, errOut := h.run("ensure-udev-rule")
		if rc != 0 {
			t.Fatalf("ensure-udev-rule failed rc=%d err=%s", rc, errOut)
		}
		var gotReload, gotTrigger bool
		for _, spec := range h.cmds {
			if spec.Argv[0] == h.rt.UdevadmBin {
				u1AssertSpecEnvTimeout(t, "udevadm", spec)
				if len(spec.Argv) >= 2 && spec.Argv[1] == "control" {
					gotReload = true
				}
				if len(spec.Argv) >= 2 && spec.Argv[1] == "trigger" {
					gotTrigger = true
				}
			}
		}
		if !gotReload || !gotTrigger {
			t.Fatalf("expected both udevadm control and udevadm trigger, got reload=%v trigger=%v", gotReload, gotTrigger)
		}
	})
}
