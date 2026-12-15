// Package updater implements ADR-0075 D4 pull-based atomic self-update and
// 30-second health-window automatic rollback for stp-agent (#3324).
//
// Security boundaries:
//   - Only component "stp-agent" may be self-updated by the unprivileged agent.
//     "stp-agent-priv" (ADR-0037) is root:root 0755 outside agent writable paths
//     and is always rejected fail-closed here.
//   - Candidate binaries are streamed from presigned URLs (zero redirects, zero
//     control-plane secrets) into a sibling temp file, verified against expected
//     SHA-256, fsynced, and swapped via atomic rename only after the known-good
//     binary is backed up with its SHA-256 persisted on disk.
//   - Overlapping updates are refused while an unverified pending release exists
//     so the known-good rollback backup can never be overwritten by an unverified
//     candidate.
package updater

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
)

const (
	pendingReleaseFilename = "pending_release.json"
	pendingResultFilename  = "pending_result.json"
)

// PendingReleaseState persists an in-flight binary swap across restarts so
// either the supervisor (`--supervise`) or the newly booted binary under systemd
// can commit promotion or roll back atomically within the health window.
type PendingReleaseState struct {
	ReleaseID           string `json:"release_id"`
	HostID              string `json:"host_id"`
	Component           string `json:"component"`
	PreviousVersion     string `json:"previous_version"`
	TargetVersion       string `json:"target_version"`
	PreviousBackupPath  string `json:"previous_backup_path"`
	PreviousSHA256      string `json:"previous_sha256"`
	TargetBinaryPath    string `json:"target_binary_path"`
	TargetSHA256        string `json:"target_sha256"`
	HealthWindowSeconds uint32 `json:"health_window_seconds"`
	SwitchedAtUnixMs    int64  `json:"switched_at_unix_ms"`
}

// PendingResultRecord persists an AgentReleaseResult until JetStream STP_EVENTS
// confirms publication, ensuring rollback/promotion audit reports survive restarts.
type PendingResultRecord struct {
	ReleaseID       string `json:"release_id"`
	HostID          string `json:"host_id"`
	Component       string `json:"component"`
	PreviousVersion string `json:"previous_version"`
	CurrentVersion  string `json:"current_version"`
	RolledBack      bool   `json:"rolled_back"`
	Detail          string `json:"detail"`
	ReportedAtMs    int64  `json:"reported_at_unix_ms"`
}

// ReadyMarker is written atomically by a supervised stp-agent child once it has
// connected to NATS, verified topology, verified local ADB (when required), and
// published its initial HostCapabilitiesSnapshot to KV (ADR-0075 D4).
type ReadyMarker struct {
	PID                   int    `json:"pid"`
	HostID                string `json:"host_id"`
	AgentVersion          string `json:"agent_version"`
	NATSOK                bool   `json:"nats_ok"`
	ADBOK                 bool   `json:"adb_ok"`
	CapabilitiesPublished bool   `json:"capabilities_published"`
	ReadyAtUnixMs         int64  `json:"ready_at_unix_ms"`
}

// WriteReadyMarker atomically writes a ReadyMarker JSON file for supervisor
// candidate health-window verification.
func WriteReadyMarker(path string, marker ReadyMarker) error {
	clean := strings.TrimSpace(path)
	if clean == "" {
		return errors.New("updater: ready marker path must not be empty")
	}
	dir := filepath.Dir(clean)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return fmt.Errorf("updater: mkdir ready marker dir: %w", err)
	}
	raw, err := json.MarshalIndent(marker, "", "  ")
	if err != nil {
		return err
	}
	return writeAtomicFile(dir, clean, raw, 0o600)
}

// ReadReadyMarker reads and decodes a ReadyMarker written by a supervised child.
// Returns (nil, nil) if the file does not exist yet.
func ReadReadyMarker(path string) (*ReadyMarker, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	var m ReadyMarker
	if err := json.Unmarshal(raw, &m); err != nil {
		return nil, fmt.Errorf("updater: decode ready marker: %w", err)
	}
	return &m, nil
}

// StateStore manages crash-safe atomic JSON state files under `<stateDir>/updater/`.
type StateStore struct {
	dir string
}

