// Package pkgcache implements the ADR-0051 content-addressed script/tool package
// cache and V2 `sync_packages` pull handler (ADR-0074 D4, ADR-0075 D2, ADR-0076 D1).
//
// Alignment with Python `backend/agent/tool_cache.py` & `backend/services/artifact_store_v2.py`:
//   - Packages live at object key `tools/packages/<name>/<version>.tar.gz` under ObjectRole `tool`
//     (matching `_ROLE_REQUIRED_PREFIX[ObjectRole.TOOL] = "tools/"`).
//   - Downloaded tarballs are verified against `expected_sha256` before extraction.
//   - Extraction enforces #3169 two-pass archive rejection (no traversal, no hardlinks/devices,
//     no duplicate paths, no writes through symlink prefixes, plus bounded tar-bomb limits).
//   - Verified directories record `<package_sha256>\n` in `.stp-verified`; `ScanInstalled`
//     reads `.stp-verified` first so `HostCapabilitiesSnapshot.installed_packages` matches
//     control-plane `Script.package_sha256` byte-for-byte.
package pkgcache

import (
	"archive/tar"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"syscall"

	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/objstore"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

const (
	// VerifyMarkerFile mirrors backend/agent/tool_cache.py::_VERIFY_MARKER.
	VerifyMarkerFile = ".stp-verified"

	// DefaultObjectKeyPrefix aligns ADR-0051 packages with control-plane
	// backend/services/artifact_store_v2.py::_ROLE_REQUIRED_PREFIX[ObjectRole.TOOL] = "tools/".
	DefaultObjectKeyPrefix = "tools/packages"

	maxArchiveMembers    = 10000
	maxArchiveFileBytes  = 256 * 1024 * 1024 // 256 MiB per member
	maxArchiveTotalBytes = 512 * 1024 * 1024 // 512 MiB total uncompressed
	maxMarkerBytes       = 128
)

var (
	// ErrInvalidPackageRef indicates a malformed or traversal package name/version.
	ErrInvalidPackageRef = errors.New("pkgcache: invalid package name or version")

	// ErrUnsafeArchive indicates a tar.gz package violated #3169 extraction boundaries.
	ErrUnsafeArchive = errors.New("pkgcache: unsafe archive member")

	// ErrDownloaderNotConfigured indicates a cache miss occurred with no PackageDownloader.
	ErrDownloaderNotConfigured = errors.New("pkgcache: downloader not configured")

	safeRefRe = regexp.MustCompile(`^[A-Za-z0-9._+-]{1,128}$`)

	// allowedSystemInterpreterTargets restricts absolute symlinks inside ADR-0051
	// tool packages solely to canonical host Python interpreter paths required by
	// packaged venvs (e.g. venv/bin/python3 -> /usr/bin/python3), rejecting
	// arbitrary host filesystem targets (such as /etc or /tmp).
	allowedSystemInterpreterTargets = map[string]string{
		"/usr/bin/python":        "/usr/bin/python",
		"/usr/bin/python3":       "/usr/bin/python3",
		"/usr/bin/python3.10":    "/usr/bin/python3.10",
		"/usr/bin/python3.11":    "/usr/bin/python3.11",
		"/usr/bin/python3.12":    "/usr/bin/python3.12",
		"/usr/bin/python3.13":    "/usr/bin/python3.13",
		"/usr/bin/python3.14":    "/usr/bin/python3.14",
		"/usr/local/bin/python3": "/usr/local/bin/python3",
	}
)

// PackageDownloader is the narrow subset of *objstore.Client needed by Cache.
type PackageDownloader interface {
	DownloadFile(
		ctx context.Context,
		role objstore.ObjectRole,
		objectKey string,
		destPath string,
		expectedSHA256 string,
	) (objstore.TransferResult, error)
}

// SyncItemResult records the outcome of synchronizing one requested package.
type SyncItemResult struct {
	Name    string
	Version string
	SHA256  string
	Status  string // "cached" | "installed" | "failed"
	Error   error
}

// SyncSummary aggregates the outcome of a SyncPackages batch.
type SyncSummary struct {
	Results []SyncItemResult
	Changed bool
	Failed  int
}

// Cache manages content-addressed ADR-0051 script/tool packages under ScriptsRoot.
type Cache struct {
	scriptsRoot string
	downloader  PackageDownloader

	mu    sync.Mutex
	locks map[string]*sync.Mutex
}

// NewCache constructs a Cache rooted at scriptsRoot. downloader may be nil if
// only local scanning is needed, in which case SyncPackages returns an error on cache miss.
func NewCache(scriptsRoot string, downloader PackageDownloader) (*Cache, error) {
	root := strings.TrimSpace(scriptsRoot)
	if root == "" {
		return nil, errors.New("pkgcache: scriptsRoot must not be empty")
	}
	return &Cache{
		scriptsRoot: root,
		downloader:  downloader,
		locks:       make(map[string]*sync.Mutex),
	}, nil
}

// ValidatePackageRef checks name and version against strict ADR-0051 safe identifiers.
func ValidatePackageRef(name, version string) (string, string, error) {
	n := strings.TrimSpace(name)
	v := strings.TrimSpace(version)
	if !safeRefRe.MatchString(n) || n == "." || n == ".." || strings.HasPrefix(n, ".") {
		return "", "", fmt.Errorf("%w: name %q", ErrInvalidPackageRef, name)
	}
	if !safeRefRe.MatchString(v) || v == "." || v == ".." || strings.HasPrefix(v, ".") {
		return "", "", fmt.Errorf("%w: version %q", ErrInvalidPackageRef, version)
	}
	return n, v, nil
}

// ObjectKeyForPackage returns the canonical V2 RoleTool object key
// `tools/packages/<name>/<version>.tar.gz` matching backend/services/artifact_store_v2.py.
func ObjectKeyForPackage(name, version string) (string, error) {
	n, v, err := ValidatePackageRef(name, version)
	if err != nil {
		return "", err
	}
	key := fmt.Sprintf("%s/%s/%s.tar.gz", DefaultObjectKeyPrefix, n, v)
	return objstore.ValidateObjectKey(key)
}

func (c *Cache) lockFor(name, version string) *sync.Mutex {
	k := name + "@" + version
	c.mu.Lock()
	defer c.mu.Unlock()
	m, ok := c.locks[k]
	if !ok {
		m = &sync.Mutex{}
		c.locks[k] = m
	}
	return m
}

// EnsurePackage verifies whether `<scriptsRoot>/<name>/<version>/.stp-verified`
// already matches expectedSHA256; on cache miss it downloads `packages/<name>/<version>.tar.gz`
// via objstore, verifies SHA-256, extracts safely (#3169), writes `.stp-verified`,
// and atomically swaps the package directory into place.
func (c *Cache) EnsurePackage(ctx context.Context, name, version, expectedSHA256 string) (string, bool, error) {
	n, v, err := ValidatePackageRef(name, version)
	if err != nil {
		return "", false, err
	}
	wantSHA, err := objstore.ValidateSHA256(expectedSHA256)
	if err != nil {
		return "", false, fmt.Errorf("pkgcache: %s@%s: %w", n, v, err)
	}

	pkgLock := c.lockFor(n, v)
	pkgLock.Lock()
	defer pkgLock.Unlock()

	pkgDir := filepath.Join(c.scriptsRoot, n, v)
	if gotSHA, ok := readVerifyMarker(pkgDir); ok && gotSHA == wantSHA {
		return pkgDir, false, nil
	}

	if c.downloader == nil {
		return "", false, fmt.Errorf("%w for missing package %s@%s", ErrDownloaderNotConfigured, n, v)
	}
	objectKey, err := ObjectKeyForPackage(n, v)
	if err != nil {
		return "", false, err
	}

	parentDir := filepath.Join(c.scriptsRoot, n)
	if err := os.MkdirAll(parentDir, 0o755); err != nil {
		return "", false, fmt.Errorf("pkgcache: mkdir %q: %w", parentDir, err)
	}

	tmpTarFile, err := os.CreateTemp(parentDir, "."+v+".tar-*.tmp")
	if err != nil {
		return "", false, fmt.Errorf("pkgcache: create temp tarball: %w", err)
	}
	tmpTarPath := tmpTarFile.Name()
	_ = tmpTarFile.Close()
	defer os.Remove(tmpTarPath)

	if _, err := c.downloader.DownloadFile(ctx, objstore.RoleTool, objectKey, tmpTarPath, wantSHA); err != nil {
		return "", false, fmt.Errorf("pkgcache: download %s@%s: %w", n, v, err)
	}
	// Defense-in-depth: independently verify tarball digest before touching archive/tar,
	// even if a custom PackageDownloader implementation omitted checksum validation.
	if err := verifyFileSHA256(tmpTarPath, wantSHA); err != nil {
		return "", false, fmt.Errorf("pkgcache: verify %s@%s: %w", n, v, err)
	}

	tmpExtractDir, err := os.MkdirTemp(parentDir, "."+v+".tmp-*")
	if err != nil {
		return "", false, fmt.Errorf("pkgcache: create staging dir: %w", err)
	}
	cleanupExtract := true
	defer func() {
		if cleanupExtract {
			_ = os.RemoveAll(tmpExtractDir)
		}
	}()

	if err := ExtractTarGzSafe(tmpTarPath, tmpExtractDir); err != nil {
		return "", false, fmt.Errorf("pkgcache: extract %s@%s: %w", n, v, err)
	}
	if err := writeVerifyMarker(tmpExtractDir, wantSHA); err != nil {
		return "", false, fmt.Errorf("pkgcache: write verify marker %s@%s: %w", n, v, err)
	}

	if err := atomicSwapDir(parentDir, tmpExtractDir, pkgDir, v); err != nil {
		return "", false, fmt.Errorf("pkgcache: promote %s@%s: %w", n, v, err)
	}
	cleanupExtract = false
	return pkgDir, true, nil
}

// SyncPackages pulls all requested items from a V2 `sync_packages` command.
func (c *Cache) SyncPackages(ctx context.Context, items []natsclient.SyncPackagesItem) SyncSummary {
	summary := SyncSummary{
		Results: make([]SyncItemResult, 0, len(items)),
	}
	for _, item := range items {
		if ctx.Err() != nil {
			summary.Results = append(summary.Results, SyncItemResult{
				Name:    item.Name,
				Version: item.Version,
				SHA256:  item.ExpectedSHA256,
				Status:  "failed",
				Error:   ctx.Err(),
			})
			summary.Failed++
			continue
		}
		_, installed, err := c.EnsurePackage(ctx, item.Name, item.Version, item.ExpectedSHA256)
		if err != nil {
			summary.Results = append(summary.Results, SyncItemResult{
				Name:    item.Name,
				Version: item.Version,
				SHA256:  item.ExpectedSHA256,
				Status:  "failed",
				Error:   err,
			})
			summary.Failed++
			continue
		}
		status := "cached"
		if installed {
			status = "installed"
			summary.Changed = true
		}
		normSHA, _ := objstore.ValidateSHA256(item.ExpectedSHA256)
		summary.Results = append(summary.Results, SyncItemResult{
			Name:    item.Name,
			Version: item.Version,
			SHA256:  normSHA,
			Status:  status,
		})
	}
	return summary
}

// ScanInstalled discovers installed versioned script/tool packages under
// `<scriptsRoot>/<name>/<version>/`. When `.stp-verified` is present and valid,
// its exact ADR-0051 `package_sha256` is reported (byte-for-byte parity with
// `backend/services/admission_v2.py`); otherwise falls back to deterministic
// directory hashing for local dev trees.
func ScanInstalled(scriptsRoot string) []*agentv2.PackageDigest {
	root := strings.TrimSpace(scriptsRoot)
	if root == "" {
		return nil
	}
	scriptDirs, err := os.ReadDir(root)
	if err != nil {
		return nil
	}
	var out []*agentv2.PackageDigest
	for _, sd := range scriptDirs {
		if !sd.IsDir() || strings.HasPrefix(sd.Name(), ".") {
			continue
		}
		verDirs, err := os.ReadDir(filepath.Join(root, sd.Name()))
		if err != nil {
			continue
		}
		for _, vd := range verDirs {
			if !vd.IsDir() || strings.HasPrefix(vd.Name(), ".") {
				continue
			}
			pkgDir := filepath.Join(root, sd.Name(), vd.Name())
			digest, ok := readVerifyMarker(pkgDir)
			if !ok {
				var hashErr error
				digest, hashErr = hashDirectoryDeterministic(pkgDir)
				if hashErr != nil {
					continue
				}
			}
			out = append(out, &agentv2.PackageDigest{
				Name:    sd.Name(),
				Version: vd.Name(),
				Kind:    "script",
				Sha256:  digest,
			})
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Name != out[j].Name {
			return out[i].Name < out[j].Name
		}
		return out[i].Version < out[j].Version
	})
	return out
}

// ExtractTarGzSafe extracts a verified `.tar.gz` archive into destDir after
// running two-pass #3169 security validation over every archive member and
// confining all filesystem mutations beneath destDir via os.OpenRoot.
func ExtractTarGzSafe(tarGzPath, destDir string) error {
	if err := validateTarGzArchive(tarGzPath); err != nil {
		return err
	}

	destAbs, err := filepath.Abs(destDir)
	if err != nil {
		return fmt.Errorf("pkgcache: resolve destDir: %w", err)
	}
	destAbs = filepath.Clean(destAbs)
	destPrefix := destAbs + string(filepath.Separator)

	destRoot, err := os.OpenRoot(destAbs)
	if err != nil {
		return fmt.Errorf("pkgcache: open extraction root: %w", err)
	}
	defer destRoot.Close()

	f, err := os.Open(tarGzPath)
	if err != nil {
		return err
	}
	defer f.Close()

	gzr, err := gzip.NewReader(f)
	if err != nil {
		return fmt.Errorf("pkgcache: open gzip: %w", err)
	}
	defer gzr.Close()

	tr := tar.NewReader(gzr)
	var totalBytes int64
	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return fmt.Errorf("pkgcache: read tar: %w", err)
		}
		if hdr.Typeflag == tar.TypeXGlobalHeader {
			continue
		}
		if strings.Contains(hdr.Name, "..") || strings.HasPrefix(hdr.Name, "/") || strings.Contains(hdr.Name, "\\") {
			return fmt.Errorf("%w: unsafe member path %q", ErrUnsafeArchive, hdr.Name)
		}
		rel, skip, err := normalizeTarMemberPath(hdr.Name, hdr.Typeflag)
		if err != nil {
			return err
		}
		if skip {
			continue
		}

		osRel := filepath.FromSlash(rel)
		cleanTarget := filepath.Clean(filepath.Join(destAbs, osRel))
		if !strings.HasPrefix(cleanTarget, destPrefix) {
			return fmt.Errorf("%w: target %q escapes root", ErrUnsafeArchive, hdr.Name)
		}
		if relCheck, relErr := filepath.Rel(destAbs, cleanTarget); relErr != nil || relCheck == ".." || strings.HasPrefix(relCheck, ".."+string(filepath.Separator)) {
			return fmt.Errorf("%w: target %q escapes root", ErrUnsafeArchive, hdr.Name)
		}

		switch hdr.Typeflag {
		case tar.TypeDir:
			if err := destRoot.MkdirAll(osRel, safeDirMode(hdr.Mode)); err != nil {
				return err
			}
		case tar.TypeReg:
			if parent := filepath.Dir(osRel); parent != "." && parent != "" {
				if err := destRoot.MkdirAll(parent, 0o755); err != nil {
					return err
				}
			}
			outFile, err := destRoot.OpenFile(osRel, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, safeFileMode(hdr.Mode))
			if err != nil {
				return err
			}
			written, copyErr := io.Copy(outFile, io.LimitReader(tr, maxArchiveFileBytes+1))
			closeErr := outFile.Close()
			if copyErr != nil {
				return copyErr
			}
			if closeErr != nil {
				return closeErr
			}
			if written > maxArchiveFileBytes {
				return fmt.Errorf("%w: member %q exceeds %d bytes", ErrUnsafeArchive, hdr.Name, maxArchiveFileBytes)
			}
			totalBytes += written
			if totalBytes > maxArchiveTotalBytes {
				return fmt.Errorf("%w: total extracted bytes exceed %d", ErrUnsafeArchive, maxArchiveTotalBytes)
			}
		case tar.TypeSymlink:
			if parent := filepath.Dir(osRel); parent != "." && parent != "" {
				if err := destRoot.MkdirAll(parent, 0o755); err != nil {
					return err
				}
			}
			safeLinkTarget, linkErr := resolveSafeSymlinkTarget(hdr.Name, hdr.Linkname, cleanTarget, destAbs, destPrefix)
			if linkErr != nil {
				return linkErr
			}
			if err := destRoot.Symlink(safeLinkTarget, osRel); err != nil {
				return err
			}
		default:
			return fmt.Errorf("%w: unsupported member type %d at %q", ErrUnsafeArchive, hdr.Typeflag, hdr.Name)
		}
	}
	return nil
}

