package logfunnel

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

const maxPullAttemptsPerEntry = 3

// CollectorConfig tunes MTK and UNISOC single-reconciler 4B collectors.
type CollectorConfig struct {
	PollInterval        time.Duration
	HealthInterval      time.Duration
	ArchiveSettleWindow time.Duration
	PullLimits          PullLimits
	Clock               func() time.Time
}

func (c CollectorConfig) withDefaults() CollectorConfig {
	out := c
	if out.PollInterval <= 0 {
		out.PollInterval = DefaultPollInterval
	}
	if out.HealthInterval <= 0 {
		out.HealthInterval = DefaultHealthInterval
	}
	if out.ArchiveSettleWindow == 0 {
		out.ArchiveSettleWindow = DefaultArchiveSettleWindow
	}
	out.PullLimits = out.PullLimits.withDefaults()
	if out.Clock == nil {
		out.Clock = time.Now
	}
	return out
}

// MTKCollector implements the single-reconciler MTK AEE Stage 4B log funnel
// (ADR-0076 D2/D3): freezes /data/aee_exp/db_history and /data/vendor/aee_exp/db_history
// BEFORE Stage 3, pulls only post-baseline db.* directories into local HDD spool,
// parses ZZ_INTERNAL / __exp_main.txt, computes canonical ADR-0062 §3 occurrence_key
// (including full db_path + raw aee_ts + raw_event_type), and emits fenced
// LogOccurrenceSummary + CollectorHealthReport events.
type MTKCollector struct {
	dev   DeviceClient
	spool *SpoolManager
	cfg   CollectorConfig

	mu             sync.Mutex
	emitHealthFn   func(*agentv2.CollectorHealthReport)
	emitOccFn      func(*agentv2.LogOccurrenceSummary)
	buildVersion   string
	baselineFrozen int64
	lastPollOK     int64
	lastHealth     agentv2.CollectorHealthStatus
	seenLines      map[string]struct{}
	seenOccKeys    map[string]struct{}
	pullFailures   map[string]int
	seq            uint64
	emittedCount   uint64
	permanentLoss  bool
}

// NewMTKCollector constructs a fresh MTK AEE single-reconciler collector for one job.
func NewMTKCollector(dev DeviceClient, spool *SpoolManager, cfg CollectorConfig) *MTKCollector {
	return &MTKCollector{
		dev:          dev,
		spool:        spool,
		cfg:          cfg.withDefaults(),
		lastHealth:   agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_UNSPECIFIED,
		seenLines:    make(map[string]struct{}),
		seenOccKeys:  make(map[string]struct{}),
		pullFailures: make(map[string]int),
	}
}

// SetEmitters installs fenced Stage 4B/5B callbacks (engine.CollectorEmitterAware).
func (c *MTKCollector) SetEmitters(
	emitHealth func(*agentv2.CollectorHealthReport),
	emitOcc func(*agentv2.LogOccurrenceSummary),
) {
	c.mu.Lock()
	c.emitHealthFn = emitHealth
	c.emitOccFn = emitOcc
	c.mu.Unlock()
}

// SetBuildVersion pre-populates build version captured by PlatformRoutingCollector
// to avoid a duplicate getprop round-trip.
func (c *MTKCollector) SetBuildVersion(build string) {
	c.mu.Lock()
	c.buildVersion = strings.TrimSpace(build)
	c.mu.Unlock()
}

