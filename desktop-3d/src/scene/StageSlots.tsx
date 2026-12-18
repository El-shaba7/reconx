import { memo, useCallback, useMemo } from 'react';
import type {
  FlyingCapsule,
  Participant,
  RobotSpeechBubble,
  RoverVisualState,
  TargetDocState,
} from '../types/arena';
import { AclCapsulesLayer } from './AclCapsule';
import { ChargingStation } from './ChargingStation';
import { RoverBot } from './RoverBot';
import { TargetDocument } from './TargetDocument';
import { Workstation } from './Workstation';

export interface SlotPlacement {
  participant: Participant;
  dockPosition: [number, number, number];
  workstationPosition: [number, number, number];
  workstationRotationY: number;
  workstationLabel?: string;
  roamCenter: [number, number, number];
  isMaster: boolean;
  accentColor: string;
}

export const MASTER_CONSOLE_POS: [number, number, number] = [0, 0.04, -2.85];
export const MASTER_DOCK_POS: [number, number, number] = [0, 0.04, -3.75];

const WORKER_LAYOUT: Record<
  string,
  {
    label: string;
    workstation: [number, number, number];
    wsRotY: number;
    dock: [number, number, number];
    roam: [number, number, number];
  }
> = {
  implementer: {
    label: 'PC-1',
    workstation: [-3.4, 0.04, 2.25],
    wsRotY: Math.PI,
    dock: [-3.4, 0.04, 1.25],
    roam: [-2.8, 0.04, -0.35],
  },
  oracle: {
    label: 'PC-2',
    workstation: [0.0, 0.04, 2.95],
    wsRotY: Math.PI,
    dock: [0.0, 0.04, 1.95],
    roam: [0.0, 0.04, 0.15],
  },
  compiler_tester: {
    label: 'PC-3',
    workstation: [3.4, 0.04, 2.25],
    wsRotY: Math.PI,
    dock: [3.4, 0.04, 1.25],
    roam: [2.8, 0.04, -0.35],
  },
};

const ROLE_COLORS: Record<string, string> = {
  orchestrator: '#38bdf8',
  implementer: '#f59e0b',
  oracle: '#a78bfa',
  compiler_tester: '#34d399',
  differential_tester: '#fb7185',
  compiler_runtime: '#34d399',
};

export function computeSlotPlacements(participants: Participant[]): SlotPlacement[] {
  const master =
    participants.find((p) => p.id === 'orchestrator') ?? participants[0];
  const others = participants.filter((p) => p.id !== master?.id);

  const slots: SlotPlacement[] = [];
  if (master) {
    slots.push({
      participant: master,
      dockPosition: MASTER_DOCK_POS,
      workstationPosition: MASTER_CONSOLE_POS,
      workstationRotationY: 0,
      roamCenter: MASTER_DOCK_POS,
      isMaster: true,
      accentColor: ROLE_COLORS[master.id] ?? '#38bdf8',
    });
  }

  others.forEach((participant) => {
    const cfg = WORKER_LAYOUT[participant.id] ?? WORKER_LAYOUT.oracle;
    slots.push({
      participant,
      dockPosition: cfg.dock,
      workstationPosition: cfg.workstation,
      workstationRotationY: cfg.wsRotY,
      workstationLabel: cfg.label,
      roamCenter: cfg.roam,
      isMaster: false,
      accentColor: ROLE_COLORS[participant.id] ?? '#60a5fa',
    });
  });

  return slots;
}

interface StageSlotsProps {
  slots: SlotPlacement[];
  roverStates: Record<string, RoverVisualState>;
  batteries: Record<string, number>;
  chargingAgentId: string | null;
  speechBubbles: Record<string, RobotSpeechBubble | null>;
  capsules: FlyingCapsule[];
  onCapsuleComplete: (id: string) => void;
  hideLabels?: boolean;
  selectedParticipantId: string | null;
  onSelectParticipant: (id: string) => void;
  targetDoc: TargetDocState | null;
}

