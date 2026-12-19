package main

import (
	"bytes"
	"context"
	"strings"
	"testing"
)

func TestCLIModFlags(t *testing.T) {
	var out, errBuf bytes.Buffer
	if rc := run(context.Background(), []string{"--version"}, &out, &errBuf); rc != 0 {
		t.Fatalf("--version rc=%d stderr=%s", rc, errBuf.String())
	}
	if !strings.Contains(out.String(), "stp-exporter") {
		t.Fatalf("unexpected --version output: %q", out.String())
	}

	// Missing --export-root must fail closed with exit code 2.
	out.Reset()
	errBuf.Reset()
	t.Setenv("STP_EXPORT_ROOT", "")
	if rc := run(context.Background(), []string{}, &out, &errBuf); rc != 2 {
		t.Fatalf("missing export-root expected rc=2, got %d (%s)", rc, errBuf.String())
	}
}
