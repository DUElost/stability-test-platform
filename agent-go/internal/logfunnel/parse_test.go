package logfunnel

import (
	"os"
	"path/filepath"
	"testing"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

func TestComputeOccurrenceKeyPythonParityAndCollisionResistance(t *testing.T) {
	// Golden SHA-256 vectors computed directly from backend/agent/contracts/occurrence_key.py
	// to prove bit-for-bit cross-language parity (ADR-0062 §3 / R2).
	cases := []struct {
		name     string
		platform agentv2.DevicePlatform
		serial   string
		dbPath   string
		rawTS    string
		rawType  string
		want     string
	}{
		{
			name:     "mtk_sys_slot1",
			platform: agentv2.DevicePlatform_DEVICE_PLATFORM_MTK,
			serial:   "SER-A",
			dbPath:   "/data/aee_exp/db.01.JE",
			rawTS:    "2026-12-17 10:00:01",
			rawType:  "Java (JE)",
			want:     "f3e7f292bfb8c41c0d04011af4737aff44e93c94b73f4317010c19ed65f3faf0",
		},
		{
			name:     "mtk_sys_slot1_wrapped_later",
			platform: agentv2.DevicePlatform_DEVICE_PLATFORM_MTK,
			serial:   "SER-A",
			dbPath:   "/data/aee_exp/db.01.JE",
			rawTS:    "2026-12-17 14:00:01",
			rawType:  "Java (JE)",
			want:     "c75f564c5774a807486119ec8de7b292848389746480681c796fd96a921dd419",
		},
		{
			name:     "mtk_vendor_slot1_same_basename",
			platform: agentv2.DevicePlatform_DEVICE_PLATFORM_MTK,
			serial:   "SER-A",
			dbPath:   "/data/vendor/aee_exp/db.01.JE",
			rawTS:    "2026-12-17 10:00:01",
			rawType:  "Java (JE)",
			want:     "239bcff797ffc3c3cf760687cb1059b95a314ae074b962da7d391ccda921a1ea",
		},
		{
			name:     "unisoc_reused_dir_occ",
			platform: agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC,
			serial:   "UNI-01",
			dbPath:   "/data/ylog/uniview_exception/JE.103000004",
			rawTS:    "2026-12-17_12:01:00",
			rawType:  "Java Crash",
			want:     "651fc7c034fe11bed81641b9ca87a17763305561d2a64916562ba2247747f4a7",
		},
		{
			name:     "unicode_raw_event_type_rune_len_parity",
			platform: agentv2.DevicePlatform_DEVICE_PLATFORM_MTK,
			serial:   "SER-U",
			dbPath:   "/data/aee_exp/db.09",
			rawTS:    "2026-12-17 15:00:00",
			rawType:  "其他",
			want:     "4432b69f9ab86dff73a16defd37fe3996ae98d108a7f105d807a86da0aafafc1",
		},
		{
			name:     "missing_timestamp_fail_open_empty",
			platform: agentv2.DevicePlatform_DEVICE_PLATFORM_MTK,
			serial:   "SER-A",
			dbPath:   "/data/aee_exp/db.01.JE",
			rawTS:    "",
			rawType:  "Java (JE)",
			want:     "",
		},
	}

	seen := map[string]string{}
	for _, tc := range cases {
		got := ComputeOccurrenceKey(tc.platform, tc.serial, tc.dbPath, tc.rawTS, tc.rawType)
		if got != tc.want {
			t.Errorf("%s: ComputeOccurrenceKey = %q, want %q", tc.name, got, tc.want)
		}
		if got != "" {
			if prev, dup := seen[got]; dup {
				t.Errorf("%s collided with %s on key %s", tc.name, prev, got)
			}
			seen[got] = tc.name
		}
	}
}

func TestParseDBHistoryLineMTKSystemAndVendor(t *testing.T) {
	sysLine := "/data/aee_exp/db.01.JE,Java (JE),0,0,0,0,0,0,com.android.camera2:remote,2026-12-17 10:00:01"
	ent, ok := ParseDBHistoryLine(sysLine, AEETypeSystem)
	if !ok {
		t.Fatalf("expected valid system db_history entry")
	}
	if ent.EventDirName != "db.01.JE" || ent.EventSubtype != "JE" || ent.EventType != "CRASH" || ent.PackageName != "com.android.camera2" {
		t.Fatalf("unexpected parsed system entry: %+v", ent)
	}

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

	badLine := "/data/aee_exp/../etc/db.bad,ANR,0,0,0,0,0,0,com.foo,2026-12-17 10:00:00"
	if _, ok := ParseDBHistoryLine(badLine, AEETypeSystem); ok {
		t.Fatalf("expected traversal db_path to be rejected")
	}
}

func TestParseMTKEventDirZZInternalAndExpMainFallback(t *testing.T) {
	// 1. N5 parity: ZZ_INTERNAL with vendor typo "Externel (EE)" + scp sets package_name="scp"
	//    without fabricating "Modem EE" (matches backend/agent/contracts/aee_metadata.py:168-170).
	dirSCP := t.TempDir()
	if err := os.WriteFile(filepath.Join(dirSCP, "ZZ_INTERNAL"), []byte("Externel (EE),1,2,3,4,5,6,scp_tiny_assert"), 0o600); err != nil {
		t.Fatal(err)
	}
	metaSCP := ParseMTKEventDir(dirSCP)
	if metaSCP.EventSubtype != "" || metaSCP.PackageName != "scp" {
		t.Fatalf("N5 parity mismatch for Externel (EE)+scp: %+v", metaSCP)
	}

	// 2. ZZ_INTERNAL with KE at ... -> PROCESS_KE.
	dirKE := t.TempDir()
	if err := os.WriteFile(filepath.Join(dirKE, "ZZ_INTERNAL"), []byte("Kernel (KE),1,2,3,4,5,6,KE at 0xffffffc01234"), 0o600); err != nil {
		t.Fatal(err)
	}
	metaKE := ParseMTKEventDir(dirKE)
	if metaKE.EventSubtype != "KE" || metaKE.PackageName != "PROCESS_KE" {
		t.Fatalf("unexpected KE metadata: %+v", metaKE)
	}

	// 3. __exp_main.txt fallback: android -> android_framework, and Current Executing Process
	//    lookahead strictly bounded to next 3 lines (N5).
	dirFB := t.TempDir()
	expMain := "Defect Class: ANR\nException Type: ANR\nProcess: android:ui\n"
	if err := os.WriteFile(filepath.Join(dirFB, "__exp_main.txt"), []byte(expMain), 0o600); err != nil {
		t.Fatal(err)
	}
	metaFB := ParseMTKEventDir(dirFB)
	if metaFB.EventSubtype != "ANR" || metaFB.PackageName != "android_framework" {
		t.Fatalf("unexpected __exp_main.txt fallback metadata: %+v", metaFB)
	}

	dirLookahead := t.TempDir()
	expMainFar := "Defect Class: Java (JE)\nCurrent Executing Process:\n\n\n\ncom.far.unrelated\n"
	if err := os.WriteFile(filepath.Join(dirLookahead, "__exp_main.txt"), []byte(expMainFar), 0o600); err != nil {
		t.Fatal(err)
	}
	metaFar := ParseMTKEventDir(dirLookahead)
	if metaFar.PackageName != "" {
		t.Fatalf("N5 lookahead exceeded 3 lines and captured unrelated token: %+v", metaFar)
	}
}

func TestParseUnieventInfoTriStateAndMultiOccurrence(t *testing.T) {
	// 1. Empty or header-only (A+B without C yet) -> UnisocParseIncomplete (write-in-progress guard).
	if res := ParseUnieventInfoText("", "JE.103000004"); res.State != UnisocParseIncomplete {
		t.Fatalf("empty text state=%v, want UnisocParseIncomplete", res.State)
	}
	headerOnly := `{"sn":"MSW0001","software_version":"P532AA-V160"}` + "\n" +
		`{"event_id":"103000004","event_name":"Java Crash"}` + "\n"
	if res := ParseUnieventInfoText(headerOnly, "JE.103000004"); res.State != UnisocParseIncomplete {
		t.Fatalf("header-only state=%v, want UnisocParseIncomplete", res.State)
	}

	// 2. #2083 normalboot-only -> UnisocParseNormalbootOnly.
	normalReboot := `{"sn":"MSW0001","software_version":"P532AA-V160"}` + "\n" +
		`{"event_id":"103000002","event_name":"Boot Category"}` + "\n" +
		`{"kick_datetime":"2026-12-17_10:00:00.000","reboot_reason":"normalboot"}` + "\n" +
		`{"kick_datetime":"2026-12-17_10:01:00.000","reboot_reason":"reboot into normal mode"}` + "\n"
	resNorm := ParseUnieventInfoText(normalReboot, "Reboot.103000002")
	if resNorm.State != UnisocParseNormalbootOnly || len(resNorm.Occurrences) != 0 {
		t.Fatalf("#2083 regression: normalboot-only state=%v occs=%d", resNorm.State, len(resNorm.Occurrences))
	}

	// 3. Reused directory with 2 appended C-class crashes -> BOTH returned in order with distinct RawTimestamp.
	reusedJSONL := `{"sn":"MSW0001","software_version":"P532AA-V160","soc_model":"UMS9632"}` + "\n" +
		`{"event_id":"103000004","event_type":"FAULT","event_level":"GENERAL","event_name":"Java Crash"}` + "\n" +
		`{"kick_datetime":"2026-12-17_10:05:00.123","event_time":1797473100123,"pid":"100","proc":"com.android.camera2:bg","tag":"system_app_crash"}` + "\n" +
		`{"kick_datetime":"2026-12-17_11:05:00.456","event_time":1797476700456,"pid":"200","proc":"com.android.gallery","tag":"system_app_crash"}` + "\n"
	resMulti := ParseUnieventInfoText(reusedJSONL, "JE.103000004")
	if resMulti.State != UnisocParseReportable || len(resMulti.Occurrences) != 2 {
		t.Fatalf("expected 2 reportable occurrences from reused dir, got state=%v len=%d", resMulti.State, len(resMulti.Occurrences))
	}
	if resMulti.Occurrences[0].RawTimestamp != "2026-12-17_10:05:00.123" || resMulti.Occurrences[1].RawTimestamp != "2026-12-17_11:05:00.456" {
		t.Fatalf("unexpected raw timestamps: %+v", resMulti.Occurrences)
	}

	// 4. Duplicate reboot_reason keys in a SINGLE JSON line preserve primary abnormal cause.
	dupAbnormal := `{"event_id":"103000009","event_name":"Boot Category"}` + "\n" +
		`{"kick_datetime":"2026-12-17_10:08:00.000","reboot_reason":"ap_watchdog","reboot_reason":"reboot due to sysdump finish"}` + "\n"
	ab := FoldUnieventInfo(dupAbnormal, "Reboot.103000009")
	if !ab.Reportable || ab.EventSubtype != "Reboot" || ab.RebootReason != "ap_watchdog" {
		t.Fatalf("unexpected duplicate reboot_reason parse: %+v", ab)
	}
	if gotRisk := ClassifyRiskLevel(ab.EventSubtype, ab.EventName, ab.RebootReason); gotRisk != agentv2.RiskLevel_RISK_LEVEL_S {
		t.Fatalf("expected ap_watchdog reboot -> RISK_LEVEL_S, got %v", gotRisk)
	}

	// 5. Minidump file_path prevents normalboot false drop.
	minidumpReboot := `{"kick_datetime":"2026-12-17_10:09:00.000","reboot_reason":"normal","file_path":["/data/ylog/minidump_01.bin"]}`
	if md := FoldUnieventInfo(minidumpReboot, "Reboot.103000010"); !md.Reportable {
		t.Fatalf("expected reboot with minidump artifact to remain reportable")
	}
}

func TestClassifyRiskLevelParityAndUnknownNotFoldedToB(t *testing.T) {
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
		// R5 (ADR-0045 D2/D4): unknown / unmatched events MUST return RISK_LEVEL_UNKNOWN, NEVER B!
		{"其他", "UNKNOWN_EXOTIC_EVENT", "", agentv2.RiskLevel_RISK_LEVEL_UNKNOWN},
		{"Reboot", "Boot Category", "", agentv2.RiskLevel_RISK_LEVEL_UNKNOWN},
		{"", "", "", agentv2.RiskLevel_RISK_LEVEL_UNKNOWN},
	}
	for _, tc := range cases {
		if got := ClassifyRiskLevel(tc.subtype, tc.raw, tc.detail); got != tc.want {
			t.Errorf("ClassifyRiskLevel(%q, %q, %q) = %v, want %v", tc.subtype, tc.raw, tc.detail, got, tc.want)
		}
	}
}
