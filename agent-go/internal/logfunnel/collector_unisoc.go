package logfunnel

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

const (
	// maxIncompleteDirRetries bounds retries when a UNISOC directory exists on device
	// with missing/empty/header-only unievent_info (write-in-progress guard, R1).
	maxIncompleteDirRetries = 5

	// maxBaselineInfoBytes caps lightweight unievent_info reads during FreezeBaseline.
	maxBaselineInfoBytes = 4 * 1024 * 1024
)

// hardlinkFile is indirection solely for deterministic cross-device fallback testing.
var hardlinkFile = os.Link

type pendingSettleEntry struct {
	dirName     string
	firstSeen   time.Time
	observation string
}

// UNISOCCollector implements the single-reconciler UNISOC uniview Stage 4B log funnel
// (ADR-0076 D2/D3, ADR-0032 D8, ADR-0062 D2.5):
//   - monitors ONLY /data/ylog/uniview_exception
//   - tracks per-directory remote content signatures (size+mtime/hash of unievent_info
//     combined with remote directory entry digest) so reused {Type}.{event_id} directories
//     (#2010) appending new crashes or committing/renaming archives post-baseline are
//     reliably detected without re-pulling unchanged historical directories
//   - validates archive candidates physically and enforces bounded settle before emitting
//   - handles write-in-progress races (missing/empty unievent_info is retried, NEVER
//     permanently black-holed)
//   - enforces #2083 normalboot filtering and ADR-0062 §3 canonical occurrence_key
//   - separates transient device-offline jitter from permanent data loss (R4)
type UNISOCCollector struct {
	dev   DeviceClient
	spool *SpoolManager
	cfg   CollectorConfig

	mu                 sync.Mutex
	emitHealthFn       func(*agentv2.CollectorHealthReport)
	emitOccFn          func(*agentv2.LogOccurrenceSummary)
	buildVersion       string
	baselineFrozen     int64
	lastPollOK         int64
	lastHealth         agentv2.CollectorHealthStatus
	dirProcessedSig    map[string]string
	baselineOccKeys    map[string]struct{}
	baselineArchives   map[string]map[string]struct{}
	seenOccKeys        map[string]struct{}
	seenArchives       map[string]map[string]struct{}
	pendingSettle      map[string]*pendingSettleEntry
	pullFailures       map[string]int
	incompleteAttempts map[string]int
	seq                uint64
	emittedCount       uint64
	permanentLoss      bool
}

// NewUNISOCCollector constructs a fresh UNISOC uniview single-reconciler collector.
func NewUNISOCCollector(dev DeviceClient, spool *SpoolManager, cfg CollectorConfig) *UNISOCCollector {
	return &UNISOCCollector{
		dev:                dev,
		spool:              spool,
		cfg:                cfg.withDefaults(),
		lastHealth:         agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_UNSPECIFIED,
		dirProcessedSig:    make(map[string]string),
		baselineOccKeys:    make(map[string]struct{}),
		baselineArchives:   make(map[string]map[string]struct{}),
		seenOccKeys:        make(map[string]struct{}),
		seenArchives:       make(map[string]map[string]struct{}),
		pendingSettle:      make(map[string]*pendingSettleEntry),
		pullFailures:       make(map[string]int),
		incompleteAttempts: make(map[string]int),
	}
}

// SetEmitters installs fenced Stage 4B/5B callbacks (engine.CollectorEmitterAware).
func (c *UNISOCCollector) SetEmitters(
	emitHealth func(*agentv2.CollectorHealthReport),
	emitOcc func(*agentv2.LogOccurrenceSummary),
) {
	c.mu.Lock()
	c.emitHealthFn = emitHealth
	c.emitOccFn = emitOcc
	c.mu.Unlock()
}

// SetBuildVersion pre-populates build version captured by PlatformRoutingCollector.
func (c *UNISOCCollector) SetBuildVersion(build string) {
	c.mu.Lock()
	c.buildVersion = strings.TrimSpace(build)
	c.mu.Unlock()
}

