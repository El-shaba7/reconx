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

export const DEFAULT_API_BASE = 'http://127.0.0.1:8765';

export class ArenaApiError extends Error {
  status: number;
  code?: string;

  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = 'ArenaApiError';
    this.status = status;
    this.code = code;
  }
}

export class ArenaClient {
  readonly baseUrl: string;

  constructor(baseUrl: string = DEFAULT_API_BASE) {
    this.baseUrl = baseUrl.replace(/\/+$/, '');
  }

  private async request<T>(path: string, init?: RequestInit): Promise<T> {
    const controller = new AbortController();
    const timer =
      typeof globalThis.setTimeout === 'function'
        ? globalThis.setTimeout(() => controller.abort(), 15_000)
        : null;
    try {
      const res = await fetch(`${this.baseUrl}${path}`, {
        headers: {
          'Content-Type': 'application/json',
          ...(init?.headers ?? {}),
        },
        signal: init?.signal ?? controller.signal,
        ...init,
      });
      let data: unknown = null;
      try {
        data = await res.json();
      } catch {
        // Non-JSON response
      }
      if (!res.ok) {
        const errObj = (data as { error?: { code?: string; message?: string } } | null)?.error;
        throw new ArenaApiError(
          errObj?.message || `HTTP ${res.status}`,
          res.status,
          errObj?.code
        );
      }
      return data as T;
    } catch (err) {
      if (err instanceof ArenaApiError) throw err;
      if (err instanceof Error && err.name === 'AbortError') {
        throw new ArenaApiError('Request timed out contacting ReconX backend', 504, 'timeout');
      }
      throw new ArenaApiError(
        err instanceof Error ? err.message : 'Backend connection failed',
        0,
        'network_error'
      );
    } finally {
      if (timer !== null) globalThis.clearTimeout(timer);
    }
  }

  health(): Promise<HealthResponse> {
    return this.request<HealthResponse>('/api/health');
  }

  capabilities(): Promise<{
    ok: boolean;
    version: string;
    backend: { config_name: string | null; kind: string; model: string; configured: boolean; config_error?: string };
    toolchain: { gcc: boolean; pi: boolean };
  }> {
    return this.request('/api/capabilities');
  }

  targets(): Promise<{ targets: TargetInfo[] }> {
    return this.request<{ targets: TargetInfo[] }>('/api/targets');
  }

  participants(): Promise<{ participants: Participant[] }> {
    return this.request<{ participants: Participant[] }>('/api/participants');
  }

  runs(params?: { target?: string; status?: string }): Promise<{ runs: RunRecord[] }> {
    const q = new URLSearchParams();
    if (params?.target) q.set('target', params.target);
    if (params?.status) q.set('status', params.status);
    const qs = q.toString();
    return this.request<{ runs: RunRecord[] }>(`/api/runs${qs ? `?${qs}` : ''}`);
  }

  getRun(runId: string): Promise<RunRecord> {
    return this.request<RunRecord>(`/api/runs/${encodeURIComponent(runId)}`);
  }

  createRun(payload: {
    target: string;
    backend_mode?: 'mock' | 'config';
    client_request_id?: string;
    config_path?: string;
  }): Promise<RunRecord> {
    return this.request<RunRecord>('/api/runs', {
      method: 'POST',
      body: JSON.stringify({
        target: payload.target,
        backend_mode: payload.backend_mode ?? 'mock',
        client_request_id: payload.client_request_id,
        config_path: payload.config_path,
      }),
    });
  }

  events(
    runId: string,
    after: number = 0
  ): Promise<{ run_id: string; after: number; events: ArenaEvent[]; last_seq: number }> {
    return this.request(`/api/runs/${encodeURIComponent(runId)}/events?after=${after}`);
  }

  eventsStreamUrl(runId: string, after: number = 0): string {
    return `${this.baseUrl}/api/runs/${encodeURIComponent(runId)}/events?after=${after}&stream=1`;
  }

  acl(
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
  }> {
    const q = new URLSearchParams();
    if (params?.after !== undefined) q.set('after', String(params.after));
    if (params?.participant) q.set('participant', params.participant);
    if (params?.performative) q.set('performative', params.performative);
    if (params?.round !== undefined) q.set('round', String(params.round));
    if (params?.q) q.set('q', params.q);
    const qs = q.toString();
    return this.request(`/api/runs/${encodeURIComponent(runId)}/acl${qs ? `?${qs}` : ''}`);
  }

  journal(runId: string): Promise<JournalInfo> {
    return this.request<JournalInfo>(`/api/runs/${encodeURIComponent(runId)}/journal`);
  }

  artifacts(runId: string): Promise<ArtifactsPayload> {
    return this.request<ArtifactsPayload>(`/api/runs/${encodeURIComponent(runId)}/artifacts`);
  }

  candidateSource(
    runId: string,
    name: string
  ): Promise<{ name: string; sha256: string | null; source: string; chars: number }> {
    return this.request(
      `/api/runs/${encodeURIComponent(runId)}/candidates/${encodeURIComponent(name)}`
    );
  }

  replay(
    runId: string,
    opts?: { index?: number; seq?: number; allowIncomplete?: boolean }
  ): Promise<ReplayState> {
    const q = new URLSearchParams();
    if (opts?.seq !== undefined) q.set('seq', String(opts.seq));
    else if (opts?.index !== undefined) q.set('index', String(opts.index));
    if (opts?.allowIncomplete) q.set('allow_incomplete', '1');
    const qs = q.toString();
    return this.request<ReplayState>(
      `/api/runs/${encodeURIComponent(runId)}/replay${qs ? `?${qs}` : ''}`
    );
  }

  evaluate(runId: string): Promise<{ run_id: string; evaluation: Record<string, unknown> }> {
    return this.request(`/api/runs/${encodeURIComponent(runId)}/evaluate`, {
      method: 'POST',
    });
  }
}

export const arenaClient = new ArenaClient();
