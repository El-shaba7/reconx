import assert from 'node:assert/strict';
import test from 'node:test';

import { ArenaApiError, ArenaClient } from '../src/api/arenaClient';
import { HttpReconXBackend, normalizeBackendMode, resolveApiBase } from '../src/api/backendAdapter';
import { connectRunStream } from '../src/api/sseClient';
import { mapEventToRichAcl } from '../src/state/aclMapper';
import { parseOfflineJournal, projectEventToAcl } from '../src/state/useArenaStore';
import type { ArenaEvent } from '../src/types/arena';

test('normalizeBackendMode enforces explicit mock or config mode', () => {
  assert.equal(normalizeBackendMode('mock'), 'mock');
  assert.equal(normalizeBackendMode('config'), 'config');
  assert.throws(() => normalizeBackendMode(''), /Invalid backend execution mode/);
  assert.throws(() => normalizeBackendMode(undefined), /Invalid backend execution mode/);
});

test('resolveApiBase defaults to http://127.0.0.1:8765', () => {
  assert.equal(resolveApiBase(), 'http://127.0.0.1:8765');
});

test('ArenaClient parses JSON responses and maps API errors cleanly', async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = (async (url: string | URL) => {
      if (String(url).endsWith('/api/health')) {
        return new Response(JSON.stringify({ ok: true, service: 'reconx-arena', version: 'v1' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(
        JSON.stringify({ error: { code: 'duplicate_run', message: 'Already running' } }),
        { status: 409, headers: { 'Content-Type': 'application/json' } }
      );
    }) as typeof fetch;

    const backend = new HttpReconXBackend('http://127.0.0.1:8765/');
    assert.equal(backend.baseUrl, 'http://127.0.0.1:8765');

    const health = await backend.health();
    assert.equal(health.ok, true);

    await assert.rejects(
      () => backend.createRun({ target: 'pktdec', backend_mode: 'config' }),
      (err: unknown) => {
        assert.ok(err instanceof ArenaApiError);
        assert.equal(err.status, 409);
        assert.equal(err.code, 'duplicate_run');
        assert.equal(err.message, 'Already running');
        return true;
      }
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('ArenaClient wraps network errors with code network_error', async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = (async () => {
      throw new TypeError('fetch failed');
    }) as typeof fetch;

    const client = new ArenaClient('http://127.0.0.1:8765');
    await assert.rejects(
      () => client.health(),
      (err: unknown) => {
        assert.ok(err instanceof ArenaApiError);
        assert.equal(err.status, 0);
        assert.equal(err.code, 'network_error');
        return true;
      }
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('connectRunStream deduplicates events by seq and handles stream.end', () => {
  const originalEventSource = (globalThis as Record<string, unknown>).EventSource;
  const listeners = new Map<string, Array<(ev: MessageEvent) => void>>();
  let closed = false;
  let lastUrl = '';

  class MockEventSource {
    onopen: (() => void) | null = null;
    onerror: (() => void) | null = null;
    constructor(url: string) {
      lastUrl = url;
      queueMicrotask(() => this.onopen?.());
    }
    addEventListener(type: string, cb: (ev: MessageEvent) => void) {
      const arr = listeners.get(type) ?? [];
      arr.push(cb);
      listeners.set(type, arr);
    }
    close() {
      closed = true;
    }
  }

  try {
    (globalThis as Record<string, unknown>).EventSource = MockEventSource;
    const received: ArenaEvent[] = [];
    let endPayload: Record<string, unknown> | null = null;

    const handle = connectRunStream(
      'arena-test-1',
      () => 0,
      {
        onEvent: (ev) => received.push(ev),
        onStreamEnd: (p) => {
          endPayload = p;
        },
      },
      'http://127.0.0.1:8765'
    );

    assert.equal(lastUrl, 'http://127.0.0.1:8765/api/runs/arena-test-1/events?after=0&stream=1');

    const emit = (type: string, data: unknown) => {
      for (const cb of listeners.get(type) ?? []) {
        cb({ data: JSON.stringify(data) } as MessageEvent);
      }
    };

    const ev1: ArenaEvent = {
      schema_version: 'reconx-event-v1',
      event_id: 'arena-test-1:000001',
      seq: 1,
      run_id: 'arena-test-1',
      timestamp: '2026-12-18T00:00:00.000Z',
      type: 'run.started',
      round: null,
      actor: 'orchestrator',
      correlation_id: 'arena-test-1',
      parent_event_id: null,
      payload: { target: 'pktdec' },
    };

    emit('reconx-event', ev1);
    emit('reconx-event', ev1); // duplicate seq=1 must be ignored
    emit('reconx-event', { ...ev1, seq: 2, event_id: 'arena-test-1:000002', type: 'run.finished' });
    emit('stream.end', { run_id: 'arena-test-1', status: 'completed', last_seq: 2 });

    assert.equal(received.length, 2);
    assert.equal(received[0].seq, 1);
    assert.equal(received[1].seq, 2);
    assert.deepEqual(endPayload, { run_id: 'arena-test-1', status: 'completed', last_seq: 2 });
    assert.equal(closed, true);

    handle.close();
  } finally {
    (globalThis as Record<string, unknown>).EventSource = originalEventSource;
  }
});

test('projectEventToAcl and mapEventToRichAcl preserve provenance and map events', () => {
  const ev: ArenaEvent = {
    schema_version: 'reconx-event-v1',
    event_id: 'arena-test-1:000003',
    seq: 3,
    run_id: 'arena-test-1',
    timestamp: '2026-12-18T00:00:01.000Z',
    type: 'model.call.requested',
    round: 1,
    actor: 'orchestrator',
    correlation_id: 'arena-test-1',
    parent_event_id: null,
    payload: { call_seq: 1, round: 1, prompt_chars: 120 },
  };
  const acl = projectEventToAcl(ev, []);
  assert.ok(acl);
  assert.equal(acl.schema_version, 'reconx-acl-v1');
  assert.equal(acl.performative, 'request');
  assert.equal(acl.provenance.event_id, 'arena-test-1:000003');

  const rich = mapEventToRichAcl(ev.type, ev.payload, ev.round);
  assert.equal(rich.performative, 'cfp');
});

test('parseOfflineJournal validates complete vs incomplete journals', () => {
  const ev1: ArenaEvent = {
    schema_version: 'reconx-event-v1',
    event_id: 'r1:000001',
    seq: 1,
    run_id: 'r1',
    timestamp: '2026-12-18T00:00:00.000Z',
    type: 'run.started',
    round: null,
    actor: 'orchestrator',
    correlation_id: 'r1',
    parent_event_id: null,
    payload: {},
  };
  const ev2: ArenaEvent = {
    ...ev1,
    event_id: 'r1:000002',
    seq: 2,
    type: 'run.finished',
  };

  const ok = parseOfflineJournal(
    `${JSON.stringify(ev1)}\n${JSON.stringify(ev2)}\n`,
    JSON.stringify({ status: 'complete' })
  );
  assert.equal(ok.complete, true);
  assert.equal(ok.events.length, 2);

  const incomplete = parseOfflineJournal(`${JSON.stringify(ev1)}\n`, null);
  assert.equal(incomplete.complete, false);
  assert.equal(incomplete.events.length, 1);
});

test('ArenaClient capabilities and participants parse backend discovery', async () => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith('/api/capabilities')) {
      return new Response(
        JSON.stringify({
          ok: true,
          version: 'reconx-arena-api-v1',
          backend: { config_name: 'smoke.json', kind: 'mock', model: 'mock-backend-v1', configured: false },
          toolchain: { gcc: true, pi: false },
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      );
    }
    if (url.endsWith('/api/participants')) {
      return new Response(
        JSON.stringify({
          participants: [
            { id: 'orchestrator', name: 'Orchestrator', kind: 'coordinator', llm: false, description: 'Master' },
            { id: 'implementer', name: 'Implementer', kind: 'model', llm: true, description: 'Coder' },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      );
    }
    return new Response('{}', { status: 404 });
  }) as typeof fetch;

  try {
    const client = new ArenaClient('http://127.0.0.1:8765');
    const caps = await client.capabilities();
    assert.equal(caps.backend.configured, false);
    assert.equal(caps.toolchain.gcc, true);
    const parts = await client.participants();
    assert.equal(parts.participants.length, 2);
    assert.equal(parts.participants[1].id, 'implementer');
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('mapEventToRichAcl maps failed and interrupted run.finished to failure', () => {
  const failed = mapEventToRichAcl('run.finished', { status: 'error', final_candidate_compiles: false }, 1);
  assert.equal(failed.performative, 'failure');
  const interrupted = mapEventToRichAcl('run.finished', { status: 'interrupted' }, 0);
  assert.equal(interrupted.performative, 'failure');
});