// FreezeBaseline snapshots existing directories under /data/ylog/uniview_exception
// strictly AFTER Stage 2 and BEFORE Stage 3: records each baseline directory's
// remote unievent_info content signature and existing occurrence_keys (reading ONLY
// the lightweight metadata file, never pulling historical dumps) so unchanged old
// events are excluded while later appends to reused directories (#2010) ARE captured.
func (c *UNISOCCollector) FreezeBaseline(ctx context.Context, info engine.JobInfo) (int64, error) {
	if err := ctx.Err(); err != nil {
		return 0, err
	}
	if c.dev == nil {
		return 0, errors.New("logfunnel(unisoc): nil DeviceClient")
	}

	c.mu.Lock()
	needBuild := c.buildVersion == ""
	c.mu.Unlock()
	if needBuild {
		if meta, err := ProbeDeviceMetadata(ctx, c.dev, info.DeviceSerial); err == nil {
			c.mu.Lock()
			c.buildVersion = meta.BuildVersion
			c.mu.Unlock()
		}
	}

	dirs, err := c.listUniviewDirs(ctx, info.DeviceSerial)
	if err != nil {
		he := ClassifyIOError(err, "unisoc_freeze_baseline")
		c.setHealth(he.CollectorHealthStatus(), true)
		return 0, he
	}

	baseSigs := make(map[string]string, len(dirs))
	baseKeys := make(map[string]struct{})
	baseArchives := make(map[string]map[string]struct{})
	for _, dirName := range dirs {
		if err := ctx.Err(); err != nil {
			return 0, err
		}
		infoSig, exists, statErr := c.probeUniviewInfoSig(ctx, info.DeviceSerial, dirName)
		if statErr != nil {
			if engine.HealthStatusFromError(statErr) == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED {
				he := ClassifyIOError(statErr, "unisoc_baseline_stat:"+dirName)
				c.setHealth(he.CollectorHealthStatus(), true)
				return 0, he
			}
			continue
		}
		if !exists {
			// Directory exists without unievent_info yet: do NOT mark processed so
			// post-baseline writes into it are not missed.
			continue
		}
		entries, listErr := c.listUniviewSubdirEntries(ctx, info.DeviceSerial, dirName)
		if listErr != nil {
			if engine.HealthStatusFromError(listErr) == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED {
				he := ClassifyIOError(listErr, "unisoc_baseline_list:"+dirName)
				c.setHealth(he.CollectorHealthStatus(), true)
				return 0, he
			}
			continue
		}
		archSet := make(map[string]struct{})
		for _, ent := range entries {
			if ent.Name == "" || ent.Name == "." || ent.Name == ".." {
				continue
			}
			if (ent.Mode & posixTypeMask) == posixTypeLink {
				continue
			}
			if isUniviewArchiveEntryName(ent.Name) {
				archSet[ent.Name] = struct{}{}
			}
		}
		if len(archSet) > 0 {
			baseArchives[dirName] = archSet
		}
		sig := infoSig + "|e=" + digestRemoteDirEntries(entries)
		text, pullErr := c.pullUniviewInfoText(ctx, info.DeviceSerial, dirName)
		if pullErr != nil {
			if isPermissionDeniedError(pullErr) {
				he := ClassifyIOError(pullErr, "unisoc_baseline_pull:"+dirName)
				c.setHealth(he.CollectorHealthStatus(), true)
				return 0, he
			}
			if isNotFoundError(pullErr) {
				// Disappeared between Stat64 and Pull; do not mark processed.
				continue
			}
		} else {
			res := ParseUnieventInfoText(text, dirName)
			remoteDir := path.Join(UnisocUniviewRoot, dirName)
			for _, occ := range res.Occurrences {
				if key := ComputeOccurrenceKey(
					agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC,
					info.DeviceSerial,
					remoteDir,
					occ.RawTimestamp,
					occ.RawEventType,
				); key != "" {
					baseKeys[key] = struct{}{}
				}
			}
			// Include content digest in baseline signature so even same-size same-mtime
			// updates inside reused directories are detected cleanly.
			sum := sha256.Sum256([]byte(text))
			sig = sig + "|h=" + hex.EncodeToString(sum[:8])
		}
		baseSigs[dirName] = sig
	}

	nowMs := c.cfg.Clock().UnixMilli()
	c.mu.Lock()
	for d, s := range baseSigs {
		c.dirProcessedSig[d] = s
	}
	for k := range baseKeys {
		c.baselineOccKeys[k] = struct{}{}
	}
	for d, archs := range baseArchives {
		dst := c.baselineArchives[d]
		if dst == nil {
			dst = make(map[string]struct{}, len(archs))
			c.baselineArchives[d] = dst
		}
		for name := range archs {
			dst[name] = struct{}{}
		}
	}
	c.baselineFrozen = nowMs
	c.lastPollOK = nowMs
	c.lastHealth = agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK
	c.mu.Unlock()

	c.emitHealth(info, agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK, fmt.Sprintf("unisoc_baseline_frozen:%d_dirs,%d_occs", len(dirs), len(baseKeys)))
	return nowMs, nil
}

