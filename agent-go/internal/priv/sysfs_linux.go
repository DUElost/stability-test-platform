//go:build linux

package priv

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode/utf8"

	"golang.org/x/sys/unix"
)

// realPath resolves symlinks similarly to Python's os.path.realpath: if a
// suffix does not exist yet, the longest existing ancestor is resolved and
// remaining components are cleanly joined.
func realPath(p string) string {
	abs, err := filepath.Abs(p)
	if err != nil {
		abs = filepath.Clean(p)
	}
	if resolved, err := filepath.EvalSymlinks(abs); err == nil {
		return resolved
	}
	var tail []string
	cur := abs
	for {
		parent := filepath.Dir(cur)
		base := filepath.Base(cur)
		if parent == cur {
			break
		}
		tail = append(tail, base)
		cur = parent
		if resolved, err := filepath.EvalSymlinks(cur); err == nil {
			parts := make([]string, 0, 1+len(tail))
			parts = append(parts, resolved)
			for i := len(tail) - 1; i >= 0; i-- {
				parts = append(parts, tail[i])
			}
			return filepath.Join(parts...)
		}
	}
	return abs
}

// IsWithin reports whether realPath(path) equals or resides inside
// realPath(parent) at path-component granularity.
func IsWithin(path, parent string) bool {
	pReal := realPath(path)
	parReal := realPath(parent)
	if pReal == parReal {
		return true
	}
	trimmed := strings.TrimRight(parReal, "/")
	return strings.HasPrefix(pReal, trimmed+"/")
}

// IsKernelUSBDevicePath checks that a resolved sysfs path lies under
// sysfsDevicesRoot and has basename == port.
func IsKernelUSBDevicePath(sysfsDevicesRoot, resolved, port string) bool {
	root := strings.TrimRight(realPath(sysfsDevicesRoot), "/")
	if !strings.HasPrefix(resolved, root+"/") {
		return false
	}
	return filepath.Base(resolved) == port
}

// IsKernelPCIDevicePath checks that a resolved sysfs path lies under
// sysfsDevicesRoot, has basename == bdf, and is an existing directory.
func IsKernelPCIDevicePath(sysfsDevicesRoot, resolved, bdf string) bool {
	if !rePCIBDF.MatchString(bdf) {
		return false
	}
	root := strings.TrimRight(realPath(sysfsDevicesRoot), "/")
	if !strings.HasPrefix(resolved, root+"/") {
		return false
	}
	if filepath.Base(resolved) != bdf {
		return false
	}
	fi, err := os.Stat(resolved)
	return err == nil && fi.IsDir()
}

// ValidateInstallDir enforces #1553: INSTALL_DIR must be a normalized absolute
// non-root path and must not overlap any forbidden system directory in either
// direction. /srv is intentionally permitted.
func ValidateInstallDir(installDir string) error {
	if !strings.HasPrefix(installDir, "/") || installDir == "/" {
		return privFail("INSTALL_DIR must be an absolute non-root path")
	}
	normalized := strings.TrimRight(installDir, "/")
	if normalized == "" || normalized != filepath.Clean(normalized) || strings.HasPrefix(normalized, "//") {
		return privFail("INSTALL_DIR must be a normalized absolute path")
	}
	for _, critical := range installDirForbiddenRoots {
		if normalized == critical ||
			strings.HasPrefix(normalized, critical+"/") ||
			strings.HasPrefix(critical, normalized+"/") {
			return privFail(
				"INSTALL_DIR must not overlap a system directory: %s vs %s "+
					"(fix-ownership chowns it recursively and apply-code rsyncs into it as root)",
				installDir, critical,
			)
		}
	}
	return nil
}

func parseKVConf(data []byte) map[string]string {
	out := make(map[string]string)
	for _, rawLine := range splitEnvLines(string(data)) {
		line := strings.TrimSpace(rawLine)
		if line == "" || strings.HasPrefix(line, "#") || !strings.Contains(line, "=") {
			continue
		}
		k, v, _ := strings.Cut(line, "=")
		out[strings.TrimSpace(k)] = strings.TrimSpace(v)
	}
	return out
}

