# ReconX 3D Arena — Visual Design & Smoothness Proposal

**Status**: Proposal Only (No source files modified)  
**Target**: `desktop-3d/` on PR #9 (`feature/desktop-3d-arena`)  
**Date**: 2026-12-18

---

## 1. Current Visual Audit

Audited against `desktop-3d/src/scene/` and `desktop-3d/src/index.css`:

### A. 3D Environment
- **Canvas & Camera (`ArenaScene.tsx:79-85`)**: `shadows` (`PCFSoftShadowMap`), `dpr={[1, 2]}`, `camera={{ position: [0, 7.2, 9.6], fov: 42, near: 0.1, far: 100 }}`. Background `#0d1f3c` with matching `<fog args={['#0d1f3c', 14, 34]} />`.
- **Lighting (`ArenaScene.tsx:88-103`)**:
  - `<hemisphereLight args={['#8ec5ff', '#0b1930', 0.72]} />`
  - Key `<directionalLight position={[9, 14, 7]} intensity={1.55} color="#fff7ed" castShadow shadow-mapSize={[2048, 2048]} />`
  - Rim `<directionalLight position={[-8, 5, -7]} intensity={0.65} color="#38bdf8" />`
  - No `<Environment>` IBL map, no local workstation/charger `pointLight`s, and no post-processing.
- **Spatial Layout (`CommandDeck.tsx`, `StageSlots.tsx`, `ChargingStation.tsx`)**:
  - `12 × 10` deck slab centered at `[0, -0.25, 0]` with `<gridHelper args={[11.4, 24, '#244e94', '#163569']} />` and 4 corner bollards.
  - `Master` console at `[0, 0.04, -2.85]` (dock `[0, 0.04, -3.75]`).
  - `PC-1` (`implementer`) at `[-3.4, 0.04, 2.25]`, `PC-2` (`oracle`) at `[0.0, 0.04, 2.95]`, `PC-3` (`compiler_tester`) at `[3.4, 0.04, 2.25]`.
  - `CHARGER` pylon at `[5.35, 0.04, -0.3]` (floor pad `[4.35, 0.04, -0.3]`).
  - `TaskDesk.tsx` (`[0, 0.04, -1.55]`) is defined but unused in `ArenaScene.tsx` / `StageSlots.tsx`.
- **Materials & Proportions**:
  - Primitive `boxGeometry` / `cylinderGeometry` / `torusGeometry` with uniform dark-slate `meshStandardMaterial` (`metalness: 0.45–0.75`, `roughness: 0.28–0.52`) and unlit `meshBasicMaterial` for floor trim, monitor bars, and trail dots.

### B. Motion & Smoothness
- **Robot Movement (`RoverBot.tsx:100-311`)**: Smooth `lerp` velocity (`dt * 5.2`), heading `lerpAngle` (`dt * 5.5`), wheel rotation, self-balance pitch/roll (`dt * 7`), and 10-dot trail updated every `0.09s`.
- **Workstations & Charger (`Workstation.tsx:31-36`, `ChargingStation.tsx:21-43`)**: `useFrame` modulates `emissiveIntensity` on monitor planes and charger bars.
- **Bottlenecks Found**:
  1. `App.tsx:554-559` runs `tickBattery` every `250ms`; `useArenaStore.ts:522, 548` returns a new state object even when idle at `100%`, forcing **full React re-renders of `ArenaScene` and all HUD panels 4×/sec**.
  2. **Zero geometry/material sharing**: every `Workstation` and `RoverBot` allocates its own inline JSX geometries and materials.
  3. **Per-frame GC allocations**: `RoverBot.tsx` allocates `3 × new THREE.Vector3()` per bot per frame (12/frame), plus `.clone()` every `0.09s`; `TargetDocument.tsx:54` allocates `new THREE.Vector3()` every frame while resting.
  4. **8–9 concurrent `<Html distanceFactor={12}>` portals** updating CSS 3D transforms every frame.

### C. Desktop UI (`index.css`)
- Clean dark-glass HUD (`--glass: rgba(11, 25, 48, 0.78)`, `backdrop-filter: blur(12px)`, `1px solid rgba(56, 189, 248, 0.24)`).
- Left `fipa-acl.log` (`252px`), right `SidePanel` (`292px`), `TopBar` (`52px`), `BottomDock` (`56px`), `RunSummaryCard` (`430px`), `OutputModal` (`min(760px, 92vw)`).
- **Contrast & Density**: `#64748b` on `#05070a` (`.terminal-empty`, `.summary-run-id`, `.term-round`) and `#475569` on `#04060a` (`.line-no`) fall below 4.5:1 WCAG contrast at 10–11px.

---

## 2. Identified Weaknesses