// OpenStateStore ensures `<dir>` exists with 0700 permissions.
func OpenStateStore(dir string) (*StateStore, error) {
	clean := strings.TrimSpace(dir)
	if clean == "" {
		return nil, errors.New("updater: state dir must not be empty")
	}
	if err := os.MkdirAll(clean, 0o700); err != nil {
		return nil, fmt.Errorf("updater: mkdir state dir %q: %w", clean, err)
	}
	return &StateStore{dir: clean}, nil
}

func (s *StateStore) pendingReleasePath() string {
	return filepath.Join(s.dir, pendingReleaseFilename)
}

func (s *StateStore) pendingResultPath() string {
	return filepath.Join(s.dir, pendingResultFilename)
}

// LoadPendingRelease returns (nil, nil) if no release is pending verification.
func (s *StateStore) LoadPendingRelease() (*PendingReleaseState, error) {
	raw, err := os.ReadFile(s.pendingReleasePath())
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	var st PendingReleaseState
	if err := json.Unmarshal(raw, &st); err != nil {
		return nil, fmt.Errorf("updater: decode pending_release.json: %w", err)
	}
	return &st, nil
}

// SavePendingRelease atomically persists st to disk (0600 + fsync + rename + dir fsync).
func (s *StateStore) SavePendingRelease(st *PendingReleaseState) error {
	raw, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return err
	}
	return writeAtomicFile(s.dir, s.pendingReleasePath(), raw, 0o600)
}

// ClearPendingRelease removes pending_release.json if present.
func (s *StateStore) ClearPendingRelease() error {
	if err := os.Remove(s.pendingReleasePath()); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	_ = syncDir(s.dir)
	return nil
}

// LoadPendingResult returns (nil, nil) if no unacknowledged release result is queued.
func (s *StateStore) LoadPendingResult() (*PendingResultRecord, error) {
	raw, err := os.ReadFile(s.pendingResultPath())
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	var rec PendingResultRecord
	if err := json.Unmarshal(raw, &rec); err != nil {
		return nil, fmt.Errorf("updater: decode pending_result.json: %w", err)
	}
	return &rec, nil
}

// SavePendingResult atomically persists rec to disk.
func (s *StateStore) SavePendingResult(rec *PendingResultRecord) error {
	raw, err := json.MarshalIndent(rec, "", "  ")
	if err != nil {
		return err
	}
	return writeAtomicFile(s.dir, s.pendingResultPath(), raw, 0o600)
}

// ClearPendingResult removes pending_result.json if present.
func (s *StateStore) ClearPendingResult() error {
	if err := os.Remove(s.pendingResultPath()); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	_ = syncDir(s.dir)
	return nil
}

func writeAtomicFile(dir, targetPath string, data []byte, mode os.FileMode) error {
	tmp, err := os.CreateTemp(dir, ".upd-*.tmp")
	if err != nil {
		return err
	}
	tmpPath := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpPath)
		}
	}()
	if err := tmp.Chmod(mode); err != nil {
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
		return err
	}
	_ = syncDir(dir)
	cleanup = false
	return nil
}

func copyFileAtomic(srcPath, dstPath string, mode os.FileMode) (string, error) {
	in, err := os.Open(srcPath)
	if err != nil {
		return "", err
	}
	defer in.Close()

	dstDir := filepath.Dir(dstPath)
	if err := os.MkdirAll(dstDir, 0o755); err != nil {
		return "", err
	}
	tmp, err := os.CreateTemp(dstDir, ".stp-backup-*.tmp")
	if err != nil {
		return "", err
	}
	tmpPath := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpPath)
		}
	}()

	if err := tmp.Chmod(mode); err != nil {
		_ = tmp.Close()
		return "", err
	}
	h := sha256.New()
	if _, err := io.Copy(io.MultiWriter(tmp, h), in); err != nil {
		_ = tmp.Close()
		return "", err
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return "", err
	}
	if err := tmp.Close(); err != nil {
		return "", err
	}
	if err := os.Rename(tmpPath, dstPath); err != nil {
		return "", err
	}
	_ = syncDir(dstDir)
	cleanup = false
	return hex.EncodeToString(h.Sum(nil)), nil
}

func sha256File(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func syncDir(dir string) error {
	d, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer d.Close()
	return d.Sync()
}
