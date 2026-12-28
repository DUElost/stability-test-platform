package adb

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// fakeADBServer speaks real ADB smart-socket, shell,v2, and sync wire protocols
// over loopback TCP (127.0.0.1:0) so every byte path of Client is exercised.
type fakeADBServer struct {
	t        *testing.T
	listener net.Listener

	mu                sync.Mutex
	versionHex        string
	devicesPayload    string
	supportTrackLong  bool
	supportStatV2     bool
	statV2FailKeep    bool // if true, reply FAIL("unknown command") to STA2 and keep TCP open
	statV1FailKeep    bool // if true, reply FAIL("permission denied") to STAT and keep TCP open
	trackFrames       []string
	trackDropAfter    int // if >0, close track stream after N frames to test reconnect
	trackConnCount    int
	shellHandlers     map[string]func(conn net.Conn, stdin []byte)
	files             map[string]fakeRemoteFile
	dirs              map[string][]DirEntry
	truncatePullAfter int // if >0, drop TCP mid-RECV after N chunks
	pushed            map[string]fakePushedFile
	activeConns       map[net.Conn]struct{}
	closed            bool
}

type fakeRemoteFile struct {
	mode    uint32
	mtime   time.Time
	content []byte
}

type fakePushedFile struct {
	mode    uint32
	mtime   uint32
	content []byte
}

func newFakeADBServer(t *testing.T) *fakeADBServer {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen fake adb: %v", err)
	}
	s := &fakeADBServer{
		t:                t,
		listener:         ln,
		versionHex:       "0029", // 41
		supportTrackLong: true,
		supportStatV2:    true,
		shellHandlers:    map[string]func(conn net.Conn, stdin []byte){},
		files:            map[string]fakeRemoteFile{},
		dirs:             map[string][]DirEntry{},
		pushed:           map[string]fakePushedFile{},
		activeConns:      map[net.Conn]struct{}{},
	}
	go s.acceptLoop()
	t.Cleanup(s.Close)
	return s
}

func (s *fakeADBServer) Addr() string {
	return s.listener.Addr().String()
}

func (s *fakeADBServer) Close() {
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		return
	}
	s.closed = true
	conns := make([]net.Conn, 0, len(s.activeConns))
	for c := range s.activeConns {
		conns = append(conns, c)
	}
	s.mu.Unlock()
	_ = s.listener.Close()
	for _, c := range conns {
		_ = c.Close()
	}
}

func (s *fakeADBServer) acceptLoop() {
	for {
		conn, err := s.listener.Accept()
		if err != nil {
			return
		}
		s.mu.Lock()
		if s.closed {
			s.mu.Unlock()
			_ = conn.Close()
			return
		}
		s.activeConns[conn] = struct{}{}
		s.mu.Unlock()
		go func() {
			defer func() {
				s.mu.Lock()
				delete(s.activeConns, conn)
				s.mu.Unlock()
				_ = conn.Close()
			}()
			s.handleConn(conn)
		}()
	}
}

func writeFakeOKAY(w io.Writer) error {
	_, err := w.Write([]byte("OKAY"))
	return err
}

func writeFakeFAIL(w io.Writer, msg string) error {
	_, err := fmt.Fprintf(w, "FAIL%04x%s", len(msg), msg)
	return err
}

func writeFakeLenStr(w io.Writer, body string) error {
	_, err := fmt.Fprintf(w, "%04x%s", len(body), body)
	return err
}

func (s *fakeADBServer) handleConn(conn net.Conn) {
	reqBytes, err := readLengthPrefixed(conn, maxSmartSocketPayload)
	if err != nil {
		return
	}
	req := string(reqBytes)

	switch {
	case req == "host:version":
		s.mu.Lock()
		v := s.versionHex
		s.mu.Unlock()
		_ = writeFakeOKAY(conn)
		_ = writeFakeLenStr(conn, v)

	case req == "host:devices-l":
		s.mu.Lock()
		payload := s.devicesPayload
		s.mu.Unlock()
		_ = writeFakeOKAY(conn)
		_ = writeFakeLenStr(conn, payload)

	case req == "host:track-devices-l" || req == "host:track-devices":
		s.mu.Lock()
		allowLong := s.supportTrackLong
		frames := append([]string(nil), s.trackFrames...)
		dropAfter := s.trackDropAfter
		if req == "host:track-devices-l" && !allowLong {
			s.mu.Unlock()
			_ = writeFakeFAIL(conn, "unknown host service")
			return
		}
		s.trackConnCount++
		connNum := s.trackConnCount
		s.mu.Unlock()

		_ = writeFakeOKAY(conn)
		for i, frame := range frames {
			if err := writeFakeLenStr(conn, frame); err != nil {
				return
			}
			if dropAfter > 0 && connNum == 1 && i+1 >= dropAfter {
				return // simulate adb server restart/disconnect on first stream
			}
		}
		// Keep connection open until client cancels or server closes.
		buf := make([]byte, 16)
		_, _ = conn.Read(buf)

	case strings.HasPrefix(req, "host:transport:"):
		serial := strings.TrimPrefix(req, "host:transport:")
		if serial == "MISSING" {
			_ = writeFakeFAIL(conn, "device 'MISSING' not found")
			return
		}
		if serial == "OFFLINE" {
			_ = writeFakeFAIL(conn, "device offline")
			return
		}
		if serial == "UNAUTH" {
			_ = writeFakeFAIL(conn, "device unauthorized.")
			return
		}
		_ = writeFakeOKAY(conn)
		s.handleTransportService(conn, serial)

	default:
		_ = writeFakeFAIL(conn, "unsupported service: "+req)
	}
}

