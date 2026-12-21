package logfunnel

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

const spoolIndexFilename = "spool_index.json"

var (
	// ErrSpoolNotFound indicates no local spooled original exists for the occurrence_key.
	ErrSpoolNotFound = errors.New("logfunnel: spooled occurrence not found")

	// ErrUnsafeSpoolPath indicates a path escape outside the configured SpoolRoot.
	ErrUnsafeSpoolPath = errors.New("logfunnel: path escapes spool root")
)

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
// anomaly directories and enforces ADR-0076 D2.4 original-retention protection.
type SpoolManager struct {
	rootAbs   string
	retention time.Duration
	clock     func() time.Time

	mu      sync.RWMutex
	entries map[string]*SpoolEntry
}

// OpenSpool initializes root (mode 0700) and reloads any persisted spool_index.json.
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
		rootAbs:   absRoot,
		retention: retention,
		clock:     time.Now,
		entries:   make(map[string]*SpoolEntry),
	}
	if err := m.loadIndexLocked(); err != nil {
		return nil, err
	}
	return m, nil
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

// Register atomically records a pulled original directory in spool_index.json.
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
	entry.LocalDir = absDir

	nowMs := m.clock().UnixMilli()
	if entry.CreatedAtUnixMs <= 0 {
		entry.CreatedAtUnixMs = nowMs
	}
	if entry.RetentionUntilUnixMs <= 0 {
		entry.RetentionUntilUnixMs = m.clock().Add(m.retention).UnixMilli()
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
	cp := entry
	m.entries[entry.OccurrenceKey] = &cp
	return m.persistIndexLocked()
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
func (m *SpoolManager) PruneExpired(now time.Time) (pruned int, skippedProtected int, err error) {
	nowMs := now.UnixMilli()
	m.mu.Lock()
	defer m.mu.Unlock()

	var toDelete []string
	for key, ent := range m.entries {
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
			return pruned, skippedProtected, fmt.Errorf("logfunnel: prune %s: %w", key, rmErr)
		}
		toDelete = append(toDelete, key)
		pruned++
	}
	for _, key := range toDelete {
		delete(m.entries, key)
	}
	if len(toDelete) > 0 {
		if persistErr := m.persistIndexLocked(); persistErr != nil {
			return pruned, skippedProtected, persistErr
		}
	}
	return pruned, skippedProtected, nil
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
	raw, err := os.ReadFile(indexPath)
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
	return nil
}

func (m *SpoolManager) persistIndexLocked() error {
	doc := spoolIndexFile{
		Version: 1,
		Entries: m.entries,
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
