//go:build !windows

package updater

import (
	"os/exec"
	"syscall"
)

func configureSupervisorChild(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
}

func signalChildGroup(pid int, term bool) {
	if pid <= 0 {
		return
	}
	sig := syscall.SIGKILL
	if term {
		sig = syscall.SIGTERM
	}
	_ = syscall.Kill(-pid, sig)
}
