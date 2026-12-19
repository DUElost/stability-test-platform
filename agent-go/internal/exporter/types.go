package exporter

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"path"
	"regexp"
	"strings"
	"syscall"
)

const (
	ExportDispatchSchema        = "stp.v2_delivery_export_dispatch"
	ExportDispatchSchemaVersion = "1.0"
	ExportReceiptSchema         = "stp.v2_delivery_export_receipt"
	ExportReceiptSchemaVersion  = "1.0"

	DefaultExportSubject   = "stp.jobs.delivery.export"
	DefaultDurableConsumer = "v2-delivery-exporter"
)

var (
	ErrOverwriteRejected    = errors.New("exporter: destination exists with divergent non-.DEC content")
	ErrSymlinkRejected      = errors.New("exporter: symlink rejected under export root")
	ErrUnsafeArchiveEntry   = errors.New("exporter: unsafe tar entry rejected")
	ErrArchiveLimitExceeded = errors.New("exporter: archive size or entry count limit exceeded")
	ErrDigestMismatch       = errors.New("exporter: sha256 or size mismatch")
	ErrDecMissing           = errors.New("exporter: MTK representative missing *.DEC/__exp_main.txt")
	ErrPathUnreachable      = errors.New("exporter: mapped local Path is unreachable or invalid")
	ErrTargetConflict       = errors.New("exporter: target folder conflicts with merge_strategy")
)

// TransientError wraps retryable transport, HTTP 5xx/429/408, or broker outages so
// Runner skips marking FAILED and Daemon issues NakWithDelay for JetStream redelivery.
type TransientError struct {
	Err error
}

func (e *TransientError) Error() string {
	if e == nil || e.Err == nil {
		return "exporter: transient error"
	}
	return e.Err.Error()
}

func (e *TransientError) Unwrap() error {
	if e == nil {
		return nil
	}
	return e.Err
}

// IsRetryableError classifies transient outages and graceful shutdown cancellation
// separately from deterministic business/integrity failures.
func IsRetryableError(ctx context.Context, err error) bool {
	if err == nil {
		return false
	}
	if ctx != nil && ctx.Err() != nil {
		return true
	}
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return true
	}
	var te *TransientError
	if errors.As(err, &te) {
		return true
	}
	var apiErr *ControlPlaneAPIError
	if errors.As(err, &apiErr) {
		if apiErr.StatusCode >= 500 ||
			apiErr.StatusCode == http.StatusTooManyRequests ||
			apiErr.StatusCode == http.StatusRequestTimeout {
			return true
		}
		if apiErr.StatusCode == http.StatusConflict && apiErr.Code == "delivery_export_claimed_by_other" {
			return true
		}
		return false
	}
	var netErr net.Error
	if errors.As(err, &netErr) {
		return true
	}
	var urlErr *url.Error
	if errors.As(err, &urlErr) {
		return true
	}
	if errors.Is(err, syscall.ECONNREFUSED) ||
		errors.Is(err, syscall.ECONNRESET) ||
		errors.Is(err, syscall.EPIPE) ||
		errors.Is(err, syscall.ETIMEDOUT) {
		return true
	}
	return false
}

