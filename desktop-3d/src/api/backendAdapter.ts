import type {
  AclMessage,
  ArenaEvent,
  ArtifactsPayload,
  HealthResponse,
  JournalInfo,
  Participant,
  ReplayState,
  RunRecord,
  TargetInfo,
} from '../types/arena';
import { ArenaClient, DEFAULT_API_BASE } from './arenaClient';
import { connectRunStream, type SseConnectionHandle, type SseStreamCallbacks } from './sseClient';

export type BackendExecutionMode = 'mock' | 'config';

export interface CreateRunRequest {
  target: string;
  backend_mode: BackendExecutionMode;
  client_request_id?: string;
  config_path?: string;
}

export interface BackendCapabilities {
  ok: boolean;
  version: string;
  backend: { config_name: string | null; kind: string; model: string; configured: boolean; config_error?: string };
  toolchain: { gcc: boolean; pi: boolean };
}

export interface ReconXBackend {
  readonly baseUrl: string;
  health(): Promise<HealthResponse>;
  capabilities(): Promise<BackendCapabilities>;
  listTargets(): Promise<TargetInfo[]>;
  listParticipants(): Promise<Participant[]>;
  listRuns(params?: { target?: string; status?: string }): Promise<RunRecord[]>;
  getRun(runId: string): Promise<RunRecord>;
  createRun(request: CreateRunRequest): Promise<RunRecord>;
  getEvents(
    runId: string,
    after?: number
  ): Promise<{ run_id: string; after: number; events: ArenaEvent[]; last_seq: number }>;
  subscribeToRun(
    runId: string,
    getAfterSeq: () => number,
    callbacks: SseStreamCallbacks
  ): SseConnectionHandle;
  getAcl(
    runId: string,
    params?: {
      after?: number;
      participant?: string;
      performative?: string;
      round?: number;
      q?: string;
    }
  ): Promise<{
    run_id: string;
    after: number;
    participants: Participant[];
    messages: AclMessage[];
  }>;
  getJournal(runId: string): Promise<JournalInfo>;
  getArtifacts(runId: string): Promise<ArtifactsPayload>;
  getCandidateSource(
    runId: string,
    name: string
  ): Promise<{ name: string; sha256: string | null; source: string; chars: number }>;
  getReplay(
    runId: string,
    opts?: { index?: number; seq?: number; allowIncomplete?: boolean }
  ): Promise<ReplayState>;
  evaluateRun(runId: string): Promise<{ run_id: string; evaluation: Record<string, unknown> }>;
}

/**
 * Resolves the ReconX Arena backend base URL from build-time env, Electron
 * preload bridge, URL query parameter (?apiBase=), or the default localhost port.
 */
export function resolveApiBase(): string {
  const fromProcess =
    typeof process !== 'undefined' ? process.env?.VITE_RECONX_API_BASE?.trim() : undefined;
  if (fromProcess) {
    return fromProcess.replace(/\/+$/, '');
  }

  if (typeof window !== 'undefined') {
    const fromDesktop = window.reconxDesktop?.getApiBase?.()?.trim();
    if (fromDesktop) {
      return fromDesktop.replace(/\/+$/, '');
    }
    try {
      const qs = new URLSearchParams(window.location.search);
      const fromQuery = qs.get('apiBase')?.trim();
      if (fromQuery) {
        return fromQuery.replace(/\/+$/, '');
      }
    } catch {
      // Ignore malformed location search
    }
  }

  return DEFAULT_API_BASE;
}

/**
 * Ensures execution mode is explicit ('mock' | 'config') with no silent fallback.
 */
export function normalizeBackendMode(mode: string | undefined | null): BackendExecutionMode {
  if (mode === 'mock') return 'mock';
  if (mode === 'config') return 'config';
  throw new Error(`Invalid backend execution mode: ${String(mode)}`);
}

export class HttpReconXBackend implements ReconXBackend {
  private readonly client: ArenaClient;

  constructor(baseUrl: string = resolveApiBase()) {
    this.client = new ArenaClient(baseUrl);
  }

  get baseUrl(): string {
    return this.client.baseUrl;
  }

  health(): Promise<HealthResponse> {
    return this.client.health();
  }

  capabilities(): Promise<BackendCapabilities> {
    return this.client.capabilities();
  }

  async listTargets(): Promise<TargetInfo[]> {
    const res = await this.client.targets();
    return res.targets;
  }

  async listParticipants(): Promise<Participant[]> {
    const res = await this.client.participants();
    return res.participants;
  }

  async listRuns(params?: { target?: string; status?: string }): Promise<RunRecord[]> {
    const res = await this.client.runs(params);
    return res.runs;
  }

  getRun(runId: string): Promise<RunRecord> {
    return this.client.getRun(runId);
  }

  createRun(request: CreateRunRequest): Promise<RunRecord> {
    const mode = normalizeBackendMode(request.backend_mode);
    return this.client.createRun({
      target: request.target,
      backend_mode: mode,
      client_request_id: request.client_request_id,
      config_path: request.config_path,
    });
  }

  getEvents(
    runId: string,
    after: number = 0
  ): Promise<{ run_id: string; after: number; events: ArenaEvent[]; last_seq: number }> {
    return this.client.events(runId, after);
  }

  subscribeToRun(
    runId: string,
    getAfterSeq: () => number,
    callbacks: SseStreamCallbacks
  ): SseConnectionHandle {
    return connectRunStream(runId, getAfterSeq, callbacks, this.baseUrl);
  }

  getAcl(
    runId: string,
    params?: {
      after?: number;
      participant?: string;
      performative?: string;
      round?: number;
      q?: string;
    }
  ) {
    return this.client.acl(runId, params);
  }

  getJournal(runId: string): Promise<JournalInfo> {
    return this.client.journal(runId);
  }

  getArtifacts(runId: string): Promise<ArtifactsPayload> {
    return this.client.artifacts(runId);
  }

  getCandidateSource(runId: string, name: string) {
    return this.client.candidateSource(runId, name);
  }

  getReplay(runId: string, opts?: { index?: number; seq?: number; allowIncomplete?: boolean }) {
    return this.client.replay(runId, opts);
  }

  evaluateRun(runId: string) {
    return this.client.evaluate(runId);
  }
}

export const reconxBackend: ReconXBackend = new HttpReconXBackend();
