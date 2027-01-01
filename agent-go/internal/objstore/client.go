// Package objstore implements the V2 zero-mount streaming HTTP object-storage
// client for presigned S3/SeaweedFS uploads and downloads with pure-Go zstd
// compression and SHA-256 integrity verification (ADR-0076 v1.1 D1).
//
// Control-plane credentials (X-Agent-Secret / mTLS) are strictly scoped to
// control-plane /api/v2/artifacts/* endpoints and are NEVER sent to presigned
// object-store URLs.
package objstore

import (
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/tls"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/klauspost/compress/zstd"
)

// ObjectRole mirrors backend/core/object_store.py::ObjectRole.
type ObjectRole string

const (
	RoleFirmware       ObjectRole = "firmware"
	RoleTool           ObjectRole = "tool"
	RoleEvidence       ObjectRole = "evidence"
	RoleCustomArtifact ObjectRole = "custom_artifact"

	DefaultControlPlaneTimeout = 30 * time.Second
	maxObjectKeyLen            = 512
	streamBufSize              = 64 * 1024
	maxErrorBodyBytes          = 4096
)

// DefaultMaxDownloadBytes bounds GetStream / DownloadFile and the default
// DecompressZstd limit. It aligns with control-plane
// stp_v2_object_store_max_upload_bytes (4 GiB = 4294967296 bytes,
// backend/core/settings/v2_infra.py) so legitimate large firmware payloads
// are not rejected by the new client-side cap.
const DefaultMaxDownloadBytes int64 = 4 * 1024 * 1024 * 1024

// DefaultMaxUploadBytes caps UploadFileRaw source files by default. It aligns
// with control-plane stp_v2_object_store_max_upload_bytes (4 GiB = 4294967296 bytes).
const DefaultMaxUploadBytes int64 = 4 * 1024 * 1024 * 1024

var (
	// ErrInvalidObjectKey indicates a malformed or path-traversal S3 object key.
	ErrInvalidObjectKey = errors.New("objstore: invalid object key")

	// ErrInvalidSHA256 indicates a malformed SHA-256 hex digest.
	ErrInvalidSHA256 = errors.New("objstore: invalid sha256 digest")

	// ErrChecksumMismatch indicates a streamed download failed SHA-256 verification.
	ErrChecksumMismatch = errors.New("objstore: sha256 checksum mismatch")

	// ErrObjectTooLarge indicates a download or decompression exceeded its byte limit.
	ErrObjectTooLarge = errors.New("objstore: payload exceeds maximum allowed size")

	// ErrInvalidRawUpload indicates a non-regular, symlink, empty, dot-prefixed or
	// staging-suffix (.tmp/.part/.new) file rejected by UploadFileRaw.
	ErrInvalidRawUpload = errors.New("objstore: invalid raw upload file")

	// ErrUploadSizeMismatch indicates the bytes actually read while uploading a raw
	// file differ from its declared size.
	ErrUploadSizeMismatch = errors.New("objstore: raw upload byte count mismatch")

	// ErrUploadNotVerified indicates complete-upload did not confirm Verified=true.
	ErrUploadNotVerified = errors.New("objstore: raw upload completion not verified")

	// Mirrors backend/core/object_store.py::_SAFE_KEY_SEGMENT_RE byte-for-byte.
	safeSegmentRe = regexp.MustCompile(`^[A-Za-z0-9._:@+=-]+$`)
	sha256HexRe   = regexp.MustCompile(`^[0-9a-fA-F]{64}$`)
)

// ValidateObjectKey mirrors backend/core/object_store.py::validate_object_key.
func ValidateObjectKey(raw string) (string, error) {
	cleaned := strings.TrimSpace(raw)
	if cleaned == "" {
		return "", fmt.Errorf("%w: empty", ErrInvalidObjectKey)
	}
	if len(cleaned) > maxObjectKeyLen {
		return "", fmt.Errorf("%w: exceeds %d chars", ErrInvalidObjectKey, maxObjectKeyLen)
	}
	if strings.HasPrefix(cleaned, "/") || strings.HasSuffix(cleaned, "/") ||
		strings.Contains(cleaned, "\\") || strings.Contains(cleaned, "//") {
		return "", fmt.Errorf("%w: illegal slash layout %q", ErrInvalidObjectKey, cleaned)
	}
	for _, seg := range strings.Split(cleaned, "/") {
		if seg == "" || seg == "." || seg == ".." {
			return "", fmt.Errorf("%w: traversal segment in %q", ErrInvalidObjectKey, cleaned)
		}
		if !safeSegmentRe.MatchString(seg) {
			return "", fmt.Errorf("%w: illegal segment %q", ErrInvalidObjectKey, seg)
		}
	}
	return cleaned, nil
}

// ValidateSHA256 normalizes and validates a 64-char hex SHA-256 string.
func ValidateSHA256(raw string) (string, error) {
	cleaned := strings.TrimSpace(raw)
	if !sha256HexRe.MatchString(cleaned) {
		return "", fmt.Errorf("%w: %q", ErrInvalidSHA256, raw)
	}
	return strings.ToLower(cleaned), nil
}

