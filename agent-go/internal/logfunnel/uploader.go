package logfunnel

import (
	"archive/tar"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/objstore"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/klauspost/compress/zstd"
)

// ErrArchiveTooLarge indicates the compressed tar.zst representative archive
// exceeds the grant's max_bytes ceiling.
var ErrArchiveTooLarge = errors.New("logfunnel: representative archive exceeds max_bytes limit")

// ErrEmptyArchive indicates the spooled event directory contains zero regular files
// and cannot produce a valid representative archive (N2).
var ErrEmptyArchive = errors.New("logfunnel: source directory contains no regular files")

// ArchiveResult summarizes a deterministic pure-Go tar+zstd archive.
type ArchiveResult struct {
	SHA256Hex    string
	SizeBytes    uint64
	ZstdVerified bool
	FileCount    int
}

const maxUploadHardCap uint64 = 4 * 1024 * 1024 * 1024 // 4 GiB hard safety ceiling

// ArchiveDirTarZstd streams all regular files under srcDir into a deterministic
// tar+zstd archive at dstPath, enforces maxBytes, computes SHA-256 of the compressed
// stream, and verifies the resulting zstd stream can be decompressed cleanly.
// Symlinks inside srcDir are skipped so hostile device logs cannot exfiltrate host files.
func ArchiveDirTarZstd(ctx context.Context, srcDir, dstPath string, maxBytes uint64) (ArchiveResult, error) {
	absSrc, err := filepath.Abs(strings.TrimSpace(srcDir))
	if err != nil {
		return ArchiveResult{}, fmt.Errorf("logfunnel: resolve srcDir: %w", err)
	}
	info, err := os.Stat(absSrc)
	if err != nil || !info.IsDir() {
		return ArchiveResult{}, fmt.Errorf("logfunnel: source dir %q unavailable", absSrc)
	}
	if maxBytes == 0 {
		maxBytes = DefaultMaxUploadBytes
	}
	if maxBytes > maxUploadHardCap {
		maxBytes = maxUploadHardCap
	}

	var relPaths []string
	walkErr := filepath.WalkDir(absSrc, func(p string, d fs.DirEntry, wErr error) error {
		if wErr != nil {
			return wErr
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if p == absSrc {
			return nil
		}
		// Never follow symlinks inside device event directories.
		if d.Type()&os.ModeSymlink != 0 {
			return nil
		}
		if !d.Type().IsRegular() {
			return nil
		}
		rel, err := filepath.Rel(absSrc, p)
		if err != nil || rel == "." || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
			return fmt.Errorf("logfunnel: unsafe relative path %q", rel)
		}
		relPaths = append(relPaths, rel)
		return nil
	})
	if walkErr != nil {
		return ArchiveResult{}, walkErr
	}
	if len(relPaths) == 0 {
		return ArchiveResult{}, fmt.Errorf("%w: %q", ErrEmptyArchive, absSrc)
	}
	sort.Strings(relPaths)

	outFile, err := os.OpenFile(dstPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o600)
	if err != nil {
		return ArchiveResult{}, ClassifyIOError(err, "open_tar_zst_dst")
	}
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(dstPath)
		}
	}()

	hasher := sha256.New()
	limitedOut := &maxBytesWriter{
		w:     io.MultiWriter(outFile, hasher),
		limit: maxBytes,
	}
	zw, err := zstd.NewWriter(limitedOut, zstd.WithEncoderLevel(zstd.SpeedDefault))
	if err != nil {
		_ = outFile.Close()
		return ArchiveResult{}, fmt.Errorf("logfunnel: init zstd writer: %w", err)
	}
	tw := tar.NewWriter(zw)

	buf := make([]byte, 64*1024)
	for _, rel := range relPaths {
		if err := ctx.Err(); err != nil {
			_ = tw.Close()
			_ = zw.Close()
			_ = outFile.Close()
			return ArchiveResult{}, err
		}
		fullPath := filepath.Join(absSrc, rel)
		fi, err := os.Lstat(fullPath)
		if err != nil {
			_ = tw.Close()
			_ = zw.Close()
			_ = outFile.Close()
			return ArchiveResult{}, err
		}
		if !fi.Mode().IsRegular() {
			continue
		}
		hdr := &tar.Header{
			Name:     filepath.ToSlash(rel),
			Size:     fi.Size(),
			Mode:     0o644,
			ModTime:  fi.ModTime().UTC(),
			Typeflag: tar.TypeReg,
		}
		if err := tw.WriteHeader(hdr); err != nil {
			_ = tw.Close()
			_ = zw.Close()
			_ = outFile.Close()
			return ArchiveResult{}, err
		}
		in, err := os.Open(fullPath)
		if err != nil {
			_ = tw.Close()
			_ = zw.Close()
			_ = outFile.Close()
			return ArchiveResult{}, err
		}
		_, copyErr := io.CopyBuffer(tw, in, buf)
		_ = in.Close()
		if copyErr != nil {
			_ = tw.Close()
			_ = zw.Close()
			_ = outFile.Close()
			return ArchiveResult{}, copyErr
		}
	}

	if err := tw.Close(); err != nil {
		_ = zw.Close()
		_ = outFile.Close()
		return ArchiveResult{}, err
	}
	if err := zw.Close(); err != nil {
		_ = outFile.Close()
		return ArchiveResult{}, err
	}
	if err := outFile.Close(); err != nil {
		return ArchiveResult{}, ClassifyIOError(err, "close_tar_zst_dst")
	}

	if err := VerifyZstdArchive(ctx, dstPath); err != nil {
		return ArchiveResult{}, fmt.Errorf("logfunnel: zstd self-verify failed: %w", err)
	}

	cleanup = false
	return ArchiveResult{
		SHA256Hex:    hex.EncodeToString(hasher.Sum(nil)),
		SizeBytes:    limitedOut.written,
		ZstdVerified: true,
		FileCount:    len(relPaths),
	}, nil
}

