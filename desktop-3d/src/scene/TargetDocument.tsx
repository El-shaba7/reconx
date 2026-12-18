import { useFrame } from '@react-three/fiber';
import { memo, useEffect, useMemo, useRef } from 'react';
import * as THREE from 'three';
import type { TargetDocStatus } from '../types/arena';
import { MASTER_CONSOLE_POS } from './StageSlots';

interface TargetDocumentProps {
  fromPosition: [number, number, number];
  toPosition: [number, number, number];
  status: TargetDocStatus;
  flightKey: number;
  restingOnDesk?: boolean;
  visible?: boolean;
}

const STATUS_COLORS: Record<TargetDocStatus, string> = {
  queued: '#38bdf8',
  in_progress: '#f59e0b',
  verified: '#22c55e',
  error: '#fb7185',
};

export const TargetDocument = memo(function TargetDocument({
  fromPosition,
  toPosition,
  status,
  flightKey,
  restingOnDesk = false,
  visible = true,
}: TargetDocumentProps) {
  const groupRef = useRef<THREE.Group>(null);
  const frameMatRef = useRef<THREE.MeshBasicMaterial>(null);
  const progressRef = useRef(0);

  const fromVec = useMemo(() => new THREE.Vector3(...fromPosition), [fromPosition]);
  const toVec = useMemo(() => new THREE.Vector3(...toPosition), [toPosition]);

  useEffect(() => {
    progressRef.current = 0;
  }, [flightKey, fromPosition[0], fromPosition[2], toPosition[0], toPosition[2]]);

  const targetColor = useMemo(() => new THREE.Color(STATUS_COLORS[status]), [status]);
  const currentColor = useRef(new THREE.Color(STATUS_COLORS.queued));
  const restVecRef = useRef(new THREE.Vector3());

  useFrame((state, delta) => {
    const grp = groupRef.current;
    if (!grp) return;

    const tClock = state.clock.elapsedTime;
    if (restingOnDesk) {
      const targetX = MASTER_CONSOLE_POS[0];
      const targetY = MASTER_CONSOLE_POS[1] + 1.25 + Math.sin(tClock * 2.4) * 0.04;
      const targetZ = MASTER_CONSOLE_POS[2];
      grp.position.lerp(restVecRef.current.set(targetX, targetY, targetZ), Math.min(1, delta * 6));
      grp.rotation.x = THREE.MathUtils.lerp(grp.rotation.x, -0.35, Math.min(1, delta * 6));
      grp.rotation.y = Math.sin(tClock * 0.7) * 0.16;
      grp.rotation.z = 0;
    } else {
      if (progressRef.current < 1) {
        progressRef.current = Math.min(1, progressRef.current + delta * 1.15);
      }
      const ease = progressRef.current * progressRef.current * (3 - 2 * progressRef.current);

      const p0x = fromVec.x;
      const p0y = fromVec.y + 1.45;
      const p0z = fromVec.z;

      const p2x = toVec.x;
      const p2y = toVec.y + 1.45;
      const p2z = toVec.z;

      const midX = (p0x + p2x) * 0.5;
      const midZ = (p0z + p2z) * 0.5;
      const dist = Math.hypot(p2x - p0x, p2z - p0z);
      const arcHeight = Math.max(2.35, 1.75 + dist * 0.35);

      const inv = 1 - ease;
      const x = inv * inv * p0x + 2 * inv * ease * midX + ease * ease * p2x;
      const y =
        inv * inv * p0y +
        2 * inv * ease * arcHeight +
        ease * ease * p2y +
        Math.sin(tClock * 2.8) * 0.05;
      const z = inv * inv * p0z + 2 * inv * ease * midZ + ease * ease * p2z;

      grp.position.set(x, y, z);
      grp.rotation.x = THREE.MathUtils.lerp(grp.rotation.x, 0, Math.min(1, delta * 6));
      grp.rotation.y = tClock * 0.9;
      grp.rotation.z = Math.sin(tClock * 2.0) * 0.06;
    }

    currentColor.current.lerp(targetColor, Math.min(1, delta * 6));
    if (frameMatRef.current) {
      frameMatRef.current.color.copy(currentColor.current);
    }
  });

  if (!visible) return null;

  return (
    <group ref={groupRef}>
      <mesh castShadow>
        <boxGeometry args={[0.62, 0.78, 0.035]} />
        <meshStandardMaterial
          color="#0f2447"
          metalness={0.45}
          roughness={0.3}
          emissive={STATUS_COLORS[status]}
          emissiveIntensity={0.28}
        />
      </mesh>

      <mesh>
        <boxGeometry args={[0.66, 0.82, 0.02]} />
        <meshBasicMaterial
          ref={frameMatRef}
          color={STATUS_COLORS[status]}
          wireframe
          transparent
          opacity={0.95}
        />
      </mesh>

      <mesh position={[0, 0.25, 0.022]}>
        <boxGeometry args={[0.46, 0.07, 0.008]} />
        <meshBasicMaterial color={STATUS_COLORS[status]} />
      </mesh>
      <mesh position={[-0.05, 0.1, 0.022]}>
        <boxGeometry args={[0.36, 0.032, 0.006]} />
        <meshBasicMaterial color="#93c5fd" transparent opacity={0.85} />
      </mesh>
      <mesh position={[0.02, -0.02, 0.022]}>
        <boxGeometry args={[0.4, 0.032, 0.006]} />
        <meshBasicMaterial color="#7dd3fc" transparent opacity={0.75} />
      </mesh>
      <mesh position={[-0.06, -0.14, 0.022]}>
        <boxGeometry args={[0.32, 0.032, 0.006]} />
        <meshBasicMaterial color="#93c5fd" transparent opacity={0.68} />
      </mesh>
      <mesh position={[0, -0.26, 0.022]}>
        <boxGeometry args={[0.44, 0.028, 0.006]} />
        <meshBasicMaterial color={STATUS_COLORS[status]} transparent opacity={0.85} />
      </mesh>
    </group>
  );
});