func (s *fakeADBServer) handleTransportService(conn net.Conn, serial string) {
	reqBytes, err := readLengthPrefixed(conn, maxSmartSocketPayload)
	if err != nil {
		return
	}
	req := string(reqBytes)
	switch {
	case strings.HasPrefix(req, "shell,v2"):
		idx := strings.IndexByte(req, ':')
		if idx < 0 {
			_ = writeFakeFAIL(conn, "bad shell,v2 request")
			return
		}
		cmd := req[idx+1:]
		s.mu.Lock()
		handler := s.shellHandlers[cmd]
		s.mu.Unlock()
		if handler == nil {
			_ = writeFakeFAIL(conn, "unknown fake shell cmd: "+cmd)
			return
		}
		_ = writeFakeOKAY(conn)
		// Read stdin frames until kIdCloseStdin if client sends them (with short deadline
		// for handlers that immediately respond).
		var stdinBuf bytes.Buffer
		_ = conn.SetReadDeadline(time.Now().Add(200 * time.Millisecond))
		for {
			var hdr [5]byte
			if _, err := io.ReadFull(conn, hdr[:]); err != nil {
				break
			}
			id := hdr[0]
			n := binary.LittleEndian.Uint32(hdr[1:5])
			if id == shellV2IDCloseStdin {
				break
			}
			if n > 0 {
				p := make([]byte, n)
				if _, err := io.ReadFull(conn, p); err != nil {
					break
				}
				if id == shellV2IDStdin {
					stdinBuf.Write(p)
				}
			}
		}
		_ = conn.SetReadDeadline(time.Time{})
		handler(conn, stdinBuf.Bytes())

	case req == "sync:":
		_ = writeFakeOKAY(conn)
		s.handleSync(conn)

	default:
		_ = writeFakeFAIL(conn, "unsupported transport service: "+req)
	}
}

func (s *fakeADBServer) handleSync(conn net.Conn) {
	var hdr [8]byte
	for {
		if _, err := io.ReadFull(conn, hdr[:]); err != nil {
			return
		}
		id := string(hdr[:4])
		argLen := binary.LittleEndian.Uint32(hdr[4:8])
		if id == "QUIT" {
			return
		}
		arg := make([]byte, argLen)
		if argLen > 0 {
			if _, err := io.ReadFull(conn, arg); err != nil {
				return
			}
		}
		switch id {
		case "STAT":
			s.mu.Lock()
			failKeep := s.statV1FailKeep
			f, ok := s.files[string(arg)]
			s.mu.Unlock()
			if failKeep {
				writeFakeSyncFail(conn, "permission denied")
				continue // keep sync session open like real adbd
			}
			var resp [16]byte
			copy(resp[:4], "STAT")
			if ok {
				binary.LittleEndian.PutUint32(resp[4:8], f.mode)
				binary.LittleEndian.PutUint32(resp[8:12], uint32(len(f.content)))
				binary.LittleEndian.PutUint32(resp[12:16], uint32(f.mtime.Unix()))
			}
			_, _ = conn.Write(resp[:])

		case "STA2":
			s.mu.Lock()
			allowV2 := s.supportStatV2
			failKeep := s.statV2FailKeep
			f, ok := s.files[string(arg)]
			s.mu.Unlock()
			if failKeep {
				writeFakeSyncFail(conn, "unknown command")
				continue // keep sync session open to verify Stat64 doesn't hang waiting for 72B
			}
			if !allowV2 {
				return // emulate legacy adbd closing sync socket on unknown STA2
			}
			var resp [72]byte
			copy(resp[:4], "STA2")
			if !ok {
				binary.LittleEndian.PutUint32(resp[4:8], 2) // ENOENT
			} else {
				binary.LittleEndian.PutUint32(resp[24:28], f.mode)
				binary.LittleEndian.PutUint64(resp[40:48], uint64(len(f.content)))
				binary.LittleEndian.PutUint64(resp[56:64], uint64(f.mtime.Unix()))
			}
			_, _ = conn.Write(resp[:])

		case "LIST":
			s.mu.Lock()
			entries, ok := s.dirs[string(arg)]
			s.mu.Unlock()
			if !ok {
				writeFakeSyncFail(conn, "No such file or directory")
				return
			}
			for _, e := range entries {
				var dent [20]byte
				copy(dent[:4], "DENT")
				binary.LittleEndian.PutUint32(dent[4:8], e.Mode)
				binary.LittleEndian.PutUint32(dent[8:12], e.Size)
				binary.LittleEndian.PutUint32(dent[12:16], uint32(e.ModTime.Unix()))
				binary.LittleEndian.PutUint32(dent[16:20], uint32(len(e.Name)))
				_, _ = conn.Write(dent[:])
				_, _ = conn.Write([]byte(e.Name))
			}
			var done [20]byte
			copy(done[:4], "DONE")
			_, _ = conn.Write(done[:])

		case "RECV":
			s.mu.Lock()
			f, ok := s.files[string(arg)]
			truncAfter := s.truncatePullAfter
			s.mu.Unlock()
			if !ok {
				writeFakeSyncFail(conn, "No such file or directory")
				return
			}
			chunks := 0
			for off := 0; off < len(f.content); off += SyncChunkSize {
				end := off + SyncChunkSize
				if end > len(f.content) {
					end = len(f.content)
				}
				_ = writeSyncRequest(conn, "DATA", f.content[off:end])
				chunks++
				if truncAfter > 0 && chunks >= truncAfter {
					return // simulate USB cable pull mid-stream
				}
			}
			var done [8]byte
			copy(done[:4], "DONE")
			_, _ = conn.Write(done[:])

		case "SEND":
			pathStr, modeStr, ok := strings.Cut(string(arg), ",")
			if !ok {
				writeFakeSyncFail(conn, "invalid SEND spec")
				return
			}
			var mode uint32
			_, _ = fmt.Sscanf(modeStr, "%d", &mode)
			var data bytes.Buffer
			var mtime uint32
			for {
				var chHdr [8]byte
				if _, err := io.ReadFull(conn, chHdr[:]); err != nil {
					return
				}
				cid := string(chHdr[:4])
				clen := binary.LittleEndian.Uint32(chHdr[4:8])
				if cid == "DATA" {
					chunk := make([]byte, clen)
					if clen > 0 {
						if _, err := io.ReadFull(conn, chunk); err != nil {
							return
						}
						data.Write(chunk)
					}
				} else if cid == "DONE" {
					mtime = clen
					break
				} else {
					writeFakeSyncFail(conn, "unexpected SEND chunk "+cid)
					return
				}
			}
			s.mu.Lock()
			s.pushed[pathStr] = fakePushedFile{mode: mode, mtime: mtime, content: data.Bytes()}
			s.mu.Unlock()
			var okay [8]byte
			copy(okay[:4], "OKAY")
			_, _ = conn.Write(okay[:])
		}
	}
}