// validateTarGzArchive mirrors backend/agent/tool_cache.py::_archive_rejection (#3169):
// rejects traversal, unsupported types (hardlinks/devices/FIFOs), duplicates,
// relative symlink escapes, writes through symlink prefixes, and tar-bomb limits.
func validateTarGzArchive(tarGzPath string) error {
	f, err := os.Open(tarGzPath)
	if err != nil {
		return err
	}
	defer f.Close()

	gzr, err := gzip.NewReader(f)
	if err != nil {
		return fmt.Errorf("pkgcache: open gzip: %w", err)
	}
	defer gzr.Close()

	tr := tar.NewReader(gzr)
	seen := make(map[string]struct{})
	symlinks := make(map[string]struct{})
	type memberMeta struct {
		rel      string
		isSym    bool
		origName string
	}
	var all []memberMeta
	var declaredTotal int64

	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return fmt.Errorf("pkgcache: scan tar: %w", err)
		}
		if hdr.Typeflag == tar.TypeXGlobalHeader {
			continue
		}
		if len(all) >= maxArchiveMembers {
			return fmt.Errorf("%w: archive exceeds max member count %d", ErrUnsafeArchive, maxArchiveMembers)
		}
		rel, skip, err := normalizeTarMemberPath(hdr.Name, hdr.Typeflag)
		if err != nil {
			return err
		}
		if skip {
			continue
		}
		if _, dup := seen[rel]; dup {
			return fmt.Errorf("%w: duplicate member %q", ErrUnsafeArchive, hdr.Name)
		}
		seen[rel] = struct{}{}

		switch hdr.Typeflag {
		case tar.TypeDir:
		case tar.TypeReg:
			if hdr.Size < 0 || hdr.Size > maxArchiveFileBytes {
				return fmt.Errorf("%w: invalid file size %d for %q", ErrUnsafeArchive, hdr.Size, hdr.Name)
			}
			declaredTotal += hdr.Size
			if declaredTotal > maxArchiveTotalBytes {
				return fmt.Errorf("%w: declared archive size exceeds %d bytes", ErrUnsafeArchive, maxArchiveTotalBytes)
			}
		case tar.TypeSymlink:
			if err := validateSymlinkTarget(hdr.Name, hdr.Linkname); err != nil {
				return err
			}
			symlinks[rel] = struct{}{}
		default:
			return fmt.Errorf("%w: unsupported member type %d at %q", ErrUnsafeArchive, hdr.Typeflag, hdr.Name)
		}

		all = append(all, memberMeta{
			rel:      rel,
			isSym:    hdr.Typeflag == tar.TypeSymlink,
			origName: hdr.Name,
		})
	}

	// Cross-member #3169 check: no member path may traverse through any symlink member prefix.
	for _, m := range all {
		segs := strings.Split(m.rel, "/")
		for i := 1; i <= len(segs); i++ {
			prefix := strings.Join(segs[:i], "/")
			if _, isLink := symlinks[prefix]; isLink && !(i == len(segs) && m.isSym) {
				return fmt.Errorf("%w: member %q traverses symlink %q", ErrUnsafeArchive, m.origName, prefix)
			}
		}
	}
	return nil
}

