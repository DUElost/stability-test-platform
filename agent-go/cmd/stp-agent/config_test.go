package main

import (
	"bytes"
	"testing"
)

func TestParseConfigLogFunnelEnabledDefaultFalse(t *testing.T) {
	cfgDefault, err := ParseConfig(nil, func(string) string { return "" }, &bytes.Buffer{})
	if err != nil {
		t.Fatalf("ParseConfig(empty env): %v", err)
	}
	if cfgDefault.LogFunnelEnabled {
		t.Fatalf("expected LogFunnelEnabled default to be false, got true")
	}

	cfgExplicitTrue, err := ParseConfig(nil, func(k string) string {
		if k == "STP_LOG_FUNNEL_ENABLED" {
			return "1"
		}
		return ""
	}, &bytes.Buffer{})
	if err != nil {
		t.Fatalf("ParseConfig(STP_LOG_FUNNEL_ENABLED=1): %v", err)
	}
	if !cfgExplicitTrue.LogFunnelEnabled {
		t.Fatalf("expected LogFunnelEnabled=true when STP_LOG_FUNNEL_ENABLED=1, got false")
	}

	cfgExplicitFalse, err := ParseConfig(nil, func(k string) string {
		if k == "STP_LOG_FUNNEL_ENABLED" {
			return "false"
		}
		return ""
	}, &bytes.Buffer{})
	if err != nil {
		t.Fatalf("ParseConfig(STP_LOG_FUNNEL_ENABLED=false): %v", err)
	}
	if cfgExplicitFalse.LogFunnelEnabled {
		t.Fatalf("expected LogFunnelEnabled=false when STP_LOG_FUNNEL_ENABLED=false, got true")
	}

	cfgFlagOverride, err := ParseConfig([]string{"--log-funnel"}, func(k string) string {
		if k == "STP_LOG_FUNNEL_ENABLED" {
			return "0"
		}
		return ""
	}, &bytes.Buffer{})
	if err != nil {
		t.Fatalf("ParseConfig(--log-funnel): %v", err)
	}
	if !cfgFlagOverride.LogFunnelEnabled {
		t.Fatalf("expected LogFunnelEnabled=true when --log-funnel flag is set, got false")
	}
}