// openConfRegularNoFollow opens path with O_NOFOLLOW|O_CLOEXEC and verifies via
// Fstat on the opened descriptor that it is a regular file (no symlink following,
// no path re-resolution between stat and read).
func openConfRegularNoFollow(path string) (int, unix.Stat_t, error) {
	var st unix.Stat_t
	fd, err := unix.Open(path, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		return -1, st, err
	}
	if err := unix.Fstat(fd, &st); err != nil {
		_ = unix.Close(fd)
		return -1, unix.Stat_t{}, err
	}
	if (st.Mode & unix.S_IFMT) != unix.S_IFREG {
		_ = unix.Close(fd)
		return -1, unix.Stat_t{}, privFail("config is not a regular file: %s", path)
	}
	return fd, st, nil
}

func rejectAnchorDrift(confPath, installDir, userName, groupName, service string) error {
	fd, _, err := openConfRegularNoFollow(confPath)
	if err != nil {
		// Only ENOENT means first bootstrap; ELOOP, EACCES, non-regular, etc. fail closed.
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return privFail("refusing bootstrap: cannot safely read existing config %s: %v", confPath, err)
	}
	defer func() { _ = unix.Close(fd) }()

	data, err := readBoundedFD(fd, MaxEnvPayloadBytes)
	if err != nil {
		return privFail("refusing bootstrap: cannot read existing config %s: %v", confPath, err)
	}
	existing := parseKVConf(data)
	wanted := []struct {
		key string
		val string
	}{
		{"INSTALL_DIR", installDir},
		{"AGENT_USER", userName},
		{"AGENT_GROUP", groupName},
		{"SERVICE_NAME", service},
	}
	var drift []string
	for _, item := range wanted {
		if cur, ok := existing[item.key]; ok && cur != item.val {
			drift = append(drift, item.key+": "+cur+" -> "+item.val)
		}
	}
	if len(drift) > 0 {
		return privFail(
			"bootstrap must not re-point an existing install (deliberate migration: "+
				"remove %s as root first): %s",
			confPath, strings.Join(drift, "; "),
		)
	}
	return nil
}

func (rt *Runtime) loadConf(path string) (*Conf, error) {
	fd, st, err := openConfRegularNoFollow(path)
	if err != nil {
		var pErr *PrivError
		if errors.As(err, &pErr) {
			return nil, pErr
		}
		return nil, privFail("config not found or cannot be opened safely: %s (%v)", path, err)
	}
	defer func() { _ = unix.Close(fd) }()

	if st.Uid != rt.ConfTrustedUID {
		return nil, privFail("config must be owned by root: %s", path)
	}
	if (st.Mode & 0o022) != 0 {
		return nil, privFail("config must not be group/other writable: %s", path)
	}
	data, err := readBoundedFD(fd, MaxEnvPayloadBytes)
	if err != nil {
		return nil, privFail("config read failed: %s (%v)", path, err)
	}
	kv := parseKVConf(data)
	for _, key := range []string{"INSTALL_DIR", "AGENT_USER", "AGENT_GROUP", "SERVICE_NAME"} {
		if kv[key] == "" {
			return nil, privFail("config missing %s: %s", key, path)
		}
	}
	if err := ValidateInstallDir(kv["INSTALL_DIR"]); err != nil {
		return nil, err
	}
	for _, key := range []string{"AGENT_USER", "AGENT_GROUP", "SERVICE_NAME"} {
		if !isValidName(kv[key]) {
			return nil, privFail("config %s has invalid characters", key)
		}
	}
	return &Conf{
		InstallDir:  kv["INSTALL_DIR"],
		AgentUser:   kv["AGENT_USER"],
		AgentGroup:  kv["AGENT_GROUP"],
		ServiceName: kv["SERVICE_NAME"],
	}, nil
}