func normalizeTarMemberPath(rawName string, typeflag byte) (string, bool, error) {
	if strings.ContainsRune(rawName, 0) || strings.Contains(rawName, "\\") || strings.Contains(rawName, "..") {
		return "", false, fmt.Errorf("%w: illegal path in %q", ErrUnsafeArchive, rawName)
	}
	if strings.HasPrefix(rawName, "/") {
		return "", false, fmt.Errorf("%w: absolute path %q", ErrUnsafeArchive, rawName)
	}
	cleaned := path.Clean(strings.TrimSuffix(rawName, "/"))
	if cleaned == "." || cleaned == "" {
		if typeflag == tar.TypeDir {
			return "", true, nil
		}
		return "", false, fmt.Errorf("%w: empty non-dir path %q", ErrUnsafeArchive, rawName)
	}
	if strings.HasPrefix(cleaned, "../") || cleaned == ".." || strings.HasPrefix(cleaned, "/") {
		return "", false, fmt.Errorf("%w: normalized traversal %q", ErrUnsafeArchive, rawName)
	}
	if strings.Contains(strings.Split(cleaned, "/")[0], ":") {
		return "", false, fmt.Errorf("%w: drive-like prefix in %q", ErrUnsafeArchive, rawName)
	}
	if cleaned == VerifyMarkerFile || strings.HasPrefix(cleaned, VerifyMarkerFile+"/") {
		return "", false, fmt.Errorf("%w: archive must not supply %s", ErrUnsafeArchive, VerifyMarkerFile)
	}
	return cleaned, false, nil
}

