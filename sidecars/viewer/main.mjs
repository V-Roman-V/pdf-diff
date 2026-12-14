/**
 * Persistent PDF & LaTeX Diff Sidecar Backend for Google Antigravity.
 *
 * Serves binary JPEG pages with long-lived HTTP cache headers (`max-age=86400, immutable`)
 * and stores per-document zoom/scroll/tab state in memory + disk so switching away to
 * `main.pdf` in the Auxiliary Pane and switching back is instantaneous and never resets
 * zoom or scroll position.
 */
import { existsSync, mkdirSync, readFileSync, readdirSync, statSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { SidecarApp, Response } from 'sidecar_sdk';

const __dirname = dirname(fileURLToPath(import.meta.url));
const CONV_RE = /^[0-9a-f-]{8,64}$/i;
const DOC_RE = /^[0-9a-f]{8,24}$/i;
const IMG_RE = /^(?:old|new|redline)-\d{3}\.jpg$/;

function safeReaddir(dir) {
  try {
    return readdirSync(dir);
  } catch {
    return [];
  }
}

function findAppDataDirs() {
  const dataDir = process.env.ANTIGRAVITY_EXECUTABLE_DATA_DIR;
  if (dataDir) {
    for (let d = dataDir; d !== dirname(d); d = dirname(d)) {
      if (basename(d) !== 'sidecar_data') continue;
      const appData = dirname(d);
      return existsSync(join(appData, 'brain')) ? [appData] : [];
    }
  }
  const root = join(homedir(), '.gemini');
  return safeReaddir(root)
    .sort()
    .map((n) => join(root, n))
    .filter((p) => existsSync(join(p, 'brain')));
}

function getPersistentStateFile() {
  const dataDir = process.env.ANTIGRAVITY_EXECUTABLE_DATA_DIR;
  const base = dataDir || join(homedir(), '.gemini', 'antigravity', 'sidecar_data', 'pdf-diff', 'viewer', 'data');
  try {
    mkdirSync(base, { recursive: true });
  } catch {}
  return join(base, 'view_states.json');
}

const STATE_FILE = getPersistentStateFile();
const viewStates = new Map();
try {
  if (existsSync(STATE_FILE)) {
    const raw = JSON.parse(readFileSync(STATE_FILE, 'utf-8'));
    if (raw && typeof raw === 'object') {
      for (const [k, v] of Object.entries(raw)) viewStates.set(k, v);
    }
  }
} catch {}

let flushTimer = null;
function flushStatesToDisk() {
  try {
    const obj = Object.fromEntries([...viewStates.entries()].slice(-100));
    writeFileSync(STATE_FILE, JSON.stringify(obj), 'utf-8');
  } catch {}
}

function scheduleDiskFlush() {
  clearTimeout(flushTimer);
  flushTimer = setTimeout(flushStatesToDisk, 400);
}

process.on('SIGTERM', () => {
  flushStatesToDisk();
  process.exit(0);
});

function resolveConvPdfDiffDir(requestedConv) {
  const appDirs = findAppDataDirs();
  if (requestedConv && CONV_RE.test(requestedConv)) {
    for (const ad of appDirs) {
      const candidate = join(ad, 'brain', requestedConv, '.pdf_diff');
      if (existsSync(join(candidate, 'index.json'))) {
        return { conv: requestedConv, dir: candidate };
      }
    }
  }
  // Fallback: pick most recently updated conversation `.pdf_diff/index.json`
  let best = null;
  let bestMtime = -1;
  for (const ad of appDirs) {
    const brain = join(ad, 'brain');
    for (const c of safeReaddir(brain)) {
      if (!CONV_RE.test(c)) continue;
      const idxFile = join(brain, c, '.pdf_diff', 'index.json');
      try {
        const st = statSync(idxFile);
        if (st.mtimeMs > bestMtime) {
          bestMtime = st.mtimeMs;
          best = { conv: c, dir: join(brain, c, '.pdf_diff') };
        }
      } catch {}
    }
  }
  return best;
}

const app = new SidecarApp();

app.page('/', () => readFileSync(join(__dirname, 'index.html'), 'utf-8'));

app.api('/api/diff', (data) => {
  const reqConv = data.conversationId || app.config?.conversationId || '';
  const resolved = resolveConvPdfDiffDir(reqConv);
  if (!resolved) {
    return { found: false, conversationId: reqConv || null };
  }

  const { conv, dir } = resolved;
  let idxJson;
  try {
    idxJson = JSON.parse(readFileSync(join(dir, 'index.json'), 'utf-8'));
  } catch {
    return { found: false, conversationId: conv };
  }

  const docId = (data.docId && DOC_RE.test(data.docId)) ? data.docId : idxJson.latest_doc_id;
  if (!docId || !DOC_RE.test(docId)) {
    return { found: false, conversationId: conv };
  }

  const manifestPath = join(dir, docId, 'manifest.json');
  let manifest;
  try {
    manifest = JSON.parse(readFileSync(manifestPath, 'utf-8'));
  } catch {
    return { found: false, conversationId: conv };
  }

  const stateKey = `${conv}:${docId}`;
  const savedState = viewStates.get(stateKey) || null;
  const etag = `${conv}:${docId}:${manifest.updated_at || 0}:${(idxJson.docs || []).length}`;

  if (data.etag && data.etag === etag) {
    return { found: true, unchanged: true, conversationId: conv, docId, etag, docs: idxJson.docs || [] };
  }

  return {
    found: true,
    unchanged: false,
    conversationId: conv,
    docId,
    etag,
    docs: idxJson.docs || [],
    manifest,
    savedState
  };
}, 'GET');

app.api('/api/img', (data) => {
  const notFound = () => new Response('not found', { status: 404 });
  const conv = data.conv || '';
  const docId = data.doc || '';
  const file = data.file || '';
  if (!CONV_RE.test(conv) || !DOC_RE.test(docId) || !IMG_RE.test(file)) {
    return notFound();
  }
  for (const ad of findAppDataDirs()) {
    const imgPath = join(ad, 'brain', conv, '.pdf_diff', docId, file);
    if (existsSync(imgPath)) {
      try {
        return new Response(readFileSync(imgPath), {
          contentType: 'image/jpeg',
          headers: { 'Cache-Control': 'private, max-age=86400, immutable' }
        });
      } catch {
        return notFound();
      }
    }
  }
  return notFound();
}, 'GET');

app.api('/api/save-state', (data) => {
  const key = typeof data.key === 'string' ? data.key : '';
  const rawState = typeof data.s === 'string' ? data.s : '';
  if (!key || key.length > 120 || !rawState || rawState.length > 4096) {
    return { ok: false };
  }
  try {
    const parsed = JSON.parse(rawState);
    viewStates.set(key, parsed);
    scheduleDiskFlush();
    return { ok: true };
  } catch {
    return { ok: false };
  }
}, 'GET');

app.run();
