import { describe, expect, it } from 'vitest';
import {
  DEVICE_RETURN_AGGREGATE_LABELS,
  EVENT_SCOPED_FAMILIES,
  REGISTERED_FAMILIES,
  STANDING_FAMILIES,
  deviceReturnAggregate,
  disarmResultLabel,
  dischargeBlockerReasonLabel,
  dischargeCapabilityLabel,
  familyLabel,
  returnSourceLabel,
} from './deviceReturn';

describe('deviceReturnAggregate', () => {
  const allStandingReturned = {
    'power-cycle': { state: 'returned' },
    sleep: { state: 'returned' },
    mtbf: { state: 'returned' },
    gpu: { state: 'returned' },
    monkey: { state: 'returned' },
    usb_net: { state: 'returned' },
  };

  it('returns uninitialized for null/empty state (must not infer returned)', () => {
    expect(deviceReturnAggregate(null)).toBe('uninitialized');
    expect(deviceReturnAggregate(undefined)).toBe('uninitialized');
    expect(deviceReturnAggregate({})).toBe('uninitialized');
    expect(DEVICE_RETURN_AGGREGATE_LABELS.uninitialized).toBe('未初始化');
  });

  it('applies debt > unverified > returned across all 6 standing families', () => {
    expect(deviceReturnAggregate(allStandingReturned)).toBe('returned');
    expect(
      deviceReturnAggregate({
        ...allStandingReturned,
        sleep: { state: 'unverified' },
      }),
    ).toBe('unverified');
    expect(
      deviceReturnAggregate({
        ...allStandingReturned,
        sleep: { state: 'unverified' },
        monkey: { state: 'debt' },
      }),
    ).toBe('debt');
  });

  it('treats missing standing family (e.g. usb_net) as unverified (backend D1.4 parity)', () => {
    expect(deviceReturnAggregate({ 'power-cycle': { state: 'returned' } })).toBe('unverified');
    const missingUsbNet = {
      'power-cycle': { state: 'returned' },
      sleep: { state: 'returned' },
      mtbf: { state: 'returned' },
      gpu: { state: 'returned' },
      monkey: { state: 'returned' },
    };
    expect(deviceReturnAggregate(missingUsbNet)).toBe('unverified');
  });

  it('keeps V1 devices with only the existing 6 standing families returned (no aging-ddr key)', () => {
    const v1Returned = {
      'power-cycle': { state: 'returned' },
      sleep: { state: 'returned' },
      mtbf: { state: 'returned' },
      gpu: { state: 'returned' },
      monkey: { state: 'returned' },
      usb_net: { state: 'returned' },
    };
    expect('aging-ddr' in v1Returned).toBe(false);
    expect(deviceReturnAggregate(v1Returned)).toBe('returned');
  });

  it('includes event-scoped families (flash_integrity, aging-ddr) only when present', () => {
    expect(deviceReturnAggregate(allStandingReturned)).toBe('returned');
    expect(
      deviceReturnAggregate({
        ...allStandingReturned,
        flash_integrity: { state: 'returned' },
      }),
    ).toBe('returned');
    expect(
      deviceReturnAggregate({
        ...allStandingReturned,
        flash_integrity: { state: 'unverified' },
      }),
    ).toBe('unverified');
    expect(
      deviceReturnAggregate({
        ...allStandingReturned,
        flash_integrity: { state: 'debt' },
      }),
    ).toBe('debt');
    expect(deviceReturnAggregate({ flash_integrity: { state: 'returned' } })).toBe('unverified');
    expect(
      deviceReturnAggregate({
        ...allStandingReturned,
        'aging-ddr': { state: 'returned' },
      }),
    ).toBe('returned');
    expect(
      deviceReturnAggregate({
        ...allStandingReturned,
        'aging-ddr': { state: 'unverified' },
      }),
    ).toBe('unverified');
    expect(
      deviceReturnAggregate({
        ...allStandingReturned,
        'aging-ddr': { state: 'debt' },
      }),
    ).toBe('debt');
  });
});

describe('labels keep unknown machine values verbatim', () => {
  it('registers all 6 standing families and 2 event-scoped families', () => {
    expect(STANDING_FAMILIES).toEqual([
      'power-cycle',
      'sleep',
      'mtbf',
      'gpu',
      'monkey',
      'usb_net',
    ]);
    expect(EVENT_SCOPED_FAMILIES).toEqual(['flash_integrity', 'aging-ddr']);
    expect(REGISTERED_FAMILIES).toHaveLength(8);
  });

  it('maps the six disarm results and falls back to the raw value', () => {
    expect(disarmResultLabel('confirmed')).toBe('已确认');
    expect(disarmResultLabel('executed_unverified')).toBe('已执行未验证');
    expect(disarmResultLabel('failed')).toBe('失败');
    expect(disarmResultLabel('readback_failed')).toBe('回读失败');
    expect(disarmResultLabel('not_executed')).toBe('未执行');
    expect(disarmResultLabel('incomplete')).toBe('未完成');
    expect(disarmResultLabel('future_value')).toBe('future_value');
  });

  it('maps sources and all registered families, falling back to raw values', () => {
    expect(returnSourceLabel('job')).toBe('job');
    expect(returnSourceLabel('init_check')).toBe('init 检查');
    expect(returnSourceLabel('discharge')).toBe('清偿');
    expect(returnSourceLabel('override')).toBe('人工放行');
    expect(returnSourceLabel('stock')).toBe('存量初始化');
    expect(returnSourceLabel('new_source')).toBe('new_source');
    expect(returnSourceLabel(null)).toBe('—');
    expect(familyLabel('power-cycle')).toBe('开关机');
    expect(familyLabel('usb_net')).toBe('USB 供网');
    expect(familyLabel('flash_integrity')).toBe('刷机完整性');
    expect(familyLabel('aging-ddr')).toBe('Aging DDR');
    expect(familyLabel('new-family')).toBe('new-family');
  });

  it('maps discharge capabilities and blocker reasons gracefully', () => {
    expect(dischargeCapabilityLabel(undefined)).toBeNull();
    expect(dischargeCapabilityLabel(null)).toBeNull();
    expect(dischargeCapabilityLabel('auto_discharge', 'usb_net')).toBe('可自动清偿');
    expect(dischargeCapabilityLabel('disarm_only_unverified', 'gpu')).toBe(
      '可自动停服但机型未验证，需人工放行',
    );
    expect(dischargeCapabilityLabel('remediation_flash', 'flash_integrity')).toBe(
      '可受控自动重刷恢复',
    );
    expect(dischargeCapabilityLabel('manual_override_only', 'flash_integrity')).toBe(
      '需确认无残留刷机进程后人工放行',
    );
    expect(dischargeCapabilityLabel('manual_override_only', 'monkey')).toBe('仅支持人工放行');
    expect(dischargeCapabilityLabel('future_capability')).toBe('future_capability');

    expect(dischargeBlockerReasonLabel(undefined)).toBeNull();
    expect(dischargeBlockerReasonLabel(null)).toBeNull();
    expect(dischargeBlockerReasonLabel('combination_unverified')).toBe('机型组合未验证');
    expect(dischargeBlockerReasonLabel('force_abort')).toBe('强制中止（force_abort）');
    expect(dischargeBlockerReasonLabel('future_blocker')).toBe('future_blocker');
  });
});