// Run executes the isolated Stage 4B polling loop until ctx cancels.
func (c *UNISOCCollector) Run(
	ctx context.Context,
	info engine.JobInfo,
	emitHealth func(*agentv2.CollectorHealthReport),
	emitOccurrence func(*agentv2.LogOccurrenceSummary),
) error {
	if emitHealth != nil || emitOccurrence != nil {
		c.SetEmitters(emitHealth, emitOccurrence)
	}
	pollTicker := time.NewTicker(c.cfg.PollInterval)
	defer pollTicker.Stop()
	healthTicker := time.NewTicker(c.cfg.HealthInterval)
	defer healthTicker.Stop()

	c.pollOnce(ctx, info)

	for {
		select {
		case <-ctx.Done():
			return nil
		case <-pollTicker.C:
			c.pollOnce(ctx, info)
		case <-healthTicker.C:
			c.mu.Lock()
			st := c.lastHealth
			c.mu.Unlock()
			if st == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_UNSPECIFIED {
				st = agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK
			}
			c.emitHealth(info, st, "unisoc_periodic_heartbeat")
		}
	}
}

// FlushFinal performs one final Stage 5B drain pass (forcing any pending settle
// occurrences to materialize to preserve Count/MTBF) and returns the authoritative watermark.
func (c *UNISOCCollector) FlushFinal(ctx context.Context, info engine.JobInfo) (engine.CollectorWatermark, error) {
	if err := ctx.Err(); err != nil {
		return c.snapshotWatermark(false), err
	}
	pollErr := c.pollOnceWithMode(ctx, info, true)
	wm := c.snapshotWatermark(pollErr == nil)
	if pollErr != nil {
		c.emitHealth(info, wm.LastHealth, "unisoc_flush_final_error:"+pollErr.Error())
		return wm, pollErr
	}
	c.emitHealth(info, wm.LastHealth, fmt.Sprintf("unisoc_flush_final_complete:seq=%d,occ=%d", wm.FinalSeq, wm.OccurrenceCount))
	return wm, nil
}

func (c *UNISOCCollector) pollOnce(ctx context.Context, info engine.JobInfo) error {
	return c.pollOnceWithMode(ctx, info, false)
}

func (c *UNISOCCollector) pollOnceWithMode(ctx context.Context, info engine.JobInfo, flushFinal bool) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	dirs, err := c.listUniviewDirs(ctx, info.DeviceSerial)
	if err != nil {
		he := ClassifyIOError(err, "unisoc_list:"+UnisocUniviewRoot)
		// R4: transient list/offline error does NOT set permanentLoss; subsequent
		// healthy poll + clean FlushFinal recovers health and watermark.
		c.setHealth(he.CollectorHealthStatus(), he.Status == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL)
		c.emitHealth(info, he.CollectorHealthStatus(), he.Error())
		return he
	}

	var firstErr error
	for _, dirName := range dirs {
		if err := ctx.Err(); err != nil {
			return err
		}

		infoSig, exists, statErr := c.probeUniviewInfoSig(ctx, info.DeviceSerial, dirName)
		if statErr != nil {
			he := ClassifyIOError(statErr, "unisoc_stat:"+dirName)
			c.setHealth(he.CollectorHealthStatus(), false)
			c.emitHealth(info, he.CollectorHealthStatus(), he.Error())
			if firstErr == nil {
				firstErr = he
			}
			continue
		}
		if !exists {
			// R1 write-in-progress race: directory created before unievent_info is flushed.
			// Never record in dirProcessedSig so the next poll picks up the finished file.
			continue
		}

		entries, listErr := c.listUniviewSubdirEntries(ctx, info.DeviceSerial, dirName)
		if listErr != nil {
			if isNotFoundError(listErr) {
				// Disappeared between Stat64 and List; do not mark processed.
				continue
			}
			he := ClassifyIOError(listErr, "unisoc_list:"+dirName)
			c.setHealth(he.CollectorHealthStatus(), false)
			c.emitHealth(info, he.CollectorHealthStatus(), he.Error())
			if firstErr == nil {
				firstErr = he
			}
			continue
		}
		remoteSig := infoSig + "|e=" + digestRemoteDirEntries(entries)

		c.mu.Lock()
		prevSig := c.dirProcessedSig[dirName]
		fails := c.pullFailures[dirName+"|"+remoteSig]
		hasPending := c.hasPendingSettleForDirLocked(dirName)
		c.mu.Unlock()

		// Fast path: skip unchanged directories ONLY when no occurrence is waiting to settle.
		if !hasPending && prevSig != "" && (prevSig == remoteSig || strings.HasPrefix(prevSig, remoteSig+"|h=")) {
			continue
		}
		if fails >= maxPullAttemptsPerEntry {
			continue
		}

		finalSig, markDone, ingestErr := c.ingestDir(ctx, info, dirName, remoteSig, flushFinal)
		if ingestErr != nil {
			he := ClassifyIOError(ingestErr, "ingest_unisoc:"+dirName)
			failKey := dirName + "|" + remoteSig
			c.mu.Lock()
			c.pullFailures[failKey]++
			exhausted := c.pullFailures[failKey] >= maxPullAttemptsPerEntry
			if exhausted || he.Status == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL {
				c.permanentLoss = true
			}
			c.lastHealth = he.CollectorHealthStatus()
			c.mu.Unlock()
			c.emitHealth(info, he.CollectorHealthStatus(), he.Error())
			if firstErr == nil {
				firstErr = he
			}
			continue
		}

		c.mu.Lock()
		delete(c.pullFailures, dirName+"|"+remoteSig)
		if markDone {
			c.dirProcessedSig[dirName] = finalSig
			delete(c.incompleteAttempts, dirName+"|"+remoteSig)
		}
		c.mu.Unlock()
	}

	if firstErr == nil {
		nowMs := c.cfg.Clock().UnixMilli()
		var recovered bool
		c.mu.Lock()
		c.lastPollOK = nowMs
		if !c.permanentLoss && c.lastHealth != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK {
			if c.lastHealth != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_UNSPECIFIED {
				recovered = true
			}
			c.lastHealth = agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK
		}
		c.mu.Unlock()
		if recovered {
			c.emitHealth(info, agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK, "unisoc_collector_recovered")
		}
	}
	return firstErr
}