// FreezeBaseline snapshots pre-existing db_history entries strictly AFTER Stage 2
// and BEFORE Stage 3 so pre-test historical dumps are never ingested (#3936/#4033).
func (c *MTKCollector) FreezeBaseline(ctx context.Context, info engine.JobInfo) (int64, error) {
	if err := ctx.Err(); err != nil {
		return 0, err
	}
	if c.dev == nil {
		return 0, errors.New("logfunnel(mtk): nil DeviceClient")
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

	sysLines, sysErr := readDBHistoryViaShell(ctx, c.dev, info.DeviceSerial, MTKSystemAEERoot+"/db_history", AEETypeSystem)
	venLines, venErr := readDBHistoryViaShell(ctx, c.dev, info.DeviceSerial, MTKVendorAEERoot+"/db_history", AEETypeVendor)

	if sysErr != nil && venErr != nil {
		he := pickSevereHealthError(sysErr, venErr)
		c.setHealth(he.CollectorHealthStatus(), true)
		return 0, he
	}

	nowMs := c.cfg.Clock().UnixMilli()
	c.mu.Lock()
	for _, entry := range sysLines {
		c.seenLines[AEETypeSystem+"|"+entry.RawLine] = struct{}{}
	}
	for _, entry := range venLines {
		c.seenLines[AEETypeVendor+"|"+entry.RawLine] = struct{}{}
	}
	c.baselineFrozen = nowMs
	c.lastPollOK = nowMs
	if sysErr != nil || venErr != nil {
		// One root succeeded while the other failed (e.g. vendor root permission denied):
		// report degraded health explicitly without blocking the healthy root; if the
		// failure is transient, later clean polls may recover unless it persists through FlushFinal.
		he := pickSevereHealthError(sysErr, venErr)
		c.lastHealth = he.CollectorHealthStatus()
		if he.Status == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED ||
			he.Status == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL {
			c.permanentLoss = true
		}
	} else {
		c.lastHealth = agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK
	}
	c.mu.Unlock()

	if sysErr != nil || venErr != nil {
		he := pickSevereHealthError(sysErr, venErr)
		c.emitHealth(info, he.CollectorHealthStatus(), he.Error())
	} else {
		c.emitHealth(info, agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK, fmt.Sprintf("mtk_baseline_frozen:%d_entries", len(sysLines)+len(venLines)))
	}
	return nowMs, nil
}

// Run executes the isolated Stage 4B polling loop until ctx cancels.
func (c *MTKCollector) Run(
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
			c.emitHealth(info, st, "mtk_periodic_heartbeat")
		}
	}
}

// FlushFinal performs one final Stage 5B drain pass and returns the authoritative
// CollectorWatermark persisted into JobCompletionReport (ADR-0076 D3).
func (c *MTKCollector) FlushFinal(ctx context.Context, info engine.JobInfo) (engine.CollectorWatermark, error) {
	if err := ctx.Err(); err != nil {
		return c.snapshotWatermark(false), err
	}
	pollErr := c.pollOnce(ctx, info)
	wm := c.snapshotWatermark(pollErr == nil)
	if pollErr != nil {
		c.emitHealth(info, wm.LastHealth, "mtk_flush_final_error:"+pollErr.Error())
		return wm, pollErr
	}
	c.emitHealth(info, wm.LastHealth, fmt.Sprintf("mtk_flush_final_complete:seq=%d,occ=%d", wm.FinalSeq, wm.OccurrenceCount))
	return wm, nil
}

