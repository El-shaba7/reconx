import { Html } from '@react-three/drei';
import { useFrame } from '@react-three/fiber';
import { memo, useRef } from 'react';
import * as THREE from 'three';
import { PERFORMATIVE_COLORS, PERFORMATIVE_LABELS } from '../state/aclMapper';
import type { Participant, RobotSpeechBubble, RoverVisualState } from '../types/arena';
import { CHARGER_DOCK_POS, CHARGER_PYLON_POS } from './ChargingStation';

export interface RoverBotProps {
  participant: Participant;
  dockPosition: [number, number, number];
  workstationPosition: [number, number, number];
  roamCenter: [number, number, number];
  isMaster: boolean;
  accentColor: string;
  visualState: RoverVisualState;
  battery?: number;
  isCharging?: boolean;
  speechBubble?: RobotSpeechBubble | null;
  hideLabels?: boolean;
  selected: boolean;
  onSelect: (id: string) => void;
  slotIndex: number;
}

const WHEEL_RADIUS = 0.28;
const TRAIL_COUNT = 10;

function lerpAngle(current: number, target: number, alpha: number): number {
  let diff = ((target - current + Math.PI) % (Math.PI * 2)) - Math.PI;
  if (diff < -Math.PI) diff += Math.PI * 2;
  return current + diff * alpha;
}

function shortFloorLabel(participantId: string, fallbackName: string): string {
  switch (participantId) {
    case 'orchestrator':
      return 'Master';
    case 'implementer':
      return 'Coder';
    case 'oracle':
      return 'Oracle';
    case 'compiler_tester':
      return 'Tester';
    default:
      return fallbackName.split(' ')[0] || participantId;
  }
}