// Config configures the V2 presigned object-storage client.
type Config struct {
	ControlPlaneBaseURL string
	AgentSecret         string
	HostID              string
	// TempDir overrides the staging directory used by UploadFileZstd (defaults to os.TempDir;
	// production hosts can point this to a local HDD partition to avoid filling tmpfs).
	TempDir             string
	ControlPlaneTLS     *tls.Config
	StorageTLS          *tls.Config
	ControlPlaneTimeout time.Duration
	ControlPlaneClient  *http.Client
	StorageClient       *http.Client
	// MaxDownloadBytes caps GetStream / DownloadFile payloads in bytes.
	// Values <= 0 use DefaultMaxDownloadBytes (4 GiB). Set a smaller positive
	// value to enforce a tighter cap for constrained callers.
	MaxDownloadBytes int64
	// MaxUploadBytes caps UploadFileRaw local file sizes in bytes before presign.
	// Values <= 0 use DefaultMaxUploadBytes (4 GiB). Presign grant max_bytes is
	// always enforced as well.
	MaxUploadBytes int64
}

// Client coordinates presigned API calls with the control plane and direct
// streaming HTTP PUT/GET transfers with SeaweedFS / S3 storage.
type Client struct {
	baseURL     string
	agentSecret string
	hostID      string
	tempDir     string
	cpClient    *http.Client
	dataClient  *http.Client

	maxDownloadBytes int64
	maxUploadBytes   int64
}

// NewClient constructs a Client with isolated HTTP clients for control-plane
// metadata APIs vs direct presigned object-store streaming transfers.
func NewClient(cfg Config) (*Client, error) {
	base := strings.TrimRight(strings.TrimSpace(cfg.ControlPlaneBaseURL), "/")
	if base != "" {
		u, err := url.Parse(base)
		if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
			return nil, fmt.Errorf("objstore: invalid ControlPlaneBaseURL %q", cfg.ControlPlaneBaseURL)
		}
	}

	cpTimeout := cfg.ControlPlaneTimeout
	if cpTimeout <= 0 {
		cpTimeout = DefaultControlPlaneTimeout
	}

	// Refuse control-plane redirects outright: X-Agent-Secret is a custom header
	// that Go's default redirect policy does NOT strip cross-host, so following
	// redirects could leak credentials to an arbitrary host.
	noRedirect := func(_ *http.Request, _ []*http.Request) error {
		return http.ErrUseLastResponse
	}
	cpClient := cfg.ControlPlaneClient
	if cpClient == nil {
		tr := http.DefaultTransport.(*http.Transport).Clone()
		if cfg.ControlPlaneTLS != nil {
			tr.TLSClientConfig = cfg.ControlPlaneTLS.Clone()
		}
		cpClient = &http.Client{
			Timeout:       cpTimeout,
			Transport:     tr,
			CheckRedirect: noRedirect,
		}
	} else if cpClient.CheckRedirect == nil {
		// Protect injected clients that left redirect handling at Go's default
		// without mutating the caller's *http.Client struct in place.
		cpCopy := *cpClient
		cpCopy.CheckRedirect = noRedirect
		cpClient = &cpCopy
	}

	dataClient := cfg.StorageClient
	if dataClient == nil {
		tr := http.DefaultTransport.(*http.Transport).Clone()
		if cfg.StorageTLS != nil {
			tr.TLSClientConfig = cfg.StorageTLS.Clone()
		}
		dataClient = &http.Client{
			// No whole-request client.Timeout: large 500 MiB+ transfers are bounded by ctx.
			Transport: tr,
			CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
				// S3 SigV4 presigned URLs are host-bound; refuse unexpected redirects.
				return http.ErrUseLastResponse
			},
		}
	}

	maxDownloadBytes := cfg.MaxDownloadBytes
	if maxDownloadBytes <= 0 {
		maxDownloadBytes = DefaultMaxDownloadBytes
	}
	maxUploadBytes := cfg.MaxUploadBytes
	if maxUploadBytes <= 0 {
		maxUploadBytes = DefaultMaxUploadBytes
	}

	return &Client{
		baseURL:          base,
		agentSecret:      cfg.AgentSecret,
		hostID:           strings.TrimSpace(cfg.HostID),
		tempDir:          strings.TrimSpace(cfg.TempDir),
		cpClient:         cpClient,
		dataClient:       dataClient,
		maxDownloadBytes: maxDownloadBytes,
		maxUploadBytes:   maxUploadBytes,
	}, nil
}

// PresignUploadRequest matches backend/api/schemas/artifacts_v2.py::PresignUploadRequest.
type PresignUploadRequest struct {
	Role              ObjectRole `json:"role"`
	ObjectKey         string     `json:"object_key"`
	ExpectedSHA256    string     `json:"expected_sha256"`
	ExpectedSizeBytes int64      `json:"expected_size_bytes"`
	HostID            string     `json:"host_id"`
	PlanRunID         *int64     `json:"plan_run_id,omitempty"`
	JobID             *int64     `json:"job_id,omitempty"`
	ExecutionEpoch    *uint64    `json:"execution_epoch,omitempty"`
	LeaseFencingToken *uint64    `json:"lease_fencing_token,omitempty"`
	TTLSeconds        *int       `json:"ttl_seconds,omitempty"`
}

