package logfunnel

import (
	"path"
	"path/filepath"
	"strings"
)

const (
	// MTKSystemAEERoot is the primary MTK AEE exception root on Android devices.
	MTKSystemAEERoot = "/data/aee_exp"
	// MTKVendorAEERoot is the vendor MTK AEE exception root on Android devices.
	MTKVendorAEERoot = "/data/vendor/aee_exp"

	// AEETypeSystem identifies /data/aee_exp entries.
	AEETypeSystem = "aee_exp"
	// AEETypeVendor identifies /data/vendor/aee_exp entries.
	AEETypeVendor = "vendor_aee_exp"
)

// DBHistoryEntry represents a single parsed line from MTK AEE db_history,
// aligned with backend/agent/aee/db_history.py.
type DBHistoryEntry struct {
	RawLine      string
	AEEType      string
	DBPath       string
	EventDirName string
	RawEventType string
	EventType    string
	EventSubtype string
	PackageName  string
	Timestamp    string
}

// MTKEventMetadata represents parsed metadata from a pulled MTK db.* directory
// (ZZ_INTERNAL primary, __exp_main.txt fallback), aligned with
// backend/agent/contracts/aee_metadata.py.
type MTKEventMetadata struct {
	EventSubtype   string
	PackageName    string
	CurrentProcess string
	SummaryExcerpt string
}

// ParseDBHistoryLine parses one CSV line from /data/aee_exp/db_history or
// /data/vendor/aee_exp/db_history, mirroring backend/agent/aee/db_history.py.
func ParseDBHistoryLine(line, aeeType string) (DBHistoryEntry, bool) {
	trimmed := strings.TrimSpace(line)
	if trimmed == "" {
		return DBHistoryEntry{}, false
	}
	if aeeType == AEETypeVendor {
		if strings.HasPrefix(trimmed, "androidboot.bootreason=") {
			return DBHistoryEntry{}, false
		}
		if !strings.HasPrefix(trimmed, MTKVendorAEERoot+"/db.") {
			return DBHistoryEntry{}, false
		}
	}

	parts := strings.Split(trimmed, ",")
	if len(parts) < 10 {
		return DBHistoryEntry{}, false
	}
	dbPath := strings.TrimSpace(parts[0])
	rawEventType := strings.TrimSpace(parts[1])
	pkgName := strings.TrimSpace(parts[8])
	tsStr := strings.TrimSpace(parts[9])
	if dbPath == "" || pkgName == "" || tsStr == "" {
		return DBHistoryEntry{}, false
	}
	if !strings.HasPrefix(dbPath, "/") || strings.Contains(dbPath, "..") {
		return DBHistoryEntry{}, false
	}
	dirName := path.Base(strings.TrimRight(dbPath, "/"))
	if dirName == "" || dirName == "." || dirName == "/" || !strings.HasPrefix(dirName, "db.") {
		return DBHistoryEntry{}, false
	}

	eventType := NormalizeAEEEventType(rawEventType)
	eventSubtype := NormalizeAEESubtype(rawEventType, eventType)

	return DBHistoryEntry{
		RawLine:      trimmed,
		AEEType:      aeeType,
		DBPath:       dbPath,
		EventDirName: dirName,
		RawEventType: rawEventType,
		EventType:    eventType,
		EventSubtype: eventSubtype,
		PackageName:  NormalizePackageName(pkgName),
		Timestamp:    tsStr,
	}, true
}

// NormalizeAEEEventType mirrors backend/agent/contracts/aee_metadata.py::normalize_aee_event_type.
func NormalizeAEEEventType(raw string) string {
	u := strings.ToUpper(strings.TrimSpace(raw))
	if u == "" {
		return ""
	}
	if strings.Contains(u, "ANR") {
		return "ANR"
	}
	return "CRASH"
}