// ingestDir pulls dirName into an isolated staging directory, parses ALL reportable
// occurrences, validates archive candidates with bounded settle (v1.2 §2.2/§2.3),
// emits ready unseen post-baseline occurrences with isolated spool directories and
// unique canonical occurrence_keys, and returns (effectiveSig, markProcessed, err).
func (c *UNISOCCollector) ingestDir(
	ctx context.Context,
	info engine.JobInfo,
	dirName string,
	remoteSig string,
	flushFinal bool,
) (string, bool, error) {
	stagingParent := ""
	if c.spool != nil {
		if err := c.spool.CheckQuota(0); err != nil {
			return "", false, err
		}
		stagingParent = c.spool.Root()
	}
	tmpDir, err := os.MkdirTemp(stagingParent, ".unisoc-pull-*")
	if err != nil {
		return "", false, ClassifyIOError(err, "mktemp_unisoc_pull")
	}
	defer func() {
		_ = os.RemoveAll(tmpDir)
	}()

	remotePath := path.Join(UnisocUniviewRoot, dirName)
	if _, err := PullRemoteDir(ctx, c.dev, info.DeviceSerial, remotePath, tmpDir, c.cfg.PullLimits); err != nil {
		return "", false, err
	}

	// Compute content hash of pulled unievent_info for accurate revision signature.
	effectiveSig := remoteSig
	if rawInfo, rErr := readLocalUniviewInfo(tmpDir); rErr == nil {
		sum := sha256.Sum256(rawInfo)
		effectiveSig = remoteSig + "|h=" + hex.EncodeToString(sum[:8])
	}

	parseRes := ParseUnisocEventDirOccurrences(tmpDir, dirName)
	switch parseRes.State {
	case UnisocParseIncomplete:
		// R1 write-in-progress guard: do NOT permanently drop while file may still be flushing.
		// After maxIncompleteDirRetries on the exact same signature, cache effectiveSig so we
		// stop re-pulling an orphan empty dir, while still detecting any future growth!
		attemptKey := dirName + "|" + remoteSig
		c.mu.Lock()
		c.incompleteAttempts[attemptKey]++
		attempts := c.incompleteAttempts[attemptKey]
		c.mu.Unlock()
		if attempts >= maxIncompleteDirRetries {
			return effectiveSig, true, nil
		}
		return "", false, nil

	case UnisocParseNormalbootOnly:
		// #2083 invariant: normalboot-only dir is NOT a reportable anomaly.
		// Clear any stale pending settle entries and record effectiveSig so unchanged
		// dir isn't re-pulled, while any later crash appended will change remoteSig.
		c.clearPendingSettleForDir(dirName)
		return effectiveSig, true, nil
	}

	c.mu.Lock()
	buildVer := c.buildVersion
	c.mu.Unlock()
	if buildVer == "" && parseRes.SoftwareVersion != "" && !strings.EqualFold(parseRes.SoftwareVersion, "unknown") {
		buildVer = parseRes.SoftwareVersion
	}

	type pendingOcc struct {
		meta   UnisocEventMetadata
		occKey string
	}
	var toEmit []pendingOcc
	seenBatch := make(map[string]struct{}, len(parseRes.Occurrences))
	c.mu.Lock()
	for _, occ := range parseRes.Occurrences {
		occKey := ComputeOccurrenceKey(
			agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC,
			info.DeviceSerial,
			remotePath,
			occ.RawTimestamp,
			occ.RawEventType,
		)
		if occKey == "" {
			continue
		}
		if _, inBase := c.baselineOccKeys[occKey]; inBase {
			continue
		}
		if _, inSeen := c.seenOccKeys[occKey]; inSeen {
			continue
		}
		if _, inBatch := seenBatch[occKey]; inBatch {
			continue
		}
		seenBatch[occKey] = struct{}{}
		toEmit = append(toEmit, pendingOcc{meta: occ, occKey: occKey})
	}
	excludedArchives := c.excludedArchivesForDirLocked(dirName)
	c.mu.Unlock()

	if len(toEmit) == 0 {
		c.clearPendingSettleForDir(dirName)
		return effectiveSig, true, nil
	}

	usedArchives := make(map[string]struct{})
	activePending := make(map[string]struct{})
	isRebootDir := strings.HasPrefix(strings.ToLower(dirName), "reboot")
	now := c.cfg.Clock()
	nowMs := now.UnixMilli()
	pendingCount := 0

	for _, item := range toEmit {
		match := matchUniviewArchiveInDir(tmpDir, item.meta, excludedArchives, usedArchives)
		if match.Name != "" {
			usedArchives[match.Name] = struct{}{}
		}

		c.mu.Lock()
		settle, ok := c.pendingSettle[item.occKey]
		if !ok {
			settle = &pendingSettleEntry{
				dirName:   dirName,
				firstSeen: now,
			}
			c.pendingSettle[item.occKey] = settle
		}
		firstSeen := settle.firstSeen
		prevObs := settle.observation
		c.mu.Unlock()

		ready, nextObs := evaluateArchiveSettle(
			match,
			prevObs,
			firstSeen,
			now,
			c.cfg.ArchiveSettleWindow,
			isRebootDir,
			flushFinal,
		)
		if !ready {
			c.mu.Lock()
			if cur := c.pendingSettle[item.occKey]; cur != nil {
				cur.observation = nextObs
			}
			c.mu.Unlock()
			activePending[item.occKey] = struct{}{}
			pendingCount++
			continue
		}

		var targetDir string
		if c.spool != nil {
			dir, err := c.spool.OccurrenceDir(info.JobID, item.occKey)
			if err != nil {
				return "", false, err
			}
			alreadyRegistered := c.spool.HasEntry(item.occKey)
			if err := os.MkdirAll(filepath.Dir(dir), 0o700); err != nil {
				return "", false, ClassifyIOError(err, "mkdir_unisoc_spool_parent")
			}
			if err := linkOrCopyDirContentsFiltered(tmpDir, dir, match.Name); err != nil {
				if !alreadyRegistered {
					_ = os.Remove(filepath.Dir(dir))
				}
				return "", false, err
			}
			targetDir = dir
			if err := c.spool.Register(SpoolEntry{
				OccurrenceKey:   item.occKey,
				JobID:           info.JobID,
				PlanRunID:       info.PlanRunID,
				RootPlanRunID:   info.RootPlanRunID,
				HostID:          info.HostID,
				DeviceSerial:    info.DeviceSerial,
				Platform:        PlatformTag(agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC),
				BuildVersion:    buildVer,
				EventDirName:    dirName,
				LocalDir:        targetDir,
				CreatedAtUnixMs: nowMs,
			}); err != nil {
				if !alreadyRegistered {
					_ = os.RemoveAll(targetDir)
					_ = os.Remove(filepath.Dir(targetDir))
				}
				return "", false, err
			}
		}

		c.mu.Lock()
		delete(c.pendingSettle, item.occKey)
		c.seenOccKeys[item.occKey] = struct{}{}
		if match.Name != "" {
			if c.seenArchives[dirName] == nil {
				c.seenArchives[dirName] = make(map[string]struct{})
			}
			c.seenArchives[dirName][match.Name] = struct{}{}
		}
		c.seq++
		seq := c.seq
		c.emittedCount++
		health := c.lastHealth
		if health == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_UNSPECIFIED {
			health = agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK
		}
		emitFn := c.emitOccFn
		c.mu.Unlock()

		occurredAtMs := item.meta.OccurredAtMs
		if occurredAtMs <= 0 {
			occurredAtMs = nowMs
		}
		sig := BuildIssueSignature(agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC, item.meta.EventSubtype, item.meta.PackageName, item.meta.RebootReason)
		risk := ClassifyRiskLevel(item.meta.EventSubtype, item.meta.EventName, item.meta.RebootReason+" "+item.meta.SummaryExcerpt)

		if emitFn != nil {
			emitFn(&agentv2.LogOccurrenceSummary{
				PlanRunId:         info.PlanRunID,
				RootPlanRunId:     info.RootPlanRunID,
				JobId:             info.JobID,
				HostId:            info.HostID,
				DeviceSerial:      info.DeviceSerial,
				Platform:          agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC,
				BuildVersion:      buildVer,
				OccurrenceKey:     item.occKey,
				IssueSignature:    sig,
				RiskLevel:         risk,
				EventDirName:      dirName,
				SummaryExcerpt:    item.meta.SummaryExcerpt,
				OccurredAtUnixMs:  occurredAtMs,
				CollectorHealth:   health,
				ExecutionEpoch:    info.ExecutionEpoch,
				LeaseFencingToken: info.LeaseFencingToken,
				StreamSeq:         seq,
			})
		}
	}

	c.mu.Lock()
	for k, entry := range c.pendingSettle {
		if entry.dirName == dirName {
			if _, keep := activePending[k]; !keep {
				delete(c.pendingSettle, k)
			}
		}
	}
	c.mu.Unlock()

	if pendingCount > 0 {
		// Keep dirName unmarked in dirProcessedSig so the next poll keeps observing it.
		return effectiveSig, false, nil
	}
	return effectiveSig, true, nil
}

