# ReconX 3D Arena — Direction A Implementation Plan (Phase 0)

**Branch**: `feature/desktop-3d-arena` @ `bde80e0`  
**Direction**: Direction A — Professional Robotics Lab

---

## 1. Current Implementation Map

| Area | Current File(s) | Key Findings |
|---|---|---|
| Store & Battery | `desktop-3d/src/state/useArenaStore.ts` | `TICK_BATTERY` (L516-548) spreads `batteries` and returns a new object every `250ms` even when idle at `100%` or active with `chargingAgentId === null`. |
| App & Render Tree | `desktop-3d/src/App.tsx` | Calls `tickBattery(isArenaIdle)` every `250ms`; `ArenaScene` and children are not `React.memo`-ized. |
| 3D Canvas & Lights | `desktop-3d/src/scene/ArenaScene.tsx` | `hemisphereLight`, 2x `directionalLight` (`2048×2048` shadow map), `Sparkles`, `OrbitControls`; no `<Environment>` / `<Lightformer>` IBL. |
| Deck & Grid | `desktop-3d/src/scene/CommandDeck.tsx` | `<gridHelper args={[11.4, 24, '#244e94', '#163569']} />` aliases at oblique angles. |
| Stage & Stations | `desktop-3d/src/scene/StageSlots.tsx` | `Master`, `PC-1`, `PC-2`, `PC-3` have no recessed floor pads; `findPos` and `TargetDocument` positions are recreated per render. |
| Hot `useFrame` Paths | `RoverBot.tsx`, `TargetDocument.tsx` | `RoverBot` allocates `3 × new THREE.Vector3()` per frame (L108, L124, L127) + `.clone()` every `0.09s` (L302); `TargetDocument` allocates `new THREE.Vector3()` per frame when resting (L54). |
| CSS Typography | `desktop-3d/src/index.css` | `.terminal-empty` (`#64748b`), `.term-round` (`#64748b`), `.summary-run-id` (`#64748b`), and `.line-no` (`#475569`) have low contrast on `#05070a`/`#04060a`. |

---

## 2. Files Expected to Change

- **P0 (Performance & Contrast)**:
  - `desktop-3d/src/state/useArenaStore.ts` (`TICK_BATTERY` referential stability)
  - `desktop-3d/src/scene/ArenaScene.tsx`, `StageSlots.tsx`, `CommandDeck.tsx`, `Workstation.tsx`, `ChargingStation.tsx`, `RoverBot.tsx` (`React.memo` on pure 3D subtrees + `useMemo` for stable props)
  - `desktop-3d/src/scene/RoverBot.tsx`, `TargetDocument.tsx` (scratch `Vector3` refs in `useFrame`)
  - `desktop-3d/src/index.css` (metadata text contrast)
- **P1 (Studio IBL, Anti-Aliased Grid, Station Pads)**:
  - `desktop-3d/src/scene/ArenaScene.tsx` (`<Environment resolution={128}>` + `<Lightformer>`)
  - `desktop-3d/src/scene/CommandDeck.tsx` (Drei `<Grid>` replacement)
  - `desktop-3d/src/scene/StageSlots.tsx` (recessed station floor pads)
- **P2 (Motion Polish)**:
  - `desktop-3d/src/scene/RoverBot.tsx`, `Workstation.tsx`, `ChargingStation.tsx` (`THREE.MathUtils.damp` state transitions & subtle idle breathing)

---

## 3. Dependencies, Risks & Verification

- **Dependencies**: P0 must land and be verified before P1/P2.
- **Risks**: `<Environment>` IBL or `<Grid>` shader could add GPU cost if resolution is too high; keep `resolution={128}` and verify FPS before/after.
- **Verification**: Live browser performance instrumentation via `preview_evaluate` (`requestAnimationFrame` FPS/frame-time, `performance.memory` JS heap, WebGL draw calls/triangles/geometries via Three.js `gl.info` or Canvas inspection), `npm test`, `npm run build`, and before/after screenshots.