var (
	safeFolderRe  = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)
	safeSegmentRe = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:@+=-]{0,159}$`)
	sha256HexRe   = regexp.MustCompile(`^[0-9a-f]{64}$`)
	privateIPDot  = regexp.MustCompile(`(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})`)
	privateIPDash = regexp.MustCompile(`(?:10-\d{1,3}-\d{1,3}-\d{1,3}|172-(?:1[6-9]|2\d|3[01])-\d{1,3}-\d{1,3}|192-168-\d{1,3}-\d{1,3})`)
)

// DispatchMessage is the NATS JetStream payload published by control plane on STP_JOBS.
type DispatchMessage struct {
	Schema           string `json:"schema"`
	SchemaVersion    string `json:"schema_version"`
	ExportID         string `json:"export_id"`
	PackageID        string `json:"package_id"`
	RootPlanRunID    int64  `json:"root_plan_run_id"`
	ManifestSHA256   string `json:"manifest_sha256"`
	TargetFolderName string `json:"target_folder_name"`
	MergeStrategy    string `json:"merge_strategy"`
	DispatchedAt     string `json:"dispatched_at,omitempty"`
}

// ClaimRequest is sent to POST /api/v2/delivery/exports/{export_id}/claim.
type ClaimRequest struct {
	ExporterHostID string `json:"exporter_host_id"`
}

// ClaimRepresentative describes one verified stp-evidence object to download and extract.
type ClaimRepresentative struct {
	IssueIndex      int    `json:"issue_index"`
	OccurrenceKey   string `json:"occurrence_key"`
	Serial          string `json:"serial"`
	Entry           string `json:"entry"`
	ObjectKey       string `json:"object_key"`
	SHA256          string `json:"sha256"`
	SizeBytes       int64  `json:"size_bytes"`
	PresignedGetURL string `json:"presigned_get_url"`
	ExpiresAt       string `json:"expires_at,omitempty"`
}

// ClaimSlice describes one physically isolated platform x build slice.
type ClaimSlice struct {
	SliceKey        string                `json:"slice_key"`
	Platform        string                `json:"platform"`
	BuildVersion    string                `json:"build_version"`
	BuildSlug       string                `json:"build_slug"`
	SliceDirName    string                `json:"slice_dir_name"`
	IssueCount      int                   `json:"issue_count"`
	Representatives []ClaimRepresentative `json:"representatives"`
}

// ClaimResponse is returned by POST /api/v2/delivery/exports/{export_id}/claim.
type ClaimResponse struct {
	AlreadySucceeded bool         `json:"already_succeeded"`
	ExportID         string       `json:"export_id"`
	PackageID        string       `json:"package_id"`
	RootPlanRunID    int64        `json:"root_plan_run_id"`
	ManifestSHA256   string       `json:"manifest_sha256"`
	TargetFolderName string       `json:"target_folder_name"`
	MergeStrategy    string       `json:"merge_strategy"`
	VendorPathPrefix string       `json:"vendor_path_prefix"`
	Attempt          int          `json:"attempt"`
	ClaimExpiresAt   string       `json:"claim_expires_at,omitempty"`
	Slices           []ClaimSlice `json:"slices"`
}

// ResolvedPathItem reports one verified local/vendor path back to CP for final .xls rendering.
type ResolvedPathItem struct {
	OccurrenceKey string `json:"occurrence_key"`
	VendorPath    string `json:"vendor_path"`
}

// RenderFinalXlsSliceRequest groups verified resolved paths for a single slice.
type RenderFinalXlsSliceRequest struct {
	SliceKey      string             `json:"slice_key"`
	ResolvedPaths []ResolvedPathItem `json:"resolved_paths"`
}

// RenderFinalXlsRequest is sent to POST /api/v2/delivery/exports/{export_id}/render-final-xls.
type RenderFinalXlsRequest struct {
	Attempt        int                          `json:"attempt"`
	ExporterHostID string                       `json:"exporter_host_id"`
	Slices         []RenderFinalXlsSliceRequest `json:"slices"`
}

// RenderedFinalXlsSlice holds one authoritative 15-column xlwt final .xls rendered by CP.
type RenderedFinalXlsSlice struct {
	SliceKey     string `json:"slice_key"`
	SliceDirName string `json:"slice_dir_name"`
	Filename     string `json:"filename"`
	SHA256       string `json:"sha256"`
	SizeBytes    int64  `json:"size_bytes"`
	ContentB64   string `json:"content_b64"`
}

// RenderFinalXlsResponse is returned by POST /api/v2/delivery/exports/{export_id}/render-final-xls.
type RenderFinalXlsResponse struct {
	ExportID       string                  `json:"export_id"`
	PackageID      string                  `json:"package_id"`
	ManifestSHA256 string                  `json:"manifest_sha256"`
	Attempt        int                     `json:"attempt"`
	TSCompact      string                  `json:"ts_compact"`
	Slices         []RenderedFinalXlsSlice `json:"slices"`
}

// ExportReceiptBackup records a pre-existing final .xls backed up before publishing.
type ExportReceiptBackup struct {
	Original string `json:"original"`
	Backup   string `json:"backup"`
	SHA256   string `json:"sha256"`
}

// ExportReceiptRepAction records the outcome for one representative directory.
type ExportReceiptRepAction struct {
	OccurrenceKey string `json:"occurrence_key"`
	Serial        string `json:"serial"`
	Entry         string `json:"entry"`
	Action        string `json:"action"` // "copied" | "skipped"
	VendorPath    string `json:"vendor_path"`
	ArchiveSHA256 string `json:"archive_sha256"`
	DecExtracted  bool   `json:"dec_extracted,omitempty"`
}

// ExportReceiptSlice records per-slice Stage B export verification evidence.
type ExportReceiptSlice struct {
	SliceKey          string                   `json:"slice_key"`
	Platform          string                   `json:"platform"`
	BuildVersion      string                   `json:"build_version"`
	BuildSlug         string                   `json:"build_slug"`
	SliceDirName      string                   `json:"slice_dir_name"`
	FinalXlsFilename  string                   `json:"final_xls_filename"`
	FinalXlsSHA256    string                   `json:"final_xls_sha256"`
	FinalXlsSizeBytes int64                    `json:"final_xls_size_bytes"`
	VerifiedPathCount int                      `json:"verified_path_count"`
	Backups           []ExportReceiptBackup    `json:"backups"`
	Representatives   []ExportReceiptRepAction `json:"representatives"`
}

// ExportReceipt is persisted both on storage host disk (export_receipt.json) and CP DB.
type ExportReceipt struct {
	Schema           string               `json:"schema"`
	SchemaVersion    string               `json:"schema_version"`
	Status           string               `json:"status"`
	ExportID         string               `json:"export_id"`
	PackageID        string               `json:"package_id"`
	RootPlanRunID    int64                `json:"root_plan_run_id"`
	ManifestSHA256   string               `json:"manifest_sha256"`
	TargetFolderName string               `json:"target_folder_name"`
	MergeStrategy    string               `json:"merge_strategy"`
	VendorPathPrefix string               `json:"vendor_path_prefix"`
	ExporterHostID   string               `json:"exporter_host_id"`
	Attempt          int                  `json:"attempt"`
	ExportedAt       string               `json:"exported_at"`
	Slices           []ExportReceiptSlice `json:"slices"`
}

// CompleteRequest is sent to POST /api/v2/delivery/exports/{export_id}/complete.
type CompleteRequest struct {
	Attempt        int            `json:"attempt"`
	ExporterHostID string         `json:"exporter_host_id"`
	Status         string         `json:"status"` // "SUCCEEDED" | "FAILED"
	ManifestSHA256 string         `json:"manifest_sha256"`
	Receipt        *ExportReceipt `json:"receipt,omitempty"`
	ErrorCode      string         `json:"error_code,omitempty"`
	ErrorDetail    string         `json:"error_detail,omitempty"`
}

// ExportStatusOut mirrors backend DeliveryV2ExportOut.
type ExportStatusOut struct {
	ExportID string `json:"export_id"`
	Status   string `json:"status"`
	Attempt  int    `json:"attempt"`
}

func hasControlChars(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] < 0x20 || s[i] == 0x7f {
			return true
		}
	}
	return false
}

// ValidateTargetFolderName enforces ADR-0077 D3.1 defense-in-depth rules on the storage host.
func ValidateTargetFolderName(name string) (string, error) {
	cleaned := strings.TrimSpace(name)
	if cleaned == "" || cleaned != name {
		return "", fmt.Errorf("exporter: target_folder_name must be non-empty without surrounding whitespace")
	}
	if strings.Contains(cleaned, "/") || strings.Contains(cleaned, `\`) || strings.Contains(cleaned, "..") {
		return "", fmt.Errorf("exporter: target_folder_name must not contain path separators or '..'")
	}
	if hasControlChars(cleaned) {
		return "", fmt.Errorf("exporter: target_folder_name contains control characters")
	}
	if privateIPDot.MatchString(cleaned) || privateIPDash.MatchString(cleaned) {
		return "", fmt.Errorf("exporter: target_folder_name must not embed private IP literals")
	}
	if !safeFolderRe.MatchString(cleaned) {
		return "", fmt.Errorf("exporter: target_folder_name %q is not a safe folder segment", name)
	}
	return cleaned, nil
}

// ValidateMergeStrategy enforces literal "create_new" or "merge_existing".
func ValidateMergeStrategy(strategy string) (string, error) {
	switch strategy {
	case "create_new", "merge_existing":
		return strategy, nil
	default:
		return "", fmt.Errorf("exporter: unsupported merge_strategy %q", strategy)
	}
}

// ValidateVendorPathPrefix validates an absolute normalized POSIX vendor prefix.
func ValidateVendorPathPrefix(prefix string) (string, error) {
	cleaned := strings.TrimSpace(prefix)
	if cleaned == "" || !strings.HasPrefix(cleaned, "/") || strings.Contains(cleaned, `\`) || hasControlChars(cleaned) {
		return "", fmt.Errorf("exporter: vendor_path_prefix %q must be an absolute POSIX path", prefix)
	}
	for _, seg := range strings.Split(cleaned, "/") {
		if seg == ".." {
			return "", fmt.Errorf("exporter: vendor_path_prefix %q contains '..'", prefix)
		}
	}
	norm := strings.TrimRight(path.Clean(cleaned), "/")
	if norm == "" || !strings.HasPrefix(norm, "/") {
		return "", fmt.Errorf("exporter: vendor_path_prefix must not be root '/'")
	}
	return norm, nil
}

// ValidateSafeSegment validates a single non-traversal path segment (slice dir, serial, entry).
func ValidateSafeSegment(raw, field string) (string, error) {
	cleaned := strings.TrimSpace(raw)
	if cleaned == "" || cleaned == "." || cleaned == ".." ||
		strings.Contains(cleaned, "/") || strings.Contains(cleaned, `\`) ||
		strings.Contains(cleaned, "..") || hasControlChars(cleaned) ||
		!safeSegmentRe.MatchString(cleaned) {
		return "", fmt.Errorf("exporter: unsafe segment in %s: %q", field, raw)
	}
	return cleaned, nil
}

// ValidateSHA256Hex validates a 64-char lowercase hex SHA-256 string.
func ValidateSHA256Hex(raw string) (string, error) {
	norm := strings.ToLower(strings.TrimSpace(raw))
	if !sha256HexRe.MatchString(norm) {
		return "", fmt.Errorf("exporter: invalid sha256 digest %q", raw)
	}
	return norm, nil
}
