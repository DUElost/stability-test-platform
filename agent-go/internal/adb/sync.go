package adb

import (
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
	"strings"
	"time"
)

const (
	// SyncChunkSize is the canonical ADB sync DATA payload size (64 KiB).
	SyncChunkSize = 64 * 1024

	// maxSyncChunkSize allows slightly oversized DATA frames while bounding memory.
	maxSyncChunkSize = 1024 * 1024

	// maxSyncPathLen caps ADB sync remote path length (AOSP SYNC_MAX_PATH = 1024, allow 4096).
	maxSyncPathLen = 4096
)

// FileStat holds remote file metadata returned by ADB sync STAT/STA2.
type FileStat struct {
	Mode    uint32
	Size    uint64
	ModTime time.Time
}

// IsDir reports whether the remote POSIX mode indicates a directory.
func (s FileStat) IsDir() bool {
	return (s.Mode & 0o170000) == 0o040000
}

// DirEntry describes a single entry returned by ADB sync LIST.
type DirEntry struct {
	Name    string
	Mode    uint32
	Size    uint32
	ModTime time.Time
}

// IsDir reports whether the directory entry is a subdirectory.
func (e DirEntry) IsDir() bool {
	return (e.Mode & 0o170000) == 0o040000
}

// PullResult summarizes a completed streaming sync RECV transfer.
type PullResult struct {
	Bytes     int64
	SHA256Hex string
}

// PushResult summarizes a completed streaming sync SEND transfer.
type PushResult struct {
	Bytes     int64
	SHA256Hex string
}

func (c *Client) openSync(ctx context.Context, serial string) (net.Conn, func(), error) {
	conn, err := c.dial(ctx)
	if err != nil {
		return nil, nil, err
	}
	unbind := bindContext(ctx, conn)
	if err := selectTransport(ctx, conn, serial); err != nil {
		unbind()
		_ = conn.Close()
		return nil, nil, err
	}
	if err := sendService(ctx, conn, "sync:"); err != nil {
		unbind()
		_ = conn.Close()
		return nil, nil, err
	}
	return conn, unbind, nil
}

func validateSyncPath(path string) error {
	if path == "" || len(path) > maxSyncPathLen || strings.IndexByte(path, 0) >= 0 {
		return fmt.Errorf("adb sync: invalid remote path %q", path)
	}
	return nil
}

func writeSyncRequest(w io.Writer, id string, arg []byte) error {
	var hdr [8]byte
	copy(hdr[:4], id)
	binary.LittleEndian.PutUint32(hdr[4:8], uint32(len(arg)))
	if _, err := w.Write(hdr[:]); err != nil {
		return err
	}
	if len(arg) > 0 {
		if _, err := w.Write(arg); err != nil {
			return err
		}
	}
	return nil
}

func writeSyncQuit(w io.Writer) {
	var hdr [8]byte
	copy(hdr[:4], "QUIT")
	_, _ = w.Write(hdr[:])
}

func readSyncFail(r io.Reader, op string) error {
	var lenBuf [4]byte
	if _, err := io.ReadFull(r, lenBuf[:]); err != nil {
		return &ProtocolError{Service: "sync:" + op, Message: fmt.Sprintf("truncated FAIL header: %v", err)}
	}
	n := binary.LittleEndian.Uint32(lenBuf[:])
	if n > maxFailMessageLen {
		return &ProtocolError{Service: "sync:" + op, Message: fmt.Sprintf("FAIL message too large (%d)", n)}
	}
	msg := make([]byte, n)
	if n > 0 {
		if _, err := io.ReadFull(r, msg); err != nil {
			return &ProtocolError{Service: "sync:" + op, Message: fmt.Sprintf("truncated FAIL body: %v", err)}
		}
	}
	text := string(msg)
	var cause error
	lower := strings.ToLower(text)
	if strings.Contains(lower, "no such file") || strings.Contains(lower, "does not exist") {
		cause = os.ErrNotExist
	}
	return &ProtocolError{Service: "sync:" + op, Message: text, Cause: cause}
}