// openDirectory walks path component-by-component using O_NOFOLLOW |
// O_DIRECTORY | O_CLOEXEC so no symlink is ever traversed in mutable trees.
func openDirectory(path string, baseFD int, create bool) (int, error) {
	const flags = unix.O_RDONLY | unix.O_DIRECTORY | unix.O_NOFOLLOW | unix.O_CLOEXEC
	start := "."
	if filepath.IsAbs(path) {
		start = "/"
		baseFD = unix.AT_FDCWD
	}
	fd, err := unix.Openat(baseFD, start, flags, 0)
	if err != nil {
		return -1, err
	}
	for _, component := range strings.Split(path, "/") {
		if component == "" || component == "." {
			continue
		}
		if component == ".." {
			_ = unix.Close(fd)
			return -1, privFail("parent traversal is not allowed")
		}
		if create {
			if mkErr := unix.Mkdirat(fd, component, 0o755); mkErr != nil && !errors.Is(mkErr, unix.EEXIST) {
				_ = unix.Close(fd)
				return -1, mkErr
			}
		}
		child, openErr := unix.Openat(fd, component, flags, 0)
		_ = unix.Close(fd)
		if openErr != nil {
			return -1, openErr
		}
		fd = child
	}
	return fd, nil
}

func withTargetDirectory(conf *Conf, child string, create bool, fn func(dirFD int) error) error {
	fd, err := openDirectory(conf.InstallDir, unix.AT_FDCWD, false)
	if err != nil {
		return privFail("cannot open target directory %s: %v", conf.InstallDir, err)
	}
	if child != "" {
		childFD, childErr := openDirectory(child, fd, create)
		_ = unix.Close(fd)
		if childErr != nil {
			return privFail("cannot open target subdirectory %s: %v", child, childErr)
		}
		fd = childFD
	}
	defer func() { _ = unix.Close(fd) }()
	return fn(fd)
}

func randomHex16() (string, error) {
	var buf [16]byte
	if _, err := rand.Read(buf[:]); err != nil {
		return "", err
	}
	return hex.EncodeToString(buf[:]), nil
}

func writeAllFD(fd int, data []byte) error {
	for len(data) > 0 {
		n, err := unix.Write(fd, data)
		if err != nil {
			if errors.Is(err, unix.EINTR) {
				continue
			}
			return err
		}
		data = data[n:]
	}
	return nil
}

func atomicWriteAt(
	dirFD int,
	name string,
	body []byte,
	mode uint32,
	ownerUID, ownerGID *uint32,
	prefix string,
	doFsync bool,
) error {
	suffix, err := randomHex16()
	if err != nil {
		return err
	}
	tmpName := prefix + suffix
	fd, err := unix.Openat(
		dirFD,
		tmpName,
		unix.O_WRONLY|unix.O_CREAT|unix.O_EXCL|unix.O_NOFOLLOW|unix.O_CLOEXEC,
		0o600,
	)
	if err != nil {
		return err
	}
	cleanup := true
	defer func() {
		if cleanup {
			_ = unix.Unlinkat(dirFD, tmpName, 0)
		}
	}()

	writeErr := func() error {
		defer func() { _ = unix.Close(fd) }()
		if err := writeAllFD(fd, body); err != nil {
			return err
		}
		if ownerUID != nil && ownerGID != nil {
			if err := unix.Fchown(fd, int(*ownerUID), int(*ownerGID)); err != nil {
				return err
			}
		}
		if err := unix.Fchmod(fd, mode&0o777); err != nil {
			return err
		}
		if doFsync {
			if err := unix.Fsync(fd); err != nil {
				return err
			}
		}
		return nil
	}()
	if writeErr != nil {
		return writeErr
	}
	if err := unix.Renameat(dirFD, tmpName, dirFD, name); err != nil {
		return err
	}
	cleanup = false
	if doFsync {
		_ = unix.Fsync(dirFD)
	}
	return nil
}

func atomicWrite(path string, body []byte, mode uint32) error {
	dir := filepath.Dir(path)
	if dir == "" {
		dir = "."
	}
	dirFD, err := openDirectory(dir, unix.AT_FDCWD, false)
	if err != nil {
		return err
	}
	defer func() { _ = unix.Close(dirFD) }()
	return atomicWriteAt(dirFD, filepath.Base(path), body, mode, nil, nil, ".stp-priv-", false)
}

