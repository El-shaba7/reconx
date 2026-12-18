import { app, BrowserWindow, dialog, ipcMain } from 'electron';
import { ChildProcess, spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import path from 'node:path';

const BACKEND_HOST = process.env.RECONX_BACKEND_HOST || '127.0.0.1';
const DEFAULT_PORT = Number(process.env.RECONX_BACKEND_PORT || 8765);
const EXPLICIT_API_BASE = process.env.RECONX_API_BASE
  ? process.env.RECONX_API_BASE.replace(/\/+$/, '')
  : null;

let activeApiBase = EXPLICIT_API_BASE || `http://${BACKEND_HOST}:${DEFAULT_PORT}`;
let mainWindow: BrowserWindow | null = null;
let backendProc: ChildProcess | null = null;

export function sanitizeLogText(text: string): string {
  return text
    .replace(/(api[_-]?key|token|secret|password)\s*[=:]\s*\S+/gi, '$1=<redacted>')
    .replace(/bearer\s+\S+/gi, 'Bearer <redacted>')
    .replace(/https?:\/\/[^\s/@]+:[^\s/@]+@/gi, 'https://<redacted>@');
}

function resolveRepoRoot(): string | null {
  const candidates = [
    process.env.RECONX_REPO_ROOT,
    app.isPackaged ? path.join(process.resourcesPath, 'backend') : null,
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
  const venvCandidates = [
    process.platform === 'win32'
      ? path.join(repoRoot, '.venv', 'Scripts', 'python.exe')
      : path.join(repoRoot, '.venv', 'bin', 'python'),
    process.platform === 'win32'
      ? path.join(app.getPath('userData'), 'venv', 'Scripts', 'python.exe')
      : path.join(app.getPath('userData'), 'venv', 'bin', 'python'),
  ];
  for (const candidate of venvCandidates) {
    if (fs.existsSync(candidate)) return candidate;
  }
  return process.platform === 'win32' ? 'python' : 'python3';
}

function getDataDirectories(): { runsRoot: string; registryDir: string; logsDir: string } {
  const baseDataDir = process.env.RECONX_DATA_DIR || app.getPath('userData');
  const runsRoot = process.env.RECONX_RUNS_ROOT || path.join(baseDataDir, 'runs');
  const registryDir = process.env.RECONX_REGISTRY_DIR || path.join(baseDataDir, 'arena_runs');
  const logsDir = path.join(baseDataDir, 'logs');
  fs.mkdirSync(runsRoot, { recursive: true });
  fs.mkdirSync(registryDir, { recursive: true });
  fs.mkdirSync(logsDir, { recursive: true });
  return { runsRoot, registryDir, logsDir };
}

function checkBackendHealth(baseUrl = activeApiBase): Promise<{ ok: boolean; status?: number; payload?: Record<string, unknown>; error?: string }> {
  const healthUrl = `${baseUrl.replace(/\/+$/, '')}/api/health`;
  return new Promise((resolve) => {
    const req = http.get(healthUrl, { timeout: 1500 }, (res) => {
      let body = '';
      res.on('data', (chunk) => {
        body += chunk;
      });
      res.on('end', () => {
        try {
          const parsed = JSON.parse(body) as Record<string, unknown>;
          resolve({
            ok: res.statusCode === 200 && Boolean(parsed?.ok) && parsed?.service === 'reconx-arena',
            status: res.statusCode,
            payload: parsed,
          });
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

function findAvailablePort(host: string, preferredPort: number): Promise<number> {
  return new Promise((resolve, reject) => {
    const probe = net.createServer();
    probe.unref();
    probe.on('error', () => {
      const fallback = net.createServer();
      fallback.unref();
      fallback.on('error', reject);
      fallback.listen(0, host, () => {
        const addr = fallback.address();
        const port = typeof addr === 'object' && addr ? addr.port : preferredPort;
        fallback.close(() => resolve(port));
      });
    });
    probe.listen(preferredPort, host, () => {
      probe.close(() => resolve(preferredPort));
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

async function startBackendProcess(): Promise<{ ok: boolean; alreadyRunning?: boolean; pid?: number; apiBase?: string; error?: string }> {
  const existing = await checkBackendHealth(activeApiBase);
  if (existing.ok) {
    return { ok: true, alreadyRunning: true, apiBase: activeApiBase };
  }
  if (backendProc && !backendProc.killed) {
    return { ok: true, alreadyRunning: true, pid: backendProc.pid, apiBase: activeApiBase };
  }
  if (EXPLICIT_API_BASE) {
    return {
      ok: false,
      apiBase: EXPLICIT_API_BASE,
      error: `External RECONX_API_BASE (${EXPLICIT_API_BASE}) is not reachable.`,
    };
  }

  const repoRoot = resolveRepoRoot();
  if (!repoRoot) {
    return {
      ok: false,
      error:
        'reconx_arena package not found; set RECONX_REPO_ROOT or run from a valid ReconX installation.',
    };
  }

  const port = await findAvailablePort(BACKEND_HOST, DEFAULT_PORT);
  activeApiBase = `http://${BACKEND_HOST}:${port}`;
  const pythonBin = resolvePythonExecutable(repoRoot);
  const { runsRoot, registryDir, logsDir } = getDataDirectories();
  const configPath = process.env.RECONX_CONFIG || path.join(repoRoot, 'config', 'smoke.json');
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
      String(port),
      '--runs-root',
      runsRoot,
      '--registry-dir',
      registryDir,
      '--config',
      configPath,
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
  const logStream = fs.createWriteStream(path.join(logsDir, 'backend.log'), { flags: 'a' });
  let stderrTail = '';
  child.stdout?.on('data', (d) => {
    logStream.write(sanitizeLogText(d.toString()));
  });
  child.stderr?.on('data', (d) => {
    const clean = sanitizeLogText(d.toString());
    logStream.write(clean);
    stderrTail = (stderrTail + clean).slice(-1500);
  });
  child.on('error', (err) => {
    spawnError = err.message;
  });
  child.on('exit', () => {
    exitedEarly = true;
    logStream.end();
    if (backendProc === child) {
      backendProc = null;
    }
  });

  // Poll health up to ~8 seconds
  for (let i = 0; i < 32; i++) {
    if (spawnError) {
      return { ok: false, error: `Failed to launch Python (${pythonBin}): ${spawnError}` };
    }
    if (exitedEarly) {
      return { ok: false, error: stderrTail.trim() || 'Backend process exited before becoming healthy' };
    }
    const health = await checkBackendHealth(activeApiBase);
    if (health.ok) {
      return { ok: true, pid: child.pid, apiBase: activeApiBase };
    }
    await new Promise((r) => setTimeout(r, 250));
  }

  return { ok: false, error: `Backend started on ${activeApiBase} but /api/health did not respond in time` };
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
      sandbox: true,
      preload: path.join(__dirname, 'preload.js'),
    },
  });

  // Security: block external navigation and popup windows
  mainWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  mainWindow.webContents.on('will-navigate', (event, targetUrl) => {
    const allowedPrefix = process.env.VITE_DEV_SERVER_URL || 'http://127.0.0.1:5173';
    if (!targetUrl.startsWith(allowedPrefix) && !targetUrl.startsWith('file://')) {
      event.preventDefault();
    }
  });

  const devUrl = process.env.VITE_DEV_SERVER_URL || 'http://127.0.0.1:5173';
  const isDev = !app.isPackaged && !fs.existsSync(path.join(__dirname, '..', 'dist', 'index.html'));

  if (isDev || process.argv.includes('--dev')) {
    const urlObj = new URL(devUrl);
    if (!urlObj.searchParams.has('apiBase')) {
      urlObj.searchParams.set('apiBase', activeApiBase);
    }
    mainWindow.loadURL(urlObj.toString());
  } else {
    mainWindow.loadFile(path.join(__dirname, '..', 'dist', 'index.html'), {
      query: { apiBase: activeApiBase },
    });
  }

  mainWindow.on('closed', () => {
    mainWindow = null;
  });
}

ipcMain.handle('desktop:getApiBase', () => activeApiBase);

ipcMain.handle('desktop:checkBackend', async () => {
  return checkBackendHealth(activeApiBase);
});

ipcMain.handle('desktop:startBackend', async () => {
  return startBackendProcess();
});

ipcMain.handle('desktop:getPaths', () => {
  return {
    userData: app.getPath('userData'),
    ...getDataDirectories(),
    repoRoot: resolveRepoRoot(),
  };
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
    const stat = fs.statSync(filePath);
    if (!stat.isFile() || stat.size > 32 * 1024 * 1024) {
      return { canceled: false, filePath, error: 'Selected file is invalid or exceeds 32 MiB limit.' };
    }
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

app.whenReady().then(async () => {
  // Attempt to auto-start or attach to local backend on launch
  await startBackendProcess().catch(() => null);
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
