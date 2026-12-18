import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ArenaApiError } from './api/arenaClient';
import { reconxBackend } from './api/backendAdapter';
import type { SseConnectionHandle } from './api/sseClient';
import { ArenaScene } from './scene/ArenaScene';
import { enrichAclMessage } from './state/aclMapper';
import { useArenaStore } from './state/useArenaStore';
import {
  ARENA_4_ROSTER,
  mapToArenaParticipantId,
  type CommsFeedItem,
  type Participant,
  type RichAclPerformative,
  type RobotSpeechBubble,
  type RoverVisualState,
  type RunRecord,
  type TargetDocState,
  type TargetInfo,
  type VisualPreviewMode,
} from './types/arena';
import { BottomDock } from './ui/BottomDock';
import { LeftCommsPanel } from './ui/LeftCommsPanel';
import { OutputModal } from './ui/OutputModal';
import { RunSummaryCard } from './ui/RunSummaryCard';
import { SidePanel } from './ui/SidePanel';
import { TopBar } from './ui/TopBar';

function makeInitialRoverStates(list: Participant[]): Record<string, RoverVisualState> {
  const out: Record<string, RoverVisualState> = {};
  for (const p of list) out[p.id] = 'idle';
  return out;
}

export function App() {
  const [connected, setConnected] = useState(false);
  const [startingBackend, setStartingBackend] = useState(false);
  const [launching, setLaunching] = useState(false);
  const [evaluating, setEvaluating] = useState(false);
  const [bannerError, setBannerError] = useState<string | null>(null);

  const [targets, setTargets] = useState<TargetInfo[]>([]);
  const [selectedTarget, setSelectedTarget] = useState<string>('');
  const [backendMode, setBackendMode] = useState<'mock' | 'config'>('mock');
  const [configErrorHint, setConfigErrorHint] = useState(false);
  const [participants, setParticipants] = useState<Participant[]>(ARENA_4_ROSTER);
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [selectedParticipantId, setSelectedParticipantId] = useState<string | null>('orchestrator');

  // Replay playback state
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(1);

  const {
    state: live,
    selectRun,
    applyEvent,
    getHighestSeq,
    whenPacerDrained,
    loadOfflineJournal,
    seekReplay,
    setStreaming,
    setJournalComplete,
    setAclMessages,
    setArtifacts,
    removeCapsule,
    tickBattery,
  } = useArenaStore(speed);

  const sseRef = useRef<SseConnectionHandle | null>(null);

  // Phase 2 Visual Preview state (active ONLY when no run/offline journal is loaded)
  const [previewMode, setPreviewMode] = useState<VisualPreviewMode>('idle');
  const [previewRoverStates, setPreviewRoverStates] = useState<Record<string, RoverVisualState>>(
    () => makeInitialRoverStates(ARENA_4_ROSTER)
  );
  const [previewTargetDoc, setPreviewTargetDoc] = useState<TargetDocState | null>({
    fromParticipantId: 'orchestrator',
    toParticipantId: 'task_desk',
    status: 'queued',
    label: 'target_spec',
    flightKey: 1,
  });
  const [previewBubbles, setPreviewBubbles] = useState<Record<string, RobotSpeechBubble | null>>(
    {}
  );
  const [previewCommsFeed, setPreviewCommsFeed] = useState<CommsFeedItem[]>([]);
  const previewTimersRef = useRef<number[]>([]);

  // Run completion overlay & Output Modal state
  const [summaryDismissed, setSummaryDismissed] = useState(false);
  const [outputModalOpen, setOutputModalOpen] = useState(false);

  const clearPreviewTimers = useCallback(() => {
    for (const id of previewTimersRef.current) window.clearTimeout(id);
    previewTimersRef.current = [];
  }, []);

  useEffect(() => () => {
    clearPreviewTimers();
    sseRef.current?.close();
  }, [clearPreviewTimers]);

  const refreshBackendState = useCallback(async () => {
    try {
      const health = await reconxBackend.health();
      if (!health.ok) {
        setConnected(false);
        return;
      }
      setConnected(true);
      const [tList, rList, pList, caps] = await Promise.all([
        reconxBackend.listTargets(),
        reconxBackend.listRuns(),
        reconxBackend.listParticipants().catch(() => [] as Participant[]),
        reconxBackend.capabilities().catch(() => null),
      ]);
      if (pList.length > 0) {
        setParticipants(pList);
      }
      if (caps?.backend?.configured) {
        setBackendMode((prev) => prev);
      }
      setTargets(tList);
      if (tList.length > 0 && !selectedTarget) {
        setSelectedTarget(tList[0].id);
      }
      setRuns(rList);
    } catch {
      setConnected(false);
    }
  }, [selectedTarget]);

  useEffect(() => {
    void refreshBackendState();
  }, [refreshBackendState]);

  const openRunStream = useCallback(
    (runId: string, initialStatus: RunRecord['status'] | null = null) => {
      clearPreviewTimers();
      setPlaying(false);
      setSummaryDismissed(false);
      setOutputModalOpen(false);
      sseRef.current?.close();
      sseRef.current = null;

      selectRun(runId, initialStatus);
      setStreaming(true, null);

      sseRef.current = reconxBackend.subscribeToRun(
        runId,
        () => getHighestSeq(),
        {
          onOpen: () => {
            setStreaming(true, null);
          },
          onEvent: (ev) => {
            applyEvent(ev);
          },
          onStreamEnd: (endPayload) => {
            sseRef.current = null;
            whenPacerDrained(() => {
              const endStatus = typeof endPayload?.status === 'string' ? endPayload.status : null;
              const endErr = typeof endPayload?.error === 'string' ? endPayload.error : null;
              setStreaming(false, endStatus === 'failed' || endStatus === 'interrupted' ? endErr : null);
              void refreshBackendState();
              void Promise.all([
                reconxBackend.getArtifacts(runId),
                reconxBackend.getAcl(runId),
                reconxBackend.getJournal(runId),
              ])
                .then(([arts, aclRes, journalInfo]) => {
                  setArtifacts(arts);
                  setAclMessages(aclRes.messages);
                  setJournalComplete(journalInfo.complete);
                })
                .catch(() => undefined);
            });
          },
          onError: (msg) => {
            setStreaming(true, msg);
          },
        }
      );
    },
    [
      applyEvent,
      clearPreviewTimers,
      getHighestSeq,
      whenPacerDrained,
      refreshBackendState,
      selectRun,
      setAclMessages,
      setArtifacts,
      setJournalComplete,
      setStreaming,
    ]
  );

  const handleSelectRun = useCallback(
    (runId: string) => {
      setPlaying(false);
      if (!runId) {
        sseRef.current?.close();
        sseRef.current = null;
        selectRun(null, null);
        return;
      }
      const rec = runs.find((r) => r.run_id === runId) ?? null;
      openRunStream(runId, rec?.status ?? null);
    },
    [openRunStream, runs, selectRun]
  );

  const handleLaunchRun = async () => {
    if (!selectedTarget || launching) return;
    setLaunching(true);
    setBannerError(null);
    setConfigErrorHint(false);
    const clientRequestId = `desktop-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    try {
      const record = await reconxBackend.createRun({
        target: selectedTarget,
        backend_mode: backendMode,
        client_request_id: clientRequestId,
      });
      await refreshBackendState();
      openRunStream(record.run_id, record.status);
    } catch (err) {
      if (err instanceof ArenaApiError && err.status === 409) {
        setBannerError(`Duplicate active run rejected (409): ${err.message}`);
      } else {
        setBannerError(err instanceof Error ? err.message : String(err));
        if (backendMode === 'config') {
          setConfigErrorHint(true);
        }
      }
    } finally {
      setLaunching(false);
    }
  };

  const handleEvaluate = async () => {
    if (!live.runId || evaluating) return;
    setEvaluating(true);
    setBannerError(null);
    try {
      await reconxBackend.evaluateRun(live.runId);
      const arts = await reconxBackend.getArtifacts(live.runId);
      setArtifacts(arts);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    } finally {
      setEvaluating(false);
    }
  };

  const handleStartBackend = async () => {
    if (!window.reconxDesktop) {
      setBannerError('Electron IPC bridge is unavailable in browser preview.');
      return;
    }
    setStartingBackend(true);
    setBannerError(null);
    try {
      const res = await window.reconxDesktop.startBackend();
      if (!res.ok) {
        setBannerError(res.error || 'Failed to start ReconX Arena backend.');
      } else {
        await refreshBackendState();
      }
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    } finally {
      setStartingBackend(false);
    }
  };

  const loadJournalPayload = useCallback(
    (filePath: string, journalText: string, metaText: string | null) => {
      clearPreviewTimers();
      sseRef.current?.close();
      sseRef.current = null;
      setPlaying(false);
      const res = loadOfflineJournal(filePath, journalText, metaText);
      if (!res.ok) {
        setBannerError(res.error);
      } else {
        setBannerError(null);
      }
    },
    [clearPreviewTimers, loadOfflineJournal]
  );

  const handleOpenJournalFile = async () => {
    if (!window.reconxDesktop) return;
    const res = await window.reconxDesktop.openJournalFile();
    if (res.canceled) return;
    if (res.error || !res.journalText || !res.filePath) {
      setBannerError(res.error || 'Could not read selected journal file.');
      return;
    }
    loadJournalPayload(res.filePath, res.journalText, res.metaText ?? null);
  };

  const handleBrowserJournalFiles = async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    const arr = Array.from(files);
    const journalFile = arr.find((f) => f.name.endsWith('.jsonl')) ?? arr[0];
    const metaFile = arr.find((f) => f.name === 'events.meta.json') ?? null;
    try {
      const journalText = await journalFile.text();
      const metaText = metaFile ? await metaFile.text() : null;
      loadJournalPayload(journalFile.name, journalText, metaText);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  // Replay playback timer
  const canControlReplay = !live.streaming && live.allEvents.length > 0;
  const canPlayReplay = canControlReplay && live.journalComplete;

  useEffect(() => {
    if (!playing) return;
    if (!canPlayReplay) {
      setPlaying(false);
      return;
    }
    if (live.replayIndex >= live.allEvents.length) {
      setPlaying(false);
      return;
    }
    const intervalMs = Math.max(150, Math.round(900 / speed));
    const timer = window.setTimeout(() => {
      seekReplay(live.replayIndex + 1, true);
    }, intervalMs);
    return () => window.clearTimeout(timer);
  }, [canPlayReplay, live.allEvents.length, live.replayIndex, playing, seekReplay, speed]);

  const handleTogglePlay = () => {
    if (!canPlayReplay) return;
    if (!playing && live.replayIndex >= live.allEvents.length) {
      seekReplay(0, false);
    }
    setPlaying((p) => !p);
  };

  const handleTriggerPreview = useCallback(
    (mode: VisualPreviewMode) => {
      if (live.runId || live.isOffline) return;
      clearPreviewTimers();
      setPreviewMode(mode);

      const emitComms = (
        sender: string,
        receiver: string,
        performative: RichAclPerformative,
        text: string,
        round: number | null = 0
      ) => {
        const id = `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
        const bubble: RobotSpeechBubble = {
          id,
          performative,
          text,
          createdAt: Date.now(),
        };
        setPreviewBubbles((prev) => ({ ...prev, [sender]: bubble }));
        setPreviewCommsFeed((prev) => [
          ...prev,
          {
            id,
            sender,
            receiver,
            performative,
            text,
            round,
            isPreview: true,
            timestamp: new Date().toISOString(),
          },
        ]);
        const fadeTimer = window.setTimeout(() => {
          setPreviewBubbles((prev) =>
            prev[sender]?.id === id ? { ...prev, [sender]: null } : prev
          );
        }, 2800);
        previewTimersRef.current.push(fadeTimer);
      };

      if (mode === 'idle') {
        setPreviewRoverStates(makeInitialRoverStates(participants));
        setPreviewBubbles({});
        setPreviewTargetDoc((prev) => ({
          fromParticipantId: prev?.toParticipantId ?? 'orchestrator',
          toParticipantId: 'task_desk',
          status: 'queued',
          label: 'target_spec',
          flightKey: (prev?.flightKey ?? 0) + 1,
        }));
        return;
      }

      if (mode === 'victory') {
        const next: Record<string, RoverVisualState> = {};
        for (const p of participants) next[p.id] = 'victory';
        setPreviewRoverStates(next);
        setPreviewTargetDoc((prev) => ({
          fromParticipantId: prev?.toParticipantId ?? 'implementer',
          toParticipantId: 'task_desk',
          status: 'verified',
          label: 'verified_candidate',
          flightKey: (prev?.flightKey ?? 0) + 1,
        }));
        emitComms('orchestrator', 'all', 'inform', 'Run finished: converged', 1);
        return;
      }

      if (mode === 'error') {
        const next = makeInitialRoverStates(participants);
        next.implementer = 'failed';
        next.compiler_tester = 'failed';
        setPreviewRoverStates(next);
        setPreviewTargetDoc((prev) => ({
          fromParticipantId: 'compiler_tester',
          toParticipantId: 'task_desk',
          status: 'error',
          label: 'counterexample',
          flightKey: (prev?.flightKey ?? 0) + 1,
        }));
        emitComms('compiler_tester', 'orchestrator', 'failure', 'Mismatch found on field[2]', 1);
        return;
      }

      setPreviewCommsFeed([]);
      const schedule = (ms: number, fn: () => void) => {
        const id = window.setTimeout(fn, ms);
        previewTimersRef.current.push(id);
      };

      setPreviewRoverStates({
        ...makeInitialRoverStates(participants),
        orchestrator: 'sending',
      });
      setPreviewTargetDoc((prev) => ({
        fromParticipantId: 'orchestrator',
        toParticipantId: 'task_desk',
        status: 'in_progress',
        label: 'target_spec',
        flightKey: (prev?.flightKey ?? 0) + 1,
      }));
      emitComms('orchestrator', 'all', 'request', 'Start task: pktdec', 0);

      schedule(1400, () => {
        setPreviewRoverStates({
          orchestrator: 'thinking',
          implementer: 'thinking',
          oracle: 'scanning',
          compiler_tester: 'working',
        });
      });

      schedule(2800, () => {
        setPreviewRoverStates({
          orchestrator: 'thinking',
          implementer: 'working',
          oracle: 'sending',
          compiler_tester: 'thinking',
        });
        emitComms('oracle', 'orchestrator', 'inform', 'Observations ready (20)', 0);
      });

      schedule(4500, () => {
        setPreviewRoverStates({
          orchestrator: 'thinking',
          implementer: 'sending',
          oracle: 'thinking',
          compiler_tester: 'working',
        });
        emitComms('implementer', 'orchestrator', 'propose', 'Propose candidate r0.c', 0);
      });

      schedule(6100, () => {
        setPreviewRoverStates({
          orchestrator: 'sending',
          implementer: 'working',
          oracle: 'scanning',
          compiler_tester: 'failed',
        });
        emitComms('compiler_tester', 'orchestrator', 'reject_proposal', 'Reject: mismatch #1', 1);
      });

      schedule(7900, () => {
        setPreviewRoverStates({
          orchestrator: 'thinking',
          implementer: 'sending',
          oracle: 'thinking',
          compiler_tester: 'working',
        });
        emitComms('compiler_tester', 'orchestrator', 'accept_proposal', 'All tests passed', 1);
      });

      schedule(9600, () => {
        const victoryStates: Record<string, RoverVisualState> = {};
        for (const p of participants) victoryStates[p.id] = 'victory';
        setPreviewRoverStates(victoryStates);
        setPreviewTargetDoc((prev) => ({
          fromParticipantId: 'compiler_tester',
          toParticipantId: 'task_desk',
          status: 'verified',
          label: 'verified_candidate',
          flightKey: (prev?.flightKey ?? 0) + 1,
        }));
        emitComms('orchestrator', 'all', 'accept_proposal', 'Accepted & done!', 1);
      });
    },
    [clearPreviewTimers, live.isOffline, live.runId, participants]
  );

  const hasRunOrOffline = Boolean(live.runId || live.isOffline);
  const activeRoverStates = hasRunOrOffline ? live.roverStates : previewRoverStates;
  const activeSpeechBubbles = hasRunOrOffline ? live.speechBubbles : previewBubbles;
  const activeTargetDoc = hasRunOrOffline ? live.targetDoc : previewTargetDoc;
  const activeCapsules = hasRunOrOffline ? live.capsules : [];

  const activeCommsFeed: CommsFeedItem[] = useMemo(() => {
    if (!hasRunOrOffline) return previewCommsFeed;
    return live.aclMessages.map((m) => {
      const rich = enrichAclMessage(m);
      return {
        id: m.message_id,
        sender: mapToArenaParticipantId(m.sender),
        receiver: m.receiver === 'all' ? 'all' : mapToArenaParticipantId(m.receiver),
        performative: rich.performative,
        rawPerformative: m.performative,
        text: rich.summary,
        round: m.round,
        isPreview: false,
        classification: 'BACKEND_EVENT_PROJECTION' as const,
        timestamp: m.timestamp,
      };
    });
  }, [hasRunOrOffline, live.aclMessages, previewCommsFeed]);

  const offlineInfo = live.isOffline && live.offlineFilePath
    ? {
        filePath: live.offlineFilePath,
        eventCount: live.allEvents.length,
        complete: live.journalComplete,
      }
    : null;

  const selectedRunRecord = useMemo(
    () => runs.find((r) => r.run_id === live.runId) ?? null,
    [live.runId, runs]
  );

  const isArenaIdle =
    !live.streaming &&
    !playing &&
    Object.values(activeRoverStates).every((s) => s === 'idle');

  useEffect(() => {
    const timer = window.setInterval(() => {
      tickBattery(isArenaIdle);
    }, 250);
    return () => window.clearInterval(timer);
  }, [isArenaIdle, tickBattery]);

  const showSummaryCard =
    Boolean(live.runId) &&
    !live.isOffline &&
    !live.streaming &&
    (live.runStatus === 'completed' || live.runStatus === 'failed') &&
    !summaryDismissed;

  return (
    <div className="app-shell">
      <TopBar
        connected={connected}
        startingBackend={startingBackend}
        launching={launching}
        targets={targets}
        selectedTarget={selectedTarget}
        onSelectTarget={setSelectedTarget}
        backendMode={backendMode}
        onChangeBackendMode={setBackendMode}
        runs={runs}
        selectedRunId={live.runId}
        onSelectRun={handleSelectRun}
        onLaunchRun={() => void handleLaunchRun()}
        onStartBackend={() => void handleStartBackend()}
        onRefresh={() => void refreshBackendState()}
        onOpenJournalFile={() => void handleOpenJournalFile()}
        onBrowserJournalFiles={(files) => void handleBrowserJournalFiles(files)}
        offlineJournalPath={live.offlineFilePath}
        streaming={live.streaming}
      />

      <main className="workspace-stage">
        <ArenaScene
          participants={participants}
          roverStates={activeRoverStates}
          batteries={live.batteries}
          chargingAgentId={live.chargingAgentId}
          speechBubbles={activeSpeechBubbles}
          capsules={activeCapsules}
          onCapsuleComplete={removeCapsule}
          hideLabels={outputModalOpen}
          selectedParticipantId={selectedParticipantId}
          onSelectParticipant={setSelectedParticipantId}
          targetDoc={activeTargetDoc}
        />

        <LeftCommsPanel messages={activeCommsFeed} />

        {showSummaryCard && live.runId && (
          <RunSummaryCard
            runId={live.runId}
            runRecord={selectedRunRecord}
            artifacts={live.artifacts}
            counters={live.counters}
            evaluating={evaluating}
            onEvaluate={() => void handleEvaluate()}
            onViewCode={() => setOutputModalOpen(true)}
            onClose={() => setSummaryDismissed(true)}
          />
        )}

        {(bannerError || live.streamError) && (
          <div className="hud-banner error" role="alert">
            <div className="banner-body">
              <span>{bannerError || live.streamError}</span>
              {configErrorHint && (
                <div className="banner-hint">
                  PowerShell before starting <code>reconx_arena</code>:{' '}
                  <code>$env:GEMINI_API_KEY="YOUR_KEY"</code> (or switch Mode to{' '}
                  <strong>Mock (safe)</strong>).
                </div>
              )}
            </div>
            <button
              type="button"
              onClick={() => {
                setBannerError(null);
                setConfigErrorHint(false);
              }}
            >
              Dismiss
            </button>
          </div>
        )}

        <SidePanel
          participants={participants}
          roverStates={activeRoverStates}
          batteries={live.batteries}
          chargingAgentId={live.chargingAgentId}
          selectedParticipantId={selectedParticipantId}
          onSelectParticipant={setSelectedParticipantId}
          runs={runs}
          selectedRunId={live.runId}
          aclMessages={live.aclMessages}
          counters={live.counters}
          artifacts={live.artifacts}
          evaluating={evaluating}
          onEvaluate={() => void handleEvaluate()}
          onOpenSummaryModal={() => {
            setSummaryDismissed(false);
            setOutputModalOpen(true);
          }}
          offlineJournalInfo={offlineInfo}
          previewMode={previewMode}
          onTriggerPreview={handleTriggerPreview}
        />
      </main>

      <BottomDock
        playing={playing}
        index={live.replayIndex}
        total={live.allEvents.length}
        speed={speed}
        canControl={canControlReplay}
        canPlay={canPlayReplay}
        playDisabledReason={
          !live.journalComplete
            ? 'Journal is incomplete (missing terminal run.finished or complete meta); step & seek remain available'
            : undefined
        }
        currentRound={live.currentRound}
        onTogglePlay={handleTogglePlay}
        onStepBack={() => {
          setPlaying(false);
          seekReplay(live.replayIndex - 1, false);
        }}
        onStepForward={() => {
          setPlaying(false);
          seekReplay(live.replayIndex + 1, true);
        }}
        onReset={() => {
          setPlaying(false);
          seekReplay(0, false);
        }}
        onChangeSpeed={setSpeed}
        onSeek={(idx) => {
          setPlaying(false);
          seekReplay(idx, false);
        }}
      />

      {live.runId && (
        <OutputModal
          open={outputModalOpen}
          runId={live.runId}
          runRecord={selectedRunRecord}
          artifacts={live.artifacts}
          counters={live.counters}
          onClose={() => setOutputModalOpen(false)}
        />
      )}
    </div>
  );
}

export default App;
