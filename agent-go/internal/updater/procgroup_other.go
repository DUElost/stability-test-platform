//go:build windows

package updater

import (
	"os"
	"os/exec"
)

func configureSupervisorChild(_ *exec.Cmd) {}

func signalChildGroup(pid int, _ bool) {
	if pid <= 0 {
		return
	}
	if p, err := os.FindProcess(pid); err == nil {
		_ = p.Kill()
	}
}
