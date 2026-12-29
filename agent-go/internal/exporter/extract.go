package exporter

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/klauspost/compress/zstd"
	"golang.org/x/sys/unix"
)

const (
	DefaultMaxArchiveBytes          int64 = 4 * 1024 * 1024 * 1024 // 4 GiB compressed archive cap
	DefaultMaxExtractedBytes        int64 = 8 * 1024 * 1024 * 1024 // 8 GiB extracted total cap
	DefaultMaxSingleFileBytes       int64 = 2 * 1024 * 1024 * 1024 // 2 GiB single file cap
	DefaultMaxExtractedFiles        int   = 50000
	DefaultMaxExtractedDirs         int   = 10000
	DefaultMaxAEEExtractOutputBytes int   = 1024 * 1024 // 1 MiB combined stdout/stderr cap
	DefaultDecExtractTimeout              = 300 * time.Second
)

// ExtractLimits bounds safe tar+zstd extraction against zip bombs and hostile archives.
type ExtractLimits struct {
	MaxArchiveBytes    int64
	MaxExtractedBytes  int64
	MaxSingleFileBytes int64
	MaxFiles           int
	MaxDirs            int
}

func (l ExtractLimits) withDefaults() ExtractLimits {
	if l.MaxArchiveBytes <= 0 {
		l.MaxArchiveBytes = DefaultMaxArchiveBytes
	}
	if l.MaxExtractedBytes <= 0 {
		l.MaxExtractedBytes = DefaultMaxExtractedBytes
	}
	if l.MaxSingleFileBytes <= 0 {
		l.MaxSingleFileBytes = DefaultMaxSingleFileBytes
	}
	if l.MaxFiles <= 0 {
		l.MaxFiles = DefaultMaxExtractedFiles
	}
	if l.MaxDirs <= 0 {
		l.MaxDirs = DefaultMaxExtractedDirs
	}
	return l
}

// NewLoopbackHTTPClient returns an HTTP client that optionally dials a local S3
// loopback address (e.g. "127.0.0.1:9000") while preserving the presigned URL's
// Host header for S3 SigV4 verification (zero NIC traffic on 15.4 / 8.31).
func NewLoopbackHTTPClient(s3DialAddr string, timeout time.Duration) *http.Client {
	if timeout <= 0 {
		timeout = 15 * time.Minute
	}
	dialer := &net.Dialer{
		Timeout:   15 * time.Second,
		KeepAlive: 30 * time.Second,
	}
	dialOverride := strings.TrimSpace(s3DialAddr)
	tr := &http.Transport{
		Proxy:                 nil, // never route local S3 transfers through ambient HTTP proxies
		ForceAttemptHTTP2:     false,
		MaxIdleConns:          16,
		IdleConnTimeout:       60 * time.Second,
		ResponseHeaderTimeout: 60 * time.Second,
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			if dialOverride != "" {
				return dialer.DialContext(ctx, network, dialOverride)
			}
			return dialer.DialContext(ctx, network, addr)
		},
	}
	return &http.Client{
		Transport:     tr,
		Timeout:       timeout,
		CheckRedirect: refuseRedirect,
	}
}

// AssertNoSymlinkInAncestors walks every path component up to filesystem root and
// fails closed if any existing component is a symlink.
func AssertNoSymlinkInAncestors(p string) error {
	clean := filepath.Clean(p)
	cur := clean
	for {
		fi, err := os.Lstat(cur)
		if err == nil {
			if fi.Mode()&os.ModeSymlink != 0 {
				return fmt.Errorf("%w: %s", ErrSymlinkRejected, cur)
			}
		} else if !errors.Is(err, os.ErrNotExist) {
			return fmt.Errorf("exporter: lstat %s: %w", cur, err)
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			break
		}
		cur = parent
	}
	return nil
}