// Stat queries remote file metadata via ADB sync STAT (v1).
// If the remote path does not exist, os.ErrNotExist is returned.
func (c *Client) Stat(ctx context.Context, serial, remotePath string) (FileStat, error) {
	if err := validateSyncPath(remotePath); err != nil {
		return FileStat{}, err
	}
	conn, unbind, err := c.openSync(ctx, serial)
	if err != nil {
		return FileStat{}, err
	}
	defer conn.Close()
	defer unbind()

	if err := writeSyncRequest(conn, "STAT", []byte(remotePath)); err != nil {
		return FileStat{}, wrapIOError(ctx, err)
	}
	var idBuf [4]byte
	if _, err := io.ReadFull(conn, idBuf[:]); err != nil {
		return FileStat{}, wrapIOError(ctx, err)
	}
	switch string(idBuf[:]) {
	case "STAT":
		var body [12]byte
		if _, err := io.ReadFull(conn, body[:]); err != nil {
			return FileStat{}, wrapIOError(ctx, err)
		}
		writeSyncQuit(conn)
		mode := binary.LittleEndian.Uint32(body[0:4])
		size := binary.LittleEndian.Uint32(body[4:8])
		mtime := binary.LittleEndian.Uint32(body[8:12])
		if mode == 0 && size == 0 && mtime == 0 {
			return FileStat{}, os.ErrNotExist
		}
		return FileStat{
			Mode:    mode,
			Size:    uint64(size),
			ModTime: time.Unix(int64(mtime), 0).UTC(),
		}, nil
	case "FAIL":
		return FileStat{}, wrapIOError(ctx, readSyncFail(conn, "STAT"))
	default:
		return FileStat{}, &ProtocolError{
			Service: "sync:STAT",
			Message: fmt.Sprintf("unexpected response id %q", string(idBuf[:])),
		}
	}
}

// Stat64 queries remote file metadata via ADB sync STA2 (64-bit size/mtime),
// falling back automatically to v1 Stat when the target adbd does not support STA2
// (whether adbd closes the socket or replies FAIL and keeps the sync session open).
func (c *Client) Stat64(ctx context.Context, serial, remotePath string) (FileStat, error) {
	if err := validateSyncPath(remotePath); err != nil {
		return FileStat{}, err
	}
	conn, unbind, err := c.openSync(ctx, serial)
	if err != nil {
		return FileStat{}, err
	}

	if err := writeSyncRequest(conn, "STA2", []byte(remotePath)); err != nil {
		unbind()
		_ = conn.Close()
		return FileStat{}, wrapIOError(ctx, err)
	}

	var idBuf [4]byte
	_, err = io.ReadFull(conn, idBuf[:])
	if err == nil && string(idBuf[:]) == "STA2" {
		var body [68]byte
		_, err = io.ReadFull(conn, body[:])
		unbind()
		if err == nil {
			writeSyncQuit(conn)
			_ = conn.Close()
			errno := binary.LittleEndian.Uint32(body[0:4])
			if errno != 0 {
				// POSIX ENOENT = 2 on Linux/Android.
				if errno == 2 {
					return FileStat{}, os.ErrNotExist
				}
				return FileStat{}, &ProtocolError{
					Service: "sync:STA2",
					Message: fmt.Sprintf("remote stat errno=%d", errno),
				}
			}
			mode := binary.LittleEndian.Uint32(body[20:24])
			size := binary.LittleEndian.Uint64(body[36:44])
			mtime := int64(binary.LittleEndian.Uint64(body[52:60]))
			return FileStat{
				Mode:    mode,
				Size:    size,
				ModTime: time.Unix(mtime, 0).UTC(),
			}, nil
		}
		_ = conn.Close()
		if ctx.Err() != nil {
			return FileStat{}, ctx.Err()
		}
		return c.Stat(ctx, serial, remotePath)
	}
	if err == nil && string(idBuf[:]) == "FAIL" {
		// Consume the FAIL payload immediately instead of waiting for 72 bytes on a keep-alive sync socket.
		failErr := readSyncFail(conn, "STA2")
		writeSyncQuit(conn)
		unbind()
		_ = conn.Close()
		if ctx.Err() != nil {
			return FileStat{}, ctx.Err()
		}
		if errors.Is(failErr, os.ErrNotExist) {
			return FileStat{}, os.ErrNotExist
		}
		return c.Stat(ctx, serial, remotePath)
	}
	unbind()
	_ = conn.Close()
	if ctx.Err() != nil {
		return FileStat{}, ctx.Err()
	}
	// Fallback to universal v1 STAT on adbd implementations without stat_v2.
	return c.Stat(ctx, serial, remotePath)
}

