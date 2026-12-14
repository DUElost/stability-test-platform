// Package adb implements a native Go client for the Android Debug Bridge (ADB)
// server TCP smart-socket wire protocol (default 127.0.0.1:5037), per ADR-0075 D1.
//
// High-frequency operations (host:track-devices, host:devices-l, shell,v2, and
// sync STAT/LIST/RECV/SEND) talk directly over TCP without spawning adb CLI
// subprocesses. Low-frequency complex commands can use Client.CLIExec.
package adb

import (
	"context"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"strconv"
	"strings"
	"time"
)

const (
	// DefaultServerAddr is the standard local ADB server TCP endpoint.
	DefaultServerAddr = "127.0.0.1:5037"

	// DefaultDialTimeout bounds TCP connection establishment to the local adb server.
	DefaultDialTimeout = 5 * time.Second

	// maxSmartSocketPayload is the ADB 4-hex-digit length prefix ceiling (0xFFFF).
	maxSmartSocketPayload = 0xFFFF

	// maxFailMessageLen caps unexpected/malicious FAIL payload allocations.
	maxFailMessageLen = 64 * 1024
)

var (
	// ErrDeviceNotFound indicates adb server has no transport matching the serial.
	ErrDeviceNotFound = errors.New("adb: device not found")

	// ErrDeviceOffline indicates the target device transport is currently offline.
	ErrDeviceOffline = errors.New("adb: device offline")

	// ErrDeviceUnauthorized indicates USB debugging is not yet authorized on device.
	ErrDeviceUnauthorized = errors.New("adb: device unauthorized")

	// ErrInvalidCommand indicates an empty or NUL-containing shell/service request.
	ErrInvalidCommand = errors.New("adb: invalid command")

	// ErrShellProtocolTruncated indicates the shell,v2 stream closed before an EXIT packet.
	ErrShellProtocolTruncated = errors.New("adb: shell,v2 stream closed without exit code")

	// ErrSyncTruncated indicates a sync transfer closed before DONE/OKAY confirmation.
	ErrSyncTruncated = errors.New("adb: sync stream closed before completion")
)

// ProtocolError represents a FAIL or framing error returned by the ADB server.
type ProtocolError struct {
	Service string
	Message string
	Cause   error
}

func (e *ProtocolError) Error() string {
	if e.Service != "" {
		return fmt.Sprintf("adb protocol error (%s): %s", e.Service, e.Message)
	}
	return fmt.Sprintf("adb protocol error: %s", e.Message)
}

func (e *ProtocolError) Unwrap() error {
	return e.Cause
}

// ResolveServerAddr resolves the ADB server TCP address using standard ADB
// environment precedence: explicit addr > ADB_SERVER_SOCKET > ANDROID_ADB_SERVER_PORT > 127.0.0.1:5037.
func ResolveServerAddr(explicit string) (string, error) {
	if addr := strings.TrimSpace(explicit); addr != "" {
		return normalizeTCPAddr(addr)
	}
	if sock := strings.TrimSpace(os.Getenv("ADB_SERVER_SOCKET")); sock != "" {
		return normalizeTCPAddr(sock)
	}
	if portRaw := strings.TrimSpace(os.Getenv("ANDROID_ADB_SERVER_PORT")); portRaw != "" {
		port, err := strconv.Atoi(portRaw)
		if err != nil || port < 1 || port > 65535 {
			return "", fmt.Errorf("adb: invalid ANDROID_ADB_SERVER_PORT %q", portRaw)
		}
		return net.JoinHostPort("127.0.0.1", strconv.Itoa(port)), nil
	}
	return DefaultServerAddr, nil
}

func normalizeTCPAddr(raw string) (string, error) {
	s := strings.TrimSpace(raw)
	if strings.HasPrefix(s, "tcp:") {
		s = strings.TrimPrefix(s, "tcp:")
		if !strings.Contains(s, ":") {
			port, err := strconv.Atoi(s)
			if err != nil || port < 1 || port > 65535 {
				return "", fmt.Errorf("adb: invalid tcp socket port %q", raw)
			}
			return net.JoinHostPort("127.0.0.1", strconv.Itoa(port)), nil
		}
	}
	if strings.Contains(s, "://") || strings.HasPrefix(s, "localfilesystem:") || strings.HasPrefix(s, "localabstract:") {
		return "", fmt.Errorf("adb: unsupported non-tcp server socket %q", raw)
	}
	host, portRaw, err := net.SplitHostPort(s)
	if err != nil {
		return "", fmt.Errorf("adb: invalid server address %q: %w", raw, err)
	}
	if strings.TrimSpace(host) == "" {
		return "", fmt.Errorf("adb: missing host in server address %q", raw)
	}
	port, err := strconv.Atoi(portRaw)
	if err != nil || port < 1 || port > 65535 {
		return "", fmt.Errorf("adb: invalid port %q in server address %q", portRaw, raw)
	}
	return net.JoinHostPort(host, strconv.Itoa(port)), nil
}