export const RoverBot = memo(function RoverBot({
  participant,
  dockPosition,
  workstationPosition,
  roamCenter,
  isMaster,
  accentColor,
  visualState,
  battery = 100,
  isCharging = false,
  speechBubble,
  hideLabels = false,
  selected,
  onSelect,
  slotIndex,
}: RoverBotProps) {
  const rootRef = useRef<THREE.Group>(null);
  const bodyRef = useRef<THREE.Group>(null);
  const headRef = useRef<THREE.Group>(null);
  const leftArmRef = useRef<THREE.Group>(null);
  const rightArmRef = useRef<THREE.Group>(null);
  const leftWheelRef = useRef<THREE.Group>(null);
  const rightWheelRef = useRef<THREE.Group>(null);
  const turbineRef = useRef<THREE.Group>(null);
  const holoRingRef = useRef<THREE.Mesh>(null);
  const codePanelRef = useRef<THREE.Mesh>(null);
  const scanConeRef = useRef<THREE.Mesh>(null);
  const flagMastRef = useRef<THREE.Group>(null);
  const visorMatRef = useRef<THREE.MeshStandardMaterial>(null);
  const coreMatRef = useRef<THREE.MeshStandardMaterial>(null);
  const chargeRingRef = useRef<THREE.MeshBasicMaterial>(null);
  const batterySegRefs = useRef<(THREE.MeshStandardMaterial | null)[]>([]);
  const trailRefs = useRef<(THREE.Mesh | null)[]>([]);

  const startPos = isMaster ? dockPosition : roamCenter;
  const posRef = useRef(new THREE.Vector3(...startPos));
  const velRef = useRef(new THREE.Vector3(0, 0, 0));
  const headingRef = useRef(
    Math.atan2(workstationPosition[0] - startPos[0], workstationPosition[2] - startPos[2])
  );
  const wheelRotRef = useRef(0);
  const balancePitchRef = useRef(0);
  const rollRef = useRef(0);
  const trailPointsRef = useRef<THREE.Vector3[]>(
    Array.from({ length: TRAIL_COUNT }, () => new THREE.Vector3(...startPos))
  );
  const trailTimerRef = useRef(0);
  const targetPosScratchRef = useRef(new THREE.Vector3());
  const toTargetScratchRef = useRef(new THREE.Vector3());
  const desiredVelScratchRef = useRef(new THREE.Vector3());

  const scale = isMaster ? 1.2 : 1.0;

  useFrame((state, delta) => {
    const dt = Math.min(delta, 0.05);
    const t = state.clock.elapsedTime;
    const root = rootRef.current;
    const body = bodyRef.current;
    if (!root || !body) return;

    // 1. Idle + Charging -> dock at CHARGER; Idle -> roam square floor; Active -> dock at Workstation
    const targetPos = targetPosScratchRef.current;
    const activeCharging = isCharging && visualState === 'idle' && !isMaster;

    if (isMaster) {
      targetPos.set(dockPosition[0], dockPosition[1], dockPosition[2]);
    } else if (activeCharging) {
      targetPos.set(CHARGER_DOCK_POS[0], CHARGER_DOCK_POS[1], CHARGER_DOCK_POS[2]);
    } else if (visualState === 'idle') {
      const rx = Math.sin(t * 0.45 + slotIndex * 1.9) * 0.95;
      const rz = Math.cos(t * 0.35 + slotIndex * 1.3) * 0.55;
      targetPos.set(roamCenter[0] + rx, roamCenter[1], roamCenter[2] + rz);
    } else {
      targetPos.set(dockPosition[0], dockPosition[1], dockPosition[2]);
    }

    // 2. Smooth 2-wheel locomotion & steering
    const toTarget = toTargetScratchRef.current.subVectors(targetPos, posRef.current);
    const dist = toTarget.length();
    const maxSpeed = visualState === 'idle' && !activeCharging ? 0.95 : 2.6;
    const desiredVel = desiredVelScratchRef.current.set(0, 0, 0);
    if (dist > 0.02) {
      desiredVel.copy(toTarget).normalize().multiplyScalar(Math.min(maxSpeed, dist * 3.2));
    }

    const prevSpeed = velRef.current.length();
    velRef.current.lerp(desiredVel, Math.min(1, dt * 5.2));
    posRef.current.addScaledVector(velRef.current, dt);
    root.position.copy(posRef.current);

    const speed = velRef.current.length();
    let desiredHeading = Math.atan2(
      workstationPosition[0] - posRef.current.x,
      workstationPosition[2] - posRef.current.z
    );
    if (isMaster) {
      desiredHeading = Math.sin(t * 0.35) * 0.14;
    } else if (activeCharging && speed <= 0.16) {
      desiredHeading = Math.atan2(
        CHARGER_PYLON_POS[0] - posRef.current.x,
        CHARGER_PYLON_POS[2] - posRef.current.z
      );
    } else if (visualState === 'victory' || visualState === 'success') {
      // Face camera/center slightly on victory
      desiredHeading = Math.atan2(-posRef.current.x * 0.25, -1);
    } else if (speed > 0.16) {
      desiredHeading = Math.atan2(velRef.current.x, velRef.current.z);
    }

    const prevHeading = headingRef.current;
    headingRef.current = lerpAngle(headingRef.current, desiredHeading, Math.min(1, dt * 5.5));
    root.rotation.y = headingRef.current;

    // 3. Strictly 2 wheels spin proportional to velocity
    if (speed > 0.01) {
      const forwardDot =
        velRef.current.x * Math.sin(headingRef.current) +
        velRef.current.z * Math.cos(headingRef.current);
      const sign = forwardDot >= -0.01 ? 1 : -1;
      wheelRotRef.current += (sign * speed * dt) / WHEEL_RADIUS;
    } else if (isMaster && visualState !== 'failed') {
      wheelRotRef.current += 0.15 * dt;
    }
    if (leftWheelRef.current) leftWheelRef.current.rotation.x = wheelRotRef.current;
    if (rightWheelRef.current) rightWheelRef.current.rotation.x = wheelRotRef.current;

    // 4. Self-balancing pitch (lean forward on accel, tilt back on brake) + turn roll
    const accel = (speed - prevSpeed) / Math.max(dt, 0.001);
    const yawRate = (headingRef.current - prevHeading) / Math.max(dt, 0.001);
    const targetPitch =
      visualState === 'failed'
        ? 0.16
        : THREE.MathUtils.clamp(speed * 0.06 + accel * 0.025, -0.14, 0.16);
    const targetRoll = THREE.MathUtils.clamp(yawRate * 0.03, -0.08, 0.08);
    balancePitchRef.current = THREE.MathUtils.lerp(
      balancePitchRef.current,
      targetPitch,
      Math.min(1, dt * 7)
    );
    rollRef.current = THREE.MathUtils.lerp(rollRef.current, targetRoll, Math.min(1, dt * 7));
    body.rotation.x = balancePitchRef.current;
    body.rotation.z = rollRef.current;

    // 5. Sensor Head tracks Task Desk
    if (headRef.current) {
      const lookYaw = isMaster
        ? Math.sin(t * 0.9) * 0.28
        : Math.sin(t * 1.4 + slotIndex) * 0.14;
      headRef.current.rotation.y = THREE.MathUtils.lerp(
        headRef.current.rotation.y,
        lookYaw,
        Math.min(1, dt * 6)
      );
    }

    // 6. Articulated Side Arms: extend forward when working, raise high on victory
    if (leftArmRef.current && rightArmRef.current) {
      let targetArmX = -0.15 + Math.sin(t * 1.2 + slotIndex) * 0.06;
      if (visualState === 'working' || visualState === 'thinking' || visualState === 'sending') {
        targetArmX = -1.05 + Math.sin(t * 4.5 + slotIndex) * 0.22;
      } else if (visualState === 'victory' || visualState === 'success') {
        targetArmX = -2.45 + Math.sin(t * 5.0 + slotIndex) * 0.12;
      } else if (visualState === 'failed') {
        targetArmX = 0.25;
      }
      leftArmRef.current.rotation.x = THREE.MathUtils.lerp(
        leftArmRef.current.rotation.x,
        targetArmX,
        Math.min(1, dt * 7)
      );
      rightArmRef.current.rotation.x = THREE.MathUtils.lerp(
        rightArmRef.current.rotation.x,
        targetArmX,
        Math.min(1, dt * 7)
      );
    }

    // 7. Role-specific module animations
    if (holoRingRef.current) {
      holoRingRef.current.rotation.z += 0.95 * dt;
      holoRingRef.current.position.y = 1.88 + Math.sin(t * 2.2) * 0.04;
    }
    if (turbineRef.current) {
      const spin = visualState === 'working' ? 8.5 : visualState === 'failed' ? 0.2 : 1.8;
      turbineRef.current.rotation.z += spin * dt;
    }
    if (codePanelRef.current) {
      codePanelRef.current.visible =
        visualState === 'working' || visualState === 'thinking' || visualState === 'sending';
    }
    if (scanConeRef.current) {
      const showCone = visualState === 'scanning' || visualState === 'thinking';
      scanConeRef.current.visible = showCone;
      if (showCone) {
        scanConeRef.current.rotation.z = Math.sin(t * 4.5) * 0.28;
      }
    }

    // 8. Victory signal mast
    if (flagMastRef.current) {
      const extended = visualState === 'victory' || visualState === 'success';
      flagMastRef.current.scale.y = THREE.MathUtils.lerp(
        flagMastRef.current.scale.y,
        extended ? 1 : 0.001,
        Math.min(1, dt * 7)
      );
      flagMastRef.current.visible = flagMastRef.current.scale.y > 0.02;
    }

    // 9. Visor & Core LEDs: cyan/role = idle, amber = thinking/working, emerald = done, rose = fail
    const hazardBlink = visualState === 'failed' ? (Math.sin(t * 14) > 0 ? 1.5 : 0.15) : 1.0;
    const activeColor =
      visualState === 'victory' || visualState === 'success'
        ? '#22c55e'
        : visualState === 'failed'
          ? '#fb7185'
          : visualState === 'thinking' || visualState === 'working' || visualState === 'scanning'
            ? '#f59e0b'
            : visualState === 'sending'
              ? '#38bdf8'
              : accentColor;
    if (visorMatRef.current) {
      visorMatRef.current.color.set(activeColor);
      visorMatRef.current.emissive.set(activeColor);
      visorMatRef.current.emissiveIntensity = visualState === 'sending' ? 1.8 : hazardBlink;
    }
    if (coreMatRef.current) {
      coreMatRef.current.color.set(activeColor);
      coreMatRef.current.emissive.set(activeColor);
      coreMatRef.current.emissiveIntensity =
        visualState === 'victory' || visualState === 'success' ? 1.6 : hazardBlink;
    }

    // 10. On-chest 5-segment LED battery gauge
    const litCount = Math.max(1, Math.min(5, Math.ceil((battery / 100) * 5)));
    const batColor =
      battery >= 60 ? '#10b981' : battery >= 30 ? '#f59e0b' : '#ef4444';
    const lowPulse = battery < 30 ? 0.45 + 0.55 * Math.abs(Math.sin(t * 5.0)) : 1.0;
    batterySegRefs.current.forEach((mat, idx) => {
      if (!mat) return;
      const isLit = idx < litCount;
      mat.color.set(isLit ? batColor : '#1e293b');
      mat.emissive.set(isLit ? batColor : '#0f172a');
      mat.emissiveIntensity = isLit ? 1.25 * lowPulse : 0.1;
    });

    if (chargeRingRef.current) {
      chargeRingRef.current.opacity = 0.5 + 0.4 * Math.sin(t * 4.5);
    }

    // 10. Trail dots
    trailTimerRef.current += dt;
    if (trailTimerRef.current >= 0.09) {
      trailTimerRef.current = 0;
      const recycled = trailPointsRef.current.pop();
      if (recycled) {
        recycled.copy(posRef.current);
        trailPointsRef.current.unshift(recycled);
      }
    }
    for (let i = 0; i < TRAIL_COUNT; i++) {
      const m = trailRefs.current[i];
      if (!m) continue;
      const pt = trailPointsRef.current[i];
      m.position.set(pt.x, dockPosition[1] + 0.02, pt.z);
      m.visible = !isMaster && speed > 0.08;
    }
  });

  const floorLabel = shortFloorLabel(participant.id, participant.name);
  const roundedBat = Math.round(battery);
  const batTextColor =
    roundedBat >= 60 ? '#34d399' : roundedBat >= 30 ? '#fbbf24' : '#fb7185';
  const activeChargingVisual = isCharging && visualState === 'idle' && !isMaster;

  return (
    <>
      {!isMaster &&
        trailPointsRef.current.map((_, idx) => (
          <mesh
            key={idx}
            ref={(el) => {
              trailRefs.current[idx] = el;
            }}
            rotation={[-Math.PI / 2, 0, 0]}
            visible={false}
          >
            <circleGeometry args={[0.075 * (1 - idx / TRAIL_COUNT), 10]} />
            <meshBasicMaterial
              color={accentColor}
              transparent
              opacity={0.35 * (1 - idx / TRAIL_COUNT)}
            />
          </mesh>
        ))}

      <group
        ref={rootRef}
        position={startPos}
        scale={[scale, scale, scale]}
        onClick={(e) => {
          e.stopPropagation();
          onSelect(participant.id);
        }}
      >
        {/* STRICTLY 2 LARGE RUGGED SIDE WHEELS */}
        <group ref={leftWheelRef} position={[-0.44, WHEEL_RADIUS, 0]}>
          <mesh castShadow rotation={[0, 0, Math.PI / 2]}>
            <cylinderGeometry args={[WHEEL_RADIUS, WHEEL_RADIUS, 0.14, 24]} />
            <meshStandardMaterial color="#0b1120" metalness={0.3} roughness={0.82} />
          </mesh>
          <mesh rotation={[0, 0, Math.PI / 2]}>
            <cylinderGeometry args={[WHEEL_RADIUS * 0.56, WHEEL_RADIUS * 0.56, 0.155, 16]} />
            <meshStandardMaterial
              color={accentColor}
              emissive={accentColor}
              emissiveIntensity={selected ? 1.0 : 0.5}
            />
          </mesh>
        </group>

        <group ref={rightWheelRef} position={[0.44, WHEEL_RADIUS, 0]}>
          <mesh castShadow rotation={[0, 0, Math.PI / 2]}>
            <cylinderGeometry args={[WHEEL_RADIUS, WHEEL_RADIUS, 0.14, 24]} />
            <meshStandardMaterial color="#0b1120" metalness={0.3} roughness={0.82} />
          </mesh>
          <mesh rotation={[0, 0, Math.PI / 2]}>
            <cylinderGeometry args={[WHEEL_RADIUS * 0.56, WHEEL_RADIUS * 0.56, 0.155, 16]} />
            <meshStandardMaterial
              color={accentColor}
              emissive={accentColor}
              emissiveIntensity={selected ? 1.0 : 0.5}
            />
          </mesh>
        </group>

        {/* Heavy Base Axle & Stabilizer Chassis */}
        <mesh castShadow position={[0, WHEEL_RADIUS, 0]} rotation={[0, 0, Math.PI / 2]}>
          <cylinderGeometry args={[0.08, 0.08, 0.78, 12]} />
          <meshStandardMaterial color="#334155" metalness={0.75} roughness={0.3} />
        </mesh>

        {/* Self-Balancing Tall Upper Body */}
        <group ref={bodyRef} position={[0, WHEEL_RADIUS, 0]}>
          {/* Lower hip stabilizer housing */}
          <mesh castShadow receiveShadow position={[0, 0.12, 0]}>
            <boxGeometry args={[0.56, 0.24, 0.42]} />
            <meshStandardMaterial color="#1e293b" metalness={0.65} roughness={0.35} />
          </mesh>

          {/* Tall Upright Armored Torso */}
          <mesh castShadow receiveShadow position={[0, 0.62, 0]}>
            <boxGeometry args={[0.58, 0.78, 0.44]} />
            <meshStandardMaterial color="#273549" metalness={0.6} roughness={0.36} />
          </mesh>

          {/* Angled chest armor plate */}
          <mesh castShadow position={[0, 0.68, 0.21]} rotation={[-0.12, 0, 0]}>
            <boxGeometry args={[0.48, 0.56, 0.08]} />
            <meshStandardMaterial color="#334155" metalness={0.65} roughness={0.3} />
          </mesh>

          {/* Recessed Glowing Core Strip */}
          <mesh position={[0, isMaster ? 0.68 : 0.72, 0.26]}>
            <boxGeometry args={[0.12, isMaster ? 0.44 : 0.36, 0.025]} />
            <meshStandardMaterial
              ref={coreMatRef}
              color={accentColor}
              emissive={accentColor}
              emissiveIntensity={1.0}
            />
          </mesh>

          {/* On-Chest 5-Segment LED Battery Gauge (workers only; Master is always-on) */}
          {!isMaster && (
            <group position={[0, 0.43, 0.26]}>
              <mesh position={[0, 0, -0.008]}>
                <boxGeometry args={[0.42, 0.08, 0.015]} />
                <meshStandardMaterial color="#09111e" metalness={0.6} roughness={0.35} />
              </mesh>
              {[-0.144, -0.072, 0, 0.072, 0.144].map((x, idx) => (
                <mesh key={idx} position={[x, 0, 0.004]}>
                  <boxGeometry args={[0.056, 0.048, 0.012]} />
                  <meshStandardMaterial
                    ref={(el) => {
                      batterySegRefs.current[idx] = el;
                    }}
                    color="#10b981"
                    emissive="#10b981"
                    emissiveIntensity={1.1}
                  />
                </mesh>
              ))}
            </group>
          )}

          {/* Side role-colored trim plates */}
          <mesh position={[-0.3, 0.64, 0]}>
            <boxGeometry args={[0.03, 0.58, 0.34]} />
            <meshStandardMaterial color={accentColor} emissive={accentColor} emissiveIntensity={0.4} />
          </mesh>
          <mesh position={[0.3, 0.64, 0]}>
            <boxGeometry args={[0.03, 0.58, 0.34]} />
            <meshStandardMaterial color={accentColor} emissive={accentColor} emissiveIntensity={0.4} />
          </mesh>

          {/* Articulated Tech Sensor Head */}
          <group ref={headRef} position={[0, 1.15, 0.02]}>
            {/* Neck actuator */}
            <mesh castShadow position={[0, -0.08, 0]}>
              <cylinderGeometry args={[0.1, 0.12, 0.16, 12]} />
              <meshStandardMaterial color="#0f172a" metalness={0.7} roughness={0.3} />
            </mesh>
            {/* Geometric sensor head */}
            <mesh castShadow position={[0, 0.08, 0]}>
              <boxGeometry args={[0.42, 0.24, 0.34]} />
              <meshStandardMaterial color="#1e293b" metalness={0.65} roughness={0.3} />
            </mesh>
            {/* Beveled LED sensor visor bar */}
            <mesh position={[0, 0.09, 0.175]}>
              <boxGeometry args={[0.34, 0.065, 0.03]} />
              <meshStandardMaterial
                ref={visorMatRef}
                color={accentColor}
                emissive={accentColor}
                emissiveIntensity={1.1}
              />
            </mesh>
            {/* Industrial LiDAR / antenna fin */}
            <mesh castShadow position={[0.14, 0.28, -0.06]}>
              <boxGeometry args={[0.04, 0.22, 0.08]} />
              <meshStandardMaterial color={accentColor} emissive={accentColor} emissiveIntensity={0.5} />
            </mesh>

            {/* Oracle head-mounted laser scan cone */}
            {participant.id === 'oracle' && (
              <mesh
                ref={scanConeRef}
                position={[0, 0.06, 0.92]}
                rotation={[Math.PI / 2, 0, 0]}
                visible={false}
              >
                <coneGeometry args={[0.42, 1.35, 20, 1, true]} />
                <meshBasicMaterial
                  color="#a78bfa"
                  transparent
                  opacity={0.24}
                  side={THREE.DoubleSide}
                />
              </mesh>
            )}
          </group>

          {/* Sleek beveled shoulder armor pauldrons */}
          <mesh castShadow position={[-0.35, 0.98, 0]} rotation={[0, 0, 0.28]}>
            <boxGeometry args={[0.16, 0.1, 0.26]} />
            <meshStandardMaterial color="#334155" metalness={0.75} roughness={0.28} />
          </mesh>
          <mesh castShadow position={[0.35, 0.98, 0]} rotation={[0, 0, -0.28]}>
            <boxGeometry args={[0.16, 0.1, 0.26]} />
            <meshStandardMaterial color="#334155" metalness={0.75} roughness={0.28} />
          </mesh>

          {/* Articulated Side Arms / Tool Mounts */}
          <group ref={leftArmRef} position={[-0.36, 0.92, 0]}>
            <mesh castShadow position={[0, -0.22, 0.04]}>
              <boxGeometry args={[0.1, 0.48, 0.12]} />
              <meshStandardMaterial color="#475569" metalness={0.7} roughness={0.3} />
            </mesh>
            <mesh position={[0, -0.46, 0.08]}>
              <boxGeometry args={[0.08, 0.1, 0.14]} />
              <meshStandardMaterial color={accentColor} emissive={accentColor} emissiveIntensity={0.7} />
            </mesh>
          </group>
          <group ref={rightArmRef} position={[0.36, 0.92, 0]}>
            <mesh castShadow position={[0, -0.22, 0.04]}>
              <boxGeometry args={[0.1, 0.48, 0.12]} />
              <meshStandardMaterial color="#475569" metalness={0.7} roughness={0.3} />
            </mesh>
            <mesh position={[0, -0.46, 0.08]}>
              <boxGeometry args={[0.08, 0.1, 0.14]} />
              <meshStandardMaterial color={accentColor} emissive={accentColor} emissiveIntensity={0.7} />
            </mesh>
          </group>

          {/* Distinct Role Silhouettes */}
          {participant.id === 'orchestrator' && (
            <mesh ref={holoRingRef} position={[0, 1.88, 0]} rotation={[Math.PI / 2, 0, 0]}>
              <torusGeometry args={[0.45, 0.025, 12, 36]} />
              <meshBasicMaterial color="#38bdf8" transparent opacity={0.85} />
            </mesh>
          )}

          {participant.id === 'implementer' && (
            <mesh ref={codePanelRef} position={[0, 0.72, 0.56]} rotation={[-0.25, 0, 0]} visible={false}>
              <boxGeometry args={[0.52, 0.34, 0.015]} />
              <meshBasicMaterial color="#f59e0b" transparent opacity={0.55} />
            </mesh>
          )}

          {participant.id === 'differential_tester' && (
            <group position={[0, 1.02, 0.24]}>
              <mesh position={[-0.14, 0, 0]} rotation={[Math.PI / 2, 0, 0]}>
                <cylinderGeometry args={[0.055, 0.065, 0.18, 12]} />
                <meshStandardMaterial color="#fb7185" emissive="#fb7185" emissiveIntensity={1.1} />
              </mesh>
              <mesh position={[0.14, 0, 0]} rotation={[Math.PI / 2, 0, 0]}>
                <cylinderGeometry args={[0.055, 0.065, 0.18, 12]} />
                <meshStandardMaterial color="#fb7185" emissive="#fb7185" emissiveIntensity={1.1} />
              </mesh>
            </group>
          )}

          {(participant.id === 'compiler_runtime' || participant.id === 'compiler_tester') && (
            <group ref={turbineRef} position={[0, 0.72, -0.28]}>
              <mesh rotation={[Math.PI / 2, 0, 0]}>
                <torusGeometry args={[0.32, 0.04, 8, 12]} />
                <meshStandardMaterial color="#34d399" emissive="#34d399" emissiveIntensity={0.8} />
              </mesh>
            </group>
          )}

          {/* Extendable Victory Signal Mast / Flag */}
          <group ref={flagMastRef} position={[-0.22, 1.05, -0.18]} scale={[1, 0.001, 1]} visible={false}>
            <mesh position={[0, 0.45, 0]}>
              <cylinderGeometry args={[0.02, 0.025, 0.9, 10]} />
              <meshStandardMaterial color="#fde047" emissive="#facc15" emissiveIntensity={0.85} />
            </mesh>
            <mesh position={[0.2, 0.75, 0]}>
              <boxGeometry args={[0.38, 0.22, 0.015]} />
              <meshStandardMaterial color="#22c55e" emissive="#22c55e" emissiveIntensity={1.2} />
            </mesh>
          </group>
        </group>

        {/* Pulsing green charging ring when docked at CHARGER */}
        {isCharging && visualState === 'idle' && !isMaster && (
          <mesh position={[0, 0.035, 0]} rotation={[-Math.PI / 2, 0, 0]}>
            <ringGeometry args={[0.56, 0.65, 32]} />
            <meshBasicMaterial ref={chargeRingRef} color="#10b981" transparent opacity={0.85} />
          </mesh>
        )}

        {/* Selection ring */}
        {selected && (
          <mesh position={[0, 0.03, 0]} rotation={[-Math.PI / 2, 0, 0]}>
            <ringGeometry args={[0.68, 0.76, 32]} />
            <meshBasicMaterial color="#38bdf8" transparent opacity={0.95} />
          </mesh>
        )}

        {/* Tiny under-feet floor label with live battery % */}
        {!hideLabels && (
          <Html
            position={[0, 0.04, 0.58]}
            center
            distanceFactor={12}
            zIndexRange={[1, 15]}
            style={{ pointerEvents: 'none' }}
          >
            <div
              className={`floor-label ${selected ? 'selected' : ''} ${
                activeChargingVisual ? 'charging' : ''
              }`}
            >
              <span>{floorLabel}</span>
              {!isMaster && (
                <>
                  <span className="floor-sep">·</span>
                  <span className="floor-bat" style={{ color: batTextColor }}>
                    {activeChargingVisual ? '⚡' : '🔋'} {roundedBat}%
                  </span>
                </>
              )}
            </div>
          </Html>
        )}

        {/* Above-head space reserved strictly for short FIPA-ACL speech bubble */}
        {!hideLabels && speechBubble && (
          <Html
            position={[0, isMaster ? 2.18 : 1.98, 0]}
            center
            distanceFactor={12}
            zIndexRange={[1, 15]}
            style={{ pointerEvents: 'none' }}
          >
            <div
              className={`acl-bubble ${speechBubble.performative}`}
              style={{ borderLeftColor: PERFORMATIVE_COLORS[speechBubble.performative] }}
            >
              <span className={`acl-pill ${speechBubble.performative}`}>
                {PERFORMATIVE_LABELS[speechBubble.performative]}
              </span>
              <span className="acl-text">{speechBubble.text}</span>
            </div>
          </Html>
        )}
      </group>
    </>
  );
});