func (c *UNISOCCollector) excludedArchivesForDirLocked(dirName string) map[string]struct{} {
	base := c.baselineArchives[dirName]
	seen := c.seenArchives[dirName]
	out := make(map[string]struct{}, len(base)+len(seen))
	for name := range base {
		out[name] = struct{}{}
	}
	for name := range seen {
		out[name] = struct{}{}
	}
	return out
}

func (c *UNISOCCollector) hasPendingSettleForDirLocked(dirName string) bool {
	for _, entry := range c.pendingSettle {
		if entry.dirName == dirName {
			return true
		}
	}
	return false
}

func (c *UNISOCCollector) clearPendingSettleForDir(dirName string) {
	c.mu.Lock()
	for k, entry := range c.pendingSettle {
		if entry.dirName == dirName {
			delete(c.pendingSettle, k)
		}
	}
	c.mu.Unlock()
}

func (c *UNISOCCollector) listUniviewSubdirEntries(ctx context.Context, serial, dirName string) ([]adb.DirEntry, error) {
	remoteDir := path.Join(UnisocUniviewRoot, dirName)
	entries, err := c.dev.List(ctx, serial, remoteDir)
	if err == nil {
		return entries, nil
	}
	if isPermissionDeniedError(err) {
		return nil, &HealthError{
			Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED,
			Detail: remoteDir,
			Err:    err,
		}
	}
	return nil, err
}