func writeFakeSyncFail(w io.Writer, msg string) {
	_ = writeSyncRequest(w, "FAIL", []byte(msg))
}

func TestResolveServerAddr(t *testing.T) {
	t.Setenv("ADB_SERVER_SOCKET", "")
	t.Setenv("ANDROID_ADB_SERVER_PORT", "")

	addr, err := ResolveServerAddr("")
	if err != nil || addr != DefaultServerAddr {
		t.Fatalf("default addr = (%q, %v), want %q", addr, err, DefaultServerAddr)
	}

	t.Setenv("ANDROID_ADB_SERVER_PORT", "5038")
	addr, err = ResolveServerAddr("")
	if err != nil || addr != "127.0.0.1:5038" {
		t.Fatalf("port env addr = (%q, %v), want 127.0.0.1:5038", addr, err)
	}

	t.Setenv("ADB_SERVER_SOCKET", "tcp:198.51.100.10:5040")
	addr, err = ResolveServerAddr("")
	if err != nil || addr != "198.51.100.10:5040" {
		t.Fatalf("socket env addr = (%q, %v), want 198.51.100.10:5040", addr, err)
	}

	addr, err = ResolveServerAddr("tcp:5041")
	if err != nil || addr != "127.0.0.1:5041" {
		t.Fatalf("explicit tcp:port addr = (%q, %v), want 127.0.0.1:5041", addr, err)
	}

	if _, err := ResolveServerAddr("localfilesystem:/tmp/adb.sock"); err == nil {
		t.Fatalf("expected error for unsupported non-tcp socket")
	}

	// N1: strict host:port and 1-65535 validation for tcp: and bare addresses.
	for _, bad := range []string{
		"tcp:bad:host:port",
		"tcp::",
		"tcp::5037",
		"tcp:127.0.0.1:99999",
		"tcp:127.0.0.1:0",
		"127.0.0.1:70000",
		":5037",
	} {
		if got, err := ResolveServerAddr(bad); err == nil {
			t.Fatalf("ResolveServerAddr(%q) = %q, expected error", bad, got)
		}
	}
	if got, err := ResolveServerAddr("tcp:[::1]:5037"); err != nil || got != "[::1]:5037" {
		t.Fatalf("ResolveServerAddr IPv6 = (%q, %v), want [::1]:5037", got, err)
	}
}

func TestHostVersionAndListDevices(t *testing.T) {
	srv := newFakeADBServer(t)
	srv.devicesPayload = strings.Join([]string{
		"SER_B                  offline usb:1-2.4 transport_id:12",
		"SER_A                  device usb:1-2.3 product:nx3 model:NX3_PRO device:nx3 transport_id:7",
		"SER_C                  no permissions (missing udev rule) usb:1-3 transport_id:15",
	}, "\n") + "\n"

	client, err := NewClient(srv.Addr())
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()

	ver, err := client.HostVersion(ctx)
	if err != nil || ver != 41 {
		t.Fatalf("HostVersion = (%d, %v), want (41, nil)", ver, err)
	}

	devs, err := client.ListDevices(ctx)
	if err != nil {
		t.Fatalf("ListDevices: %v", err)
	}
	if len(devs) != 3 {
		t.Fatalf("len(devs) = %d, want 3", len(devs))
	}
	// Must be deterministically sorted by serial.
	if devs[0].Serial != "SER_A" || devs[0].State != StateDevice || devs[0].Model != "NX3_PRO" || devs[0].USB != "1-2.3" || devs[0].TransportID != "7" {
		t.Fatalf("unexpected devs[0]: %+v", devs[0])
	}
	if devs[1].Serial != "SER_B" || devs[1].State != StateOffline {
		t.Fatalf("unexpected devs[1]: %+v", devs[1])
	}
	if devs[2].Serial != "SER_C" || devs[2].State != StateNoPermissions || devs[2].TransportID != "15" {
		t.Fatalf("unexpected devs[2]: %+v", devs[2])
	}
}

