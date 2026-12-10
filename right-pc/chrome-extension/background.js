const PAYLOAD_PREFIX = 'MAMMO_HELPER_V1:';
const OFFSCREEN_URL = 'offscreen.html';
const KEEPALIVE_ALARM = 'mammo-keepalive';
const MAMMO_BRIDGE_URL = 'http://127.0.0.1:18766';
const NATIVE_HOST_NAME = 'com.pohai.mammo_soon_bridge';
// Keep in sync with manifest.json content_scripts.matches. Only the hospital's own
// report page may receive workstation findings or reach the RIS bridge.
const MAMMO_URL_PATTERNS = [
  'http://xray1101.pohai.org.tw/report/mammo.html*',
  'https://xray1101.pohai.org.tw/report/mammo.html*',
  'file:///*/mammo.html*',
];
const MAMMO_ALLOWED_ORIGINS = [
  'http://xray1101.pohai.org.tw',
  'https://xray1101.pohai.org.tw',
];
const MAMMO_PAGE_PATH = '/report/mammo.html';

let creatingOffscreen = null;
let lastDispatchedKey = null;
let lastNativeLaunchTs = 0;
const connectedPorts = new Set();

function isMammoTabUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl) return false;
  let u;
  try {
    u = new URL(rawUrl);
  } catch (_err) {
    return false;
  }
  const path = u.pathname.toLowerCase();
  if (u.protocol === 'file:') {
    return path.endsWith('/mammo.html');
  }
  return MAMMO_ALLOWED_ORIGINS.includes(u.origin) && path === MAMMO_PAGE_PATH;
}

// Both the tab and the sending frame must be the hospital report page: content.js
// runs in all frames, so a matching frame embedded in a foreign page is refused too.
function isTrustedMammoSender(sender) {
  if (!sender || sender.id !== chrome.runtime.id || !sender.tab) return false;
  return isMammoTabUrl(sender.tab.url || '') && isMammoTabUrl(sender.url || '');
}

async function tryLaunchNativeHost() {
  const now = Date.now();
  if (now - lastNativeLaunchTs < 15000) return false;
  lastNativeLaunchTs = now;
  try {
    const resp = await chrome.runtime.sendNativeMessage(NATIVE_HOST_NAME, {
      action: 'ensure_running',
    });
    return Boolean(resp && resp.running);
  } catch (_err) {
    return false;
  }
}

async function fetchRisStateWithWake() {
  const callState = async () => {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 2500);
    try {
      const res = await fetch(`${MAMMO_BRIDGE_URL}/ris/state`, {
        method: 'GET',
        cache: 'no-store',
        signal: ctrl.signal,
      });
      return await res.json();
    } finally {
      clearTimeout(timer);
    }
  };

  try {
    return await callState();
  } catch (_err) {
    const launched = await tryLaunchNativeHost();
    if (launched) {
      try {
        return await callState();
      } catch (_err2) {
        // Fall through to offline error
      }
    }
    return {
      ok: false,
      bridgeRunning: false,
      error: 'HELPER_OFFLINE',
      message: '未連上本機 Mammo Soon RIS 橋接（請確認已安裝並啟動）',
    };
  }
}

