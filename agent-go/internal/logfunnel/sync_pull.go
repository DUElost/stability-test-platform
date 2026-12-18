package logfunnel

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strings"
)

const (
	posixTypeMask = 0o170000
	posixTypeReg  = 0o100000
	posixTypeDir  = 0o040000
	posixTypeLink = 0o120000
)

// PullLimits bounds recursive ADB Sync directory pulls to protect Agent disk & memory.
type PullLimits struct {
	MaxBytes int64
	MaxFiles int
	MaxDepth int
}

func (l PullLimits) withDefaults() PullLimits {
	out := l
	if out.MaxBytes <= 0 {
		out.MaxBytes = DefaultMaxPullBytes
	}
	if out.MaxFiles <= 0 {
		out.MaxFiles = DefaultMaxPullFiles
	}
	if out.MaxDepth <= 0 {
		out.MaxDepth = DefaultMaxPullDepth
	}
	return out
}

// PullDirStats summarizes a completed atomic recursive directory pull.
type PullDirStats struct {
	FilesPulled int
	BytesPulled int64
	Skipped     int
}

// PullRemoteDir recursively pulls a remote Android directory via native ADB TCP 5037
// Sync (List + Pull) into a temporary staging directory and atomically renames it to
// localDir. Symlinks and special device files are skipped; traversal names are rejected.
func PullRemoteDir(
	ctx context.Context,
	dev DeviceClient,
	serial string,
	remoteDir string,
	localDir string,
	limits PullLimits,
) (PullDirStats, error) {
	if dev == nil {
		return PullDirStats{}, errors.New("logfunnel: nil DeviceClient")
	}
	cleanRemote := strings.TrimRight(strings.TrimSpace(remoteDir), "/")
	if cleanRemote == "" || !strings.HasPrefix(cleanRemote, "/") || strings.Contains(cleanRemote, "..") {
		return PullDirStats{}, fmt.Errorf("logfunnel: invalid remote directory %q", remoteDir)
	}
	absLocal, err := filepath.Abs(strings.TrimSpace(localDir))
	if err != nil {
		return PullDirStats{}, fmt.Errorf("logfunnel: resolve local dir: %w", err)
	}
	parentDir := filepath.Dir(absLocal)
	if err := os.MkdirAll(parentDir, 0o700); err != nil {
		return PullDirStats{}, ClassifyIOError(err, "mkdir_pull_parent")
	}

	var rnd [4]byte
	_, _ = rand.Read(rnd[:])
	stageDir := fmt.Sprintf("%s.staging.%s", absLocal, hex.EncodeToString(rnd[:]))
	if err := os.MkdirAll(stageDir, 0o700); err != nil {
		return PullDirStats{}, ClassifyIOError(err, "mkdir_pull_stage")
	}
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.RemoveAll(stageDir)
		}
	}()

	lim := limits.withDefaults()
	var stats PullDirStats
	if err := pullDirRecursive(ctx, dev, serial, cleanRemote, stageDir, 0, lim, &stats); err != nil {
		return stats, err
	}

	// Atomically promote staging dir into final localDir without deleting any
	// existing target until the replacement rename succeeds (N3).
	if err := replaceDirAtomically(stageDir, absLocal); err != nil {
		return stats, err
	}
	cleanup = false
	return stats, nil
}

// replaceDirAtomically swaps stageDir into absLocal with rollback protection if
// absLocal already exists (N3: never deletes an existing original before rename succeeds).
func replaceDirAtomically(stageDir, absLocal string) error {
	if _, statErr := os.Stat(absLocal); statErr == nil {
		var rnd [4]byte
		_, _ = rand.Read(rnd[:])
		backupDir := fmt.Sprintf("%s.bak.%s", absLocal, hex.EncodeToString(rnd[:]))
		if err := os.Rename(absLocal, backupDir); err != nil {
			return ClassifyIOError(err, "backup_existing_spool_dir")
		}
		if err := os.Rename(stageDir, absLocal); err != nil {
			// Best-effort rollback of previous directory on swap failure.
			_ = os.Rename(backupDir, absLocal)
			return ClassifyIOError(err, "rename_pull_stage")
		}
		_ = os.RemoveAll(backupDir)
		return nil
	}
	if err := os.Rename(stageDir, absLocal); err != nil {
		return ClassifyIOError(err, "rename_pull_stage")
	}
	return nil
}

