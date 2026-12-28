//go:build !unix

package logfunnel

import "io/fs"

func regularFileInodeKey(_ fs.FileInfo) (fileInodeKey, bool) {
	return fileInodeKey{}, false
}
