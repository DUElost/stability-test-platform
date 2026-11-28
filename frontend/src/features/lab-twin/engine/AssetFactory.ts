import * as THREE from 'three';
import type {
  AssetKind,
  RackInstance,
  RackSide,
  RackTemplate,
  SlotSpec,
} from '../types/topology';

export interface AssetHandle {
  assetId: string;
  rackId: string;
  layer: number;
  kind: AssetKind;
  side: RackSide;
  mesh: THREE.Group;
  ledMaterial: THREE.MeshStandardMaterial;
  anchors: {
    main: THREE.Object3D;
    chA?: THREE.Object3D;
    chB?: THREE.Object3D;
  };
}

const RACK_W = 2.4;
const RACK_H = 3.0;
const LAYER_GAP = 0.54;
const BASE_Y = 0.28;

export class AssetFactory {
  private geoCache: Record<string, THREE.BufferGeometry>;
  private texCache: Record<string, THREE.CanvasTexture>;
  private matCache: Record<string, THREE.Material>;
  private ledMaterials: THREE.MeshStandardMaterial[] = [];

  constructor() {
    this.texCache = {
      hostFront: this.createHostFrontTexture(),
      hubFront: this.createHub32FrontTexture(false),
      hubSharedFront: this.createHub32FrontTexture(true),
      logServerFront: this.createLogServerTexture(),
    };

    this.geoCache = {
      post: new THREE.BoxGeometry(0.06, RACK_H, 0.06),
      shelfSingle: new THREE.BoxGeometry(RACK_W - 0.08, 0.035, 0.82),
      shelfDouble: new THREE.BoxGeometry(RACK_W - 0.08, 0.035, 1.18),
      hostBody: new THREE.BoxGeometry(0.46, 0.34, 0.44),
      hostLed: new THREE.BoxGeometry(0.025, 0.24, 0.015),
      hubBody: new THREE.BoxGeometry(0.96, 0.14, 0.36),
      hubEar: new THREE.BoxGeometry(0.05, 0.12, 0.02),
      hubLed: new THREE.BoxGeometry(0.86, 0.02, 0.015),
      hubSharedBody: new THREE.BoxGeometry(0.96, 0.16, 1.02),
      hubSharedTopStrip: new THREE.BoxGeometry(0.92, 0.015, 0.96),
      logServerBody: new THREE.BoxGeometry(0.68, 0.32, 0.52),
    };

    this.matCache = {
      frame: new THREE.MeshStandardMaterial({ color: 0x27272a, roughness: 0.45, metalness: 0.65 }),
      shelf: new THREE.MeshStandardMaterial({ color: 0x3f3f46, roughness: 0.6, metalness: 0.35 }),
      hostDark: new THREE.MeshStandardMaterial({ color: 0x18181b, roughness: 0.5, metalness: 0.4 }),
      hostFront: new THREE.MeshStandardMaterial({ map: this.texCache.hostFront, roughness: 0.45, metalness: 0.3 }),
      hubAlloy: new THREE.MeshStandardMaterial({ color: 0x1e293b, roughness: 0.35, metalness: 0.7 }),
      hubFront: new THREE.MeshStandardMaterial({ map: this.texCache.hubFront, roughness: 0.35, metalness: 0.5 }),
      hubSharedFront: new THREE.MeshStandardMaterial({
        map: this.texCache.hubSharedFront,
        roughness: 0.35,
        metalness: 0.5,
      }),
      hubSharedAccent: new THREE.MeshStandardMaterial({
        color: 0x06b6d4,
        emissive: 0x0891b2,
        emissiveIntensity: 0.45,
        roughness: 0.3,
      }),
      logServerFront: new THREE.MeshStandardMaterial({
        map: this.texCache.logServerFront,
        roughness: 0.4,
        metalness: 0.4,
      }),
    };
  }