1. **Flat Material Lighting**: Without an `<Environment>` IBL reflection map, dark metallic surfaces (`metalness: 0.7`) look matte/flat in shadow regions, reducing depth between `PC-1/2/3`, rovers, and the floor slab.
2. **Unconnected Center Zone**: Because `TaskDesk` is unused and `TargetDocument` floats over `Master`, the center of the `12 × 10` deck feels visually empty when rovers are docked.
3. **4 Hz Idle Re-render Churn**: `TICK_BATTERY` re-renders the entire React tree 4×/sec even when nothing changes, causing subtle frame pacing jitter on mid-range GPUs.
4. **Hard-edged `meshBasicMaterial` Trim & `gridHelper`**: The `gridHelper` (`#244e94` / `#163569`) aliases at oblique angles and lacks distance fade, while `meshBasicMaterial` perimeter strips don't respond to lighting or subtle bloom.
5. **No Camera Focus Feedback**: Clicking a rover or workstation selects it in `SidePanel`, but the camera stays static—no smooth focus or subtle framing cue.
6. **Low-Contrast Metadata Text**: `#64748b` / `#475569` timestamps, line numbers, and run IDs are dim on `#05070a`.

---

## 3. Three Proposed Visual Directions

### Direction A — Professional Robotics Lab *(Recommended)*
- **Visual Identity**: Precision engineering testbed inspired by modern robotics labs (Boston Dynamics / ABB digital twin consoles)—restrained, crisp, physically grounded.
- **Color Palette**: Deep slate void (`#0a1526`), brushed anodized aluminum (`#1e293b` / `#334155`), neutral studio key (`#f8fafc`), cool sky fill (`#7dd3fc`), calibrated status accents (`#38bdf8` active, `#10b981` pass, `#f59e0b` coder/warn, `#f43f5e` fail).
- **Lighting & Materials**: Add `<Environment preset="warehouse" environmentIntensity={0.28} />` (or procedural `<Lightformer>` studio softboxes) so metallic rover chassis and desk legs catch crisp rim reflections; keep `hemisphereLight` restrained (`0.45`) so shadows read cleanly.
- **3D Scene Improvements**: Replace `gridHelper` with a custom anti-aliased shader `<Grid>` (`fadeDistance={16}`, subtle cell/section lines); add beveled floor zone pads under `PC-1/2/3` and `Master`; subtle contact shadows under rovers.
- **Animation Style**: Smooth damped mechanical motion; crisp 250ms–400ms state transitions; subtle breathing core LED when idle.
- **Desktop Panel Treatment**: Keep current layout; raise muted text from `#64748b` to `#94a3b8`, unify monospace badges, add subtle inner hairline (`rgba(255,255,255,0.06)`).
- **Performance Impact**: Low-to-neutral (procedural `<Lightformer>` IBL + `<Grid>` shader actually reduces aliasing; memoization + `TICK_BATTERY` fix improves FPS).
- **Pros / Cons**: (+) Maximum readability, timeless engineering credibility, zero visual clutter. (–) Less dramatic "sci-fi" spectacle than Direction B.

### Direction B — Futuristic AI Operations Center
- **Visual Identity**: Atmospheric dark-room command deck with selective emissive accents and subtle holographic data cues.
- **Color Palette**: Obsidian `#050914`, deep navy `#0f172a`, selective cyan `#0ea5e9` / teal `#2dd4bf` (`toneMapped={false}`, `emissiveIntensity: 1.6–2.2`), amber `#f59e0b`.
- **Lighting & Materials**: Dimmer ambient/hemisphere (`0.25`), stronger directional key + subtle `<EffectComposer><Bloom luminanceThreshold={0.9} intensity={0.35} mipmapBlur /></EffectComposer>` so only visors, charger bars, and `AclCapsule`s glow.
- **3D Scene Improvements**: Translucent holographic ring around `Master` console, subtle floor conduit lines connecting `Master` -> `PC-1/2/3` (lit only when a real event targets that station), and softer `Sparkles`.
- **Animation Style**: Flowing Bezier capsules with faint trailing glow; gentle pulse on active station conduit.
- **Desktop Panel Treatment**: Slightly deeper glass (`rgba(5, 9, 20, 0.84)`) with crisp cyan active borders.
- **Performance Impact**: Moderate (+1–2 ms/frame GPU cost from `EffectComposer` + `Bloom` on integrated GPUs; should be toggleable).
- **Pros / Cons**: (+) High visual impact and immersion. (–) Risk of bloom wash-out or lower FPS on laptops without discrete GPUs.