func (c *UNISOCCollector) probeUniviewInfoSig(ctx context.Context, serial, dirName string) (string, bool, error) {
	for _, fname := range []string{UniviewInfoFilename, UniviewInfoLegacyFilename} {
		remoteInfo := path.Join(UnisocUniviewRoot, dirName, fname)
		st, err := c.dev.Stat64(ctx, serial, remoteInfo)
		if err == nil {
			if st.Size == 0 {
				// Empty unievent_info is still being written.
				return "", false, nil
			}
			return fmt.Sprintf("f=%s:sz=%d:mt=%d", fname, st.Size, st.ModTime.UnixNano()), true, nil
		}
		if isPermissionDeniedError(err) {
			return "", false, &HealthError{
				Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED,
				Detail: remoteInfo,
				Err:    err,
			}
		}
		if !isNotFoundError(err) {
			return "", false, ClassifyIOError(err, "stat_unievent_info:"+remoteInfo)
		}
	}
	return "", false, nil
}

func (c *UNISOCCollector) pullUniviewInfoText(ctx context.Context, serial, dirName string) (string, error) {
	for _, fname := range []string{UniviewInfoFilename, UniviewInfoLegacyFilename} {
		remoteInfo := path.Join(UnisocUniviewRoot, dirName, fname)
		var buf bytes.Buffer
		lw := &limitedBytesWriter{buf: &buf, limit: maxBaselineInfoBytes}
		if _, err := c.dev.Pull(ctx, serial, remoteInfo, lw); err == nil {
			return buf.String(), nil
		} else if !isNotFoundError(err) {
			return "", err
		}
	}
	return "", os.ErrNotExist
}