func TestTrackDevicesHotplugFallbackAndReconnect(t *testing.T) {
	srv := newFakeADBServer(t)
	srv.supportTrackLong = false // verify automatic fallback to host:track-devices
	srv.trackDropAfter = 2       // drop TCP after 2nd frame to verify auto-reconnect
	srv.trackFrames = []string{
		"SER01\tdevice\n",
		"SER01\toffline\nSER02\tdevice\n",
		"SER02\tdevice\n",
	}

	client, err := NewClient(srv.Addr())
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	events := client.TrackDevices(ctx, TrackOptions{
		InitialBackoff: 15 * time.Millisecond,
		MaxBackoff:     50 * time.Millisecond,
	})

	// Frame 1: SER01 added
	ev1 := <-events
	if !ev1.Connected || len(ev1.Added) != 1 || ev1.Added[0].Serial != "SER01" {
		t.Fatalf("ev1 = %+v", ev1)
	}

	// Frame 2: SER01 device->offline, SER02 added
	ev2 := <-events
	if !ev2.Connected || len(ev2.Added) != 1 || ev2.Added[0].Serial != "SER02" || len(ev2.Changed) != 1 || ev2.Changed[0].Current != StateOffline {
		t.Fatalf("ev2 = %+v", ev2)
	}

	// Disconnect event triggered by trackDropAfter=2
	evDrop := <-events
	if evDrop.Connected || evDrop.Err == nil {
		t.Fatalf("expected disconnect event, got %+v", evDrop)
	}

	// After automatic reconnect, server replays all 3 frames; we wait until frame 3 arrives (SER01 removed).
	var sawRemoved bool
	for !sawRemoved {
		select {
		case ev := <-events:
			if ev.Connected && len(ev.Snapshot) == 1 && ev.Snapshot[0].Serial == "SER02" && len(ev.Removed) == 1 && ev.Removed[0].Serial == "SER01" {
				sawRemoved = true
			}
		case <-ctx.Done():
			t.Fatalf("timed out waiting for reconnect + SER01 removal")
		}
	}

	cancel()
	// Channel must close promptly after cancellation.
	for range events {
	}
}

func TestShellV2StreamsExitCodesErrorsAndCancellation(t *testing.T) {
	srv := newFakeADBServer(t)
	srv.shellHandlers["check_proc"] = func(conn net.Conn, _ []byte) {
		_ = writeShellV2Packet(conn, shellV2IDStdout, []byte("boot=1\n"))
		_ = writeShellV2Packet(conn, shellV2IDStderr, []byte("warn: minor\n"))
		_ = writeShellV2Packet(conn, shellV2IDStdout, []byte("pid=4242\n"))
		_ = writeShellV2Packet(conn, shellV2IDExit, []byte{7})
	}
	srv.shellHandlers["echo_stdin"] = func(conn net.Conn, stdin []byte) {
		_ = writeShellV2Packet(conn, shellV2IDStdout, append([]byte("GOT:"), stdin...))
		_ = writeShellV2Packet(conn, shellV2IDExit, []byte{0})
	}
	srv.shellHandlers["truncated"] = func(conn net.Conn, _ []byte) {
		_ = writeShellV2Packet(conn, shellV2IDStdout, []byte("partial"))
		// Close without sending EXIT packet (USB drop mid-command).
	}
	srv.shellHandlers["hang"] = func(conn net.Conn, _ []byte) {
		time.Sleep(5 * time.Second)
	}

	client, _ := NewClient(srv.Addr())
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()

	// 1. Separated stdout, stderr, and non-zero exit code.
	res, err := client.ShellV2(ctx, "SER01", "check_proc", ShellOptions{})
	if err != nil {
		t.Fatalf("ShellV2(check_proc): %v", err)
	}
	if string(res.Stdout) != "boot=1\npid=4242\n" || string(res.Stderr) != "warn: minor\n" || res.ExitCode != 7 {
		t.Fatalf("unexpected ShellResult: %+v", res)
	}

	// 2. Stdin streaming.
	resIn, err := client.ShellV2(ctx, "SER01", "echo_stdin", ShellOptions{
		Stdin: strings.NewReader("payload-123"),
	})
	if err != nil || string(resIn.Stdout) != "GOT:payload-123" || resIn.ExitCode != 0 {
		t.Fatalf("ShellV2(echo_stdin) = (%+v, %v)", resIn, err)
	}

	// 3. Output capping prevents OOM while preserving exit code.
	resCap, err := client.ShellV2(ctx, "SER01", "check_proc", ShellOptions{MaxOutputBytes: 6})
	if err != nil || !resCap.Truncated || len(resCap.Stdout)+len(resCap.Stderr) != 6 || resCap.ExitCode != 7 {
		t.Fatalf("ShellV2(capped) = (%+v, %v)", resCap, err)
	}

	// 4. Truncated stream without EXIT must fail closed (never appear as exit 0).
	if _, err := client.ShellV2(ctx, "SER01", "truncated", ShellOptions{}); !errors.Is(err, ErrShellProtocolTruncated) {
		t.Fatalf("expected ErrShellProtocolTruncated, got %v", err)
	}

	// 5. Classified transport FAIL errors.
	if _, err := client.ShellV2(ctx, "MISSING", "check_proc", ShellOptions{}); !errors.Is(err, ErrDeviceNotFound) {
		t.Fatalf("expected ErrDeviceNotFound, got %v", err)
	}
	if _, err := client.ShellV2(ctx, "OFFLINE", "check_proc", ShellOptions{}); !errors.Is(err, ErrDeviceOffline) {
		t.Fatalf("expected ErrDeviceOffline, got %v", err)
	}
	if _, err := client.ShellV2(ctx, "UNAUTH", "check_proc", ShellOptions{}); !errors.Is(err, ErrDeviceUnauthorized) {
		t.Fatalf("expected ErrDeviceUnauthorized, got %v", err)
	}

	// 6. Context timeout cancels hung shell command cleanly.
	shortCtx, shortCancel := context.WithTimeout(context.Background(), 80*time.Millisecond)
	defer shortCancel()
	if _, err := client.ShellV2(shortCtx, "SER01", "hang", ShellOptions{}); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("expected DeadlineExceeded on hung shell, got %v", err)
	}
}