// List lists remote directory entries via ADB sync LIST.
func (c *Client) List(ctx context.Context, serial, remoteDir string) ([]DirEntry, error) {
	if err := validateSyncPath(remoteDir); err != nil {
		return nil, err
	}
	conn, unbind, err := c.openSync(ctx, serial)
	if err != nil {
		return nil, err
	}
	defer conn.Close()
	defer unbind()

	if err := writeSyncRequest(conn, "LIST", []byte(remoteDir)); err != nil {
		return nil, wrapIOError(ctx, err)
	}

	var entries []DirEntry
	var idBuf [4]byte
	var meta [16]byte
	for {
		if _, err := io.ReadFull(conn, idBuf[:]); err != nil {
			return nil, wrapIOError(ctx, err)
		}
		switch string(idBuf[:]) {
		case "DENT":
			if _, err := io.ReadFull(conn, meta[:]); err != nil {
				return nil, wrapIOError(ctx, err)
			}
			mode := binary.LittleEndian.Uint32(meta[0:4])
			size := binary.LittleEndian.Uint32(meta[4:8])
			mtime := binary.LittleEndian.Uint32(meta[8:12])
			nameLen := binary.LittleEndian.Uint32(meta[12:16])
			if nameLen > maxSyncPathLen {
				return nil, &ProtocolError{
					Service: "sync:LIST",
					Message: fmt.Sprintf("DENT name length %d exceeds limit", nameLen),
				}
			}
			nameBytes := make([]byte, nameLen)
			if nameLen > 0 {
				if _, err := io.ReadFull(conn, nameBytes); err != nil {
					return nil, wrapIOError(ctx, err)
				}
			}
			entries = append(entries, DirEntry{
				Name:    string(nameBytes),
				Mode:    mode,
				Size:    size,
				ModTime: time.Unix(int64(mtime), 0).UTC(),
			})
		case "DONE":
			// DONE carries 16 zero bytes in LIST responses (matches DENT struct size).
			if _, err := io.ReadFull(conn, meta[:]); err != nil {
				return nil, wrapIOError(ctx, err)
			}
			writeSyncQuit(conn)
			return entries, nil
		case "FAIL":
			return nil, wrapIOError(ctx, readSyncFail(conn, "LIST"))
		default:
			return nil, &ProtocolError{
				Service: "sync:LIST",
				Message: fmt.Sprintf("unexpected response id %q", string(idBuf[:])),
			}
		}
	}
}

// Pull streams a remote file via ADB sync RECV directly into dst using a fixed
// 64 KiB buffer (O(1) RAM even for multi-GB archives) while computing SHA256.
// If the stream closes before DONE confirmation, ErrSyncTruncated is returned.
func (c *Client) Pull(ctx context.Context, serial, remotePath string, dst io.Writer) (PullResult, error) {
	if err := validateSyncPath(remotePath); err != nil {
		return PullResult{}, err
	}
	if dst == nil {
		return PullResult{}, errors.New("adb sync: nil destination writer")
	}
	conn, unbind, err := c.openSync(ctx, serial)
	if err != nil {
		return PullResult{}, err
	}
	defer conn.Close()
	defer unbind()

	if err := writeSyncRequest(conn, "RECV", []byte(remotePath)); err != nil {
		return PullResult{}, wrapIOError(ctx, err)
	}

	hasher := sha256.New()
	var total int64
	var idBuf [4]byte
	var lenBuf [4]byte
	buf := make([]byte, SyncChunkSize)

	for {
		if _, err := io.ReadFull(conn, idBuf[:]); err != nil {
			if errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) {
				return PullResult{Bytes: total}, wrapIOError(ctx, ErrSyncTruncated)
			}
			return PullResult{Bytes: total}, wrapIOError(ctx, err)
		}
		switch string(idBuf[:]) {
		case "DATA":
			if _, err := io.ReadFull(conn, lenBuf[:]); err != nil {
				if errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) {
					return PullResult{Bytes: total}, wrapIOError(ctx, ErrSyncTruncated)
				}
				return PullResult{Bytes: total}, wrapIOError(ctx, err)
			}
			chunkLen := binary.LittleEndian.Uint32(lenBuf[:])
			if chunkLen > maxSyncChunkSize {
				return PullResult{Bytes: total}, &ProtocolError{
					Service: "sync:RECV",
					Message: fmt.Sprintf("DATA chunk length %d exceeds limit %d", chunkLen, maxSyncChunkSize),
				}
			}
			if int(chunkLen) > cap(buf) {
				buf = make([]byte, chunkLen)
			}
			chunk := buf[:chunkLen]
			if chunkLen > 0 {
				if _, err := io.ReadFull(conn, chunk); err != nil {
					if errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) {
						return PullResult{Bytes: total}, wrapIOError(ctx, ErrSyncTruncated)
					}
					return PullResult{Bytes: total}, wrapIOError(ctx, err)
				}
				if _, err := dst.Write(chunk); err != nil {
					return PullResult{Bytes: total}, err
				}
				_, _ = hasher.Write(chunk)
				total += int64(chunkLen)
			}
		case "DONE":
			// DONE carries 4 trailing zero bytes.
			if _, err := io.ReadFull(conn, lenBuf[:]); err != nil {
				return PullResult{Bytes: total}, wrapIOError(ctx, ErrSyncTruncated)
			}
			writeSyncQuit(conn)
			return PullResult{
				Bytes:     total,
				SHA256Hex: hex.EncodeToString(hasher.Sum(nil)),
			}, nil
		case "FAIL":
			return PullResult{Bytes: total}, wrapIOError(ctx, readSyncFail(conn, "RECV"))
		default:
			return PullResult{Bytes: total}, &ProtocolError{
				Service: "sync:RECV",
				Message: fmt.Sprintf("unexpected response id %q", string(idBuf[:])),
			}
		}
	}
}

