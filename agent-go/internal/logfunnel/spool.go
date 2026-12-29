package logfunnel

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

const (
	spoolIndexFilename = "spool_index.json"

	// DefaultSpoolMaxBytes is the default finite physical-byte quota enforced by
	// OpenSpool when callers do not override it via SetMaxBytes (#4608-4 / #4697 U3).
	// Sized at 20 GiB to protect host root disks without prematurely locking 7D runs
	// into permanentLoss under ADR-0076 D2.4 before ADR-0076 v1.2 lands.
	DefaultSpoolMaxBytes int64 = 20 * 1024 * 1024 * 1024

	// defaultAutoPruneInterval throttles opportunistic PruneExpired sweeps when the
	// spool is still below quota; over-quota checks always prune immediately.
	defaultAutoPruneInterval = 30 * time.Second

	maxMTKZZInternalBytes int64 = 1 * 1024 * 1024
	maxMTKExpMainBytes    int64 = 4 * 1024 * 1024
	maxSpoolIndexBytes    int64 = 64 * 1024 * 1024
)

var (
	// ErrSpoolNotFound indicates no local spooled original exists for the occurrence_key.
	ErrSpoolNotFound = errors.New("logfunnel: spooled occurrence not found")

	// ErrUnsafeSpoolPath indicates a path escape outside the configured SpoolRoot.
	ErrUnsafeSpoolPath = errors.New("logfunnel: path escapes spool root")

	// ErrFileTooLarge indicates a metadata/index file exceeded its bounded read limit.
	ErrFileTooLarge = errors.New("logfunnel: file exceeds size limit")

	// ErrSpoolStorageFull indicates the spool physical-byte quota is full even after
	// pruning expired remotely-verified entries (unverified entries remain protected).
	ErrSpoolStorageFull = errors.New("logfunnel: spool storage_full quota exceeded")
)

type fileInodeKey struct {
	dev uint64
	ino uint64
}

type inodeRef struct {
	size int64
	refs int
}

