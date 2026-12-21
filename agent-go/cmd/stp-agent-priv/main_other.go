//go:build !linux

package main

import (
	"fmt"
	"os"
)

func main() {
	fmt.Fprintln(os.Stderr, "STP_AGENT_PRIV_ERROR: stp-agent-priv is supported on Linux hosts only")
	os.Exit(2)
}
