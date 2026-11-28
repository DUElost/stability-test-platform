import type { HostHubLink, PortInfo, RealtimeHostState } from '../types/topology';

/**
 * 预览阶段演示数据（待按实验室 9 座机架实测规格与真实 Host API 对接替换）。
 */
export const MOCK_LINKS: HostHubLink[] = [
  // A-1 1层 4台 Host 连到 2层 2个 32口 Hub
  { hostId: 'A-1-L1-front-host-0', hubId: 'A-1-L2-front-hub_32-0', channel: 'CH-A' },
  { hostId: 'A-1-L1-front-host-1', hubId: 'A-1-L2-front-hub_32-0', channel: 'CH-B' },
  { hostId: 'A-1-L1-front-host-2', hubId: 'A-1-L2-front-hub_32-1', channel: 'CH-A' },
  { hostId: 'A-1-L1-front-host-3', hubId: 'A-1-L2-front-hub_32-1', channel: 'CH-B' },
  // B-4 机架3 上层前后 Host 共享右侧贯通 Hub
  { hostId: 'B-4-L1-front-host-0', hubId: 'B-4-L1-through-hub_32_shared-2', channel: 'CH-A' },
  { hostId: 'B-4-L1-back-host-1', hubId: 'B-4-L1-through-hub_32_shared-2', channel: 'CH-B' },
  // B-4 机架3 下层前后 Host 分别连前后独立 Hub
  { hostId: 'B-4-L3-front-host-0', hubId: 'B-4-L3-front-hub_32-2', channel: 'CH-A' },
  { hostId: 'B-4-L3-back-host-1', hubId: 'B-4-L3-back-hub_32-3', channel: 'CH-A' },
];

export const MOCK_STATES: RealtimeHostState[] = [
  {
    assetId: 'A-1-L1-front-host-0',
    rackId: 'A-1',
    side: 'front',
    hostName: 'lab-a-host-01',
    ip: '10.10.1.11',
    status: 'running',
    specialty: 'MTBF 长稳',
    project: 'X6726B',
    planRunId: 582,
    onlineDevices: 16,
    totalDevices: 16,
  },
  {
    assetId: 'A-1-L1-front-host-1',
    rackId: 'A-1',
    side: 'front',
    hostName: 'lab-a-host-02',
    ip: '10.10.1.12',
    status: 'offline',
    specialty: 'MTBF 长稳',
    project: 'X6726B',
    planRunId: 582,
    onlineDevices: 0,
    totalDevices: 16,
    alertMessage: 'Agent 心跳超时，需现场确认主机供电与网线',
  },
  {
    assetId: 'A-1-L1-front-host-2',
    rackId: 'A-1',
    side: 'front',
    hostName: 'lab-a-host-03',
    ip: '10.10.1.13',
    status: 'idle',
    onlineDevices: 14,
    totalDevices: 16,
  },
  {
    assetId: 'A-2-L1-front-host-0',
    rackId: 'A-2',
    side: 'front',
    hostName: 'lab-a-host-11',
    ip: '10.10.1.21',
    status: 'running',
    specialty: '开关机专项',
    project: 'HONOR-MLD',
    planRunId: 589,
    onlineDevices: 12,
    totalDevices: 12,
  },
  {
    assetId: 'B-1-L1-front-host-0',
    rackId: 'B-1',
    side: 'front',
    hostName: 'lab-b-host-01',
    ip: '10.10.2.11',
    status: 'running',
    specialty: 'Monkey 长稳',
    project: 'Lamu26',
    planRunId: 591,
    onlineDevices: 15,
    totalDevices: 16,
  },
  {
    assetId: 'B-4-L1-front-host-0',
    rackId: 'B-4',
    side: 'front',
    hostName: 'lab-b-host-41',
    ip: '10.10.2.41',
    status: 'running',
    specialty: 'Monkey 长稳',
    project: 'Lamu26',
    planRunId: 591,
    onlineDevices: 15,
    totalDevices: 16,
  },
  {
    assetId: 'B-4-L1-back-host-1',
    rackId: 'B-4',
    side: 'back',
    hostName: 'lab-b-host-42',
    ip: '10.10.2.42',
    status: 'warning',
    specialty: '休眠唤醒',
    project: 'Lamu26',
    planRunId: 594,
    onlineDevices: 13,
    totalDevices: 16,
    alertMessage: 'USB 链路劣化：2 台设备 ADB offline',
  },
  {
    assetId: 'B-4-L1-through-hub_32_shared-2',
    rackId: 'B-4',
    side: 'front',
    hostName: 'HUB-B4-L1',
    ip: '10.10.2.41',
    status: 'warning',
    specialty: 'Monkey 长稳',
    project: 'Lamu26',
    planRunId: 591,
    onlineDevices: 30,
    totalDevices: 32,
    alertMessage: 'CH-B 口 23 供电异常（uhubctl 检测到空口/掉线）',
  },
];

export function generateMockPorts(portCount = 32): PortInfo[] {
  return Array.from({ length: portCount }, (_, idx) => {
    const portNo = idx + 1;
    if (portNo === 23 || (portCount <= 16 && portNo === 11)) {
      return {
        portNo,
        sn: `SN-ERR-${String(portNo).padStart(3, '0')}`,
        model: 'X6726B',
        specialty: 'Monkey 长稳',
        status: 'offline',
      };
    }
    if (portNo % 9 === 0) {
      return { portNo, status: 'empty' };
    }
    return {
      portNo,
      sn: `SN-DEV-${String(portNo).padStart(3, '0')}`,
      model: portNo <= 16 ? 'X6726B' : 'Lamu26',
      specialty: portNo <= 16 ? 'Monkey 长稳' : '休眠唤醒',
      status: 'online',
    };
  });
}