func TestSyncStatListPullPushAndTruncation(t *testing.T) {
	srv := newFakeADBServer(t)
	modTime := time.Unix(1_796_860_800, 0).UTC()
	// 3.5 chunks (~224 KiB) to exercise multi-chunk 64 KiB streaming RECV and SEND.
	largePayload := bytes.Repeat([]byte("AEE_LOG_LINE_0123456789\n"), 9500)
	wantSum := sha256.Sum256(largePayload)
	wantHex := hex.EncodeToString(wantSum[:])

	srv.files["/data/aee_exp/db.01/ZZ_INTERNAL"] = fakeRemoteFile{
		mode:    0o100644,
		mtime:   modTime,
		content: largePayload,
	}
	srv.dirs["/data/aee_exp"] = []DirEntry{
		{Name: ".", Mode: 0o040755, Size: 0, ModTime: modTime},
		{Name: "db.01", Mode: 0o040755, Size: 0, ModTime: modTime},
		{Name: "meta.txt", Mode: 0o100644, Size: 42, ModTime: modTime},
	}

	client, _ := NewClient(srv.Addr())
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	// 1. Stat64 (STA2) + fallback to Stat (v1) + NotExist.
	st, err := client.Stat64(ctx, "SER01", "/data/aee_exp/db.01/ZZ_INTERNAL")
	if err != nil || st.Size != uint64(len(largePayload)) || st.IsDir() || !st.ModTime.Equal(modTime) {
		t.Fatalf("Stat64 = (%+v, %v)", st, err)
	}
	if _, err := client.Stat64(ctx, "SER01", "/data/aee_exp/nope"); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("Stat64 missing = %v, want os.ErrNotExist", err)
	}

	srv.mu.Lock()
	srv.supportStatV2 = false
	srv.mu.Unlock()
	stFallback, err := client.Stat64(ctx, "SER01", "/data/aee_exp/db.01/ZZ_INTERNAL")
	if err != nil || stFallback.Size != uint64(len(largePayload)) {
		t.Fatalf("Stat64 fallback to STAT = (%+v, %v)", stFallback, err)
	}

	// 2. List directory entries.
	entries, err := client.List(ctx, "SER01", "/data/aee_exp")
	if err != nil || len(entries) != 3 || !entries[1].IsDir() || entries[2].Name != "meta.txt" {
		t.Fatalf("List = (%+v, %v)", entries, err)
	}

	// 3. Multi-chunk streaming Pull with SHA256 verification.
	var pulled bytes.Buffer
	pullRes, err := client.Pull(ctx, "SER01", "/data/aee_exp/db.01/ZZ_INTERNAL", &pulled)
	if err != nil {
		t.Fatalf("Pull: %v", err)
	}
	if pullRes.Bytes != int64(len(largePayload)) || pullRes.SHA256Hex != wantHex || !bytes.Equal(pulled.Bytes(), largePayload) {
		t.Fatalf("Pull mismatch: bytes=%d sha=%s want=%s", pullRes.Bytes, pullRes.SHA256Hex, wantHex)
	}

	// 4. Mid-stream USB disconnect during Pull must return ErrSyncTruncated (never silent success).
	srv.mu.Lock()
	srv.truncatePullAfter = 2
	srv.mu.Unlock()
	var partial bytes.Buffer
	partRes, err := client.Pull(ctx, "SER01", "/data/aee_exp/db.01/ZZ_INTERNAL", &partial)
	if !errors.Is(err, ErrSyncTruncated) {
		t.Fatalf("expected ErrSyncTruncated on mid-stream drop, got %v", err)
	}
	if partRes.Bytes != int64(2*SyncChunkSize) {
		t.Fatalf("partial bytes = %d, want %d", partRes.Bytes, 2*SyncChunkSize)
	}

	// 5. Multi-chunk streaming Push with SHA256 + mode/mtime verification.
	pushRes, err := client.Push(ctx, "SER01", "/data/local/tmp/probe.bin", 0o755, modTime, bytes.NewReader(largePayload))
	if err != nil {
		t.Fatalf("Push: %v", err)
	}
	if pushRes.Bytes != int64(len(largePayload)) || pushRes.SHA256Hex != wantHex {
		t.Fatalf("Push result mismatch: %+v", pushRes)
	}
	srv.mu.Lock()
	gotPushed := srv.pushed["/data/local/tmp/probe.bin"]
	srv.mu.Unlock()
	if !bytes.Equal(gotPushed.content, largePayload) || gotPushed.mode != 0o100755 || gotPushed.mtime != uint32(modTime.Unix()) {
		t.Fatalf("server pushed mismatch: mode=%o mtime=%d len=%d", gotPushed.mode, gotPushed.mtime, len(gotPushed.content))
	}
}