func validateSymlinkTarget(memberName, linkname string) error {
	if linkname == "" || strings.ContainsRune(linkname, 0) || strings.Contains(linkname, "\\") {
		return fmt.Errorf("%w: invalid symlink target %q for %q", ErrUnsafeArchive, linkname, memberName)
	}
	if strings.HasPrefix(linkname, "/") {
		if _, ok := allowedSystemInterpreterTargets[linkname]; !ok {
			return fmt.Errorf("%w: disallowed absolute symlink target %q for %q", ErrUnsafeArchive, linkname, memberName)
		}
		return nil
	}
	if strings.Contains(linkname, "..") {
		for _, seg := range strings.Split(linkname, "/") {
			if seg == ".." {
				return fmt.Errorf("%w: relative symlink escape %q -> %q", ErrUnsafeArchive, memberName, linkname)
			}
		}
	}
	return nil
}

func resolveSafeSymlinkTarget(memberName, linkname, cleanMemberTarget, destAbs, destPrefix string) (string, error) {
	if err := validateSymlinkTarget(memberName, linkname); err != nil {
		return "", err
	}
	if strings.HasPrefix(linkname, "/") {
		// Return the static allowlisted constant rather than passing raw header input.
		if constTarget, ok := allowedSystemInterpreterTargets[linkname]; ok {
			return constTarget, nil
		}
		return "", fmt.Errorf("%w: disallowed absolute symlink target %q for %q", ErrUnsafeArchive, linkname, memberName)
	}
	resolved := filepath.Clean(filepath.Join(filepath.Dir(cleanMemberTarget), filepath.FromSlash(linkname)))
	if !strings.HasPrefix(resolved, destPrefix) {
		return "", fmt.Errorf("%w: relative symlink %q -> %q escapes extraction root", ErrUnsafeArchive, memberName, linkname)
	}
	if relCheck, err := filepath.Rel(destAbs, resolved); err != nil || relCheck == ".." || strings.HasPrefix(relCheck, ".."+string(filepath.Separator)) {
		return "", fmt.Errorf("%w: relative symlink %q -> %q escapes extraction root", ErrUnsafeArchive, memberName, linkname)
	}
	return linkname, nil
}