// VerifyZstdArchive streams dstPath through a zstd decoder to verify frame & checksum integrity.
func VerifyZstdArchive(ctx context.Context, archivePath string) error {
	f, err := os.Open(archivePath)
	if err != nil {
		return err
	}
	defer f.Close()

	zr, err := zstd.NewReader(f)
	if err != nil {
		return err
	}
	defer zr.Close()

	buf := make([]byte, 64*1024)
	for {
		if err := ctx.Err(); err != nil {
			return err
		}
		_, readErr := zr.Read(buf)
		if errors.Is(readErr, io.EOF) {
			return nil
		}
		if readErr != nil {
			return readErr
		}
	}
}

type maxBytesWriter struct {
	w       io.Writer
	written uint64
	limit   uint64
}

func (m *maxBytesWriter) Write(p []byte) (int, error) {
	if uint64(len(p)) > m.limit || m.written > m.limit-uint64(len(p)) {
		return 0, fmt.Errorf("%w: exceeded %d bytes", ErrArchiveTooLarge, m.limit)
	}
	n, err := m.w.Write(p)
	m.written += uint64(n)
	return n, err
}

// UploaderConfig configures the zero-mount RepresentativeUploader.
type UploaderConfig struct {
	HostID  string
	TempDir string
	Spool   *SpoolManager
	Putter  PresignedPutter
	Pub     ReceiptPublisher
	Clock   func() time.Time
}

// RepresentativeUploader handles control-plane RepresentativeUploadGrant commands:
// archives the local spooled occurrence directory as tar.zst, streams it directly
// to the presigned SeaweedFS/S3 PUT URL (never sending control-plane secrets),
// marks the local spool entry VerifiedRemote on success, and always publishes a
// RepresentativeUploadReceipt to STP_EVENTS (so control plane can fail over on error).
type RepresentativeUploader struct {
	hostID  string
	tempDir string
	spool   *SpoolManager
	putter  PresignedPutter
	pub     ReceiptPublisher
	clock   func() time.Time
}

// NewRepresentativeUploader constructs a RepresentativeUploader.
func NewRepresentativeUploader(cfg UploaderConfig) (*RepresentativeUploader, error) {
	hostID := strings.TrimSpace(cfg.HostID)
	if hostID == "" {
		return nil, errors.New("logfunnel: UploaderConfig.HostID must not be empty")
	}
	if cfg.Spool == nil {
		return nil, errors.New("logfunnel: UploaderConfig.Spool must not be nil")
	}
	if cfg.Putter == nil {
		return nil, errors.New("logfunnel: UploaderConfig.Putter must not be nil")
	}
	clock := cfg.Clock
	if clock == nil {
		clock = time.Now
	}
	return &RepresentativeUploader{
		hostID:  hostID,
		tempDir: strings.TrimSpace(cfg.TempDir),
		spool:   cfg.Spool,
		putter:  cfg.Putter,
		pub:     cfg.Pub,
		clock:   clock,
	}, nil
}

