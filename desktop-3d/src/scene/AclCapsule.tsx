import { useFrame } from '@react-three/fiber';
import { useMemo, useRef } from 'react';
import * as THREE from 'three';
import { PERFORMATIVE_COLORS } from '../state/aclMapper';
import type { FlyingCapsule } from '../types/arena';

interface SingleCapsuleProps {
  capsule: FlyingCapsule;
  fromPosition: [number, number, number];
  toPosition: [number, number, number];
  onComplete: (id: string) => void;
}

function SingleAclCapsule({
  capsule,
  fromPosition,
  toPosition,
  onComplete,
}: SingleCapsuleProps) {
  const meshRef = useRef<THREE.Group>(null);
  const tRef = useRef(0);
  const doneRef = useRef(false);

  const p0 = useMemo(
    () => new THREE.Vector3(fromPosition[0], fromPosition[1] + 1.5, fromPosition[2]),
    [fromPosition]
  );
  const p2 = useMemo(
    () => new THREE.Vector3(toPosition[0], toPosition[1] + 1.5, toPosition[2]),
    [toPosition]
  );
  const p1 = useMemo(() => {
    const mid = new THREE.Vector3().addVectors(p0, p2).multiplyScalar(0.5);
    const dist = p0.distanceTo(p2);
    mid.y = Math.max(2.6, 1.8 + dist * 0.42);
    return mid;
  }, [p0, p2]);

  const color = PERFORMATIVE_COLORS[capsule.performative] ?? '#38bdf8';

  useFrame((_, delta) => {
    const grp = meshRef.current;
    if (!grp || doneRef.current) return;

    tRef.current = Math.min(1, tRef.current + Math.min(delta, 0.05) * 1.35);
    const t = tRef.current;
    const inv = 1 - t;

    const x = inv * inv * p0.x + 2 * inv * t * p1.x + t * t * p2.x;
    const y = inv * inv * p0.y + 2 * inv * t * p1.y + t * t * p2.y;
    const z = inv * inv * p0.z + 2 * inv * t * p1.z + t * t * p2.z;
    grp.position.set(x, y, z);

    // Orient along Bezier tangent
    const tx = 2 * inv * (p1.x - p0.x) + 2 * t * (p2.x - p1.x);
    const ty = 2 * inv * (p1.y - p0.y) + 2 * t * (p2.y - p1.y);
    const tz = 2 * inv * (p1.z - p0.z) + 2 * t * (p2.z - p1.z);
    if (tx * tx + ty * ty + tz * tz > 0.0001) {
      grp.lookAt(x + tx, y + ty, z + tz);
    }

    if (t >= 1 && !doneRef.current) {
      doneRef.current = true;
      onComplete(capsule.id);
    }
  });

  return (
    <group ref={meshRef} position={[p0.x, p0.y, p0.z]}>
      <mesh rotation={[Math.PI / 2, 0, 0]}>
        <capsuleGeometry args={[0.08, 0.24, 6, 12]} />
        <meshStandardMaterial
          color={color}
          emissive={color}
          emissiveIntensity={1.6}
          roughness={0.2}
        />
      </mesh>
      <mesh>
        <sphereGeometry args={[0.14, 12, 12]} />
        <meshBasicMaterial color={color} transparent opacity={0.3} />
      </mesh>
    </group>
  );
}

interface AclCapsulesLayerProps {
  capsules: FlyingCapsule[];
  findPosition: (id: string) => [number, number, number];
  onComplete: (id: string) => void;
}

export function AclCapsulesLayer({
  capsules,
  findPosition,
  onComplete,
}: AclCapsulesLayerProps) {
  return (
    <group>
      {capsules.map((c) => (
        <SingleAclCapsule
          key={c.id}
          capsule={c}
          fromPosition={findPosition(c.fromParticipantId)}
          toPosition={findPosition(c.toParticipantId)}
          onComplete={onComplete}
        />
      ))}
    </group>
  );
}