function newOperationId() {
  if (self.crypto && typeof self.crypto.randomUUID === 'function') {
    return self.crypto.randomUUID();
  }
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

async function isBridgeReachable() {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 1500);
  try {
    const res = await fetch(`${MAMMO_BRIDGE_URL}/health`, { cache: 'no-store', signal: ctrl.signal });
    return res.ok;
  } catch (_err) {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

async function postRisInjectWithWake(payload) {
  // One id per user action: if a response is lost and we retry, the bridge returns the
  // first result instead of writing into RIS a second time.
  const opId = newOperationId();
  const body = JSON.stringify({
    text: String(payload.text || ''),
    patientId: String(payload.patientId || ''),
    mode: String(payload.mode || 'mammo_replace'),
    expectedAccession: String(payload.expectedAccession || ''),
    expectedExistingHash: String(payload.expectedExistingHash || ''),
    opId,
  });
  const callInject = async () => {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 25000);
    try {
      const res = await fetch(`${MAMMO_BRIDGE_URL}/ris/inject`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body,
        signal: ctrl.signal,
      });
      return await res.json();
    } finally {
      clearTimeout(timer);
    }
  };

  // Wake the bridge before writing, so a write is never sent "blind" and then resent
  if (!(await isBridgeReachable())) {
    await tryLaunchNativeHost();
    let up = false;
    for (let i = 0; i < 6 && !up; i += 1) {
      up = await isBridgeReachable();
      if (!up) await new Promise((r) => setTimeout(r, 500));
    }
    if (!up) {
      return {
        ok: false,
        error: 'HELPER_OFFLINE',
        message: '未連上本機 Mammo Soon RIS 橋接（請確認已安裝並啟動）',
      };
    }
  }

  try {
    return await callInject();
  } catch (_err) {
    // Safe to retry: same opId, so the bridge deduplicates if the first write landed
    try {
      return await callInject();
    } catch (_err2) {
      return {
        ok: false,
        error: 'OUTCOME_UNKNOWN',
        message: '與 RIS 橋接的連線中斷，無法確認是否已寫入：請先在 RIS 確認 Exam 欄內容，勿直接重試',
      };
    }
  }
}

function parsePayloadMeta(text) {
  if (!text || typeof text !== 'string') return null;
  const trimmed = text.trim();
  if (!trimmed.startsWith(PAYLOAD_PREFIX)) return null;
  try {
    const data = JSON.parse(trimmed.slice(PAYLOAD_PREFIX.length).trim());
    if (data && Array.isArray(data.findings)) {
      return {
        id: data.id || null,
        studyDate: data.studyDate || null,
        pidCandidates: Array.isArray(data.pidCandidates) ? data.pidCandidates : [],
        findings: data.findings,
        key: data.id ? `id:${data.id}` : trimmed,
      };
    }
  } catch (_err) {
    return null;
  }
  return null;
}

function normalizePid(pid) {
  if (!pid || typeof pid !== 'string') return '';
  const trimmed = pid.trim();
  if (!trimmed) return '';
  const stripped = trimmed.replace(/^0+/, '');
  return stripped || '0';
}

async function hasOffscreenDocument() {
  if (chrome.runtime.getContexts) {
    try {
      const contexts = await chrome.runtime.getContexts({
        contextTypes: ['OFFSCREEN_DOCUMENT'],
        documentUrls: [chrome.runtime.getURL(OFFSCREEN_URL)],
      });
      return contexts.length > 0;
    } catch (_err) {
      // Fallback below
    }
  }
  return false;
}

async function ensureOffscreen() {
  if (await hasOffscreenDocument()) return;
  if (creatingOffscreen) {
    await creatingOffscreen;
    return;
  }
  creatingOffscreen = chrome.offscreen
    .createDocument({
      url: OFFSCREEN_URL,
      reasons: ['CLIPBOARD'],
      justification: 'Automatically read structured mammography findings synced from left workstation.',
    })
    .catch((err) => {
      if (!String(err && err.message).includes('Only a single offscreen')) {
        throw err;
      }
    })
    .finally(() => {
      creatingOffscreen = null;
    });
  await creatingOffscreen;
}

async function queryAllMammoTabs() {
  try {
    const tabs = await chrome.tabs.query({ url: MAMMO_URL_PATTERNS });
    return tabs.filter((t) => isMammoTabUrl(t.url));
  } catch (_err) {
    return [];
  }
}

async function getTabPageInfo(tab) {
  if (!tab || tab.id == null) return null;
  try {
    const info = await chrome.tabs.sendMessage(tab.id, { type: 'GET_PAGE_INFO' });
    return { tab, info: info || {} };
  } catch (_err) {
    return { tab, info: null };
  }
}

function setAlertBadge(active) {
  try {
    if (!chrome.action || !chrome.action.setBadgeText) return;
    if (active) {
      chrome.action.setBadgeBackgroundColor({ color: '#b3261e' });
      chrome.action.setBadgeText({ text: '!' });
    } else {
      chrome.action.setBadgeText({ text: '' });
    }
  } catch (_err) {
    // Ignore
  }
}

