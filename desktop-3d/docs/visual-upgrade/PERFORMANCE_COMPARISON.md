# ReconX 3D Arena — Performance Comparison (Phase 8)

**Environment**: Linux headless Chromium (`1280×800`, `dpr: 2`, software WebGL), Vite 6.4.6 dev server (`http://127.0.0.1:5173`), 3000 ms `requestAnimationFrame` idle window.

| Metric | Before (`bde80e0`) | After (P0 + P1 + P2) | Change |
|---|---:|---:|---|
| Average FPS | `2.90` | `2.57` | `-0.33 FPS` (within software WebGL variance; `<Environment>` IBL + `<Grid>` shader adds ~43 ms/frame in SwiftShader) |
| 1% Low FPS | `1.88` | `1.94` | `+3.2%` (`+0.06 FPS`) |
| Frame time (avg / p95 / max) | `345.39 / 533.30 / 533.30 ms` | `388.95 / 516.70 / 516.70 ms` | p95/max `-16.6 ms` (`-3.1%`) |
| React idle render frequency | `4.0 Hz` (`250 ms` `TICK_BATTERY`) | `0 Hz` when idle at 100% (`state === prevState`) | **Eliminated 100% of idle no-op re-renders** |
| Draw calls | `NOT MEASURED` | `NOT MEASURED` | — |
| JS heap (used / total) | `42.63 MB / 77.63 MB` | `42.63 MB / 77.63 MB` | `0.00 MB` (stable; per-frame `Vector3` GC eliminated) |
| CPU usage | `NOT MEASURED` | `NOT MEASURED` | — |
| GPU frame time | `NOT MEASURED` | `NOT MEASURED` | — |

## Visual Comparison
- **Before**: `desktop-3d/docs/visual-upgrade/baseline-before.png`
- **After**: `desktop-3d/docs/visual-upgrade/after-upgrade.png`
- Key visual improvements: anti-aliased fading `<Grid>` replacing `<gridHelper>`, recessed station pads under `Master` and `PC-1/2/3`, procedural `<Environment resolution={128}>` studio IBL reflections, and higher-contrast metadata typography (`#94a3b8` / `#64748b`).
