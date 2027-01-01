// Package natsclient implements the Go Agent NATS JetStream and KeyValue
// transport client aligned 1:1 with the Python control plane (ADR-0074 D1,
// ADR-0075 D1/D5, backend/core/nats_bus.py, backend/services/telemetry_kv.py).
package natsclient

import (
	"fmt"
	"strconv"
	"strings"
)

// Authoritative V2 NATS JetStream stream & KV bucket names (ADR-0074 D1).
const (
	StreamEvents   = "STP_EVENTS"
	StreamJobs     = "STP_JOBS"
	StreamCommands = "STP_COMMANDS"

	SubjectEventsWildcard   = "stp.events.>"
	SubjectJobsWildcard     = "stp.jobs.>"
	SubjectCommandsWildcard = "stp.commands.>"

	KVDevicePresence   = "device_presence"
	KVHostCapabilities = "host_capabilities"
	KVJobProgress      = "job_progress"
	KVRateLimits       = "rate_limits"
)

// EncodeKVSegment losslessly encodes a host_id, serial, or action token into a
// single valid NATS KV key / subject segment. Mirrors
// backend/services/telemetry_kv.py::encode_kv_segment byte-for-byte:
// ASCII [A-Za-z0-9_-] pass through untouched; all other UTF-8 bytes become
// uppercase `=XX` hex escapes; empty input maps to "_".
func EncodeKVSegment(raw string) string {
	if raw == "" {
		return "_"
	}
	var b strings.Builder
	b.Grow(len(raw))
	for i := 0; i < len(raw); i++ {
		c := raw[i]
		if isSafeKVChar(c) {
			b.WriteByte(c)
		} else {
			fmt.Fprintf(&b, "=%02X", c)
		}
	}
	return b.String()
}

// DecodeKVSegment losslessly reverses EncodeKVSegment. Mirrors
// backend/services/telemetry_kv.py::decode_kv_segment.
func DecodeKVSegment(encoded string) string {
	out := make([]byte, 0, len(encoded))
	for i := 0; i < len(encoded); {
		if encoded[i] == '=' && i+2 < len(encoded) {
			if v, err := strconv.ParseUint(encoded[i+1:i+3], 16, 8); err == nil {
				out = append(out, byte(v))
				i += 3
				continue
			}
		}
		out = append(out, encoded[i])
		i++
	}
	return string(out)
}

func isSafeKVChar(c byte) bool {
	return (c >= 'A' && c <= 'Z') ||
		(c >= 'a' && c <= 'z') ||
		(c >= '0' && c <= '9') ||
		c == '_' || c == '-'
}

// HostPresenceKey returns the `device_presence` KV key for a host snapshot.
func HostPresenceKey(hostID string) string {
	return "host." + EncodeKVSegment(hostID)
}

// DevicePresenceKey returns the `device_presence` KV key for a device snapshot.
func DevicePresenceKey(serial string) string {
	return "dev." + EncodeKVSegment(serial)
}

// HostCapabilitiesKey returns the `host_capabilities` KV key for a host snapshot.
func HostCapabilitiesKey(hostID string) string {
	return "host." + EncodeKVSegment(hostID)
}

// JobProgressKey returns the `job_progress` KV key for a job progress snapshot.
func JobProgressKey(jobID int64) string {
	return fmt.Sprintf("job.%d", jobID)
}

// JobCustom4CKey returns the isolated `job_progress` KV key for a Stage 4C custom
// loop JSON summary. Its `job4c` prefix is disjoint from `job.*` watchers
// (JobProgressBridge and V2LeaseRenewer never observe it).
func JobCustom4CKey(jobID int64) string {
	return fmt.Sprintf("job4c.%d", jobID)
}

// HostCommandSubject returns the JetStream `STP_COMMANDS` subject for a host action
// (e.g. "dispatch", "abort", "sync_packages", "release").
func HostCommandSubject(hostID, action string) string {
	return "stp.commands.host." + EncodeKVSegment(hostID) + "." + EncodeKVSegment(action)
}

// HostCommandWildcard returns the JetStream filter matching all commands for hostID.
func HostCommandWildcard(hostID string) string {
	return "stp.commands.host." + EncodeKVSegment(hostID) + ".>"
}

// PresenceHostEventSubject returns the core NATS presence edge broadcast subject.
func PresenceHostEventSubject(hostID string) string {
	return "stp.events.presence.host." + EncodeKVSegment(hostID)
}

// HostCapabilitiesEventSubject returns the core NATS capability update broadcast subject
// matching backend/services/telemetry_kv.py::publish_host_capabilities.
func HostCapabilitiesEventSubject(hostID string) string {
	return "stp.events.host.capabilities." + EncodeKVSegment(hostID)
}

// JobEventSubject returns the JetStream `STP_EVENTS` subject for a job lifecycle event.
func JobEventSubject(jobID int64, event string) string {
	return fmt.Sprintf("stp.events.job.%d.%s", jobID, EncodeKVSegment(event))
}

// HostReleaseEventSubject returns the JetStream `STP_EVENTS` subject for
// reporting AgentReleaseResult promotion or rollback outcomes (ADR-0075 D4).
func HostReleaseEventSubject(hostID string) string {
	return "stp.events.host.release." + EncodeKVSegment(hostID)
}

// UploadReceiptEventSubject returns the JetStream `STP_EVENTS` subject for
// reporting RepresentativeUploadReceipt results after presigned PUT (ADR-0076 D3).
func UploadReceiptEventSubject(hostID string) string {
	return "stp.events.host.upload_receipt." + EncodeKVSegment(hostID)
}
