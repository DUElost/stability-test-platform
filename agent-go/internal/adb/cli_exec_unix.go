//go:build unix

package adb

import (
	"os/exec"
	"syscall"
	"time"
)

func configureCLIExecProcessGroup(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error {
		if cmd.Process == nil {
			return nil
		}
		// Kill the entire process group so grandchildren inheriting stdout/stderr
		// pipes cannot keep cmd.Run() blocked past context cancellation.
		return syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
	}
	cmd.WaitDelay = 500 * time.Millisecond
}
