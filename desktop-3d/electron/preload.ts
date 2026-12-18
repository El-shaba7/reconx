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
  error?: string;
}

export interface OpenJournalResult {
  canceled: boolean;
  filePath?: string;
  journalText?: string;
  metaText?: string | null;
  error?: string;
}

export interface ReconxDesktopBridge {
  checkBackend: () => Promise<BackendHealthResult>;
  startBackend: () => Promise<BackendStartResult>;
  openJournalFile: () => Promise<OpenJournalResult>;
}

const bridge: ReconxDesktopBridge = {
  checkBackend: () => ipcRenderer.invoke('desktop:checkBackend'),
  startBackend: () => ipcRenderer.invoke('desktop:startBackend'),
  openJournalFile: () => ipcRenderer.invoke('desktop:openJournalFile'),
};

contextBridge.exposeInMainWorld('reconxDesktop', bridge);
