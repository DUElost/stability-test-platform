package adb

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"strings"
	"sync"
)

const (
	// AOSP shell_protocol.h packet IDs for `shell,v2`.
	shellV2IDStdin            byte = 0
	shellV2IDStdout           byte = 1
	shellV2IDStderr           byte = 2
	shellV2IDExit             byte = 3
	shellV2IDCloseStdin       byte = 4
	shellV2IDWindowSizeChange byte = 5

	// DefaultMaxShellOutputBytes protects the agent from runaway device stdout/stderr.
	DefaultMaxShellOutputBytes = 16 * 1024 * 1024

	// maxShellV2PacketBytes rejects malformed/corrupted frame lengths.
	maxShellV2PacketBytes = 16 * 1024 * 1024
)

// ShellResult captures separated stdout/stderr and the exact exit code from `shell,v2`.
type ShellResult struct {
	Stdout    []byte
	Stderr    []byte
	ExitCode  int
	Truncated bool
}

// ShellOptions configures ShellV2 / ShellV2Stream execution.
type ShellOptions struct {
	// Stdin, if non-nil, is streamed via shell,v2 stdin packets before closing stdin.
	// If the remote command exits early or ctx cancels while Stdin is blocked in Read,
	// ShellV2Stream closes the transport and returns immediately without waiting for
	// Stdin; callers should close pipe-backed Stdin readers when finished.
	Stdin io.Reader
	// MaxOutputBytes caps combined stdout+stderr buffered by ShellV2 (default 16 MiB).
	// Ignored by ShellV2Stream, which streams directly to caller writers.
	MaxOutputBytes int
	// Term overrides the TERM= parameter in `shell,v2,TERM=<val>:<cmd>` (default "dumb").
	Term string
}

// ShellV2 executes a command on `serial` via the native `shell,v2` binary
// protocol (no `adb` CLI subprocess fork), returning separated stdout/stderr
// and the exact remote exit code.
func (c *Client) ShellV2(ctx context.Context, serial, command string, opts ShellOptions) (ShellResult, error) {
	maxBytes := opts.MaxOutputBytes
	if maxBytes <= 0 {
		maxBytes = DefaultMaxShellOutputBytes
	}
	var outBuf, errBuf bytes.Buffer
	lim := &cappedPairWriter{
		remaining: maxBytes,
	}
	exitCode, err := c.ShellV2Stream(
		ctx,
		serial,
		command,
		opts,
		&cappedChildWriter{parent: lim, dst: &outBuf},
		&cappedChildWriter{parent: lim, dst: &errBuf},
	)
	res := ShellResult{
		Stdout:    outBuf.Bytes(),
		Stderr:    errBuf.Bytes(),
		ExitCode:  exitCode,
		Truncated: lim.truncated,
	}
	return res, err
}

// ShellV2Stream executes a command on `serial` via `shell,v2`, streaming stdout
// and stderr frames directly into the caller-provided writers (either may be nil).
// If the stream terminates before receiving a shell,v2 EXIT frame, ErrShellProtocolTruncated
// is returned so callers never mistake a mid-command USB disconnect for exit code 0.
func (c *Client) ShellV2Stream(
	ctx context.Context,
	serial, command string,
	opts ShellOptions,
	stdout, stderr io.Writer,
) (int, error) {
	if strings.TrimSpace(command) == "" || strings.IndexByte(command, 0) >= 0 {
		return -1, ErrInvalidCommand
	}
	term := strings.TrimSpace(opts.Term)
	if term == "" {
		term = "dumb"
	}
	if strings.ContainsAny(term, ",:\x00\r\n") {
		return -1, fmt.Errorf("adb: invalid shell TERM %q", term)
	}

	conn, err := c.dial(ctx)
	if err != nil {
		return -1, err
	}
	unbind := bindContext(ctx, conn)
	defer func() {
		unbind()
		_ = conn.Close()
	}()

	if err := selectTransport(ctx, conn, serial); err != nil {
		return -1, err
	}
	service := fmt.Sprintf("shell,v2,TERM=%s:%s", term, command)
	if err := sendService(ctx, conn, service); err != nil {
		return -1, err
	}

	// Stream stdin if provided, otherwise immediately signal EOF on remote stdin
	// (equivalent to `adb shell -n`) so non-interactive commands never stall on stdin.
	// When no stdin is supplied, ignore advisory CloseStdin write errors in case a
	// fast remote command already emitted EXIT and closed the transport.
	var stdinStop chan struct{}
	if opts.Stdin != nil {
		stdinStop = make(chan struct{})
		go pumpShellV2Stdin(conn, opts.Stdin, stdinStop)
	} else {
		_ = writeShellV2Packet(conn, shellV2IDCloseStdin, nil)
	}

	exitCode, readErr := readShellV2Frames(conn, stdout, stderr)
	if stdinStop != nil {
		// Signal pump goroutine to stop and close transport immediately; do NOT block
		// waiting on opts.Stdin.Read which may be a caller-controlled blocking pipe.
		close(stdinStop)
		unbind()
		_ = conn.Close()
	}
	if readErr != nil {
		return -1, wrapIOError(ctx, readErr)
	}
	return exitCode, nil
}

