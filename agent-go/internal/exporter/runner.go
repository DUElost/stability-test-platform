package exporter

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
	"time"
)

// RunnerConfig configures a local 15.4/8.31 Stage B export runner.
type RunnerConfig struct {
	HostID         string
	ExportRoot     string
	WorkDir        string
	AEEExtractTool string
	DecLockDir     string
	Limits         ExtractLimits
	DecExtractHook DecExtractFunc
	Clock          func() time.Time
}

// Runner executes Stage B controlled exports on the local storage host (15.4 / 8.31).
type Runner struct {
	cfg          RunnerConfig
	cp           *ControlPlaneClient
	s3HTTP       *http.Client
	clock        func() time.Time
	limits       ExtractLimits
	promoteDirFn func(srcDir, dstDir string) error
}

// NewRunner constructs a validated Stage B export runner.
func NewRunner(cfg RunnerConfig, cp *ControlPlaneClient, s3HTTP *http.Client) (*Runner, error) {
	hostID, err := ValidateSafeSegment(cfg.HostID, "exporter_host_id")
	if err != nil {
		return nil, err
	}
	root := strings.TrimSpace(cfg.ExportRoot)
	if root == "" || !filepath.IsAbs(root) {
		return nil, fmt.Errorf("exporter: ExportRoot must be an absolute path: %q", cfg.ExportRoot)
	}
	for _, seg := range strings.Split(filepath.ToSlash(root), "/") {
		if seg == ".." {
			return nil, fmt.Errorf("exporter: ExportRoot must not contain '..': %q", cfg.ExportRoot)
		}
	}
	if cp == nil {
		return nil, errors.New("exporter: ControlPlaneClient is required")
	}
	if s3HTTP == nil {
		s3HTTP = NewLoopbackHTTPClient("", 15*time.Minute)
	}
	clk := cfg.Clock
	if clk == nil {
		clk = func() time.Time { return time.Now().UTC() }
	}
	cfg.HostID = hostID
	cfg.ExportRoot = filepath.Clean(root)
	return &Runner{
		cfg:    cfg,
		cp:     cp,
		s3HTTP: s3HTTP,
		clock:  clk,
		limits: cfg.Limits.withDefaults(),
	}, nil
}

// ExecuteResult summarizes the outcome of one Stage B export run.
type ExecuteResult struct {
	AlreadySucceeded bool
	Receipt          *ExportReceipt
}

// Execute runs the full Stage B pipeline for one export_id:
// claim -> validate -> download & SHA-256 verify -> safe extract & non-overwrite publish ->
// verify local Path -> render authoritative xlwt final .xls via CP -> verify .xls SHA-256 ->
// backup old .xls & atomic publish final .xls + export_receipt.json -> report SUCCEEDED/FAILED.
func (r *Runner) Execute(ctx context.Context, exportID string) (*ExecuteResult, error) {
	claim, err := r.cp.ClaimExport(ctx, exportID, r.cfg.HostID)
	if err != nil {
		return nil, err
	}
	if claim.AlreadySucceeded {
		return &ExecuteResult{AlreadySucceeded: true}, nil
	}

	receipt, runErr := r.executeClaimed(ctx, claim)
	if runErr != nil {
		if IsRetryableError(ctx, runErr) {
			// Transient upstream/transport error or graceful shutdown (SIGTERM):
			// never mark FAILED in CP so daemon.go can NakWithDelay for clean retry.
			return nil, runErr
		}
		if repErr := r.reportFailure(claim, runErr); repErr != nil && IsRetryableError(ctx, repErr) {
			// Could not reach CP to persist FAILED; surface transient error so daemon NAKs
			// instead of Ack-dropping an unsettled RUNNING export row.
			return nil, repErr
		}
		return nil, runErr
	}

	_, compErr := r.cp.CompleteExport(ctx, claim.ExportID, CompleteRequest{
		Attempt:        claim.Attempt,
		ExporterHostID: r.cfg.HostID,
		Status:         "SUCCEEDED",
		ManifestSHA256: claim.ManifestSHA256,
		Receipt:        receipt,
	})
	if compErr != nil {
		return nil, compErr
	}
	return &ExecuteResult{Receipt: receipt}, nil
}

func (r *Runner) reportFailure(claim *ClaimResponse, runErr error) error {
	failCtx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	detail := runErr.Error()
	if len(detail) > 1000 {
		detail = detail[:1000]
	}
	_, err := r.cp.CompleteExport(failCtx, claim.ExportID, CompleteRequest{
		Attempt:        claim.Attempt,
		ExporterHostID: r.cfg.HostID,
		Status:         "FAILED",
		ManifestSHA256: claim.ManifestSHA256,
		ErrorCode:      classifyErrorCode(runErr),
		ErrorDetail:    detail,
	})
	return err
}

func classifyErrorCode(err error) string {
	switch {
	case errors.Is(err, ErrOverwriteRejected):
		return "delivery_export_overwrite_rejected"
	case errors.Is(err, ErrSymlinkRejected):
		return "delivery_symlink_rejected"
	case errors.Is(err, ErrUnsafeArchiveEntry):
		return "delivery_unsafe_archive"
	case errors.Is(err, ErrArchiveLimitExceeded):
		return "delivery_archive_limit_exceeded"
	case errors.Is(err, ErrDigestMismatch):
		return "delivery_digest_mismatch"
	case errors.Is(err, ErrDecMissing):
		return "delivery_dec_missing"
	case errors.Is(err, ErrPathUnreachable):
		return "delivery_path_unreachable"
	case errors.Is(err, ErrTargetConflict):
		return "delivery_target_conflict"
	default:
		return "delivery_export_failed"
	}
}

