const PAYLOAD_PREFIX = 'MAMMO_HELPER_V1:';
const OFFSCREEN_URL = 'offscreen.html';
const KEEPALIVE_ALARM = 'mammo-keepalive';
const MAMMO_URL_PATTERNS = [
  '*://*/*mammo.html*',
  'file:///*mammo.html*',
];

let creatingOffscreen = null;
let lastDispatchedKey = null;
const connectedPorts = new Set();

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
    return await chrome.tabs.query({ url: MAMMO_URL_PATTERNS });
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
