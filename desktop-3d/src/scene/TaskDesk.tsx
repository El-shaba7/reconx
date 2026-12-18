import { useFrame } from '@react-three/fiber';
import { useRef } from 'react';
import * as THREE from 'three';

export const TASK_DESK_POSITION: [number, number, number] = [0, 0.04, -1.55];

interface TaskDeskProps {
  active?: boolean;
}

export function TaskDesk({ active = false }: TaskDeskProps) {
  const trimRef = useRef<THREE.MeshBasicMaterial>(null);

  useFrame((state) => {
    if (!trimRef.current) return;
    const base = active ? 0.78 : 0.45;
    trimRef.current.opacity = base + Math.sin(state.clock.elapsedTime * 3.5) * 0.18;
  });

  return (
    <group position={TASK_DESK_POSITION}>
      {/* Sleek pedestal base */}
      <mesh castShadow receiveShadow position={[0, 0.24, 0]}>
        <cylinderGeometry args={[0.38, 0.56, 0.48, 8]} />
        <meshStandardMaterial color="#162e54" metalness={0.65} roughness={0.32} />
      </mesh>

      {/* Angled holographic console table */}
      <mesh castShadow receiveShadow position={[0, 0.55, 0]} rotation={[0.12, 0, 0]}>
        <boxGeometry args={[1.45, 0.08, 0.96]} />
        <meshStandardMaterial color="#102544" metalness={0.5} roughness={0.28} />
      </mesh>

      {/* Recessed translucent glass display surface */}
      <mesh position={[0, 0.595, 0]} rotation={[0.12, 0, 0]}>
        <boxGeometry args={[1.3, 0.015, 0.82]} />
        <meshStandardMaterial
          color="#0ea5e9"
          emissive="#0284c7"
          emissiveIntensity={active ? 0.45 : 0.2}
          transparent
          opacity={0.75}
          metalness={0.2}
          roughness={0.15}
        />
      </mesh>

      {/* Glowing cyan perimeter trim */}
      <mesh position={[0, 0.55, 0]} rotation={[0.12, 0, 0]}>
        <boxGeometry args={[1.48, 0.09, 0.99]} />
        <meshBasicMaterial
          ref={trimRef}
          color="#38bdf8"
          wireframe
          transparent
          opacity={0.6}
        />
      </mesh>
    </group>
  );
}