export const StageSlots = memo(function StageSlots({
  slots,
  roverStates,
  batteries,
  chargingAgentId,
  speechBubbles,
  capsules,
  onCapsuleComplete,
  hideLabels = false,
  selectedParticipantId,
  onSelectParticipant,
  targetDoc,
}: StageSlotsProps) {
  const findPos = useCallback(
    (id: string): [number, number, number] =>
      slots.find((s) => s.participant.id === id)?.dockPosition ?? MASTER_DOCK_POS,
    [slots]
  );

  const docFromPos = useMemo(
    () => (targetDoc ? findPos(targetDoc.fromParticipantId) : MASTER_DOCK_POS),
    [findPos, targetDoc]
  );
  const docToPos = useMemo(
    () => (targetDoc ? findPos(targetDoc.toParticipantId) : MASTER_DOCK_POS),
    [findPos, targetDoc]
  );

  const isArenaIdle = Object.values(roverStates).every((s) => s === 'idle');
  const chargingActive = Boolean(chargingAgentId && isArenaIdle);

  return (
    <group>
      {/* Single Right-Wall Charging Station */}
      <ChargingStation chargingActive={chargingActive} hideLabels={hideLabels} />

      {/* 3D Computer Workstations & Master Command Console + Recessed Station Pads */}
      {slots.map((slot) => {
        const state = roverStates[slot.participant.id] ?? 'idle';
        const isWorkingAtDesk = state !== 'idle';
        const padRadius = slot.isMaster ? 1.15 : 0.92;
        return (
          <group key={`ws-${slot.participant.id}`}>
            <mesh
              receiveShadow
              position={[slot.workstationPosition[0], 0.022, slot.workstationPosition[2]]}
              rotation={[-Math.PI / 2, 0, 0]}
            >
              <circleGeometry args={[padRadius, 36]} />
              <meshStandardMaterial color="#0d1e38" metalness={0.55} roughness={0.42} />
            </mesh>
            <mesh
              position={[slot.workstationPosition[0], 0.024, slot.workstationPosition[2]]}
              rotation={[-Math.PI / 2, 0, 0]}
            >
              <ringGeometry args={[padRadius - 0.045, padRadius, 36]} />
              <meshBasicMaterial
                color={slot.accentColor}
                transparent
                opacity={isWorkingAtDesk ? 0.58 : 0.22}
              />
            </mesh>
            <Workstation
              roleId={slot.participant.id}
              label={slot.workstationLabel}
              position={slot.workstationPosition}
              rotationY={slot.workstationRotationY}
              accentColor={slot.accentColor}
              active={isWorkingAtDesk}
              isMaster={slot.isMaster}
              hideLabels={hideLabels}
            />
          </group>
        );
      })}

      {/* Autonomous 2-Wheeled Robots */}
      {slots.map((slot, idx) => (
        <RoverBot
          key={slot.participant.id}
          participant={slot.participant}
          dockPosition={slot.dockPosition}
          workstationPosition={slot.workstationPosition}
          roamCenter={slot.roamCenter}
          isMaster={slot.isMaster}
          accentColor={slot.accentColor}
          visualState={roverStates[slot.participant.id] ?? 'idle'}
          battery={batteries[slot.participant.id] ?? 100}
          isCharging={chargingAgentId === slot.participant.id && isArenaIdle}
          speechBubble={speechBubbles[slot.participant.id] ?? null}
          hideLabels={hideLabels}
          selected={selectedParticipantId === slot.participant.id}
          onSelect={onSelectParticipant}
          slotIndex={idx}
        />
      ))}

      <AclCapsulesLayer
        capsules={capsules}
        findPosition={findPos}
        onComplete={onCapsuleComplete}
      />

      {targetDoc && (
        <TargetDocument
          fromPosition={docFromPos}
          toPosition={docToPos}
          status={targetDoc.status}
          flightKey={targetDoc.flightKey}
          restingOnDesk={
            targetDoc.toParticipantId === 'task_desk' ||
            targetDoc.toParticipantId === 'orchestrator'
          }
        />
      )}
    </group>
  );
});