func TestCLIExecPinsADBServerSocket(t *testing.T) {
	// Create a tiny POSIX shell stub to verify CLIExec passes -s <serial> and ADB_SERVER_SOCKET.
	stubPath := filepath.Join(t.TempDir(), "fake-adb.sh")
	script := "#!/bin/sh\nprintf 'SOCK=%s ARGS=%s\\n' \"$ADB_SERVER_SOCKET\" \"$*\"\n"
	if err := os.WriteFile(stubPath, []byte(script), 0o755); err != nil {
		t.Fatalf("write stub: %v", err)
	}
	client, err := NewClient("127.0.0.1:5099")
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	client.ADBBinary = stubPath

	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	res, err := client.CLIExec(ctx, "SER99", "install-multiple", "a.apk", "b.apk")
	if err != nil {
		t.Fatalf("CLIExec: %v", err)
	}
	want := "SOCK=tcp:127.0.0.1:5099 ARGS=-s SER99 install-multiple a.apk b.apk\n"
	if string(res.Stdout) != want || res.ExitCode != 0 {
		t.Fatalf("CLIExec = (%q, exit=%d), want %q", string(res.Stdout), res.ExitCode, want)
	}
}

func TestCLIExecContextTimeoutGrandchildAndNonZeroExit(t *testing.T) {
	client, err := NewClient("127.0.0.1:5099")
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}

	// R1a: Single binary killed by ctx timeout must return context.DeadlineExceeded (never nil).
	client.ADBBinary = "/bin/sleep"
	ctx1, cancel1 := context.WithTimeout(context.Background(), 80*time.Millisecond)
	defer cancel1()
	t0 := time.Now()
	_, err = client.CLIExec(ctx1, "", "10")
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("CLIExec(sleep 10) err = %v, want context.DeadlineExceeded", err)
	}
	if elapsed := time.Since(t0); elapsed > 2*time.Second {
		t.Fatalf("CLIExec(sleep 10) took %v, expected prompt cancellation", elapsed)
	}

	// R1b: Script spawning a background grandchild inheriting stdout/stderr must be
	// terminated via process-group kill without hanging for the grandchild's 10s sleep.
	gcScript := filepath.Join(t.TempDir(), "grandchild.sh")
	if err := os.WriteFile(gcScript, []byte("#!/bin/sh\nsleep 10 &\nwait\n"), 0o755); err != nil {
		t.Fatalf("write grandchild script: %v", err)
	}
	client.ADBBinary = gcScript
	ctx2, cancel2 := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel2()
	t1 := time.Now()
	_, err = client.CLIExec(ctx2, "")
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("CLIExec(grandchild) err = %v, want context.DeadlineExceeded", err)
	}
	if elapsed := time.Since(t1); elapsed > 2*time.Second {
		t.Fatalf("CLIExec(grandchild) hung for %v (process group not cleaned up)", elapsed)
	}

	// R1c: Normal non-zero exit with concurrent stdout+stderr must return ExitCode and nil err (race-free).
	exitScript := filepath.Join(t.TempDir(), "nonzero.sh")
	if err := os.WriteFile(exitScript, []byte("#!/bin/sh\necho out_line\necho err_line >&2\nexit 7\n"), 0o755); err != nil {
		t.Fatalf("write nonzero script: %v", err)
	}
	client.ADBBinary = exitScript
	ctx3, cancel3 := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel3()
	res, err := client.CLIExec(ctx3, "")
	if err != nil || res.ExitCode != 7 || string(res.Stdout) != "out_line\n" || string(res.Stderr) != "err_line\n" {
		t.Fatalf("CLIExec(nonzero) = (%+v, %v), want exit=7 nil err", res, err)
	}
}

func TestCLIExecMinimalEnvAndADBServerPinning(t *testing.T) {
	t.Setenv("STP_AGENT_SECRET", "topsecret")
	t.Setenv("STP_UNRELATED_TOKEN", "unrelated-leak")
	t.Setenv("ADB_SERVER_SOCKET", "tcp:127.0.0.1:9999")
	t.Setenv("ANDROID_ADB_SERVER_PORT", "9998")
	t.Setenv("HOME", "/tmp/u4-home")
	t.Setenv("TMPDIR", "/tmp")
	t.Setenv("LC_ALL", "C")
	t.Setenv("LANG", "C")

	stubPath := filepath.Join(t.TempDir(), "env-dump.sh")
	script := `#!/bin/sh
printf 'SECRET=%s\n' "${STP_AGENT_SECRET-UNSET}"
printf 'EXTRA=%s\n' "${STP_UNRELATED_TOKEN-UNSET}"
printf 'SOCK=%s\n' "${ADB_SERVER_SOCKET-UNSET}"
printf 'PORT=%s\n' "${ANDROID_ADB_SERVER_PORT-UNSET}"
printf 'HOME=%s\n' "${HOME-UNSET}"
printf 'PATH=%s\n' "${PATH-UNSET}"
printf 'TMPDIR=%s\n' "${TMPDIR-UNSET}"
printf 'LC_ALL=%s\n' "${LC_ALL-UNSET}"
printf 'LANG=%s\n' "${LANG-UNSET}"
`
	if err := os.WriteFile(stubPath, []byte(script), 0o755); err != nil {
		t.Fatalf("write stub: %v", err)
	}
	client, err := NewClient("127.0.0.1:5099")
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	client.ADBBinary = stubPath

	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	res, err := client.CLIExec(ctx, "SER42", "shell", "echo", "hi")
	if err != nil || res.ExitCode != 0 {
		t.Fatalf("CLIExec = (%+v, %v), want exit=0 nil err", res, err)
	}
	out := string(res.Stdout)
	for _, want := range []string{
		"SECRET=UNSET",
		"EXTRA=UNSET",
		"SOCK=tcp:127.0.0.1:5099",
		"PORT=UNSET",
		"HOME=/tmp/u4-home",
		"TMPDIR=/tmp",
		"LC_ALL=C",
		"LANG=C",
	} {
		if !strings.Contains(out, want+"\n") {
			t.Fatalf("child stdout missing %q; got:\n%s", want, out)
		}
	}
	if strings.Contains(out, "topsecret") || strings.Contains(out, "9999") || strings.Contains(out, "9998") {
		t.Fatalf("child stdout leaked secret or external ADB address:\n%s", out)
	}
	if strings.Contains(out, "PATH=UNSET") || strings.Contains(out, "PATH=\n") {
		t.Fatalf("child PATH missing from minimal env:\n%s", out)
	}
}

