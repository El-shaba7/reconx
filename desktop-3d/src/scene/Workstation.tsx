import { Html } from '@react-three/drei';
import { useFrame } from '@react-three/fiber';
import { memo, useRef } from 'react';
import * as THREE from 'three';

export interface WorkstationProps {
  roleId: string;
  label?: string;
  position: [number, number, number];
  rotationY?: number;
  accentColor: string;
  active?: boolean;
  isMaster?: boolean;
  hideLabels?: boolean;
}

export const Workstation = memo(function Workstation({
  roleId,
  label,
  position,
  rotationY = 0,
  accentColor,
  active = false,
  isMaster = false,
  hideLabels = false,
}: WorkstationProps) {
  const screenLeftRef = useRef<THREE.MeshStandardMaterial>(null);
  const screenRightRef = useRef<THREE.MeshStandardMaterial>(null);
  const stripRef = useRef<THREE.MeshStandardMaterial>(null);

  useFrame((state, delta) => {
    const dt = Math.min(delta, 0.05);
    const targetPulse = active ? 0.95 + Math.sin(state.clock.elapsedTime * 5.0) * 0.25 : 0.35;
    const targetStrip = active ? 1.2 : 0.45;
    if (screenLeftRef.current) {
      screenLeftRef.current.emissiveIntensity = THREE.MathUtils.damp(
        screenLeftRef.current.emissiveIntensity,
        targetPulse,
        8,
        dt
      );
    }
    if (screenRightRef.current) {
      screenRightRef.current.emissiveIntensity = THREE.MathUtils.damp(
        screenRightRef.current.emissiveIntensity,
        targetPulse,
        8,
        dt
      );
    }
    if (stripRef.current) {
      stripRef.current.emissiveIntensity = THREE.MathUtils.damp(
        stripRef.current.emissiveIntensity,
        targetStrip,
        8,
        dt
      );
    }
  });

  const deskWidth = isMaster ? 1.85 : 1.45;
  const deskDepth = isMaster ? 0.92 : 0.78;

  return (
    <group position={position} rotation={[0, rotationY, 0]}>
      {/* Twin industrial desk legs */}
      <mesh castShadow receiveShadow position={[-deskWidth * 0.4, 0.34, 0]}>
        <boxGeometry args={[0.1, 0.68, deskDepth * 0.78]} />
        <meshStandardMaterial color="#162847" metalness={0.7} roughness={0.32} />
      </mesh>
      <mesh castShadow receiveShadow position={[deskWidth * 0.4, 0.34, 0]}>
        <boxGeometry args={[0.1, 0.68, deskDepth * 0.78]} />
        <meshStandardMaterial color="#162847" metalness={0.7} roughness={0.32} />
      </mesh>

      {/* Main tabletop */}
      <mesh castShadow receiveShadow position={[0, 0.7, 0]}>
        <boxGeometry args={[deskWidth, 0.07, deskDepth]} />
        <meshStandardMaterial color="#1e355e" metalness={0.55} roughness={0.32} />
      </mesh>

      {/* Glowing role-colored front desk strip */}
      <mesh position={[0, 0.7, deskDepth * 0.5 + 0.008]}>
        <boxGeometry args={[deskWidth * 0.92, 0.028, 0.015]} />
        <meshStandardMaterial
          ref={stripRef}
          color={accentColor}
          emissive={accentColor}
          emissiveIntensity={0.45}
        />
      </mesh>

      {!hideLabels && label && (
        <Html
          position={[0, 0.72, deskDepth * 0.5 + 0.14]}
          center
          distanceFactor={12}
          zIndexRange={[1, 15]}
          style={{ pointerEvents: 'none' }}
        >
          <div className="station-tag" style={{ borderColor: accentColor }}>
            {label}
          </div>
        </Html>
      )}

      {/* Keyboard / control bay */}
      <mesh position={[0, 0.745, 0.16]} rotation={[-0.08, 0, 0]}>
        <boxGeometry args={[0.62, 0.02, 0.22]} />
        <meshStandardMaterial color="#0b1528" metalness={0.5} roughness={0.45} />
      </mesh>

      {isMaster ? (
        /* Master Command Console holo-surface */
        <mesh position={[0, 0.745, -0.05]}>
          <boxGeometry args={[1.35, 0.015, 0.52]} />
          <meshStandardMaterial
            ref={screenLeftRef}
            color="#0ea5e9"
            emissive="#38bdf8"
            emissiveIntensity={0.5}
            transparent
            opacity={0.8}
          />
        </mesh>
      ) : (
        /* Dual angled glowing monitors for worker stations */
        <group position={[0, 0.98, -0.18]}>
          {/* Monitor stand */}
          <mesh position={[0, -0.16, -0.04]}>
            <cylinderGeometry args={[0.04, 0.06, 0.2, 10]} />
            <meshStandardMaterial color="#0f172a" metalness={0.7} roughness={0.3} />
          </mesh>

          {/* Left monitor */}
          <group position={[-0.31, 0, 0.04]} rotation={[0, 0.24, 0]}>
            <mesh castShadow>
              <boxGeometry args={[0.54, 0.34, 0.03]} />
              <meshStandardMaterial color="#0b1528" metalness={0.6} roughness={0.3} />
            </mesh>
            <mesh position={[0, 0, 0.018]}>
              <planeGeometry args={[0.48, 0.28]} />
              <meshStandardMaterial
                ref={screenLeftRef}
                color="#091529"
                emissive={accentColor}
                emissiveIntensity={0.35}
              />
            </mesh>
            {/* Role-specific screen bar graphics */}
            {roleId === 'implementer' && (
              <>
                <mesh position={[-0.08, 0.06, 0.022]}>
                  <planeGeometry args={[0.24, 0.022]} />
                  <meshBasicMaterial color="#fcd34d" />
                </mesh>
                <mesh position={[-0.03, 0.0, 0.022]}>
                  <planeGeometry args={[0.32, 0.022]} />
                  <meshBasicMaterial color="#fbbf24" />
                </mesh>
                <mesh position={[-0.1, -0.06, 0.022]}>
                  <planeGeometry args={[0.18, 0.022]} />
                  <meshBasicMaterial color="#fcd34d" />
                </mesh>
              </>
            )}
            {roleId === 'oracle' && (
              <>
                <mesh position={[-0.12, -0.02, 0.022]}>
                  <planeGeometry args={[0.05, 0.14]} />
                  <meshBasicMaterial color="#ddd6fe" />
                </mesh>
                <mesh position={[-0.04, 0.01, 0.022]}>
                  <planeGeometry args={[0.05, 0.2]} />
                  <meshBasicMaterial color="#c4b5fd" />
                </mesh>
                <mesh position={[0.04, -0.04, 0.022]}>
                  <planeGeometry args={[0.05, 0.1]} />
                  <meshBasicMaterial color="#ddd6fe" />
                </mesh>
                <mesh position={[0.12, 0.02, 0.022]}>
                  <planeGeometry args={[0.05, 0.22]} />
                  <meshBasicMaterial color="#a78bfa" />
                </mesh>
              </>
            )}
            {roleId === 'compiler_tester' && (
              <>
                <mesh position={[-0.05, 0.05, 0.022]}>
                  <planeGeometry args={[0.28, 0.025]} />
                  <meshBasicMaterial color="#6ee7b7" />
                </mesh>
                <mesh position={[0.0, -0.01, 0.022]}>
                  <planeGeometry args={[0.34, 0.025]} />
                  <meshBasicMaterial color="#34d399" />
                </mesh>
                <mesh position={[-0.08, -0.07, 0.022]}>
                  <planeGeometry args={[0.2, 0.025]} />
                  <meshBasicMaterial color="#6ee7b7" />
                </mesh>
              </>
            )}
          </group>

          {/* Right monitor */}
          <group position={[0.31, 0, 0.04]} rotation={[0, -0.24, 0]}>
            <mesh castShadow>
              <boxGeometry args={[0.54, 0.34, 0.03]} />
              <meshStandardMaterial color="#0b1528" metalness={0.6} roughness={0.3} />
            </mesh>
            <mesh position={[0, 0, 0.018]}>
              <planeGeometry args={[0.48, 0.28]} />
              <meshStandardMaterial
                ref={screenRightRef}
                color="#091529"
                emissive={accentColor}
                emissiveIntensity={0.35}
              />
            </mesh>
            <mesh position={[0, 0.04, 0.022]}>
              <planeGeometry args={[0.32, 0.025]} />
              <meshBasicMaterial color={accentColor} />
            </mesh>
            <mesh position={[-0.04, -0.03, 0.022]}>
              <planeGeometry args={[0.24, 0.025]} />
              <meshBasicMaterial color="#e2e8f0" />
            </mesh>
          </group>
        </group>
      )}
    </group>
  );
});