### Direction C — Minimal Scientific Simulation
- **Visual Identity**: High-clarity technical CAD/simulation viewport prioritizing spatial legibility and zero distraction.
- **Color Palette**: Cool charcoal `#0f172a`, matte slate `#1e293b`, crisp white/ice-blue labels (`#e2e8f0`), muted semantic accents.
- **Lighting & Materials**: Even, soft lighting with matte `roughness: 0.6–0.75`, reduced `Sparkles` (or removed), clean orthographic-feeling `fov: 36`.
- **3D Scene Improvements**: Clean floor coordinate markers, thin wireframe bounding rings for active stations, flat-shaded crisp geometry.
- **Animation Style**: Direct, minimal easing; no decorative bobbing or floating particles.
- **Desktop Panel Treatment**: Higher-opacity solid dark panels (`rgba(15, 23, 42, 0.94)`), minimal blur, maximum text contrast.
- **Performance Impact**: Positive (fastest FPS, lowest GPU/VRAM usage).
- **Pros / Cons**: (+) Best accessibility, zero distraction, fastest rendering. (–) Feels austere compared to the current Arena personality.

---

## 4. Recommended Direction & Justification

**Recommended: Direction A — Professional Robotics Lab** (with optional subtle selective bloom from Direction B only if GPU budget allows).

- **Why**: ReconX is a formal reverse-engineering and differential-testing research tool. Direction A preserves the exact dark-navy Arena identity (`#0b1930` / `#38bdf8`) while elevating material realism (IBL reflections, anti-aliased floor grid, zoned pads), fixing the 4 Hz React re-render bottleneck, and improving terminal/summary contrast—without risking bloom wash-out or GPU stalls on mid-range laptops.

---

## 5. Specific 3D Improvements

1. **Procedural Studio IBL (`ArenaScene.tsx`)**: Add `<Environment resolution={128}>` with 2–3 `<Lightformer>` panels (cool overhead strip + warm side fill) so `RoverBot` and `Workstation` metals (`metalness: 0.65–0.75`) show crisp specular edges.
2. **Anti-Aliased Fading Floor Grid (`CommandDeck.tsx`)**: Replace `<gridHelper>` with `@react-three/drei`'s `<Grid infiniteGrid={false} args={[11.4, 11.4]} cellSize={0.5} sectionSize={2.0} fadeDistance={16} />` for alias-free lines that blend smoothly into the fog.
3. **Station Floor Pads (`StageSlots.tsx`)**: Add thin recessed `ringGeometry` / beveled pad decals under `PC-1`, `PC-2`, `PC-3`, and `Master` matching each station's accent color (`opacity: 0.18` idle, `0.55` active).
4. **Shared Geometries & Materials**: Hoist static `BoxGeometry`, `CylinderGeometry`, and `MeshStandardMaterial` instances to module scope in `Workstation.tsx` and `RoverBot.tsx` to cut GPU buffer allocations by ~4×.
5. **Contrast & Readability (`index.css`)**: Lift `#64748b` -> `#94a3b8` and `#475569` -> `#64748b` in `.terminal-empty`, `.summary-run-id`, `.term-round`, and `.line-no`.

---

## 6. Motion Design Proposal

All motion strictly reflects real state—never fabricated agent negotiation:

| Animation | Classification | Trigger / Source | Behavior |
|---|---|---|---|
| **Smooth Rover Dock/Roam** | *Backend-event-driven* (dock) / *Cosmetic* (idle roam) | `roverStates[id]` from `useArenaStore` | Keep `lerp` velocity + heading, but replace per-frame `new THREE.Vector3()` with pre-allocated module scratch vectors. |
| **Subtle Idle Breathing** | *Cosmetic* | `state === 'idle'` | Gentle `±0.015` chest core `emissiveIntensity` sine wave (`1.2 Hz`) and slow `±0.08 rad` head scan. |
| **Workstation Execution Pulse** | *Backend-event-driven* | `model.call.requested`, `candidate.compiled`, `differential_test.completed` | Smoothly ramp monitor `emissiveIntensity` (`0.25 -> 1.4`) using `THREE.MathUtils.damp` instead of instant step jumps. |
| **Projected Event Capsules** | *Backend-event-driven* (`BACKEND_EVENT_PROJECTION`) | `applyEventTransition` (`AclCapsule.tsx`) | Keep Bezier arc from sender to receiver; add a subtle scale-in/scale-out envelope (`sin(π * t)`) so capsules appear and land smoothly. |
| **Charging Pad Pulse** | *Cosmetic (visual simulation)* | `chargingAgentId !== null && isArenaIdle` | Smoothly damp `ChargingStation` bar `emissiveIntensity` and pad ring opacity (`0.22 -> 0.65`). |
| **Camera Focus Assist** | *User-interaction-driven* | Clicking a rover/station or `SidePanel` card | Optional one-shot `OrbitControls` target `damp3` toward the selected station (cancels immediately on user pointer drag so camera never fights the user). |

