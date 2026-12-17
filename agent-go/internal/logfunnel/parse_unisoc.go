package logfunnel

import (
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

const (
	// UnisocUniviewRoot is the single authoritative UNISOC exception root on devices
	// (mirrors backend/agent/aee/collectors/unisoc.py::UNIVIEW_ROOT).
	UnisocUniviewRoot = "/data/ylog/uniview_exception"

	// UniviewInfoFilename is the primary JSONL metadata file name (no .json suffix).
	UniviewInfoFilename = "unievent_info"
	// UniviewInfoLegacyFilename is the legacy fallback metadata file name.
	UniviewInfoLegacyFilename = "unievent_info.json"
)

var (
	univiewGenericRebootReasons = map[string]struct{}{
		"unknow_reboot":                {},
		"unknown_reboot":               {},
		"reboot due to sysdump finish": {},
	}

	univiewNormalRebootExact = map[string]struct{}{
		"normalboot":           {},
		"normal":               {},
		"10s_reset":            {},
		"7s reset":             {},
		"userrequested":        {},
		"reboot,userrequested": {},
		"shutdown":             {},
		"poweroff":             {},
		"bootloader":           {},
		"recovery":             {},
		"fastboot":             {},
	}

	univiewAbnormalRebootKeywords = []string{
		"ap_watchdog", "watchdog", "kernel_crash", "panic",
		"sysdump", "minidump", "ramdump", "hardlockup", "softlockup",
		"hung", "crash", "exception", "tz_crash", "modem_crash",
		"wcn_crash", "fatal", "abort", "thermal", "ocp", "uvlo", "smpl",
	}

	univiewEventMetaKeys = []string{"event_id", "event_name", "event_type", "event_level"}
	univiewOccKeys       = []string{"kick_datetime", "event_time", "timestamp", "reboot_reason"}
)

// UnisocEventMetadata holds the folded, normalboot-filtered UNISOC uniview event metadata.
type UnisocEventMetadata struct {
	Reportable      bool
	EventSubtype    string
	PackageName     string
	RebootReason    string
	EventName       string
	SummaryExcerpt  string
	OccurredAtMs    int64
	SoftwareVersion string
}

// ParseUnisocEventDir reads unievent_info (falling back to unievent_info.json)
// and enforces #2083: only C-class occurrence lines count as reportable events,
// and normalboot-only Reboot directories are dropped (Reportable=false).
func ParseUnisocEventDir(eventDir, dirName string) UnisocEventMetadata {
	infoPath := filepath.Join(eventDir, UniviewInfoFilename)
	raw, err := os.ReadFile(infoPath)
	if err != nil {
		raw, err = os.ReadFile(filepath.Join(eventDir, UniviewInfoLegacyFilename))
		if err != nil {
			return UnisocEventMetadata{Reportable: false}
		}
	}
	return FoldUnieventInfo(string(raw), dirName)
}

// FoldUnieventInfo mirrors backend/agent/contracts/uniview_info.py::fold_unievent_info.
func FoldUnieventInfo(text, dirName string) UnisocEventMetadata {
	meta := make(map[string]any, 4)
	var swVersion string
	var occurrences []map[string]any

	absorb := func(obj map[string]any) {
		if sw := cleanAnyString(obj["software_version"]); sw != "" && swVersion == "" {
			swVersion = sw
		}
		for _, k := range univiewEventMetaKeys {
			if v, ok := obj[k]; ok && !isEmptyValue(v) {
				meta[k] = v
			}
		}
		hasOccKey := false
		for _, k := range univiewOccKeys {
			if _, ok := obj[k]; ok {
				hasOccKey = true
				break
			}
		}
		if !hasOccKey {
			return
		}
		if isNormalRebootEvent(obj) {
			return
		}
		occurrences = append(occurrences, obj)
	}

	for _, rawLine := range strings.Split(strings.ReplaceAll(text, "\r\n", "\n"), "\n") {
		line := strings.TrimSpace(rawLine)
		if !strings.HasPrefix(line, "{") {
			continue
		}
		if obj, ok := parseUniviewJSONObject(line); ok {
			absorb(obj)
		}
	}

	if len(occurrences) == 0 {
		if whole, ok := parseUniviewJSONObject(strings.TrimSpace(text)); ok {
			absorb(whole)
		}
	}

	if len(occurrences) == 0 {
		return UnisocEventMetadata{Reportable: false}
	}

	folded := make(map[string]any, len(meta)+len(occurrences[len(occurrences)-1]))
	for k, v := range meta {
		folded[k] = v
	}
	for k, v := range occurrences[len(occurrences)-1] {
		if !isEmptyValue(v) {
			folded[k] = v
		}
	}

	eventName := cleanAnyString(folded["event_name"])
	rebootReason := cleanAnyString(folded["reboot_reason"])
	rawSubtype := eventName
	if rawSubtype == "" {
		rawSubtype = eventTypePrefixFromDir(dirName)
	}
	subtype := NormalizeUniviewSubtype(rawSubtype, dirName)
	if subtype == "" {
		subtype = eventTypePrefixFromDir(dirName)
	}

	pkg := firstNonEmptyString(
		cleanAnyString(folded["package_name"]),
		cleanAnyString(folded["proc"]),
		cleanAnyString(folded["package"]),
	)
	if pkg != "" {
		pkg = NormalizePackageName(pkg)
	}
	if pkg == "" {
		switch subtype {
		case "Reboot":
			pkg = rebootReason
		case "Assert":
			pkg = "Assert"
		case "Jank":
			pkg = firstNonEmptyString(eventName, rawSubtype, "Jank")
		}
	}

	occurredMs := parseUniviewEventTimeMs(folded["event_time"])

	var excerptParts []string
	if pwroff := cleanAnyString(folded["pwroff_reason"]); pwroff != "" {
		excerptParts = append(excerptParts, "pwroff="+pwroff)
	}
	if rebootReason != "" {
		excerptParts = append(excerptParts, "reboot="+rebootReason)
	}
	if eventName != "" {
		excerptParts = append(excerptParts, eventName)
	}
	if pkg != "" {
		excerptParts = append(excerptParts, pkg)
	}
	if tag := cleanAnyString(folded["tag"]); tag != "" {
		excerptParts = append(excerptParts, tag)
	}

	return UnisocEventMetadata{
		Reportable:      true,
		EventSubtype:    subtype,
		PackageName:     pkg,
		RebootReason:    rebootReason,
		EventName:       eventName,
		SummaryExcerpt:  truncateSummary(strings.Join(excerptParts, " | "), maxSummaryExcerptLen),
		OccurredAtMs:    occurredMs,
		SoftwareVersion: swVersion,
	}
}

// NormalizeUniviewSubtype mirrors backend/agent/contracts/uniview_info.py::normalize_uniview_subtype.
func NormalizeUniviewSubtype(rawSubtype, pathHint string) string {
	raw := strings.TrimSpace(rawSubtype)
	low := strings.ToLower(raw)
	pathLow := strings.ToLower(strings.TrimSpace(pathHint))
	if low == "boot category" || low == "reboot" || strings.Contains(pathLow, "reboot.") {
		return "Reboot"
	}
	if low == "modem assert" || low == "assert" || strings.Contains(pathLow, "assert.") {
		return "Assert"
	}
	if low == "dmabuf leak" || low == "jank" || low == "focus timeout" || strings.Contains(pathLow, "jank.") {
		return "Jank"
	}
	return raw
}

// parseUniviewJSONObject parses a single JSON object while preserving ALL duplicate
// "reboot_reason" keys in encounter order (mirroring Python's object_pairs_hook).
func parseUniviewJSONObject(raw string) (map[string]any, bool) {
	dec := json.NewDecoder(strings.NewReader(raw))
	dec.UseNumber()
	tok, err := dec.Token()
	if err != nil {
		return nil, false
	}
	delim, ok := tok.(json.Delim)
	if !ok || delim != '{' {
		return nil, false
	}

	obj := make(map[string]any)
	var rebootReasons []string

	for dec.More() {
		keyTok, err := dec.Token()
		if err != nil {
			return nil, false
		}
		key, ok := keyTok.(string)
		if !ok {
			return nil, false
		}
		var val any
		if err := dec.Decode(&val); err != nil {
			return nil, false
		}
		if key == "reboot_reason" {
			if s, ok := val.(string); ok && strings.TrimSpace(s) != "" {
				rebootReasons = append(rebootReasons, strings.TrimSpace(s))
			}
		}
		obj[key] = val
	}
	// Consume closing '}'
	endTok, err := dec.Token()
	if err != nil {
		return nil, false
	}
	if endDelim, ok := endTok.(json.Delim); !ok || endDelim != '}' {
		return nil, false
	}
	// Reject trailing garbage inside single-object parse
	if extra, err := dec.Token(); err != io.EOF || extra != nil {
		return nil, false
	}

	if len(rebootReasons) > 0 {
		obj["reboot_reason"] = pickPrimaryRebootReason(rebootReasons)
		if len(rebootReasons) > 1 {
			obj["reboot_reasons"] = rebootReasons
		}
	}
	return obj, true
}

func pickPrimaryRebootReason(reasons []string) string {
	cleaned := make([]string, 0, len(reasons))
	for _, r := range reasons {
		if t := strings.TrimSpace(r); t != "" {
			cleaned = append(cleaned, t)
		}
	}
	if len(cleaned) == 0 {
		return ""
	}
	for _, r := range cleaned {
		low := strings.ToLower(r)
		if _, isGen := univiewGenericRebootReasons[low]; !isGen && !strings.HasPrefix(low, "reboot into normal") {
			return r
		}
	}
	for _, r := range cleaned {
		if strings.HasPrefix(strings.ToLower(r), "reboot into normal") {
			return r
		}
	}
	return cleaned[0]
}

func isNormalRebootEvent(obj map[string]any) bool {
	var reasons []string
	if rs, ok := obj["reboot_reasons"].([]string); ok {
		reasons = append(reasons, rs...)
	}
	if r := cleanAnyString(obj["reboot_reason"]); r != "" {
		reasons = append(reasons, r)
	}
	for _, r := range reasons {
		low := strings.ToLower(strings.TrimSpace(r))
		for _, kw := range univiewAbnormalRebootKeywords {
			if strings.Contains(low, kw) {
				return false
			}
		}
	}
	for _, fp := range extractStringSlice(obj["file_path"]) {
		low := strings.ToLower(fp)
		if strings.Contains(low, "minidump") || strings.Contains(low, "sysdump") || strings.Contains(low, "ramdump") {
			return false
		}
	}
	for _, r := range reasons {
		low := strings.ToLower(strings.TrimSpace(r))
		if _, exact := univiewNormalRebootExact[low]; exact || strings.HasPrefix(low, "reboot into normal") {
			return true
		}
	}
	return false
}

func extractStringSlice(v any) []string {
	switch x := v.(type) {
	case string:
		return []string{x}
	case []any:
		out := make([]string, 0, len(x))
		for _, item := range x {
			if s, ok := item.(string); ok {
				out = append(out, s)
			}
		}
		return out
	case []string:
		return x
	default:
		return nil
	}
}

func eventTypePrefixFromDir(dirName string) string {
	trimmed := strings.TrimSpace(dirName)
	if idx := strings.IndexByte(trimmed, '.'); idx > 0 {
		return strings.TrimSpace(trimmed[:idx])
	}
	return trimmed
}

func cleanAnyString(v any) string {
	if v == nil {
		return ""
	}
	switch x := v.(type) {
	case string:
		return strings.TrimSpace(x)
	case json.Number:
		return strings.TrimSpace(x.String())
	default:
		return ""
	}
}

func isEmptyValue(v any) bool {
	if v == nil {
		return true
	}
	if s, ok := v.(string); ok {
		return s == ""
	}
	return false
}

func parseUniviewEventTimeMs(v any) int64 {
	var f float64
	switch x := v.(type) {
	case json.Number:
		parsed, err := strconv.ParseFloat(x.String(), 64)
		if err != nil {
			return 0
		}
		f = parsed
	case float64:
		f = x
	case int64:
		f = float64(x)
	case string:
		parsed, err := strconv.ParseFloat(strings.TrimSpace(x), 64)
		if err != nil {
			return 0
		}
		f = parsed
	default:
		return 0
	}
	if f <= 0 {
		return 0
	}
	if f > 1e11 {
		return int64(f)
	}
	return int64(f * 1000)
}

func firstNonEmptyString(vals ...string) string {
	for _, v := range vals {
		if t := strings.TrimSpace(v); t != "" {
			return t
		}
	}
	return ""
}