// readFileBounded reads a regular file up to maxBytes without loading unbounded
// payloads into memory. Preserves os.ErrNotExist for callers that handle absence.
func readFileBounded(filePath string, maxBytes int64) ([]byte, error) {
	if maxBytes <= 0 {
		return nil, fmt.Errorf("logfunnel: invalid bounded read limit %d for %q", maxBytes, filePath)
	}
	f, err := os.Open(filePath)
	if err != nil {
		return nil, err
	}
	defer f.Close()

	fi, err := f.Stat()
	if err != nil {
		return nil, err
	}
	if !fi.Mode().IsRegular() {
		return nil, fmt.Errorf("logfunnel: %q is not a regular file", filePath)
	}
	if fi.Size() > maxBytes {
		return nil, fmt.Errorf("%w: %s (%d > %d bytes)", ErrFileTooLarge, filePath, fi.Size(), maxBytes)
	}
	data, err := io.ReadAll(io.LimitReader(f, maxBytes+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > maxBytes {
		return nil, fmt.Errorf("%w: %s exceeds %d bytes", ErrFileTooLarge, filePath, maxBytes)
	}
	return data, nil
}

// SpoolEntry tracks one locally buffered original device event directory on Agent HDD,
// enforcing ADR-0076 D2.4 / ADR-0062 I4 local original protection.
type SpoolEntry struct {
	OccurrenceKey        string `json:"occurrence_key"`
	JobID                int64  `json:"job_id"`
	PlanRunID            int64  `json:"plan_run_id"`
	RootPlanRunID        int64  `json:"root_plan_run_id"`
	HostID               string `json:"host_id"`
	DeviceSerial         string `json:"device_serial"`
	Platform             string `json:"platform"`
	BuildVersion         string `json:"build_version"`
	EventDirName         string `json:"event_dir_name"`
	LocalDir             string `json:"local_dir"`
	CreatedAtUnixMs      int64  `json:"created_at_unix_ms"`
	RetentionUntilUnixMs int64  `json:"retention_until_unix_ms"`
	VerifiedRemote       bool   `json:"verified_remote"`
	RemoteObjectKey      string `json:"remote_object_key,omitempty"`
	RemoteSHA256         string `json:"remote_sha256,omitempty"`
	VerifiedAtUnixMs     int64  `json:"verified_at_unix_ms,omitempty"`
}

type spoolIndexFile struct {
	Version int                    `json:"version"`
	Entries map[string]*SpoolEntry `json:"entries"`
}

// SpoolManager maintains a crash-safe disk index of locally buffered original
// anomaly directories and enforces ADR-0076 D2.4 original-retention protection
// alongside a mandatory finite physical-byte quota deduplicated by (dev, ino).
type SpoolManager struct {
	rootAbs   string
	retention time.Duration
	clock     func() time.Time

	mu                 sync.RWMutex
	maxBytes           int64
	entries            map[string]*SpoolEntry
	inodeRefs          map[fileInodeKey]inodeRef
	entryInodes        map[string]map[fileInodeKey]int64
	entryFallbackBytes map[string]int64
	usedBytes          int64
	lastPruneAt        time.Time
}

// OpenSpool initializes root (mode 0700), enables DefaultSpoolMaxBytes, and
// reloads any persisted spool_index.json with (dev, ino) deduped accounting.
func OpenSpool(root string, retention time.Duration) (*SpoolManager, error) {
	cleaned := strings.TrimSpace(root)
	if cleaned == "" {
		return nil, errors.New("logfunnel: spool root must not be empty")
	}
	absRoot, err := filepath.Abs(cleaned)
	if err != nil {
		return nil, fmt.Errorf("logfunnel: resolve spool root: %w", err)
	}
	if err := os.MkdirAll(absRoot, 0o700); err != nil {
		return nil, ClassifyIOError(err, "mkdir_spool_root")
	}
	if retention <= 0 {
		retention = DefaultSpoolRetention
	}

	m := &SpoolManager{
		rootAbs:            absRoot,
		retention:          retention,
		maxBytes:           DefaultSpoolMaxBytes,
		clock:              time.Now,
		entries:            make(map[string]*SpoolEntry),
		inodeRefs:          make(map[fileInodeKey]inodeRef),
		entryInodes:        make(map[string]map[fileInodeKey]int64),
		entryFallbackBytes: make(map[string]int64),
	}
	if err := m.loadIndexLocked(); err != nil {
		return nil, err
	}
	return m, nil
}

// SetMaxBytes overrides the finite physical-byte quota (primarily for tests).
// Non-positive values clamp back to DefaultSpoolMaxBytes so quota enforcement
// can never be silently disabled.
func (m *SpoolManager) SetMaxBytes(maxBytes int64) {
	m.mu.Lock()
	if maxBytes <= 0 {
		m.maxBytes = DefaultSpoolMaxBytes
	} else {
		m.maxBytes = maxBytes
	}
	m.mu.Unlock()
}

// MaxBytes returns the active physical-byte quota.
func (m *SpoolManager) MaxBytes() int64 {
	m.mu.RLock()
	defer m.mu.RUnlock()
	return m.maxBytes
}

// UsedBytes returns the deduplicated physical bytes currently tracked across
// registered spool entries.
func (m *SpoolManager) UsedBytes() int64 {
	m.mu.RLock()
	defer m.mu.RUnlock()
	return m.usedBytes
}

// HasEntry reports whether occurrenceKey is already registered in spool_index.json.
func (m *SpoolManager) HasEntry(occurrenceKey string) bool {
	key := strings.TrimSpace(occurrenceKey)
	if key == "" {
		return false
	}
	m.mu.RLock()
	_, ok := m.entries[key]
	m.mu.RUnlock()
	return ok
}

// CheckQuota verifies capacity before pulling device files into spoolRoot.
// When at/over quota (or periodically when due), it prunes ONLY entries that
// are BOTH VerifiedRemote and past RetentionUntilUnixMs (ADR-0076 D2.4).
func (m *SpoolManager) CheckQuota(estimatedBytes int64) error {
	m.mu.Lock()
	defer m.mu.Unlock()

	now := m.clock()
	needSpace := m.overQuotaLocked(estimatedBytes)
	if needSpace {
		if _, _, err := m.pruneExpiredLocked(now, ""); err != nil {
			return err
		}
	} else if m.shouldAutoPruneLocked(now) {
		_, _, _ = m.pruneExpiredLocked(now, "")
	}
	if m.overQuotaLocked(estimatedBytes) {
		return newStorageFullError("spool_preflight", m.usedBytes, estimatedBytes, m.maxBytes)
	}
	return nil
}

// Root returns the absolute root directory of the spool.
func (m *SpoolManager) Root() string {
	return m.rootAbs
}

// OccurrenceDir returns the canonical safe local target directory for an occurrence.
func (m *SpoolManager) OccurrenceDir(jobID int64, occurrenceKey string) (string, error) {
	key := strings.TrimSpace(occurrenceKey)
	if key == "" || strings.ContainsAny(key, "/\\") || key == "." || key == ".." {
		return "", fmt.Errorf("%w: invalid occurrence_key %q", ErrUnsafeSpoolPath, occurrenceKey)
	}
	dir := filepath.Join(m.rootAbs, fmt.Sprintf("job_%d", jobID), key)
	if err := m.validateInsideRoot(dir); err != nil {
		return "", err
	}
	return dir, nil
}

// Register atomically records a pulled original directory in spool_index.json
// after enforcing the (dev, ino)-deduplicated physical-byte quota.
func (m *SpoolManager) Register(entry SpoolEntry) error {
	entry.OccurrenceKey = strings.TrimSpace(entry.OccurrenceKey)
	if entry.OccurrenceKey == "" {
		return errors.New("logfunnel: Register requires non-empty OccurrenceKey")
	}
	absDir, err := filepath.Abs(entry.LocalDir)
	if err != nil {
		return fmt.Errorf("logfunnel: resolve local dir: %w", err)
	}
	if err := m.validateInsideRoot(absDir); err != nil {
		return err
	}
	info, err := os.Stat(absDir)
	if err != nil || !info.IsDir() {
		return fmt.Errorf("logfunnel: local spool dir missing or not a directory: %q", absDir)
	}
	inodes, fallbackBytes, err := scanDirRegularFiles(absDir, false)
	if err != nil {
		return ClassifyIOError(err, "scan_spool_dir:"+entry.OccurrenceKey)
	}
	entry.LocalDir = absDir

	now := m.clock()
	nowMs := now.UnixMilli()
	if entry.CreatedAtUnixMs <= 0 {
		entry.CreatedAtUnixMs = nowMs
	}
	if entry.RetentionUntilUnixMs <= 0 {
		entry.RetentionUntilUnixMs = now.Add(m.retention).UnixMilli()
	}

	m.mu.Lock()
	defer m.mu.Unlock()
	if existing, ok := m.entries[entry.OccurrenceKey]; ok && existing.VerifiedRemote {
		// Preserve prior remote verification state on idempotent re-register.
		entry.VerifiedRemote = true
		entry.RemoteObjectKey = existing.RemoteObjectKey
		entry.RemoteSHA256 = existing.RemoteSHA256
		entry.VerifiedAtUnixMs = existing.VerifiedAtUnixMs
	}

	projectedUsed := m.projectedUsedBytesLocked(entry.OccurrenceKey, inodes, fallbackBytes)
	if projectedUsed > m.maxBytes {
		if _, _, pErr := m.pruneExpiredLocked(now, entry.OccurrenceKey); pErr != nil {
			return pErr
		}
		projectedUsed = m.projectedUsedBytesLocked(entry.OccurrenceKey, inodes, fallbackBytes)
		if projectedUsed > m.maxBytes {
			return newStorageFullError("spool_register:"+entry.OccurrenceKey, m.usedBytes, projectedUsed-m.usedBytes, m.maxBytes)
		}
	} else if m.shouldAutoPruneLocked(now) {
		_, _, _ = m.pruneExpiredLocked(now, entry.OccurrenceKey)
	}

	cp := entry
	nextEntries := make(map[string]*SpoolEntry, len(m.entries)+1)
	for k, v := range m.entries {
		nextEntries[k] = v
	}
	nextEntries[entry.OccurrenceKey] = &cp
	if err := m.persistEntriesLocked(nextEntries); err != nil {
		return err
	}
	m.entries[entry.OccurrenceKey] = &cp
	m.removeEntryAccountingLocked(entry.OccurrenceKey)
	m.addEntryAccountingLocked(entry.OccurrenceKey, inodes, fallbackBytes)
	return nil
}

// Lookup returns a copy of the registered SpoolEntry if its local directory exists on disk.
func (m *SpoolManager) Lookup(occurrenceKey string) (SpoolEntry, error) {
	key := strings.TrimSpace(occurrenceKey)
	if key == "" {
		return SpoolEntry{}, ErrSpoolNotFound
	}
	m.mu.RLock()
	ent, ok := m.entries[key]
	var cp SpoolEntry
	if ok {
		cp = *ent
	}
	m.mu.RUnlock()
	if !ok {
		return SpoolEntry{}, ErrSpoolNotFound
	}
	if err := m.validateInsideRoot(cp.LocalDir); err != nil {
		return SpoolEntry{}, err
	}
	info, err := os.Stat(cp.LocalDir)
	if err != nil || !info.IsDir() {
		return SpoolEntry{}, fmt.Errorf("%w: directory missing on disk (%s)", ErrSpoolNotFound, cp.LocalDir)
	}
	return cp, nil
}

// MarkVerifiedRemote marks an occurrence as verified in central object storage
// (unlocking future retention-based pruning per ADR-0076 D2.4).
func (m *SpoolManager) MarkVerifiedRemote(occurrenceKey, objectKey, sha256Hex string) error {
	key := strings.TrimSpace(occurrenceKey)
	m.mu.Lock()
	defer m.mu.Unlock()
	ent, ok := m.entries[key]
	if !ok {
		return ErrSpoolNotFound
	}
	ent.VerifiedRemote = true
	ent.RemoteObjectKey = strings.TrimSpace(objectKey)
	ent.RemoteSHA256 = strings.ToLower(strings.TrimSpace(sha256Hex))
	ent.VerifiedAtUnixMs = m.clock().UnixMilli()
	return m.persistIndexLocked()
}

// PruneExpired deletes ONLY entries that are BOTH remotely verified AND past their
// RetentionUntilUnixMs boundary. Unverified originals are NEVER deleted (ADR-0076 D2.4).
// Shared (dev, ino) physical bytes are only released once the final referring entry is pruned.
func (m *SpoolManager) PruneExpired(now time.Time) (pruned int, skippedProtected int, err error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.pruneExpiredLocked(now, "")
}

func (m *SpoolManager) pruneExpiredLocked(now time.Time, skipKey string) (pruned int, skippedProtected int, err error) {
	nowMs := now.UnixMilli()
	m.lastPruneAt = now

	var toDelete []string
	for key, ent := range m.entries {
		if key == skipKey {
			skippedProtected++
			continue
		}
		if !ent.VerifiedRemote {
			skippedProtected++
			continue
		}
		if nowMs < ent.RetentionUntilUnixMs {
			skippedProtected++
			continue
		}
		if err := m.validateInsideRoot(ent.LocalDir); err != nil {
			continue
		}
		if rmErr := os.RemoveAll(ent.LocalDir); rmErr != nil {
			if len(toDelete) > 0 {
				for _, doneKey := range toDelete {
					delete(m.entries, doneKey)
					m.removeEntryAccountingLocked(doneKey)
				}
				_ = m.persistIndexLocked()
			}
			return pruned, skippedProtected, fmt.Errorf("logfunnel: prune %s: %w", key, rmErr)
		}
		toDelete = append(toDelete, key)
		pruned++
	}
	for _, key := range toDelete {
		delete(m.entries, key)
		m.removeEntryAccountingLocked(key)
	}
	if len(toDelete) > 0 {
		if persistErr := m.persistIndexLocked(); persistErr != nil {
			return pruned, skippedProtected, persistErr
		}
	}
	return pruned, skippedProtected, nil
}

func (m *SpoolManager) overQuotaLocked(estimatedBytes int64) bool {
	if m.usedBytes >= m.maxBytes {
		return true
	}
	return estimatedBytes > 0 && estimatedBytes > m.maxBytes-m.usedBytes
}

func (m *SpoolManager) shouldAutoPruneLocked(now time.Time) bool {
	if m.lastPruneAt.IsZero() {
		return true
	}
	if now.Before(m.lastPruneAt) {
		return true
	}
	return now.Sub(m.lastPruneAt) >= defaultAutoPruneInterval
}

func (m *SpoolManager) projectedUsedBytesLocked(key string, newInodes map[fileInodeKey]int64, newFallback int64) int64 {
	used := m.usedBytes
	oldInodes := m.entryInodes[key]
	for ik := range oldInodes {
		if ref, ok := m.inodeRefs[ik]; ok && ref.refs == 1 {
			used -= ref.size
		}
	}
	used -= m.entryFallbackBytes[key]

	for ik, sz := range newInodes {
		ref, exists := m.inodeRefs[ik]
		_, wasInOld := oldInodes[ik]
		retainedByOther := exists && (ref.refs > 1 || (ref.refs == 1 && !wasInOld))
		if !retainedByOther {
			used += sz
		}
	}
	used += newFallback
	if used < 0 {
		return 0
	}
	return used
}

func (m *SpoolManager) addEntryAccountingLocked(key string, inodes map[fileInodeKey]int64, fallbackBytes int64) {
	if len(inodes) > 0 {
		stored := make(map[fileInodeKey]int64, len(inodes))
		for ik, sz := range inodes {
			stored[ik] = sz
			ref, exists := m.inodeRefs[ik]
			if !exists {
				m.inodeRefs[ik] = inodeRef{size: sz, refs: 1}
				m.usedBytes += sz
			} else {
				ref.refs++
				m.inodeRefs[ik] = ref
			}
		}
		m.entryInodes[key] = stored
	}
	if fallbackBytes > 0 {
		m.entryFallbackBytes[key] = fallbackBytes
		m.usedBytes += fallbackBytes
	}
}

func (m *SpoolManager) removeEntryAccountingLocked(key string) {
	if oldInodes, ok := m.entryInodes[key]; ok {
		for ik := range oldInodes {
			ref, exists := m.inodeRefs[ik]
			if !exists {
				continue
			}
			ref.refs--
			if ref.refs <= 0 {
				delete(m.inodeRefs, ik)
				m.usedBytes -= ref.size
			} else {
				m.inodeRefs[ik] = ref
			}
		}
		delete(m.entryInodes, key)
	}
	if fb, ok := m.entryFallbackBytes[key]; ok {
		m.usedBytes -= fb
		delete(m.entryFallbackBytes, key)
	}
	if m.usedBytes < 0 {
		m.usedBytes = 0
	}
}

func (m *SpoolManager) rebuildAccountingLocked() error {
	m.inodeRefs = make(map[fileInodeKey]inodeRef)
	m.entryInodes = make(map[string]map[fileInodeKey]int64)
	m.entryFallbackBytes = make(map[string]int64)
	m.usedBytes = 0
	for key, ent := range m.entries {
		inodes, fallbackBytes, err := scanDirRegularFiles(ent.LocalDir, true)
		if err != nil {
			return ClassifyIOError(err, "rebuild_spool_accounting:"+key)
		}
		m.addEntryAccountingLocked(key, inodes, fallbackBytes)
	}
	return nil
}

func scanDirRegularFiles(dir string, ignoreNotExist bool) (map[fileInodeKey]int64, int64, error) {
	inodes := make(map[fileInodeKey]int64)
	var fallbackBytes int64
	err := filepath.WalkDir(dir, func(p string, d fs.DirEntry, wErr error) error {
		if wErr != nil {
			if ignoreNotExist && errors.Is(wErr, os.ErrNotExist) {
				return nil
			}
			return wErr
		}
		if p == dir {
			return nil
		}
		if d.Type()&os.ModeSymlink != 0 || !d.Type().IsRegular() {
			return nil
		}
		fi, err := d.Info()
		if err != nil {
			if ignoreNotExist && errors.Is(err, os.ErrNotExist) {
				return nil
			}
			return err
		}
		if !fi.Mode().IsRegular() {
			return nil
		}
		if ik, ok := regularFileInodeKey(fi); ok {
			inodes[ik] = fi.Size()
		} else {
			fallbackBytes += fi.Size()
		}
		return nil
	})
	if err != nil {
		if ignoreNotExist && errors.Is(err, os.ErrNotExist) {
			return inodes, fallbackBytes, nil
		}
		return nil, 0, err
	}
	return inodes, fallbackBytes, nil
}

func newStorageFullError(detail string, used, add, maxBytes int64) *HealthError {
	return &HealthError{
		Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL,
		Detail: detail,
		Err:    fmt.Errorf("%w: used=%d add=%d max=%d", ErrSpoolStorageFull, used, add, maxBytes),
	}
}

// Len returns the number of currently tracked spooled occurrences.
func (m *SpoolManager) Len() int {
	m.mu.RLock()
	defer m.mu.RUnlock()
	return len(m.entries)
}

func (m *SpoolManager) validateInsideRoot(target string) error {
	absTarget, err := filepath.Abs(target)
	if err != nil {
		return fmt.Errorf("%w: %v", ErrUnsafeSpoolPath, err)
	}
	rel, err := filepath.Rel(m.rootAbs, absTarget)
	if err != nil || rel == "." || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return fmt.Errorf("%w: %q outside %q", ErrUnsafeSpoolPath, absTarget, m.rootAbs)
	}
	return nil
}

func (m *SpoolManager) loadIndexLocked() error {
	indexPath := filepath.Join(m.rootAbs, spoolIndexFilename)
	raw, err := readFileBounded(indexPath, maxSpoolIndexBytes)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return fmt.Errorf("logfunnel: read spool index: %w", err)
	}
	var doc spoolIndexFile
	if err := json.Unmarshal(raw, &doc); err != nil {
		return fmt.Errorf("logfunnel: decode spool index: %w", err)
	}
	for k, ent := range doc.Entries {
		if ent == nil || strings.TrimSpace(k) == "" {
			continue
		}
		if err := m.validateInsideRoot(ent.LocalDir); err != nil {
			continue
		}
		m.entries[k] = ent
	}
	return m.rebuildAccountingLocked()
}