// PresignUploadResponse matches PresignUploadOut.
type PresignUploadResponse struct {
	UploadURL  string    `json:"upload_url"`
	Method     string    `json:"method"`
	Bucket     string    `json:"bucket"`
	ObjectKey  string    `json:"object_key"`
	ExpiresAt  time.Time `json:"expires_at"`
	TTLSeconds int       `json:"ttl_seconds"`
	MaxBytes   int64     `json:"max_bytes"`
}

// CompleteUploadRequest matches CompleteUploadRequest.
type CompleteUploadRequest struct {
	Role              ObjectRole `json:"role"`
	ObjectKey         string     `json:"object_key"`
	ExpectedSHA256    string     `json:"expected_sha256"`
	ExpectedSizeBytes int64      `json:"expected_size_bytes"`
	HostID            string     `json:"host_id"`
	PlanRunID         *int64     `json:"plan_run_id,omitempty"`
	JobID             *int64     `json:"job_id,omitempty"`
	ExecutionEpoch    *uint64    `json:"execution_epoch,omitempty"`
	LeaseFencingToken *uint64    `json:"lease_fencing_token,omitempty"`
	ZstdVerified      bool       `json:"zstd_verified"`
}

// CompleteUploadResponse matches CompleteUploadOut.
type CompleteUploadResponse struct {
	Verified       bool      `json:"verified"`
	Bucket         string    `json:"bucket"`
	ObjectKey      string    `json:"object_key"`
	SizeBytes      int64     `json:"size_bytes"`
	ETag           string    `json:"etag"`
	ExpectedSHA256 string    `json:"expected_sha256"`
	ZstdVerified   bool      `json:"zstd_verified"`
	VerifiedAt     time.Time `json:"verified_at"`
}

// PresignDownloadResponse matches PresignDownloadOut.
type PresignDownloadResponse struct {
	DownloadURL string    `json:"download_url"`
	Method      string    `json:"method"`
	Bucket      string    `json:"bucket"`
	ObjectKey   string    `json:"object_key"`
	ExpiresAt   time.Time `json:"expires_at"`
	TTLSeconds  int       `json:"ttl_seconds"`
}

// TransferResult summarizes a streamed transfer or zstd compression.
type TransferResult struct {
	Bytes     int64
	SHA256Hex string
}

// UploadMetadata holds business scoping fields for UploadFileZstd.
type UploadMetadata struct {
	Role              ObjectRole
	ObjectKey         string
	HostID            string
	PlanRunID         *int64
	JobID             *int64
	ExecutionEpoch    *uint64
	LeaseFencingToken *uint64
	TTLSeconds        *int
}

// UploadZstdResult combines compressed transfer stats and control-plane completion receipt.
type UploadZstdResult struct {
	Compressed TransferResult
	ETag       string
	Completion CompleteUploadResponse
}

// HTTPStatusError captures a non-2xx HTTP response from control plane or object store.
type HTTPStatusError struct {
	Operation  string
	StatusCode int
	Body       string
}

func (e *HTTPStatusError) Error() string {
	if e.Body != "" {
		return fmt.Sprintf("objstore: %s failed with HTTP %d: %s", e.Operation, e.StatusCode, e.Body)
	}
	return fmt.Sprintf("objstore: %s failed with HTTP %d", e.Operation, e.StatusCode)
}

// APIErrorDetail mirrors backend/api/response.py::ErrorDetail.
type APIErrorDetail struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

func (e *APIErrorDetail) Error() string {
	if e.Message != "" {
		return fmt.Sprintf("objstore: API error %s: %s", e.Code, e.Message)
	}
	return fmt.Sprintf("objstore: API error %s", e.Code)
}

// apiEnvelope mirrors backend/api/response.py::ApiResponse[T]:
// {"data": <T | null>, "error": {"code": "...", "message": "..."} | null}.
type apiEnvelope[T any] struct {
	Data  T               `json:"data"`
	Error *APIErrorDetail `json:"error"`
}

func (c *Client) requireBaseURL() error {
	if c.baseURL == "" {
		return errors.New("objstore: ControlPlaneBaseURL is required for presign API calls")
	}
	return nil
}

// PresignUpload requests a one-shot presigned PUT URL from control plane.
func (c *Client) PresignUpload(ctx context.Context, req PresignUploadRequest) (PresignUploadResponse, error) {
	if err := c.requireBaseURL(); err != nil {
		return PresignUploadResponse{}, err
	}
	safeKey, err := ValidateObjectKey(req.ObjectKey)
	if err != nil {
		return PresignUploadResponse{}, err
	}
	safeSHA, err := ValidateSHA256(req.ExpectedSHA256)
	if err != nil {
		return PresignUploadResponse{}, err
	}
	if req.ExpectedSizeBytes < 1 {
		return PresignUploadResponse{}, errors.New("objstore: expected_size_bytes must be >= 1")
	}
	req.ObjectKey = safeKey
	req.ExpectedSHA256 = safeSHA
	if req.HostID == "" {
		req.HostID = c.hostID
	}

	var out PresignUploadResponse
	if err := c.doControlPlaneJSON(ctx, http.MethodPost, "/api/v2/artifacts/presign-upload", req, &out); err != nil {
		return PresignUploadResponse{}, err
	}
	return out, nil
}

