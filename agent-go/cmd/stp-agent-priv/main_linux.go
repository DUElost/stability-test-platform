//go:build linux

// Command stp-agent-priv is the V2 zero-CGo static Go privilege-boundary
// wrapper for STP Agent hosts (ADR-0075 D3 / ADR-0037 D1-D10).
package main

import (
	"os"

	"github.com/DUElost/stability-test-platform/agent-go/internal/priv"
)

func main() {
	os.Exit(priv.Run(priv.DefaultRuntime(), os.Args[1:]))
}