func readBoundedFD(fd int, limit int) ([]byte, error) {
	var out bytes.Buffer
	buf := make([]byte, 32*1024)
	for {
		n, err := unix.Read(fd, buf)
		if n > 0 {
			if out.Len()+n > limit {
				return nil, privFail("input too large")
			}
			out.Write(buf[:n])
		}
		if err != nil {
			if errors.Is(err, unix.EINTR) {
				continue
			}
			return nil, err
		}
		if n == 0 {
			break
		}
	}
	return out.Bytes(), nil
}

func readRegularAt(dirFD int, name string, limit int, ownerUID *uint32) ([]byte, unix.Stat_t, error) {
	var emptySt unix.Stat_t
	fd, err := unix.Openat(dirFD, name, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK|unix.O_CLOEXEC, 0)
	if err != nil {
		return nil, emptySt, err
	}
	defer func() { _ = unix.Close(fd) }()

	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		return nil, emptySt, err
	}
	if (st.Mode & unix.S_IFMT) != unix.S_IFREG {
		return nil, emptySt, privFail("input must be a regular file")
	}
	if ownerUID != nil && st.Uid != *ownerUID {
		return nil, emptySt, privFail("input must be owned by the calling user")
	}
	if st.Size > int64(limit) {
		return nil, emptySt, privFail("input too large")
	}
	data, err := readBoundedFD(fd, limit)
	if err != nil {
		return nil, emptySt, err
	}
	if !utf8.Valid(data) {
		return nil, emptySt, privFail("input is not valid UTF-8")
	}
	return data, st, nil
}

// readSysfsAttr reads a sysfs attribute file via O_NOFOLLOW without checking
// st_size (sysfs always reports PAGE_SIZE=4096 regardless of content length,
// #2160).
func readSysfsAttr(dirFD int, name string, limit int) (string, error) {
	fd, err := unix.Openat(dirFD, name, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		return "", err
	}
	defer func() { _ = unix.Close(fd) }()

	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		return "", err
	}
	if (st.Mode & unix.S_IFMT) != unix.S_IFREG {
		return "", privFail("sysfs attribute must be a regular file: %s", name)
	}
	var out bytes.Buffer
	buf := make([]byte, 4096)
	for {
		n, rErr := unix.Read(fd, buf)
		if n > 0 {
			if out.Len()+n > limit {
				return "", privFail("sysfs attribute too large: %s", name)
			}
			out.Write(buf[:n])
		}
		if rErr != nil {
			if errors.Is(rErr, unix.EINTR) {
				continue
			}
			return "", rErr
		}
		if n == 0 {
			break
		}
	}
	if out.Len() == 0 {
		return "", privFail("sysfs attribute is empty: %s", name)
	}
	if !utf8.Valid(out.Bytes()) {
		return "", privFail("sysfs attribute is not valid UTF-8: %s", name)
	}
	return out.String(), nil
}

// writeSysfsAttrAt writes a single payload to a regular sysfs attribute file
// under dirFD using O_WRONLY | O_NOFOLLOW. ELOOP maps to PrivError (exit 2).
func writeSysfsAttrAt(dirFD int, name string, payload string) error {
	fd, err := unix.Openat(dirFD, name, unix.O_WRONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		if errors.Is(err, unix.ELOOP) {
			return privFail("sysfs attribute %s must not be a symlink: %v", name, err)
		}
		return err
	}
	defer func() { _ = unix.Close(fd) }()

	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		return err
	}
	if (st.Mode & unix.S_IFMT) != unix.S_IFREG {
		return privFail("sysfs attribute %s must be a regular file", name)
	}
	return writeAllFD(fd, []byte(payload))
}