func (r *Runner) executeClaimed(ctx context.Context, claim *ClaimResponse) (*ExportReceipt, error) {
	if _, err := ValidateSHA256Hex(claim.ManifestSHA256); err != nil {
		return nil, err
	}
	targetFolder, err := ValidateTargetFolderName(claim.TargetFolderName)
	if err != nil {
		return nil, err
	}
	mergeStrategy, err := ValidateMergeStrategy(claim.MergeStrategy)
	if err != nil {
		return nil, err
	}
	vendorPrefix, err := ValidateVendorPathPrefix(claim.VendorPathPrefix)
	if err != nil {
		return nil, err
	}
	if len(claim.Slices) == 0 {
		return nil, errors.New("exporter: claimed export contains zero slices")
	}

	// Verify export root itself has no ancestor symlinks and is a plain directory.
	if err := AssertNoSymlinkInAncestors(r.cfg.ExportRoot); err != nil {
		return nil, err
	}
	if err := os.MkdirAll(r.cfg.ExportRoot, 0o755); err != nil {
		return nil, fmt.Errorf("exporter: ensure export root %s: %w", r.cfg.ExportRoot, err)
	}
	fiRoot, err := os.Lstat(r.cfg.ExportRoot)
	if err != nil {
		return nil, fmt.Errorf("exporter: lstat export root: %w", err)
	}
	if fiRoot.Mode()&os.ModeSymlink != 0 || !fiRoot.IsDir() {
		return nil, fmt.Errorf("%w: export root %s must be a plain directory", ErrSymlinkRejected, r.cfg.ExportRoot)
	}
	resolvedExportRoot, err := filepath.EvalSymlinks(r.cfg.ExportRoot)
	if err != nil {
		return nil, fmt.Errorf("exporter: resolve export root: %w", err)
	}

	targetDir := filepath.Join(r.cfg.ExportRoot, targetFolder)
	workRoot := targetDir
	stagingDir := ""
	cleanupStaging := false
	defer func() {
		if cleanupStaging && stagingDir != "" {
			_ = safeRemoveAllNoFollow(stagingDir)
		}
	}()
	if fi, lerr := os.Lstat(targetDir); lerr == nil {
		if fi.Mode()&os.ModeSymlink != 0 {
			return nil, fmt.Errorf("%w: target folder %s is a symlink", ErrSymlinkRejected, targetDir)
		}
		if !fi.IsDir() {
			return nil, fmt.Errorf("%w: target %s is not a directory", ErrTargetConflict, targetFolder)
		}
		if mergeStrategy == "create_new" {
			// Idempotent resume when a previous attempt of THIS exact export_id already
			// completed disk publish (all final .xls + export_receipt_<export_id>.json verified)
			// and only CompleteExport(SUCCEEDED) failed transiently (e.g. HTTP 503).
			if resumed, ok := r.tryResumeCompletedCreateNew(claim, targetDir, targetFolder, vendorPrefix, resolvedExportRoot); ok {
				return resumed, nil
			}
			return nil, fmt.Errorf("%w: create_new refused because %s already exists", ErrTargetConflict, targetFolder)
		}
	} else if errors.Is(lerr, os.ErrNotExist) {
		if mergeStrategy == "merge_existing" {
			return nil, fmt.Errorf("%w: merge_existing requires existing target folder %s", ErrTargetConflict, targetFolder)
		}
		// Stage create_new outputs inside a hidden same-filesystem dir under ExportRoot so
		// mid-flight failures never leave partial artifacts at targetDir and promotion uses
		// atomic non-overwriting rename (RENAME_NOREPLACE on Linux).
		stagingDir, err = os.MkdirTemp(r.cfg.ExportRoot, ".stp-export-staging-"+claim.ExportID+"-*")
		if err != nil {
			return nil, fmt.Errorf("exporter: create staging dir: %w", err)
		}
		workRoot = stagingDir
		cleanupStaging = true
	} else {
		return nil, fmt.Errorf("exporter: lstat target folder %s: %w", targetDir, lerr)
	}
	resolvedWorkRoot := resolvedExportRoot
	if workRoot != targetDir {
		resolvedWorkRoot, err = filepath.EvalSymlinks(workRoot)
		if err != nil {
			return nil, fmt.Errorf("exporter: resolve staging dir: %w", err)
		}
		if !isSubpath(resolvedExportRoot, resolvedWorkRoot) {
			return nil, fmt.Errorf("%w: staging dir %s escapes export root", ErrSymlinkRejected, workRoot)
		}
	}

	// Temporary scratch root for downloads and extraction (always cleaned up).
	workBase := strings.TrimSpace(r.cfg.WorkDir)
	if workBase != "" {
		if err := os.MkdirAll(workBase, 0o700); err != nil {
			return nil, fmt.Errorf("exporter: mkdir work base: %w", err)
		}
	}
	scratchDir, err := os.MkdirTemp(workBase, "stp-export-"+claim.ExportID+"-*")
	if err != nil {
		return nil, fmt.Errorf("exporter: create scratch dir: %w", err)
	}
	defer func() { _ = os.RemoveAll(scratchDir) }()

	type sliceWorkState struct {
		slice          ClaimSlice
		sliceDirName   string
		sliceDirPath   string
		resolvedPaths  []ResolvedPathItem
		repActions     []ExportReceiptRepAction
		verifiedLocals []string
	}

	type repPlan struct {
		rep         ClaimRepresentative
		serial      string
		entry       string
		wantSHA     string
		archivePath string
		extractDir  string
	}
	type slicePlan struct {
		slice        ClaimSlice
		platform     string
		sliceDirName string
		sliceDirPath string
		reps         []*repPlan
	}
	type publishedEntry struct {
		vendorEntry string
		destDir     string
	}

	seenSliceDirs := make(map[string]struct{}, len(claim.Slices))
	slicePlans := make([]*slicePlan, 0, len(claim.Slices))
	var totalArchiveBytes int64

	// Phase 1 validation: validate every slice/representative and bound aggregate scratch peak.
	for sIdx, sl := range claim.Slices {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		platform := strings.ToLower(strings.TrimSpace(sl.Platform))
		if platform != "mtk" && platform != "unisoc" {
			return nil, fmt.Errorf("exporter: unsupported slice platform %q", sl.Platform)
		}
		buildSlug, err := ValidateSafeSegment(sl.BuildSlug, "build_slug")
		if err != nil {
			return nil, err
		}
		sliceDirName, err := ValidateSafeSegment(sl.SliceDirName, "slice_dir_name")
		if err != nil {
			return nil, err
		}
		expectedSliceDir := fmt.Sprintf("%s_%s", platform, buildSlug)
		if sliceDirName != expectedSliceDir {
			return nil, fmt.Errorf("exporter: slice_dir_name %q does not match expected %q", sliceDirName, expectedSliceDir)
		}
		if _, dup := seenSliceDirs[sliceDirName]; dup {
			return nil, fmt.Errorf("exporter: duplicate slice_dir_name %q", sliceDirName)
		}
		seenSliceDirs[sliceDirName] = struct{}{}

		sp := &slicePlan{
			slice:        sl,
			platform:     platform,
			sliceDirName: sliceDirName,
			sliceDirPath: filepath.Join(workRoot, sliceDirName),
			reps:         make([]*repPlan, 0, len(sl.Representatives)),
		}
		for rIdx, rep := range sl.Representatives {
			serial, err := ValidateSafeSegment(rep.Serial, "representative.serial")
			if err != nil {
				return nil, err
			}
			entry, err := ValidateSafeSegment(rep.Entry, "representative.entry")
			if err != nil {
				return nil, err
			}
			wantSHA, err := ValidateSHA256Hex(rep.SHA256)
			if err != nil {
				return nil, err
			}
			if rep.SizeBytes <= 0 {
				return nil, fmt.Errorf(
					"slice=%s occ=%s: %w: expectedSize must be positive (%d)",
					sl.SliceKey, rep.OccurrenceKey, ErrDigestMismatch, rep.SizeBytes,
				)
			}
			if rep.SizeBytes > r.limits.MaxArchiveBytes {
				return nil, fmt.Errorf(
					"slice=%s occ=%s: %w: archive size %d exceeds cap %d",
					sl.SliceKey, rep.OccurrenceKey, ErrArchiveLimitExceeded, rep.SizeBytes, r.limits.MaxArchiveBytes,
				)
			}
			// All slices' archives are staged in scratchDir before any aee_extract (presign TTL fix),
			// so bound the aggregate compressed footprint by the existing scratch/extract limit budget.
			if rep.SizeBytes > r.limits.MaxExtractedBytes ||
				totalArchiveBytes > r.limits.MaxExtractedBytes-rep.SizeBytes {
				return nil, fmt.Errorf(
					"slice=%s occ=%s: %w: aggregate scratch archive bytes %d + %d exceed cap %d",
					sl.SliceKey, rep.OccurrenceKey, ErrArchiveLimitExceeded,
					totalArchiveBytes, rep.SizeBytes, r.limits.MaxExtractedBytes,
				)
			}
			totalArchiveBytes += rep.SizeBytes
			sp.reps = append(sp.reps, &repPlan{
				rep:         rep,
				serial:      serial,
				entry:       entry,
				wantSHA:     wantSHA,
				archivePath: filepath.Join(scratchDir, fmt.Sprintf("s%d_r%d.tar.zst", sIdx, rIdx)),
				extractDir:  filepath.Join(scratchDir, fmt.Sprintf("s%d_r%d_extract", sIdx, rIdx)),
			})
		}
		slicePlans = append(slicePlans, sp)
	}

	// Phase 2 pre-download: download & SHA-256 verify ALL slices' archives BEFORE any
	// long-running aee_extract, so later slices never hit an expired 900s presigned GET URL.
	for _, sp := range slicePlans {
		for _, rp := range sp.reps {
			if err := ctx.Err(); err != nil {
				return nil, err
			}
			if err := DownloadAndVerifyArchive(
				ctx, r.s3HTTP, rp.rep.PresignedGetURL, rp.archivePath, rp.wantSHA, rp.rep.SizeBytes, r.limits.MaxArchiveBytes,
			); err != nil {
				return nil, fmt.Errorf("slice=%s occ=%s: %w", sp.slice.SliceKey, rp.rep.OccurrenceKey, err)
			}
		}
	}

	states := make([]*sliceWorkState, 0, len(claim.Slices))
	renderSliceReqs := make([]RenderFinalXlsSliceRequest, 0, len(claim.Slices))

	// Phase 3 serial extraction / publish / DEC extraction / local path verification.
	for _, sp := range slicePlans {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		sl := sp.slice
		platform := sp.platform
		sliceDirName := sp.sliceDirName
		sliceDirPath := sp.sliceDirPath
		if err := AssertNoSymlinkInAncestors(sliceDirPath); err != nil {
			return nil, err
		}
		if err := os.MkdirAll(sliceDirPath, 0o755); err != nil {
			return nil, fmt.Errorf("exporter: mkdir slice dir %s: %w", sliceDirPath, err)
		}
		resolvedSliceDir, err := filepath.EvalSymlinks(sliceDirPath)
		if err != nil {
			return nil, fmt.Errorf("exporter: resolve slice dir: %w", err)
		}
		if !isSubpath(resolvedExportRoot, resolvedSliceDir) {
			return nil, fmt.Errorf("%w: slice dir %s escapes export root", ErrSymlinkRejected, sliceDirPath)
		}

		st := &sliceWorkState{
			slice:         sl,
			sliceDirName:  sliceDirName,
			sliceDirPath:  sliceDirPath,
			resolvedPaths: make([]ResolvedPathItem, 0, len(sl.Representatives)),
			repActions:    make([]ExportReceiptRepAction, 0, len(sl.Representatives)),
		}
		seenEntries := make(map[string]publishedEntry, len(sp.reps))

		for _, rp := range sp.reps {
			if err := ctx.Err(); err != nil {
				return nil, err
			}
			if _, err := ExtractTarZstdSafe(ctx, rp.archivePath, rp.extractDir, r.limits); err != nil {
				return nil, fmt.Errorf("slice=%s occ=%s: %w", sl.SliceKey, rp.rep.OccurrenceKey, err)
			}
			// Remove archive immediately after extraction to minimize scratch disk footprint.
			_ = os.Remove(rp.archivePath)

			key := rp.serial + "\x00" + rp.entry
			var vendorEntry, destEntryDir, action string
			if prev, seen := seenEntries[key]; seen {
				act, perr := PublishRepresentativeDirSafe(rp.extractDir, prev.destDir)
				switch {
				case perr == nil:
					// Identical non-.DEC inventory: reuse the first published directory.
					vendorEntry, destEntryDir, action = prev.vendorEntry, prev.destDir, act
				case errors.Is(perr, ErrOverwriteRejected):
					// Same (serial, entry) within this slice but divergent content: disambiguate with
					// the deterministic whitelist-safe suffix <entry>__<archive sha256[:8]>.
					suffixed, serr := suffixedRepresentativeEntry(rp.entry, rp.wantSHA)
					if serr != nil {
						return nil, fmt.Errorf("slice=%s occ=%s: %w", sl.SliceKey, rp.rep.OccurrenceKey, serr)
					}
					vendorEntry = suffixed
					destEntryDir = representativeDestDir(sliceDirPath, platform, rp.serial, suffixed)
					act2, perr2 := PublishRepresentativeDirSafe(rp.extractDir, destEntryDir)
					if perr2 != nil {
						return nil, fmt.Errorf("slice=%s occ=%s: %w", sl.SliceKey, rp.rep.OccurrenceKey, perr2)
					}
					action = act2
				default:
					return nil, fmt.Errorf("slice=%s occ=%s: %w", sl.SliceKey, rp.rep.OccurrenceKey, perr)
				}
			} else {
				vendorEntry = rp.entry
				destEntryDir = representativeDestDir(sliceDirPath, platform, rp.serial, rp.entry)
				act, perr := PublishRepresentativeDirSafe(rp.extractDir, destEntryDir)
				if perr != nil {
					return nil, fmt.Errorf("slice=%s occ=%s: %w", sl.SliceKey, rp.rep.OccurrenceKey, perr)
				}
				action = act
				seenEntries[key] = publishedEntry{vendorEntry: vendorEntry, destDir: destEntryDir}
			}
			_ = os.RemoveAll(rp.extractDir)

			var vendorPath string
			decExtracted := false
			if platform == "unisoc" {
				// UNISOC Yloginfo layout has no .dbg/.DEC — NEVER invoke aee_extract.
				if err := verifyLocalUNISOCDir(destEntryDir, resolvedWorkRoot); err != nil {
					return nil, fmt.Errorf("slice=%s occ=%s: %w", sl.SliceKey, rp.rep.OccurrenceKey, err)
				}
				vendorPath = fmt.Sprintf("%s/%s/%s/%s/%s/", vendorPrefix, targetFolder, sliceDirName, rp.serial, vendorEntry)
				mappedLocal, err := mapVendorPathToLocal(strings.TrimRight(vendorPath, "/"), r.cfg.ExportRoot, vendorPrefix)
				if err != nil {
					return nil, err
				}
				checkLocal, err := mapFinalToWorkPath(mappedLocal, targetDir, workRoot)
				if err != nil {
					return nil, err
				}
				if err := verifyLocalUNISOCDir(checkLocal, resolvedWorkRoot); err != nil {
					return nil, err
				}
				st.verifiedLocals = append(st.verifiedLocals, mappedLocal)
			} else {
				decName, _, didExtract, err := EnsureMTKDecExtracted(
					ctx, destEntryDir, r.cfg.AEEExtractTool, r.cfg.DecLockDir, r.cfg.DecExtractHook,
				)
				if err != nil {
					return nil, fmt.Errorf("slice=%s occ=%s: %w", sl.SliceKey, rp.rep.OccurrenceKey, err)
				}
				decExtracted = didExtract
				vendorPath = fmt.Sprintf(
					"%s/%s/%s/%s/aee_exp/%s/%s/__exp_main.txt",
					vendorPrefix, targetFolder, sliceDirName, rp.serial, vendorEntry, decName,
				)
				mappedLocal, err := mapVendorPathToLocal(vendorPath, r.cfg.ExportRoot, vendorPrefix)
				if err != nil {
					return nil, err
				}
				checkLocal, err := mapFinalToWorkPath(mappedLocal, targetDir, workRoot)
				if err != nil {
					return nil, err
				}
				if err := verifyLocalRegularFile(checkLocal, resolvedWorkRoot); err != nil {
					return nil, fmt.Errorf("slice=%s occ=%s: %w", sl.SliceKey, rp.rep.OccurrenceKey, err)
				}
				st.verifiedLocals = append(st.verifiedLocals, mappedLocal)
			}

			st.resolvedPaths = append(st.resolvedPaths, ResolvedPathItem{
				OccurrenceKey: rp.rep.OccurrenceKey,
				VendorPath:    vendorPath,
			})
			st.repActions = append(st.repActions, ExportReceiptRepAction{
				OccurrenceKey: rp.rep.OccurrenceKey,
				Serial:        rp.serial,
				Entry:         rp.entry,
				Action:        action,
				VendorPath:    vendorPath,
				ArchiveSHA256: rp.wantSHA,
				DecExtracted:  decExtracted,
			})
		}

		states = append(states, st)
		renderSliceReqs = append(renderSliceReqs, RenderFinalXlsSliceRequest{
			SliceKey:      sl.SliceKey,
			ResolvedPaths: st.resolvedPaths,
		})
	}

	// Fetch authoritative 15-column xlwt final .xls payloads from CP after all local paths passed verification.
	rendered, err := r.cp.RenderFinalXls(ctx, claim.ExportID, RenderFinalXlsRequest{
		Attempt:        claim.Attempt,
		ExporterHostID: r.cfg.HostID,
		Slices:         renderSliceReqs,
	})
	if err != nil {
		return nil, err
	}
	if strings.ToLower(strings.TrimSpace(rendered.ManifestSHA256)) != strings.ToLower(strings.TrimSpace(claim.ManifestSHA256)) {
		return nil, fmt.Errorf("%w: rendered manifest_sha256 mismatch", ErrDigestMismatch)
	}

	// Verify EVERY rendered slice bytes + SHA-256 BEFORE publishing ANY final .xls to disk.
	type verifiedFinalXls struct {
		slice    RenderedFinalXlsSlice
		rawBytes []byte
		shaHex   string
	}
	renderedByKey := make(map[string]verifiedFinalXls, len(rendered.Slices))
	for _, rsl := range rendered.Slices {
		if rsl.Filename == "" || strings.Contains(rsl.Filename, "/") || strings.Contains(rsl.Filename, `\`) ||
			strings.Contains(rsl.Filename, "..") || !strings.HasSuffix(rsl.Filename, ".xls") {
			return nil, fmt.Errorf("exporter: unsafe rendered xls filename %q", rsl.Filename)
		}
		wantSHA, err := ValidateSHA256Hex(rsl.SHA256)
		if err != nil {
			return nil, err
		}
		raw, err := base64.StdEncoding.DecodeString(rsl.ContentB64)
		if err != nil {
			return nil, fmt.Errorf("exporter: decode final xls base64 for %s: %w", rsl.SliceKey, err)
		}
		if int64(len(raw)) != rsl.SizeBytes {
			return nil, fmt.Errorf("%w: final xls size mismatch for %s (%d != %d)", ErrDigestMismatch, rsl.SliceKey, len(raw), rsl.SizeBytes)
		}
		sum := sha256.Sum256(raw)
		actualSHA := hex.EncodeToString(sum[:])
		if actualSHA != wantSHA {
			return nil, fmt.Errorf("%w: final xls sha256 mismatch for %s", ErrDigestMismatch, rsl.SliceKey)
		}
		renderedByKey[rsl.SliceKey] = verifiedFinalXls{slice: rsl, rawBytes: raw, shaHex: actualSHA}
	}
	if len(renderedByKey) != len(states) {
		return nil, fmt.Errorf("exporter: rendered slice count %d != claimed slice count %d", len(renderedByKey), len(states))
	}

	// Atomically back up any existing Result_*.xls and publish final .xls per isolated slice dir.
	tsCompact := strings.TrimSpace(rendered.TSCompact)
	if tsCompact == "" {
		tsCompact = r.clock().UTC().Format("20060102_150405")
	}
	exportedAt := r.clock().UTC().Format(time.RFC3339)

	receiptSlices := make([]ExportReceiptSlice, 0, len(states))
	for _, st := range states {
		vxls, ok := renderedByKey[st.slice.SliceKey]
		if !ok {
			return nil, fmt.Errorf("exporter: missing rendered xls for slice %q", st.slice.SliceKey)
		}
		platform := strings.ToLower(strings.TrimSpace(st.slice.Platform))
		xlsPrefix := "Result_None_None_MonkeyAEE_SH_"
		if platform == "unisoc" {
			xlsPrefix = "Result_None_None_MonkeyAEE_SPRD_"
		}
		backups, err := backupExistingFinalXls(st.sliceDirPath, xlsPrefix, tsCompact)
		if err != nil {
			return nil, err
		}

		finalPath := filepath.Join(st.sliceDirPath, vxls.slice.Filename)
		writtenSHA, err := AtomicWriteFile(finalPath, vxls.rawBytes, 0o644)
		if err != nil {
			return nil, fmt.Errorf("exporter: write final xls %s: %w", finalPath, err)
		}
		if writtenSHA != vxls.shaHex {
			return nil, fmt.Errorf("%w: written final xls digest mismatch", ErrDigestMismatch)
		}

		rs := ExportReceiptSlice{
			SliceKey:          st.slice.SliceKey,
			Platform:          platform,
			BuildVersion:      st.slice.BuildVersion,
			BuildSlug:         st.slice.BuildSlug,
			SliceDirName:      st.sliceDirName,
			FinalXlsFilename:  vxls.slice.Filename,
			FinalXlsSHA256:    writtenSHA,
			FinalXlsSizeBytes: int64(len(vxls.rawBytes)),
			VerifiedPathCount: len(st.verifiedLocals),
			Backups:           backups,
			Representatives:   st.repActions,
		}
		receiptSlices = append(receiptSlices, rs)
	}

	receipt := &ExportReceipt{
		Schema:           ExportReceiptSchema,
		SchemaVersion:    ExportReceiptSchemaVersion,
		Status:           "EXPORTED",
		ExportID:         claim.ExportID,
		PackageID:        claim.PackageID,
		RootPlanRunID:    claim.RootPlanRunID,
		ManifestSHA256:   claim.ManifestSHA256,
		TargetFolderName: targetFolder,
		MergeStrategy:    mergeStrategy,
		VendorPathPrefix: vendorPrefix,
		ExporterHostID:   r.cfg.HostID,
		Attempt:          claim.Attempt,
		ExportedAt:       exportedAt,
		Slices:           receiptSlices,
	}

	receiptBytes, err := json.MarshalIndent(receipt, "", "  ")
	if err != nil {
		return nil, fmt.Errorf("exporter: marshal receipt: %w", err)
	}
	receiptBytes = append(receiptBytes, '\n')

	// Persist immutable export receipt inside every isolated slice dir + unique top-level receipt.
	for _, st := range states {
		if _, err := AtomicWriteFile(filepath.Join(st.sliceDirPath, "export_receipt.json"), receiptBytes, 0o644); err != nil {
			return nil, fmt.Errorf("exporter: write slice receipt: %w", err)
		}
	}
	topReceiptName := fmt.Sprintf("export_receipt_%s.json", claim.ExportID)
	if _, err := AtomicWriteFile(filepath.Join(workRoot, topReceiptName), receiptBytes, 0o644); err != nil {
		return nil, fmt.Errorf("exporter: write target receipt: %w", err)
	}

	if workRoot != targetDir {
		if err := os.Chmod(stagingDir, 0o755); err != nil {
			return nil, fmt.Errorf("exporter: chmod staging dir: %w", err)
		}
		_ = fsyncDir(stagingDir)
		promoteFn := r.promoteDirFn
		if promoteFn == nil {
			promoteFn = promoteDirNoReplace
		}
		if err := promoteFn(stagingDir, targetDir); err != nil {
			return nil, err
		}
		cleanupStaging = false
		_ = fsyncDir(r.cfg.ExportRoot)

		// Post-promotion integrity check on final targetDir and every mapped local path.
		if err := AssertNoSymlinkInAncestors(targetDir); err != nil {
			return nil, err
		}
		fiTarget, err := os.Lstat(targetDir)
		if err != nil {
			return nil, fmt.Errorf("exporter: lstat promoted target %s: %w", targetDir, err)
		}
		if fiTarget.Mode()&os.ModeSymlink != 0 || !fiTarget.IsDir() {
			return nil, fmt.Errorf("%w: promoted target %s must be a plain directory", ErrSymlinkRejected, targetDir)
		}
		resolvedTarget, err := filepath.EvalSymlinks(targetDir)
		if err != nil {
			return nil, fmt.Errorf("exporter: resolve promoted target %s: %w", targetDir, err)
		}
		if !isSubpath(resolvedExportRoot, resolvedTarget) {
			return nil, fmt.Errorf("%w: promoted target %s escapes export root", ErrSymlinkRejected, targetDir)
		}
		if err := verifyLocalRegularFile(filepath.Join(targetDir, topReceiptName), resolvedTarget); err != nil {
			return nil, err
		}
		for i, st := range states {
			rs := receiptSlices[i]
			finalSliceDir := filepath.Join(targetDir, st.sliceDirName)
			if err := verifyLocalRegularFile(filepath.Join(finalSliceDir, rs.FinalXlsFilename), resolvedTarget); err != nil {
				return nil, err
			}
			if err := verifyLocalRegularFile(filepath.Join(finalSliceDir, "export_receipt.json"), resolvedTarget); err != nil {
				return nil, err
			}
			for _, loc := range st.verifiedLocals {
				if rs.Platform == "unisoc" {
					if err := verifyLocalUNISOCDir(loc, resolvedTarget); err != nil {
						return nil, err
					}
				} else {
					if err := verifyLocalRegularFile(loc, resolvedTarget); err != nil {
						return nil, err
					}
				}
			}
		}
	}
	return receipt, nil
}

// tryResumeCompletedCreateNew verifies whether targetDir already holds a complete,
// cryptographically intact publication written by an earlier attempt of THIS exact
// export_id (e.g. CompleteExport(SUCCEEDED) returned 503 after disk publish finished).
// Any mismatch, missing artifact, or foreign/human-created folder returns (nil, false)
// so create_new fails closed with ErrTargetConflict.
func (r *Runner) tryResumeCompletedCreateNew(
	claim *ClaimResponse,
	targetDir string,
	targetFolder string,
	vendorPrefix string,
	resolvedExportRoot string,
) (*ExportReceipt, bool) {
	receiptPath := filepath.Join(targetDir, fmt.Sprintf("export_receipt_%s.json", claim.ExportID))
	raw, err := readRegularFileNoFollow(receiptPath, 16*1024*1024)
	if err != nil {
		return nil, false
	}
	var existing ExportReceipt
	if err := json.Unmarshal(raw, &existing); err != nil {
		return nil, false
	}
	if existing.Schema != ExportReceiptSchema ||
		existing.Status != "EXPORTED" ||
		existing.ExportID != claim.ExportID ||
		existing.PackageID != claim.PackageID ||
		existing.RootPlanRunID != claim.RootPlanRunID ||
		!strings.EqualFold(strings.TrimSpace(existing.ManifestSHA256), strings.TrimSpace(claim.ManifestSHA256)) ||
		existing.TargetFolderName != targetFolder ||
		existing.MergeStrategy != "create_new" ||
		existing.VendorPathPrefix != vendorPrefix ||
		len(existing.Slices) != len(claim.Slices) {
		return nil, false
	}

	claimedByKey := make(map[string]ClaimSlice, len(claim.Slices))
	for _, cs := range claim.Slices {
		claimedByKey[cs.SliceKey] = cs
	}

	seenSlices := make(map[string]struct{}, len(existing.Slices))
	sliceDirs := make([]string, 0, len(existing.Slices))
	for _, es := range existing.Slices {
		cs, ok := claimedByKey[es.SliceKey]
		if !ok {
			return nil, false
		}
		if _, dup := seenSlices[es.SliceKey]; dup {
			return nil, false
		}
		seenSlices[es.SliceKey] = struct{}{}

		platform := strings.ToLower(strings.TrimSpace(cs.Platform))
		if platform != "mtk" && platform != "unisoc" {
			return nil, false
		}
		if _, err := ValidateSafeSegment(es.SliceDirName, "slice_dir_name"); err != nil {
			return nil, false
		}
		if strings.ToLower(strings.TrimSpace(es.Platform)) != platform ||
			es.SliceDirName != cs.SliceDirName ||
			es.VerifiedPathCount != len(cs.Representatives) ||
			len(es.Representatives) != len(cs.Representatives) {
			return nil, false
		}
		if es.FinalXlsFilename == "" ||
			strings.Contains(es.FinalXlsFilename, "/") ||
			strings.Contains(es.FinalXlsFilename, `\`) ||
			strings.Contains(es.FinalXlsFilename, "..") ||
			!strings.HasSuffix(es.FinalXlsFilename, ".xls") {
			return nil, false
		}
		wantXlsSHA, err := ValidateSHA256Hex(es.FinalXlsSHA256)
		if err != nil {
			return nil, false
		}

		sliceDirPath := filepath.Join(targetDir, es.SliceDirName)
		if err := AssertNoSymlinkInAncestors(sliceDirPath); err != nil {
			return nil, false
		}
		resolvedSliceDir, err := filepath.EvalSymlinks(sliceDirPath)
		if err != nil || !isSubpath(resolvedExportRoot, resolvedSliceDir) {
			return nil, false
		}
		finalXlsPath := filepath.Join(sliceDirPath, es.FinalXlsFilename)
		if err := verifyLocalRegularFile(finalXlsPath, resolvedExportRoot); err != nil {
			return nil, false
		}
		sz, actualSHA, err := sha256RegularFileNoFollow(finalXlsPath)
		if err != nil || sz != es.FinalXlsSizeBytes || actualSHA != wantXlsSHA {
			return nil, false
		}
		if err := verifyLocalRegularFile(filepath.Join(sliceDirPath, "export_receipt.json"), resolvedExportRoot); err != nil {
			return nil, false
		}

		expectedOccs := make(map[string]struct{}, len(cs.Representatives))
		for _, rep := range cs.Representatives {
			expectedOccs[rep.OccurrenceKey] = struct{}{}
		}
		seenOccs := make(map[string]struct{}, len(es.Representatives))
		for _, rep := range es.Representatives {
			if _, ok := expectedOccs[rep.OccurrenceKey]; !ok {
				return nil, false
			}
			if _, dup := seenOccs[rep.OccurrenceKey]; dup {
				return nil, false
			}
			seenOccs[rep.OccurrenceKey] = struct{}{}

			if platform == "unisoc" {
				mappedLocal, err := mapVendorPathToLocal(strings.TrimRight(rep.VendorPath, "/"), r.cfg.ExportRoot, vendorPrefix)
				if err != nil {
					return nil, false
				}
				if err := verifyLocalUNISOCDir(mappedLocal, resolvedExportRoot); err != nil {
					return nil, false
				}
			} else {
				mappedLocal, err := mapVendorPathToLocal(rep.VendorPath, r.cfg.ExportRoot, vendorPrefix)
				if err != nil {
					return nil, false
				}
				if err := verifyLocalRegularFile(mappedLocal, resolvedExportRoot); err != nil {
					return nil, false
				}
			}
		}
		if len(seenOccs) != len(expectedOccs) {
			return nil, false
		}
		sliceDirs = append(sliceDirs, sliceDirPath)
	}

	existing.Attempt = claim.Attempt
	existing.ExporterHostID = r.cfg.HostID
	updatedBytes, err := json.MarshalIndent(&existing, "", "  ")
	if err == nil {
		updatedBytes = append(updatedBytes, '\n')
		for _, dir := range sliceDirs {
			_, _ = AtomicWriteFile(filepath.Join(dir, "export_receipt.json"), updatedBytes, 0o644)
		}
		_, _ = AtomicWriteFile(receiptPath, updatedBytes, 0o644)
	}
	return &existing, true
}

func backupExistingFinalXls(sliceDir, xlsPrefix, tsCompact string) ([]ExportReceiptBackup, error) {
	entries, err := os.ReadDir(sliceDir)
	if err != nil {
		return nil, err
	}
	var names []string
	for _, ent := range entries {
		name := ent.Name()
		if !strings.HasPrefix(name, xlsPrefix) || !strings.HasSuffix(name, ".xls") {
			continue
		}
		if strings.Contains(name, ".bak-") {
			continue
		}
		names = append(names, name)
	}
	sort.Strings(names)
	backups := make([]ExportReceiptBackup, 0, len(names))
	for _, name := range names {
		oldPath := filepath.Join(sliceDir, name)
		fi, err := os.Lstat(oldPath)
		if err != nil {
			return nil, err
		}
		if fi.Mode()&os.ModeSymlink != 0 || !fi.Mode().IsRegular() {
			continue
		}
		raw, err := os.ReadFile(oldPath)
		if err != nil {
			return nil, err
		}
		origSum := sha256.Sum256(raw)
		origHex := hex.EncodeToString(origSum[:])
		bakName := fmt.Sprintf("%s.bak-%s", name, tsCompact)
		bakPath := filepath.Join(sliceDir, bakName)
		if _, err := AtomicWriteFile(bakPath, raw, 0o644); err != nil {
			return nil, fmt.Errorf("exporter: write backup %s: %w", bakName, err)
		}
		_, verifyHex, err := sha256RegularFileNoFollow(bakPath)
		if err != nil || verifyHex != origHex {
			return nil, fmt.Errorf("%w: backup checksum mismatch for %s", ErrDigestMismatch, name)
		}
		backups = append(backups, ExportReceiptBackup{
			Original: name,
			Backup:   bakName,
			SHA256:   origHex,
		})
	}
	return backups, nil
}

func mapVendorPathToLocal(vendorPath, exportRoot, vendorPrefix string) (string, error) {
	if !strings.HasPrefix(vendorPath, vendorPrefix+"/") {
		return "", fmt.Errorf("%w: vendor path %q outside prefix %q", ErrPathUnreachable, vendorPath, vendorPrefix)
	}
	rel := strings.TrimLeft(strings.TrimPrefix(vendorPath, vendorPrefix), "/")
	if rel == "" {
		return "", fmt.Errorf("%w: empty relative vendor path", ErrPathUnreachable)
	}
	for _, seg := range strings.Split(rel, "/") {
		if seg == ".." || seg == "" {
			return "", fmt.Errorf("%w: invalid relative vendor path %q", ErrPathUnreachable, rel)
		}
	}
	return filepath.Join(exportRoot, filepath.FromSlash(rel)), nil
}

func mapFinalToWorkPath(mappedLocal, targetDir, workRoot string) (string, error) {
	rel, err := filepath.Rel(targetDir, mappedLocal)
	if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return "", fmt.Errorf("%w: mapped path %q escapes target dir %q", ErrPathUnreachable, mappedLocal, targetDir)
	}
	if workRoot == targetDir {
		return mappedLocal, nil
	}
	return filepath.Join(workRoot, rel), nil
}

func promoteDirNoReplaceWith(srcDir, dstDir string, renameNoReplace func(src, dst string) error) error {
	err := renameNoReplace(srcDir, dstDir)
	if err == nil {
		return nil
	}
	if errors.Is(err, syscall.EEXIST) || errors.Is(err, syscall.ENOTEMPTY) {
		return fmt.Errorf("%w: target %s already exists", ErrTargetConflict, dstDir)
	}
	if errors.Is(err, syscall.ENOSYS) || errors.Is(err, syscall.EINVAL) {
		return promoteDirNoReplaceFallback(srcDir, dstDir)
	}
	return fmt.Errorf("exporter: renameat2 %s -> %s: %w", srcDir, dstDir, err)
}

func promoteDirNoReplaceFallback(srcDir, dstDir string) error {
	if _, err := os.Lstat(dstDir); err == nil {
		return fmt.Errorf("%w: target %s already exists", ErrTargetConflict, dstDir)
	} else if !errors.Is(err, os.ErrNotExist) {
		return fmt.Errorf("exporter: lstat target %s: %w", dstDir, err)
	}
	if err := os.Rename(srcDir, dstDir); err != nil {
		if errors.Is(err, syscall.EEXIST) || errors.Is(err, syscall.ENOTEMPTY) {
			return fmt.Errorf("%w: target %s already exists", ErrTargetConflict, dstDir)
		}
		return fmt.Errorf("exporter: promote staging dir %s -> %s: %w", srcDir, dstDir, err)
	}
	return nil
}

func verifyLocalRegularFile(p, resolvedExportRoot string) error {
	if err := AssertNoSymlinkInAncestors(p); err != nil {
		return err
	}
	fi, err := os.Lstat(p)
	if err != nil {
		return fmt.Errorf("%w: %v", ErrPathUnreachable, err)
	}
	if fi.Mode()&os.ModeSymlink != 0 {
		return fmt.Errorf("%w: %s", ErrSymlinkRejected, p)
	}
	if !fi.Mode().IsRegular() {
		return fmt.Errorf("%w: not a regular file: %s", ErrPathUnreachable, p)
	}
	resolved, err := filepath.EvalSymlinks(p)
	if err != nil {
		return fmt.Errorf("%w: %v", ErrPathUnreachable, err)
	}
	if !isSubpath(resolvedExportRoot, resolved) {
		return fmt.Errorf("%w: %s escapes export root", ErrSymlinkRejected, p)
	}
	return nil
}

func verifyLocalUNISOCDir(p, resolvedExportRoot string) error {
	if err := AssertNoSymlinkInAncestors(p); err != nil {
		return err
	}
	fi, err := os.Lstat(p)
	if err != nil {
		return fmt.Errorf("%w: %v", ErrPathUnreachable, err)
	}
	if fi.Mode()&os.ModeSymlink != 0 {
		return fmt.Errorf("%w: %s", ErrSymlinkRejected, p)
	}
	if !fi.IsDir() {
		return fmt.Errorf("%w: not a directory: %s", ErrPathUnreachable, p)
	}
	resolved, err := filepath.EvalSymlinks(p)
	if err != nil {
		return fmt.Errorf("%w: %v", ErrPathUnreachable, err)
	}
	if !isSubpath(resolvedExportRoot, resolved) {
		return fmt.Errorf("%w: %s escapes export root", ErrSymlinkRejected, p)
	}
	ents, err := os.ReadDir(p)
	if err != nil {
		return fmt.Errorf("%w: %v", ErrPathUnreachable, err)
	}
	if len(ents) == 0 {
		return fmt.Errorf("%w: UNISOC directory is empty: %s", ErrPathUnreachable, p)
	}
	return nil
}

func isSubpath(base, target string) bool {
	rel, err := filepath.Rel(base, target)
	if err != nil {
		return false
	}
	return rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))
}

// representativeDestDir maps a (platform, serial, entry) triple to the isolated slice
// destination directory. Both layouts must stay aligned with CP
// delivery_export_v2._validate_resolved_vendor_path.
func representativeDestDir(sliceDirPath, platform, serial, entryName string) string {
	if platform == "unisoc" {
		return filepath.Join(sliceDirPath, serial, entryName)
	}
	return filepath.Join(sliceDirPath, serial, "aee_exp", entryName)
}

// suffixedRepresentativeEntry returns the deterministic, whitelist-safe directory suffix
// "<entry>__<archive sha256[:8]>" used only when two issue groups inside one slice reuse
// the same (serial, entry) with divergent non-.DEC content (#4608 P1 #2 / #4624 U5).
// CP validates the exact same deterministic suffix against the representative's sha256.
func suffixedRepresentativeEntry(entry, archiveSHA256 string) (string, error) {
	sha := strings.ToLower(strings.TrimSpace(archiveSHA256))
	if len(sha) < 8 {
		return "", fmt.Errorf("exporter: archive sha256 too short for reuse suffix: %q", archiveSHA256)
	}
	return ValidateSafeSegment(entry+"__"+sha[:8], "representative.entry_suffixed")
}