  public buildRack(instance: RackInstance, template: RackTemplate): { group: THREE.Group; assets: AssetHandle[] } {
    const group = new THREE.Group();
    group.name = `rack-${instance.id}`;
    group.position.set(instance.position.x, 0, instance.position.z);
    group.rotation.y = THREE.MathUtils.degToRad(instance.rotationY);
    group.userData = { rackId: instance.id, labId: instance.labId, doubleSided: template.doubleSided };

    const depth = template.doubleSided ? 1.2 : 0.85;
    this.buildRackFrame(group, template.layers, depth, template.doubleSided);

    const assets: AssetHandle[] = [];

    for (let layer = 1; layer <= template.layers; layer++) {
      const slots = this.resolveLayerSlots(template, layer);
      const shelfY = BASE_Y + (template.layers - layer) * LAYER_GAP;

      slots.forEach((slot) => {
        const assetId = `${instance.id}-L${layer}-${slot.side}-${slot.kind}-${slot.slotIndex}`;
        const handle = this.createAssetNode(assetId, instance.id, layer, slot, slots, depth);
        handle.mesh.position.y += shelfY;
        group.add(handle.mesh);
        assets.push(handle);
      });
    }

    return { group, assets };
  }

  private createAssetNode(
    assetId: string,
    rackId: string,
    layer: number,
    slot: SlotSpec,
    layerSlots: SlotSpec[],
    rackDepth: number,
  ): AssetHandle {
    const node = new THREE.Group();
    node.name = assetId;
    node.userData = { assetId, rackId, layer, kind: slot.kind, side: slot.side };

    const ledMaterial = new THREE.MeshStandardMaterial({
      color: 0x10b981,
      emissive: 0x10b981,
      emissiveIntensity: 0.9,
      roughness: 0.2,
    });
    this.ledMaterials.push(ledMaterial);

    const anchors: AssetHandle['anchors'] = { main: new THREE.Object3D() };
    node.add(anchors.main);

    if (slot.kind === 'host') {
      const mats = [
        this.matCache.hostDark,
        this.matCache.hostDark,
        this.matCache.hostDark,
        this.matCache.hostDark,
        this.matCache.hostFront,
        this.matCache.hostDark,
      ];
      const body = new THREE.Mesh(this.geoCache.hostBody, mats);
      body.position.y = 0.19;
      body.castShadow = true;
      body.receiveShadow = true;
      node.add(body);

      const led = new THREE.Mesh(this.geoCache.hostLed, ledMaterial);
      led.position.set(0.19, 0.19, 0.225);
      node.add(led);
      anchors.main.position.set(0, 0.19, 0.23);
    } else if (slot.kind === 'hub_32' || slot.kind === 'hub_32_shared') {
      const isShared = slot.kind === 'hub_32_shared';
      const bodyGeo = isShared ? this.geoCache.hubSharedBody : this.geoCache.hubBody;
      const frontMat = isShared ? this.matCache.hubSharedFront : this.matCache.hubFront;

      const mats = [
        this.matCache.hubAlloy,
        this.matCache.hubAlloy,
        this.matCache.hubAlloy,
        this.matCache.hubAlloy,
        frontMat,
        isShared ? frontMat : this.matCache.hubAlloy,
      ];
      const body = new THREE.Mesh(bodyGeo, mats);
      body.position.y = isShared ? 0.1 : 0.09;
      body.castShadow = true;
      body.receiveShadow = true;
      node.add(body);

      const zFace = isShared ? 0.51 : 0.18;
      [-0.505, 0.505].forEach((x) => {
        const ear = new THREE.Mesh(this.geoCache.hubEar, this.matCache.hubAlloy);
        ear.position.set(x, 0.09, zFace);
        node.add(ear);
      });

      const ledFront = new THREE.Mesh(this.geoCache.hubLed, ledMaterial);
      ledFront.position.set(0, 0.15, zFace + 0.008);
      node.add(ledFront);

      if (isShared) {
        const ledBack = new THREE.Mesh(this.geoCache.hubLed, ledMaterial);
        ledBack.position.set(0, 0.15, -(zFace + 0.008));
        node.add(ledBack);

        const topStrip = new THREE.Mesh(this.geoCache.hubSharedTopStrip, this.matCache.hubSharedAccent);
        topStrip.position.set(0, 0.185, 0);
        node.add(topStrip);
      }

      const chA = new THREE.Object3D();
      chA.position.set(-0.24, 0.09, zFace + 0.02);
      const chB = new THREE.Object3D();
      chB.position.set(0.24, 0.09, zFace + 0.02);
      node.add(chA, chB);
      anchors.chA = chA;
      anchors.chB = chB;
      anchors.main.position.set(0, 0.09, zFace + 0.02);
    } else if (slot.kind === 'log_server') {
      const mats = [
        this.matCache.hostDark,
        this.matCache.hostDark,
        this.matCache.hostDark,
        this.matCache.hostDark,
        this.matCache.logServerFront,
        this.matCache.hostDark,
      ];
      const body = new THREE.Mesh(this.geoCache.logServerBody, mats);
      body.position.y = 0.18;
      body.castShadow = true;
      node.add(body);
      anchors.main.position.set(0, 0.18, 0.27);
    }

    const { x, z, rotY } = this.computeSlotTransform(slot, layerSlots, rackDepth);
    node.position.set(x, 0, z);
    node.rotation.y = rotY;

    return { assetId, rackId, layer, kind: slot.kind, side: slot.side, mesh: node, ledMaterial, anchors };
  }

