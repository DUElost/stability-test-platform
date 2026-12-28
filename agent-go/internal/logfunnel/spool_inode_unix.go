//go:build unix

package logfunnel

import (
	"io/fs"
	"syscall"
)

func regularFileInodeKey(info fs.FileInfo) (fileInodeKey, bool) {
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok || st == nil {
		return fileInodeKey{}, false
	}
	return fileInodeKey{
		dev: uint64(st.Dev),
		ino: uint64(st.Ino),
	}, true
}