// NormalizeAEESubtype mirrors backend/agent/contracts/aee_metadata.py::normalize_aee_subtype.
func NormalizeAEESubtype(rawEventType, eventType string) string {
	normalized := strings.Join(strings.Fields(strings.ToUpper(strings.TrimSpace(rawEventType))), " ")
	normEventType := strings.ToUpper(strings.TrimSpace(eventType))

	if normEventType == "ANR" {
		return "ANR"
	}
	if normalized == "" {
		return "其他"
	}
	if strings.Contains(normalized, "FATAL") && strings.Contains(normalized, "JE") {
		return "Fatal JE"
	}
	if strings.Contains(normalized, "FATAL") &&
		(strings.Contains(normalized, "NATIVE") || strings.Contains(normalized, "(NE)") || strings.HasPrefix(normalized, "SIG")) {
		return "Fatal NE"
	}
	if strings.Contains(normalized, "COMBO") && strings.Contains(normalized, "EE") {
		return "Combo EE"
	}
	if strings.Contains(normalized, "KERNEL") && strings.Contains(normalized, "API") && strings.Contains(normalized, "DUMP") {
		return "Kernel API Dump"
	}
	if strings.Contains(normalized, "SYSTEM") && strings.Contains(normalized, "API") && strings.Contains(normalized, "DUMP") {
		return "System API Dump"
	}
	if strings.Contains(normalized, "MODEM") && strings.Contains(normalized, "EE") {
		return "Modem EE"
	}
	if strings.Contains(normalized, "OCP") && strings.Contains(normalized, "REBOOT") {
		return "OCP Reboot"
	}
	if (strings.Contains(normalized, "HW") || strings.Contains(normalized, "HARDWARE")) && strings.Contains(normalized, "REBOOT") {
		return "HW Reboot"
	}
	if normalized == "HWT" || strings.Contains(" "+normalized, " HWT") || strings.Contains(normalized+" ", "HWT ") {
		return "HWT"
	}
	if strings.Contains(normalized, "HANG_DETECT") || normalized == "HANG" {
		return "HANG"
	}
	if normalized == "KE" || strings.Contains(normalized, "(KE)") || strings.Contains(normalized, "KERNEL EXCEPTION") {
		return "KE"
	}
	if strings.Contains(normalized, "SWT") {
		return "SWT"
	}
	if strings.Contains(normalized, "JAVA") || strings.Contains(normalized, "(JE)") || normalized == "JE" {
		return "JE"
	}
	if strings.Contains(normalized, "NATIVE") || strings.Contains(normalized, "(NE)") || normalized == "NE" || strings.HasPrefix(normalized, "SIG") {
		return "NE"
	}
	return "其他"
}

// NormalizePackageName mirrors backend/agent/contracts/aee_metadata.py::normalize_package_name.
func NormalizePackageName(value string) string {
	candidate := strings.Trim(strings.TrimSpace(value), "'\"")
	if candidate == "" {
		return ""
	}
	if nl := strings.IndexAny(candidate, "\r\n"); nl >= 0 {
		candidate = strings.TrimSpace(candidate[:nl])
	}
	fields := strings.Fields(candidate)
	if len(fields) == 0 {
		return ""
	}
	token := strings.TrimSpace(fields[0])
	if token == "" {
		return ""
	}
	if strings.Contains(token, ":") && !strings.HasPrefix(token, "/") {
		token = strings.TrimSpace(strings.SplitN(token, ":", 2)[0])
	}
	if token == "" || strings.EqualFold(token, "unknown") {
		return ""
	}
	return token
}

func normalizeExpMainClass(value, exceptionType string) string {
	normalized := strings.TrimSpace(value)
	if normalized == "" {
		return ""
	}
	switch normalized {
	case "Native (NE)":
		return "NE"
	case "Java (JE)":
		return "JE"
	case "ANR":
		return "ANR"
	case "Kernel (KE)":
		return "KE"
	case "HWT":
		return "HWT"
	case "SWT":
		return "SWT"
	case "HANG_DETECT", "HANG":
		return "HANG"
	case "Kernel API Dump":
		return "Kernel API Dump"
	case "System API Dump":
		return "System API Dump"
	case "Hardware Reboot":
		return "HW Reboot"
	case "OCP reboot", "OCP Reboot":
		return "OCP Reboot"
	case "External (EE)":
		byType := NormalizeAEESubtype(exceptionType, "CRASH")
		if byType != "其他" {
			return byType
		}
		return "Combo EE"
	default:
		sub := NormalizeAEESubtype(normalized, "CRASH")
		if sub == "其他" {
			return ""
		}
		return sub
	}
}

// ParseMTKEventDir reads ZZ_INTERNAL first and falls back to __exp_main.txt,
// matching backend/agent/contracts/aee_metadata.py::parse_exp_main_summary.
func ParseMTKEventDir(eventDir string) MTKEventMetadata {
	if meta, ok := parseZZInternal(filepath.Join(eventDir, "ZZ_INTERNAL")); ok {
		return meta
	}
	return parseExpMainTxt(filepath.Join(eventDir, "__exp_main.txt"))
}

