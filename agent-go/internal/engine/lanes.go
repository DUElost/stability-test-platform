package engine

import (
	"context"
	"sync"
	"time"
)

// FlashLanePool enforces host-level K-Lane concurrency exclusion for Stage 1
// FLASH jobs (ADR-0069, ADR-0073 D2.1).
type FlashLanePool struct {
	sem chan struct{}
}

// NewFlashLanePool creates a FlashLanePool allowing up to limit concurrent flash lanes.
// Values <= 0 clamp to 1.
func NewFlashLanePool(limit int) *FlashLanePool {
	if limit <= 0 {
		limit = 1
	}
	return &FlashLanePool{
		sem: make(chan struct{}, limit),
	}
}

// Acquire waits for a free flash lane or returns ctx.Err() if ctx cancels first.
func (p *FlashLanePool) Acquire(ctx context.Context) error {
	if ctxErr := ctx.Err(); ctxErr != nil {
		return ctxErr
	}
	select {
	case p.sem <- struct{}{}:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Release frees one acquired flash lane.
func (p *FlashLanePool) Release() {
	select {
	case <-p.sem:
	default:
	}
}

// Limit returns the configured maximum concurrent flash lanes.
func (p *FlashLanePool) Limit() int {
	return cap(p.sem)
}

// InUse returns the current number of occupied flash lanes.
func (p *FlashLanePool) InUse() int {
	return len(p.sem)
}

// activeJobHandle tracks per-job runtime state and tiered abort contexts.
type activeJobHandle struct {
	jobID             int64
	deviceSerial      string
	executionEpoch    uint64
	leaseFencingToken uint64

	mainCancel    context.CancelFunc
	flashCancel   context.CancelFunc
	disarmCancel  context.CancelFunc
	collectCancel context.CancelFunc

	abortMu      sync.Mutex
	abortCmd     *abortSignal
	in5A         bool
	forceTimer   *time.Timer
	forceLimitFn func(requestedSec uint32) time.Duration
	epochMu      sync.RWMutex
	curEpoch     uint64
	resumeWait   map[string]chan resumeOutcome
	resumeMu     sync.Mutex
}

type abortSignal struct {
	force                bool
	skipDisarm           bool
	disarmTimeoutSeconds uint32
	operator             string
	reason               string
}

type resumeOutcome struct {
	granted      bool
	grantedEpoch uint64
	rejectReason string
}

func (h *activeJobHandle) currentEpoch() uint64 {
	h.epochMu.RLock()
	defer h.epochMu.RUnlock()
	return h.curEpoch
}

func (h *activeJobHandle) updateEpoch(newEpoch uint64) {
	h.epochMu.Lock()
	if newEpoch > h.curEpoch {
		h.curEpoch = newEpoch
	}
	h.epochMu.Unlock()
}

func (h *activeJobHandle) snapshotAbort() *abortSignal {
	h.abortMu.Lock()
	defer h.abortMu.Unlock()
	if h.abortCmd == nil {
		return nil
	}
	cp := *h.abortCmd
	return &cp
}

func (h *activeJobHandle) markEnter5A() *abortSignal {
	h.abortMu.Lock()
	defer h.abortMu.Unlock()
	h.in5A = true
	if h.abortCmd == nil {
		return nil
	}
	cp := *h.abortCmd
	return &cp
}

func (h *activeJobHandle) stopTimers() {
	h.abortMu.Lock()
	if h.forceTimer != nil {
		h.forceTimer.Stop()
		h.forceTimer = nil
	}
	h.abortMu.Unlock()
}

// applyAbort records or escalates an abort signal on this active job and cancels
// the exact subset of nested stage contexts required by ADR-0073 D5.3:
//   - Any abort cancels mainCtx (Stages 2..4 and Stage 1 K-Lane queueing)
//   - force=true also cancels flashCtx (interrupts an entered Stage 1 flash
//     critical section; force=false leaves it running per ADR-0065)
//   - force=true also cancels collectCtx (skips Stage 5B)
//   - force=true && skip_disarm=true also cancels disarmCtx (skips Stage 5A)
func (h *activeJobHandle) applyAbort(sig abortSignal) {
	h.abortMu.Lock()
	if h.abortCmd == nil {
		cp := sig
		h.abortCmd = &cp
	} else {
		// Allow escalation: graceful -> force -> hard skip_disarm, never downgrade.
		if sig.force {
			h.abortCmd.force = true
		}
		if sig.force && sig.skipDisarm {
			h.abortCmd.skipDisarm = true
		}
		if sig.disarmTimeoutSeconds > 0 && (h.abortCmd.disarmTimeoutSeconds == 0 || sig.disarmTimeoutSeconds < h.abortCmd.disarmTimeoutSeconds) {
			h.abortCmd.disarmTimeoutSeconds = sig.disarmTimeoutSeconds
		}
		if sig.operator != "" {
			h.abortCmd.operator = sig.operator
		}
		if sig.reason != "" {
			h.abortCmd.reason = sig.reason
		}
	}
	eff := *h.abortCmd
	startEscalatedTimer := h.in5A && eff.force && !eff.skipDisarm && h.forceTimer == nil && h.forceLimitFn != nil
	if startEscalatedTimer {
		limit := h.forceLimitFn(eff.disarmTimeoutSeconds)
		h.forceTimer = time.AfterFunc(limit, h.disarmCancel)
	}
	h.abortMu.Unlock()

	h.mainCancel()
	if eff.force {
		h.flashCancel()
		h.collectCancel()
		if eff.skipDisarm {
			h.disarmCancel()
		}
	}
}