type limitedBytesWriter struct {
	buf   *bytes.Buffer
	limit int
}

func (l *limitedBytesWriter) Write(p []byte) (int, error) {
	if l.buf.Len()+len(p) > l.limit {
		return 0, fmt.Errorf("logfunnel: unievent_info exceeds %d bytes limit", l.limit)
	}
	return l.buf.Write(p)
}

func readLocalUniviewInfo(dir string) ([]byte, error) {
	raw, err := readFileBounded(filepath.Join(dir, UniviewInfoFilename), maxBaselineInfoBytes)
	if err == nil {
		return raw, nil
	}
	if !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	return readFileBounded(filepath.Join(dir, UniviewInfoLegacyFilename), maxBaselineInfoBytes)
}

// linkOrCopyDirContentsFiltered replicates srcDir into dstDir atomically, preferring
// same-filesystem hardlinks for regular files to avoid N× disk amplification on
// reused UNISOC directories and safely falling back to copy on cross-device or
// hardlink errors. Any top-level entry matching isUniviewArchiveEntryName is included
// ONLY when its name equals keepArchiveName (isolating baseline, corrupt, and sibling
// occurrence archives from this occurrence's spool directory).
func linkOrCopyDirContentsFiltered(srcDir, dstDir, keepArchiveName string) error {
	parentDir := filepath.Dir(dstDir)
	if err := os.MkdirAll(parentDir, 0o700); err != nil {
		return ClassifyIOError(err, "mkdir_link_parent")
	}
	stageDir, err := os.MkdirTemp(parentDir, ".unisoc-link-*")
	if err != nil {
		return ClassifyIOError(err, "mktemp_link_stage")
	}
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.RemoveAll(stageDir)
		}
	}()

	err = filepath.WalkDir(srcDir, func(p string, d fs.DirEntry, wErr error) error {
		if wErr != nil {
			return wErr
		}
		if p == srcDir {
			return nil
		}
		rel, err := filepath.Rel(srcDir, p)
		if err != nil {
			return err
		}
		if filepath.Dir(rel) == "." && isUniviewArchiveEntryName(rel) && rel != keepArchiveName {
			if d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		if d.Type()&os.ModeSymlink != 0 {
			return nil
		}
		dstPath := filepath.Join(stageDir, rel)
		if d.IsDir() {
			return os.MkdirAll(dstPath, 0o700)
		}
		if !d.Type().IsRegular() {
			return nil
		}
		if linkErr := hardlinkFile(p, dstPath); linkErr == nil {
			return nil
		}
		return copySingleFile(p, dstPath)
	})
	if err != nil {
		return err
	}
	if err := replaceDirAtomically(stageDir, dstDir); err != nil {
		return err
	}
	cleanup = false
	return nil
}

func copySingleFile(srcPath, dstPath string) error {
	in, err := os.Open(srcPath)
	if err != nil {
		return err
	}
	out, err := os.OpenFile(dstPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o600)
	if err != nil {
		_ = in.Close()
		return ClassifyIOError(err, "open_copy_dst")
	}
	_, copyErr := io.Copy(out, in)
	closeErr := out.Close()
	_ = in.Close()
	if copyErr != nil {
		return ClassifyIOError(copyErr, "copy_spool_file")
	}
	if closeErr != nil {
		return ClassifyIOError(closeErr, "close_copy_file")
	}
	return nil
}

