import { Environment, Lightformer, OrbitControls, Sparkles } from '@react-three/drei';
import { Canvas } from '@react-three/fiber';
import { Component, memo, useMemo, type ErrorInfo, type ReactNode } from 'react';
import type {
  FlyingCapsule,
  Participant,
  RobotSpeechBubble,
  RoverVisualState,
  TargetDocState,
} from '../types/arena';
import { CommandDeck } from './CommandDeck';
import { computeSlotPlacements, StageSlots } from './StageSlots';

interface ErrorBoundaryProps {
  children: ReactNode;
}

interface ErrorBoundaryState {
  hasError: boolean;
  message: string;
}

class CanvasErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { hasError: false, message: '' };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { hasError: true, message: error.message };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error('3D Canvas error:', error, info);
  }

  render() {
    if (this.state.hasError) {
      return (
        <div className="canvas-fallback">
          <h2>3D Viewport Unavailable</h2>
          <p>{this.state.message || 'WebGL initialization failed.'}</p>
        </div>
      );
    }
    return this.props.children;
  }
}

interface ArenaSceneProps {
  participants: Participant[];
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

export const ArenaScene = memo(function ArenaScene({
  participants,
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
}: ArenaSceneProps) {
  const slots = useMemo(() => computeSlotPlacements(participants), [participants]);

  return (
    <div className="arena-canvas-wrap">
      <CanvasErrorBoundary>
        <Canvas
          shadows
          dpr={[1, 2]}
          camera={{ position: [0, 7.2, 9.6], fov: 42, near: 0.1, far: 100 }}
        >
          <color attach="background" args={['#0d1f3c']} />
          <fog attach="fog" args={['#0d1f3c', 14, 34]} />

          {/* Studio 3-point lighting + procedural IBL */}
          <hemisphereLight args={['#8ec5ff', '#0b1930', 0.52]} />
          <Environment resolution={128}>
            <Lightformer
              form="rect"
              intensity={1.4}
              color="#e0f2fe"
              scale={[10, 4, 1]}
              position={[0, 8, 2]}
              rotation={[Math.PI / 2, 0, 0]}
            />
            <Lightformer
              form="rect"
              intensity={1.1}
              color="#38bdf8"
              scale={[8, 2, 1]}
              position={[-7, 3, -5]}
              rotation={[0, Math.PI / 4, 0]}
            />
            <Lightformer
              form="rect"
              intensity={0.9}
              color="#fff7ed"
              scale={[6, 3, 1]}
              position={[7, 4, 5]}
              rotation={[0, -Math.PI / 3, 0]}
            />
          </Environment>
          <directionalLight
            position={[9, 14, 7]}
            intensity={1.55}
            color="#fff7ed"
            castShadow
            shadow-mapSize-width={1024}
            shadow-mapSize-height={1024}
            shadow-camera-near={1}
            shadow-camera-far={35}
            shadow-camera-left={-9}
            shadow-camera-right={9}
            shadow-camera-top={9}
            shadow-camera-bottom={-9}
          />
          <directionalLight position={[-8, 5, -7]} intensity={0.65} color="#38bdf8" />

          {/* Subtle ambient depth particles */}
          <Sparkles
            count={55}
            scale={[14, 5, 14]}
            position={[0, 2.2, 0]}
            size={1.6}
            speed={0.22}
            opacity={0.35}
            color="#7dd3fc"
          />

          <CommandDeck />
          <StageSlots
            slots={slots}
            roverStates={roverStates}
            batteries={batteries}
            chargingAgentId={chargingAgentId}
            speechBubbles={speechBubbles}
            capsules={capsules}
            onCapsuleComplete={onCapsuleComplete}
            hideLabels={hideLabels}
            selectedParticipantId={selectedParticipantId}
            onSelectParticipant={onSelectParticipant}
            targetDoc={targetDoc}
          />

          <OrbitControls
            makeDefault
            enableDamping
            dampingFactor={0.07}
            minDistance={5.5}
            maxDistance={20}
            minPolarAngle={0.25}
            maxPolarAngle={Math.PI / 2 - 0.08}
            target={[0, 0.3, -0.1]}
          />
        </Canvas>
      </CanvasErrorBoundary>
    </div>
  );
});
