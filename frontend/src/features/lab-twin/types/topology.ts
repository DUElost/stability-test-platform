export type AssetKind = 'host' | 'hub_32' | 'hub_32_shared' | 'log_server';
export type RackSide = 'front' | 'back' | 'through';
export type CameraPreset = 'overview' | 'lab_a' | 'lab_b' | 'top_down';
export type IntentFilter = 'all' | 'alert' | 'running' | 'idle' | 'hub_only';
export type HostStatus = 'running' | 'idle' | 'warning' | 'offline';
export type ThemeMode = 'dark' | 'light';

export interface SlotSpec {
  slotIndex: number;
  kind: AssetKind;
  side: RackSide;
  col: 'left' | 'right' | 'full';
}

export interface RackTemplate {
  name: string;
  layers: number;
  doubleSided: boolean;
  layerSpecs: Record<number, SlotSpec[]>;
}

export interface RackInstance {
  id: string;
  labId: 'Lab-A' | 'Lab-B';
  templateId: 'type_1' | 'type_2' | 'type_3';
  position: { x: number; z: number };
  rotationY: 0 | 90 | 180 | 270;
}

export interface LabTopologyConfig {
  templates: Record<string, RackTemplate>;
  racks: RackInstance[];
}

export interface HostHubLink {
  hostId: string;
  hubId: string;
  channel: 'CH-A' | 'CH-B';
}

export interface RealtimeHostState {
  assetId: string;
  rackId: string;
  side: 'front' | 'back';
  ip: string;
  hostName: string;
  status: HostStatus;
  specialty?: string;
  project?: string;
  planRunId?: number;
  onlineDevices: number;
  totalDevices: number;
  alertMessage?: string;
}

export interface PortInfo {
  portNo: number;
  sn?: string;
  model?: string;
  specialty?: string;
  status: 'online' | 'offline' | 'empty';
}
