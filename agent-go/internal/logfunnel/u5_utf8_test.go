package logfunnel

import (
	"strings"
	"testing"
	"unicode/utf8"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"google.golang.org/protobuf/proto"
)

// U5 (#4624 §4.2 U5 #1): BuildIssueSignature / truncateSummary must truncate on UTF-8
// rune boundaries so multi-byte Chinese details never produce invalid UTF-8 and never
// break proto3 proto.Marshal.
func TestU5UTF8TruncationBoundaryPreservesProtoMarshal(t *testing.T) {
	// Byte index 120 lands inside the third byte of a 3-byte Chinese rune when a single
	// ASCII prefix shifts the rune start off the 3-byte grid: byte slicing yields invalid UTF-8.
	sigDetail := "a" + strings.Repeat("中", 80)
	sig := BuildIssueSignature(
		agentv2.DevicePlatform_DEVICE_PLATFORM_MTK, "JE", "com.example.app", sigDetail,
	)
	if !utf8.ValidString(sig) {
		t.Fatalf("BuildIssueSignature produced invalid UTF-8: %q", sig)
	}
	if maxSigRunes := len("mtk|JE|com.example.app|") + 120; utf8.RuneCountInString(sig) > maxSigRunes {
		t.Fatalf("BuildIssueSignature exceeded rune cap %d: got %d", maxSigRunes, utf8.RuneCountInString(sig))
	}
	if _, err := proto.Marshal(&agentv2.LogOccurrenceSummary{
		IssueSignature: sig,
	}); err != nil {
		t.Fatalf("proto.Marshal failed on BuildIssueSignature output: %v", err)
	}

	// Byte index 512 lands inside a 3-byte rune (1 + 3*170 + 1 bytes).
	summaryInput := "b" + strings.Repeat("日", 400)
	summary := truncateSummary(summaryInput, 512)
	if !utf8.ValidString(summary) {
		t.Fatalf("truncateSummary produced invalid UTF-8 at maxLen=512")
	}
	if got := utf8.RuneCountInString(summary); got > 512 {
		t.Fatalf("truncateSummary exceeded rune cap: got %d runes", got)
	}
	if _, err := proto.Marshal(&agentv2.LogOccurrenceSummary{
		IssueSignature: sig,
		SummaryExcerpt: summary,
	}); err != nil {
		t.Fatalf("proto.Marshal failed on truncated LogOccurrenceSummary: %v", err)
	}

	// Both fields together must also marshal cleanly under the envelope oneof.
	env := &agentv2.Envelope{
		Payload: &agentv2.Envelope_LogOccurrenceSummary{
			LogOccurrenceSummary: &agentv2.LogOccurrenceSummary{
				IssueSignature: sig,
				SummaryExcerpt: summary,
			},
		},
	}
	if _, err := proto.Marshal(env); err != nil {
		t.Fatalf("proto.Marshal failed on Envelope wrapping truncated summary: %v", err)
	}
}
