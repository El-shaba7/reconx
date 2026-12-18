import { Pause, Play, RotateCcw, SkipBack, SkipForward } from 'lucide-react';

interface BottomDockProps {
  playing: boolean;
  index: number;
  total: number;
  speed: number;
  canControl: boolean;
  canPlay: boolean;
  playDisabledReason?: string;
  currentRound: number | null;
  onTogglePlay: () => void;
  onStepBack: () => void;
  onStepForward: () => void;
  onReset: () => void;
  onChangeSpeed: (speed: number) => void;
  onSeek: (index: number) => void;
}

export function BottomDock({
  playing,
  index,
  total,
  speed,
  canControl,
  canPlay,
  playDisabledReason,
  currentRound,
  onTogglePlay,
  onStepBack,
  onStepForward,
  onReset,
  onChangeSpeed,
  onSeek,
}: BottomDockProps) {
  return (
    <footer className="hud-bottom-dock">
      <div className="dock-buttons">
        <button
          type="button"
          className="btn icon"
          onClick={onReset}
          disabled={!canControl || index <= 0}
          title="Reset to event 0"
        >
          <RotateCcw size={14} />
        </button>
        <button
          type="button"
          className="btn icon"
          onClick={onStepBack}
          disabled={!canControl || index <= 0}
          title="Step back 1 event"
        >
          <SkipBack size={14} />
        </button>
        <button
          type="button"
          className="btn primary"
          onClick={onTogglePlay}
          disabled={!canControl || !canPlay}
          title={
            !canPlay && playDisabledReason
              ? playDisabledReason
              : playing
                ? 'Pause replay'
                : 'Play recorded events'
          }
        >
          {playing ? <Pause size={14} /> : <Play size={14} />}
          <span>{playing ? 'Pause' : 'Play'}</span>
        </button>
        <button
          type="button"
          className="btn icon"
          onClick={onStepForward}
          disabled={!canControl || index >= total}
          title="Step forward 1 event"
        >
          <SkipForward size={14} />
        </button>
      </div>

      <div className="dock-scrubber">
        <input
          type="range"
          min={0}
          max={Math.max(1, total)}
          value={Math.min(index, Math.max(1, total))}
          disabled={!canControl || total === 0}
          onChange={(e) => onSeek(Number(e.target.value))}
          aria-label="Event timeline scrubber"
        />
        <span className="dock-counter">
          {currentRound !== null ? `R${currentRound} · ` : ''}
          {index} / {total}
        </span>
      </div>

      <label className="select-wrap compact">
        <span className="select-label">Speed</span>
        <select
          value={speed}
          onChange={(e) => onChangeSpeed(Number(e.target.value))}
        >
          <option value={0.5}>0.5×</option>
          <option value={1}>1×</option>
          <option value={2}>2×</option>
          <option value={4}>4×</option>
        </select>
      </label>
    </footer>
  );
}