// CompleteUpload confirms a finished direct S3 PUT with the control plane.
func (c *Client) CompleteUpload(ctx context.Context, req CompleteUploadRequest) (CompleteUploadResponse, error) {
	if err := c.requireBaseURL(); err != nil {
		return CompleteUploadResponse{}, err
	}
	safeKey, err := ValidateObjectKey(req.ObjectKey)
	if err != nil {
		return CompleteUploadResponse{}, err
	}
	safeSHA, err := ValidateSHA256(req.ExpectedSHA256)
	if err != nil {
		return CompleteUploadResponse{}, err
	}
	if req.ExpectedSizeBytes < 1 {
		return CompleteUploadResponse{}, errors.New("objstore: expected_size_bytes must be >= 1")
	}
	req.ObjectKey = safeKey
	req.ExpectedSHA256 = safeSHA
	if req.HostID == "" {
		req.HostID = c.hostID
	}

	var out CompleteUploadResponse
	if err := c.doControlPlaneJSON(ctx, http.MethodPost, "/api/v2/artifacts/complete-upload", req, &out); err != nil {
		return CompleteUploadResponse{}, err
	}
	return out, nil
}

// PresignDownload requests a short-lived presigned GET URL from control plane.
func (c *Client) PresignDownload(
	ctx context.Context,
	role ObjectRole,
	objectKey string,
	ttlSeconds int,
) (PresignDownloadResponse, error) {
	if err := c.requireBaseURL(); err != nil {
		return PresignDownloadResponse{}, err
	}
	safeKey, err := ValidateObjectKey(objectKey)
	if err != nil {
		return PresignDownloadResponse{}, err
	}
	q := url.Values{}
	q.Set("role", string(role))
	q.Set("object_key", safeKey)
	if ttlSeconds > 0 {
		q.Set("ttl_seconds", strconv.Itoa(ttlSeconds))
	}
	var out PresignDownloadResponse
	if err := c.doControlPlaneJSON(ctx, http.MethodGet, "/api/v2/artifacts/presign-download?"+q.Encode(), nil, &out); err != nil {
		return PresignDownloadResponse{}, err
	}
	return out, nil
}

func (c *Client) doControlPlaneJSON(
	ctx context.Context,
	method string,
	path string,
	payload any,
	out any,
) error {
	var bodyReader io.Reader
	if payload != nil {
		raw, err := json.Marshal(payload)
		if err != nil {
			return fmt.Errorf("objstore: marshal request: %w", err)
		}
		bodyReader = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.baseURL+path, bodyReader)
	if err != nil {
		return err
	}
	req.Header.Set("Accept", "application/json")
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if c.agentSecret != "" {
		req.Header.Set("X-Agent-Secret", c.agentSecret)
	}

	resp, err := c.cpClient.Do(req)
	if err != nil {
		if ctxErr := ctx.Err(); ctxErr != nil {
			return ctxErr
		}
		return err
	}
	defer resp.Body.Close()

	rawResp, err := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
	if err != nil {
		return err
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		snippet := string(rawResp)
		if len(snippet) > maxErrorBodyBytes {
			snippet = snippet[:maxErrorBodyBytes]
		}
		return &HTTPStatusError{
			Operation:  method + " " + path,
			StatusCode: resp.StatusCode,
			Body:       strings.TrimSpace(snippet),
		}
	}

	var env apiEnvelope[json.RawMessage]
	if err := json.Unmarshal(rawResp, &env); err != nil {
		return fmt.Errorf("objstore: decode API envelope: %w", err)
	}
	if env.Error != nil {
		return env.Error
	}
	if len(env.Data) == 0 || string(env.Data) == "null" {
		return errors.New("objstore: API envelope contained empty data")
	}
	if err := json.Unmarshal(env.Data, out); err != nil {
		return fmt.Errorf("objstore: decode API data payload: %w", err)
	}
	return nil
}

func validatePresignedURL(rawURL string) error {
	u, err := url.Parse(strings.TrimSpace(rawURL))
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return fmt.Errorf("objstore: invalid presigned URL %q", rawURL)
	}
	return nil
}

// PutStream performs a direct streaming HTTP PUT to a presigned SeaweedFS/S3 URL
// without buffering the body in RAM and WITHOUT sending control-plane credentials.
func (c *Client) PutStream(
	ctx context.Context,
	uploadURL string,
	body io.Reader,
	contentLength int64,
	contentType string,
) (string, error) {
	if err := validatePresignedURL(uploadURL); err != nil {
		return "", err
	}
	if body == nil {
		return "", errors.New("objstore: nil upload body")
	}
	if contentLength < 0 {
		return "", errors.New("objstore: negative contentLength")
	}
	if contentLength == 0 {
		body = http.NoBody
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodPut, uploadURL, body)
	if err != nil {
		return "", err
	}
	req.ContentLength = contentLength
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}

	resp, err := c.dataClient.Do(req)
	if err != nil {
		if ctxErr := ctx.Err(); ctxErr != nil {
			return "", ctxErr
		}
		return "", err
	}
	defer resp.Body.Close()

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		errBody, _ := io.ReadAll(io.LimitReader(resp.Body, maxErrorBodyBytes))
		return "", &HTTPStatusError{
			Operation:  "PUT presigned object",
			StatusCode: resp.StatusCode,
			Body:       strings.TrimSpace(string(errBody)),
		}
	}
	_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 64*1024))
	return strings.Trim(resp.Header.Get("ETag"), `"`), nil
}

