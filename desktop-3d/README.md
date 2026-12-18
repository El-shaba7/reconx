# ReconX 3D Arena (`desktop-3d`)

Interactive Electron + React + Three.js desktop visualizer and control surface for the **ReconX** binary reconstruction backend (`reconx_arena`).

---

## 1. Architecture & Technology Stack

- **Desktop Shell:** Electron `33.4.11` (`electron/main.ts`, `electron/preload.ts`)
- **UI & State:** React `18.3.1`, TypeScript `5.6.3`, Vite `6.0.0`, `lucide-react`
- **3D Rendering:** `three` `^0.169.0`, `@react-three/fiber` `^8.17.10`, `@react-three/drei` `^9.117.3`
- **Backend Transport:** HTTP REST + Server-Sent Events (`src/api/arenaClient.ts`, `src/api/sseClient.ts`, `src/api/backendAdapter.ts`)

> [!NOTE]
> **Backend-Truth Semantics:** Agent movements, desk assignments, and FIPA-ACL log entries are a deterministic **`BACKEND_EVENT_PROJECTION`** of real `reconx-event-v1` backend events (`src/state/aclMapper.ts`). They visualize backend progress rather than autonomous agent-to-agent negotiation.

---

## 2. Main UI & 3D Scene Components

### HUD & Controls (`src/ui/`)
- **`TopBar.tsx`:** Backend health indicator (`Connected` / `SSE Live`), target selector (`pktdec`, `binint`, `rld`, `cksum`, `kvparse`), backend mode (`Real LLM (config)` vs `Mock (safe)`), `Launch` button, run selector, and JSONL export.
- **`LeftCommsPanel.tsx`:** Live `fipa-acl.log` stream projected from backend events.
- **`SidePanel.tsx`:** Dynamic participant discovery via `/api/participants` (with `ARENA_4_ROSTER` offline fallback), `ACL`, `Agents`, and `Evidence` tabs with performative filters.
- **`BottomDock.tsx`:** Timeline scrubber, play/pause, step controls, and playback speed (`0.5x`–`4x`).
- **`RunSummaryCard.tsx`:** Run status, requested vs. actual model attribution, compile state, rounds, counterexamples, explicit `Evaluate` trigger, and `View Code` trigger.
- **`OutputModal.tsx`:** Candidate C source viewer (`round0_initial.c`, `round1_patched.c`, etc.), diagnostics, and SHA-256 metadata.

### 3D Robotics Lab (`src/scene/`)
- **`ArenaScene.tsx`:** Lighting rig, procedural studio IBL (`<Environment resolution={128}>` with 3 `<Lightformer>` panels), `1024x1024` directional shadows, and `OrbitControls`.
- **`CommandDeck.tsx`:** Lab floor with anti-aliased fading `<Grid>` (`@react-three/drei`).
- **`StageSlots.tsx`:** Spatial layout for `Master`, `PC-1`, `PC-2`, `PC-3` (with recessed circular station pads), and `CHARGER`.
- **`RoverBot.tsx` / `Workstation.tsx` / `ChargingStation.tsx` / `TargetDocument.tsx` / `AclCapsule.tsx`:** Animated rover agents (`Coder`, `Oracle`, `Tester`), desk monitor/strip damping (`THREE.MathUtils.damp`), charging bars, and message capsules.

---

## 3. State Management & Performance

- **Store (`src/state/useArenaStore.ts`):** Manages live SSE streaming, pacer-drain synchronization, run replay, battery ticks, and terminal run states.
- **Performance Optimizations:**
  - `TICK_BATTERY` returns `state` unchanged when battery levels and `chargingAgentId` do not change (eliminating idle 4 Hz full-tree re-renders).
  - `React.memo` on 3D scene components (`ArenaScene`, `StageSlots`, `CommandDeck`, `Workstation`, `ChargingStation`, `RoverBot`, `TargetDocument`).
  - Zero per-frame `new THREE.Vector3()` allocations in `useFrame` loops (`RoverBot.tsx`, `TargetDocument.tsx`).
  - `1024x1024` shadow maps and no heavy post-processing (`EffectComposer` / `Bloom` omitted by default).

---

## 4. Running, Building & Testing

```bash
cd desktop-3d
npm install
npm test          # TypeScript test compile + Node test runner (7/7 unit tests)
npm run build     # tsc (electron + renderer) + vite production build
```

To run the UI against a live `reconx_arena` server (`http://127.0.0.1:8766`):

```bash
# Terminal 1: start reconx_arena backend (from repo root)
PYTHONPATH=src:. python -m reconx_arena serve --host 127.0.0.1 --port 8766 --config config/smoke.json

# Terminal 2: start Vite dev server (or Electron dev)
cd desktop-3d
npm run dev:vite
# Open http://127.0.0.1:5173/?apiBase=http://127.0.0.1:8766
```

---

## 5. Additional Documentation

- [BACKEND_INTEGRATION.md](./docs/BACKEND_INTEGRATION.md) & [REAL_BACKEND_CONTRACT.md](./docs/REAL_BACKEND_CONTRACT.md)
- [INTEGRATION_BASELINE.md](./docs/INTEGRATION_BASELINE.md) & [KNOWN_ISSUES.md](./docs/KNOWN_ISSUES.md)
- [VISUAL_DESIGN_PROPOSAL.md](./docs/VISUAL_DESIGN_PROPOSAL.md)
- [ARM_D_DEEP_RE_VIDEO_VERIFICATION.md](./docs/verification/ARM_D_DEEP_RE_VIDEO_VERIFICATION.md)