// bindContext wires context cancellation and deadline to a net.Conn without
// spawning background goroutines. Callers must invoke the returned cleanup func.
//
// We intentionally drive conn.SetDeadline exclusively from context.AfterFunc
// (never directly from ctx.Deadline()) so the socket only unblocks AFTER ctx.Err()
// is guaranteed non-nil, eliminating the netpoller vs. context timer race.
func bindContext(ctx context.Context, conn net.Conn) func() {
	if ctx.Err() != nil {
		_ = conn.SetDeadline(time.Unix(1, 0))
		return func() {}
	}
	stop := context.AfterFunc(ctx, func() {
		// Set a past deadline to immediately unblock any in-flight Read/Write.
		_ = conn.SetDeadline(time.Unix(1, 0))
	})
	return func() {
		stop()
		// Clear deadline only if context did not cancel (ignore errors on closed conn).
		if ctx.Err() == nil {
			_ = conn.SetDeadline(time.Time{})
		}
	}
}

// wrapIOError converts a deadline error caused by context cancellation back to ctx.Err().
func wrapIOError(ctx context.Context, err error) error {
	if err == nil {
		return nil
	}
	if ctxErr := ctx.Err(); ctxErr != nil {
		return ctxErr
	}
	return err
}

// writeSmartRequest sends a 4-hex-digit length-prefixed ADB service request.
func writeSmartRequest(w io.Writer, service string) error {
	if len(service) == 0 {
		return ErrInvalidCommand
	}
	if len(service) > maxSmartSocketPayload {
		return fmt.Errorf("adb: request exceeds %d bytes (%d)", maxSmartSocketPayload, len(service))
	}
	if strings.IndexByte(service, 0) >= 0 {
		return ErrInvalidCommand
	}
	buf := make([]byte, 4+len(service))
	fmt.Fprintf(&fixedWriter{buf: buf[:4]}, "%04x", len(service))
	copy(buf[4:], service)
	_, err := w.Write(buf)
	return err
}

type fixedWriter struct {
	buf []byte
	off int
}

func (f *fixedWriter) Write(p []byte) (int, error) {
	n := copy(f.buf[f.off:], p)
	f.off += n
	return n, nil
}

// readHexLength reads a 4-byte ASCII hexadecimal length prefix.
func readHexLength(r io.Reader) (int, error) {
	var hdr [4]byte
	if _, err := io.ReadFull(r, hdr[:]); err != nil {
		return 0, err
	}
	var decoded [2]byte
	if _, err := hex.Decode(decoded[:], hdr[:]); err != nil {
		return 0, &ProtocolError{Message: fmt.Sprintf("invalid hex length %q", string(hdr[:]))}
	}
	return int(decoded[0])<<8 | int(decoded[1]), nil
}

// readLengthPrefixed reads a 4-hex-digit length prefix followed by that many bytes.
func readLengthPrefixed(r io.Reader, maxLen int) ([]byte, error) {
	n, err := readHexLength(r)
	if err != nil {
		return nil, err
	}
	if maxLen > 0 && n > maxLen {
		return nil, &ProtocolError{Message: fmt.Sprintf("payload length %d exceeds limit %d", n, maxLen)}
	}
	if n == 0 {
		return nil, nil
	}
	buf := make([]byte, n)
	if _, err := io.ReadFull(r, buf); err != nil {
		return nil, err
	}
	return buf, nil
}

// readStatus reads the 4-byte ADB status header ("OKAY" or "FAIL").
func readStatus(r io.Reader, service string) error {
	var status [4]byte
	if _, err := io.ReadFull(r, status[:]); err != nil {
		return err
	}
	switch string(status[:]) {
	case "OKAY":
		return nil
	case "FAIL":
		msgBytes, err := readLengthPrefixed(r, maxFailMessageLen)
		if err != nil {
			return &ProtocolError{Service: service, Message: fmt.Sprintf("failed reading FAIL reason: %v", err)}
		}
		return classifyFail(service, string(msgBytes))
	default:
		return &ProtocolError{
			Service: service,
			Message: fmt.Sprintf("unexpected status %q", string(status[:])),
		}
	}
}

func classifyFail(service, msg string) error {
	lower := strings.ToLower(msg)
	var cause error
	switch {
	case strings.Contains(lower, "device") && strings.Contains(lower, "not found"):
		cause = ErrDeviceNotFound
	case strings.Contains(lower, "device offline"):
		cause = ErrDeviceOffline
	case strings.Contains(lower, "unauthorized"):
		cause = ErrDeviceUnauthorized
	}
	return &ProtocolError{
		Service: service,
		Message: msg,
		Cause:   cause,
	}
}

// sendService sends an ADB service request and verifies the "OKAY" response.
func sendService(ctx context.Context, conn net.Conn, service string) error {
	if err := writeSmartRequest(conn, service); err != nil {
		return wrapIOError(ctx, err)
	}
	if err := readStatus(conn, service); err != nil {
		return wrapIOError(ctx, err)
	}
	return nil
}

// selectTransport switches an open ADB smart-socket connection to a target device transport.
func selectTransport(ctx context.Context, conn net.Conn, serial string) error {
	s := strings.TrimSpace(serial)
	if s == "" || strings.IndexByte(s, 0) >= 0 || strings.ContainsAny(s, "\r\n") {
		return fmt.Errorf("adb: invalid device serial %q", serial)
	}
	return sendService(ctx, conn, "host:transport:"+s)
}
