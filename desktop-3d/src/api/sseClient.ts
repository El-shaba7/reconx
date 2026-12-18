import type { ArenaEvent } from '../types/arena';
import { DEFAULT_API_BASE } from './arenaClient';

export interface SseStreamCallbacks {
  onOpen?: () => void;
  onEvent: (event: ArenaEvent) => void;
  onStreamEnd: (endPayload: Record<string, unknown>) => void;
  onError?: (message: string) => void;
}

export interface SseConnectionHandle {
  close: () => void;
}

export function connectRunStream(
  runId: string,
  getAfterSeq: () => number,
  callbacks: SseStreamCallbacks,
  baseUrl: string = DEFAULT_API_BASE
): SseConnectionHandle {
  let closed = false;
  let es: EventSource | null = null;
  let reconnectTimer: number | null = null;
  let retryAttempt = 0;
  let highestSeenSeq = Math.max(0, getAfterSeq());

  const cleanBase = baseUrl.replace(/\/+$/, '');

  const openSource = () => {
    if (closed) return;
    const after = Math.max(highestSeenSeq, getAfterSeq());
    const url = `${cleanBase}/api/runs/${encodeURIComponent(runId)}/events?after=${after}&stream=1`;
    es = new EventSource(url);

    es.onopen = () => {
      retryAttempt = 0;
      callbacks.onOpen?.();
    };

    es.addEventListener('reconx-event', (msg: MessageEvent) => {
      if (closed) return;
      try {
        const parsed = JSON.parse(msg.data) as ArenaEvent;
        if (typeof parsed.seq !== 'number' || parsed.seq <= highestSeenSeq) {
          return;
        }
        highestSeenSeq = parsed.seq;
        callbacks.onEvent(parsed);
      } catch {
        // Ignore malformed frame
      }
    });

    es.addEventListener('stream.end', (msg: MessageEvent) => {
      closed = true;
      es?.close();
      es = null;
      let payload: Record<string, unknown> = {};
      try {
        payload = JSON.parse(msg.data) as Record<string, unknown>;
      } catch {
        // Ignore parse failure
      }
      callbacks.onStreamEnd(payload);
    });

    es.onerror = () => {
      if (closed) return;
      es?.close();
      es = null;
      retryAttempt += 1;
      callbacks.onError?.(`SSE connection interrupted (retrying #${retryAttempt})…`);
      const delay = Math.min(4000, 400 * Math.pow(1.6, Math.min(retryAttempt, 5)));
      reconnectTimer = window.setTimeout(openSource, delay);
    };
  };

  openSource();

  return {
    close: () => {
      closed = true;
      if (reconnectTimer !== null) {
        window.clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      es?.close();
      es = null;
    },
  };
}
