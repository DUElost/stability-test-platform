package logfunnel

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

// UNISOCCollector implements the single-reconciler UNISOC uniview Stage 4B log funnel
// (ADR-0076 D2/D3, ADR-0032 D8): monitors ONLY /data/ylog/uniview_exception, freezes
// baseline directories BEFORE Stage 3, pulls post-baseline event directories into
// local HDD spool, parses unievent_info JSONL with #2083 normalboot filtering, and
// emits fenced LogOccurrenceSummary + CollectorHealthReport events.
type UNISOCCollector struct {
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
	seenDirs       map[string]struct{}
	seenOccKeys    map[string]struct{}
	pullFailures   map[string]int
	seq            uint64
	emittedCount   uint64
	degraded       bool
}

// NewUNISOCCollector constructs a fresh UNISOC uniview single-reconciler collector.
func NewUNISOCCollector(dev DeviceClient, spool *SpoolManager, cfg CollectorConfig) *UNISOCCollector {
	return &UNISOCCollector{
		dev:          dev,
		spool:        spool,
		cfg:          cfg.withDefaults(),
		lastHealth:   agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_UNSPECIFIED,
		seenDirs:     make(map[string]struct{}),
		seenOccKeys:  make(map[string]struct{}),
		pullFailures: make(map[string]int),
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
// strictly AFTER Stage 2 and BEFORE Stage 3 so pre-test anomalies are excluded.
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

	nowMs := c.cfg.Clock().UnixMilli()
	c.mu.Lock()
	for _, d := range dirs {
		c.seenDirs[d] = struct{}{}
	}
	c.baselineFrozen = nowMs
	c.lastPollOK = nowMs
	c.lastHealth = agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK
	c.mu.Unlock()

	c.emitHealth(info, agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK, fmt.Sprintf("unisoc_baseline_frozen:%d_dirs", len(dirs)))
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

// FlushFinal performs one final Stage 5B drain pass and returns the authoritative watermark.
func (c *UNISOCCollector) FlushFinal(ctx context.Context, info engine.JobInfo) (engine.CollectorWatermark, error) {
	if err := ctx.Err(); err != nil {
		return c.snapshotWatermark(false), err
	}
	pollErr := c.pollOnce(ctx, info)
	wm := c.snapshotWatermark(pollErr == nil)
	if pollErr != nil {
		c.emitHealth(info, wm.LastHealth, "unisoc_flush_final_error:"+pollErr.Error())
		return wm, pollErr
	}
	c.emitHealth(info, wm.LastHealth, fmt.Sprintf("unisoc_flush_final_complete:seq=%d,occ=%d", wm.FinalSeq, wm.OccurrenceCount))
	return wm, nil
}

func (c *UNISOCCollector) pollOnce(ctx context.Context, info engine.JobInfo) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	dirs, err := c.listUniviewDirs(ctx, info.DeviceSerial)
	if err != nil {
		he := ClassifyIOError(err, "unisoc_list:"+UnisocUniviewRoot)
		c.setHealth(he.CollectorHealthStatus(), true)
		c.emitHealth(info, he.CollectorHealthStatus(), he.Error())
		return he
	}

	var firstErr error
	for _, dirName := range dirs {
		if err := ctx.Err(); err != nil {
			return err
		}
		c.mu.Lock()
		_, seen := c.seenDirs[dirName]
		fails := c.pullFailures[dirName]
		c.mu.Unlock()
		if seen || fails >= maxPullAttemptsPerEntry {
			continue
		}

		if err := c.ingestDir(ctx, info, dirName); err != nil {
			he := ClassifyIOError(err, "ingest_unisoc:"+dirName)
			c.mu.Lock()
			c.pullFailures[dirName]++
			if c.pullFailures[dirName] >= maxPullAttemptsPerEntry {
				c.degraded = true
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
		c.seenDirs[dirName] = struct{}{}
		delete(c.pullFailures, dirName)
		c.mu.Unlock()
	}

	if firstErr == nil {
		nowMs := c.cfg.Clock().UnixMilli()
		c.mu.Lock()
		c.lastPollOK = nowMs
		if !c.degraded {
			c.lastHealth = agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK
		}
		c.mu.Unlock()
	}
	return firstErr
}

func (c *UNISOCCollector) ingestDir(ctx context.Context, info engine.JobInfo, dirName string) error {
	occKey := ComputeOccurrenceKey(agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC, info.DeviceSerial, dirName)
	c.mu.Lock()
	_, alreadyEmitted := c.seenOccKeys[occKey]
	buildVer := c.buildVersion
	c.mu.Unlock()
	if alreadyEmitted {
		return nil
	}

	var localDir string
	isTemp := false
	if c.spool != nil {
		dir, err := c.spool.OccurrenceDir(info.JobID, occKey)
		if err != nil {
			return err
		}
		localDir = dir
	} else {
		tmp, err := os.MkdirTemp("", "stp-unisoc-event-*")
		if err != nil {
			return ClassifyIOError(err, "mktemp_unisoc_event")
		}
		localDir = tmp
		isTemp = true
		defer os.RemoveAll(tmp)
	}

	remotePath := path.Join(UnisocUniviewRoot, dirName)
	if _, err := PullRemoteDir(ctx, c.dev, info.DeviceSerial, remotePath, localDir, c.cfg.PullLimits); err != nil {
		return err
	}

	meta := ParseUnisocEventDir(localDir, dirName)
	if !meta.Reportable {
		// #2083 invariant: normalboot-only or metadata-only uniview dirs are NOT reportable
		// anomalies. Discard their temporary local dir without emitting or indexing.
		if !isTemp {
			_ = os.RemoveAll(localDir)
		}
		return nil
	}

	if buildVer == "" && meta.SoftwareVersion != "" && !strings.EqualFold(meta.SoftwareVersion, "unknown") {
		buildVer = meta.SoftwareVersion
	}

	nowMs := c.cfg.Clock().UnixMilli()
	occurredAtMs := meta.OccurredAtMs
	if occurredAtMs <= 0 {
		occurredAtMs = nowMs
	}

	if c.spool != nil {
		if err := c.spool.Register(SpoolEntry{
			OccurrenceKey:   occKey,
			JobID:           info.JobID,
			PlanRunID:       info.PlanRunID,
			RootPlanRunID:   info.RootPlanRunID,
			HostID:          info.HostID,
			DeviceSerial:    info.DeviceSerial,
			Platform:        PlatformTag(agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC),
			BuildVersion:    buildVer,
			EventDirName:    dirName,
			LocalDir:        localDir,
			CreatedAtUnixMs: nowMs,
		}); err != nil {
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

	sig := BuildIssueSignature(agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC, meta.EventSubtype, meta.PackageName, meta.RebootReason)
	risk := ClassifyRiskLevel(meta.EventSubtype, meta.EventName, meta.RebootReason+" "+meta.SummaryExcerpt)

	if emitFn != nil {
		emitFn(&agentv2.LogOccurrenceSummary{
			EventId:           fmt.Sprintf("job-%d-e%d-seq-%d", info.JobID, info.ExecutionEpoch, seq),
			PlanRunId:         info.PlanRunID,
			RootPlanRunId:     info.RootPlanRunID,
			JobId:             info.JobID,
			HostId:            info.HostID,
			DeviceSerial:      info.DeviceSerial,
			Platform:          agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC,
			BuildVersion:      buildVer,
			OccurrenceKey:     occKey,
			IssueSignature:    sig,
			RiskLevel:         risk,
			EventDirName:      dirName,
			SummaryExcerpt:    meta.SummaryExcerpt,
			OccurredAtUnixMs:  occurredAtMs,
			CollectorHealth:   health,
			ExecutionEpoch:    info.ExecutionEpoch,
			LeaseFencingToken: info.LeaseFencingToken,
			StreamSeq:         seq,
		})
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

	if isPermissionDeniedText(err.Error()) {
		return nil, &HealthError{
			Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED,
			Detail: UnisocUniviewRoot,
			Err:    err,
		}
	}
	if isNotFoundText(err.Error()) {
		return nil, nil
	}

	// Fallback to ShellV2 ls if adbd sync LIST fails on restricted vendor builds.
	cmd := fmt.Sprintf("if [ -d %s ]; then ls -1 %s; else echo '__STP_MISSING__'; fi", UnisocUniviewRoot, UnisocUniviewRoot)
	sh, shErr := c.dev.ShellV2(ctx, serial, cmd, adb.ShellOptions{})
	if shErr != nil {
		return nil, ClassifyIOError(shErr, "shell_ls:"+UnisocUniviewRoot)
	}
	combined := strings.TrimSpace(string(sh.Stderr) + " " + string(sh.Stdout))
	if sh.ExitCode != 0 {
		if isPermissionDeniedText(combined) {
			return nil, &HealthError{
				Status: agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED,
				Detail: UnisocUniviewRoot,
				Err:    errors.New(combined),
			}
		}
		if isNotFoundText(combined) {
			return nil, nil
		}
		return nil, ClassifyIOError(fmt.Errorf("ls exited %d: %s", sh.ExitCode, combined), "shell_ls:"+UnisocUniviewRoot)
	}
	if strings.TrimSpace(string(sh.Stdout)) == "__STP_MISSING__" {
		return nil, nil
	}
	var out []string
	for _, rawLine := range strings.Split(strings.ReplaceAll(string(sh.Stdout), "\r\n", "\n"), "\n") {
		name := strings.TrimSpace(rawLine)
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
	// Canonical UNISOC uniview event dir format: {Type}.{event_id} (e.g. JE.103000004, ANR.103000005, Reboot.103000002).
	idx := strings.IndexByte(name, '.')
	return idx > 0 && idx < len(name)-1
}

func (c *UNISOCCollector) setHealth(status agentv2.CollectorHealthStatus, degraded bool) {
	c.mu.Lock()
	c.lastHealth = status
	if degraded {
		c.degraded = true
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
	complete := finalPollOK && !c.degraded && st == agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK
	return engine.CollectorWatermark{
		FinalSeq:               c.seq,
		OccurrenceCount:        c.emittedCount,
		Complete:               complete,
		BaselineFrozenAtUnixMs: c.baselineFrozen,
		LastHealth:             st,
	}
}