// HandleGrant executes one RepresentativeUploadGrant and publishes its
// RepresentativeUploadReceipt (on both success and failure).
// Returns (receipt, publishErr): a non-nil publishErr indicates only that NATS
// receipt delivery failed transiently; upload failures are carried in receipt.ErrorMessage.
func (u *RepresentativeUploader) HandleGrant(
	ctx context.Context,
	grant *agentv2.RepresentativeUploadGrant,
) (*agentv2.RepresentativeUploadReceipt, error) {
	if grant == nil {
		return nil, errors.New("logfunnel: nil RepresentativeUploadGrant")
	}

	receipt := &agentv2.RepresentativeUploadReceipt{
		GrantId:           strings.TrimSpace(grant.GetGrantId()),
		OccurrenceKey:     strings.TrimSpace(grant.GetOccurrenceKey()),
		ObjectKey:         strings.TrimSpace(grant.GetObjectKey()),
		ExecutionEpoch:    grant.GetExecutionEpoch(),
		LeaseFencingToken: grant.GetLeaseFencingToken(),
	}

	uploadErr := u.executeGrantUpload(ctx, grant, receipt)
	receipt.UploadedAtUnixMs = u.clock().UnixMilli()
	if uploadErr != nil {
		receipt.ErrorMessage = truncateSummary(uploadErr.Error(), 512)
		receipt.ZstdVerified = false
	}

	if u.pub == nil {
		return receipt, nil
	}
	pubCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	env := &agentv2.Envelope{
		SchemaVersion:   2,
		TraceId:         "upload-receipt:" + receipt.GetGrantId(),
		EmittedAtUnixMs: receipt.GetUploadedAtUnixMs(),
		Payload: &agentv2.Envelope_RepresentativeUploadReceipt{
			RepresentativeUploadReceipt: receipt,
		},
	}
	msgID := ""
	if receipt.GetGrantId() != "" {
		msgID = "upload_receipt:" + receipt.GetGrantId()
	}
	_, pubErr := u.pub.PublishEventEnvelope(
		pubCtx,
		natsclient.UploadReceiptEventSubject(u.hostID),
		msgID,
		env,
	)
	return receipt, pubErr
}

func (u *RepresentativeUploader) executeGrantUpload(
	ctx context.Context,
	grant *agentv2.RepresentativeUploadGrant,
	receipt *agentv2.RepresentativeUploadReceipt,
) error {
	if strings.TrimSpace(grant.GetGrantId()) == "" {
		return errors.New("invalid_grant: empty grant_id")
	}
	if strings.TrimSpace(grant.GetOccurrenceKey()) == "" {
		return errors.New("invalid_grant: empty occurrence_key")
	}
	if targetHost := strings.TrimSpace(grant.GetHostId()); targetHost != "" && targetHost != u.hostID {
		return fmt.Errorf("host_id_mismatch: grant targets %q, running on %q", targetHost, u.hostID)
	}
	if exp := grant.GetExpiresAtUnixMs(); exp > 0 && u.clock().UnixMilli() > exp {
		return fmt.Errorf("grant_expired: expired at %d", exp)
	}
	cleanKey, err := objstore.ValidateObjectKey(grant.GetObjectKey())
	if err != nil {
		return fmt.Errorf("invalid_object_key: %w", err)
	}
	receipt.ObjectKey = cleanKey

	if strings.TrimSpace(grant.GetPresignedPutUrl()) == "" {
		return errors.New("invalid_grant: empty presigned_put_url")
	}

	entry, err := u.spool.Lookup(grant.GetOccurrenceKey())
	if err != nil {
		return fmt.Errorf("spool_lookup_failed: %w", err)
	}

	tmpDir := u.tempDir
	if tmpDir != "" {
		if err := os.MkdirAll(tmpDir, 0o700); err != nil {
			return fmt.Errorf("prepare_temp_dir: %w", err)
		}
	}
	tmpFile, err := os.CreateTemp(tmpDir, "stp-rep-*.tar.zst")
	if err != nil {
		return fmt.Errorf("create_temp_archive: %w", err)
	}
	tmpPath := tmpFile.Name()
	_ = tmpFile.Close()
	defer os.Remove(tmpPath)

	archRes, err := ArchiveDirTarZstd(ctx, entry.LocalDir, tmpPath, grant.GetMaxBytes())
	if err != nil {
		return fmt.Errorf("archive_tar_zst: %w", err)
	}

	streamFile, err := os.Open(tmpPath)
	if err != nil {
		return fmt.Errorf("open_archive_for_put: %w", err)
	}
	defer streamFile.Close()

	if _, err := u.putter.PutStream(
		ctx,
		grant.GetPresignedPutUrl(),
		streamFile,
		int64(archRes.SizeBytes),
		"application/zstd",
	); err != nil {
		return fmt.Errorf("presigned_put_failed: %w", err)
	}

	receipt.Sha256 = archRes.SHA256Hex
	receipt.SizeBytes = archRes.SizeBytes
	receipt.ZstdVerified = archRes.ZstdVerified

	// Unlock local retention pruning ONLY after confirmed remote upload (ADR-0076 D2.4).
	_ = u.spool.MarkVerifiedRemote(entry.OccurrenceKey, cleanKey, archRes.SHA256Hex)
	return nil
}