func permissionBitsFromInt64(raw int64) os.FileMode {
	masked := raw & 0o777
	var mode os.FileMode
	if masked&0o400 != 0 {
		mode |= 0o400
	}
	if masked&0o200 != 0 {
		mode |= 0o200
	}
	if masked&0o100 != 0 {
		mode |= 0o100
	}
	if masked&0o040 != 0 {
		mode |= 0o040
	}
	if masked&0o020 != 0 {
		mode |= 0o020
	}
	if masked&0o010 != 0 {
		mode |= 0o010
	}
	if masked&0o004 != 0 {
		mode |= 0o004
	}
	if masked&0o002 != 0 {
		mode |= 0o002
	}
	if masked&0o001 != 0 {
		mode |= 0o001
	}
	return mode
}

func safeFileMode(raw int64) os.FileMode {
	perm := permissionBitsFromInt64(raw)
	if perm == 0 {
		return 0o644
	}
	return perm | 0o600
}

func safeDirMode(raw int64) os.FileMode {
	perm := permissionBitsFromInt64(raw)
	if perm == 0 {
		return 0o755
	}
	return perm | 0o700
}

func verifyFileSHA256(filePath, wantSHA string) error {
	f, err := os.Open(filePath)
	if err != nil {
		return err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return err
	}
	got := hex.EncodeToString(h.Sum(nil))
	if got != wantSHA {
		return fmt.Errorf("%w: got %s want %s", objstore.ErrChecksumMismatch, got, wantSHA)
	}
	return nil
}

