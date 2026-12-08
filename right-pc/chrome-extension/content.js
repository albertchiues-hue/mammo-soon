(() => {
  const PAYLOAD_PREFIX = 'MAMMO_HELPER_V1:';
  const SUPPORTED_TYPES = new Set(['mass', 'calc', 'asym', 'arch']);

  let keepalivePort = null;
  let pendingPayload = null; // { text, payloadKey, tabCount }
  let risBusy = false;
  let risPollTimer = null;

  function getPidFromQuery() {
    try {
      const sp = new URLSearchParams(location.search);
      return String(sp.get('pid') || '').trim();
    } catch (_err) {
      return '';
    }
  }

  function getEffectivePatientId() {
    const pidEl = document.getElementById('patientId');
    const domPid = pidEl ? String(pidEl.value || '').trim() : '';
    return domPid || getPidFromQuery();
  }

  function decodePayloadMeta(text) {
    if (!text || typeof text !== 'string') return null;
    const trimmed = text.trim();
    if (!trimmed.startsWith(PAYLOAD_PREFIX)) return null;
    try {
      const data = JSON.parse(trimmed.slice(PAYLOAD_PREFIX.length).trim());
      if (data && Array.isArray(data.findings)) {
        return {
          id: data.id || null,
          studyDate: typeof data.studyDate === 'string' ? data.studyDate : null,
          pidCandidates: Array.isArray(data.pidCandidates) ? data.pidCandidates : [],
          findings: data.findings.filter((f) => f && SUPPORTED_TYPES.has(f.type)),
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

  function getPagePatientInfo() {
    const pidEl = document.getElementById('patientId');
    const nameEl = document.getElementById('patientName');
    const examDateEl = document.getElementById('examDate');
    const autoCheck = document.getElementById('mh-auto-check');
    const pidCheck = document.getElementById('mh-pid-check');
    return {
      patientId: pidEl ? String(pidEl.value || '').trim() : '',
      patientName: nameEl ? String(nameEl.value || '').trim() : '',
      examDate: examDateEl ? String(examDateEl.value || '').trim() : '',
      autoEnabled: autoCheck ? autoCheck.checked : true,
      pidCheckEnabled: pidCheck ? pidCheck.checked : true,
    };
  }

  function evaluatePidMatch(meta, pageInfo) {
    const cands = meta && Array.isArray(meta.pidCandidates)
      ? meta.pidCandidates.map((p) => String(p || '').trim()).filter(Boolean)
      : [];
    const pagePid = pageInfo && pageInfo.patientId ? String(pageInfo.patientId).trim() : '';
    const pageNorm = normalizePid(pagePid);
    const workstationPid = cands[0] || '';

    if (cands.length === 0 || !pageNorm) {
      return { status: 'unverified', workstationPid, pagePid };
    }
    const matched = cands.some((c) => normalizePid(c) === pageNorm);
    return {
      status: matched ? 'matched' : 'mismatch',
      workstationPid,
      pagePid,
    };
  }

  function updatePidStatusIndicator(status, labelText) {
    const dot = document.getElementById('mh-pid-dot');
    const textEl = document.getElementById('mh-pid-status');
    if (!textEl) return;
    if (status === 'matched') {
      if (dot) dot.style.background = '#6dd58c';
      textEl.style.color = '#6dd58c';
    } else if (status === 'mismatch') {
      if (dot) dot.style.background = '#f2b8b5';
      textEl.style.color = '#f2b8b5';
    } else if (status === 'unverified') {
      if (dot) dot.style.background = '#fdd663';
      textEl.style.color = '#fdd663';
    } else {
      if (dot) dot.style.background = '#a8c7fa';
      textEl.style.color = '#c4c7c5';
    }
    textEl.textContent = labelText;
  }

  function refreshPagePidBanner() {
    const info = getPagePatientInfo();
    const effectivePid = info.patientId || getPidFromQuery();
    if (effectivePid) {
      const who = [effectivePid, info.patientName].filter(Boolean).join(' · ');
      updatePidStatusIndicator('idle', `本頁病歷號：${who}`);
    } else {
      updatePidStatusIndicator('idle', '尚未讀取頁內病歷號');
    }
  }

  function updateRisStatusIndicator(state, labelText) {
    const dot = document.getElementById('mh-ris-dot');
    const textEl = document.getElementById('mh-ris-status');
    if (!textEl) return;
    if (state === 'matched') {
      if (dot) dot.style.background = '#6dd58c';
      textEl.style.color = '#6dd58c';
    } else if (state === 'mismatch') {
      if (dot) dot.style.background = '#f2b8b5';
      textEl.style.color = '#f2b8b5';
    } else if (state === 'warn') {
      if (dot) dot.style.background = '#fdd663';
      textEl.style.color = '#fdd663';
    } else {
      if (dot) dot.style.background = '#9aa0a6';
      textEl.style.color = '#c4c7c5';
    }
    textEl.textContent = labelText;
  }

  function refreshRisStatus() {
    if (document.hidden) return;
    // #radiologist can change without a change event (URL params, report restore)
    if (!updateRisGateUi()) {
      // Never contact (or wake) the RIS bridge for other radiologists' reports
      updateRisStatusIndicator('offline', `RIS 功能僅限${RIS_ALLOWED_RADIOLOGISTS.join('、')}醫師`);
      return;
    }
    try {
      chrome.runtime.sendMessage(
        { target: 'background', type: 'RIS_STATUS' },
        (resp) => {
          if (chrome.runtime.lastError || !resp) {
            updateRisStatusIndicator('offline', 'RIS 橋接未連線');
            return;
          }
          if (!resp.ok) {
            const msg = resp.bridgeRunning
              ? (resp.message || 'RIS 狀態異常')
              : 'RIS 橋接未連線';
            updateRisStatusIndicator('offline', msg);
            return;
          }
          const risPid = String(resp.patientId || '').trim();
          const pagePid = getEffectivePatientId();
          if (!risPid) {
            updateRisStatusIndicator('warn', 'RIS 已連線（未開啟病人）');
          } else if (!pagePid) {
            updateRisStatusIndicator('warn', `RIS 病歷號：${risPid}（本頁未填）`);
          } else if (normalizePid(risPid) === normalizePid(pagePid)) {
            updateRisStatusIndicator('matched', `RIS 病歷號相符 · ${risPid}`);
          } else {
            updateRisStatusIndicator('mismatch', `RIS 不符（${risPid} ≠ ${pagePid}）`);
          }
        }
      );
    } catch (_err) {
      updateRisStatusIndicator('offline', 'RIS 橋接未連線');
    }
  }

  function sendRisInject(payload) {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage(
          { target: 'background', type: 'RIS_INJECT', ...payload },
          (resp) => {
            if (chrome.runtime.lastError) {
              resolve({ ok: false, error: 'EXTENSION', message: '擴充功能連線中斷，請重新整理網頁' });
              return;
            }
            resolve(resp || { ok: false, error: 'NO_RESPONSE', message: 'Mammo Soon RIS 橋接沒有回應' });
          }
        );
      } catch (_err) {
        resolve({ ok: false, error: 'EXTENSION', message: '擴充功能已更新，請重新整理網頁' });
      }
    });
  }

  async function triggerRisInject(rawText) {
    if (risBusy) return;
    if (!isRisAllowedRadiologist()) {
      showToast(`RIS 注入僅限${RIS_ALLOWED_RADIOLOGISTS.join('、')}醫師，本頁未注入`, true);
      return;
    }
    const text = String(rawText || '').trim();
    if (!text) {
      showToast('目前沒有可注入的報告內容', true);
      return;
    }
    const patientId = getEffectivePatientId();
    if (!patientId) {
      showToast('RIS 未注入：網頁缺少病歷號（已照常複製）', true);
      return;
    }

    risBusy = true;
    try {
      let resp = await sendRisInject({ text, patientId, mode: 'mammo_replace' });

      if (!resp.ok && resp.error === 'ANCHOR_NOT_FOUND') {
        await new Promise((r) => setTimeout(r, 50));
        let nextMode = null;
        if (resp.hasLine1) {
          if (window.confirm(
            `RIS 的 Exam 欄已有內容（${resp.existingLen || 0} 字），僅找到第一句陰性範本。\n\n` +
            '按「確定」：從該句起往下替換為新報告\n' +
            '按「取消」：選擇整欄取代、接在後面或取消'
          )) {
            nextMode = 'replace_from_line1';
          }
        }
        if (!nextMode) {
          if (window.confirm(
            `RIS 的 Exam 欄已有內容（${resp.existingLen || 0} 字），且未偵測到預設兩句陰性範本。\n\n` +
            '按「確定」：整欄取代為新報告\n' +
            '按「取消」：再選擇是否接在原內容後面'
          )) {
            nextMode = 'replace_all';
          } else if (window.confirm('要把新報告接在 RIS Exam 欄原內容的後面嗎？\n\n按「取消」：不注入，維持原內容')) {
            nextMode = 'append';
          }
        }
        if (!nextMode) {
          showToast('已取消注入 RIS（報告已照常複製）', true);
          return;
        }
        // Bind the approval to the exam and Exam-field contents the user was asked about;
        // the bridge refuses if RIS switched exam or the text changed meanwhile.
        resp = await sendRisInject({
          text,
          patientId,
          mode: nextMode,
          expectedAccession: resp.risAccession || '',
          expectedExistingHash: resp.existingHash || '',
        });
      }

      if (resp.ok) {
        showToast(`已注入 RIS Exam 欄（病歷號 ${patientId}），請在 RIS 確認後自行存檔／送出`, false);
        refreshRisStatus();
      } else {
        showToast(`RIS 未注入：${resp.message || resp.error}（報告已照常複製）`, true);
      }
    } finally {
      risBusy = false;
    }
  }

  function clickToggle(card, fieldName, value) {
    if (!value) return;
    const group = card.querySelector(`[data-field="${fieldName}"]`);
    if (!group) return;
    const buttons = group.querySelectorAll('.btn-toggle');
    for (const btn of buttons) {
      if (btn.dataset.value === value) {
        if (!btn.classList.contains('active')) {
          btn.click();
        }
        break;
      }
    }
  }

  function setNumericField(card, fieldName, value) {
    if (value == null || String(value).trim() === '') return;
    const input = card.querySelector(`input[data-field="${fieldName}"]`);
    if (!input) return;
    input.value = String(value).trim();
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function clearExistingFindings() {
    const deleteButtons = Array.from(document.querySelectorAll('.finding-card .btn-delete'));
    for (const btn of deleteButtons) {
      btn.click();
    }
  }

  function applyStudyDate(studyDate) {
    if (!studyDate || !/^\d{4}-\d{2}-\d{2}$/.test(studyDate)) return false;
    const dateCheck = document.getElementById('mh-date-check');
    if (dateCheck && !dateCheck.checked) return false;
    const examDateEl = document.getElementById('examDate');
    if (!examDateEl) return false;
    examDateEl.value = studyDate;
    examDateEl.dispatchEvent(new Event('input', { bubbles: true }));
    examDateEl.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  }

  function applyFindings(findings, replaceExisting) {
    if (!Array.isArray(findings) || findings.length === 0) return 0;

    if (replaceExisting) {
      clearExistingFindings();
    }

    let lastCard = null;
    let added = 0;

    for (const f of findings) {
      const addBtn = document.querySelector(`#${f.type}Section .btn-add`);
      if (!addBtn) continue;
      addBtn.click();

      const cards = document.querySelectorAll(`.finding-card[data-type="${f.type}"]`);
      const card = cards[cards.length - 1];
      if (!card) continue;

      const prefix = card.dataset.instanceId;
      clickToggle(card, `${prefix}-side`, f.side);

      if (Array.isArray(f.quadrant) && f.quadrant.length > 0) {
        for (const q of f.quadrant) {
          clickToggle(card, `${prefix}-quadrant`, q);
        }
      } else if (f.hemisphere) {
        clickToggle(card, `${prefix}-hemisphere`, f.hemisphere);
      }

      clickToggle(card, `${prefix}-depth`, f.depth);
      setNumericField(card, `${prefix}-distance`, f.distance);

      if (f.type === 'mass') {
        setNumericField(card, `${prefix}-size`, f.size);
        clickToggle(card, `${prefix}-shape`, f.shape);
        clickToggle(card, `${prefix}-margin`, f.margin);
        clickToggle(card, `${prefix}-density`, f.density);
      } else if (f.type === 'calc') {
        clickToggle(card, `${prefix}-distribution`, f.distribution);
        clickToggle(card, `${prefix}-morphology`, f.morphology);
      } else if (f.type === 'asym') {
        clickToggle(card, `${prefix}-type`, f.asymType);
      }

      lastCard = card;
      added++;
    }

    if (lastCard) {
      lastCard.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
    return added;
  }

  function applyPayloadText(text, sourceLabel, matchInfo) {
    const meta = decodePayloadMeta(text);
    if (!meta || meta.findings.length === 0) return 0;

    const pidEval = evaluatePidMatch(meta, getPagePatientInfo());
    const replaceEl = document.getElementById('mh-replace-check');
    const replaceExisting = replaceEl ? replaceEl.checked : false;
    const count = applyFindings(meta.findings, replaceExisting);
    const dateApplied = applyStudyDate(meta.studyDate);

    if (count > 0) {
      const extras = [];
      if (matchInfo && matchInfo.mode === 'confirmed') {
        extras.push('已人工確認寫入');
        if (pidEval.status === 'matched') {
          updatePidStatusIndicator('matched', `病歷號核對相符 · ${pidEval.pagePid}`);
        } else if (pidEval.status === 'mismatch') {
          updatePidStatusIndicator('mismatch', `已強制寫入（PACS ${pidEval.workstationPid} ≠ 本頁 ${pidEval.pagePid}）`);
        }
      } else if (pidEval.status === 'matched') {
        extras.push(`病歷號核對相符 ${pidEval.pagePid}`);
        updatePidStatusIndicator('matched', `病歷號核對相符 · ${pidEval.pagePid}`);
      } else if (!pidEval.workstationPid) {
        extras.push('未偵測 PACS 病歷號，請人工核對');
        updatePidStatusIndicator('unverified', '未偵測 PACS 病歷號（請人工核對）');
      } else if (matchInfo && matchInfo.mode === 'pid_matched' && matchInfo.patientId) {
        extras.push(`已自動比對病歷號 ${matchInfo.patientId}`);
        updatePidStatusIndicator('matched', `病歷號核對相符 · ${matchInfo.patientId}`);
      }
      if (dateApplied) {
        extras.push(`攝影日期 ${meta.studyDate}`);
      }
      const suffix = extras.length > 0 ? `（${extras.join('、')}）` : '';
      showToast(`${sourceLabel} ${count} 筆病灶${suffix}`, false);
    } else {
      showToast('未找到可填入的病灶卡片', true);
    }
    return count;
  }

  function applyOrConfirmPayload(text, sourceLabel, matchInfo) {
    const meta = decodePayloadMeta(text);
    if (!meta || meta.findings.length === 0) return 0;

    const pageInfo = getPagePatientInfo();
    const pidEval = evaluatePidMatch(meta, pageInfo);
    if (pageInfo.pidCheckEnabled && pidEval.status === 'mismatch') {
      const key = meta.id ? `id:${meta.id}` : text.trim();
      showPendingBanner(
        {
          text,
          payloadKey: key,
          reason: 'pid_mismatch',
          workstationPids: meta.pidCandidates,
        },
        1
      );
      return 0;
    }

    return applyPayloadText(text, sourceLabel, matchInfo);
  }

  function showToast(msg, isError) {
    let toast = document.getElementById('mammo-helper-toast');
    if (!toast) {
      toast = document.createElement('div');
      toast.id = 'mammo-helper-toast';
      Object.assign(toast.style, {
        position: 'fixed',
        right: '18px',
        bottom: '132px',
        zIndex: '999999',
        display: 'flex',
        alignItems: 'center',
        gap: '8px',
        padding: '10px 16px',
        borderRadius: '12px',
        background: '#1e1f20',
        color: '#e3e3e3',
        border: '1px solid #333537',
        fontSize: '13px',
        fontWeight: '500',
        maxWidth: 'min(380px, calc(100vw - 24px))',
        boxSizing: 'border-box',
        boxShadow: '0 0 0 1px rgba(255,255,255,0.08), 0 8px 20px rgba(0,0,0,0.5)',
        pointerEvents: 'none',
        transition: 'opacity 140ms cubic-bezier(0.2, 0, 0, 1)',
        fontFamily: '"Google Sans Flex", "Microsoft JhengHei UI", "Segoe UI", system-ui, sans-serif',
      });
      const dot = document.createElement('span');
      dot.id = 'mammo-helper-toast-dot';
      Object.assign(dot.style, {
        width: '6px',
        height: '6px',
        borderRadius: '999px',
        flexShrink: '0',
      });
      const textSpan = document.createElement('span');
      textSpan.id = 'mammo-helper-toast-text';
      toast.appendChild(dot);
      toast.appendChild(textSpan);
      document.body.appendChild(toast);
    }
    const dot = document.getElementById('mammo-helper-toast-dot');
    const textSpan = document.getElementById('mammo-helper-toast-text');
    toast.style.borderColor = isError ? 'rgba(242, 184, 181, 0.32)' : 'rgba(109, 213, 140, 0.32)';
    if (dot) dot.style.background = isError ? '#f2b8b5' : '#6dd58c';
    if (textSpan) {
      textSpan.style.color = isError ? '#f2b8b5' : '#e3e3e3';
      textSpan.textContent = msg;
    } else {
      toast.textContent = msg;
    }
    toast.style.opacity = '1';
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => {
      toast.style.opacity = '0';
    }, isError ? 7000 : 3200);
  }

  function updateStatusBadge() {
    const badge = document.getElementById('mh-status-badge');
    const dot = document.getElementById('mh-status-dot');
    const autoCheck = document.getElementById('mh-auto-check');
    if (!badge || !autoCheck) return;
    if (autoCheck.checked) {
      badge.textContent = '自動監聽寫入中';
      badge.style.color = '#e3e3e3';
      if (dot) dot.style.background = '#6dd58c';
    } else {
      badge.textContent = '已暫停自動寫入';
      badge.style.color = '#fdd663';
      if (dot) dot.style.background = '#fdd663';
    }
  }

  // The reporting PC is shared by several radiologists, but only these use RIS injection.
  // mammo.html selects #radiologist from the RIS link's doctor= / d_name= parameter.
  const RIS_ALLOWED_RADIOLOGISTS = ['邱則誠'];

  function normalizeRadiologist(name) {
    return String(name || '').replace(/\s+/g, '').replace(/醫師$/, '');
  }

  function getPageRadiologist() {
    const sel = document.getElementById('radiologist');
    return sel ? String(sel.value || '').trim() : '';
  }

  function isRisAllowedRadiologist() {
    const who = normalizeRadiologist(getPageRadiologist());
    return Boolean(who) && RIS_ALLOWED_RADIOLOGISTS.includes(who);
  }

  function updateRisGateUi() {
    const allowed = isRisAllowedRadiologist();
    const check = document.getElementById('mh-ris-auto-check');
    const label = document.getElementById('mh-ris-auto-label');
    const text = document.getElementById('mh-ris-auto-text');
    const btn = document.getElementById('mh-ris-inject-now');
    if (check) check.disabled = !allowed;
    if (label) {
      label.style.color = allowed ? '#c4c7c5' : '#80868b';
      label.style.cursor = allowed ? 'pointer' : 'default';
    }
    if (text) {
      text.textContent = allowed
        ? `複製報告後自動注入 RIS（${getPageRadiologist()}）`
        : `RIS 注入僅限${RIS_ALLOWED_RADIOLOGISTS.join('、')}醫師（本頁：${getPageRadiologist() || '未選'}）`;
    }
    if (btn) {
      btn.disabled = !allowed;
      btn.style.opacity = allowed ? '1' : '0.4';
      btn.style.cursor = allowed ? 'pointer' : 'default';
    }
    return allowed;
  }

  function confirmPendingWrite() {
    if (!pendingPayload) return;
    const { text, payloadKey } = pendingPayload;
    clearPendingBanner();
    applyPayloadText(text, '已確認寫入', { mode: 'confirmed' });
    chrome.runtime.sendMessage({
      target: 'background',
      type: 'CONFIRM_PENDING_APPLIED',
      payloadKey,
    }).catch(() => {});
  }

  function skipPendingWrite() {
    clearPendingBanner();
    chrome.runtime.sendMessage({
      target: 'background',
      type: 'DISMISS_PENDING_CONFIRM',
    }).catch(() => {});
  }

  function ensureTopMismatchBanner() {
    let banner = document.getElementById('mh-mismatch-banner');
    if (banner) return banner;
    banner = document.createElement('div');
    banner.id = 'mh-mismatch-banner';
    Object.assign(banner.style, {
      position: 'fixed',
      top: '14px',
      left: '50%',
      transform: 'translateX(-50%)',
      zIndex: '2147483647',
      display: 'none',
      flexDirection: 'column',
      gap: '10px',
      padding: '14px 18px',
      borderRadius: '12px',
      background: '#2b1214',
      border: '2px solid #ef4444',
      color: '#ffffff',
      boxShadow: '0 10px 30px rgba(0, 0, 0, 0.45)',
      maxWidth: 'min(560px, calc(100vw - 24px))',
      width: 'max-content',
      boxSizing: 'border-box',
      fontFamily: '"Google Sans Flex", "Microsoft JhengHei UI", "Segoe UI", system-ui, sans-serif',
    });

    banner.innerHTML = `
      <div style="display:flex;align-items:center;gap:8px;">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0;"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>
        <span id="mh-banner-title" style="font-size:15px;font-weight:700;letter-spacing:-0.01em;">病歷號不符 — 已攔截寫入</span>
      </div>
      <div id="mh-banner-detail" style="font-size:13px;line-height:1.5;color:#fde8e8;"></div>
      <div style="display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap;">
        <button id="mh-banner-skip" type="button" style="background:#1e1f20;color:#ffffff;border:1px solid #52525b;border-radius:999px;padding:6px 14px;cursor:pointer;font-size:12px;font-weight:600;">略過（不寫入）</button>
        <button id="mh-banner-apply" type="button" style="background:#ffffff;color:#131314;border:none;border-radius:999px;padding:6px 16px;cursor:pointer;font-size:12px;font-weight:700;">仍強制寫入此頁</button>
      </div>
    `;
    document.body.appendChild(banner);
    document.getElementById('mh-banner-skip').addEventListener('click', skipPendingWrite);
    document.getElementById('mh-banner-apply').addEventListener('click', confirmPendingWrite);
    return banner;
  }

  function showPendingBanner(payload, tabCount) {
    ensureDock();
    pendingPayload = payload;
    const box = document.getElementById('mh-confirm-box');
    const textEl = document.getElementById('mh-confirm-text');
    const applyBtn = document.getElementById('mh-confirm-apply');

    const info = getPagePatientInfo();
    const who = [info.patientName, info.patientId].filter(Boolean).join(' / ') || '未填寫病歷號';
    const wPids = Array.isArray(payload.workstationPids)
      ? payload.workstationPids.filter(Boolean)
      : [];
    const wPidTxt = wPids.length > 0 ? wPids[0] : '未偵測';

    const topBanner = ensureTopMismatchBanner();
    const bannerTitle = document.getElementById('mh-banner-title');
    const bannerDetail = document.getElementById('mh-banner-detail');
    const bannerApply = document.getElementById('mh-banner-apply');

    if (payload.reason === 'pid_mismatch') {
      if (box && textEl) {
        box.style.background = 'rgba(242, 184, 181, 0.14)';
        box.style.borderColor = 'rgba(242, 184, 181, 0.38)';
        textEl.style.color = '#f2b8b5';
        textEl.textContent = `病歷號不符，已攔截寫入！工作站 PACS：${wPidTxt} ／ 目前報告頁：${who}`;
        if (applyBtn) applyBtn.textContent = '仍強制寫入此頁';
      }
      topBanner.style.background = '#2b1214';
      topBanner.style.borderColor = '#ef4444';
      if (bannerTitle) {
        bannerTitle.style.color = '#fecaca';
        bannerTitle.textContent = '病歷號不符 — 已攔截寫入';
      }
      if (bannerDetail) {
        bannerDetail.style.color = '#fde8e8';
        bannerDetail.innerHTML = '';
        const l1 = document.createElement('div');
        l1.textContent = `工作站 PACS 病歷號：${wPidTxt}`;
        const l2 = document.createElement('div');
        l2.textContent = `目前報告頁病人：${who}`;
        bannerDetail.appendChild(l1);
        bannerDetail.appendChild(l2);
      }
      if (bannerApply) bannerApply.textContent = '仍強制寫入此頁';
      topBanner.style.display = 'flex';

      updatePidStatusIndicator(
        'mismatch',
        `病歷號不符（PACS ${wPidTxt} ≠ 本頁 ${info.patientId || '無'}）`
      );
      showToast(`病歷號不符（PACS ${wPidTxt} ≠ 本頁 ${info.patientId || '無'}），已攔截寫入`, true);
    } else {
      if (box && textEl) {
        box.style.background = 'rgba(253, 214, 99, 0.14)';
        box.style.borderColor = 'rgba(253, 214, 99, 0.32)';
        textEl.style.color = '#fdd663';
        textEl.textContent = `開啟了 ${tabCount} 個報告分頁（無法自動比對病歷號）。確認寫入此病人「${who}」？`;
        if (applyBtn) applyBtn.textContent = '確認寫入此頁';
      }
      topBanner.style.background = '#2c2108';
      topBanner.style.borderColor = '#f59e0b';
      if (bannerTitle) {
        bannerTitle.style.color = '#fde68a';
        bannerTitle.textContent = `開啟了 ${tabCount} 個報告分頁 — 請確認寫入病人`;
      }
      if (bannerDetail) {
        bannerDetail.style.color = '#fef3c7';
        bannerDetail.textContent = `無法自動比對病歷號（工作站 PACS：${wPidTxt}）。確認寫入目前報告頁「${who}」？`;
      }
      if (bannerApply) bannerApply.textContent = '確認寫入此頁';
      topBanner.style.display = 'flex';

      updatePidStatusIndicator('unverified', '待確認：無法自動比對病歷號');
    }
    if (box) box.style.display = 'flex';
  }

  function clearPendingBanner() {
    pendingPayload = null;
    const box = document.getElementById('mh-confirm-box');
    if (box) box.style.display = 'none';
    const topBanner = document.getElementById('mh-mismatch-banner');
    if (topBanner) topBanner.style.display = 'none';
  }

  function ensureDock() {
    if (document.getElementById('mammo-helper-dock')) return;
    const dock = document.createElement('div');
    dock.id = 'mammo-helper-dock';
    Object.assign(dock.style, {
      position: 'fixed',
      right: '18px',
      bottom: '16px',
      zIndex: '999998',
      background: '#131314',
      color: '#e3e3e3',
      border: '1px solid #444746',
      borderRadius: '12px',
      padding: '10px 14px',
      fontSize: '12px',
      lineHeight: '1.4',
      boxSizing: 'border-box',
      boxShadow: '0 0 0 1px rgba(255,255,255,0.08), 0 8px 20px rgba(0,0,0,0.5)',
      fontFamily: '"Google Sans Flex", "Microsoft JhengHei UI", "Segoe UI", system-ui, sans-serif',
      display: 'flex',
      flexDirection: 'column',
      gap: '7px',
      maxWidth: 'min(340px, calc(100vw - 24px))',
      maxHeight: 'calc(100vh - 32px)',
      overflowY: 'auto',
    });

    dock.innerHTML = `
      <div id="mh-confirm-box" style="display:none;flex-direction:column;gap:6px;background:rgba(253,214,99,0.14);border:1px solid rgba(253,214,99,0.32);border-radius:10px;padding:8px 10px;">
        <div id="mh-confirm-text" style="color:#fdd663;font-size:11px;font-weight:500;line-height:1.4;"></div>
        <div style="display:flex;gap:6px;justify-content:flex-end;flex-wrap:wrap;">
          <button id="mh-confirm-skip" type="button" style="background:#1e1f20;color:#e3e3e3;border:1px solid #444746;border-radius:999px;padding:3px 10px;cursor:pointer;font-size:11px;font-weight:500;">略過</button>
          <button id="mh-confirm-apply" type="button" style="background:#e3e3e3;color:#131314;border:none;border-radius:999px;padding:3px 12px;cursor:pointer;font-size:11px;font-weight:600;">確認寫入此頁</button>
        </div>
      </div>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
        <div style="display:inline-flex;align-items:center;gap:6px;min-width:0;">
          <span id="mh-status-dot" style="width:6px;height:6px;border-radius:999px;background:#6dd58c;flex-shrink:0;"></span>
          <span id="mh-status-badge" style="font-weight:600;color:#e3e3e3;font-size:12px;">自動監聽寫入中</span>
        </div>
        <div style="display:flex;gap:6px;flex-shrink:0;">
          <button id="mh-toggle-manual" type="button" style="background:#1e1f20;color:#e3e3e3;border:1px solid #333537;border-radius:999px;padding:3px 10px;cursor:pointer;font-size:11px;font-weight:500;">貼上框</button>
          <button id="mh-read-now" type="button" style="display:inline-flex;align-items:center;gap:4px;background:#e3e3e3;color:#131314;border:none;border-radius:999px;padding:3px 10px;cursor:pointer;font-size:11px;font-weight:600;">
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect width="8" height="4" x="8" y="2" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/></svg>
            <span>立即讀取</span>
          </button>
        </div>
      </div>
      <div style="display:flex;align-items:center;gap:6px;padding:4px 8px;border-radius:8px;background:#1e1f20;border:1px solid #333537;min-width:0;">
        <span id="mh-pid-dot" style="width:6px;height:6px;border-radius:999px;background:#a8c7fa;flex-shrink:0;"></span>
        <span id="mh-pid-status" style="font-size:11px;font-weight:500;color:#c4c7c5;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">尚未讀取頁內病歷號</span>
      </div>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;padding:4px 8px;border-radius:8px;background:#1e1f20;border:1px solid #333537;min-width:0;">
        <div style="display:inline-flex;align-items:center;gap:6px;min-width:0;">
          <span id="mh-ris-dot" style="width:6px;height:6px;border-radius:999px;background:#9aa0a6;flex-shrink:0;"></span>
          <span id="mh-ris-status" style="font-size:11px;font-weight:500;color:#c4c7c5;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">RIS 狀態檢查中</span>
        </div>
        <button id="mh-ris-inject-now" type="button" style="background:#e3e3e3;color:#131314;border:none;border-radius:999px;padding:2px 9px;cursor:pointer;font-size:11px;font-weight:600;flex-shrink:0;">注入 RIS</button>
      </div>
      <div style="height:1px;background:#333537;width:100%;"></div>
      <label style="display:flex;align-items:center;gap:7px;cursor:pointer;color:#c4c7c5;font-size:11px;">
        <input id="mh-auto-check" type="checkbox" checked style="cursor:pointer;accent-color:#a8c7fa;">
        自動偵測剪貼簿直接寫入（多頁時比對病歷號）
      </label>
      <label id="mh-ris-auto-label" style="display:flex;align-items:center;gap:7px;cursor:pointer;color:#c4c7c5;font-size:11px;">
        <input id="mh-ris-auto-check" type="checkbox" checked style="cursor:pointer;accent-color:#a8c7fa;">
        <span id="mh-ris-auto-text">複製報告後自動注入 RIS（須核對病歷號）</span>
      </label>
      <label style="display:flex;align-items:center;gap:7px;cursor:pointer;color:#c4c7c5;font-size:11px;">
        <input id="mh-pid-check" type="checkbox" checked style="cursor:pointer;accent-color:#a8c7fa;">
        寫入前核對病歷號（不符時攔截確認）
      </label>
      <label style="display:flex;align-items:center;gap:7px;cursor:pointer;color:#c4c7c5;font-size:11px;">
        <input id="mh-date-check" type="checkbox" checked style="cursor:pointer;accent-color:#a8c7fa;">
        自動帶入攝影日期 (Study Date)
      </label>
      <label style="display:flex;align-items:center;gap:7px;cursor:pointer;color:#c4c7c5;font-size:11px;">
        <input id="mh-replace-check" type="checkbox" style="cursor:pointer;accent-color:#a8c7fa;">
        匯入時覆蓋既有病灶
      </label>
      <div id="mh-manual-box" style="display:none;flex-direction:column;gap:4px;">
        <input id="mh-manual-input" type="text" placeholder="備用：Ctrl+V 貼到此處..." style="padding:6px 10px;border-radius:10px;border:1px solid #333537;background:#1e1f20;color:#e3e3e3;font-size:12px;outline:none;width:100%;box-sizing:border-box;">
      </div>
    `;

    document.body.appendChild(dock);

    const autoCheck = document.getElementById('mh-auto-check');
    autoCheck.addEventListener('change', updateStatusBadge);
    updateStatusBadge();
    refreshPagePidBanner();

    const radiologistSel = document.getElementById('radiologist');
    if (radiologistSel) {
      radiologistSel.addEventListener('change', () => {
        updateRisGateUi();
        refreshRisStatus();
      });
    }
    updateRisGateUi();

    ['patientId', 'patientName'].forEach((elId) => {
      const el = document.getElementById(elId);
      if (el) {
        el.addEventListener('input', () => {
          refreshPagePidBanner();
          refreshRisStatus();
        });
        el.addEventListener('change', () => {
          refreshPagePidBanner();
          refreshRisStatus();
        });
      }
    });

    const risInjectBtn = document.getElementById('mh-ris-inject-now');
    if (risInjectBtn) {
      risInjectBtn.addEventListener('click', (event) => {
        // Only a real user click may inject; page scripts cannot trigger RIS writes
        if (!event.isTrusted) return;
        const reportEl = document.getElementById('reportOutput');
        const text = reportEl ? String(reportEl.value || '') : '';
        triggerRisInject(text);
      });
    }

    document.getElementById('mh-confirm-apply').addEventListener('click', confirmPendingWrite);

    document.getElementById('mh-confirm-skip').addEventListener('click', skipPendingWrite);

    const readNowBtn = document.getElementById('mh-read-now');
    readNowBtn.addEventListener('click', () => {
      clearPendingBanner();
      chrome.runtime.sendMessage(
        { target: 'background', type: 'MANUAL_READ_CLIPBOARD' },
        (resp) => {
          if (chrome.runtime.lastError) {
            showToast('無法連線擴充背景服務，請重新整理網頁', true);
            return;
          }
          const text = resp && resp.text ? resp.text : '';
          const meta = decodePayloadMeta(text);
          if (!meta || meta.findings.length === 0) {
            showToast('目前剪貼簿沒有工作站病灶資料', true);
            return;
          }
          applyOrConfirmPayload(text, '已讀取並填入');
        }
      );
    });

    const manualBox = document.getElementById('mh-manual-box');
    const manualInput = document.getElementById('mh-manual-input');
    document.getElementById('mh-toggle-manual').addEventListener('click', () => {
      const open = manualBox.style.display === 'flex';
      manualBox.style.display = open ? 'none' : 'flex';
      if (!open) manualInput.focus();
    });

    manualInput.addEventListener('input', () => {
      const count = applyOrConfirmPayload(manualInput.value, '已從貼上框填入');
      if (count > 0 || pendingPayload) {
        manualInput.value = '';
      }
    });
  }

  function connectPort() {
    try {
      keepalivePort = chrome.runtime.connect({ name: 'mammo-tab' });
      keepalivePort.onDisconnect.addListener(() => {
        keepalivePort = null;
        setTimeout(connectPort, 1500);
      });
    } catch (_err) {
      // Extension context may be invalidated after reload
    }
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (!msg) return false;

    if (msg.type === 'GET_PAGE_INFO') {
      sendResponse(getPagePatientInfo());
      return false;
    }

    if (msg.type === 'AUTO_APPLY_PAYLOAD') {
      const autoCheck = document.getElementById('mh-auto-check');
      if (autoCheck && !autoCheck.checked) {
        sendResponse({ applied: false, reason: 'paused' });
        return false;
      }
      clearPendingBanner();
      const count = applyPayloadText(msg.text, '已自動從工作站寫入', msg.matchInfo);
      sendResponse({ applied: count > 0, count });
      return false;
    }

    if (msg.type === 'PENDING_CONFIRM_PAYLOAD') {
      const autoCheck = document.getElementById('mh-auto-check');
      if (autoCheck && !autoCheck.checked) {
        sendResponse({ shown: false, reason: 'paused' });
        return false;
      }
      showPendingBanner(
        {
          text: msg.text,
          payloadKey: msg.payloadKey,
          reason: msg.reason || 'multi_tab_unverified',
          workstationPids: msg.workstationPids || [],
        },
        msg.tabCount || 2
      );
      sendResponse({ shown: true });
      return false;
    }

    if (msg.type === 'CLEAR_PENDING_CONFIRM') {
      clearPendingBanner();
      return false;
    }

    return false;
  });

  document.addEventListener('paste', (event) => {
    const text = event.clipboardData ? event.clipboardData.getData('text/plain') : '';
    const meta = decodePayloadMeta(text);
    if (!meta) return;

    event.preventDefault();
    event.stopPropagation();

    clearPendingBanner();
    applyOrConfirmPayload(text, '已貼上並自動填入');
  }, true);

  // Capture-phase listener on mammo.html's "Copy, Save & Close" button:
  // Never blocks the page's own copy/save; injects into RIS only if validation succeeded.
  document.addEventListener('click', (event) => {
    // Only a real user click may inject; page scripts cannot trigger RIS writes
    if (!event.isTrusted) return;
    const target = event.target instanceof Element ? event.target : null;
    if (!target) return;
    const btn = target.closest('button.btn-copy');
    if (!btn || btn.disabled) return;
    // Other radiologists' reports: stay completely silent, page copy/save untouched
    if (!isRisAllowedRadiologist()) return;
    const risAuto = document.getElementById('mh-ris-auto-check');
    if (risAuto && !risAuto.checked) return;

    setTimeout(() => {
      const statusEl = document.getElementById('statusMsg');
      if (statusEl && statusEl.classList.contains('error')) return;
      const reportEl = document.getElementById('reportOutput');
      const reportText = reportEl ? String(reportEl.value || '') : '';
      if (!reportText.trim()) return;
      triggerRisInject(reportText);
    }, 60);
  }, true);

  function init() {
    ensureDock();
    connectPort();
    refreshRisStatus();
    window.addEventListener('focus', refreshRisStatus);
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) refreshRisStatus();
    });
    if (risPollTimer === null) {
      risPollTimer = setInterval(refreshRisStatus, 5000);
    }
    console.log('[MammoSoon] v1.2.0 ready');
  }

  if (document.body) {
    init();
  } else {
    document.addEventListener('DOMContentLoaded', init, { once: true });
  }
})();
