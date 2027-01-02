// Package outbox implements the crash-safe local disk outbox for authoritative
// V2 JobCompletionReport terminal settlement (ADR-0073 D5.2, 07-execution-protocol §1).
//
// Every completed/failed/aborted job persists its JobCompletionReport atomically
// to disk before release and retries publication until the control plane replies
// with a fencing-matched terminal JobCompletionAck (ACCEPTED, IDEMPOTENT_DUPLICATE,
// STALE_EPOCH_OR_LEASE, or PAYLOAD_CONFLICT).
package outbox

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"google.golang.org/protobuf/proto"
)

var (
	// ErrInvalidReport indicates missing mandatory terminal completion fields.
	ErrInvalidReport = errors.New("outbox: invalid JobCompletionReport")

	// ErrPayloadConflict indicates a duplicate completion_id with a different terminal digest.
	ErrPayloadConflict = errors.New("outbox: conflicting payload for existing completion_id")

	// ErrNonTerminalAck indicates TERMINAL_ACK_UNSPECIFIED or TERMINAL_ACK_RETRYABLE_ERROR,
	// which must NOT clear disk state.
	ErrNonTerminalAck = errors.New("outbox: non-terminal ack status")

	// ErrAckFencingMismatch indicates a JobCompletionAck whose job/epoch/lease does not match disk state.
	ErrAckFencingMismatch = errors.New("outbox: ack fencing metadata does not match stored completion")

	safeCompletionIDRe = regexp.MustCompile(`^[A-Za-z0-9._-]{1,128}$`)
)

const (
	// AckDetailUnknownJobRequiresResumeHandshake is the control-plane ACK detail
	// signalling that a completion report for an UNKNOWN job must first be
	// resolved through a JobResumeRequest/Response epoch handshake.
	AckDetailUnknownJobRequiresResumeHandshake = "unknown_job_requires_resume_handshake"
	// AckDetailLeaseExpired is the control-plane ACK detail signalling that the
	// job's lease expired and must be renewed through a resume handshake.
	AckDetailLeaseExpired = "lease_expired"
)

// ComputeTerminalPayloadDigest computes a deterministic SHA-256 hex digest over
// the authoritative settlement fields of JobCompletionReport (excluding mutable
// digest/timestamp fields) for idempotency & PAYLOAD_CONFLICT detection.
func ComputeTerminalPayloadDigest(rep *agentv2.JobCompletionReport) (string, error) {
	if rep == nil {
		return "", fmt.Errorf("%w: nil report", ErrInvalidReport)
	}
	canonical := proto.Clone(rep).(*agentv2.JobCompletionReport)
	canonical.TerminalPayloadDigest = ""
	canonical.CompletedAtUnixMs = 0
	// Sort disarm results deterministically by obligation family so digest is order-independent.
	if len(canonical.DisarmResults) > 1 {
		sort.Slice(canonical.DisarmResults, func(i, j int) bool {
			return canonical.DisarmResults[i].GetObligationFamily() < canonical.DisarmResults[j].GetObligationFamily()
		})
	}
	for _, dr := range canonical.DisarmResults {
		dr.VerifiedAtUnixMs = 0
	}
	raw, err := proto.MarshalOptions{Deterministic: true}.Marshal(canonical)
	if err != nil {
		return "", fmt.Errorf("outbox: deterministic marshal for digest: %w", err)
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:]), nil
}

// IsTerminalAckStatus reports whether status settles a pending outbox entry per ADR-0073 D5.2.
func IsTerminalAckStatus(status agentv2.TerminalAckStatus) bool {
	switch status {
	case agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
		agentv2.TerminalAckStatus_TERMINAL_ACK_IDEMPOTENT_DUPLICATE,
		agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
		agentv2.TerminalAckStatus_TERMINAL_ACK_PAYLOAD_CONFLICT:
		return true
	default:
		return false
	}
}

// AckRequiresResumeHandshake reports whether a JobCompletionAck is the control
// plane's explicit stale-epoch/lease signal that the persisted completion
// report must be retained and resolved through a JobResumeRequest/Response
// handshake instead of being deleted by ApplyAck.
func AckRequiresResumeHandshake(ack *agentv2.JobCompletionAck) bool {
	if ack == nil || ack.GetAckStatus() != agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE {
		return false
	}
	switch strings.TrimSpace(ack.GetDetail()) {
	case AckDetailUnknownJobRequiresResumeHandshake, AckDetailLeaseExpired:
		return true
	default:
		return false
	}
}