  private computeSlotTransform(slot: SlotSpec, layerSlots: SlotSpec[], rackDepth: number) {
    let x: number;
    if (slot.col === 'left') {
      x = -0.58;
    } else if (slot.col === 'right') {
      const rightSiblings = layerSlots.filter((s) => s.col === 'right' && s.side === slot.side);
      if (rightSiblings.length > 1) {
        const idx = rightSiblings.indexOf(slot);
        x = 0.34 + idx * 0.54;
      } else {
        x = 0.58;
      }
    } else {
      const sameSide = layerSlots.filter((s) => s.side === slot.side);
      const count = sameSide.length;
      const idx = sameSide.indexOf(slot);
      const span = RACK_W - 0.55;
      x = count === 1 ? 0 : -span / 2 + (idx / (count - 1)) * span;
    }

    if (slot.side === 'through') {
      return { x, z: 0, rotY: 0 };
    }
    const zOffset = rackDepth > 1.0 ? 0.32 : 0.08;
    return slot.side === 'back' ? { x, z: -zOffset, rotY: Math.PI } : { x, z: zOffset, rotY: 0 };
  }

  private buildRackFrame(group: THREE.Group, layers: number, depth: number, doubleSided: boolean) {
    const halfW = RACK_W / 2 - 0.03;
    const halfD = depth / 2 - 0.03;
    [
      [-halfW, -halfD],
      [halfW, -halfD],
      [-halfW, halfD],
      [halfW, halfD],
    ].forEach(([px, pz]) => {
      const post = new THREE.Mesh(this.geoCache.post, this.matCache.frame);
      post.position.set(px, RACK_H / 2, pz);
      post.castShadow = true;
      group.add(post);
    });

    const shelfGeo = doubleSided ? this.geoCache.shelfDouble : this.geoCache.shelfSingle;
    for (let i = 0; i < layers; i++) {
      const shelf = new THREE.Mesh(shelfGeo, this.matCache.shelf);
      shelf.position.set(0, BASE_Y + i * LAYER_GAP, 0);
      shelf.receiveShadow = true;
      group.add(shelf);
    }
  }

  private resolveLayerSlots(template: RackTemplate, layer: number): SlotSpec[] {
    if (template.layerSpecs[layer]) return template.layerSpecs[layer];
    const keys = Object.keys(template.layerSpecs)
      .map(Number)
      .sort((a, b) => a - b);
    const fallback = keys.filter((k) => k <= layer).pop() ?? keys[0];
    return template.layerSpecs[fallback] || [];
  }

