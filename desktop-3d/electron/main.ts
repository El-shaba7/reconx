import { app, BrowserWindow, dialog, ipcMain } from 'electron';
import { ChildProcess, spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';

const BACKEND_HOST = process.env.RECONX_BACKEND_HOST || '127.0.0.1';
const BACKEND_PORT = Number(process.env.RECONX_BACKEND_PORT || 8765);
const API_BASE = (process.env.RECONX_API_BASE || `http://${BACKEND_HOST}:${BACKEND_PORT}`).replace(/\/+$/, '');
const HEALTH_URL = `${API_BASE}/api/health`;

let mainWindow: BrowserWindow | null = null;
let backendProc: ChildProcess | null = null;

function resolveRepoRoot(): string | null {
  const candidates = [
    process.env.RECONX_REPO_ROOT,
    path.resolve(__dirname, '..', '..'),
    path.resolve(process.cwd(), '..'),
    process.cwd(),
  ].filter((p): p is string => Boolean(p));

  for (const candidate of candidates) {
    if (fs.existsSync(path.join(candidate, 'reconx_arena'))) {
      return candidate;
    }
  }
  return null;
}

function resolvePythonExecutable(repoRoot: string): string {
  if (process.env.RECONX_PYTHON) return process.env.RECONX_PYTHON;
  const venvPython =
    process.platform === 'win32'
      ? path.join(repoRoot, '.venv', 'Scripts', 'python.exe')
      : path.join(repoRoot, '.venv', 'bin', 'python');
  if (fs.existsSync(venvPython)) return venvPython;
  return process.platform === 'win32' ? 'python' : 'python3';
}

function checkBackendHealth(): Promise<{ ok: boolean; status?: number; payload?: unknown; error?: string }> {
  return new Promise((resolve) => {
    const req = http.get(HEALTH_URL, { timeout: 1500 }, (res) => {
      let body = '';
      res.on('data', (chunk) => {
        body += chunk;
      });
      res.on('end', () => {
        try {
          const parsed = JSON.parse(body);
          resolve({ ok: res.statusCode === 200 && Boolean(parsed?.ok), status: res.statusCode, payload: parsed });
        } catch {
          resolve({ ok: false, status: res.statusCode, error: 'Invalid health JSON' });
        }
      });
    });
    req.on('timeout', () => {
      req.destroy();
      resolve({ ok: false, error: 'Health check timed out' });
    });
    req.on('error', (err) => {
      resolve({ ok: false, error: err.message });
    });
  });
}

function stopBackendProcess(): void {
  if (!backendProc || backendProc.killed) {
    backendProc = null;
    return;
  }
  const pid = backendProc.pid;
  try {
    if (process.platform === 'win32' && pid) {
      spawn('taskkill', ['/pid', String(pid), '/T', '/F'], { stdio: 'ignore' });
    } else {
      backendProc.kill('SIGTERM');
    }
  } catch {
    // Best-effort cleanup
  } finally {
    backendProc = null;
  }
}

async function startBackendProcess(): Promise<{ ok: boolean; alreadyRunning?: boolean; pid?: number; error?: string }> {
  const existing = await checkBackendHealth();
  if (existing.ok) {
    return { ok: true, alreadyRunning: true };
  }
  if (backendProc && !backendProc.killed) {
    return { ok: true, alreadyRunning: true, pid: backendProc.pid };
  }

  const repoRoot = resolveRepoRoot();
  if (!repoRoot) {
    return {
      ok: false,
      error:
        'reconx_arena package not found in repository root; start reconx_arena externally or set RECONX_REPO_ROOT.',
    };
  }
  const pythonBin = resolvePythonExecutable(repoRoot);
  const sep = process.platform === 'win32' ? ';' : ':';
  const env: NodeJS.ProcessEnv = {
    ...process.env,
    PYTHONPATH: `src${sep}.`,
  };

  let spawnError: string | null = null;
  let exitedEarly = false;

  const child = spawn(
    pythonBin,
    [
      '-m',
      'reconx_arena',
      'serve',
      '--host',
      BACKEND_HOST,
      '--port',
      String(BACKEND_PORT),
      '--runs-root',
      'runs',
      '--registry-dir',
      'arena_runs',
      '--config',
      'config/smoke.json',
      '--max-workers',
      '2',
    ],
    {
      cwd: repoRoot,
      env,
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    }
  );

  backendProc = child;
  let stderrTail = '';
  child.stderr?.on('data', (d) => {
    stderrTail = (stderrTail + d.toString()).slice(-1500);
  });
  child.on('error', (err) => {
    spawnError = err.message;
  });
  child.on('exit', () => {
    exitedEarly = true;
    if (backendProc === child) {
      backendProc = null;
    }
  });

  // Poll health up to ~6 seconds
  for (let i = 0; i < 24; i++) {
    if (spawnError) {
      return { ok: false, error: spawnError };
    }
    if (exitedEarly) {
      return { ok: false, error: stderrTail.trim() || 'Backend process exited before becoming healthy' };
    }
    const health = await checkBackendHealth();
    if (health.ok) {
      return { ok: true, pid: child.pid };
    }
    await new Promise((r) => setTimeout(r, 250));
  }

  return { ok: false, error: 'Backend started but /api/health did not respond in time' };
}

function createWindow(): void {
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 900,
    minWidth: 1100,
    minHeight: 700,
    backgroundColor: '#0b1930',
    title: 'ReconX 3D Arena',
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
      preload: path.join(__dirname, 'preload.js'),
    },
  });

  const devUrl = process.env.VITE_DEV_SERVER_URL || 'http://127.0.0.1:5173';
  const isDev = !app.isPackaged && !fs.existsSync(path.join(__dirname, '..', 'dist', 'index.html'));

  if (isDev || process.argv.includes('--dev')) {
    mainWindow.loadURL(devUrl);
  } else {
    mainWindow.loadFile(path.join(__dirname, '..', 'dist', 'index.html'));
  }

  mainWindow.on('closed', () => {
    mainWindow = null;
  });
}

ipcMain.handle('desktop:checkBackend', async () => {
  return checkBackendHealth();
});

ipcMain.handle('desktop:startBackend', async () => {
  return startBackendProcess();
});

ipcMain.handle('desktop:openJournalFile', async () => {
  const result = await dialog.showOpenDialog({
    title: 'Open ReconX Event Journal (events.jsonl)',
    properties: ['openFile'],
    filters: [
      { name: 'JSONL Journals', extensions: ['jsonl'] },
      { name: 'All Files', extensions: ['*'] },
    ],
  });

  if (result.canceled || result.filePaths.length === 0) {
    return { canceled: true };
  }

  const filePath = result.filePaths[0];
  try {
    const journalText = fs.readFileSync(filePath, 'utf-8');
    const metaPath = path.join(path.dirname(filePath), 'events.meta.json');
    let metaText: string | null = null;
    if (fs.existsSync(metaPath)) {
      metaText = fs.readFileSync(metaPath, 'utf-8');
    }
    return {
      canceled: false,
      filePath,
      journalText,
      metaText,
    };
  } catch (err) {
    return {
      canceled: false,
      filePath,
      error: err instanceof Error ? err.message : String(err),
    };
  }
});

app.whenReady().then(() => {
  createWindow();
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      createWindow();
    }
  });
});

app.on('before-quit', () => {
  stopBackendProcess();
});

app.on('window-all-closed', () => {
  stopBackendProcess();
  if (process.platform !== 'darwin') {
    app.quit();
  }
});