// Store is a thread-safe, crash-safe disk-backed queue of unacknowledged
// JobCompletionReport records.
type Store struct {
	dir string

	mu      sync.RWMutex
	entries map[string]*agentv2.JobCompletionReport
}

// Open initializes the outbox directory (0700) and reloads all persisted *.pb
// completion reports written prior to any process restart or crash.
func Open(dir string) (*Store, error) {
	cleanDir := strings.TrimSpace(dir)
	if cleanDir == "" {
		return nil, errors.New("outbox: directory path must not be empty")
	}
	if err := os.MkdirAll(cleanDir, 0o700); err != nil {
		return nil, fmt.Errorf("outbox: create dir %q: %w", cleanDir, err)
	}

	s := &Store{
		dir:     cleanDir,
		entries: make(map[string]*agentv2.JobCompletionReport),
	}

	dirEntries, err := os.ReadDir(cleanDir)
	if err != nil {
		return nil, fmt.Errorf("outbox: read dir %q: %w", cleanDir, err)
	}
	for _, de := range dirEntries {
		if de.IsDir() || !strings.HasSuffix(de.Name(), ".pb") {
			continue
		}
		path := filepath.Join(cleanDir, de.Name())
		raw, err := os.ReadFile(path)
		if err != nil {
			return nil, fmt.Errorf("outbox: read persisted file %q: %w", path, err)
		}
		var rep agentv2.JobCompletionReport
		if err := proto.Unmarshal(raw, &rep); err != nil {
			return nil, fmt.Errorf("outbox: decode persisted file %q: %w", path, err)
		}
		if err := validateReport(&rep); err != nil {
			return nil, fmt.Errorf("outbox: invalid persisted file %q: %w", path, err)
		}
		if de.Name() != rep.GetCompletionId()+".pb" {
			return nil, fmt.Errorf("outbox: persisted filename %q does not match completion_id %q", de.Name(), rep.GetCompletionId())
		}
		s.entries[rep.GetCompletionId()] = &rep
	}
	if err := s.dedupeSupersededCrashLeftovers(); err != nil {
		return nil, err
	}
	return s, nil
}

// dedupeSupersededCrashLeftovers resolves a crash between "write promoted .pb"
// and "remove superseded .pb" inside PromoteEpoch. For each
// (job_id, lease_fencing_token) group only the highest execution_epoch entry is
// retained; strictly lower-epoch leftover files are removed from disk and
// dropped from s.entries so Pending() never replays a superseded report.
func (s *Store) dedupeSupersededCrashLeftovers() error {
	if len(s.entries) <= 1 {
		return nil
	}
	type epochGroup struct {
		jobID      int64
		leaseToken uint64
	}
	maxEpoch := make(map[epochGroup]uint64, len(s.entries))
	for _, rep := range s.entries {
		if rep.GetJobId() <= 0 {
			continue
		}
		key := epochGroup{jobID: rep.GetJobId(), leaseToken: rep.GetLeaseFencingToken()}
		if ep := rep.GetExecutionEpoch(); ep > maxEpoch[key] {
			maxEpoch[key] = ep
		}
	}
	removed := false
	for completionID, rep := range s.entries {
		if rep.GetJobId() <= 0 {
			continue
		}
		key := epochGroup{jobID: rep.GetJobId(), leaseToken: rep.GetLeaseFencingToken()}
		if rep.GetExecutionEpoch() >= maxEpoch[key] {
			continue
		}
		path := s.entryPath(completionID)
		if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
			return fmt.Errorf("outbox: remove superseded crash-leftover file %q: %w", path, err)
		}
		delete(s.entries, completionID)
		removed = true
	}
	if removed {
		if err := syncDir(s.dir); err != nil {
			return fmt.Errorf("outbox: sync dir after crash-leftover dedupe: %w", err)
		}
	}
	return nil
}