async function broadcastClearConfirm(excludeTabId) {
  setAlertBadge(false);
  const tabs = await queryAllMammoTabs();
  for (const t of tabs) {
    if (t.id == null || t.id === excludeTabId) continue;
    chrome.tabs.sendMessage(t.id, { type: 'CLEAR_PENDING_CONFIRM' }).catch(() => {});
  }
}

async function dispatchPayloadToMammoTabs(text) {
  const meta = parsePayloadMeta(text);
  if (!meta) return false;
  if (meta.key === lastDispatchedKey) return false;

  const tabs = await queryAllMammoTabs();
  if (!tabs || tabs.length === 0) return false;

  const tabInfos = await Promise.all(tabs.map(getTabPageInfo));
  const readyTabs = tabInfos.filter((item) => item.info !== null);
  if (readyTabs.length === 0) return false;

  const candNormSet = new Set(
    meta.pidCandidates.map((p) => normalizePid(String(p))).filter(Boolean)
  );

  // 1. Try exact Patient ID match across all open mammo.html tabs
  if (candNormSet.size > 0) {
    const matched = readyTabs.filter((item) => {
      const tabPid = normalizePid(item.info.patientId || '');
      return tabPid && candNormSet.has(tabPid);
    });

    if (matched.length === 1) {
      const target = matched[0];
      try {
        const resp = await chrome.tabs.sendMessage(target.tab.id, {
          type: 'AUTO_APPLY_PAYLOAD',
          text,
          matchInfo: {
            mode: 'pid_matched',
            patientId: target.info.patientId || '',
            patientName: target.info.patientName || '',
            workstationPids: meta.pidCandidates,
          },
        });
        if (resp && resp.applied) {
          lastDispatchedKey = meta.key;
          setAlertBadge(false);
          await broadcastClearConfirm(target.tab.id);
          return true;
        }
      } catch (_err) {
        return false;
      }
      return false;
    }
  }

  // 2. Single open mammo.html tab: verify PID before auto-applying
  if (readyTabs.length === 1) {
    const target = readyTabs[0];
    const tabPidNorm = normalizePid(target.info.patientId || '');
    const pidCheckEnabled = target.info.pidCheckEnabled !== false;

    if (pidCheckEnabled && candNormSet.size > 0 && tabPidNorm && !candNormSet.has(tabPidNorm)) {
      lastDispatchedKey = meta.key;
      setAlertBadge(true);
      chrome.tabs
        .sendMessage(target.tab.id, {
          type: 'PENDING_CONFIRM_PAYLOAD',
          text,
          tabCount: 1,
          payloadKey: meta.key,
          reason: 'pid_mismatch',
          workstationPids: meta.pidCandidates,
        })
        .catch(() => {});
      return true;
    }

    try {
      const resp = await chrome.tabs.sendMessage(target.tab.id, {
        type: 'AUTO_APPLY_PAYLOAD',
        text,
        matchInfo: {
          mode: candNormSet.size === 0 ? 'no_workstation_pid' : 'single_tab',
          patientId: target.info.patientId || '',
          patientName: target.info.patientName || '',
          workstationPids: meta.pidCandidates,
        },
      });
      if (resp && resp.applied) {
        lastDispatchedKey = meta.key;
        setAlertBadge(false);
        return true;
      }
    } catch (_err) {
      return false;
    }
    return false;
  }

  // 3. Multiple mammo.html tabs open without a unique PID match:
  // NEVER guess blindly — ask user confirmation in the open tabs.
  lastDispatchedKey = meta.key;
  setAlertBadge(true);
  const reason = candNormSet.size > 0 ? 'pid_mismatch' : 'multi_tab_unverified';
  for (const item of readyTabs) {
    chrome.tabs
      .sendMessage(item.tab.id, {
        type: 'PENDING_CONFIRM_PAYLOAD',
        text,
        tabCount: readyTabs.length,
        payloadKey: meta.key,
        reason,
        workstationPids: meta.pidCandidates,
      })
      .catch(() => {});
  }
  return true;
}

