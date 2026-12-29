package logfunnel

import (
	"archive/tar"
	"compress/gzip"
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
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
)

const (
	// maxArchiveDecompressedBytes caps gzip+tar validation reads to defend against
	// decompression bombs while allowing legitimate large text dumps to verify.
	maxArchiveDecompressedBytes int64 = 2 * DefaultMaxPullBytes

	archiveReadBufSize = 32 * 1024
)

var (
	errArchiveTooLarge = errors.New("logfunnel: archive exceeds decompressed verification limit")

	unisocExpandedArchiveRe = regexp.MustCompile(`^\d+-`)
	unisocKickTSRe          = regexp.MustCompile(`(\d{4}-\d{2}-\d{2})_(\d{2})[:-](\d{2})[:-](\d{2})`)

	// unisocShellFilenames mirrors backend/agent/contracts/evidence.py::_UNISOC_SHELL_FILENAMES.
	unisocShellFilenames = map[string]struct{}{
		"unievent_info":           {},
		"unievent_info.json":      {},
		".stp_event_meta.json":    {},
		"exp_main.txt":            {},
		"exp_detail.txt":          {},
		"NOT_DUMPED_FILES_RECORD": {},
	}
)

// UniviewArchiveValidation mirrors backend/agent/contracts/evidence.py::validate_uniview_archive.
type UniviewArchiveValidation struct {
	OK           bool
	Kind         string // "tar_gz" | "expanded_dir" | "meta_only" | "corrupt" | "symlink" | "missing" | "unsupported"
	PayloadFiles int
	Reason       string
	Committed    bool
}

type univiewArchiveMatch struct {
	Name       string
	Path       string
	Validation UniviewArchiveValidation
}

func isUnisocShellFilename(name string) bool {
	_, ok := unisocShellFilenames[name]
	return ok
}

func isUniviewArchiveEntryName(name string) bool {
	return strings.HasSuffix(name, ".tar.gz") || unisocExpandedArchiveRe.MatchString(name)
}

// ValidateUniviewArchive validates one UNISOC uniview archive candidate by physical
// filesystem type and non-shell payload presence (mirroring
// backend/agent/contracts/evidence.py::validate_uniview_archive). Symlinks are always rejected.
func ValidateUniviewArchive(archivePath string) UniviewArchiveValidation {
	return validateUniviewArchiveWithLimit(archivePath, maxArchiveDecompressedBytes)
}

func validateUniviewArchiveWithLimit(archivePath string, maxDecompressedBytes int64) UniviewArchiveValidation {
	fi, err := os.Lstat(archivePath)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return UniviewArchiveValidation{OK: false, Kind: "missing", Reason: "missing"}
		}
		return UniviewArchiveValidation{OK: false, Kind: "missing", Reason: "unreadable"}
	}
	mode := fi.Mode()
	if mode&os.ModeSymlink != 0 {
		return UniviewArchiveValidation{OK: false, Kind: "symlink", Reason: "symlink"}
	}
	if mode.IsDir() {
		return validateExpandedArchiveDir(archivePath, fi.Name())
	}
	if !mode.IsRegular() {
		return UniviewArchiveValidation{OK: false, Kind: "unsupported", Reason: "unsupported_type"}
	}
	if !strings.HasSuffix(fi.Name(), ".tar.gz") {
		return UniviewArchiveValidation{OK: false, Kind: "unsupported", Reason: "not_tar_gz"}
	}
	return validateRegularTarGzWithLimit(archivePath, maxDecompressedBytes)
}

type boundedDecompressReader struct {
	r         io.Reader
	remaining int64
}

func (b *boundedDecompressReader) Read(p []byte) (int, error) {
	if len(p) == 0 {
		return 0, nil
	}
	if b.remaining < 0 {
		return 0, errArchiveTooLarge
	}
	buf := p
	if int64(len(buf)) > b.remaining+1 {
		buf = p[:int(b.remaining+1)]
	}
	n, err := b.r.Read(buf)
	if n > 0 {
		b.remaining -= int64(n)
		if b.remaining < 0 {
			return n, errArchiveTooLarge
		}
	}
	return n, err
}