// GetStream streams a presigned S3 GET response directly into dst while computing
// SHA-256 in O(64 KiB) RAM. If expectedSHA256 is non-empty and differs, returns ErrChecksumMismatch.
func (c *Client) GetStream(
	ctx context.Context,
	downloadURL string,
	dst io.Writer,
	expectedSHA256 string,
) (TransferResult, error) {
	if err := validatePresignedURL(downloadURL); err != nil {
		return TransferResult{}, err
	}
	if dst == nil {
		return TransferResult{}, errors.New("objstore: nil destination writer")
	}
	var wantSHA string
	if strings.TrimSpace(expectedSHA256) != "" {
		var err error
		wantSHA, err = ValidateSHA256(expectedSHA256)
		if err != nil {
			return TransferResult{}, err
		}
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, downloadURL, nil)
	if err != nil {
		return TransferResult{}, err
	}
	resp, err := c.dataClient.Do(req)
	if err != nil {
		if ctxErr := ctx.Err(); ctxErr != nil {
			return TransferResult{}, ctxErr
		}
		return TransferResult{}, err
	}
	defer resp.Body.Close()

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		errBody, _ := io.ReadAll(io.LimitReader(resp.Body, maxErrorBodyBytes))
		return TransferResult{}, &HTTPStatusError{
			Operation:  "GET presigned object",
			StatusCode: resp.StatusCode,
			Body:       strings.TrimSpace(string(errBody)),
		}
	}

	maxBytes := c.maxDownloadBytes
	if maxBytes <= 0 {
		maxBytes = DefaultMaxDownloadBytes
	}
	if resp.ContentLength > maxBytes {
		return TransferResult{}, fmt.Errorf(
			"%w: content-length %d exceeds max download bytes %d",
			ErrObjectTooLarge, resp.ContentLength, maxBytes,
		)
	}

	hasher := sha256.New()
	buf := make([]byte, streamBufSize)
	written, err := copyBounded(ctx, io.MultiWriter(dst, hasher), resp.Body, maxBytes, buf)
	if err != nil {
		if ctxErr := ctx.Err(); ctxErr != nil {
			return TransferResult{Bytes: written}, ctxErr
		}
		return TransferResult{Bytes: written}, err
	}
	gotSHA := hex.EncodeToString(hasher.Sum(nil))
	if wantSHA != "" && gotSHA != wantSHA {
		return TransferResult{Bytes: written, SHA256Hex: gotSHA}, fmt.Errorf(
			"%w: got=%s want=%s",
			ErrChecksumMismatch,
			gotSHA,
			wantSHA,
		)
	}
	return TransferResult{Bytes: written, SHA256Hex: gotSHA}, nil
}

// CompressFileZstd streams srcPath into a pure-Go zstd compressed file at dstPath,
// computing exact compressed byte count and SHA-256 digest without buffering in RAM.
func CompressFileZstd(ctx context.Context, srcPath, dstPath string) (TransferResult, error) {
	in, err := os.Open(srcPath)
	if err != nil {
		return TransferResult{}, fmt.Errorf("objstore: open source %q: %w", srcPath, err)
	}
	defer in.Close()

	out, err := os.OpenFile(dstPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o600)
	if err != nil {
		return TransferResult{}, fmt.Errorf("objstore: create zstd temp %q: %w", dstPath, err)
	}

	hasher := sha256.New()
	cw := &countingWriter{w: io.MultiWriter(out, hasher)}
	enc, err := zstd.NewWriter(cw, zstd.WithEncoderLevel(zstd.SpeedDefault))
	if err != nil {
		_ = out.Close()
		_ = os.Remove(dstPath)
		return TransferResult{}, fmt.Errorf("objstore: init zstd encoder: %w", err)
	}

	buf := make([]byte, streamBufSize)
	if _, err := io.CopyBuffer(enc, &ctxReader{ctx: ctx, r: in}, buf); err != nil {
		_ = enc.Close()
		_ = out.Close()
		_ = os.Remove(dstPath)
		return TransferResult{}, err
	}
	if err := enc.Close(); err != nil {
		_ = out.Close()
		_ = os.Remove(dstPath)
		return TransferResult{}, fmt.Errorf("objstore: finalize zstd frame: %w", err)
	}
	if err := out.Close(); err != nil {
		_ = os.Remove(dstPath)
		return TransferResult{}, err
	}
	return TransferResult{
		Bytes:     cw.n,
		SHA256Hex: hex.EncodeToString(hasher.Sum(nil)),
	}, nil
}

// DecompressZstd streams pure-Go zstd decompression from src to dst with the
// default byte cap (DefaultMaxDownloadBytes, 4 GiB), aborting on overflow.
func DecompressZstd(ctx context.Context, src io.Reader, dst io.Writer) (int64, error) {
	return DecompressZstdLimited(ctx, src, dst, DefaultMaxDownloadBytes)
}