async function ensureKeepaliveAlarm() {
  try {
    const existing = await chrome.alarms.get(KEEPALIVE_ALARM);
    if (!existing) {
      chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 1 });
    }
  } catch (_err) {
    // Ignore
  }
}

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (!alarm || alarm.name !== KEEPALIVE_ALARM) return;
  const tabs = await queryAllMammoTabs();
  if (tabs.length > 0) {
    await ensureOffscreen();
  }
});

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== 'mammo-tab') return;
  connectedPorts.add(port);
  ensureOffscreen();
  ensureKeepaliveAlarm();
  port.onDisconnect.addListener(() => {
    connectedPorts.delete(port);
  });
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || msg.target !== 'background') return false;

  if (msg.type === 'OFFSCREEN_INIT') {
    if (lastDispatchedKey === null) {
      const meta = parsePayloadMeta(msg.text || '');
      lastDispatchedKey = meta ? meta.key : (msg.text || '');
    }
    sendResponse({ ok: true });
    return false;
  }

  if (msg.type === 'CLIPBOARD_PAYLOAD') {
    dispatchPayloadToMammoTabs(msg.text)
      .then((applied) => sendResponse({ applied }))
      .catch(() => sendResponse({ applied: false }));
    return true;
  }

  if (msg.type === 'CONFIRM_PENDING_APPLIED') {
    if (msg.payloadKey) {
      lastDispatchedKey = msg.payloadKey;
    }
    setAlertBadge(false);
    const tabId = sender && sender.tab ? sender.tab.id : null;
    broadcastClearConfirm(tabId).catch(() => {});
    sendResponse({ ok: true });
    return false;
  }

  if (msg.type === 'DISMISS_PENDING_CONFIRM') {
    setAlertBadge(false);
    const tabId = sender && sender.tab ? sender.tab.id : null;
    broadcastClearConfirm(tabId).catch(() => {});
    sendResponse({ ok: true });
    return false;
  }

  if (msg.type === 'MANUAL_READ_CLIPBOARD') {
    if (!isTrustedMammoSender(sender)) {
      sendResponse({ text: '' });
      return false;
    }
    (async () => {
      await ensureOffscreen();
      let resp;
      try {
        resp = await chrome.runtime.sendMessage({
          target: 'offscreen',
          type: 'READ_CLIPBOARD_NOW',
        });
      } catch (_firstErr) {
        await new Promise((r) => setTimeout(r, 120));
        resp = await chrome.runtime.sendMessage({
          target: 'offscreen',
          type: 'READ_CLIPBOARD_NOW',
        });
      }
      const text = resp && typeof resp.text === 'string' ? resp.text : '';
      const meta = parsePayloadMeta(text);
      if (meta) {
        lastDispatchedKey = meta.key;
      }
      sendResponse({ text });
    })().catch(() => sendResponse({ text: '' }));
    return true;
  }

  if (msg.type === 'RIS_STATUS') {
    if (!isTrustedMammoSender(sender)) {
      sendResponse({ ok: false, bridgeRunning: false, error: 'FORBIDDEN', message: '不允許的來源' });
      return false;
    }
    fetchRisStateWithWake()
      .then((data) => sendResponse(data || { ok: false, bridgeRunning: false, error: 'BAD_RESPONSE' }))
      .catch(() => sendResponse({ ok: false, bridgeRunning: false, error: 'HELPER_OFFLINE' }));
    return true;
  }

  if (msg.type === 'RIS_INJECT') {
    if (!isTrustedMammoSender(sender)) {
      sendResponse({ ok: false, error: 'FORBIDDEN', message: '不允許的來源' });
      return false;
    }
    postRisInjectWithWake(msg)
      .then((data) => sendResponse(data || { ok: false, error: 'BAD_RESPONSE', message: 'RIS 橋接回應格式錯誤' }))
      .catch(() => sendResponse({ ok: false, error: 'HELPER_OFFLINE', message: '未連上本機 Mammo Soon RIS 橋接' }));
    return true;
  }

  return false;
});

chrome.runtime.onInstalled.addListener(() => {
  ensureKeepaliveAlarm();
  queryAllMammoTabs().then((tabs) => {
    if (tabs.length > 0) ensureOffscreen();
  });
});

chrome.runtime.onStartup.addListener(() => {
  ensureKeepaliveAlarm();
  queryAllMammoTabs().then((tabs) => {
    if (tabs.length > 0) ensureOffscreen();
  });
});