func validateRegularTarGzWithLimit(archivePath string, maxDecompressedBytes int64) UniviewArchiveValidation {
	if maxDecompressedBytes <= 0 {
		maxDecompressedBytes = maxArchiveDecompressedBytes
	}
	f, err := os.Open(archivePath)
	if err != nil {
		return UniviewArchiveValidation{OK: false, Kind: "corrupt", Reason: "archive_corrupt"}
	}
	defer f.Close()

	gzr, err := gzip.NewReader(f)
	if err != nil {
		return UniviewArchiveValidation{OK: false, Kind: "corrupt", Reason: "archive_corrupt"}
	}
	defer gzr.Close()

	limited := &boundedDecompressReader{r: gzr, remaining: maxDecompressedBytes}
	tr := tar.NewReader(limited)
	buf := make([]byte, archiveReadBufSize)
	payloadFiles := 0

	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			if errors.Is(err, errArchiveTooLarge) {
				return UniviewArchiveValidation{OK: false, Kind: "corrupt", PayloadFiles: payloadFiles, Reason: "archive_too_large"}
			}
			return UniviewArchiveValidation{OK: false, Kind: "corrupt", PayloadFiles: payloadFiles, Reason: "archive_corrupt"}
		}
		if hdr.Typeflag != tar.TypeReg && hdr.Typeflag != tar.TypeRegA {
			continue
		}
		written, err := io.CopyBuffer(io.Discard, tr, buf)
		if err != nil {
			if errors.Is(err, errArchiveTooLarge) {
				return UniviewArchiveValidation{OK: false, Kind: "corrupt", PayloadFiles: payloadFiles, Reason: "archive_too_large"}
			}
			return UniviewArchiveValidation{OK: false, Kind: "corrupt", PayloadFiles: payloadFiles, Reason: "archive_corrupt"}
		}
		baseName := path.Base(strings.ReplaceAll(hdr.Name, "\\", "/"))
		if written > 0 && !isUnisocShellFilename(baseName) {
			payloadFiles++
		}
	}

	// Drain the underlying gzip stream to EOF so gzip CRC32 / ISIZE trailer are verified.
	if _, err := io.CopyBuffer(io.Discard, limited, buf); err != nil {
		if errors.Is(err, errArchiveTooLarge) {
			return UniviewArchiveValidation{OK: false, Kind: "corrupt", PayloadFiles: payloadFiles, Reason: "archive_too_large"}
		}
		return UniviewArchiveValidation{OK: false, Kind: "corrupt", PayloadFiles: payloadFiles, Reason: "archive_corrupt"}
	}
	if err := gzr.Close(); err != nil {
		return UniviewArchiveValidation{OK: false, Kind: "corrupt", PayloadFiles: payloadFiles, Reason: "archive_corrupt"}
	}

	if payloadFiles < 1 {
		return UniviewArchiveValidation{OK: false, Kind: "meta_only", PayloadFiles: 0, Reason: "no_payload"}
	}
	return UniviewArchiveValidation{
		OK:           true,
		Kind:         "tar_gz",
		PayloadFiles: payloadFiles,
		Committed:    true,
	}
}

func validateExpandedArchiveDir(dirPath, dirName string) UniviewArchiveValidation {
	payloadFiles := 0
	stack := []string{dirPath}
	for len(stack) > 0 {
		cur := stack[len(stack)-1]
		stack = stack[:len(stack)-1]
		entries, err := os.ReadDir(cur)
		if err != nil {
			continue
		}
		for _, ent := range entries {
			if ent.Type()&os.ModeSymlink != 0 {
				continue
			}
			full := filepath.Join(cur, ent.Name())
			fi, err := os.Lstat(full)
			if err != nil {
				continue
			}
			mode := fi.Mode()
			if mode&os.ModeSymlink != 0 {
				continue
			}
			if mode.IsDir() {
				stack = append(stack, full)
				continue
			}
			if !mode.IsRegular() {
				continue
			}
			if isUnisocShellFilename(ent.Name()) {
				continue
			}
			if fi.Size() <= 0 {
				continue
			}
			payloadFiles++
		}
	}
	if payloadFiles < 1 {
		return UniviewArchiveValidation{OK: false, Kind: "meta_only", PayloadFiles: 0, Reason: "no_payload"}
	}
	return UniviewArchiveValidation{
		OK:           true,
		Kind:         "expanded_dir",
		PayloadFiles: payloadFiles,
		Committed:    strings.HasSuffix(dirName, ".tar.gz"),
	}
}