// Enqueue validates, computes TerminalPayloadDigest (if unset), and atomically
// persists rep to disk. Re-enqueuing the same completion_id with an identical
// digest is idempotent; a conflicting digest returns ErrPayloadConflict.
func (s *Store) Enqueue(rep *agentv2.JobCompletionReport) (*agentv2.JobCompletionReport, error) {
	if err := validateReport(rep); err != nil {
		return nil, err
	}
	cloned := proto.Clone(rep).(*agentv2.JobCompletionReport)
	if cloned.CompletedAtUnixMs <= 0 {
		cloned.CompletedAtUnixMs = time.Now().UnixMilli()
	}
	digest, err := ComputeTerminalPayloadDigest(cloned)
	if err != nil {
		return nil, err
	}
	if cloned.TerminalPayloadDigest == "" {
		cloned.TerminalPayloadDigest = digest
	} else if strings.ToLower(strings.TrimSpace(cloned.TerminalPayloadDigest)) != digest {
		return nil, fmt.Errorf("%w: provided digest %q != computed %q", ErrInvalidReport, cloned.TerminalPayloadDigest, digest)
	} else {
		// Normalize caller-provided uppercase hex to canonical lowercase digest.
		cloned.TerminalPayloadDigest = digest
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	if existing, ok := s.entries[cloned.CompletionId]; ok {
		if existing.GetTerminalPayloadDigest() == cloned.GetTerminalPayloadDigest() {
			return proto.Clone(existing).(*agentv2.JobCompletionReport), nil
		}
		return nil, fmt.Errorf(
			"%w: completion_id=%s existing=%s new=%s",
			ErrPayloadConflict,
			cloned.CompletionId,
			existing.GetTerminalPayloadDigest(),
			cloned.GetTerminalPayloadDigest(),
		)
	}

	raw, err := proto.Marshal(cloned)
	if err != nil {
		return nil, fmt.Errorf("outbox: marshal completion report: %w", err)
	}
	targetPath := s.entryPath(cloned.CompletionId)
	if err := writeAtomicFile(s.dir, targetPath, raw); err != nil {
		return nil, err
	}
	s.entries[cloned.CompletionId] = cloned
	return proto.Clone(cloned).(*agentv2.JobCompletionReport), nil
}

// Pending returns deterministically ordered clones of all unacked reports on disk.
func (s *Store) Pending() []*agentv2.JobCompletionReport {
	s.mu.RLock()
	defer s.mu.RUnlock()

	out := make([]*agentv2.JobCompletionReport, 0, len(s.entries))
	for _, rep := range s.entries {
		out = append(out, proto.Clone(rep).(*agentv2.JobCompletionReport))
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].GetCompletedAtUnixMs() != out[j].GetCompletedAtUnixMs() {
			return out[i].GetCompletedAtUnixMs() < out[j].GetCompletedAtUnixMs()
		}
		return out[i].GetCompletionId() < out[j].GetCompletionId()
	})
	return out
}

// Len returns the current number of unacknowledged reports in the outbox.
func (s *Store) Len() int {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return len(s.entries)
}

// Get returns a deep-copied persisted completion report for completionID.
func (s *Store) Get(completionID string) (*agentv2.JobCompletionReport, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	stored, ok := s.entries[completionID]
	if !ok || stored == nil {
		return nil, false
	}
	return proto.Clone(stored).(*agentv2.JobCompletionReport), true
}

