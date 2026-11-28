import * as THREE from 'three';
import type {
  CameraPreset,
  HostHubLink,
  IntentFilter,
  LabTopologyConfig,
  RealtimeHostState,
  ThemeMode,
} from '../types/topology';
import { AssetFactory, type AssetHandle } from './AssetFactory';
import { CableRenderer } from './CableRenderer';

interface EngineCallbacks {
  onSelectRack: (rackId: string, side: 'front' | 'back') => void;
  onSelectAsset: (assetId: string, rackId: string, side: 'front' | 'back') => void;
}

const STATUS_HEX = {
  running: 0x10b981,
  idle: 0x3b82f6,
  warning: 0xf59e0b,
  offline: 0xef4444,
} as const;

export class LabSceneEngine {
  private container: HTMLElement;
  private scene = new THREE.Scene();
  private camera: THREE.PerspectiveCamera;
  private renderer: THREE.WebGLRenderer;
  private factory = new AssetFactory();
  private cableRenderer: CableRenderer;
  private resizeObserver: ResizeObserver;
  private raycaster = new THREE.Raycaster();
  private pointer = new THREE.Vector2();
  private clock = new THREE.Clock();

  private rafId = 0;
  private level: 'L1' | 'L2' | 'L3' = 'L1';
  private activeRackId: string | null = null;
  private activeSide: 'front' | 'back' = 'front';
  private camTargetPos = new THREE.Vector3(2, 18, 24);
  private camTargetLookAt = new THREE.Vector3(2, 0, 0);
  private currentLookAt = new THREE.Vector3(2, 0, 0);

  private rackGroups = new Map<string, THREE.Group>();
  private assetHandles = new Map<string, AssetHandle>();
  private stateByAssetId = new Map<string, RealtimeHostState>();
  private links: HostHubLink[] = [];
  private callbacks: EngineCallbacks;

  private ambientLight: THREE.HemisphereLight;
  private dirLight: THREE.DirectionalLight;
  private floorMat: THREE.MeshStandardMaterial;
  private gridHelper: THREE.GridHelper | null = null;
  private envGeometries: THREE.BufferGeometry[] = [];
  private envMaterials: THREE.Material[] = [];

