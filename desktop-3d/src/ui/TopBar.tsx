import { FolderOpen, Play, RefreshCw, Rocket, Server } from 'lucide-react';
import { useRef, type ChangeEvent } from 'react';
import type { RunRecord, TargetInfo } from '../types/arena';

interface TopBarProps {
  connected: boolean;
  startingBackend: boolean;
  launching: boolean;
  targets: TargetInfo[];
  selectedTarget: string;
  onSelectTarget: (target: string) => void;
  backendMode: 'mock' | 'config';
  onChangeBackendMode: (mode: 'mock' | 'config') => void;
  runs: RunRecord[];
  selectedRunId: string | null;
  onSelectRun: (runId: string) => void;
  onLaunchRun: () => void;
  onStartBackend: () => void;
  onRefresh: () => void;
  onOpenJournalFile: () => void;
  onBrowserJournalFiles: (files: FileList | null) => void;
  offlineJournalPath: string | null;
  streaming: boolean;
}

export function TopBar({
  connected,
  startingBackend,
  launching,
  targets,
  selectedTarget,
  onSelectTarget,
  backendMode,
  onChangeBackendMode,
  runs,
  selectedRunId,
  onSelectRun,
  onLaunchRun,
  onStartBackend,
  onRefresh,
  onOpenJournalFile,
  onBrowserJournalFiles,
  offlineJournalPath,
  streaming,
}: TopBarProps) {
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const handleOpenClick = () => {
    if (window.reconxDesktop) {
      onOpenJournalFile();
    } else {
      fileInputRef.current?.click();
    }
  };

  const handleFileChange = (e: ChangeEvent<HTMLInputElement>) => {
    onBrowserJournalFiles(e.target.files);
    e.target.value = '';
  };

  return (
    <header className="hud-topbar">
      <div className="brand-group">
        <div className="brand-mark">RX</div>
        <div className="brand-text">
          <div className="brand-title">ReconX 3D Arena</div>
          <div className="brand-subtitle">Baseline B · FIPA-ACL</div>
        </div>
      </div>

      <div className="topbar-controls">
        <div className={`status-pill ${connected ? 'online' : 'offline'}`}>
          <span className="status-dot" />
          <span>{connected ? (streaming ? 'SSE Live' : 'Connected') : 'Offline'}</span>
        </div>

        {!connected && (
          <button
            type="button"
            className="btn primary"
            onClick={onStartBackend}
            disabled={startingBackend}
            title="Start local reconx_arena backend"
          >
            <Server size={13} />
            <span>{startingBackend ? 'Starting…' : 'Start'}</span>
          </button>
        )}

        <label className="select-wrap" title="Target">
          <span className="select-label">Target</span>
          <select
            value={selectedTarget}
            onChange={(e) => onSelectTarget(e.target.value)}
            disabled={!connected || targets.length === 0}
          >
            {targets.length === 0 ? (
              <option value="">—</option>
            ) : (
              targets.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.label}
                </option>
              ))
            )}
          </select>
        </label>

        <label className="select-wrap" title="Backend execution mode">
          <span className="select-label">Mode</span>
          <select
            value={backendMode}
            onChange={(e) => onChangeBackendMode(e.target.value as 'mock' | 'config')}
            disabled={!connected}
          >
            <option value="config">Real LLM (config)</option>
            <option value="mock">Mock (safe)</option>
          </select>
        </label>

        <span className={`mode-indicator ${backendMode === 'config' ? 'llm' : 'mock'}`}>
          {backendMode === 'config' ? 'LIVE LLM' : 'MOCK'}
        </span>

        <button
          type="button"
          className="btn primary"
          onClick={onLaunchRun}
          disabled={!connected || !selectedTarget || launching}
          title="Launch Baseline B run on selected target"
        >
          <Rocket size={13} />
          <span>{launching ? 'Launching…' : 'Launch'}</span>
        </button>

        <label className="select-wrap" title="Recorded or active run">
          <span className="select-label">Run</span>
          <select
            value={selectedRunId ?? ''}
            onChange={(e) => onSelectRun(e.target.value)}
            disabled={!connected || runs.length === 0}
          >
            <option value="">{runs.length === 0 ? 'No runs' : 'Select…'}</option>
            {runs.map((r) => (
              <option key={r.run_id} value={r.run_id}>
                {r.run_id} ({r.status})
              </option>
            ))}
          </select>
        </label>

        <button
          type="button"
          className="btn secondary icon"
          onClick={onRefresh}
          title="Refresh backend state"
        >
          <RefreshCw size={13} />
        </button>

        <button
          type="button"
          className="btn secondary"
          onClick={handleOpenClick}
          title="Open local events.jsonl (or events.jsonl + events.meta.json) for offline replay"
        >
          <FolderOpen size={13} />
          <span>JSONL</span>
        </button>

        <input
          ref={fileInputRef}
          type="file"
          accept=".jsonl,.json"
          multiple
          style={{ display: 'none' }}
          onChange={handleFileChange}
        />

        {offlineJournalPath && (
          <span className="badge info" title={offlineJournalPath}>
            <Play size={10} /> Offline
          </span>
        )}
      </div>
    </header>
  );
}