func pullDirRecursive(
	ctx context.Context,
	dev DeviceClient,
	serial string,
	remoteDir string,
	localDir string,
	depth int,
	lim PullLimits,
	stats *PullDirStats,
) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if depth > lim.MaxDepth {
		return fmt.Errorf("logfunnel: remote dir %q exceeds max recursion depth %d", remoteDir, lim.MaxDepth)
	}

	entries, err := dev.List(ctx, serial, remoteDir)
	if err != nil {
		return ClassifyIOError(err, "adb_sync_list:"+remoteDir)
	}
	sort.Slice(entries, func(i, j int) bool { return entries[i].Name < entries[j].Name })

	for _, ent := range entries {
		if err := ctx.Err(); err != nil {
			return err
		}
		name := ent.Name
		if name == "" || name == "." || name == ".." {
			continue
		}
		if strings.ContainsAny(name, "/\\\x00") {
			return fmt.Errorf("logfunnel: unsafe remote dir entry name %q in %q", name, remoteDir)
		}

		ftype := ent.Mode & posixTypeMask
		if ftype == posixTypeLink {
			stats.Skipped++
			continue
		}

		remoteChild := path.Join(remoteDir, name)
		localChild := filepath.Join(localDir, name)

		switch ftype {
		case posixTypeDir:
			if err := os.MkdirAll(localChild, 0o700); err != nil {
				return ClassifyIOError(err, "mkdir_pull_subdir")
			}
			if err := pullDirRecursive(ctx, dev, serial, remoteChild, localChild, depth+1, lim, stats); err != nil {
				return err
			}
		case posixTypeReg:
			if stats.FilesPulled >= lim.MaxFiles {
				return fmt.Errorf("logfunnel: remote dir %q exceeds max file limit %d", remoteDir, lim.MaxFiles)
			}
			if int64(ent.Size) > lim.MaxBytes-stats.BytesPulled {
				return fmt.Errorf("logfunnel: remote dir %q exceeds max pull size %d bytes", remoteDir, lim.MaxBytes)
			}
			if err := pullSingleFile(ctx, dev, serial, remoteChild, localChild, lim.MaxBytes-stats.BytesPulled, stats); err != nil {
				return err
			}
		default:
			// Skip FIFOs, sockets, char/block device nodes.
			stats.Skipped++
		}
	}
	return nil
}

func pullSingleFile(
	ctx context.Context,
	dev DeviceClient,
	serial string,
	remotePath string,
	localPath string,
	remainingBytes int64,
	stats *PullDirStats,
) error {
	f, err := os.OpenFile(localPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o600)
	if err != nil {
		return ClassifyIOError(err, "open_pull_file")
	}
	lw := &boundedFileWriter{f: f, limit: remainingBytes}
	res, pullErr := dev.Pull(ctx, serial, remotePath, lw)
	closeErr := f.Close()
	if pullErr != nil {
		_ = os.Remove(localPath)
		return ClassifyIOError(pullErr, "adb_sync_pull:"+remotePath)
	}
	if closeErr != nil {
		_ = os.Remove(localPath)
		return ClassifyIOError(closeErr, "close_pull_file")
	}
	stats.FilesPulled++
	stats.BytesPulled += res.Bytes
	return nil
}

type boundedFileWriter struct {
	f       *os.File
	written int64
	limit   int64
}

func (w *boundedFileWriter) Write(p []byte) (int, error) {
	if w.written+int64(len(p)) > w.limit {
		return 0, fmt.Errorf("logfunnel: pulled file exceeds remaining byte budget (%d bytes)", w.limit)
	}
	n, err := w.f.Write(p)
	w.written += int64(n)
	return n, err
}