func (m *SpoolManager) persistIndexLocked() error {
	return m.persistEntriesLocked(m.entries)
}

func (m *SpoolManager) persistEntriesLocked(entries map[string]*SpoolEntry) error {
	doc := spoolIndexFile{
		Version: 1,
		Entries: entries,
	}
	raw, err := json.MarshalIndent(doc, "", "  ")
	if err != nil {
		return fmt.Errorf("logfunnel: encode spool index: %w", err)
	}
	raw = append(raw, '\n')

	indexPath := filepath.Join(m.rootAbs, spoolIndexFilename)
	tmpFile, err := os.CreateTemp(m.rootAbs, ".spool-index-*.tmp")
	if err != nil {
		return ClassifyIOError(err, "spool_index_create_temp")
	}
	tmpPath := tmpFile.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpPath)
		}
	}()
	if _, err := tmpFile.Write(raw); err != nil {
		_ = tmpFile.Close()
		return ClassifyIOError(err, "spool_index_write")
	}
	if err := tmpFile.Sync(); err != nil {
		_ = tmpFile.Close()
		return ClassifyIOError(err, "spool_index_fsync")
	}
	if err := tmpFile.Close(); err != nil {
		return ClassifyIOError(err, "spool_index_close")
	}
	if err := os.Chmod(tmpPath, 0o600); err != nil {
		return fmt.Errorf("logfunnel: chmod spool index: %w", err)
	}
	if err := os.Rename(tmpPath, indexPath); err != nil {
		return ClassifyIOError(err, "spool_index_rename")
	}
	cleanup = false
	return nil
}