func parseZZInternal(zzPath string) (MTKEventMetadata, bool) {
	raw, err := readFileBounded(zzPath, maxMTKZZInternalBytes)
	if err != nil {
		return MTKEventMetadata{}, false
	}
	content := strings.TrimSpace(string(raw))
	if content == "" {
		return MTKEventMetadata{}, false
	}

	parts := strings.Split(content, ",")
	expClass := strings.TrimSpace(parts[0])
	curProcess := ""

	switch {
	case expClass == "Externel (EE)" || expClass == "External (EE)":
		lower := strings.ToLower(content)
		switch {
		case strings.Contains(lower, "scp"):
			curProcess = "scp"
		case strings.Contains(lower, "comb"):
			curProcess = "combo"
		default:
			curProcess = "modem"
		}
	case expClass == "System API Dump":
		curProcess = "SYSTEM_API_DUMP"
	case len(parts) > 7:
		curProcess = strings.TrimSpace(parts[7])
		if strings.HasPrefix(curProcess, "KE at") {
			curProcess = "PROCESS_KE"
		}
		if idx := strings.IndexByte(curProcess, ':'); idx >= 0 {
			curProcess = strings.TrimSpace(curProcess[:idx])
		}
	}

	if curProcess == "" {
		curProcess = "PROCESS_UNKNOWN"
	}
	if expClass == "" {
		expClass = "UNKNOWN"
	}

	// Match backend/agent/contracts/aee_metadata.py:168-170 verbatim (N5):
	// pass empty exception_type so "Externel (EE)" + scp does not fabricate "Modem EE".
	subtype := normalizeExpMainClass(expClass, "")
	if subtype == "" {
		subtype = NormalizeAEESubtype(expClass, "CRASH")
	}

	var out MTKEventMetadata
	if subtype != "" && subtype != "其他" {
		out.EventSubtype = subtype
	}
	if curProcess != "" && curProcess != "PROCESS_UNKNOWN" {
		out.PackageName = curProcess
		out.CurrentProcess = curProcess
	}
	out.SummaryExcerpt = truncateSummary("ZZ_INTERNAL: "+content, maxSummaryExcerptLen)
	return out, out.EventSubtype != "" || out.PackageName != ""
}

func parseExpMainTxt(expMainPath string) MTKEventMetadata {
	raw, err := readFileBounded(expMainPath, maxMTKExpMainBytes)
	if err != nil {
		return MTKEventMetadata{}
	}
	lines := strings.Split(strings.ReplaceAll(string(raw), "\r\n", "\n"), "\n")

	var (
		defectClass    string
		exceptionClass string
		exceptionType  string
		packageName    string
		currentProcess string
	)

	for i, rawLine := range lines {
		line := strings.TrimSpace(rawLine)
		if line == "" {
			continue
		}
		switch {
		case defectClass == "" && strings.HasPrefix(line, "Defect Class:"):
			defectClass = strings.TrimSpace(strings.SplitN(line, ":", 2)[1])
		case exceptionClass == "" && strings.HasPrefix(line, "Exception Class:"):
			exceptionClass = strings.TrimSpace(strings.SplitN(line, ":", 2)[1])
		case exceptionType == "" && strings.HasPrefix(line, "Exception Type:"):
			exceptionType = strings.TrimSpace(strings.SplitN(line, ":", 2)[1])
		case packageName == "" && strings.HasPrefix(line, "Package:"):
			packageName = NormalizePackageName(strings.SplitN(line, ":", 2)[1])
		case currentProcess == "" && strings.HasPrefix(line, "Process:"):
			currentProcess = NormalizePackageName(strings.SplitN(line, ":", 2)[1])
		case currentProcess == "" && line == "Current Executing Process:":
			// Match backend/agent/contracts/aee_metadata.py::_read_following_process (N5):
			// scan at most the next 3 lines so unrelated lines further down are never captured.
			limit := i + 4
			if limit > len(lines) {
				limit = len(lines)
			}
			for j := i + 1; j < limit; j++ {
				if cand := NormalizePackageName(lines[j]); cand != "" {
					currentProcess = cand
					break
				}
			}
		}
	}

	expClass := defectClass
	if expClass == "" {
		expClass = exceptionClass
	}
	subtype := normalizeExpMainClass(defectClass, exceptionType)
	if subtype == "" {
		subtype = normalizeExpMainClass(exceptionClass, exceptionType)
	}

	if currentProcess == "" {
		switch expClass {
		case "Kernel (KE)", "HWT", "HANG_DETECT", "Kernel API Dump", "Hardware Reboot":
			currentProcess = expClass
		case "External (EE)", "Externel (EE)":
			currentProcess = exceptionType
		}
	}
	if packageName == "" && currentProcess != "" {
		packageName = currentProcess
	}
	if currentProcess == "" && packageName != "" {
		currentProcess = packageName
	}
	if currentProcess == "android" {
		currentProcess = "android_framework"
	}
	if idx := strings.IndexByte(currentProcess, ':'); idx >= 0 && !strings.HasPrefix(currentProcess, "/") {
		currentProcess = strings.TrimSpace(currentProcess[:idx])
	}
	if packageName == "android" {
		packageName = "android_framework"
	}
	if idx := strings.IndexByte(packageName, ':'); idx >= 0 && !strings.HasPrefix(packageName, "/") {
		packageName = strings.TrimSpace(packageName[:idx])
	}

	excerptParts := make([]string, 0, 3)
	if expClass != "" {
		excerptParts = append(excerptParts, expClass)
	}
	if exceptionType != "" {
		excerptParts = append(excerptParts, exceptionType)
	}
	if currentProcess != "" {
		excerptParts = append(excerptParts, currentProcess)
	}

	return MTKEventMetadata{
		EventSubtype:   subtype,
		PackageName:    packageName,
		CurrentProcess: currentProcess,
		SummaryExcerpt: truncateSummary(strings.Join(excerptParts, " | "), maxSummaryExcerptLen),
	}
}