func TestCLIExecNonExitErrorExitCodeMinusOne(t *testing.T) {
	client, err := NewClient("127.0.0.1:5099")
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	client.ADBBinary = filepath.Join(t.TempDir(), "adb-binary-does-not-exist")

	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	res, err := client.CLIExec(ctx, "SER1", "devices")
	if err == nil {
		t.Fatalf("CLIExec(nonexistent binary) err = nil, want non-nil error")
	}
	if res.ExitCode != -1 {
		t.Fatalf("CLIExec(nonexistent binary) ExitCode = %d, want -1", res.ExitCode)
	}

	client.ADBBinary = "/bin/true"
	canceledCtx, cancelNow := context.WithCancel(context.Background())
	cancelNow()
	res2, err2 := client.CLIExec(canceledCtx, "", "devices")
	if err2 == nil {
		t.Fatalf("CLIExec(canceled ctx) err = nil, want non-nil error")
	}
	if res2.ExitCode != -1 {
		t.Fatalf("CLIExec(canceled ctx) ExitCode = %d, want -1", res2.ExitCode)
	}
}

func TestWithADBServerEnvStripsExternalOverrides(t *testing.T) {
	base := []string{
		"PATH=/usr/bin:/bin",
		"ADB_SERVER_SOCKET=tcp:127.0.0.1:9999",
		"ANDROID_ADB_SERVER_PORT=9998",
	}
	env := withADBServerEnv(base, "127.0.0.1:5038")
	joined := strings.Join(env, "\n")
	if strings.Contains(joined, "9999") || strings.Contains(joined, "9998") {
		t.Fatalf("withADBServerEnv did not strip external ADB vars: %v", env)
	}
	if !strings.Contains(joined, "ADB_SERVER_SOCKET=tcp:127.0.0.1:5038") {
		t.Fatalf("withADBServerEnv missing pinned socket: %v", env)
	}
}

func TestShellV2BlockingStdinDoesNotDeadlock(t *testing.T) {
	srv := newFakeADBServer(t)
	srv.shellHandlers["fast_exit"] = func(conn net.Conn, _ []byte) {
		_ = writeShellV2Packet(conn, shellV2IDStdout, []byte("done\n"))
		_ = writeShellV2Packet(conn, shellV2IDExit, []byte{1})
	}
	srv.shellHandlers["hang_with_stdin"] = func(conn net.Conn, _ []byte) {
		time.Sleep(5 * time.Second)
	}

	client, _ := NewClient(srv.Addr())

	// R2a: Remote exits immediately while Stdin is an open blocking io.Pipe.
	pr1, pw1 := io.Pipe()
	defer pw1.Close()
	ctx1, cancel1 := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel1()
	t0 := time.Now()
	res, err := client.ShellV2(ctx1, "SER01", "fast_exit", ShellOptions{Stdin: pr1})
	if err != nil || res.ExitCode != 1 || string(res.Stdout) != "done\n" {
		t.Fatalf("ShellV2(fast_exit + blocking stdin) = (%+v, %v), want exit=1", res, err)
	}
	if elapsed := time.Since(t0); elapsed > 400*time.Millisecond {
		t.Fatalf("ShellV2(fast_exit + blocking stdin) took %v, expected prompt return", elapsed)
	}

	// R2b: Remote hangs while Stdin is blocked; ctx timeout must return promptly.
	pr2, pw2 := io.Pipe()
	defer pw2.Close()
	ctx2, cancel2 := context.WithTimeout(context.Background(), 80*time.Millisecond)
	defer cancel2()
	t1 := time.Now()
	_, err = client.ShellV2(ctx2, "SER01", "hang_with_stdin", ShellOptions{Stdin: pr2})
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("ShellV2(hang + blocking stdin) err = %v, want DeadlineExceeded", err)
	}
	if elapsed := time.Since(t1); elapsed > 400*time.Millisecond {
		t.Fatalf("ShellV2(hang + blocking stdin) blocked for %v", elapsed)
	}
}