// DecompressZstdLimited streams pure-Go zstd decompression from src to dst up to
// maxBytes decompressed bytes, returning ErrObjectTooLarge (and never writing more
// than maxBytes to dst) when the decoded stream exceeds maxBytes. maxBytes <= 0
// falls back to DefaultMaxDownloadBytes.
func DecompressZstdLimited(ctx context.Context, src io.Reader, dst io.Writer, maxBytes int64) (int64, error) {
	if maxBytes <= 0 {
		maxBytes = DefaultMaxDownloadBytes
	}
	dec, err := zstd.NewReader(&ctxReader{ctx: ctx, r: src})
	if err != nil {
		return 0, fmt.Errorf("objstore: init zstd decoder: %w", err)
	}
	defer dec.Close()
	buf := make([]byte, streamBufSize)
	return copyBounded(ctx, dst, dec, maxBytes, buf)
}

// copyBounded copies at most maxBytes bytes from src to dst, then probes one
// extra byte to distinguish exact-size EOF from overflow without ever writing
// byte maxBytes+1 to dst.
func copyBounded(ctx context.Context, dst io.Writer, src io.Reader, maxBytes int64, buf []byte) (int64, error) {
	if maxBytes <= 0 {
		maxBytes = DefaultMaxDownloadBytes
	}
	cr := &ctxReader{ctx: ctx, r: src}
	lr := &io.LimitedReader{R: cr, N: maxBytes}
	n, err := io.CopyBuffer(dst, lr, buf)
	if err != nil {
		return n, err
	}
	if n < maxBytes {
		return n, nil
	}
	var one [1]byte
	_, probeErr := io.ReadFull(cr, one[:])
	if probeErr == nil {
		return n, fmt.Errorf("%w: exceeds limit %d bytes", ErrObjectTooLarge, maxBytes)
	}
	if errors.Is(probeErr, io.EOF) {
		return n, nil
	}
	return n, probeErr
}

// UploadFileZstd runs the full V2 zero-mount representative upload flow:
// zstd compress -> POST presign-upload -> direct S3 PUT -> POST complete-upload.
func (c *Client) UploadFileZstd(ctx context.Context, localPath string, meta UploadMetadata) (UploadZstdResult, error) {
	safeKey, err := ValidateObjectKey(meta.ObjectKey)
	if err != nil {
		return UploadZstdResult{}, err
	}

	if c.tempDir != "" {
		if err := os.MkdirAll(c.tempDir, 0o755); err != nil {
			return UploadZstdResult{}, fmt.Errorf("objstore: ensure tempDir %q: %w", c.tempDir, err)
		}
	}
	tmpFile, err := os.CreateTemp(c.tempDir, "stp-zstd-upload-*.zst")
	if err != nil {
		return UploadZstdResult{}, fmt.Errorf("objstore: create staging zst: %w", err)
	}
	tmpPath := tmpFile.Name()
	_ = tmpFile.Close()
	defer os.Remove(tmpPath)

	compressed, err := CompressFileZstd(ctx, localPath, tmpPath)
	if err != nil {
		return UploadZstdResult{}, err
	}

	hostID := strings.TrimSpace(meta.HostID)
	if hostID == "" {
		hostID = c.hostID
	}

	grant, err := c.PresignUpload(ctx, PresignUploadRequest{
		Role:              meta.Role,
		ObjectKey:         safeKey,
		ExpectedSHA256:    compressed.SHA256Hex,
		ExpectedSizeBytes: compressed.Bytes,
		HostID:            hostID,
		PlanRunID:         meta.PlanRunID,
		JobID:             meta.JobID,
		ExecutionEpoch:    meta.ExecutionEpoch,
		LeaseFencingToken: meta.LeaseFencingToken,
		TTLSeconds:        meta.TTLSeconds,
	})
	if err != nil {
		return UploadZstdResult{}, err
	}
	if grant.Method != "" && !strings.EqualFold(grant.Method, http.MethodPut) {
		return UploadZstdResult{}, fmt.Errorf("objstore: unexpected presign upload method %q", grant.Method)
	}
	if grant.MaxBytes > 0 && compressed.Bytes > grant.MaxBytes {
		return UploadZstdResult{}, fmt.Errorf("objstore: compressed size %d exceeds grant max_bytes %d", compressed.Bytes, grant.MaxBytes)
	}

	f, err := os.Open(tmpPath)
	if err != nil {
		return UploadZstdResult{}, err
	}
	etag, err := c.PutStream(ctx, grant.UploadURL, f, compressed.Bytes, "application/zstd")
	_ = f.Close()
	if err != nil {
		return UploadZstdResult{}, err
	}

	comp, err := c.CompleteUpload(ctx, CompleteUploadRequest{
		Role:              meta.Role,
		ObjectKey:         safeKey,
		ExpectedSHA256:    compressed.SHA256Hex,
		ExpectedSizeBytes: compressed.Bytes,
		HostID:            hostID,
		PlanRunID:         meta.PlanRunID,
		JobID:             meta.JobID,
		ExecutionEpoch:    meta.ExecutionEpoch,
		LeaseFencingToken: meta.LeaseFencingToken,
		ZstdVerified:      true,
	})
	if err != nil {
		return UploadZstdResult{}, err
	}
	return UploadZstdResult{
		Compressed: compressed,
		ETag:       etag,
		Completion: comp,
	}, nil
}