  constructor(
    container: HTMLElement,
    topology: LabTopologyConfig,
    links: HostHubLink[],
    callbacks: EngineCallbacks,
    initialTheme: ThemeMode = 'dark',
  ) {
    this.container = container;
    this.links = links;
    this.callbacks = callbacks;

    const { clientWidth: w, clientHeight: h } = container;
    this.camera = new THREE.PerspectiveCamera(42, Math.max(w, 1) / Math.max(h, 1), 0.1, 200);
    this.camera.position.copy(this.camTargetPos);

    this.renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: 'high-performance' });
    this.renderer.setSize(Math.max(w, 1), Math.max(h, 1));
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.shadowMap.enabled = true;
    this.renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    container.appendChild(this.renderer.domElement);

    // 光照
    this.ambientLight = new THREE.HemisphereLight(0xffffff, 0x1e293b, 0.85);
    this.scene.add(this.ambientLight);

    this.dirLight = new THREE.DirectionalLight(0xffffff, 1.1);
    this.dirLight.position.set(14, 24, 16);
    this.dirLight.castShadow = true;
    this.dirLight.shadow.mapSize.set(2048, 2048);
    this.scene.add(this.dirLight);

    this.floorMat = new THREE.MeshStandardMaterial({ color: 0x0f172a, roughness: 0.85, metalness: 0.1 });
    this.envMaterials.push(this.floorMat);

    this.buildEnvironment();
    this.buildTopology(topology);
    this.cableRenderer = new CableRenderer(this.scene);
    this.setTheme(initialTheme);

    this.renderer.domElement.addEventListener('click', this.handleClick);
    this.resizeObserver = new ResizeObserver(() => this.handleResize());
    this.resizeObserver.observe(container);
    this.animate();
  }

  private buildEnvironment() {
    const floorGeo = new THREE.PlaneGeometry(44, 26);
    this.envGeometries.push(floorGeo);
    const floor = new THREE.Mesh(floorGeo, this.floorMat);
    floor.rotation.x = -Math.PI / 2;
    floor.receiveShadow = true;
    this.scene.add(floor);

    this.gridHelper = new THREE.GridHelper(44, 44, 0x334155, 0x1e293b);
    this.gridHelper.position.y = 0.01;
    this.scene.add(this.gridHelper);

    // 实验室 A / B 中央磨砂隔断墙
    const dividerGeo = new THREE.BoxGeometry(0.15, 2.8, 18);
    const dividerMat = new THREE.MeshStandardMaterial({
      color: 0x94a3b8,
      transparent: true,
      opacity: 0.18,
      roughness: 0.2,
    });
    this.envGeometries.push(dividerGeo);
    this.envMaterials.push(dividerMat);
    const divider = new THREE.Mesh(dividerGeo, dividerMat);
    divider.position.set(2, 1.4, 0);
    this.scene.add(divider);
  }

  private buildTopology(topology: LabTopologyConfig) {
    topology.racks.forEach((rackInst) => {
      const tpl = topology.templates[rackInst.templateId];
      if (!tpl) return;
      const { group, assets } = this.factory.buildRack(rackInst, tpl);
      this.scene.add(group);
      this.rackGroups.set(rackInst.id, group);
      assets.forEach((h) => this.assetHandles.set(h.assetId, h));
    });
  }

  public setTheme(mode: ThemeMode) {
    if (mode === 'light') {
      this.scene.background = new THREE.Color(0xe2e8f0);
      this.floorMat.color.setHex(0xcbd5e1);
      this.renderer.toneMappingExposure = 0.92;
      this.ambientLight.intensity = 0.9;
      this.dirLight.intensity = 0.95;
    } else {
      this.scene.background = new THREE.Color(0x09090b);
      this.floorMat.color.setHex(0x0f172a);
      this.renderer.toneMappingExposure = 1.05;
      this.ambientLight.intensity = 0.85;
      this.dirLight.intensity = 1.15;
    }
  }

  public setPreset(preset: CameraPreset) {
    this.level = 'L1';
    this.activeRackId = null;
    this.cableRenderer.clear();
    const map: Record<CameraPreset, { pos: [number, number, number]; look: [number, number, number] }> = {
      overview: { pos: [2, 17, 23], look: [2, 0, 0] },
      lab_a: { pos: [-7, 11, 14], look: [-7, 1, 0] },
      lab_b: { pos: [11, 11, 14], look: [10, 1, 0] },
      top_down: { pos: [2, 31, 0.1], look: [2, 0, 0] },
    };
    this.camTargetPos.set(...map[preset].pos);
    this.camTargetLookAt.set(...map[preset].look);
  }

  public focusRack(rackId: string, side: 'front' | 'back' = 'front', drawerOpen = false) {
    const group = this.rackGroups.get(rackId);
    if (!group) return;
    this.activeRackId = rackId;
    this.activeSide = side;
    this.level = drawerOpen ? 'L3' : 'L2';

    const worldPos = new THREE.Vector3();
    group.getWorldPosition(worldPos);

    const baseAngle = group.rotation.y + (side === 'back' ? Math.PI : 0);
    const obliqueAngle = baseAngle + THREE.MathUtils.degToRad(18);
    const dist = 5.4;

    this.camTargetPos.set(
      worldPos.x + Math.sin(obliqueAngle) * dist,
      worldPos.y + 2.6,
      worldPos.z + Math.cos(obliqueAngle) * dist,
    );

    const rightOffset = drawerOpen ? 0.95 : 0;
    this.camTargetLookAt.set(
      worldPos.x + Math.cos(baseAngle) * rightOffset,
      worldPos.y + 1.5,
      worldPos.z - Math.sin(baseAngle) * rightOffset,
    );
  }

  public selectAsset(assetId: string | null) {
    this.cableRenderer.showLinksForAsset(assetId, this.links, this.assetHandles);
  }

  public patchRealtimeStatus(states: RealtimeHostState[]) {
    this.stateByAssetId.clear();
    for (const s of states) {
      this.stateByAssetId.set(s.assetId, s);
      const h = this.assetHandles.get(s.assetId);
      if (h) {
        h.ledMaterial.color.setHex(STATUS_HEX[s.status]);
        h.ledMaterial.emissive.setHex(STATUS_HEX[s.status]);
      }
    }
  }

  /** 按意图筛选高亮/静音 3D LED 指示灯，便于远景定位异常或专项 */
  public applyIntentFilter(filter: IntentFilter) {
    for (const [assetId, handle] of this.assetHandles.entries()) {
      const state = this.stateByAssetId.get(assetId);
      const isHub = handle.kind === 'hub_32' || handle.kind === 'hub_32_shared';
      const status = state?.status ?? 'idle';

      let highlighted = true;
      if (filter === 'alert') {
        highlighted = status === 'offline' || status === 'warning';
      } else if (filter === 'running') {
        highlighted = status === 'running';
      } else if (filter === 'idle') {
        highlighted = status === 'idle' && !isHub;
      } else if (filter === 'hub_only') {
        highlighted = isHub;
      }

      handle.ledMaterial.emissiveIntensity = highlighted ? 1.15 : 0.08;
      handle.ledMaterial.opacity = highlighted ? 1 : 0.35;
      handle.ledMaterial.transparent = !highlighted;
    }
  }

  private handleClick = (e: MouseEvent) => {
    const rect = this.renderer.domElement.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) return;
    this.pointer.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
    this.pointer.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;

    this.raycaster.setFromCamera(this.pointer, this.camera);
    const hits = this.raycaster.intersectObjects(Array.from(this.rackGroups.values()), true);
    if (hits.length === 0) return;

    let obj: THREE.Object3D | null = hits[0].object;
    while (obj) {
      if (this.level !== 'L1' && obj.userData?.assetId) {
        const hitRackId = String(obj.userData.rackId);
        const hitSideRaw = obj.userData.side as 'front' | 'back' | 'through' | undefined;
        const resolvedSide: 'front' | 'back' =
          hitSideRaw === 'back'
            ? 'back'
            : hitSideRaw === 'front'
              ? 'front'
              : hitRackId === this.activeRackId
                ? this.activeSide
                : 'front';
        this.callbacks.onSelectAsset(String(obj.userData.assetId), hitRackId, resolvedSide);
        return;
      }
      if (obj.userData?.rackId && !obj.userData?.assetId) {
        this.callbacks.onSelectRack(String(obj.userData.rackId), 'front');
        return;
      }
      obj = obj.parent;
    }
  };

  private handleResize() {
    const { clientWidth: w, clientHeight: h } = this.container;
    if (w === 0 || h === 0) return;
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
    this.renderer.setSize(w, h);
  }

  private animate = () => {
    this.rafId = requestAnimationFrame(this.animate);
    // 标签页切到后台时休眠，避免长时间挂机占用办公机 CPU/GPU
    if (document.hidden) return;

    const dt = this.clock.getDelta();
    this.camera.position.lerp(this.camTargetPos, 0.1);
    this.currentLookAt.lerp(this.camTargetLookAt, 0.1);
    this.camera.lookAt(this.currentLookAt);
    this.cableRenderer.update(dt);
    this.renderer.render(this.scene, this.camera);
  };

  public dispose() {
    cancelAnimationFrame(this.rafId);
    this.renderer.domElement.removeEventListener('click', this.handleClick);
    this.resizeObserver.disconnect();
    this.cableRenderer.dispose();
    this.factory.dispose();
    this.envGeometries.forEach((g) => g.dispose());
    this.envMaterials.forEach((m) => m.dispose());
    this.gridHelper?.dispose();
    this.renderer.dispose();
    if (this.renderer.domElement.parentElement === this.container) {
      this.container.removeChild(this.renderer.domElement);
    }
  }
}
