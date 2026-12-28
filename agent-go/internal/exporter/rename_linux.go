//go:build linux

package exporter

import "golang.org/x/sys/unix"

// promoteDirNoReplace atomically renames srcDir to dstDir without replacing an
// existing directory (including an empty directory). On Linux it uses renameat2
// with RENAME_NOREPLACE and falls back only on ENOSYS/EINVAL.
func promoteDirNoReplace(srcDir, dstDir string) error {
	return promoteDirNoReplaceWith(srcDir, dstDir, func(src, dst string) error {
		return unix.Renameat2(unix.AT_FDCWD, src, unix.AT_FDCWD, dst, unix.RENAME_NOREPLACE)
	})
}