// PromoteEpoch atomically advances a persisted completion report to newEpoch
// after a granted resume handshake.
//
// Fencing (job_id, lease_fencing_token) is validated against the stored entry.
// When newEpoch <= stored.execution_epoch the entry is returned unchanged with
// promoted=false (e.g. a renewed lease at the same epoch is replayed as-is).
// Otherwise a new completion_id / execution_epoch / digest is computed, the new
// .pb file is written and synced BEFORE the old file is removed and synced, and
// s.entries is updated atomically. A crash between the two disk steps can only
// leave both reports on disk; Open() deduplicates them immediately on startup
// (highest epoch wins) so Pending() never replays a superseded report.
func (s *Store) PromoteEpoch(
	oldCompletionID string,
	expectedJobID int64,
	expectedLeaseToken uint64,
	newEpoch uint64,
) (*agentv2.JobCompletionReport, bool, error) {
	cleanID := strings.TrimSpace(oldCompletionID)
	if cleanID == "" {
		return nil, false, nil
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	return s.promoteEpochLocked(cleanID, expectedJobID, expectedLeaseToken, newEpoch)
}

func (s *Store) promoteEpochLocked(
	cleanID string,
	expectedJobID int64,
	expectedLeaseToken uint64,
	newEpoch uint64,
) (*agentv2.JobCompletionReport, bool, error) {
	stored, ok := s.entries[cleanID]
	if !ok || stored == nil {
		return nil, false, nil
	}
	if stored.GetJobId() != expectedJobID || stored.GetLeaseFencingToken() != expectedLeaseToken {
		return nil, false, fmt.Errorf(
			"%w: completion_id=%s expected=(job=%d,lease=%d) stored=(job=%d,epoch=%d,lease=%d)",
			ErrAckFencingMismatch,
			cleanID,
			expectedJobID, expectedLeaseToken,
			stored.GetJobId(), stored.GetExecutionEpoch(), stored.GetLeaseFencingToken(),
		)
	}
	if newEpoch <= stored.GetExecutionEpoch() {
		return proto.Clone(stored).(*agentv2.JobCompletionReport), false, nil
	}

	promoted := proto.Clone(stored).(*agentv2.JobCompletionReport)
	promoted.ExecutionEpoch = newEpoch
	promoted.CompletionId = fmt.Sprintf("comp-%d-e%d-l%d", expectedJobID, newEpoch, expectedLeaseToken)
	if err := validateReport(promoted); err != nil {
		return nil, false, err
	}
	digest, err := ComputeTerminalPayloadDigest(promoted)
	if err != nil {
		return nil, false, err
	}
	promoted.TerminalPayloadDigest = digest

	// Crash recovery may have left both the old and the promoted entry on disk
	// (write-new happened, remove-old did not). A matching higher-epoch entry
	// already wins; just drop the superseded one.
	if existing, exists := s.entries[promoted.CompletionId]; exists && promoted.CompletionId != cleanID {
		if existing.GetTerminalPayloadDigest() != digest {
			return nil, false, fmt.Errorf(
				"%w: completion_id=%s existing=%s promoted=%s",
				ErrPayloadConflict, promoted.CompletionId, existing.GetTerminalPayloadDigest(), digest,
			)
		}
		oldPath := s.entryPath(cleanID)
		if err := os.Remove(oldPath); err != nil && !errors.Is(err, os.ErrNotExist) {
			return nil, false, fmt.Errorf("outbox: remove superseded file %q: %w", oldPath, err)
		}
		_ = syncDir(s.dir)
		delete(s.entries, cleanID)
		return proto.Clone(existing).(*agentv2.JobCompletionReport), true, nil
	}

	newPath := s.entryPath(promoted.CompletionId)
	oldPath := s.entryPath(cleanID)
	raw, err := proto.Marshal(promoted)
	if err != nil {
		return nil, false, fmt.Errorf("outbox: marshal promoted completion report: %w", err)
	}
	// Crash-safe ordering: persist + sync the new report first, then delete the
	// superseded file. At worst both files survive a crash and the higher epoch
	// wins; the terminal report is never lost.
	if err := writeAtomicFile(s.dir, newPath, raw); err != nil {
		return nil, false, err
	}
	if err := syncDir(s.dir); err != nil {
		return nil, false, fmt.Errorf("outbox: sync dir after promoted write: %w", err)
	}
	if oldPath != newPath {
		if err := os.Remove(oldPath); err != nil && !errors.Is(err, os.ErrNotExist) {
			return nil, false, fmt.Errorf("outbox: remove superseded file %q: %w", oldPath, err)
		}
		if err := syncDir(s.dir); err != nil {
			return nil, false, fmt.Errorf("outbox: sync dir after superseded remove: %w", err)
		}
	}
	delete(s.entries, cleanID)
	s.entries[promoted.CompletionId] = promoted
	return proto.Clone(promoted).(*agentv2.JobCompletionReport), true, nil
}

// PromoteByJobFence atomically advances the highest-epoch pending report that
// matches (jobID, leaseToken) and still has execution_epoch < newEpoch. It is
// used to absorb a late granted JobResumeResponse that arrives after an active
// job naturally completed and handed its report over to the outbox (#4776 R4).
// Returns the superseded completion_id, the promoted report and whether an
// entry was promoted. When no matching lower-epoch entry exists it returns
// ("", nil, false, nil). The promotion reuses PromoteEpoch's crash-safe
// write-new-then-delete-old ordering and digest recomputation.
func (s *Store) PromoteByJobFence(
	jobID int64,
	leaseToken uint64,
	newEpoch uint64,
) (oldCompletionID string, promoted *agentv2.JobCompletionReport, changed bool, err error) {
	if jobID <= 0 || leaseToken == 0 || newEpoch == 0 {
		return "", nil, false, nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()

	var (
		candidateID    string
		candidateEpoch uint64
	)
	for completionID, rep := range s.entries {
		if rep == nil {
			continue
		}
		if rep.GetJobId() != jobID ||
			rep.GetLeaseFencingToken() != leaseToken ||
			rep.GetExecutionEpoch() >= newEpoch {
			continue
		}
		ep := rep.GetExecutionEpoch()
		if candidateID == "" || ep > candidateEpoch ||
			(ep == candidateEpoch && completionID < candidateID) {
			candidateID = completionID
			candidateEpoch = ep
		}
	}
	if candidateID == "" {
		return "", nil, false, nil
	}
	promoted, changed, err = s.promoteEpochLocked(candidateID, jobID, leaseToken, newEpoch)
	if err != nil {
		return candidateID, nil, false, err
	}
	if !changed {
		return candidateID, promoted, false, nil
	}
	return candidateID, promoted, true, nil
}

// HasJobEpoch reports whether an unacknowledged completion report for jobID
// with execution_epoch >= executionEpoch is already persisted in the outbox.
func (s *Store) HasJobEpoch(jobID int64, executionEpoch uint64) bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	for _, rep := range s.entries {
		if rep.GetJobId() == jobID && rep.GetExecutionEpoch() >= executionEpoch {
			return true
		}
	}
	return false
}

// ApplyAck settles and removes a persisted completion report when ack carries
// a valid terminal status and matching job/epoch/lease fencing fields.
// Returns (true, nil) if an entry was removed, (false, nil) if already absent.
func (s *Store) ApplyAck(ack *agentv2.JobCompletionAck) (bool, error) {
	if ack == nil || strings.TrimSpace(ack.GetCompletionId()) == "" {
		return false, errors.New("outbox: ack requires non-empty completion_id")
	}
	if !IsTerminalAckStatus(ack.GetAckStatus()) {
		return false, fmt.Errorf("%w: status=%v", ErrNonTerminalAck, ack.GetAckStatus())
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	stored, ok := s.entries[ack.GetCompletionId()]
	if !ok {
		return false, nil
	}
	if ack.GetJobId() != stored.GetJobId() ||
		ack.GetExecutionEpoch() != stored.GetExecutionEpoch() ||
		ack.GetLeaseFencingToken() != stored.GetLeaseFencingToken() {
		return false, fmt.Errorf(
			"%w: completion_id=%s ack=(job=%d,epoch=%d,lease=%d) stored=(job=%d,epoch=%d,lease=%d)",
			ErrAckFencingMismatch,
			ack.GetCompletionId(),
			ack.GetJobId(), ack.GetExecutionEpoch(), ack.GetLeaseFencingToken(),
			stored.GetJobId(), stored.GetExecutionEpoch(), stored.GetLeaseFencingToken(),
		)
	}

	path := s.entryPath(ack.GetCompletionId())
	if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
		return false, fmt.Errorf("outbox: remove settled file %q: %w", path, err)
	}
	_ = syncDir(s.dir)
	delete(s.entries, ack.GetCompletionId())
	return true, nil
}

func (s *Store) entryPath(completionID string) string {
	return filepath.Join(s.dir, completionID+".pb")
}

func validateReport(rep *agentv2.JobCompletionReport) error {
	if rep == nil {
		return fmt.Errorf("%w: nil report", ErrInvalidReport)
	}
	id := rep.GetCompletionId()
	if !safeCompletionIDRe.MatchString(id) || id == "." || id == ".." {
		return fmt.Errorf("%w: invalid completion_id %q", ErrInvalidReport, id)
	}
	if rep.GetJobId() <= 0 {
		return fmt.Errorf("%w: job_id must be > 0", ErrInvalidReport)
	}
	if rep.GetExecutionEpoch() == 0 {
		return fmt.Errorf("%w: execution_epoch must be > 0", ErrInvalidReport)
	}
	if rep.GetTerminalStatus() == agentv2.JobTerminalStatus_JOB_TERMINAL_UNSPECIFIED {
		return fmt.Errorf("%w: terminal_status must not be UNSPECIFIED", ErrInvalidReport)
	}
	return nil
}

func writeAtomicFile(dir, targetPath string, data []byte) error {
	tmp, err := os.CreateTemp(dir, ".outbox-*.tmp")
	if err != nil {
		return fmt.Errorf("outbox: create temp file: %w", err)
	}
	tmpPath := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpPath)
		}
	}()

	if err := tmp.Chmod(0o600); err != nil {
		_ = tmp.Close()
		return err
	}
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmpPath, targetPath); err != nil {
		return fmt.Errorf("outbox: atomic rename to %q: %w", targetPath, err)
	}
	cleanup = false
	_ = syncDir(dir)
	return nil
}

func syncDir(dir string) error {
	d, err := os.Open(dir)
	if err != nil {
		return err
	}
	err = d.Sync()
	_ = d.Close()
	return err
}
