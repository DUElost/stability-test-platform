package logfunnel

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func buildTarBytes(t *testing.T, members map[string][]byte, extraDirs ...string) []byte {
	t.Helper()
	var buf bytes.Buffer
	tw := tar.NewWriter(&buf)
	for _, dir := range extraDirs {
		if err := tw.WriteHeader(&tar.Header{
			Name:     dir,
			Mode:     0o755,
			Typeflag: tar.TypeDir,
		}); err != nil {
			t.Fatalf("write tar dir %s: %v", dir, err)
		}
	}
	for name, data := range members {
		if err := tw.WriteHeader(&tar.Header{
			Name:     name,
			Mode:     0o644,
			Size:     int64(len(data)),
			Typeflag: tar.TypeReg,
		}); err != nil {
			t.Fatalf("write tar header %s: %v", name, err)
		}
		if len(data) > 0 {
			if _, err := tw.Write(data); err != nil {
				t.Fatalf("write tar body %s: %v", name, err)
			}
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatalf("close tar: %v", err)
	}
	return buf.Bytes()
}

func compressGzip(t *testing.T, raw []byte) []byte {
	t.Helper()
	var buf bytes.Buffer
	gw := gzip.NewWriter(&buf)
	if _, err := gw.Write(raw); err != nil {
		t.Fatalf("gzip write: %v", err)
	}
	if err := gw.Close(); err != nil {
		t.Fatalf("gzip close: %v", err)
	}
	return buf.Bytes()
}

func TestValidateUniviewArchivePhysicalDispatchMatrix(t *testing.T) {
	t.Run("committed expanded dir ending in .tar.gz", func(t *testing.T) {
		tmp := t.TempDir()
		arch := filepath.Join(tmp, "001-2026-12-23_23-01-05.tar.gz")
		if err := os.MkdirAll(arch, 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(arch, "exp_main.txt"), []byte("meta"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(arch, "DUMPSYS_ACTIVITY"), []byte("payload"), 0o600); err != nil {
			t.Fatal(err)
		}

		res := ValidateUniviewArchive(arch)
		if !res.OK || res.Kind != "expanded_dir" || !res.Committed || res.PayloadFiles != 1 || res.Reason != "" {
			t.Fatalf("unexpected committed expanded_dir validation: %+v", res)
		}
	})

	t.Run("unsuffixed working dir is valid but uncommitted", func(t *testing.T) {
		tmp := t.TempDir()
		work := filepath.Join(tmp, "002-2026-12-23_23-01-06")
		if err := os.MkdirAll(filepath.Join(work, "SYS_WINSCOPE"), 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(work, "SYS_WINSCOPE", "trace.pb"), []byte("bytes"), 0o600); err != nil {
			t.Fatal(err)
		}

		res := ValidateUniviewArchive(work)
		if !res.OK || res.Kind != "expanded_dir" || res.Committed || res.PayloadFiles != 1 {
			t.Fatalf("unexpected unsuffixed expanded_dir validation: %+v", res)
		}
	})

	t.Run("shell-only expanded dir with all 6 shell files, zero-byte file, and empty subdir is meta_only", func(t *testing.T) {
		tmp := t.TempDir()
		arch := filepath.Join(tmp, "001-2026-12-23_23-01-05")
		if err := os.MkdirAll(filepath.Join(arch, "SYS_WINSCOPE"), 0o700); err != nil {
			t.Fatal(err)
		}
		for _, shellName := range []string{
			"unievent_info",
			"unievent_info.json",
			".stp_event_meta.json",
			"exp_main.txt",
			"exp_detail.txt",
			"NOT_DUMPED_FILES_RECORD",
		} {
			if err := os.WriteFile(filepath.Join(arch, shellName), []byte("shell-content"), 0o600); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.WriteFile(filepath.Join(arch, "empty.bin"), nil, 0o600); err != nil {
			t.Fatal(err)
		}

		res := ValidateUniviewArchive(arch)
		if res.OK || res.Kind != "meta_only" || res.PayloadFiles != 0 || res.Committed || res.Reason != "no_payload" {
			t.Fatalf("expected meta_only for shell-only expanded dir, got %+v", res)
		}
	})

	t.Run("truncated gzip, truncated tar, bad CRC32, and trailing garbage are corrupt", func(t *testing.T) {
		tmp := t.TempDir()
		raw := buildTarBytes(t, map[string][]byte{
			"001-2026-12-23_22-35-58/DUMPSYS_WINDOW": bytes.Repeat([]byte("W"), 2048),
		})
		gz := compressGzip(t, raw)

		badCRC := append([]byte(nil), gz...)
		badCRC[len(badCRC)-5] ^= 0xFF // corrupt CRC32 trailer

		badISIZE := append([]byte(nil), gz...)
		badISIZE[len(badISIZE)-1] ^= 0x01 // corrupt ISIZE trailer

		withGarbage := append(append([]byte(nil), gz...), []byte("junk-after-eof")...)

		cases := []struct {
			name string
			data []byte
		}{
			{"truncated_gzip", gz[:len(gz)/2]},
			{"truncated_tar_inside_valid_gzip", compressGzip(t, raw[:300])},
			{"bad_crc32", badCRC},
			{"bad_isize", badISIZE},
			{"trailing_garbage", withGarbage},
		}
		for _, tc := range cases {
			p := filepath.Join(tmp, tc.name+".tar.gz")
			if err := os.WriteFile(p, tc.data, 0o600); err != nil {
				t.Fatal(err)
			}
			res := ValidateUniviewArchive(p)
			if res.OK || res.Kind != "corrupt" || res.Committed {
				t.Fatalf("%s: expected corrupt, got %+v", tc.name, res)
			}
		}
	})

	t.Run("regular tar.gz requires non-shell non-empty regular member", func(t *testing.T) {
		tmp := t.TempDir()

		shellOnlyTar := compressGzip(t, buildTarBytes(t, map[string][]byte{
			"001-foo/exp_main.txt":            []byte("meta"),
			"001-foo/NOT_DUMPED_FILES_RECORD": []byte("rec"),
			"001-foo/zero.bin":                {},
		}, "001-foo/SYS_WINSCOPE/"))
		shellPath := filepath.Join(tmp, "shell.tar.gz")
		if err := os.WriteFile(shellPath, shellOnlyTar, 0o600); err != nil {
			t.Fatal(err)
		}
		res := ValidateUniviewArchive(shellPath)
		if res.OK || res.Kind != "meta_only" || res.Committed || res.PayloadFiles != 0 {
			t.Fatalf("expected meta_only for shell-only tar.gz, got %+v", res)
		}

		validTar := compressGzip(t, buildTarBytes(t, map[string][]byte{
			"001-foo/exp_main.txt":   []byte("meta"),
			"001-foo/DUMPSYS_WINDOW": []byte("real-payload"),
		}))
		validPath := filepath.Join(tmp, "valid.tar.gz")
		if err := os.WriteFile(validPath, validTar, 0o600); err != nil {
			t.Fatal(err)
		}
		res = ValidateUniviewArchive(validPath)
		if !res.OK || res.Kind != "tar_gz" || !res.Committed || res.PayloadFiles != 1 {
			t.Fatalf("expected valid committed tar_gz, got %+v", res)
		}
	})

	t.Run("decompression bomb limit rejects oversized stream without OOM", func(t *testing.T) {
		tmp := t.TempDir()
		raw := buildTarBytes(t, map[string][]byte{
			"001-bomb/big.txt": bytes.Repeat([]byte("A"), 4096),
		})
		gz := compressGzip(t, raw)
		p := filepath.Join(tmp, "bomb.tar.gz")
		if err := os.WriteFile(p, gz, 0o600); err != nil {
			t.Fatal(err)
		}
		res := validateUniviewArchiveWithLimit(p, 1024)
		if res.OK || res.Kind != "corrupt" || res.Reason != "archive_too_large" {
			t.Fatalf("expected corrupt/archive_too_large, got %+v", res)
		}
		// Exact-limit verification passes cleanly.
		okRes := validateUniviewArchiveWithLimit(p, int64(len(raw)))
		if !okRes.OK || okRes.Kind != "tar_gz" {
			t.Fatalf("expected exact-limit tar_gz to pass, got %+v", okRes)
		}
	})

	t.Run("symlinks (top-level and inside expanded dir), missing, and unsupported rejected", func(t *testing.T) {
		tmp := t.TempDir()
		realFile := filepath.Join(tmp, "real_payload")
		if err := os.WriteFile(realFile, []byte("payload"), 0o600); err != nil {
			t.Fatal(err)
		}
		link := filepath.Join(tmp, "001-link.tar.gz")
		if err := os.Symlink(realFile, link); err != nil {
			t.Fatal(err)
		}
		res := ValidateUniviewArchive(link)
		if res.OK || res.Kind != "symlink" || res.Committed {
			t.Fatalf("expected symlink rejection, got %+v", res)
		}

		// Expanded dir containing ONLY shell files and a symlink to realFile MUST be meta_only.
		dirWithLink := filepath.Join(tmp, "002-dir-with-link.tar.gz")
		if err := os.MkdirAll(dirWithLink, 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dirWithLink, "exp_main.txt"), []byte("meta"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(realFile, filepath.Join(dirWithLink, "sneaky_payload")); err != nil {
			t.Fatal(err)
		}
		dirRes := ValidateUniviewArchive(dirWithLink)
		if dirRes.OK || dirRes.Kind != "meta_only" || dirRes.PayloadFiles != 0 {
			t.Fatalf("expected symlink inside expanded dir to be ignored (meta_only), got %+v", dirRes)
		}

		missRes := ValidateUniviewArchive(filepath.Join(tmp, "does-not-exist.tar.gz"))
		if missRes.OK || missRes.Kind != "missing" {
			t.Fatalf("expected missing, got %+v", missRes)
		}

		unsupRes := ValidateUniviewArchive(realFile)
		if unsupRes.OK || unsupRes.Kind != "unsupported" || unsupRes.Reason != "not_tar_gz" {
			t.Fatalf("expected unsupported/not_tar_gz, got %+v", unsupRes)
		}
	})
}

func TestArchiveMatchRankingAndCorruptFallback(t *testing.T) {
	tmp := t.TempDir()
	// Coexisting corrupt .tar.gz + complete unsuffixed expanded dir with same timestamp.
	badGz := compressGzip(t, buildTarBytes(t, map[string][]byte{"a/DUMPSYS_WINDOW": []byte("x")}))
	if err := os.WriteFile(filepath.Join(tmp, "001-2026-12-29_10-00-05.tar.gz"), badGz[:len(badGz)/2], 0o600); err != nil {
		t.Fatal(err)
	}
	dirPath := filepath.Join(tmp, "001-2026-12-29_10-00-05")
	if err := os.MkdirAll(dirPath, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dirPath, "DUMPSYS_WINDOW"), []byte("ok"), 0o600); err != nil {
		t.Fatal(err)
	}

	occ := UnisocEventMetadata{KickDatetime: "2026-12-29_10:00:05.123", RawTimestamp: "2026-12-29_10:00:05.123"}
	m := matchUniviewArchiveInDir(tmp, occ, nil, nil)
	if m.Name != "001-2026-12-29_10-00-05" || !m.Validation.OK || m.Validation.Kind != "expanded_dir" || m.Validation.Committed {
		t.Fatalf("expected fallback to valid unsuffixed expanded dir, got %+v", m)
	}

	// Unmatched timestamp MUST NOT fall back to unrelated archive.
	otherOcc := UnisocEventMetadata{KickDatetime: "2026-12-29_11:11:11.000", RawTimestamp: "2026-12-29_11:11:11.000"}
	if got := matchUniviewArchiveInDir(tmp, otherOcc, nil, nil); got.Name != "" {
		t.Fatalf("expected empty match for mismatched timestamp, got %+v", got)
	}

	// When valid committed expanded dir and valid regular tar.gz coexist, regular tar.gz wins.
	committedDir := filepath.Join(tmp, "001-2026-12-29_10-00-05-committed.tar.gz")
	if err := os.MkdirAll(committedDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(committedDir, "DUMPSYS_ACTIVITY"), []byte("ok"), 0o600); err != nil {
		t.Fatal(err)
	}
	goodTar := compressGzip(t, buildTarBytes(t, map[string][]byte{"001/DUMPSYS_WINDOW": []byte("ok")}))
	if err := os.WriteFile(filepath.Join(tmp, "002-2026-12-29_10-00-05.tar.gz"), goodTar, 0o600); err != nil {
		t.Fatal(err)
	}
	m2 := matchUniviewArchiveInDir(tmp, occ, nil, nil)
	if m2.Name != "002-2026-12-29_10-00-05.tar.gz" || m2.Validation.Kind != "tar_gz" {
		t.Fatalf("expected regular tar_gz to rank first, got %+v", m2)
	}
	// When only valid committed expanded dir and valid unsuffixed dir coexist, committed dir wins.
	if err := os.Remove(filepath.Join(tmp, "002-2026-12-29_10-00-05.tar.gz")); err != nil {
		t.Fatal(err)
	}
	m3 := matchUniviewArchiveInDir(tmp, occ, nil, nil)
	if m3.Name != "001-2026-12-29_10-00-05-committed.tar.gz" || m3.Validation.Kind != "expanded_dir" || !m3.Validation.Committed {
		t.Fatalf("expected committed expanded_dir to outrank unsuffixed dir, got %+v", m3)
	}
}

func TestEvaluateArchiveSettleRulesAndDefaults(t *testing.T) {
	cfg := (CollectorConfig{}).withDefaults()
	if cfg.ArchiveSettleWindow != DefaultArchiveSettleWindow {
		t.Fatalf("expected default settle window %v, got %v", DefaultArchiveSettleWindow, cfg.ArchiveSettleWindow)
	}
	if DefaultArchiveSettleWindow != 20*time.Second {
		t.Fatalf("expected DefaultArchiveSettleWindow=20s, got %v", DefaultArchiveSettleWindow)
	}
	disabled := (CollectorConfig{ArchiveSettleWindow: -1}).withDefaults()
	if disabled.ArchiveSettleWindow != -1 {
		t.Fatalf("expected negative settle window preserved as disabled, got %v", disabled.ArchiveSettleWindow)
	}

	tmp := t.TempDir()
	committedDir := filepath.Join(tmp, "001-2026-12-29_10-00-00.tar.gz")
	if err := os.MkdirAll(committedDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(committedDir, "DUMPSYS_ACTIVITY"), []byte("123"), 0o600); err != nil {
		t.Fatal(err)
	}
	t0 := time.Date(2026, 12, 29, 10, 0, 0, 0, time.UTC)
	match := univiewArchiveMatch{
		Name:       filepath.Base(committedDir),
		Path:       committedDir,
		Validation: ValidateUniviewArchive(committedDir),
	}
	ready1, obs1 := evaluateArchiveSettle(match, "", t0, t0, 20*time.Second, false, false)
	if ready1 || obs1 == "" {
		t.Fatalf("first observation of committed expanded dir must wait, ready=%v obs=%q", ready1, obs1)
	}
	ready2, obs2 := evaluateArchiveSettle(match, obs1, t0, t0.Add(2*time.Second), 20*time.Second, false, false)
	if !ready2 || obs2 != obs1 {
		t.Fatalf("second identical observation of committed expanded dir must emit early, ready=%v obs=%q", ready2, obs2)
	}
	// Mutate content before second tick -> resets stability and keeps waiting.
	if err := os.WriteFile(filepath.Join(committedDir, "pid_1_half"), []byte("more"), 0o600); err != nil {
		t.Fatal(err)
	}
	readyChanged, obsChanged := evaluateArchiveSettle(match, obs1, t0, t0.Add(2*time.Second), 20*time.Second, false, false)
	if readyChanged || obsChanged == obs1 {
		t.Fatalf("changed committed expanded dir must not emit early, ready=%v obs=%q", readyChanged, obsChanged)
	}
}