func pumpShellV2Stdin(w io.Writer, r io.Reader, stop <-chan struct{}) {
	buf := make([]byte, 32*1024)
	for {
		select {
		case <-stop:
			return
		default:
		}
		n, err := r.Read(buf)
		if n > 0 {
			select {
			case <-stop:
				return
			default:
			}
			if werr := writeShellV2Packet(w, shellV2IDStdin, buf[:n]); werr != nil {
				return
			}
		}
		if err != nil {
			if errors.Is(err, io.EOF) {
				select {
				case <-stop:
					return
				default:
					_ = writeShellV2Packet(w, shellV2IDCloseStdin, nil)
				}
			}
			return
		}
	}
}

func writeShellV2Packet(w io.Writer, id byte, payload []byte) error {
	var hdr [5]byte
	hdr[0] = id
	binary.LittleEndian.PutUint32(hdr[1:5], uint32(len(payload)))
	if _, err := w.Write(hdr[:]); err != nil {
		return err
	}
	if len(payload) > 0 {
		if _, err := w.Write(payload); err != nil {
			return err
		}
	}
	return nil
}

func readShellV2Frames(r io.Reader, stdout, stderr io.Writer) (int, error) {
	var hdr [5]byte
	var buf []byte
	exitCode := -1
	hasExit := false

	for {
		_, err := io.ReadFull(r, hdr[:])
		if err != nil {
			if errors.Is(err, io.EOF) {
				if hasExit {
					return exitCode, nil
				}
				return -1, ErrShellProtocolTruncated
			}
			if errors.Is(err, io.ErrUnexpectedEOF) {
				return -1, fmt.Errorf("%w: truncated frame header (%v)", ErrShellProtocolTruncated, err)
			}
			return -1, err
		}

		id := hdr[0]
		length := binary.LittleEndian.Uint32(hdr[1:5])
		if length > maxShellV2PacketBytes {
			return -1, &ProtocolError{
				Service: "shell,v2",
				Message: fmt.Sprintf("packet length %d exceeds ceiling %d", length, maxShellV2PacketBytes),
			}
		}

		if int(length) > cap(buf) {
			buf = make([]byte, length)
		}
		payload := buf[:length]
		if length > 0 {
			if _, err := io.ReadFull(r, payload); err != nil {
				if errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) {
					return -1, fmt.Errorf("%w: truncated frame payload (%v)", ErrShellProtocolTruncated, err)
				}
				return -1, err
			}
		}

		switch id {
		case shellV2IDStdout:
			if stdout != nil && len(payload) > 0 {
				if _, err := stdout.Write(payload); err != nil {
					return -1, err
				}
			}
		case shellV2IDStderr:
			if stderr != nil && len(payload) > 0 {
				if _, err := stderr.Write(payload); err != nil {
					return -1, err
				}
			}
		case shellV2IDExit:
			if len(payload) < 1 {
				return -1, &ProtocolError{Service: "shell,v2", Message: "empty EXIT packet"}
			}
			exitCode = int(payload[0])
			hasExit = true
		default:
			// Ignore forward-compatible informational packet IDs if ever sent by adbd.
		}
	}
}