func readVerifyMarker(pkgDir string) (string, bool) {
	f, err := os.Open(filepath.Join(pkgDir, VerifyMarkerFile))
	if err != nil {
		return "", false
	}
	defer f.Close()
	raw, err := io.ReadAll(io.LimitReader(f, maxMarkerBytes))
	if err != nil {
		return "", false
	}
	norm, err := objstore.ValidateSHA256(string(raw))
	if err != nil {
		return "", false
	}
	return norm, true
}

func writeVerifyMarker(pkgDir, sha256Hex string) error {
	markerPath := filepath.Join(pkgDir, VerifyMarkerFile)
	f, err := os.OpenFile(markerPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
	if err != nil {
		return err
	}
	if _, err := f.WriteString(sha256Hex + "\n"); err != nil {
		_ = f.Close()
		return err
	}
	if err := f.Sync(); err != nil {
		_ = f.Close()
		return err
	}
	return f.Close()
}

func atomicSwapDir(parentDir, tmpDir, destDir, version string) error {
	return atomicSwapDirWith(parentDir, tmpDir, destDir, version, exchangeDirsAtomic)
}

// atomicSwapDirWith promotes tmpDir into destDir. When destDir already exists,
// exchangeFn (renameat2(RENAME_EXCHANGE) on Linux) swaps them atomically with no
// ENOENT window for concurrent readers; tmpDir then holds the OLD destDir and is
// removed explicitly here because EnsurePackage sets cleanupExtract=false on
// success. Only ENOSYS/EINVAL fall back to the backup-rename path; non-Linux
// exchangeDirsAtomic returns ENOSYS and uses the same fallback. First install
// (destDir absent) renames directly.
func atomicSwapDirWith(
	parentDir, tmpDir, destDir, version string,
	exchangeFn func(a, b string) error,
) error {
	if _, err := os.Lstat(destDir); err != nil {
		if !errors.Is(err, os.ErrNotExist) {
			return err
		}
		// First install: destDir does not exist yet.
		if err := os.Rename(tmpDir, destDir); err != nil {
			return err
		}
		_ = syncDir(parentDir)
		return nil
	}

	exErr := exchangeFn(tmpDir, destDir)
	if exErr == nil {
		// Old destDir contents now reside at tmpDir; clean them explicitly.
		if err := os.RemoveAll(tmpDir); err != nil {
			return err
		}
		_ = syncDir(parentDir)
		return nil
	}
	if !errors.Is(exErr, syscall.ENOSYS) && !errors.Is(exErr, syscall.EINVAL) {
		return exErr
	}

	// Fallback backup swap for kernels/filesystems without RENAME_EXCHANGE.
	backupDir, err := os.MkdirTemp(parentDir, "."+version+".bak-*")
	if err != nil {
		return err
	}
	_ = os.Remove(backupDir)
	if err := os.Rename(destDir, backupDir); err != nil {
		return err
	}
	if err := os.Rename(tmpDir, destDir); err != nil {
		// Best-effort restore previous version on swap failure.
		_ = os.Rename(backupDir, destDir)
		return err
	}
	_ = os.RemoveAll(backupDir)
	_ = syncDir(parentDir)
	return nil
}

func syncDir(dir string) error {
	d, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer d.Close()
	return d.Sync()
}

func hashDirectoryDeterministic(dir string) (string, error) {
	var files []string
	err := filepath.WalkDir(dir, func(p string, d os.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		if d.IsDir() || d.Type()&os.ModeSymlink != 0 {
			return nil
		}
		if d.Name() == VerifyMarkerFile || strings.HasPrefix(d.Name(), ".") {
			return nil
		}
		rel, err := filepath.Rel(dir, p)
		if err != nil {
			return err
		}
		files = append(files, filepath.ToSlash(rel))
		return nil
	})
	if err != nil || len(files) == 0 {
		return "", errors.New("empty package directory")
	}
	sort.Strings(files)

	h := sha256.New()
	for _, rel := range files {
		raw, err := os.ReadFile(filepath.Join(dir, filepath.FromSlash(rel)))
		if err != nil {
			return "", err
		}
		h.Write([]byte(rel))
		h.Write([]byte{0})
		h.Write(raw)
		h.Write([]byte{0})
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}