---

## 7. Performance & Smoothness Audit

1. **Eliminate 4 Hz Full-Tree Re-renders (`App.tsx:554`, `useArenaStore.ts:517-549`)**:
   - In `TICK_BATTERY`, return `state` unchanged (referential equality) if `isArenaIdle` is true and `chargingId === null` and all batteries are `>= 98`, or if `!isArenaIdle && !state.chargingAgentId`.
   - Wrap `ArenaScene`, `CommandDeck`, `StageSlots`, `Workstation`, `ChargingStation`, and `RoverBot` in `React.memo`.
2. **Eliminate Per-Frame `Vector3` Allocations (`RoverBot.tsx:108,124,127,302`, `TargetDocument.tsx:54`)**:
   - Use module-level or `useRef` scratch `THREE.Vector3` instances (`_targetVec`, `_desiredVel`, `_steerVec`) inside `useFrame`.
3. **Memoize `StageSlots` Props (`StageSlots.tsx:132,185,191`)**:
   - Use `useMemo` for `findPos` lookup map and `TargetDocument` `[x,y,z]` positions so child components don't see new array references on unrelated renders.
4. **Shadow & Draw Call Tuning (`ArenaScene.tsx:96-97`)**:
   - `1024×1024` shadow map is crisp enough for a `12 × 10` deck (`shadow-camera` bounds `[-7, 7]`), cutting shadow fill-rate by 4× vs `2048×2048` on integrated GPUs.
   - Disable `castShadow` on small sub-parts (antennas, pauldrons, bezels) and keep `castShadow` on main bodies/tabletops.
5. **`<Html>` Portal Count**:
   - Keep `PC-1/2/3`, `CHARGER`, and rover floor labels, or render static station labels only when zoomed out / hovered to cut DOM transform updates per frame.

---

## 8. Implementation Complexity & Prioritized Roadmap

| Priority | Improvement | Complexity | Risk | Performance Effect |
|---|---|---|---|---|
| **P0** | Fix `TICK_BATTERY` no-op state return + `React.memo` on 3D components | Low (1–2h) | Very Low | **Major win** (eliminates 4 Hz scene re-renders) |
| **P0** | Replace per-frame `new THREE.Vector3()` with scratch refs in `RoverBot` & `TargetDocument` | Low (1h) | Very Low | **Win** (zero GC churn in `useFrame`) |
| **P0** | Raise low-contrast `#64748b`/`#475569` text tokens in `index.css` | Trivial (15m) | Zero | Neutral |
| **P1** | Add `<Environment>` + `<Lightformer>` studio IBL & `THREE.MathUtils.damp` transitions | Low (2h) | Low | Minor (-0.3 ms/frame) |
| **P1** | Replace `<gridHelper>` with anti-aliased `<Grid>` + station floor pads | Low (2h) | Low | Neutral / cleaner edges |
| **P1** | Memoize shared geometries/materials in `Workstation` & `RoverBot` | Medium (3h) | Low | **Win** (fewer GPU allocations) |
| **P2** | Optional user-drag-safe Camera Focus on selected participant | Medium (3h) | Medium | Neutral |
| **P2** | Optional toggleable subtle `<Bloom>` (`luminanceThreshold={0.9}`) | Low (1–2h) | Medium | **Cost** (-1–2 ms/frame on iGPU) |

---

## 9. Before / After Concept Descriptions

- **Before**: Clean dark-navy 3D deck (`#0d1f3c`) with flat-lit dark-slate rovers/desks, aliased `gridHelper` lines, 4 Hz full-tree React re-renders from `TICK_BATTERY`, per-frame `Vector3` allocations, and dim `#64748b` terminal timestamps.
- **After (Direction A — Professional Robotics Lab)**: Same exact `Master` / `PC-1/2/3` / `CHARGER` layout, rovers, and HUD panels, now with crisp studio IBL rim highlights on rover & desk metals, a smooth anti-aliased fading floor grid with recessed station pads, butter-smooth damped state transitions at locked 60 FPS with zero idle re-render churn, and high-contrast monospace telemetry.

---

## 10. Visual References

- **Industrial Digital Twin & Robotics Lab Control Rooms**: Dark-slate `#0a1526` void, frosted translucent HUD panels (`1px` subtle borders), cyan/amber/emerald status coding, and click-to-inspect workstation framing.
- **React Three Fiber Studio Lighting & Selective Glow**: Procedural `<Environment>` `<Lightformer>` softboxes for crisp PBR metallic edges without heavy HDR textures; `toneMapped={false}` on emissive indicators so status accents pop cleanly without washing out geometry.
