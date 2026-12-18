import { contextBridge, ipcRenderer } from 'electron';

export interface BackendHealthResult {
  ok: boolean;
  status?: number;
  payload?: unknown;
  error?: string;
}

export interface BackendStartResult {
  ok: boolean;
  alreadyRunning?: boolean;
  pid?: number;
  apiBase?: string;
  error?: string;
}

export interface OpenJournalResult {
  canceled: boolean;
  filePath?: string;
  journalText?: string;
  metaText?: string | null;
  error?: string;
}

export interface DesktopPathsResult {
  userData: string;
  runsRoot: string;
  registryDir: string;
  logsDir: string;
  repoRoot: string | null;
}

export interface ReconxDesktopBridge {
  getApiBase: () => string;
  getApiBaseAsync: () => Promise<string>;
  checkBackend: () => Promise<BackendHealthResult>;
  startBackend: () => Promise<BackendStartResult>;
  getPaths: () => Promise<DesktopPathsResult>;
  openJournalFile: () => Promise<OpenJournalResult>;
}

const apiBase = (
  process.env.RECONX_API_BASE ||
  `http://${process.env.RECONX_BACKEND_HOST || '127.0.0.1'}:${process.env.RECONX_BACKEND_PORT || '8765'}`
).replace(/\/+$/, '');

const bridge: ReconxDesktopBridge = {
  getApiBase: () => apiBase,
  getApiBaseAsync: () => ipcRenderer.invoke('desktop:getApiBase'),
  checkBackend: () => ipcRenderer.invoke('desktop:checkBackend'),
  startBackend: () => ipcRenderer.invoke('desktop:startBackend'),
  getPaths: () => ipcRenderer.invoke('desktop:getPaths'),
  openJournalFile: () => ipcRenderer.invoke('desktop:openJournalFile'),
};

contextBridge.exposeInMainWorld('reconxDesktop', bridge);