type cappedPairWriter struct {
	mu        sync.Mutex
	remaining int
	truncated bool
}

type cappedChildWriter struct {
	parent *cappedPairWriter
	dst    *bytes.Buffer
}

func (w *cappedChildWriter) Write(p []byte) (int, error) {
	w.parent.mu.Lock()
	defer w.parent.mu.Unlock()
	if w.parent.remaining <= 0 {
		w.parent.truncated = true
		return len(p), nil
	}
	if len(p) <= w.parent.remaining {
		w.parent.remaining -= len(p)
		_, _ = w.dst.Write(p)
		return len(p), nil
	}
	_, _ = w.dst.Write(p[:w.parent.remaining])
	w.parent.remaining = 0
	w.parent.truncated = true
	return len(p), nil
}

// CLIExec delegates low-frequency complex ADB CLI commands (such as `bugreport`
// or `install-multiple`) to the host's official `adb` binary while pinning
// ADB_SERVER_SOCKET to this client's configured server address (ADR-0075 D1).
func (c *Client) CLIExec(ctx context.Context, serial string, args ...string) (ShellResult, error) {
	bin := c.ADBBinary
	if bin == "" {
		bin = "adb"
	}
	fullArgs := make([]string, 0, len(args)+2)
	if s := strings.TrimSpace(serial); s != "" {
		fullArgs = append(fullArgs, "-s", s)
	}
	fullArgs = append(fullArgs, args...)

	cmd := exec.CommandContext(ctx, bin, fullArgs...)
	cmd.Env = withADBServerEnv(minimalCLIEnv(), c.Addr)
	configureCLIExecProcessGroup(cmd)
	var outBuf, errBuf bytes.Buffer
	lim := &cappedPairWriter{remaining: DefaultMaxShellOutputBytes}
	cmd.Stdout = &cappedChildWriter{parent: lim, dst: &outBuf}
	cmd.Stderr = &cappedChildWriter{parent: lim, dst: &errBuf}
	err := cmd.Run()
	res := ShellResult{
		Stdout:    outBuf.Bytes(),
		Stderr:    errBuf.Bytes(),
		Truncated: lim.truncated,
	}
	if err != nil {
		res.ExitCode = -1
		var exitErr *exec.ExitError
		if errors.As(err, &exitErr) {
			res.ExitCode = exitErr.ExitCode()
		}
		if ctxErr := ctx.Err(); ctxErr != nil {
			return res, ctxErr
		}
		if exitErr != nil {
			return res, nil
		}
		return res, err
	}
	return res, nil
}

// minimalCLIEnv returns only the small allowlist of host environment variables
// needed by the adb CLI, preventing secret/token leakage into child processes.
func minimalCLIEnv() []string {
	allowed := map[string]bool{
		"PATH":   true,
		"HOME":   true,
		"TMPDIR": true,
		"LC_ALL": true,
		"LANG":   true,
	}
	env := make([]string, 0, len(allowed)+1)
	hasPath := false
	for _, kv := range os.Environ() {
		key, _, ok := strings.Cut(kv, "=")
		if !ok || !allowed[key] {
			continue
		}
		if key == "PATH" {
			hasPath = true
		}
		env = append(env, kv)
	}
	if !hasPath {
		env = append(env, "PATH=/usr/local/bin:/usr/bin:/bin")
	}
	return env
}

func withADBServerEnv(base []string, addr string) []string {
	env := make([]string, 0, len(base)+1)
	for _, kv := range base {
		if strings.HasPrefix(kv, "ADB_SERVER_SOCKET=") || strings.HasPrefix(kv, "ANDROID_ADB_SERVER_PORT=") {
			continue
		}
		env = append(env, kv)
	}
	if host, port, err := net.SplitHostPort(addr); err == nil {
		env = append(env, "ADB_SERVER_SOCKET=tcp:"+net.JoinHostPort(host, port))
	}
	return env
}
