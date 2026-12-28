//go:build !linux

package exporter

// promoteDirNoReplace falls back on non-Linux platforms to an Lstat fail-closed
// guard followed by os.Rename.
func promoteDirNoReplace(srcDir, dstDir string) error {
	return promoteDirNoReplaceFallback(srcDir, dstDir)
}
