# ReconX 3D Arena — Performance Baseline (Phase 1)

**Date**: 2026-12-18  
**Environment**: Linux headless Chromium (`1280×800`, `dpr: 2` -> `2560×1600` backing store), Vite 6.4.6 dev server (`http://127.0.0.1:5173`), `reconx_arena` connected on `127.0.0.1:8765`.  
**Baseline Screenshot**: `desktop-3d/docs/visual-upgrade/baseline-before.png`

---

## 1. Measured Idle Baseline (3000 ms `requestAnimationFrame` window)

| Metric | Baseline Value | Notes |
|---|---:|---|
| Average FPS | `2.90` | Measured over 3000 ms (`9` frames) in software WebGL (`dpr: 2`) |
| 1% Low FPS | `1.88` | Computed from p99 frame time |
| Avg Frame Time | `345.39 ms` | |
| p95 Frame Time | `533.30 ms` | |
| Max Frame Time | `533.30 ms` | |
| JS Heap (used / total) | `42.63 MB / 77.63 MB` | `performance.memory` |
| React Idle Re-render Rate | `4.0 Hz` (`250 ms` interval) | Verified by source audit: `TICK_BATTERY` returns new state object every 250 ms even when idle at `100%` |
| Draw Calls / Triangles / Active Meshes | `NOT MEASURED` (runtime) / `~150+` meshes (source) | Un-instanced inline geometries + `2048×2048` shadow map |
| GPU Frame Time / CPU Usage | `NOT MEASURED` | Not exposed by browser `performance` API |

---

## 2. Observed Bottlenecks

1. **`TICK_BATTERY` 4 Hz Full-Tree Re-render**: `App.tsx:543-548` dispatches `tickBattery(isArenaIdle)` every 250 ms; `useArenaStore.ts:516-548` unconditionally allocates `{ ...state, batteries, chargingAgentId }`, triggering full `ArenaScene` + HUD re-renders 4×/sec even when all batteries are `100%` and `chargingAgentId === null`.
2. **Per-Frame `THREE.Vector3` Allocations**: `RoverBot.tsx:108,124,127` allocates 3 vectors per bot per frame (12/frame), and `TargetDocument.tsx:54` allocates 1 vector per frame while resting.
3. **`2048×2048` Shadow Map on `dpr=2`**: High fill-rate cost in software WebGL / mid-range iGPUs, plus unshared geometries/materials.
