//go:build !linux

package pkgcache

import "syscall"

// exchangeDirsAtomic is unavailable on non-Linux platforms. Returning ENOSYS
// directs atomicSwapDirWith onto its safe backup-swap fallback branch.
func exchangeDirsAtomic(_, _ string) error {
	return syscall.ENOSYS
}
