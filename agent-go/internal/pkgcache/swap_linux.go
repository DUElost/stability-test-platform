//go:build linux

package pkgcache

import "golang.org/x/sys/unix"

// exchangeDirsAtomic atomically exchanges the directories at a and b using
// renameat2 with RENAME_EXCHANGE: both paths continue to exist afterwards (a
// holds b's previous inode and b holds a's previous inode).
func exchangeDirsAtomic(a, b string) error {
	return unix.Renameat2(unix.AT_FDCWD, a, unix.AT_FDCWD, b, unix.RENAME_EXCHANGE)
}