// Push streams src to remotePath via ADB sync SEND in 64 KiB DATA chunks and
// commits with DONE(mtime), verifying the final OKAY/FAIL status.
func (c *Client) Push(
	ctx context.Context,
	serial, remotePath string,
	mode fs.FileMode,
	mtime time.Time,
	src io.Reader,
) (PushResult, error) {
	if err := validateSyncPath(remotePath); err != nil {
		return PushResult{}, err
	}
	if strings.Contains(remotePath, ",") {
		return PushResult{}, fmt.Errorf("adb sync SEND: remote path must not contain comma: %q", remotePath)
	}
	if src == nil {
		return PushResult{}, errors.New("adb sync: nil source reader")
	}
	if mode == 0 {
		mode = 0o644
	}
	if mtime.IsZero() {
		mtime = time.Now()
	}

	conn, unbind, err := c.openSync(ctx, serial)
	if err != nil {
		return PushResult{}, err
	}
	defer conn.Close()
	defer unbind()

	posixMode := fileModeToPOSIX(mode) | 0o100000 // S_IFREG
	spec := fmt.Sprintf("%s,%d", remotePath, posixMode)
	if err := writeSyncRequest(conn, "SEND", []byte(spec)); err != nil {
		return PushResult{}, wrapIOError(ctx, err)
	}

	hasher := sha256.New()
	var total int64
	buf := make([]byte, SyncChunkSize)
	for {
		n, rerr := src.Read(buf)
		if n > 0 {
			if err := writeSyncRequest(conn, "DATA", buf[:n]); err != nil {
				return PushResult{Bytes: total}, wrapIOError(ctx, err)
			}
			_, _ = hasher.Write(buf[:n])
			total += int64(n)
		}
		if rerr != nil {
			if errors.Is(rerr, io.EOF) {
				break
			}
			return PushResult{Bytes: total}, rerr
		}
	}

	var doneHdr [8]byte
	copy(doneHdr[:4], "DONE")
	binary.LittleEndian.PutUint32(doneHdr[4:8], uint32(mtime.Unix()))
	if _, err := conn.Write(doneHdr[:]); err != nil {
		return PushResult{Bytes: total}, wrapIOError(ctx, err)
	}

	var statusID [4]byte
	if _, err := io.ReadFull(conn, statusID[:]); err != nil {
		if errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) {
			return PushResult{Bytes: total}, wrapIOError(ctx, ErrSyncTruncated)
		}
		return PushResult{Bytes: total}, wrapIOError(ctx, err)
	}
	switch string(statusID[:]) {
	case "OKAY":
		var zero [4]byte
		if _, err := io.ReadFull(conn, zero[:]); err != nil {
			return PushResult{Bytes: total}, wrapIOError(ctx, ErrSyncTruncated)
		}
		writeSyncQuit(conn)
		return PushResult{
			Bytes:     total,
			SHA256Hex: hex.EncodeToString(hasher.Sum(nil)),
		}, nil
	case "FAIL":
		return PushResult{Bytes: total}, wrapIOError(ctx, readSyncFail(conn, "SEND"))
	default:
		return PushResult{Bytes: total}, &ProtocolError{
			Service: "sync:SEND",
			Message: fmt.Sprintf("unexpected status id %q", string(statusID[:])),
		}
	}
}

func fileModeToPOSIX(mode fs.FileMode) uint32 {
	out := uint32(mode.Perm())
	if mode&fs.ModeSetuid != 0 {
		out |= 0o4000
	}
	if mode&fs.ModeSetgid != 0 {
		out |= 0o2000
	}
	if mode&fs.ModeSticky != 0 {
		out |= 0o1000
	}
	// Also preserve callers passing raw POSIX special bits directly (e.g., 0o4755).
	out |= uint32(mode) & 0o7000
	return out
}
