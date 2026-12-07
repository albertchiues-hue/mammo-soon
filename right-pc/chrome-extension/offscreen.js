(() => {
  const PAYLOAD_PREFIX = 'MAMMO_HELPER_V1:';
  const POLL_MS = 400;
  const clipEl = document.getElementById('clip');

  let lastSeenText = null;
  let initialized = false;

  function readClipboard() {
    if (!clipEl) return '';
    clipEl.value = '';
    clipEl.focus();
    document.execCommand('paste');
    return clipEl.value || '';
  }

  function poll() {
    let text = '';
    try {
      text = readClipboard();
    } catch (_err) {
      return;
    }

    if (!initialized) {
      initialized = true;
      lastSeenText = text;
      chrome.runtime.sendMessage({
        target: 'background',
        type: 'OFFSCREEN_INIT',
        text,
      }).catch(() => {});
      return;
    }

    if (text === lastSeenText) return;
    lastSeenText = text;

    if (text.trim().startsWith(PAYLOAD_PREFIX)) {
      chrome.runtime.sendMessage({
        target: 'background',
        type: 'CLIPBOARD_PAYLOAD',
        text,
      }).catch(() => {});
    }
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (!msg || msg.target !== 'offscreen') return false;
    if (msg.type === 'READ_CLIPBOARD_NOW') {
      let text = '';
      try {
        text = readClipboard();
        lastSeenText = text;
      } catch (_err) {
        text = '';
      }
      sendResponse({ text });
      return false;
    }
    return false;
  });

  setInterval(poll, POLL_MS);
  poll();
})();
