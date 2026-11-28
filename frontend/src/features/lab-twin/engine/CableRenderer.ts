import * as THREE from 'three';
import type { HostHubLink } from '../types/topology';
import type { AssetHandle } from './AssetFactory';

interface AnimatedCable {
  curve: THREE.QuadraticBezierCurve3;
  dot: THREE.Mesh;
  progress: number;
}

export class CableRenderer {
  private group = new THREE.Group();
  private cables: AnimatedCable[] = [];
  private dotGeo = new THREE.SphereGeometry(0.035, 10, 10);
  private dotMat = new THREE.MeshBasicMaterial({ color: 0x38bdf8 });
  private lineMat = new THREE.MeshBasicMaterial({ color: 0x0ea5e9, transparent: true, opacity: 0.85 });

  constructor(scene: THREE.Scene) {
    this.group.name = 'cable-overlay';
    scene.add(this.group);
  }

  /** 高亮与指定资产关联的跨层/跨面 3D 飞线 */
  public showLinksForAsset(
    assetId: string | null,
    links: HostHubLink[],
    handles: Map<string, AssetHandle>,
  ) {
    this.clear();
    if (!assetId) return;

    const matched = links.filter((l) => l.hostId === assetId || l.hubId === assetId);
    for (const link of matched) {
      const host = handles.get(link.hostId);
      const hub = handles.get(link.hubId);
      if (!host || !hub) continue;

      const start = new THREE.Vector3();
      const end = new THREE.Vector3();
      host.anchors.main.getWorldPosition(start);
      const targetAnchor = link.channel === 'CH-A' ? hub.anchors.chA : hub.anchors.chB;
      (targetAnchor ?? hub.anchors.main).getWorldPosition(end);

      // 计算向外微凸的控制点，避免飞线穿模机架隔板
      const mid = start.clone().add(end).multiplyScalar(0.5);
      const dir = end.clone().sub(start);
      mid.z += dir.z >= 0 ? 0.35 : -0.35;
      mid.y += 0.12;

      const curve = new THREE.QuadraticBezierCurve3(start, mid, end);
      const tubeGeo = new THREE.TubeGeometry(curve, 24, 0.012, 6, false);
      const tube = new THREE.Mesh(tubeGeo, this.lineMat);
      this.group.add(tube);

      const dot = new THREE.Mesh(this.dotGeo, this.dotMat);
      this.group.add(dot);
      this.cables.push({ curve, dot, progress: Math.random() });
    }
  }

  public update(deltaSec: number) {
    for (const c of this.cables) {
      c.progress = (c.progress + deltaSec * 0.55) % 1;
      c.curve.getPointAt(c.progress, c.dot.position);
    }
  }

  public clear() {
    while (this.group.children.length > 0) {
      const child = this.group.children[0] as THREE.Mesh;
      if (child.geometry && child.geometry !== this.dotGeo) {
        child.geometry.dispose();
      }
      this.group.remove(child);
    }
    this.cables = [];
  }

  public dispose() {
    this.clear();
    this.dotGeo.dispose();
    this.dotMat.dispose();
    this.lineMat.dispose();
  }
}