// DownloadFile fetches a presigned object atomically into destPath: streams into
// a sibling temp file, verifies expectedSHA256, fsyncs, and atomically renames
// so no partial/corrupt file ever appears at destPath.
func (c *Client) DownloadFile(
	ctx context.Context,
	role ObjectRole,
	objectKey string,
	destPath string,
	expectedSHA256 string,
) (TransferResult, error) {
	if strings.TrimSpace(expectedSHA256) != "" {
		if _, err := ValidateSHA256(expectedSHA256); err != nil {
			return TransferResult{}, err
		}
	}
	grant, err := c.PresignDownload(ctx, role, objectKey, 0)
	if err != nil {
		return TransferResult{}, err
	}
	if grant.Method != "" && !strings.EqualFold(grant.Method, http.MethodGet) {
		return TransferResult{}, fmt.Errorf("objstore: unexpected presign download method %q", grant.Method)
	}
	dir := filepath.Dir(destPath)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return TransferResult{}, err
	}
	tmp, err := os.CreateTemp(dir, ".stp-dl-*.tmp")
	if err != nil {
		return TransferResult{}, err
	}
	tmpPath := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpPath)
		}
	}()

	res, err := c.GetStream(ctx, grant.DownloadURL, tmp, expectedSHA256)
	if err != nil {
		_ = tmp.Close()
		return res, err
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return res, err
	}
	if err := tmp.Close(); err != nil {
		return res, err
	}
	if err := os.Rename(tmpPath, destPath); err != nil {
		return res, err
	}
	cleanup = false
	return res, nil
}

type countingWriter struct {
	w io.Writer
	n int64
}

func (c *countingWriter) Write(p []byte) (int, error) {
	n, err := c.w.Write(p)
	c.n += int64(n)
	return n, err
}

type ctxReader struct {
	ctx context.Context
	r   io.Reader
}

func (cr *ctxReader) Read(p []byte) (int, error) {
	if err := cr.ctx.Err(); err != nil {
		return 0, err
	}
	return cr.r.Read(p)
}

// UploadRawResult summarizes an uncompressed raw upload and its completion receipt.
type UploadRawResult struct {
	Raw        TransferResult
	ETag       string
	Completion CompleteUploadResponse
}

// IsRawUploadCandidateName reports whether a file basename is eligible for raw
// upload (rejects dot-files and .tmp/.part/.new staging artifacts).
func IsRawUploadCandidateName(base string) bool {
	if base == "" || base == "." || strings.HasPrefix(base, ".") {
		return false
	}
	lower := strings.ToLower(base)
	for _, suffix := range []string{".tmp", ".part", ".new"} {
		if strings.HasSuffix(lower, suffix) {
			return false
		}
	}
	return true
}

func rawUploadContentType(localPath string) string {
	switch strings.ToLower(filepath.Ext(localPath)) {
	case ".hprof":
		return "application/octet-stream"
	case ".txt", ".jsonl":
		return "text/plain; charset=utf-8"
	default:
		return "application/octet-stream"
	}
}

type rawCountingReader struct {
	ctx  context.Context
	r    io.Reader
	want int64
	n    int64
}

func (r *rawCountingReader) Read(p []byte) (int, error) {
	if err := r.ctx.Err(); err != nil {
		return 0, err
	}
	if r.n >= r.want {
		return 0, io.EOF
	}
	if rem := r.want - r.n; int64(len(p)) > rem {
		p = p[:rem]
	}
	n, err := r.r.Read(p)
	r.n += int64(n)
	if n > 0 {
		return n, nil
	}
	if errors.Is(err, io.EOF) {
		return 0, fmt.Errorf("%w: read %d of %d declared bytes", ErrUploadSizeMismatch, r.n, r.want)
	}
	if err != nil {
		return 0, err
	}
	return 0, nil
}

