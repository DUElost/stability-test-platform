package logfunnel

import (
	"os"
	"path/filepath"
	"testing"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

func TestParseDBHistoryLineMTKSystemAndVendor(t *testing.T) {
	sysLine := "/data/aee_exp/db.01.JE,Java (JE),0,0,0,0,0,0,com.android.camera2:remote,2026-12-17 10:00:01"
	ent, ok := ParseDBHistoryLine(sysLine, AEETypeSystem)
	if !ok {
		t.Fatalf("expected valid system db_history entry")
	}
	if ent.EventDirName != "db.01.JE" || ent.EventSubtype != "JE" || ent.EventType != "CRASH" || ent.PackageName != "com.android.camera2" {
		t.Fatalf("unexpected parsed system entry: %+v", ent)
	}

	// Vendor filter MUST reject androidboot.bootreason= noise and non-vendor paths.
	if _, ok := ParseDBHistoryLine("androidboot.bootreason=reboot,normal", AEETypeVendor); ok {
		t.Fatalf("expected androidboot.bootreason line to be skipped")
	}
	if _, ok := ParseDBHistoryLine(sysLine, AEETypeVendor); ok {
		t.Fatalf("expected non-/data/vendor/aee_exp path to be rejected for vendor_aee_exp")
	}

	venLine := "/data/vendor/aee_exp/db.02.KE,Kernel (KE),0,0,0,0,0,0,kernel,2026-12-17 10:01:00"
	vent, ok := ParseDBHistoryLine(venLine, AEETypeVendor)
	if !ok {
		t.Fatalf("expected valid vendor db_history entry")
	}
	if vent.EventDirName != "db.02.KE" || vent.EventSubtype != "KE" {
		t.Fatalf("unexpected vendor entry: %+v", vent)
	}

	// Reject traversal db_path.
	badLine := "/data/aee_exp/../etc/db.bad,ANR,0,0,0,0,0,0,com.foo,2026-12-17 10:00:00"
	if _, ok := ParseDBHistoryLine(badLine, AEETypeSystem); ok {
		t.Fatalf("expected traversal db_path to be rejected")
	}
}

func TestParseMTKEventDirZZInternalAndExpMainFallback(t *testing.T) {
	// 1. ZZ_INTERNAL primary with vendor typo "Externel (EE)" + modem/scp/combo detection.
	dirEE := t.TempDir()
	if err := os.WriteFile(filepath.Join(dirEE, "ZZ_INTERNAL"), []byte("Externel (EE),1,2,3,4,5,6,md1_modem_assert"), 0o600); err != nil {
		t.Fatal(err)
	}
	metaEE := ParseMTKEventDir(dirEE)
	if metaEE.EventSubtype != "Modem EE" || metaEE.PackageName != "modem" {
		t.Fatalf("unexpected Externel (EE) metadata: %+v", metaEE)
	}

	// 2. ZZ_INTERNAL with KE at ... -> PROCESS_KE and :suffix stripping.
	dirKE := t.TempDir()
	if err := os.WriteFile(filepath.Join(dirKE, "ZZ_INTERNAL"), []byte("Kernel (KE),1,2,3,4,5,6,KE at 0xffffffc01234"), 0o600); err != nil {
		t.Fatal(err)
	}
	metaKE := ParseMTKEventDir(dirKE)
	if metaKE.EventSubtype != "KE" || metaKE.PackageName != "PROCESS_KE" {
		t.Fatalf("unexpected KE metadata: %+v", metaKE)
	}

	// 3. __exp_main.txt fallback when ZZ_INTERNAL is absent, including android -> android_framework.
	dirFB := t.TempDir()
	expMain := "Defect Class: ANR\nException Type: ANR\nProcess: android:ui\n"
	if err := os.WriteFile(filepath.Join(dirFB, "__exp_main.txt"), []byte(expMain), 0o600); err != nil {
		t.Fatal(err)
	}
	metaFB := ParseMTKEventDir(dirFB)
	if metaFB.EventSubtype != "ANR" || metaFB.PackageName != "android_framework" {
		t.Fatalf("unexpected __exp_main.txt fallback metadata: %+v", metaFB)
	}
}

func TestFoldUnieventInfoUnisocNormalbootAndDuplicateKeys(t *testing.T) {
	// 1. Real UNISOC JE JSONL (A header + B meta + C occurrence).
	jeJSONL := `{"sn":"MSW0001","software_version":"P532AA-V160","soc_model":"UMS9632"}
{"event_id":"103000004","event_type":"FAULT","event_level":"GENERAL","event_name":"Java Crash"}
{"kick_datetime":"2026-12-17_10:05:00.123","event_time":1797473100123,"pid":"23847","proc":"com.android.camera2:bg","tag":"system_app_crash"}
`
	je := FoldUnieventInfo(jeJSONL, "JE.103000004")
	if !je.Reportable {
		t.Fatalf("expected JE occurrence to be reportable")
	}
	if je.PackageName != "com.android.camera2" || je.SoftwareVersion != "P532AA-V160" || je.OccurredAtMs != 1797473100123 {
		t.Fatalf("unexpected JE folded metadata: %+v", je)
	}

	// 2. #2083: Reboot directory with ONLY normalboot C-lines MUST NOT be reportable!
	normalReboot := `{"sn":"MSW0001","software_version":"P532AA-V160"}
{"event_id":"103000002","event_name":"Boot Category"}
{"kick_datetime":"2026-12-17_10:00:00.000","reboot_reason":"normalboot"}
{"kick_datetime":"2026-12-17_10:01:00.000","reboot_reason":"reboot into normal mode"}
`
	nr := FoldUnieventInfo(normalReboot, "Reboot.103000002")
	if nr.Reportable {
		t.Fatalf("#2083 regression: normalboot-only Reboot event MUST be dropped, got %+v", nr)
	}

	// 3. Duplicate reboot_reason keys in a SINGLE JSON line: primary abnormal cause MUST NOT be overwritten
	//    by trailing generic "reboot due to sysdump finish" (mirrors Python object_pairs_hook).
	dupAbnormal := `{"event_id":"103000009","event_name":"Boot Category"}
{"kick_datetime":"2026-12-17_10:08:00.000","reboot_reason":"ap_watchdog","reboot_reason":"reboot due to sysdump finish"}
`
	ab := FoldUnieventInfo(dupAbnormal, "Reboot.103000009")
	if !ab.Reportable {
		t.Fatalf("expected ap_watchdog reboot to be reportable")
	}
	if ab.EventSubtype != "Reboot" || ab.RebootReason != "ap_watchdog" {
		t.Fatalf("expected primary reboot_reason=ap_watchdog, got %+v", ab)
	}
	if gotRisk := ClassifyRiskLevel(ab.EventSubtype, ab.EventName, ab.RebootReason); gotRisk != agentv2.RiskLevel_RISK_LEVEL_S {
		t.Fatalf("expected ap_watchdog reboot to classify as RISK_LEVEL_S, got %v", gotRisk)
	}

	// 4. Minidump file_path prevents normalboot false drop.
	minidumpReboot := `{"kick_datetime":"2026-12-17_10:09:00.000","reboot_reason":"normal","file_path":["/data/ylog/minidump_01.bin"]}`
	md := FoldUnieventInfo(minidumpReboot, "Reboot.103000010")
	if !md.Reportable {
		t.Fatalf("expected reboot with minidump artifact to remain reportable")
	}
}

func TestClassifyRiskLevelParity(t *testing.T) {
	cases := []struct {
		subtype string
		raw     string
		detail  string
		want    agentv2.RiskLevel
	}{
		{"SWT", "", "", agentv2.RiskLevel_RISK_LEVEL_S},
		{"KE", "", "", agentv2.RiskLevel_RISK_LEVEL_S},
		{"Fatal NE", "", "", agentv2.RiskLevel_RISK_LEVEL_S},
		{"HWT", "", "", agentv2.RiskLevel_RISK_LEVEL_S},
		{"Modem EE", "", "", agentv2.RiskLevel_RISK_LEVEL_S},
		{"Assert", "", "", agentv2.RiskLevel_RISK_LEVEL_S},
		{"JE", "", "", agentv2.RiskLevel_RISK_LEVEL_B},
		{"NE", "", "", agentv2.RiskLevel_RISK_LEVEL_B},
		{"ANR", "", "", agentv2.RiskLevel_RISK_LEVEL_B},
		{"Kernel API Dump", "", "", agentv2.RiskLevel_RISK_LEVEL_B},
	}
	for _, tc := range cases {
		if got := ClassifyRiskLevel(tc.subtype, tc.raw, tc.detail); got != tc.want {
			t.Errorf("ClassifyRiskLevel(%q, %q, %q) = %v, want %v", tc.subtype, tc.raw, tc.detail, got, tc.want)
		}
	}
}