// dirObservationFingerprint mirrors unisoc_reconciler.py::_dir_observation_fingerprint:
// SHA-256 of directory base name, total regular file bytes, and sorted (relPath, size) pairs.
func dirObservationFingerprint(dirPath string) string {
	type fileEntry struct {
		rel  string
		size int64
	}
	var entries []fileEntry
	var totalBytes int64
	stack := []string{dirPath}
	for len(stack) > 0 {
		cur := stack[len(stack)-1]
		stack = stack[:len(stack)-1]
		items, err := os.ReadDir(cur)
		if err != nil {
			continue
		}
		for _, item := range items {
			if item.Type()&os.ModeSymlink != 0 {
				continue
			}
			full := filepath.Join(cur, item.Name())
			fi, err := os.Lstat(full)
			if err != nil {
				continue
			}
			mode := fi.Mode()
			if mode&os.ModeSymlink != 0 {
				continue
			}
			if mode.IsDir() {
				stack = append(stack, full)
				continue
			}
			if !mode.IsRegular() {
				continue
			}
			rel, err := filepath.Rel(dirPath, full)
			if err != nil {
				continue
			}
			sz := fi.Size()
			entries = append(entries, fileEntry{rel: filepath.ToSlash(rel), size: sz})
			totalBytes += sz
		}
	}
	sort.Slice(entries, func(i, j int) bool { return entries[i].rel < entries[j].rel })
	h := sha256.New()
	_, _ = io.WriteString(h, filepath.Base(dirPath))
	_, _ = fmt.Fprintf(h, "\x00%d\x00", totalBytes)
	for _, e := range entries {
		_, _ = fmt.Fprintf(h, "%s\x00%d\n", e.rel, e.size)
	}
	return hex.EncodeToString(h.Sum(nil))
}

func kickTimestampVariants(kick string) []string {
	trimmed := strings.TrimSpace(kick)
	if trimmed == "" {
		return nil
	}
	base := strings.SplitN(trimmed, ".", 2)[0]
	raw := []string{
		base,
		strings.ReplaceAll(base, ":", "-"),
		strings.ReplaceAll(base, "-", "_"),
		strings.ReplaceAll(strings.ReplaceAll(base, ":", "-"), "-", "_"),
	}
	if m := unisocKickTSRe.FindStringSubmatch(trimmed); m != nil {
		raw = append(raw,
			fmt.Sprintf("%s_%s-%s-%s", m[1], m[2], m[3], m[4]),
			fmt.Sprintf("%s-%s%s%s", m[1], m[2], m[3], m[4]),
		)
	}
	seen := make(map[string]struct{}, len(raw))
	out := make([]string, 0, len(raw))
	for _, v := range raw {
		if v == "" {
			continue
		}
		if _, dup := seen[v]; dup {
			continue
		}
		seen[v] = struct{}{}
		out = append(out, v)
	}
	return out
}