func TestShellV2MidFrameTruncationReturnsErrShellProtocolTruncated(t *testing.T) {
	srv := newFakeADBServer(t)
	srv.shellHandlers["mid_hdr_cut"] = func(conn net.Conn, _ []byte) {
		// Write only 2 bytes of a 5-byte shell,v2 frame header then close.
		_, _ = conn.Write([]byte{shellV2IDStdout, 0x05})
	}
	srv.shellHandlers["mid_payload_cut"] = func(conn net.Conn, _ []byte) {
		// Declare 100-byte STDOUT payload, write only 12 bytes then close.
		var hdr [5]byte
		hdr[0] = shellV2IDStdout
		binary.LittleEndian.PutUint32(hdr[1:5], 100)
		_, _ = conn.Write(hdr[:])
		_, _ = conn.Write([]byte("partial-data"))
	}

	client, _ := NewClient(srv.Addr())
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()

	// R4: Both mid-header and mid-payload EOF must classify as ErrShellProtocolTruncated.
	for _, cmd := range []string{"mid_hdr_cut", "mid_payload_cut"} {
		if _, err := client.ShellV2(ctx, "SER01", cmd, ShellOptions{}); !errors.Is(err, ErrShellProtocolTruncated) {
			t.Fatalf("ShellV2(%s) err = %v, want errors.Is(_, ErrShellProtocolTruncated)", cmd, err)
		}
	}
}

func TestSyncStatAndStat64FailOnKeepAliveAndSpecialPushBits(t *testing.T) {
	srv := newFakeADBServer(t)
	modTime := time.Unix(1_796_860_800, 0).UTC()
	payload := []byte("hello-stat64-fallback")
	srv.files["/data/local/tmp/sample"] = fakeRemoteFile{
		mode:    0o100644,
		mtime:   modTime,
		content: payload,
	}

	client, _ := NewClient(srv.Addr())

	// R3a: STA2 replies FAIL("unknown command") and keeps TCP open -> Stat64 must immediately fall back to STAT.
	srv.mu.Lock()
	srv.statV2FailKeep = true
	srv.mu.Unlock()
	ctx1, cancel1 := context.WithTimeout(context.Background(), 300*time.Millisecond)
	defer cancel1()
	t0 := time.Now()
	st, err := client.Stat64(ctx1, "SER01", "/data/local/tmp/sample")
	if err != nil || st.Size != uint64(len(payload)) {
		t.Fatalf("Stat64(FAIL keep-alive) = (%+v, %v), want size=%d", st, err, len(payload))
	}
	if elapsed := time.Since(t0); elapsed > 200*time.Millisecond {
		t.Fatalf("Stat64(FAIL keep-alive) took %v, expected immediate fallback", elapsed)
	}

	// R3b: STAT replies FAIL("permission denied") and keeps TCP open -> Stat must immediately return ProtocolError.
	srv.mu.Lock()
	srv.statV1FailKeep = true
	srv.mu.Unlock()
	ctx2, cancel2 := context.WithTimeout(context.Background(), 300*time.Millisecond)
	defer cancel2()
	t1 := time.Now()
	_, err = client.Stat(ctx2, "SER01", "/data/local/tmp/sample")
	var protoErr *ProtocolError
	if !errors.As(err, &protoErr) || !strings.Contains(protoErr.Message, "permission denied") {
		t.Fatalf("Stat(FAIL keep-alive) err = %v, want ProtocolError(permission denied)", err)
	}
	if elapsed := time.Since(t1); elapsed > 200*time.Millisecond {
		t.Fatalf("Stat(FAIL keep-alive) took %v, expected immediate FAIL return", elapsed)
	}

	// N3: Push preserves Go fs.ModeSetuid / fs.ModeSetgid / fs.ModeSticky into POSIX mode bits.
	ctx3, cancel3 := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel3()
	_, err = client.Push(
		ctx3,
		"SER01",
		"/data/local/tmp/suid_tool",
		0o755|fs.ModeSetuid|fs.ModeSticky,
		modTime,
		bytes.NewReader(payload),
	)
	if err != nil {
		t.Fatalf("Push(special bits): %v", err)
	}
	srv.mu.Lock()
	gotMode := srv.pushed["/data/local/tmp/suid_tool"].mode
	srv.mu.Unlock()
	if gotMode != 0o105755 {
		t.Fatalf("pushed POSIX mode = %#o, want 0105755", gotMode)
	}
}

func TestDiffDevicesDuplicatePlaceholderSerialsAndUSBChange(t *testing.T) {
	// N3: Two unburned devices sharing placeholder serial must both be preserved (not overwrite each other).
	snap1 := ParseDevicesPayload(strings.Join([]string{
		"0123456789ABCDEF device usb:1-2.1 transport_id:7",
		"0123456789ABCDEF device usb:1-2.2 transport_id:8",
		"UNIQUE_SER       device usb:1-3.1 transport_id:9",
	}, "\n"))
	ev1 := diffDevices(map[string]DeviceInfo{}, snap1)
	if len(ev1.Added) != 3 {
		t.Fatalf("ev1.Added = %+v, want 3 distinct devices", ev1.Added)
	}

	// Moving UNIQUE_SER to a new USB port / transport_id must emit a Changed event.
	snap2 := ParseDevicesPayload(strings.Join([]string{
		"0123456789ABCDEF device usb:1-2.1 transport_id:7",
		"0123456789ABCDEF device usb:1-2.2 transport_id:8",
		"UNIQUE_SER       device usb:1-4.2 transport_id:15",
	}, "\n"))
	ev2 := diffDevices(sliceToMap(snap1), snap2)
	if len(ev2.Added) != 0 || len(ev2.Removed) != 0 || len(ev2.Changed) != 1 || ev2.Changed[0].Device.USB != "1-4.2" {
		t.Fatalf("ev2 = %+v, want single USB/TransportID change for UNIQUE_SER", ev2)
	}
}
