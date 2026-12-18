import { Html } from '@react-three/drei';
import { useFrame } from '@react-three/fiber';
import { memo, useRef } from 'react';
import * as THREE from 'three';

export const CHARGER_PYLON_POS: [number, number, number] = [5.35, 0.04, -0.3];
export const CHARGER_DOCK_POS: [number, number, number] = [4.35, 0.04, -0.3];

interface ChargingStationProps {
  chargingActive: boolean;
  hideLabels?: boolean;
}

export const ChargingStation = memo(function ChargingStation({
  chargingActive,
  hideLabels = false,
}: ChargingStationProps) {
  const barRefs = useRef<(THREE.MeshStandardMaterial | null)[]>([]);
  const padRingRef = useRef<THREE.MeshBasicMaterial>(null);

  useFrame((state, delta) => {
    const dt = Math.min(delta, 0.05);
    const t = state.clock.elapsedTime;
    const activeColor = chargingActive ? '#10b981' : '#38bdf8';

    barRefs.current.forEach((mat, idx) => {
      if (!mat) return;
      mat.color.set(activeColor);
      mat.emissive.set(activeColor);
      const targetIntensity = chargingActive
        ? 0.65 + (0.5 + 0.5 * Math.sin(t * 5.0 - idx * 0.9)) * 1.1
        : 0.55;
      mat.emissiveIntensity = THREE.MathUtils.damp(mat.emissiveIntensity, targetIntensity, 8, dt);
    });

    if (padRingRef.current) {
      padRingRef.current.color.set(activeColor);
      const targetOpacity = chargingActive ? 0.78 + Math.sin(t * 4.5) * 0.2 : 0.52;
      padRingRef.current.opacity = THREE.MathUtils.damp(
        padRingRef.current.opacity,
        targetOpacity,
        8,
        dt
      );
    }
  });

  return (
    <group>
      {/* Right-wall vertical charging pylon */}
      <group position={CHARGER_PYLON_POS} rotation={[0, -Math.PI / 2, 0]}>
        {/* Base plinth */}
        <mesh castShadow receiveShadow position={[0, 0.08, 0]}>
          <boxGeometry args={[0.92, 0.16, 0.52]} />
          <meshStandardMaterial color="#0f172a" metalness={0.7} roughness={0.32} />
        </mesh>

        {/* Main vertical metallic pylon */}
        <mesh castShadow receiveShadow position={[0, 0.86, -0.06]}>
          <boxGeometry args={[0.64, 1.48, 0.32]} />
          <meshStandardMaterial color="#1e293b" metalness={0.65} roughness={0.34} />
        </mesh>

        {/* Top bevel cap */}
        <mesh castShadow position={[0, 1.66, -0.06]}>
          <boxGeometry args={[0.7, 0.12, 0.38]} />
          <meshStandardMaterial color="#334155" metalness={0.7} roughness={0.28} />
        </mesh>

        {/* 4 animated vertical energy bars */}
        {[0.45, 0.72, 0.99, 1.26].map((y, idx) => (
          <mesh key={idx} position={[0, y, 0.11]}>
            <boxGeometry args={[0.42, 0.14, 0.03]} />
            <meshStandardMaterial
              ref={(el) => {
                barRefs.current[idx] = el;
              }}
              color="#38bdf8"
              emissive="#38bdf8"
              emissiveIntensity={0.4}
            />
          </mesh>
        ))}

        {!hideLabels && (
          <Html
            position={[0, 1.92, 0]}
            center
            distanceFactor={12}
            zIndexRange={[1, 15]}
            style={{ pointerEvents: 'none' }}
          >
            <div className={`station-tag charger ${chargingActive ? 'active' : ''}`}>
              CHARGER
            </div>
          </Html>
        )}
      </group>

      {/* Floor charging pad in front of pylon */}
      <group position={CHARGER_DOCK_POS}>
        <mesh receiveShadow position={[0, 0.015, 0]}>
          <cylinderGeometry args={[0.74, 0.8, 0.03, 24]} />
          <meshStandardMaterial color="#11223d" metalness={0.5} roughness={0.4} />
        </mesh>
        <mesh position={[0, 0.035, 0]} rotation={[-Math.PI / 2, 0, 0]}>
          <ringGeometry args={[0.64, 0.72, 24]} />
          <meshBasicMaterial ref={padRingRef} color="#38bdf8" transparent opacity={0.4} />
        </mesh>
      </group>
    </group>
  );
});