func matchUniviewArchiveInDir(
	sourceDir string,
	occ UnisocEventMetadata,
	excludedNames map[string]struct{},
	usedNames map[string]struct{},
) univiewArchiveMatch {
	entries, err := os.ReadDir(sourceDir)
	if err != nil {
		return univiewArchiveMatch{}
	}
	var candidates []string
	for _, ent := range entries {
		name := ent.Name()
		if ent.Type()&os.ModeSymlink != 0 {
			continue
		}
		if _, excluded := excludedNames[name]; excluded {
			continue
		}
		if _, used := usedNames[name]; used {
			continue
		}
		if !isUniviewArchiveEntryName(name) {
			continue
		}
		candidates = append(candidates, name)
	}
	if len(candidates) == 0 {
		return univiewArchiveMatch{}
	}
	sort.Strings(candidates)

	ts := strings.TrimSpace(occ.KickDatetime)
	if ts == "" {
		rawTS := strings.TrimSpace(occ.RawTimestamp)
		if rawTS != "" && !strings.HasPrefix(rawTS, "occ#") {
			ts = rawTS
		}
	}
	if ts != "" {
		variants := kickTimestampVariants(ts)
		filtered := make([]string, 0, len(candidates))
		for _, name := range candidates {
			for _, v := range variants {
				if strings.Contains(name, v) {
					filtered = append(filtered, name)
					break
				}
			}
		}
		candidates = filtered
		if len(candidates) == 0 {
			return univiewArchiveMatch{}
		}
	} else if len(candidates) != 1 {
		// Refuse to guess when multiple candidates exist without timestamp metadata.
		return univiewArchiveMatch{}
	}

	var validated []univiewArchiveMatch
	for _, name := range candidates {
		full := filepath.Join(sourceDir, name)
		val := ValidateUniviewArchive(full)
		if val.OK {
			validated = append(validated, univiewArchiveMatch{
				Name:       name,
				Path:       full,
				Validation: val,
			})
		}
	}
	if len(validated) == 0 {
		return univiewArchiveMatch{}
	}

	rank := func(v UniviewArchiveValidation) int {
		if v.Kind == "tar_gz" {
			return 0
		}
		if v.Kind == "expanded_dir" && v.Committed {
			return 1
		}
		return 2
	}
	sort.Slice(validated, func(i, j int) bool {
		ri, rj := rank(validated[i].Validation), rank(validated[j].Validation)
		if ri != rj {
			return ri < rj
		}
		return validated[i].Name < validated[j].Name
	})
	return validated[0]
}

// evaluateArchiveSettle decides whether one occurrence is ready to materialize into spool
// (v1.2 §2.3 / V1-U1 B-1). Returns (ready, nextObservation).
func evaluateArchiveSettle(
	match univiewArchiveMatch,
	prevObservation string,
	firstSeen time.Time,
	now time.Time,
	settleWindow time.Duration,
	isRebootDir bool,
	flushFinal bool,
) (bool, string) {
	nextObs := ""
	if match.Path != "" && match.Validation.OK {
		switch {
		case match.Validation.Kind == "tar_gz":
			return true, ""
		case match.Validation.Kind == "expanded_dir" && match.Validation.Committed:
			obs := dirObservationFingerprint(match.Path)
			if prevObservation != "" && prevObservation == obs {
				return true, obs
			}
			nextObs = obs
		default:
			// Unsuffixed working dir (committed=false): NEVER emit early inside window.
			nextObs = ""
		}
	} else if isRebootDir && match.Path == "" {
		return true, ""
	}
	if flushFinal || settleWindow < 0 {
		return true, nextObs
	}
	if now.Sub(firstSeen) >= settleWindow {
		return true, nextObs
	}
	return false, nextObs
}

func digestRemoteDirEntries(entries []adb.DirEntry) string {
	filtered := make([]adb.DirEntry, 0, len(entries))
	for _, ent := range entries {
		if ent.Name == "" || ent.Name == "." || ent.Name == ".." {
			continue
		}
		filtered = append(filtered, ent)
	}
	sort.Slice(filtered, func(i, j int) bool { return filtered[i].Name < filtered[j].Name })
	h := sha256.New()
	for _, ent := range filtered {
		_, _ = fmt.Fprintf(h, "%s\x00%d\x00%d\x00%d\n", ent.Name, ent.Mode, ent.Size, ent.ModTime.UnixNano())
	}
	return hex.EncodeToString(h.Sum(nil)[:8])
}
