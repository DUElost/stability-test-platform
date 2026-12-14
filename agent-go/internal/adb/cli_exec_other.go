//go:build !unix

package adb

import (
	"os/exec"
	"time"
)

func configureCLIExecProcessGroup(cmd *exec.Cmd) {
	cmd.WaitDelay = 500 * time.Millisecond
}