func (c *UNISOCCollector) listUniviewDirs(ctx context.Context, serial string) ([]string, error) {
	entries, err := c.dev.List(ctx, serial, UnisocUniviewRoot)
	if err == nil {
		out := make([]string, 0, len(entries))
		for _, ent := range entries {
			if !ent.IsDir() || ent.Name == "." || ent.Name == ".." || !isUniviewEventDirName(ent.Name) {
				continue
			}
			out = append(out, ent.Name)
		}
		sort.Strings(out)
		return out, nil
	}

	if isPermissionDeniedError(err) {
		return nil, &HealthError{
			Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED,
			Detail: UnisocUniviewRoot,
			Err:    err,
		}
	}
	if isNotFoundError(err) {
		return nil, nil
	}

	// R3 + N4: execute `ls -1p <root>` directly WITHOUT `[ -d ]` pre-check so parent
	// EACCES surfaces Permission denied explicitly (#3786), and trailing `/` ensures
	// regular files like `uniview.lock` are never mistaken for event directories.
	return listUniviewDirsViaShell(ctx, c.dev, serial, UnisocUniviewRoot)
}

func listUniviewDirsViaShell(ctx context.Context, dev DeviceClient, serial, rootPath string) ([]string, error) {
	sh, shErr := dev.ShellV2(ctx, serial, "ls -1p "+rootPath, adb.ShellOptions{})
	if shErr != nil {
		return nil, ClassifyIOError(shErr, "shell_ls:"+rootPath)
	}
	stdout := string(sh.Stdout)
	stderr := strings.TrimSpace(string(sh.Stderr))
	combined := strings.TrimSpace(stderr + " " + stdout)
	if sh.ExitCode != 0 {
		if isPermissionDeniedText(combined) {
			return nil, &HealthError{
				Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED,
				Detail: rootPath,
				Err:    errors.New(combined),
			}
		}
		if isNotFoundText(combined) {
			return nil, nil
		}
		return nil, ClassifyIOError(fmt.Errorf("ls exited %d: %s", sh.ExitCode, combined), "shell_ls:"+rootPath)
	}
	if isPermissionDeniedText(stderr) {
		return nil, &HealthError{
			Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED,
			Detail: rootPath,
			Err:    errors.New(stderr),
		}
	}
	var out []string
	for _, rawLine := range strings.Split(strings.ReplaceAll(stdout, "\r\n", "\n"), "\n") {
		entry := strings.TrimSpace(rawLine)
		if !strings.HasSuffix(entry, "/") {
			continue
		}
		name := strings.TrimSuffix(entry, "/")
		if isUniviewEventDirName(name) {
			out = append(out, name)
		}
	}
	sort.Strings(out)
	return out, nil
}

func isUniviewEventDirName(name string) bool {
	if name == "" || name == "." || name == ".." || strings.ContainsAny(name, "/\\\x00") {
		return false
	}
	idx := strings.IndexByte(name, '.')
	return idx > 0 && idx < len(name)-1
}

func (c *UNISOCCollector) setHealth(status agentv2.CollectorHealthStatus, permanentLoss bool) {
	c.mu.Lock()
	c.lastHealth = status
	if permanentLoss {
		c.permanentLoss = true
	}
	c.mu.Unlock()
}

func (c *UNISOCCollector) emitHealth(info engine.JobInfo, status agentv2.CollectorHealthStatus, detail string) {
	c.mu.Lock()
	emitFn := c.emitHealthFn
	baseline := c.baselineFrozen
	lastOK := c.lastPollOK
	seq := c.seq
	c.mu.Unlock()
	if emitFn == nil {
		return
	}
	emitFn(&agentv2.CollectorHealthReport{
		JobId:                  info.JobID,
		HostId:                 info.HostID,
		DeviceSerial:           info.DeviceSerial,
		Platform:               agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC,
		Status:                 status,
		Detail:                 truncateSummary(detail, 256),
		BaselineFrozenAtUnixMs: baseline,
		LastPollOkUnixMs:       lastOK,
		ExecutionEpoch:         info.ExecutionEpoch,
		LeaseFencingToken:      info.LeaseFencingToken,
		StreamSeq:              seq,
	})
}

func (c *UNISOCCollector) snapshotWatermark(finalPollOK bool) engine.CollectorWatermark {
	c.mu.Lock()
	defer c.mu.Unlock()
	st := c.lastHealth
	if st == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_UNSPECIFIED {
		st = agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK
	}
	complete := finalPollOK && !c.permanentLoss && st == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK
	return engine.CollectorWatermark{
		FinalSeq:               c.seq,
		OccurrenceCount:        c.emittedCount,
		Complete:               complete,
		BaselineFrozenAtUnixMs: c.baselineFrozen,
		LastHealth:             st,
	}
}