  private createHostFrontTexture(): THREE.CanvasTexture {
    const canvas = document.createElement('canvas');
    canvas.width = 256;
    canvas.height = 192;
    const ctx = canvas.getContext('2d');
    if (ctx) {
      ctx.fillStyle = '#1f2937';
      ctx.fillRect(0, 0, 256, 192);
      ctx.strokeStyle = '#374151';
      ctx.lineWidth = 4;
      ctx.strokeRect(4, 4, 248, 184);

      ctx.fillStyle = '#09090b';
      for (let y = 26; y < 166; y += 14) {
        ctx.fillRect(18, y, 130, 7);
      }

      ctx.fillStyle = '#111827';
      ctx.fillRect(162, 22, 74, 148);
      ctx.beginPath();
      ctx.arc(199, 64, 14, 0, Math.PI * 2);
      ctx.fillStyle = '#3b82f6';
      ctx.fill();

      ctx.fillStyle = '#9ca3af';
      ctx.font = 'bold 16px monospace';
      ctx.fillText('HOST', 176, 128);
      ctx.font = '12px monospace';
      ctx.fillText('PC-NODE', 171, 148);
    }

    const tex = new THREE.CanvasTexture(canvas);
    tex.colorSpace = THREE.SRGBColorSpace;
    return tex;
  }

  private createHub32FrontTexture(isShared: boolean): THREE.CanvasTexture {
    const canvas = document.createElement('canvas');
    canvas.width = 512;
    canvas.height = 96;
    const ctx = canvas.getContext('2d');
    if (ctx) {
      ctx.fillStyle = isShared ? '#0f293a' : '#1e293b';
      ctx.fillRect(0, 0, 512, 96);
      ctx.strokeStyle = isShared ? '#06b6d4' : '#475569';
      ctx.lineWidth = 4;
      ctx.strokeRect(2, 2, 508, 92);

      const drawBank = (startX: number, label: string) => {
        ctx.fillStyle = isShared ? '#67e8f9' : '#94a3b8';
        ctx.font = 'bold 12px monospace';
        ctx.fillText(label, startX, 20);
        for (let r = 0; r < 2; r++) {
          for (let c = 0; c < 8; c++) {
            const px = startX + c * 26;
            const py = 30 + r * 28;
            ctx.fillStyle = '#020617';
            ctx.fillRect(px, py, 20, 14);
            ctx.fillStyle = '#38bdf8';
            ctx.fillRect(px + 2, py + 4, 16, 4);
          }
        }
      };

      drawBank(22, isShared ? 'CH-A [1-16] SHARED' : 'CH-A [1-16]');
      drawBank(280, isShared ? 'CH-B [17-32] SHARED' : 'CH-B [17-32]');
    }

    const tex = new THREE.CanvasTexture(canvas);
    tex.colorSpace = THREE.SRGBColorSpace;
    return tex;
  }

  private createLogServerTexture(): THREE.CanvasTexture {
    const canvas = document.createElement('canvas');
    canvas.width = 256;
    canvas.height = 128;
    const ctx = canvas.getContext('2d');
    if (ctx) {
      ctx.fillStyle = '#0c4a6e';
      ctx.fillRect(0, 0, 256, 128);
      ctx.fillStyle = '#e0f2fe';
      ctx.font = 'bold 20px monospace';
      ctx.fillText('LOG SERVER', 64, 72);
    }
    const tex = new THREE.CanvasTexture(canvas);
    tex.colorSpace = THREE.SRGBColorSpace;
    return tex;
  }

  public dispose() {
    Object.values(this.geoCache).forEach((g) => g.dispose());
    Object.values(this.texCache).forEach((t) => t.dispose());
    Object.values(this.matCache).forEach((m) => m.dispose());
    this.ledMaterials.forEach((m) => m.dispose());
    this.ledMaterials = [];
  }
}