// listDirNamesAt returns sorted entry names (excluding "." and "..") from an
// already-opened directory fd without re-resolving any path.
func listDirNamesAt(dirFD int) ([]string, error) {
	dupFD, err := unix.FcntlInt(uintptr(dirFD), unix.F_DUPFD_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	f := os.NewFile(uintptr(dupFD), "dir")
	defer func() { _ = f.Close() }()
	if _, err := unix.Seek(dupFD, 0, io.SeekStart); err != nil {
		return nil, err
	}
	names, err := f.Readdirnames(-1)
	if err != nil {
		return nil, err
	}
	sort.Strings(names)
	return names, nil
}

// fwalkChownNoFollow recursively updates ownership under dirFD (bottom-up)
// without ever following symlinks, mirroring os.fwalk(..., follow_symlinks=False)
// + os.chown(..., follow_symlinks=False) + os.fchown(directory_fd).
func fwalkChownNoFollow(dirFD int, uid, gid uint32) error {
	names, err := listDirNamesAt(dirFD)
	if err != nil {
		return err
	}
	for _, name := range names {
		var st unix.Stat_t
		if err := unix.Fstatat(dirFD, name, &st, unix.AT_SYMLINK_NOFOLLOW); err != nil {
			return err
		}
		if (st.Mode & unix.S_IFMT) == unix.S_IFDIR {
			childFD, err := unix.Openat(
				dirFD, name,
				unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0,
			)
			if err != nil {
				return err
			}
			walkErr := fwalkChownNoFollow(childFD, uid, gid)
			_ = unix.Close(childFD)
			if walkErr != nil {
				return walkErr
			}
		}
		if err := unix.Fchownat(dirFD, name, int(uid), int(gid), unix.AT_SYMLINK_NOFOLLOW); err != nil {
			return err
		}
	}
	return unix.Fchown(dirFD, int(uid), int(gid))
}

func lexists(path string) bool {
	var st unix.Stat_t
	return unix.Lstat(path, &st) == nil
}

func isRegularOrResolvedFile(path string) bool {
	fi, err := os.Stat(path)
	return err == nil && fi.Mode().IsRegular()
}

func isDir(path string) bool {
	fi, err := os.Stat(path)
	return err == nil && fi.IsDir()
}

// defaultRunCmd executes an external binary directly (never via a shell), with
// optional clean env, bounded timeout + process-group kill, ExtraFiles, and
// optional privilege drop via SysProcAttr.Credential.
func defaultRunCmd(spec CmdSpec) CmdResult {
	if len(spec.Argv) == 0 {
		return CmdResult{ExitCode: -1, ExecErr: errors.New("empty argv")}
	}
	ctx := context.Background()
	var cancel context.CancelFunc
	if spec.Timeout > 0 {
		ctx, cancel = context.WithTimeout(ctx, spec.Timeout)
		defer cancel()
	}
	cmd := exec.Command(spec.Argv[0], spec.Argv[1:]...)
	if spec.Env != nil {
		cmd.Env = spec.Env
	}
	if len(spec.ExtraFiles) > 0 {
		cmd.ExtraFiles = spec.ExtraFiles
	}
	sysAttr := &syscall.SysProcAttr{Setpgid: true}
	if spec.DropUID != nil && spec.DropGID != nil {
		sysAttr.Credential = &syscall.Credential{
			Uid:    *spec.DropUID,
			Gid:    *spec.DropGID,
			Groups: spec.DropGroups,
		}
	}
	cmd.SysProcAttr = sysAttr
	cmd.WaitDelay = 500 * time.Millisecond

	var stdoutBuf, stderrBuf bytes.Buffer
	cmd.Stdout = &stdoutBuf
	cmd.Stderr = &stderrBuf

	if err := cmd.Start(); err != nil {
		return CmdResult{ExitCode: -1, ExecErr: err}
	}

	done := make(chan error, 1)
	go func() {
		done <- cmd.Wait()
	}()

	var waitErr error
	timedOut := false
	select {
	case waitErr = <-done:
	case <-ctx.Done():
		timedOut = true
		if cmd.Process != nil && cmd.Process.Pid > 0 {
			_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		}
		waitErr = <-done
	}

	if timedOut {
		return CmdResult{
			ExitCode: 124,
			Stdout:   stdoutBuf.String(),
			Stderr:   stderrBuf.String(),
			TimedOut: true,
		}
	}
	if waitErr != nil {
		var exitErr *exec.ExitError
		if errors.As(waitErr, &exitErr) {
			return CmdResult{
				ExitCode: exitErr.ExitCode(),
				Stdout:   stdoutBuf.String(),
				Stderr:   stderrBuf.String(),
			}
		}
		return CmdResult{
			ExitCode: -1,
			Stdout:   stdoutBuf.String(),
			Stderr:   stderrBuf.String(),
			ExecErr:  waitErr,
		}
	}
	return CmdResult{
		ExitCode: 0,
		Stdout:   stdoutBuf.String(),
		Stderr:   stderrBuf.String(),
	}
}

// defaultRunKernelLog executes journalctl with clean KernelLogEnv, hard
// timeout, and hard maxBytes cap. If exceeded, timed out, or rc!=0, ZERO
// partial stdout is returned.
func defaultRunKernelLog(argv []string, timeout time.Duration, maxBytes int) KernelLogResult {
	if len(argv) == 0 {
		return KernelLogResult{Status: "failed", Detail: "empty argv"}
	}
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.Env = append([]string(nil), KernelLogEnv...)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.WaitDelay = 500 * time.Millisecond

	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		return KernelLogResult{Status: "failed", Detail: "cannot open stdout pipe: " + err.Error()}
	}
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		return KernelLogResult{Status: "failed", Detail: "cannot open stderr pipe: " + err.Error()}
	}
	if err := cmd.Start(); err != nil {
		return KernelLogResult{Status: "failed", Detail: "cannot exec " + argv[0] + ": " + err.Error()}
	}

	var stderrBuf bytes.Buffer
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		_, _ = io.Copy(&stderrBuf, io.LimitReader(stderrPipe, 8192))
		_, _ = io.Copy(io.Discard, stderrPipe)
	}()

	type readOutcome struct {
		status string
		data   []byte
	}
	readCh := make(chan readOutcome, 1)
	go func() {
		var out bytes.Buffer
		buf := make([]byte, 64*1024)
		for {
			n, rErr := stdoutPipe.Read(buf)
			if n > 0 {
				if out.Len()+n > maxBytes {
					if cmd.Process != nil && cmd.Process.Pid > 0 {
						_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
					}
					readCh <- readOutcome{status: "truncated"}
					return
				}
				out.Write(buf[:n])
			}
			if rErr != nil {
				if errors.Is(rErr, io.EOF) {
					readCh <- readOutcome{status: "ok", data: out.Bytes()}
					return
				}
				readCh <- readOutcome{status: "failed"}
				return
			}
		}
	}()

	timer := time.NewTimer(timeout)
	defer timer.Stop()

	var outcome readOutcome
	select {
	case outcome = <-readCh:
	case <-timer.C:
		if cmd.Process != nil && cmd.Process.Pid > 0 {
			_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		}
		outcome = readOutcome{status: "timeout"}
		// Drain reader goroutine so cmd.Wait completes promptly.
		<-readCh
	}

	wg.Wait()
	waitErr := cmd.Wait()
	errText := strings.TrimSpace(stderrBuf.String())

	if outcome.status != "ok" {
		return KernelLogResult{Status: outcome.status, Detail: errText}
	}
	if waitErr != nil {
		rc := -1
		var exitErr *exec.ExitError
		if errors.As(waitErr, &exitErr) {
			rc = exitErr.ExitCode()
		}
		return KernelLogResult{
			Status: "failed",
			Detail: "rc=" + itoa(rc) + " " + truncatePrefix(errText, 300),
		}
	}
	return KernelLogResult{Status: "ok", Output: outcome.data}
}

func itoa(v int) string {
	if v == 0 {
		return "0"
	}
	neg := v < 0
	if neg {
		v = -v
	}
	var digits [20]byte
	i := len(digits)
	for v > 0 {
		i--
		digits[i] = byte('0' + v%10)
		v /= 10
	}
	if neg {
		i--
		digits[i] = '-'
	}
	return string(digits[i:])
}
