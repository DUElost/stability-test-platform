package adb

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

// TestVirtualADBInterop is run by tools.stp_selftest.compat inside private
// network and PID namespaces. Never let CLIExec start a daemon on the host.
func TestVirtualADBInterop(t *testing.T) {
	instance := os.Getenv("STP_U2_INSTANCE")
	if instance == "" {
		t.Skip("requires the isolated U2 compatibility runner")
	}
	ctx, cancel := context.WithTimeout(t.Context(), 30*time.Second)
	defer cancel()
	check := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	client, err := NewClient("127.0.0.1:5037")
	check(err)
	conn, err := client.dial(ctx)
	check(err)
	check(conn.SetDeadline(time.Now().Add(3 * time.Second)))
	check(sendService(ctx, conn, "host:stp-instance"))
	id, err := readLengthPrefixed(conn, 64)
	conn.Close()
	check(err)
	if string(id) != instance {
		t.Fatal("wrong ADB server")
	}
	version, err := client.HostVersion(ctx)
	check(err)
	if version != 41 {
		t.Fatalf("unexpected version %d", version)
	}
	devices, err := client.ListDevices(ctx)
	check(err)
	if fmt.Sprint(len(devices)) != os.Getenv("STP_U2_COUNT") || (len(devices) != 1 && len(devices) != 10) {
		t.Fatalf("wrong device count %d", len(devices))
	}
	cli := func(serial string, args ...string) []byte {
		t.Helper()
		r, err := client.CLIExec(ctx, serial, args...)
		if err != nil || r.ExitCode != 0 {
			t.Fatalf("adb %v: %v, exit=%d %s", args, err, r.ExitCode, r.Stderr)
		}
		return r.Stdout
	}
	control := func(action, serial string) {
		t.Helper()
		conn, err := net.DialTimeout("unix", os.Getenv("STP_U2_CONTROL"), 3*time.Second)
		check(err)
		defer conn.Close()
		check(conn.SetDeadline(time.Now().Add(3 * time.Second)))
		check(json.NewEncoder(conn).Encode(map[string]string{
			"action": action, "serial": serial, "instance": instance,
		}))
		var reply struct{ Instance, Error string }
		check(json.NewDecoder(conn).Decode(&reply))
		if reply.Error != "" || reply.Instance != instance {
			t.Fatalf("fault control %s: %+v", action, reply)
		}
	}
	if len(devices) == 1 {
		serial := devices[0].Serial
		r, err := client.ShellV2(ctx, serial, "echo out; echo err >&2; exit 7", ShellOptions{})
		check(err)
		if string(r.Stdout) != "out\n" || string(r.Stderr) != "err\n" || r.ExitCode != 7 {
			t.Fatalf("shell v2 framing: %+v", r)
		}
		const remote = "/data/local/tmp/cross.bin"
		path := filepath.Join(t.TempDir(), "cross.bin")
		data := bytes.Repeat([]byte{0, 0xff, 1, 2, 3}, 40000)
		check(os.WriteFile(path, data, 0600))
		cli(serial, "push", path, remote)
		for _, stat := range []func(context.Context, string, string) (FileStat, error){client.Stat, client.Stat64} {
			meta, err := stat(ctx, serial, remote)
			check(err)
			if meta.Size != uint64(len(data)) || meta.IsDir() {
				t.Fatalf("stat: %+v", meta)
			}
		}
		entries, err := client.List(ctx, serial, "/data/local/tmp")
		check(err)
		if !slices.ContainsFunc(entries, func(e DirEntry) bool { return e.Name == "cross.bin" }) {
			t.Fatalf("file not listed: %+v", entries)
		}
		control("interrupt-pull", serial)
		var dst bytes.Buffer
		if _, err := client.Pull(ctx, serial, remote, &dst); err == nil || dst.Len() >= len(data) {
			t.Fatal("interrupted RECV reported success or delivered the entire file")
		}
		dst.Reset()
		got, err := client.Pull(ctx, serial, remote, &dst)
		check(err)
		if !bytes.Equal(data, dst.Bytes()) || got.Bytes != int64(len(data)) || got.SHA256Hex != fmt.Sprintf("%x", sha256.Sum256(data)) {
			t.Fatal("CLI push → native pull mismatch")
		}
		check(os.Remove(path))
		t.Logf("CLI → Go %d bytes sha256=%s", got.Bytes, got.SHA256Hex)
		other := bytes.Repeat([]byte("Go\x00\xfe"), 50001)
		push := func() (PushResult, error) {
			return client.Push(ctx, serial, remote, 0644, time.Unix(100, 0), bytes.NewReader(other))
		}
		control("interrupt-push", serial)
		if _, err := push(); err == nil {
			t.Fatal("interrupted SEND reported success")
		}
		dst.Reset()
		_, err = client.Pull(ctx, serial, remote, &dst)
		check(err)
		if !bytes.Equal(data, dst.Bytes()) {
			t.Fatal("failed push replaced the original")
		}
		sent, err := push()
		check(err)
		cli(serial, "pull", remote, path)
		out, err := os.ReadFile(path)
		check(err)
		if !bytes.Equal(other, out) || sent.Bytes != int64(len(out)) || sent.SHA256Hex != fmt.Sprintf("%x", sha256.Sum256(out)) {
			t.Fatal("native push → CLI pull mismatch")
		}
		t.Logf("Go → CLI %d bytes sha256=%s", sent.Bytes, sent.SHA256Hex)
		return
	}

	events := client.TrackDevices(ctx, TrackOptions{InitialBackoff: 10 * time.Millisecond})
	next := func(connected bool) []DeviceInfo {
		t.Helper()
		select {
		case ev, ok := <-events:
			if !ok || ev.Connected != connected || len(ev.Snapshot) != len(devices) {
				t.Fatalf("unexpected track event: %+v", ev)
			}
			return ev.Snapshot
		case <-ctx.Done():
			t.Fatal(ctx.Err())
			return nil
		}
	}
	if !slices.Equal(next(true), devices) {
		t.Fatal("initial track differs from devices-l")
	}
	target := devices[6]
	readBoot := func() string {
		return string(cli(target.Serial, "shell", "cat /proc/sys/kernel/random/boot_id"))
	}
	before := readBoot()
	control("offline", target.Serial)
	snap := next(true)
	if snap[6].State != StateOffline {
		t.Fatalf("expected offline: %+v", snap)
	}
	// Same pathname on each transport must retain nine distinct values.
	for _, dev := range devices {
		if dev.Serial != target.Serial {
			_, err := client.Push(ctx, dev.Serial, "/sdcard/id", 0644, time.Now(), strings.NewReader(dev.Serial))
			check(err)
		}
	}
	for _, dev := range devices {
		if dev.Serial != target.Serial {
			var buf bytes.Buffer
			_, err := client.Pull(ctx, dev.Serial, "/sdcard/id", &buf)
			check(err)
			if buf.String() != dev.Serial {
				t.Fatalf("cross-device data on %s", dev.Serial)
			}
		}
	}
	control("online", target.Serial)
	after := next(true)
	if after[6].TransportID == target.TransportID || readBoot() != before || strings.TrimSpace(before) == "" {
		t.Fatal("reconnect must change transport ID and preserve boot ID")
	}
	old, err := client.CLIExec(ctx, "", "-t", target.TransportID, "shell", "echo test")
	check(err)
	if old.ExitCode == 0 || !strings.Contains(string(old.Stderr), "not found") {
		t.Fatalf("old transport must return device not found: %+v", old)
	}
	if strings.TrimSpace(string(cli("", "-t", after[6].TransportID, "shell", "getprop ro.serialno"))) != target.Serial {
		t.Fatal("new transport selects wrong device")
	}
	control("disconnect-trackers", "")
	next(false)
	reconnected := next(true)
	_, listing, ok := strings.Cut(string(cli("", "devices", "-l")), "\n")
	if !ok || !slices.Equal(reconnected, ParseDevicesPayload(listing)) || !slices.Equal(reconnected, after) {
		t.Fatal("reconnected track and CLI differ")
	}
}