// DownloadAndVerifyArchive downloads a presigned object to dstPath while enforcing
// exact size_bytes and SHA-256 parity before returning.
func DownloadAndVerifyArchive(
	ctx context.Context,
	httpClient *http.Client,
	presignedURL string,
	dstPath string,
	expectedSHA256 string,
	expectedSize int64,
	maxBytes int64,
) error {
	wantSHA, err := ValidateSHA256Hex(expectedSHA256)
	if err != nil {
		return err
	}
	if expectedSize <= 0 {
		return fmt.Errorf("%w: expectedSize must be positive (%d)", ErrDigestMismatch, expectedSize)
	}
	if maxBytes <= 0 {
		maxBytes = DefaultMaxArchiveBytes
	}
	if expectedSize > maxBytes {
		return fmt.Errorf("%w: archive size %d exceeds cap %d", ErrArchiveLimitExceeded, expectedSize, maxBytes)
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, presignedURL, nil)
	if err != nil {
		return fmt.Errorf("exporter: build GET request: %w", err)
	}
	resp, err := httpClient.Do(req)
	if err != nil {
		return &TransientError{Err: fmt.Errorf("exporter: download archive: %w", err)}
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		snippet, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		httpErr := fmt.Errorf("exporter: presigned GET returned HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(snippet)))
		if resp.StatusCode >= 500 || resp.StatusCode == http.StatusTooManyRequests || resp.StatusCode == http.StatusRequestTimeout {
			return &TransientError{Err: httpErr}
		}
		return httpErr
	}

	out, err := os.OpenFile(dstPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC|unix.O_NOFOLLOW, 0o600)
	if err != nil {
		return fmt.Errorf("exporter: open archive temp file: %w", err)
	}
	cleanup := true
	defer func() {
		_ = out.Close()
		if cleanup {
			_ = os.Remove(dstPath)
		}
	}()

	hasher := sha256.New()
	limited := io.LimitReader(resp.Body, expectedSize+1)
	n, err := io.Copy(io.MultiWriter(out, hasher), limited)
	if err != nil {
		return &TransientError{Err: fmt.Errorf("exporter: stream archive body: %w", err)}
	}
	if n != expectedSize {
		return fmt.Errorf("%w: downloaded %d bytes, expected %d", ErrDigestMismatch, n, expectedSize)
	}
	actualSHA := hex.EncodeToString(hasher.Sum(nil))
	if actualSHA != wantSHA {
		return fmt.Errorf("%w: archive sha256=%s want=%s", ErrDigestMismatch, actualSHA, wantSHA)
	}
	if err := out.Sync(); err != nil {
		return fmt.Errorf("exporter: fsync archive: %w", err)
	}
	if err := out.Close(); err != nil {
		return fmt.Errorf("exporter: close archive: %w", err)
	}
	cleanup = false
	return nil
}

func validateArchiveRelPath(rawName string) (string, error) {
	if rawName == "" || strings.ContainsRune(rawName, '\x00') || strings.Contains(rawName, `\`) {
		return "", fmt.Errorf("%w: invalid tar name %q", ErrUnsafeArchiveEntry, rawName)
	}
	if strings.HasPrefix(rawName, "/") {
		return "", fmt.Errorf("%w: absolute tar path %q", ErrUnsafeArchiveEntry, rawName)
	}
	// Reject any raw ".." path segment (including intermediate "a/b/../c") BEFORE filepath.Clean.
	if strings.Contains(rawName, "..") {
		return "", fmt.Errorf("%w: path traversal tar entry %q", ErrUnsafeArchiveEntry, rawName)
	}
	for _, seg := range strings.Split(rawName, "/") {
		if seg == ".." || hasControlChars(seg) {
			return "", fmt.Errorf("%w: unsafe segment in tar entry %q", ErrUnsafeArchiveEntry, rawName)
		}
	}
	cleaned := filepath.Clean(filepath.FromSlash(rawName))
	if cleaned == "." {
		return "", nil
	}
	if cleaned == ".." || strings.HasPrefix(cleaned, ".."+string(filepath.Separator)) || filepath.IsAbs(cleaned) {
		return "", fmt.Errorf("%w: path traversal tar entry %q", ErrUnsafeArchiveEntry, rawName)
	}
	for _, seg := range strings.Split(filepath.ToSlash(cleaned), "/") {
		if seg == ".." || hasControlChars(seg) {
			return "", fmt.Errorf("%w: unsafe segment in tar entry %q", ErrUnsafeArchiveEntry, rawName)
		}
	}
	return cleaned, nil
}

// ExtractTarZstdSafe streams a verified .tar.zst archive into dstDir while rejecting
// traversal, symlinks, hardlinks, special files, and zip-bomb overflows. All writes
// are confined beneath dstDir via os.OpenRoot and unix.O_NOFOLLOW.
func ExtractTarZstdSafe(ctx context.Context, archivePath, dstDir string, limits ExtractLimits) (int, error) {
	limits = limits.withDefaults()
	if err := AssertNoSymlinkInAncestors(dstDir); err != nil {
		return 0, err
	}
	if err := os.MkdirAll(dstDir, 0o755); err != nil {
		return 0, fmt.Errorf("exporter: mkdir extract dir: %w", err)
	}
	absDst, err := filepath.Abs(dstDir)
	if err != nil {
		return 0, fmt.Errorf("exporter: abs extract dir: %w", err)
	}
	absDst = filepath.Clean(absDst)
	dstPrefix := absDst + string(filepath.Separator)

	dstRoot, err := os.OpenRoot(absDst)
	if err != nil {
		return 0, fmt.Errorf("exporter: open extract root: %w", err)
	}
	defer dstRoot.Close()

	in, err := os.Open(archivePath)
	if err != nil {
		return 0, fmt.Errorf("exporter: open archive: %w", err)
	}
	defer in.Close()

	zr, err := zstd.NewReader(in)
	if err != nil {
		return 0, fmt.Errorf("exporter: init zstd decoder: %w", err)
	}
	defer zr.Close()

	tr := tar.NewReader(zr)
	var totalBytes int64
	fileCount := 0
	dirCount := 0
	seenDirs := make(map[string]struct{})
	buf := make([]byte, 64*1024)

	for {
		if err := ctx.Err(); err != nil {
			return fileCount, err
		}
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return fileCount, fmt.Errorf("exporter: read tar header: %w", err)
		}

		// Ignore PAX metadata headers safely.
		if hdr.Typeflag == tar.TypeXHeader || hdr.Typeflag == tar.TypeXGlobalHeader {
			continue
		}

		// Explicit CodeQL-visible ZipSlip guards before any path join or filesystem call.
		if strings.Contains(hdr.Name, "..") || strings.HasPrefix(hdr.Name, "/") || strings.Contains(hdr.Name, `\`) {
			return fileCount, fmt.Errorf("%w: unsafe tar entry %q", ErrUnsafeArchiveEntry, hdr.Name)
		}

		rel, err := validateArchiveRelPath(hdr.Name)
		if err != nil {
			return fileCount, err
		}
		if rel == "" {
			continue
		}

		cleanTarget := filepath.Clean(filepath.Join(absDst, rel))
		if !strings.HasPrefix(cleanTarget, dstPrefix) {
			return fileCount, fmt.Errorf("%w: target escapes extract dir %q", ErrUnsafeArchiveEntry, hdr.Name)
		}
		if relCheck, relErr := filepath.Rel(absDst, cleanTarget); relErr != nil || relCheck == ".." || strings.HasPrefix(relCheck, ".."+string(filepath.Separator)) {
			return fileCount, fmt.Errorf("%w: target escapes extract dir %q", ErrUnsafeArchiveEntry, hdr.Name)
		}

		switch hdr.Typeflag {
		case tar.TypeDir:
			if err := ensureDirTracked(dstRoot, rel, seenDirs, &dirCount, limits.MaxDirs); err != nil {
				return fileCount, err
			}
		case tar.TypeReg, tar.TypeRegA:
			fileCount++
			if fileCount > limits.MaxFiles {
				return fileCount, fmt.Errorf("%w: file count exceeds %d", ErrArchiveLimitExceeded, limits.MaxFiles)
			}
			if hdr.Size < 0 || hdr.Size > limits.MaxSingleFileBytes {
				return fileCount, fmt.Errorf("%w: file %q size %d exceeds single-file cap %d", ErrArchiveLimitExceeded, rel, hdr.Size, limits.MaxSingleFileBytes)
			}
			if totalBytes+hdr.Size > limits.MaxExtractedBytes {
				return fileCount, fmt.Errorf("%w: total extracted size exceeds %d", ErrArchiveLimitExceeded, limits.MaxExtractedBytes)
			}
			if parent := filepath.Dir(rel); parent != "." && parent != "" {
				if err := ensureDirTracked(dstRoot, parent, seenDirs, &dirCount, limits.MaxDirs); err != nil {
					return fileCount, err
				}
			}
			if fi, lerr := dstRoot.Lstat(rel); lerr == nil {
				if fi.Mode()&os.ModeSymlink != 0 {
					return fileCount, fmt.Errorf("%w: existing symlink at %s", ErrSymlinkRejected, rel)
				}
			}
			f, err := dstRoot.OpenFile(rel, os.O_CREATE|os.O_WRONLY|os.O_TRUNC|unix.O_NOFOLLOW, 0o644)
			if err != nil {
				if errors.Is(err, unix.ELOOP) {
					return fileCount, fmt.Errorf("%w: symlink refused at %s", ErrSymlinkRejected, rel)
				}
				return fileCount, fmt.Errorf("exporter: create %s: %w", rel, err)
			}
			written, copyErr := io.CopyBuffer(f, io.LimitReader(tr, limits.MaxSingleFileBytes+1), buf)
			closeErr := f.Close()
			if copyErr != nil {
				return fileCount, fmt.Errorf("exporter: write %s: %w", rel, copyErr)
			}
			if closeErr != nil {
				return fileCount, fmt.Errorf("exporter: close %s: %w", rel, closeErr)
			}
			if written > limits.MaxSingleFileBytes || totalBytes+written > limits.MaxExtractedBytes {
				return fileCount, fmt.Errorf("%w: stream size exceeded extraction budget", ErrArchiveLimitExceeded)
			}
			totalBytes += written
		default:
			// Explicitly reject symlinks, hardlinks, FIFOs, devices, etc.
			return fileCount, fmt.Errorf("%w: unsupported tar entry type %q for %q", ErrUnsafeArchiveEntry, string(hdr.Typeflag), hdr.Name)
		}
	}
	if fileCount == 0 {
		return 0, fmt.Errorf("exporter: extracted archive contains zero regular files")
	}
	return fileCount, nil
}

// ensureDirTracked creates relDir component-by-component inside dstRoot while counting
// every newly created unique directory against maxDirs before issuing Mkdir.
func ensureDirTracked(dstRoot *os.Root, relDir string, seenDirs map[string]struct{}, dirCount *int, maxDirs int) error {
	clean := filepath.Clean(filepath.FromSlash(relDir))
	if clean == "." || clean == "" {
		return nil
	}
	cur := ""
	for _, seg := range strings.Split(filepath.ToSlash(clean), "/") {
		if seg == "" || seg == "." {
			continue
		}
		if cur == "" {
			cur = seg
		} else {
			cur = filepath.Join(cur, seg)
		}
		if _, ok := seenDirs[cur]; ok {
			continue
		}
		fi, err := dstRoot.Lstat(cur)
		if err == nil {
			if fi.Mode()&os.ModeSymlink != 0 {
				return fmt.Errorf("%w: existing symlink at %s", ErrSymlinkRejected, cur)
			}
			if !fi.IsDir() {
				return fmt.Errorf("exporter: mkdir %s: non-directory exists", cur)
			}
			seenDirs[cur] = struct{}{}
			continue
		}
		if !errors.Is(err, os.ErrNotExist) {
			return fmt.Errorf("exporter: lstat dir %s: %w", cur, err)
		}
		if *dirCount >= maxDirs {
			return fmt.Errorf("%w: directory count exceeds %d", ErrArchiveLimitExceeded, maxDirs)
		}
		if err := dstRoot.Mkdir(cur, 0o755); err != nil {
			return fmt.Errorf("exporter: mkdir %s: %w", cur, err)
		}
		*dirCount++
		seenDirs[cur] = struct{}{}
	}
	return nil
}

type fileDigest struct {
	Size   int64
	SHA256 string
}

// inventoryNonDecFiles mirrors V1 jira_handoff_export._inventory_non_dec_files:
// relative path -> (size, sha256), excluding *.DEC subtrees and rejecting symlinks.
func inventoryNonDecFiles(root string) (map[string]fileDigest, error) {
	out := make(map[string]fileDigest)
	err := filepath.WalkDir(root, func(p string, d fs.DirEntry, wErr error) error {
		if wErr != nil {
			return wErr
		}
		if p == root {
			return nil
		}
		if d.Type()&os.ModeSymlink != 0 {
			return fmt.Errorf("%w: %s", ErrSymlinkRejected, p)
		}
		if d.IsDir() {
			if strings.HasSuffix(d.Name(), ".DEC") {
				return filepath.SkipDir
			}
			return nil
		}
		if !d.Type().IsRegular() {
			return nil
		}
		rel, err := filepath.Rel(root, p)
		if err != nil {
			return err
		}
		sz, sum, err := sha256RegularFileNoFollow(p)
		if err != nil {
			return err
		}
		out[filepath.ToSlash(rel)] = fileDigest{Size: sz, SHA256: sum}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

func inventoriesEqual(a, b map[string]fileDigest) bool {
	if len(a) != len(b) {
		return false
	}
	for k, va := range a {
		vb, ok := b[k]
		if !ok || va != vb {
			return false
		}
	}
	return true
}

func sha256RegularFileNoFollow(p string) (int64, string, error) {
	fd, err := unix.Open(p, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		if errors.Is(err, unix.ELOOP) {
			return 0, "", fmt.Errorf("%w: %s", ErrSymlinkRejected, p)
		}
		return 0, "", err
	}
	f := os.NewFile(uintptr(fd), p)
	defer f.Close()
	fi, err := f.Stat()
	if err != nil {
		return 0, "", err
	}
	if !fi.Mode().IsRegular() {
		return 0, "", fmt.Errorf("exporter: not a regular file: %s", p)
	}
	h := sha256.New()
	n, err := io.Copy(h, f)
	if err != nil {
		return 0, "", err
	}
	return n, hex.EncodeToString(h.Sum(nil)), nil
}

func readRegularFileNoFollow(p string, maxBytes int64) ([]byte, error) {
	if err := AssertNoSymlinkInAncestors(p); err != nil {
		return nil, err
	}
	fd, err := unix.Open(p, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		if errors.Is(err, unix.ELOOP) {
			return nil, fmt.Errorf("%w: %s", ErrSymlinkRejected, p)
		}
		return nil, err
	}
	f := os.NewFile(uintptr(fd), p)
	defer f.Close()
	fi, err := f.Stat()
	if err != nil {
		return nil, err
	}
	if !fi.Mode().IsRegular() {
		return nil, fmt.Errorf("exporter: not a regular file: %s", p)
	}
	data, err := io.ReadAll(io.LimitReader(f, maxBytes+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > maxBytes {
		return nil, fmt.Errorf("exporter: file %s exceeds max read size %d", p, maxBytes)
	}
	return data, nil
}

func copyTreeNoSymlinks(srcDir, dstDir string) error {
	if err := os.MkdirAll(dstDir, 0o755); err != nil {
		return err
	}
	buf := make([]byte, 64*1024)
	return filepath.WalkDir(srcDir, func(p string, d fs.DirEntry, wErr error) error {
		if wErr != nil {
			return wErr
		}
		if p == srcDir {
			return nil
		}
		if d.Type()&os.ModeSymlink != 0 {
			return fmt.Errorf("%w: %s", ErrSymlinkRejected, p)
		}
		rel, err := filepath.Rel(srcDir, p)
		if err != nil {
			return err
		}
		target := filepath.Join(dstDir, rel)
		if d.IsDir() {
			return os.MkdirAll(target, 0o755)
		}
		if !d.Type().IsRegular() {
			return nil
		}
		in, err := os.Open(p)
		if err != nil {
			return err
		}
		defer in.Close()
		out, err := os.OpenFile(target, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
		if err != nil {
			return err
		}
		_, copyErr := io.CopyBuffer(out, in, buf)
		syncErr := out.Sync()
		closeErr := out.Close()
		if copyErr != nil {
			return copyErr
		}
		if syncErr != nil {
			return syncErr
		}
		return closeErr
	})
}

func fsyncDir(dir string) error {
	d, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer d.Close()
	return d.Sync()
}

// PublishRepresentativeDirSafe publishes srcDir to destDir atomically without
// overwriting divergent existing directories. Returns "copied" or "skipped".
func PublishRepresentativeDirSafe(srcDir, destDir string) (string, error) {
	parent := filepath.Dir(destDir)
	if err := AssertNoSymlinkInAncestors(parent); err != nil {
		return "", err
	}
	if fi, err := os.Lstat(destDir); err == nil {
		if fi.Mode()&os.ModeSymlink != 0 {
			return "", fmt.Errorf("%w: %s", ErrSymlinkRejected, destDir)
		}
		if !fi.IsDir() {
			return "", fmt.Errorf("%w: destination exists as non-directory %s", ErrTargetConflict, destDir)
		}
		srcInv, err := inventoryNonDecFiles(srcDir)
		if err != nil {
			return "", fmt.Errorf("exporter: inventory src: %w", err)
		}
		dstInv, err := inventoryNonDecFiles(destDir)
		if err != nil {
			return "", fmt.Errorf("exporter: inventory dst: %w", err)
		}
		if !inventoriesEqual(srcInv, dstInv) {
			return "", fmt.Errorf("%w: %s (src=%d dst=%d files)", ErrOverwriteRejected, destDir, len(srcInv), len(dstInv))
		}
		return "skipped", nil
	} else if !errors.Is(err, os.ErrNotExist) {
		return "", fmt.Errorf("exporter: lstat dest %s: %w", destDir, err)
	}

	if err := os.MkdirAll(parent, 0o755); err != nil {
		return "", fmt.Errorf("exporter: mkdir parent %s: %w", parent, err)
	}
	if err := AssertNoSymlinkInAncestors(parent); err != nil {
		return "", err
	}

	tmpDir, err := os.MkdirTemp(parent, ".stp-rep-stage-*")
	if err != nil {
		return "", fmt.Errorf("exporter: mkdtemp under %s: %w", parent, err)
	}
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.RemoveAll(tmpDir)
		}
	}()

	if err := copyTreeNoSymlinks(srcDir, tmpDir); err != nil {
		return "", fmt.Errorf("exporter: stage copy to %s: %w", tmpDir, err)
	}
	if err := os.Chmod(tmpDir, 0o755); err != nil {
		return "", fmt.Errorf("exporter: chmod staged dir: %w", err)
	}
	if err := os.Rename(tmpDir, destDir); err != nil {
		return "", fmt.Errorf("exporter: atomic publish %s: %w", destDir, err)
	}
	cleanup = false
	_ = fsyncDir(parent)

	// Post-publish integrity double-check.
	srcInv, err := inventoryNonDecFiles(srcDir)
	if err != nil {
		return "", err
	}
	dstInv, err := inventoryNonDecFiles(destDir)
	if err != nil {
		return "", err
	}
	if !inventoriesEqual(srcInv, dstInv) {
		return "", fmt.Errorf("%w: post-publish non-.DEC mismatch for %s", ErrDigestMismatch, destDir)
	}
	return "copied", nil
}

// FindUniqueDecExpMain locates a single non-symlink *.DEC/__exp_main.txt under entryDir.
func FindUniqueDecExpMain(entryDir string) (string, string, error) {
	entries, err := os.ReadDir(entryDir)
	if err != nil {
		return "", "", err
	}
	type match struct {
		decName string
		expMain string
	}
	var matches []match
	for _, ent := range entries {
		if ent.Type()&os.ModeSymlink != 0 {
			continue
		}
		if !ent.IsDir() || !strings.HasSuffix(ent.Name(), ".DEC") {
			continue
		}
		cand := filepath.Join(entryDir, ent.Name(), "__exp_main.txt")
		fi, err := os.Lstat(cand)
		if err != nil || fi.Mode()&os.ModeSymlink != 0 || !fi.Mode().IsRegular() {
			continue
		}
		matches = append(matches, match{decName: ent.Name(), expMain: cand})
	}
	if len(matches) != 1 {
		return "", "", fmt.Errorf("%w: found %d *.DEC/__exp_main.txt under %s", ErrDecMissing, len(matches), entryDir)
	}
	return matches[0].decName, matches[0].expMain, nil
}

// DecExtractFunc is an injectable hook for optional MTK transitional aee_extract fallback.
type DecExtractFunc func(ctx context.Context, dbgPath, workDir string) (string, error)

// EnsureMTKDecExtracted verifies or (if configured) extracts *.DEC/__exp_main.txt
// for an MTK representative under a single-concurrency global flock.
func EnsureMTKDecExtracted(
	ctx context.Context,
	entryDir string,
	aeeExtractTool string,
	lockDir string,
	hook DecExtractFunc,
) (decName string, expMainPath string, extracted bool, err error) {
	if dec, exp, ferr := FindUniqueDecExpMain(entryDir); ferr == nil {
		return dec, exp, false, nil
	}
	if strings.TrimSpace(aeeExtractTool) == "" && hook == nil {
		return "", "", false, fmt.Errorf("%w: %s (and no aee_extract tool configured)", ErrDecMissing, entryDir)
	}

	// Find .dbg candidates under entryDir.
	entries, err := os.ReadDir(entryDir)
	if err != nil {
		return "", "", false, err
	}
	var dbgFiles []string
	for _, ent := range entries {
		if ent.Type()&os.ModeSymlink != 0 || ent.IsDir() {
			continue
		}
		if strings.HasSuffix(ent.Name(), ".dbg") {
			dbgFiles = append(dbgFiles, filepath.Join(entryDir, ent.Name()))
		}
	}
	sort.Strings(dbgFiles)
	if len(dbgFiles) == 0 {
		return "", "", false, fmt.Errorf("%w: no *.dbg file found under %s", ErrDecMissing, entryDir)
	}

	if strings.TrimSpace(lockDir) == "" {
		lockDir = filepath.Join(os.TempDir(), "stp-exporter-dec-lock")
	}
	if err := AssertNoSymlinkInAncestors(lockDir); err != nil {
		return "", "", false, err
	}
	if err := os.MkdirAll(lockDir, 0o755); err != nil {
		return "", "", false, err
	}
	lockFile, err := os.OpenFile(filepath.Join(lockDir, "global.lock"), os.O_CREATE|os.O_RDWR|unix.O_NOFOLLOW, 0o644)
	if err != nil {
		return "", "", false, fmt.Errorf("exporter: open dec lock: %w", err)
	}
	defer lockFile.Close()
	if err := acquireFlockContext(ctx, int(lockFile.Fd())); err != nil {
		return "", "", false, fmt.Errorf("exporter: acquire global dec flock: %w", err)
	}
	defer func() { _ = unix.Flock(int(lockFile.Fd()), unix.LOCK_UN) }()

	// Re-check under lock in case another process completed it.
	if dec, exp, ferr := FindUniqueDecExpMain(entryDir); ferr == nil {
		return dec, exp, false, nil
	}

	workDir, err := os.MkdirTemp("", "stp-aee-extract-*")
	if err != nil {
		return "", "", false, err
	}
	defer func() { _ = safeRemoveAllNoFollow(workDir) }()

	var extractErrs []error
	for idx, dbg := range dbgFiles {
		if err := ctx.Err(); err != nil {
			return "", "", false, err
		}
		// Isolate each .dbg extraction in its own subdirectory so multiple .dbg files never collide.
		dbgWorkDir := filepath.Join(workDir, fmt.Sprintf("dbg_%d", idx))
		if err := os.MkdirAll(dbgWorkDir, 0o700); err != nil {
			return "", "", false, fmt.Errorf("exporter: mkdir dbg workdir: %w", err)
		}
		var producedDec string
		if hook != nil {
			producedDec, err = hook(ctx, dbg, dbgWorkDir)
		} else {
			producedDec, err = runAEEExtractTool(ctx, aeeExtractTool, dbg, dbgWorkDir)
		}
		if err != nil {
			if ctxErr := ctx.Err(); ctxErr != nil {
				return "", "", false, ctxErr
			}
			if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
				return "", "", false, err
			}
			if errors.Is(err, ErrSymlinkRejected) {
				return "", "", false, err
			}
			slog.Warn(
				"aee_extract_dbg_failed_continuing",
				"dbg", filepath.Base(dbg),
				"err", err,
			)
			extractErrs = append(extractErrs, fmt.Errorf("%s: %w", filepath.Base(dbg), err))
			continue
		}
		decBase := filepath.Base(producedDec)
		if !strings.HasSuffix(decBase, ".DEC") || strings.Contains(decBase, "..") {
			extractErrs = append(extractErrs, fmt.Errorf("%s: invalid extracted .DEC dir %q", filepath.Base(dbg), producedDec))
			continue
		}
		dstDec := filepath.Join(entryDir, decBase)
		if _, err := PublishRepresentativeDirSafe(producedDec, dstDec); err != nil {
			if errors.Is(err, ErrSymlinkRejected) || errors.Is(err, ErrOverwriteRejected) {
				return "", "", false, err
			}
			extractErrs = append(extractErrs, fmt.Errorf("%s: %w", filepath.Base(dbg), err))
			continue
		}
	}

	dec, exp, ferr := FindUniqueDecExpMain(entryDir)
	if ferr != nil {
		if len(extractErrs) > 0 {
			return "", "", false, fmt.Errorf("%w (attempts: %w)", ferr, errors.Join(extractErrs...))
		}
		return "", "", false, ferr
	}
	return dec, exp, true, nil
}

type cappedBuffer struct {
	mu        sync.Mutex
	buf       bytes.Buffer
	remaining int
	truncated bool
}

func newCappedBuffer(limit int) *cappedBuffer {
	if limit < 0 {
		limit = 0
	}
	return &cappedBuffer{remaining: limit}
}

func (c *cappedBuffer) Write(p []byte) (int, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.remaining <= 0 {
		c.truncated = true
		return len(p), nil
	}
	if len(p) <= c.remaining {
		c.remaining -= len(p)
		_, _ = c.buf.Write(p)
		return len(p), nil
	}
	_, _ = c.buf.Write(p[:c.remaining])
	c.remaining = 0
	c.truncated = true
	return len(p), nil
}

func (c *cappedBuffer) String() string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.buf.String()
}

func (c *cappedBuffer) Truncated() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.truncated
}

func acquireFlockContext(ctx context.Context, fd int) error {
	for {
		err := unix.Flock(fd, unix.LOCK_EX|unix.LOCK_NB)
		if err == nil {
			return nil
		}
		if !errors.Is(err, unix.EWOULDBLOCK) && !errors.Is(err, unix.EAGAIN) && !errors.Is(err, unix.EINTR) {
			return err
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(50 * time.Millisecond):
		}
	}
}

func runAEEExtractTool(ctx context.Context, toolPath, dbgPath, workDir string) (string, error) {
	tCtx, cancel := context.WithTimeout(ctx, DefaultDecExtractTimeout)
	defer cancel()
	localDbg := filepath.Join(workDir, filepath.Base(dbgPath))
	in, err := os.Open(dbgPath)
	if err != nil {
		return "", err
	}
	out, err := os.OpenFile(localDbg, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o600)
	if err != nil {
		_ = in.Close()
		return "", err
	}
	_, copyErr := io.Copy(out, in)
	_ = in.Close()
	_ = out.Close()
	if copyErr != nil {
		return "", copyErr
	}

	cmd := exec.CommandContext(tCtx, toolPath, localDbg)
	cmd.Dir = workDir
	cmd.Env = []string{"PATH=/usr/local/bin:/usr/bin:/bin"}
	outBuf := newCappedBuffer(DefaultMaxAEEExtractOutputBytes)
	cmd.Stdout = outBuf
	cmd.Stderr = outBuf
	runErr := cmd.Run()
	outStr := outBuf.String()
	snippet := truncateUTF8Runes(strings.TrimSpace(outStr), 400)
	if runErr != nil {
		if ctx.Err() != nil {
			return "", ctx.Err()
		}
		if tCtx.Err() != nil {
			return "", fmt.Errorf("aee_extract timed out after %s: %s", DefaultDecExtractTimeout, snippet)
		}
		var exitErr *exec.ExitError
		if !errors.As(runErr, &exitErr) {
			return "", fmt.Errorf("%w: %s", runErr, snippet)
		}
	}

	// Four-fold output verification (#4199 v1.2 B11-U5 / v1.3 B11-U6 parity):
	// real MTK vendor aee_extract commonly exits 255 even after producing a complete
	// decrypted *.DEC tree, while rc=0 alone must never bypass output integrity checks.
	decDir, verifyErr := resolveValidAEEExtractDecDir(workDir, filepath.Base(dbgPath))
	if verifyErr != nil {
		if runErr != nil {
			return "", fmt.Errorf("%w (%w): %s", runErr, verifyErr, snippet)
		}
		return "", verifyErr
	}
	if runErr != nil {
		slog.Warn(
			"aee_extract_nonzero_rc",
			"dbg", filepath.Base(dbgPath),
			"err", runErr,
			"output_truncated", outBuf.Truncated(),
			"output_snippet", snippet,
		)
	}
	return decDir, nil
}

// resolveValidAEEExtractDecDir mirrors backend/agent/contracts/evidence_layout.py::resolve_valid_aee_extract_exp_main:
//  1. Prefer <workDir>/<dbgName>.DEC (plain dir, non-symlink), else (ONLY on ENOENT) require exactly one plain *.DEC dir (zero *.DEC symlinks);
//  2. Zero symlinks anywhere inside the extracted *.DEC tree (all non-symlink I/O errors wrapped as ErrDecMissing);
//  3. <decDir>/__exp_main.txt exists as a plain regular non-symlink file with size > 0;
//  4. <decDir>/__exp_main.txt is valid UTF-8 and non-blank (verified via bounded-memory streaming).
func resolveValidAEEExtractDecDir(workDir, dbgName string) (string, error) {
	if strings.TrimSpace(dbgName) == "" {
		return "", fmt.Errorf("%w: empty dbg filename", ErrDecMissing)
	}
	fiWork, err := os.Lstat(workDir)
	if err != nil {
		return "", fmt.Errorf("%w: invalid aee_extract workDir %q: %v", ErrDecMissing, workDir, err)
	}
	if fiWork.Mode()&os.ModeSymlink != 0 {
		return "", fmt.Errorf("%w: aee_extract workDir is a symlink: %s", ErrSymlinkRejected, workDir)
	}
	if !fiWork.IsDir() {
		return "", fmt.Errorf("%w: aee_extract workDir is not a directory: %q", ErrDecMissing, workDir)
	}

	preferred := filepath.Join(workDir, dbgName+".DEC")
	var decDir string
	fi, lerr := os.Lstat(preferred)
	switch {
	case lerr == nil:
		if fi.Mode()&os.ModeSymlink != 0 {
			return "", fmt.Errorf("%w: aee_extract .DEC is a symlink: %s", ErrSymlinkRejected, preferred)
		}
		if !fi.IsDir() {
			return "", fmt.Errorf("%w: aee_extract .DEC is not a directory: %s", ErrDecMissing, preferred)
		}
		decDir = preferred
	case errors.Is(lerr, os.ErrNotExist):
		ents, rerr := os.ReadDir(workDir)
		if rerr != nil {
			return "", fmt.Errorf("%w: read aee_extract workDir %s: %v", ErrDecMissing, workDir, rerr)
		}
		var decs []string
		for _, ent := range ents {
			if !strings.HasSuffix(ent.Name(), ".DEC") {
				continue
			}
			cand := filepath.Join(workDir, ent.Name())
			cfi, cerr := os.Lstat(cand)
			if cerr != nil {
				return "", fmt.Errorf("%w: lstat %s: %v", ErrDecMissing, cand, cerr)
			}
			if cfi.Mode()&os.ModeSymlink != 0 {
				return "", fmt.Errorf("%w: aee_extract .DEC must not be a symlink: %s", ErrSymlinkRejected, cand)
			}
			if cfi.IsDir() {
				decs = append(decs, cand)
			}
		}
		if len(decs) != 1 {
			return "", fmt.Errorf("%w: expected 1 *.DEC dir from aee_extract, found %d", ErrDecMissing, len(decs))
		}
		decDir = decs[0]
	default:
		return "", fmt.Errorf("%w: lstat %s: %v", ErrDecMissing, preferred, lerr)
	}

	// Reject any symlink anywhere inside decDir; wrap unreadable/inaccessible tree I/O errors as ErrDecMissing (#4199 v1.3 B11-U6).
	if werr := filepath.WalkDir(decDir, func(p string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return fmt.Errorf("%w: inaccessible path inside extracted .DEC tree %s: %v", ErrDecMissing, p, walkErr)
		}
		if d.Type()&os.ModeSymlink != 0 {
			return fmt.Errorf("%w: symlink inside extracted .DEC tree: %s", ErrSymlinkRejected, p)
		}
		return nil
	}); werr != nil {
		return "", werr
	}

	expMain := filepath.Join(decDir, "__exp_main.txt")
	if verr := verifyValidUTF8NonBlankFileNoFollow(expMain); verr != nil {
		return "", verr
	}
	return decDir, nil
}

// verifyValidUTF8NonBlankFileNoFollow streams a plain non-symlink file in fixed 64 KiB
// chunks and verifies size > 0, valid UTF-8 (handling multi-byte runes across chunk
// boundaries), and at least one non-whitespace rune without an arbitrary size cap.
func verifyValidUTF8NonBlankFileNoFollow(p string) error {
	if err := AssertNoSymlinkInAncestors(p); err != nil {
		return err
	}
	fd, err := unix.Open(p, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		if errors.Is(err, unix.ELOOP) {
			return fmt.Errorf("%w: %s", ErrSymlinkRejected, p)
		}
		return fmt.Errorf("%w: missing or unreadable __exp_main.txt %s: %v", ErrDecMissing, p, err)
	}
	f := os.NewFile(uintptr(fd), p)
	defer f.Close()

	fi, err := f.Stat()
	if err != nil {
		return fmt.Errorf("%w: stat __exp_main.txt %s: %v", ErrDecMissing, p, err)
	}
	if !fi.Mode().IsRegular() {
		return fmt.Errorf("%w: __exp_main.txt is not a regular file: %s", ErrDecMissing, p)
	}
	if fi.Size() <= 0 {
		return fmt.Errorf("%w: __exp_main.txt is empty: %s", ErrDecMissing, p)
	}

	buf := make([]byte, 64*1024)
	var pending []byte
	var totalBytes int64
	hasNonSpace := false

	for {
		n, rerr := f.Read(buf)
		if n > 0 {
			totalBytes += int64(n)
			data := buf[:n]
			if len(pending) > 0 {
				combined := make([]byte, len(pending)+n)
				copy(combined, pending)
				copy(combined[len(pending):], data)
				data = combined
				pending = pending[:0]
			}
			for len(data) > 0 {
				if data[0] < utf8.RuneSelf {
					if !hasNonSpace && !unicode.IsSpace(rune(data[0])) {
						hasNonSpace = true
					}
					data = data[1:]
					continue
				}
				if !utf8.FullRune(data) {
					if len(data) < utf8.UTFMax {
						pending = append(pending[:0], data...)
						break
					}
					return fmt.Errorf("%w: __exp_main.txt is not valid UTF-8: %s", ErrDecMissing, p)
				}
				r, sz := utf8.DecodeRune(data)
				if r == utf8.RuneError && sz == 1 {
					return fmt.Errorf("%w: __exp_main.txt is not valid UTF-8: %s", ErrDecMissing, p)
				}
				if !hasNonSpace && !unicode.IsSpace(r) {
					hasNonSpace = true
				}
				data = data[sz:]
			}
		}
		if errors.Is(rerr, io.EOF) {
			break
		}
		if rerr != nil {
			return fmt.Errorf("%w: read __exp_main.txt %s: %v", ErrDecMissing, p, rerr)
		}
	}
	if len(pending) > 0 {
		return fmt.Errorf("%w: __exp_main.txt has truncated UTF-8 sequence: %s", ErrDecMissing, p)
	}
	if totalBytes == 0 || !hasNonSpace {
		return fmt.Errorf("%w: __exp_main.txt is blank: %s", ErrDecMissing, p)
	}
	return nil
}

// safeRemoveAllNoFollow mirrors backend/agent/contracts/evidence_layout.py::safe_rmtree_no_follow:
// restores u+rwx on unreadable/chmod-000 directories via O_NOFOLLOW fd + fchmod so
// non-root cleanup never leaves orphaned /tmp/stp-aee-extract-* trees and never follows symlinks.
func safeRemoveAllNoFollow(root string) error {
	fi, err := os.Lstat(root)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return err
	}
	if fi.Mode()&os.ModeSymlink != 0 || !fi.IsDir() {
		err := os.Remove(root)
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return err
	}

	fd, err := unix.Open(root, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err == nil {
		_ = unix.Fchmod(fd, 0o700)
		_ = unix.Close(fd)
	} else {
		// Directory may lack read permission (chmod 000): restore owner rwx only after Lstat verified plain dir.
		_ = os.Chmod(root, 0o700)
	}

	ents, readErr := os.ReadDir(root)
	var firstErr error
	if readErr != nil && !errors.Is(readErr, os.ErrNotExist) {
		firstErr = readErr
	}
	for _, ent := range ents {
		if cerr := safeRemoveAllNoFollow(filepath.Join(root, ent.Name())); cerr != nil && firstErr == nil {
			firstErr = cerr
		}
	}
	if rerr := os.Remove(root); rerr != nil && !errors.Is(rerr, os.ErrNotExist) && firstErr == nil {
		firstErr = rerr
	}
	return firstErr
}

func truncateUTF8Runes(s string, maxRunes int) string {
	if maxRunes <= 0 || len(s) <= maxRunes {
		return s
	}
	count := 0
	for idx := range s {
		if count == maxRunes {
			return s[:idx]
		}
		count++
	}
	return s
}

// AtomicWriteFile writes data atomically via temp file + fsync + os.Rename + parent dir fsync.
func AtomicWriteFile(destPath string, data []byte, mode os.FileMode) (string, error) {
	parent := filepath.Dir(destPath)
	if err := AssertNoSymlinkInAncestors(parent); err != nil {
		return "", err
	}
	if err := os.MkdirAll(parent, 0o755); err != nil {
		return "", err
	}
	tmp, err := os.CreateTemp(parent, "."+filepath.Base(destPath)+".*.tmp")
	if err != nil {
		return "", err
	}
	tmpName := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpName)
		}
	}()
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return "", err
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return "", err
	}
	if err := tmp.Chmod(mode); err != nil {
		_ = tmp.Close()
		return "", err
	}
	if err := tmp.Close(); err != nil {
		return "", err
	}
	if err := os.Rename(tmpName, destPath); err != nil {
		return "", err
	}
	cleanup = false
	_ = fsyncDir(parent)
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:]), nil
}