// UploadFileRaw uploads an already-complete local artifact uncompressed (ADR-0076
// D1.1 exemption for 4C custom artifacts, Owner ruling issuecomment-8251615848):
// Lstat regular-file guard -> 64 KiB streaming SHA-256 (zero local temp copy) ->
// POST presign-upload -> direct S3 PUT with an exact byte-counting reader ->
// POST complete-upload with ZstdVerified=false. Watermark advancement is left to
// callers and MUST only happen when err == nil and Completion.Verified == true.
func (c *Client) UploadFileRaw(ctx context.Context, localPath string, meta UploadMetadata) (UploadRawResult, error) {
	if err := ctx.Err(); err != nil {
		return UploadRawResult{}, err
	}
	safeKey, err := ValidateObjectKey(meta.ObjectKey)
	if err != nil {
		return UploadRawResult{}, err
	}

	linfo, err := os.Lstat(localPath)
	if err != nil {
		return UploadRawResult{}, fmt.Errorf("objstore: lstat raw upload %q: %w", localPath, err)
	}
	if linfo.Mode()&os.ModeSymlink != 0 || !linfo.Mode().IsRegular() {
		return UploadRawResult{}, fmt.Errorf("%w: %q must be a regular file (mode=%s)", ErrInvalidRawUpload, localPath, linfo.Mode())
	}
	if !IsRawUploadCandidateName(filepath.Base(localPath)) {
		return UploadRawResult{}, fmt.Errorf("%w: disallowed file name %q", ErrInvalidRawUpload, filepath.Base(localPath))
	}

	maxBytes := c.maxUploadBytes
	if maxBytes <= 0 {
		maxBytes = DefaultMaxUploadBytes
	}
	if linfo.Size() < 1 {
		return UploadRawResult{}, fmt.Errorf("%w: empty file %q", ErrInvalidRawUpload, localPath)
	}
	if linfo.Size() > maxBytes {
		return UploadRawResult{}, fmt.Errorf("%w: raw file size %d exceeds max upload bytes %d", ErrObjectTooLarge, linfo.Size(), maxBytes)
	}

	f, err := os.Open(localPath)
	if err != nil {
		return UploadRawResult{}, fmt.Errorf("objstore: open raw upload %q: %w", localPath, err)
	}
	defer f.Close()

	finfo, err := f.Stat()
	if err != nil {
		return UploadRawResult{}, err
	}
	if !finfo.Mode().IsRegular() || !os.SameFile(linfo, finfo) {
		return UploadRawResult{}, fmt.Errorf("%w: %q changed identity or is not regular after open", ErrInvalidRawUpload, localPath)
	}
	size := finfo.Size()
	if size < 1 {
		return UploadRawResult{}, fmt.Errorf("%w: empty file %q", ErrInvalidRawUpload, localPath)
	}
	if size > maxBytes {
		return UploadRawResult{}, fmt.Errorf("%w: raw file size %d exceeds max upload bytes %d", ErrObjectTooLarge, size, maxBytes)
	}

	hasher := sha256.New()
	buf := make([]byte, streamBufSize)
	hashed, err := io.CopyBuffer(hasher, io.LimitReader(&ctxReader{ctx: ctx, r: f}, size), buf)
	if err != nil {
		return UploadRawResult{}, err
	}
	if hashed != size {
		return UploadRawResult{}, fmt.Errorf("%w: hashed %d of %d declared bytes", ErrUploadSizeMismatch, hashed, size)
	}
	stAfterHash, statErr := f.Stat()
	if statErr != nil {
		return UploadRawResult{}, statErr
	}
	if stAfterHash.Size() != size {
		return UploadRawResult{}, fmt.Errorf("%w: file size changed during sha256 pass (%d -> %d)", ErrUploadSizeMismatch, size, stAfterHash.Size())
	}
	shaHex := hex.EncodeToString(hasher.Sum(nil))

	hostID := strings.TrimSpace(meta.HostID)
	if hostID == "" {
		hostID = c.hostID
	}
	grant, err := c.PresignUpload(ctx, PresignUploadRequest{
		Role:              meta.Role,
		ObjectKey:         safeKey,
		ExpectedSHA256:    shaHex,
		ExpectedSizeBytes: size,
		HostID:            hostID,
		PlanRunID:         meta.PlanRunID,
		JobID:             meta.JobID,
		ExecutionEpoch:    meta.ExecutionEpoch,
		LeaseFencingToken: meta.LeaseFencingToken,
		TTLSeconds:        meta.TTLSeconds,
	})
	if err != nil {
		return UploadRawResult{}, err
	}
	if grant.Method != "" && !strings.EqualFold(grant.Method, http.MethodPut) {
		return UploadRawResult{}, fmt.Errorf("objstore: unexpected presign upload method %q", grant.Method)
	}
	if grant.MaxBytes > 0 && size > grant.MaxBytes {
		return UploadRawResult{}, fmt.Errorf("%w: raw size %d exceeds grant max_bytes %d", ErrObjectTooLarge, size, grant.MaxBytes)
	}

	if _, err := f.Seek(0, io.SeekStart); err != nil {
		return UploadRawResult{}, err
	}
	counter := &rawCountingReader{ctx: ctx, r: f, want: size}
	etag, err := c.PutStream(ctx, grant.UploadURL, counter, size, rawUploadContentType(localPath))
	if err != nil {
		return UploadRawResult{}, err
	}
	if counter.n != size {
		return UploadRawResult{}, fmt.Errorf("%w: transport read %d bytes, declared %d", ErrUploadSizeMismatch, counter.n, size)
	}
	var extra [1]byte
	if m, _ := io.ReadFull(f, extra[:]); m > 0 {
		return UploadRawResult{}, fmt.Errorf("%w: file grew beyond declared %d bytes during PUT", ErrUploadSizeMismatch, size)
	}

	comp, err := c.CompleteUpload(ctx, CompleteUploadRequest{
		Role:              meta.Role,
		ObjectKey:         safeKey,
		ExpectedSHA256:    shaHex,
		ExpectedSizeBytes: size,
		HostID:            hostID,
		PlanRunID:         meta.PlanRunID,
		JobID:             meta.JobID,
		ExecutionEpoch:    meta.ExecutionEpoch,
		LeaseFencingToken: meta.LeaseFencingToken,
		ZstdVerified:      false,
	})
	if err != nil {
		return UploadRawResult{}, err
	}
	res := UploadRawResult{
		Raw:        TransferResult{Bytes: size, SHA256Hex: shaHex},
		ETag:       etag,
		Completion: comp,
	}
	if !comp.Verified {
		return res, fmt.Errorf("%w: object %q", ErrUploadNotVerified, safeKey)
	}
	return res, nil
}