func (c *MTKCollector) pollOnce(ctx context.Context, info engine.JobInfo) error {
	if err := ctx.Err(); err != nil {
		return err
	}

	type rootSpec struct {
		path    string
		aeeType string
	}
	roots := []rootSpec{
		{path: MTKSystemAEERoot + "/db_history", aeeType: AEETypeSystem},
		{path: MTKVendorAEERoot + "/db_history", aeeType: AEETypeVendor},
	}

	var firstErr error
	anyOK := false

	for _, r := range roots {
		if err := ctx.Err(); err != nil {
			return err
		}
		entries, err := readDBHistoryViaShell(ctx, c.dev, info.DeviceSerial, r.path, r.aeeType)
		if err != nil {
			he := ClassifyIOError(err, "read_db_history:"+r.path)
			// R4: transient offline/ADB poll errors update live health without
			// permanently poisoning Complete; recovery on a clean poll + FlushFinal
			// restores COLLECTOR_HEALTH_OK unless permanentLoss occurred.
			c.setHealth(he.CollectorHealthStatus(), he.Status == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL)
			c.emitHealth(info, he.CollectorHealthStatus(), he.Error())
			if firstErr == nil {
				firstErr = he
			}
			continue
		}
		anyOK = true

		for _, entry := range entries {
			if err := ctx.Err(); err != nil {
				return err
			}
			lineKey := r.aeeType + "|" + entry.RawLine
			c.mu.Lock()
			_, seen := c.seenLines[lineKey]
			fails := c.pullFailures[lineKey]
			c.mu.Unlock()
			if seen || fails >= maxPullAttemptsPerEntry {
				continue
			}

			if err := c.ingestEntry(ctx, info, entry); err != nil {
				he := ClassifyIOError(err, "ingest_mtk:"+entry.EventDirName)
				c.mu.Lock()
				c.pullFailures[lineKey]++
				if c.pullFailures[lineKey] >= maxPullAttemptsPerEntry ||
					he.Status == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL {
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
			c.seenLines[lineKey] = struct{}{}
			delete(c.pullFailures, lineKey)
			c.mu.Unlock()
		}
	}

	if anyOK && firstErr == nil {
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
			c.emitHealth(info, agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK, "mtk_collector_recovered")
		}
	}
	return firstErr
}

func (c *MTKCollector) ingestEntry(ctx context.Context, info engine.JobInfo, entry DBHistoryEntry) error {
	// R2: canonical ADR-0062 §3 occurrence_key includes full db_path (distinguishing
	// /data/aee_exp vs /data/vendor/aee_exp), raw device timestamp aee_ts (distinguishing
	// db.NN wrap-around), and raw_event_type.
	occKey := ComputeOccurrenceKey(
		agentv2.DevicePlatform_DEVICE_PLATFORM_MTK,
		info.DeviceSerial,
		entry.DBPath,
		entry.Timestamp,
		entry.RawEventType,
	)
	if occKey == "" {
		return fmt.Errorf("logfunnel(mtk): cannot derive canonical occurrence_key for %q", entry.DBPath)
	}

	c.mu.Lock()
	_, alreadyEmitted := c.seenOccKeys[occKey]
	buildVer := c.buildVersion
	c.mu.Unlock()
	if alreadyEmitted {
		return nil
	}

	var localDir string
	alreadyRegistered := false
	if c.spool != nil {
		if err := c.spool.CheckQuota(0); err != nil {
			return err
		}
		dir, err := c.spool.OccurrenceDir(info.JobID, occKey)
		if err != nil {
			return err
		}
		alreadyRegistered = c.spool.HasEntry(occKey)
		localDir = dir
	} else {
		tmp, err := os.MkdirTemp("", "stp-mtk-event-*")
		if err != nil {
			return ClassifyIOError(err, "mktemp_mtk_event")
		}
		localDir = tmp
		defer os.RemoveAll(tmp)
	}

	if _, err := PullRemoteDir(ctx, c.dev, info.DeviceSerial, entry.DBPath, localDir, c.cfg.PullLimits); err != nil {
		if c.spool != nil && !alreadyRegistered {
			_ = os.Remove(filepath.Dir(localDir))
		}
		return err
	}

	parsed := ParseMTKEventDir(localDir)
	subtype := parsed.EventSubtype
	if subtype == "" {
		subtype = entry.EventSubtype
	}
	pkg := parsed.PackageName
	if pkg == "" {
		pkg = entry.PackageName
	}
	excerpt := parsed.SummaryExcerpt
	if excerpt == "" {
		excerpt = truncateSummary(fmt.Sprintf("%s | %s | %s", subtype, pkg, entry.EventDirName), maxSummaryExcerptLen)
	}

	nowMs := c.cfg.Clock().UnixMilli()
	if c.spool != nil {
		if err := c.spool.Register(SpoolEntry{
			OccurrenceKey:   occKey,
			JobID:           info.JobID,
			PlanRunID:       info.PlanRunID,
			RootPlanRunID:   info.RootPlanRunID,
			HostID:          info.HostID,
			DeviceSerial:    info.DeviceSerial,
			Platform:        PlatformTag(agentv2.DevicePlatform_DEVICE_PLATFORM_MTK),
			BuildVersion:    buildVer,
			EventDirName:    entry.EventDirName,
			LocalDir:        localDir,
			CreatedAtUnixMs: nowMs,
		}); err != nil {
			if !alreadyRegistered {
				_ = os.RemoveAll(localDir)
				_ = os.Remove(filepath.Dir(localDir))
			}
			return err
		}
	}

	c.mu.Lock()
	c.seenOccKeys[occKey] = struct{}{}
	c.seq++
	seq := c.seq
	c.emittedCount++
	health := c.lastHealth
	if health == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_UNSPECIFIED {
		health = agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK
	}
	emitFn := c.emitOccFn
	c.mu.Unlock()

	sig := BuildIssueSignature(agentv2.DevicePlatform_DEVICE_PLATFORM_MTK, subtype, pkg, "")
	risk := ClassifyRiskLevel(subtype, entry.RawEventType, excerpt)

	if emitFn != nil {
		emitFn(&agentv2.LogOccurrenceSummary{
			PlanRunId:         info.PlanRunID,
			RootPlanRunId:     info.RootPlanRunID,
			JobId:             info.JobID,
			HostId:            info.HostID,
			DeviceSerial:      info.DeviceSerial,
			Platform:          agentv2.DevicePlatform_DEVICE_PLATFORM_MTK,
			BuildVersion:      buildVer,
			OccurrenceKey:     occKey,
			IssueSignature:    sig,
			RiskLevel:         risk,
			EventDirName:      entry.EventDirName,
			SummaryExcerpt:    excerpt,
			OccurredAtUnixMs:  nowMs,
			CollectorHealth:   health,
			ExecutionEpoch:    info.ExecutionEpoch,
			LeaseFencingToken: info.LeaseFencingToken,
			StreamSeq:         seq,
		})
	}
	return nil
}

// readDBHistoryViaShell executes `cat <historyPath>` directly WITHOUT `[ -e ]` pre-checks
// so parent-directory EACCES surfaces `Permission denied` reliably instead of being masked
// as missing (#3786 / R3).
func readDBHistoryViaShell(ctx context.Context, dev DeviceClient, serial, historyPath, aeeType string) ([]DBHistoryEntry, error) {
	sh, err := dev.ShellV2(ctx, serial, "cat "+historyPath, adb.ShellOptions{})
	if err != nil {
		return nil, ClassifyIOError(err, "shell_cat:"+historyPath)
	}
	stdout := string(sh.Stdout)
	stderr := strings.TrimSpace(string(sh.Stderr))

	if sh.ExitCode != 0 {
		combined := strings.TrimSpace(stderr + " " + stdout)
		if isPermissionDeniedText(combined) {
			return nil, &HealthError{
				Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED,
				Detail: historyPath,
				Err:    errors.New(combined),
			}
		}
		if isNotFoundText(combined) {
			return nil, nil
		}
		return nil, &HealthError{
			Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_ERROR,
			Detail: historyPath,
			Err:    fmt.Errorf("exit=%d %s", sh.ExitCode, combined),
		}
	}
	if isPermissionDeniedText(stderr) {
		return nil, &HealthError{
			Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED,
			Detail: historyPath,
			Err:    errors.New(stderr),
		}
	}

	var out []DBHistoryEntry
	for _, rawLine := range strings.Split(strings.ReplaceAll(stdout, "\r\n", "\n"), "\n") {
		if entry, ok := ParseDBHistoryLine(rawLine, aeeType); ok {
			out = append(out, entry)
		}
	}
	return out, nil
}

func (c *MTKCollector) setHealth(status agentv2.CollectorHealthStatus, permanentLoss bool) {
	c.mu.Lock()
	c.lastHealth = status
	if permanentLoss {
		c.permanentLoss = true
	}
	c.mu.Unlock()
}

func (c *MTKCollector) emitHealth(info engine.JobInfo, status agentv2.CollectorHealthStatus, detail string) {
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
		Platform:               agentv2.DevicePlatform_DEVICE_PLATFORM_MTK,
		Status:                 status,
		Detail:                 truncateSummary(detail, 256),
		BaselineFrozenAtUnixMs: baseline,
		LastPollOkUnixMs:       lastOK,
		ExecutionEpoch:         info.ExecutionEpoch,
		LeaseFencingToken:      info.LeaseFencingToken,
		StreamSeq:              seq,
	})
}

func (c *MTKCollector) snapshotWatermark(finalPollOK bool) engine.CollectorWatermark {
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

func pickSevereHealthError(a, b error) *HealthError {
	ha := ClassifyIOError(a, "root_a")
	hb := ClassifyIOError(b, "root_b")
	if ha == nil {
		return hb
	}
	if hb == nil {
		return ha
	}
	if ha.Status == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED ||
		ha.Status == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL {
		return ha
	}
	return hb
}
