(function () {
  'use strict';

  const X = window.XCSim || {};
  const qs = new URLSearchParams(location.search || '');
  const UDID = String(qs.get('udid') || '').trim();
  const DEV_NAME = String(qs.get('name') || 'Simulator');
  const OS_TEXT = String(qs.get('os') || 'iOS');
  const IS_PAD = qs.get('is_pad') === '1';
  const INIT_RATIO = Math.min(2.5, Math.max(0.2, parseFloat(qs.get('ratio') || '') || (IS_PAD ? 0.7 : 0.461)));

  const PROTECTED = String(X.PROTECTED_UDID || '9F85E5B9-C9B8-47F5-87A3-B6164FD8D5CB').toUpperCase();
  if (UDID.toUpperCase() === PROTECTED) {
    document.getElementById('boot-title').textContent = '受保护的模拟器不可操作';
    document.getElementById('boot-sub').textContent = UDID;
    document.getElementById('boot-retry').style.display = 'none';
    return;
  }

  const $ = (id) => document.getElementById(id);
  const titlebar = $('titlebar');
  const titleBlock = $('title-block');
  const screenWrap = $('screen-wrap');
  const bootOverlay = $('boot-overlay');
  const bootBar = $('boot-bar');
  const bootTitle = $('boot-title');
  const bootSub = $('boot-sub');
  const bootRetry = $('boot-retry');
  const statusPill = $('status-pill');
  const ctxMenu = $('ctx-menu');
  const modalMask = $('modal-mask');
  const shotCard = $('shot-card');
  const shotImg = $('shot-img');

  $('dev-name').textContent = DEV_NAME;
  $('dev-os').textContent = OS_TEXT;
  document.title = DEV_NAME + ' - ' + OS_TEXT;

  function ipcSend(msg) {
    try {
      if (window.ipc && typeof window.ipc.postMessage === 'function') window.ipc.postMessage(msg);
    } catch (_) {}
  }

  let alwaysOnTop = qs.get('always_on_top') === '1';
  window.__xcSimHostEvent = function (ev) {
    if (ev && typeof ev.alwaysOnTop === 'boolean') {
      alwaysOnTop = ev.alwaysOnTop;
      reportStateSoon();
    }
  };

  // ---------------- Session state ----------------
  const S = {
    phase: 'init', // init | tunnel | booting | live | error
    tunnel: null, // {url, token}
    tunnelReady: false,
    connected: false,
    lastError: '',
    currentAspect: INIT_RATIO,
    orientation: 'portrait',
    appearance: 'dark',
    sizePresetIdx: 1,
    liveShown: false,
    bootStartedAt: 0,
    lastProgress: 8,
    sessionGen: 0,
    lastStreamStartAt: 0,
    lastReconnectAt: 0,
    lastFrameCount: 0,
    lastFrameAdvanceAt: Date.now(),
    deviceState: 'unknown',
    rotationBusy: false,
    stallRecovering: false,
    lastStallAt: 0,
    stallCount: 0,
  };

  const player = new X.SimPlayer({
    container: screenWrap,
    padding: 0,
    onResize(w, h) {
      S.lastVideoW = w || player.videoW || 0;
      S.lastVideoH = h || player.videoH || 0;
      handleVideoAspect(w, h);
      player.fit();
      if (S.liveShown || player.firstFrameRendered) markLive();
    },
    onModeChange(mode, reason) {
      if (mode === 'mjpeg' && S.liveShown) {
        showPill('视频流已切换为兼容模式', 2600);
      } else if (mode === 'avcc' && S.liveShown && (reason === 'streaming' || reason === 'decoding')) {
        hidePill();
      }
      reportStateSoon();
    },
    onError(msg, fatal) {
      if (!msg) return;
      S.lastError = String(msg);
      if (!S.liveShown) {
        bootSub.textContent = String(msg);
      }
      reportStateSoon();
    },
    onFirstFrame() {
      S.lastFrameCount = player.framesRendered || 0;
      S.lastFrameAdvanceAt = Date.now();
      S.stallCount = 0;
      markLive();
    },
    onStreamStall(reason) {
      handleStreamStall(reason);
    },
    onFrame() {
      S.lastFrameCount = player.framesRendered || 0;
      S.lastFrameAdvanceAt = Date.now();
      if (!S.liveShown) markLive();
    },
    onMetrics(m) {
      S.fps = m && typeof m.fps === 'number' ? m.fps : player.fps || 0;
    },
  });
  player.fit();

  const sender = new X.InputSender({
    moveIntervalMs: 16,
    onRtt(ms) { S.rttMs = ms; },
  });
  sender.enabled = true;
  const touch = new X.TouchController(sender);
  const kb = new X.KeyboardController(sender);

  // Subtle touch indicators
  const dotA = document.createElement('div');
  const dotB = document.createElement('div');
  dotA.className = 'pin-dot';
  dotB.className = 'pin-dot';
  screenWrap.appendChild(dotA);
  screenWrap.appendChild(dotB);

  function handleVideoAspect(w, h) {
    if (!w || !h || !(w > 0 && h > 0)) return;
    const r = w / h;
    if (Math.abs(r - S.currentAspect) / Math.max(r, S.currentAspect) > 0.05) {
      S.currentAspect = r;
      ipcSend('set_aspect:' + r.toFixed(6));
      setTimeout(() => player.fit(), 80);
      setTimeout(() => player.fit(), 260);
    }
    S.orientation = w > h ? 'landscape' : 'portrait';
  }

  function setBootProgress(pct, title, sub) {
    S.lastProgress = Math.max(S.lastProgress, Math.min(98, pct));
    bootBar.style.width = S.lastProgress.toFixed(0) + '%';
    if (title) bootTitle.textContent = title;
    if (sub !== undefined) bootSub.textContent = sub;
  }

  function showBootOverlay() {
    bootRetry.style.display = 'none';
    bootOverlay.classList.remove('hidden');
  }

  function showBootError(title, detail) {
    S.phase = 'error';
    S.lastError = String(detail || title || '启动失败');
    bootOverlay.classList.remove('hidden');
    bootBar.style.width = '100%';
    bootBar.style.background = '#ff453a';
    bootTitle.textContent = title || '无法连接模拟器';
    bootSub.textContent = String(detail || '');
    bootRetry.style.display = 'inline-block';
    reportStateSoon();
  }

  let pillTimer = null;
  function showPill(text, ms) {
    statusPill.textContent = text;
    statusPill.style.display = 'block';
    if (pillTimer) clearTimeout(pillTimer);
    pillTimer = setTimeout(hidePill, ms || 2400);
  }
  function hidePill() {
    statusPill.style.display = 'none';
  }

  function markLive() {
    const isMjpegFrame = player.mode === 'mjpeg' && player.img && player.img.complete && player.img.naturalWidth > 0;
    if (!player.firstFrameRendered && !isMjpegFrame && S.phase !== 'live') return;
    if (S.phase === 'error' && !(player.firstFrameRendered || isMjpegFrame)) return;
    if (player.firstFrameRendered || isMjpegFrame) {
      S.phase = 'live';
      S.connected = true;
      S.lastError = '';
      S.liveShown = true;
      bootBar.style.background = '#f5f5f7';
      if (!bootOverlay.classList.contains('hidden')) {
        setBootProgress(100, DEV_NAME, '');
        bootOverlay.classList.add('hidden');
      }
      hidePill();
      reportStateSoon();
    }
  }

  window.addEventListener('resize', () => {
    setTimeout(() => player.fit(), 50);
  });

  if (player.img) {
    player.img.addEventListener('load', () => {
      if (player.mode === 'mjpeg' && player.img.naturalWidth > 0) {
        S.lastVideoW = player.img.naturalWidth;
        S.lastVideoH = player.img.naturalHeight;
        handleVideoAspect(S.lastVideoW, S.lastVideoH);
        markLive();
      }
    });
  }

  // ---------------- RPC / tools helpers ----------------
  function enc(s) { return encodeURIComponent(String(s)); }

  function isMissingLike(r) {
    if (!r || typeof r !== 'object') return true;
    if (r.__httpStatus === 404 || r.__httpStatus === 405 || r.status === 404) return true;
    const code = String(r.error || r.code || r.message || '').toLowerCase();
    return code.includes('not found') || code.includes('404') || code.includes('unknown route') || code.includes('no such');
  }

  function rpcOk(r) {
    if (X.isRpcSuccess) return X.isRpcSuccess(r);
    if (!r || typeof r !== 'object') return false;
    if (r.ok === false || r.error) return false;
    return true;
  }

  async function callToolOnce(toolName, params) {
    const p = Object.assign({}, params || {});
    const bodies = [
      { path: '/devices/' + enc(UDID) + '/tool', body: Object.assign({}, p, { tool: toolName, name: toolName, args: p, params: p }) },
      { path: '/tool', body: Object.assign({}, p, { device: UDID, udid: UDID, tool: toolName, name: toolName, args: p, params: p }) },
      { path: '/devices/' + enc(UDID) + '/tools/' + enc(toolName), body: p },
    ];
    let lastMissing = null;
    for (const a of bodies) {
      const r = await X.apiRpc('POST', a.path, a.body);
      if (isMissingLike(r)) { lastMissing = r; continue; }
      return r;
    }
    const direct = await X.apiRpc('POST', '/devices/' + enc(UDID) + '/' + enc(toolName), p);
    if (isMissingLike(direct) && lastMissing) return lastMissing;
    return direct;
  }

  async function callTool(toolNames, params) {
    const names = Array.isArray(toolNames) ? toolNames : [toolNames];
    let last = { ok: false, error: '工具调用失败' };
    for (const n of names) {
      if (!n) continue;
      last = await callToolOnce(n, params);
      if (rpcOk(last)) return last;
      if (!isMissingLike(last)) return last;
    }
    return last;
  }

  async function postHwInput(payload) {
    if (S.tunnel && S.tunnel.url) {
      try {
        const u = String(S.tunnel.url).replace(/\/+$/, '') + '/devices/' + enc(UDID) + '/input?token=' + enc(S.tunnel.token || '');
        const ctrl = new AbortController();
        const tm = setTimeout(() => ctrl.abort(), 6000);
        const res = await fetch(u, {
          method: 'POST',
          headers: { 'Content-Type': 'text/plain;charset=UTF-8' },
          body: JSON.stringify(payload),
          signal: ctrl.signal,
        });
        clearTimeout(tm);
        if (res.ok) return true;
      } catch (_) {}
    }
    try {
      const r = await X.apiRpc('POST', '/devices/' + enc(UDID) + '/input', payload);
      return rpcOk(r);
    } catch (_) {
      return false;
    }
  }

  async function sendButtonRaw(button, extra) {
    if (sender && sender.url && sender.udid) {
      try {
        const ok = await sender.sendButton(button, extra || {});
        if (ok) return { ok: true, via: 'sender' };
      } catch (_) {}
    }
    const ok = await postHwInput(Object.assign({ type: 'button', button: String(button) }, extra || {}));
    return { ok };
  }

  async function pressButton(button, toolNames, label) {
    flashActionBtn(button);
    const r = await sendButtonRaw(button);
    if (r && r.ok) return r;
    if (toolNames && toolNames.length) {
      const t = await callTool(toolNames, { udid: UDID, button });
      if (rpcOk(t)) return { ok: true, via: 'tool' };
    }
    showPill((label || button) + ' 发送失败', 2200);
    return { ok: false };
  }

  function flashActionBtn(which) {
    const id = which === 'home' ? 'btn-home' : which === 'multitask' ? 'btn-multitask' : which === 'shot' ? 'btn-shot' : '';
    if (!id) return;
    const el = $(id);
    if (!el) return;
    el.classList.add('active');
    setTimeout(() => el.classList.remove('active'), 180);
  }

  function doHome() {
    return pressButton('home', ['home', 'press_home'], 'Home');
  }
  function doLock() {
    return pressButton('lock', ['lock', 'power'], '锁屏').then(async (r) => {
      if (!r.ok) {
        const r2 = await sendButtonRaw('side_button');
        if (r2.ok) return { ok: true };
      }
      return r;
    });
  }
  function doMultitask() {
    return pressButton('app_switcher', ['app_switcher', 'multitask'], '多任务');
  }

  async function doScreenshot() {
    flashActionBtn('shot');
    try {
      const res = await fetch('/api/sim/windows', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'screenshot', udid: UDID, name: DEV_NAME }),
      });
      const j = await res.json();
      if (j && j.ok && j.path) {
        shotImg.src = '/api/raw-file?path=' + encodeURIComponent(j.path) + '&t=' + Date.now();
        shotCard.dataset.path = j.path;
        shotCard.style.display = 'block';
        shotCard.style.opacity = '1';
        clearTimeout(shotCard._hideTimer);
        shotCard._hideTimer = setTimeout(() => {
          shotCard.style.opacity = '0';
          setTimeout(() => { shotCard.style.display = 'none'; }, 320);
        }, 4500);
        return { ok: true, path: j.path };
      }
      showPill('截屏失败：' + ((j && j.error) || '未知错误'), 3000);
      return { ok: false, error: j && j.error };
    } catch (e) {
      showPill('截屏异常：' + (e.message || e), 3000);
      return { ok: false, error: String(e) };
    }
  }

  async function doShake() {
    const t = await callTool(['shake', 'shake_gesture'], { udid: UDID });
    if (rpcOk(t)) { showPill('已摇动设备'); return { ok: true }; }
    const b = await sendButtonRaw('shake');
    showPill(b.ok ? '已摇动设备' : '摇一摇不可用');
    return b;
  }

  async function doToggleAppearance() {
    const next = S.appearance === 'dark' ? 'light' : 'dark';
    const t = await callTool(['appearance'], { appearance: next, style: next, mode: next, value: next, udid: UDID });
    if (rpcOk(t)) {
      S.appearance = next;
      showPill(next === 'dark' ? '已切换为深色外观' : '已切换为浅色外观');
      return { ok: true, appearance: next };
    }
    const r = await X.apiRpc('POST', '/devices/' + enc(UDID) + '/appearance', { appearance: next, style: next });
    if (rpcOk(r)) { S.appearance = next; return { ok: true, appearance: next }; }
    showPill('外观切换失败', 2200);
    return { ok: false };
  }

  async function doToggleKeyboard() {
    const r = await sendButtonRaw('keyboard');
    if (!r.ok) {
      const t = await callTool(['toggle_keyboard', 'keyboard'], { udid: UDID });
      if (!rpcOk(t)) { showPill('软件键盘切换失败'); return { ok: false }; }
    }
    return { ok: true };
  }

  async function doVolume(which) {
    const btn = which === 'up' ? 'volume_up' : 'volume_down';
    return pressButton(btn, [btn], '音量');
  }

  async function rotate(orientation) {
    if (S.rotationBusy) return { ok: false, error: 'busy' };
    S.rotationBusy = true;
    const val = String(orientation || 'portrait');
    try {
      let r = await X.apiRpc('POST', '/devices/' + enc(UDID) + '/rotate', { orientation: val, rotation: val, value: val, direction: val });
      if (!rpcOk(r)) {
        r = await callTool(['rotate', 'orientation'], { orientation: val, rotation: val, value: val, direction: val, udid: UDID });
      }
      const ok = rpcOk(r);
      if (ok) {
        S.orientation = val;
        showPill('已旋转：' + ({ portrait: '竖屏', portrait_upside_down: '倒置', landscape_left: '向左横屏', landscape_right: '向右横屏' }[val] || val), 1500);
        reportStateSoon();
      } else {
        showPill('旋转失败：' + ((r && r.error) || ''), 2400);
      }
      return { ok, data: r };
    } finally {
      setTimeout(() => { S.rotationBusy = false; }, 450);
    }
  }

  // ---------------- Window sizing / placement ----------------
  const CHROME_H = 56;
  function screenHeightPresets() {
    const avail = Math.max(420, window.screen.availHeight || 900);
    const large = Math.min(920, Math.max(680, avail - 80));
    const mid = Math.min(780, Math.max(620, avail - 120));
    const compact = Math.min(580, Math.max(500, Math.round(avail * 0.64)));
    return [compact, mid, large];
  }

  function setSizePreset(idx) {
    const presets = screenHeightPresets();
    const n = presets.length;
    S.sizePresetIdx = ((Number(idx) % n) + n) % n;
    const sh = presets[S.sizePresetIdx];
    const ww = Math.round(sh * S.currentAspect);
    const wh = Math.round(CHROME_H + sh);
    ipcSend('size:' + ww + 'x' + wh);
    setTimeout(() => player.fit(), 120);
    setTimeout(() => player.fit(), 320);
    showPill(['紧凑尺寸', '标准尺寸', '大尺寸'][S.sizePresetIdx] || '已调整尺寸', 1300);
    return { ok: true, screenHeight: sh };
  }

  function cycleSizePreset() {
    return setSizePreset(S.sizePresetIdx + 1);
  }

  function setAlwaysOnTop(v) {
    alwaysOnTop = !!v;
    ipcSend('always_on_top:' + (alwaysOnTop ? '1' : '0'));
    reportStateSoon();
    return alwaysOnTop;
  }

  function closeWindow() {
    try { player.stop(); } catch (_) {}
    ipcSend('close');
  }

  function shutdownDeviceAndClose() {
    closeModal();
    S.phase = 'booting';
    setBootProgress(20, '正在关闭模拟器…', DEV_NAME);
    showBootOverlay();
    fetch('/api/sim/destination/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'shutdown', udid: UDID }),
    }).catch(() => {}).finally(() => {
      setTimeout(closeWindow, 650);
    });
  }

  // ---------------- Modal & context menu ----------------
  function openShutdownModal() {
    $('modal-title').textContent = '关闭「' + DEV_NAME + '」？';
    $('modal-body').textContent = '关闭窗口不会终止模拟器；若关机，下次选中或打开时会自动重新启动。';
    modalMask.classList.add('open');
  }
  function closeModal() { modalMask.classList.remove('open'); }

  $('modal-ok').addEventListener('click', shutdownDeviceAndClose);
  $('modal-only-close').addEventListener('click', () => { closeModal(); closeWindow(); });
  $('modal-cancel').addEventListener('click', closeModal);
  modalMask.addEventListener('mousedown', (e) => { if (e.target === modalMask) closeModal(); });

  let menuItemsModel = [];
  function openContextMenu(x, y) {
    const presets = screenHeightPresets();
    const rows = [
      { header: 'Device' },
      { label: 'Home', sc: 'Ctrl+Shift+H', run: doHome },
      { label: '锁定屏幕 (Lock)', sc: 'Ctrl+L', run: doLock },
      { label: '多任务 (App Switcher)', sc: 'Ctrl+M', run: doMultitask },
      { sep: true },
      { label: '向左旋转', sc: 'Ctrl+←', run: () => rotate('landscape_left') },
      { label: '向右旋转', sc: 'Ctrl+→', run: () => rotate('landscape_right') },
      { label: '恢复竖屏', sc: 'Ctrl+↑', run: () => rotate('portrait') },
      { label: '横屏倒置', sc: 'Ctrl+↓', run: () => rotate('portrait_upside_down') },
      { sep: true },
      { label: S.appearance === 'dark' ? '切换为浅色外观' : '切换为深色外观', run: doToggleAppearance },
      { label: '摇动设备 (Shake)', run: doShake },
      { label: '切换软件键盘', sc: 'Ctrl+K', run: doToggleKeyboard },
      { label: '音量 +', sc: 'Ctrl+↑ (Alt)', run: () => doVolume('up') },
      { label: '音量 -', sc: 'Ctrl+↓ (Alt)', run: () => doVolume('down') },
      { sep: true },
      { header: '窗口' },
      { label: '始终置顶', checked: alwaysOnTop, sc: 'Ctrl+T', run: () => { setAlwaysOnTop(!alwaysOnTop); showPill(alwaysOnTop ? '已开启始终置顶' : '已取消始终置顶'); } },
      { label: '紧凑窗口', checked: S.sizePresetIdx === 0, run: () => setSizePreset(0) },
      { label: '标准窗口', checked: S.sizePresetIdx === 1, run: () => setSizePreset(1) },
      { label: '大尺寸窗口', checked: S.sizePresetIdx === 2, run: () => setSizePreset(2) },
      { sep: true },
      { label: '重新连接画面', sc: 'Ctrl+R', run: () => reconnectStream(true) },
      { label: '截屏保存到桌面', sc: 'Ctrl+S', run: doScreenshot },
      { label: '关机模拟器并关闭窗口…', danger: true, run: openShutdownModal },
      { label: '关闭窗口（保留运行）', sc: 'Alt+F4', run: closeWindow },
    ];
    void presets;
    ctxMenu.innerHTML = '';
    menuItemsModel = [];
    for (const r of rows) {
      if (r.sep) {
        const s = document.createElement('div');
        s.className = 'cm-sep';
        ctxMenu.appendChild(s);
        continue;
      }
      if (r.header) {
        const h = document.createElement('div');
        h.className = 'cm-hdr';
        h.textContent = r.header;
        ctxMenu.appendChild(h);
        continue;
      }
      const it = document.createElement('div');
      it.className = 'cm-item';
      it.innerHTML = '<span class="cm-check">' + (r.checked ? '✓' : '') + '</span>' +
        '<span class="cm-label"></span><span class="cm-sc"></span>';
      it.querySelector('.cm-label').textContent = r.label;
      it.querySelector('.cm-sc').textContent = r.sc || '';
      it.addEventListener('click', (e) => {
        e.stopPropagation();
        closeContextMenu();
        try { r.run(); } catch (err) { showPill(String(err.message || err)); }
      });
      ctxMenu.appendChild(it);
    }
    ctxMenu.classList.add('open');
    const rect = ctxMenu.getBoundingClientRect();
    const px = Math.max(6, Math.min(x, window.innerWidth - rect.width - 8));
    const py = Math.max(6, Math.min(y, window.innerHeight - rect.height - 8));
    ctxMenu.style.left = px + 'px';
    ctxMenu.style.top = py + 'px';
  }
  function closeContextMenu() { ctxMenu.classList.remove('open'); }

  document.addEventListener('mousedown', (e) => {
    if (ctxMenu.classList.contains('open') && !ctxMenu.contains(e.target)) closeContextMenu();
  }, true);
  window.addEventListener('blur', () => { closeContextMenu(); closeModal(); });
  screenWrap.addEventListener('contextmenu', (e) => { e.preventDefault(); openContextMenu(e.clientX, e.clientY); });
  titlebar.addEventListener('contextmenu', (e) => { e.preventDefault(); if (!e.target.closest('button')) openContextMenu(e.clientX, e.clientY); });
  $('btn-more').addEventListener('click', (e) => {
    e.stopPropagation();
    if (ctxMenu.classList.contains('open')) { closeContextMenu(); return; }
    const r = $('btn-more').getBoundingClientRect();
    openContextMenu(r.right - 260, r.bottom + 4);
  });

  // ---------------- Window controls ----------------
  $('btn-close').addEventListener('click', (e) => { e.stopPropagation(); closeWindow(); });
  $('btn-min').addEventListener('click', (e) => { e.stopPropagation(); ipcSend('minimize'); });
  $('btn-zoom').addEventListener('click', (e) => { e.stopPropagation(); cycleSizePreset(); });
  $('btn-home').addEventListener('click', (e) => { e.stopPropagation(); doHome(); });
  $('btn-shot').addEventListener('click', (e) => { e.stopPropagation(); doScreenshot(); });
  $('btn-multitask').addEventListener('click', (e) => { e.stopPropagation(); doMultitask(); });
  $('shot-open').addEventListener('click', (e) => {
    e.stopPropagation();
    const p = shotCard.dataset.path;
    if (p) fetch('/api/sim/windows', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'reveal', path: p }),
    }).catch(() => {});
  });
  shotImg.addEventListener('click', (e) => {
    e.stopPropagation();
    shotCard.style.display = 'none';
  });

  // Drag region (frameless host window move without modal loop eating clicks)
  let dragPending = null;
  titlebar.addEventListener('mousedown', (e) => {
    if (e.button !== 0 || e.target.closest('button') || e.target.closest('#btn-more')) return;
    dragPending = { x: e.screenX, y: e.screenY };
  });
  document.addEventListener('mousemove', (e) => {
    if (!dragPending) return;
    if (Math.abs(e.screenX - dragPending.x) >= 4 || Math.abs(e.screenY - dragPending.y) >= 4) {
      dragPending = null;
      ipcSend('drag_window');
    }
  });
  document.addEventListener('mouseup', () => { dragPending = null; });
  titleBlock.addEventListener('dblclick', (e) => { if (!e.target.closest('button')) cycleSizePreset(); });

  document.querySelectorAll('[data-resize]').forEach((el) => {
    el.addEventListener('mousedown', (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      const dir = el.getAttribute('data-resize');
      if (dir) ipcSend('resize:' + dir);
    });
  });

  // ---------------- Touch input ----------------
  function pointToNorm(e) {
    const r = player.getVideoRect ? player.getVideoRect() : player.box.getBoundingClientRect();
    if (!r || !r.width || !r.height) return null;
    const x = (e.clientX - r.left) / r.width;
    const y = (e.clientY - r.top) / r.height;
    return { x, y, inBounds: x >= -0.02 && x <= 1.02 && y >= -0.02 && y <= 1.02 };
  }

  screenWrap.addEventListener('pointerdown', (e) => {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    if (ctxMenu.classList.contains('open')) closeContextMenu();
    screenWrap.focus({ preventScroll: true });
    const p = pointToNorm(e);
    if (!p || !p.inBounds) return;
    e.preventDefault();
    try { screenWrap.setPointerCapture(e.pointerId); } catch (_) {}
    touch.down(e.pointerId, p.x, p.y, { altKey: e.altKey });
  });

  screenWrap.addEventListener('pointermove', (e) => {
    if (!touch.activePointers.has(e.pointerId)) return;
    const p = pointToNorm(e);
    if (!p) return;
    const cx = Math.max(0, Math.min(1, p.x)), cy = Math.max(0, Math.min(1, p.y));
    if (e.pointerType === 'mouse' && !(e.buttons & 1)) {
      touch.up(e.pointerId, cx, cy);
      return;
    }
    touch.move(e.pointerId, cx, cy);
  });

  const endPointer = (e) => {
    if (!touch.activePointers.has(e.pointerId)) return;
    const p = e.type === 'pointercancel' ? null : pointToNorm(e);
    const cx = p ? Math.max(0, Math.min(1, p.x)) : undefined;
    const cy = p ? Math.max(0, Math.min(1, p.y)) : undefined;
    touch.up(e.pointerId, cx, cy);
  };
  screenWrap.addEventListener('pointerup', endPointer);
  screenWrap.addEventListener('pointercancel', endPointer);
  screenWrap.addEventListener('lostpointercapture', endPointer);

  let wheelAccX = 0, wheelAccY = 0, wheelTimer = null, wheelPos = null;
  screenWrap.addEventListener('wheel', (e) => {
    e.preventDefault();
    const unit = e.deltaMode === 1 ? 40 : e.deltaMode === 2 ? 400 : 1;
    wheelAccX += (Number(e.deltaX) || 0) * unit;
    wheelAccY += (Number(e.deltaY) || 0) * unit;
    const p = pointToNorm(e);
    if (p) wheelPos = { x: Math.max(0, Math.min(1, p.x)), y: Math.max(0, Math.min(1, p.y)) };
    if (!wheelTimer) {
      wheelTimer = setTimeout(() => {
        wheelTimer = null;
        const dx = wheelAccX, dy = wheelAccY, pos = wheelPos;
        wheelAccX = 0; wheelAccY = 0; wheelPos = null;
        if (sender.url) sender.sendScroll(dx, dy, pos ? pos.x : undefined, pos ? pos.y : undefined);
        else postHwInput({ type: 'scroll', dx, dy });
      }, 16);
    }
  }, { passive: false });

  window.addEventListener('keydown', (e) => {
    const key = e.key;
    const lower = (key || '').toLowerCase();
    let handled = true;
    if (e.ctrlKey && !e.altKey) {
      if (e.shiftKey && lower === 'h') doHome();
      else if (lower === 'l' && !e.shiftKey) doLock();
      else if (lower === 'm' && !e.shiftKey) doMultitask();
      else if (lower === 's' && !e.shiftKey) doScreenshot();
      else if (lower === 't' && !e.shiftKey) setAlwaysOnTop(!alwaysOnTop);
      else if (lower === 'k' && !e.shiftKey) doToggleKeyboard();
      else if (lower === 'r' && !e.shiftKey) reconnectStream(true);
      else if (key === 'ArrowLeft') rotate('landscape_left');
      else if (key === 'ArrowRight') rotate('landscape_right');
      else if (key === 'ArrowUp') rotate('portrait');
      else if (key === 'ArrowDown') rotate('portrait_upside_down');
      else handled = false;
    } else if (e.altKey && !e.ctrlKey) {
      if (key === 'ArrowUp') doVolume('up');
      else if (key === 'ArrowDown') doVolume('down');
      else handled = false;
    } else {
      handled = false;
    }

    if (handled) {
      e.preventDefault();
      e.stopPropagation();
      return;
    }
    if (key === 'Escape') {
      if (ctxMenu.classList.contains('open')) { closeContextMenu(); e.preventDefault(); return; }
      if (modalMask.classList.contains('open')) { closeModal(); e.preventDefault(); return; }
    }
    if (e.ctrlKey || e.metaKey || e.altKey || e.isComposing || e.keyCode === 229) return;
    if (ctxMenu.classList.contains('open') || modalMask.classList.contains('open')) return;
    if (kb.keyDown(e)) e.preventDefault();
  }, true);

  window.addEventListener('keyup', (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    kb.keyUp(e);
  }, true);

  window.addEventListener('compositionend', (e) => {
    if (e.data && !ctxMenu.classList.contains('open') && !modalMask.classList.contains('open')) {
      sender.sendText(e.data).catch(() => {});
    }
  });
  window.addEventListener('paste', (e) => {
    const t = e.clipboardData && e.clipboardData.getData('text');
    if (t) {
      e.preventDefault();
      sender.sendText(t).catch(() => {});
    }
  });

  window.addEventListener('blur', () => {
    try { kb.releaseAll(); } catch (_) {}
    try { touch.releaseAll(); } catch (_) {}
  });

  window.addEventListener('resize', () => { player.fit(); });

  // ---------------- Boot & streaming lifecycle ----------------
  function deviceIsBooted(d) {
    if (!d) return false;
    const st = String(d.state || d.status || '').toLowerCase();
    return st === 'booted' || d.stateNumber === 3 || d.state_number === 3;
  }

  async function fetchDeviceRecord() {
    try {
      const r = await X.apiRpc('GET', '/devices');
      const payload = X.unwrapPayload ? X.unwrapPayload(r) : r;
      let list = [];
      if (Array.isArray(payload)) list = payload;
      else if (payload && Array.isArray(payload.devices)) list = payload.devices;
      else if (r && Array.isArray(r.devices)) list = r.devices;
      for (const d of list) {
        const du = String(d.udid || d.UDID || d.id || '').toUpperCase();
        if (du === UDID.toUpperCase()) return d;
      }
    } catch (_) {}
    return null;
  }

  async function ensureTunnel() {
    const r = await X.ensure();
    if (!r || r.ok === false || !r.data || !r.data.url) {
      throw new Error((r && r.data && r.data.error) || (r && r.error) || '模拟器服务隧道建立失败');
    }
    S.tunnel = { url: String(r.data.url).replace(/\/+$/, ''), token: r.data.token || '' };
    S.tunnelReady = true;
    sender.setTarget({ url: S.tunnel.url, token: S.tunnel.token, udid: UDID }, UDID);
    return S.tunnel;
  }

  function startStream(gen) {
    if (gen !== S.sessionGen || !S.tunnel) return;
    S.lastStreamStartAt = Date.now();
    S.lastFrameAdvanceAt = Date.now();
    S.lastFrameCount = 0;
    if (!S.liveShown) {
      setBootProgress(86, DEV_NAME, '正在连接实时画面…');
    } else {
      showPill('正在连接画面…', 4000);
    }
    sender.setTarget({ url: S.tunnel.url, token: S.tunnel.token, udid: UDID }, UDID);
    player.start({ url: S.tunnel.url, token: S.tunnel.token, udid: UDID }).catch((e) => {
      if (gen !== S.sessionGen) return;
      S.lastError = (e && e.message) || String(e);
      if (!S.liveShown) bootSub.textContent = S.lastError;
    });
  }

  async function reconnectStream(userInitiated) {
    const gen = ++S.sessionGen;
    S.lastReconnectAt = Date.now();
    if (S.tunnel && !userInitiated) {
      startStream(gen);
      ensureTunnel().catch(() => {});
      return { ok: true };
    }
    try {
      await ensureTunnel();
    } catch (e) {
      S.lastError = (e && e.message) || String(e);
      if (gen !== S.sessionGen) return { ok: false };
      if (!S.tunnel || !S.tunnelReady) return startSession(true);
    }
    if (gen !== S.sessionGen) return { ok: false };
    startStream(gen);
    return { ok: true };
  }

  async function handleStreamStall(reason) {
    const now = Date.now();
    if (S.stallRecovering) return { ok: false, error: 'recovering' };
    if (now - (S.lastStallAt || 0) < 2500) return { ok: false, error: 'throttled' };
    S.stallRecovering = true;
    S.lastStallAt = now;
    S.stallCount = (S.stallCount || 0) + 1;
    S.lastReconnectAt = now;
    try {
      if (S.liveShown) showPill('正在恢复模拟器画面…', 2000);
      if (S.tunnel) {
        const gen = ++S.sessionGen;
        startStream(gen);
        scheduleFirstFrameWatchdog(gen);
        reportStateSoon();
        ensureTunnel().then(() => {
          if (gen === S.sessionGen && S.player && S.player.running && !S.player.avccLive && S.player.mode === 'mjpeg' && typeof S.player._attemptAvccUpgrade === 'function') {
            S.player._attemptAvccUpgrade();
          }
        }).catch(() => {});
        return { ok: true, reason: reason || '' };
      }
      await ensureTunnel();
      const gen = ++S.sessionGen;
      startStream(gen);
      scheduleFirstFrameWatchdog(gen);
      reportStateSoon();
      return { ok: true, reason: reason || '' };
    } catch (e) {
      S.lastError = (e && e.message) || String(e);
      if (!S.liveShown) showBootError('无法连接模拟器服务', S.lastError);
      return { ok: false, error: S.lastError };
    } finally {
      S.stallRecovering = false;
    }
  }

  async function startSession(isRetry) {
    const gen = ++S.sessionGen;
    S.lastError = '';
    if (isRetry || S.phase === 'error') S.liveShown = false;
    bootBar.style.background = '#f5f5f7';
    bootBar.style.width = '8%';
    S.lastProgress = 8;
    showBootOverlay();
    S.phase = 'tunnel';
    setBootProgress(12, '正在准备模拟器通道…', DEV_NAME);

    try {
      await ensureTunnel();
    } catch (e) {
      showBootError('无法连接模拟器服务', (e && e.message) || String(e));
      return { ok: false, error: S.lastError };
    }
    if (gen !== S.sessionGen) return { ok: false };

    setBootProgress(24, '正在检查 ' + DEV_NAME + '…', OS_TEXT);
    const dev = await fetchDeviceRecord();
    if (gen !== S.sessionGen) return { ok: false };
    S.deviceState = dev ? String(dev.state || '') : 'unknown';

    if (dev && deviceIsBooted(dev)) {
      S.phase = 'live';
      setBootProgress(82, DEV_NAME, '设备已启动，正在连接视频流…');
      startStream(gen);
      scheduleFirstFrameWatchdog(gen);
      return { ok: true, booted: true };
    }

    S.phase = 'booting';
    S.bootStartedAt = Date.now();
    setBootProgress(30, '正在启动 ' + DEV_NAME + '…', OS_TEXT + ' · 首次启动约需 30–60 秒');
    requestBootOnServer(gen);

    const deadline = Date.now() + 165000;
    while (Date.now() < deadline) {
      await sleep(1500);
      if (gen !== S.sessionGen) return { ok: false };
      const d = await fetchDeviceRecord();
      if (d) {
        S.deviceState = String(d.state || '');
        if (deviceIsBooted(d)) {
          setBootProgress(78, DEV_NAME, '系统正在引导，即将显示画面…');
          startStream(gen);
          scheduleFirstFrameWatchdog(gen);
          return { ok: true, booted: true };
        }
      }
      const elapsed = (Date.now() - S.bootStartedAt) / 1000;
      const pct = 30 + Math.min(44, elapsed * 0.65);
      setBootProgress(pct, '正在启动 ' + DEV_NAME + '…', OS_TEXT + ' · 已等待 ' + Math.round(elapsed) + ' 秒');
    }
    showBootError('启动超时', '模拟器未能在预期时间内完成启动，可点击「重新连接」重试。');
    return { ok: false, error: 'boot timeout' };
  }

  function requestBootOnServer(gen) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 155000);
    fetch('/api/sim/destination/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'boot', udid: UDID, timeout_s: 120, open_window: false }),
      signal: ctrl.signal,
    }).then((r) => r.json()).then((j) => {
      clearTimeout(timer);
      if (gen !== S.sessionGen) return;
      if (j && j.ok === false) {
        const err = String(j.error || 'boot failed');
        // Another concurrent boot in progress is fine; poll loop will observe Booted.
        if (!/already|in progress|state/i.test(err) && S.phase === 'booting' && Date.now() - S.bootStartedAt < 15000) {
          // Double check real device state before surfacing error
          fetchDeviceRecord().then((d) => {
            if (d && deviceIsBooted(d)) return;
            if (S.phase === 'booting' && Date.now() - S.bootStartedAt < 25000) {
              // Keep polling a bit longer; simctl may still be bringing device up
            }
          });
        }
      }
    }).catch(() => { clearTimeout(timer); });
  }

  function scheduleFirstFrameWatchdog(gen) {
    let tries = 0;
    const timer = setInterval(() => {
      if (gen !== S.sessionGen || !player.running) { clearInterval(timer); return; }
      if (player.firstFrameRendered || (player.mode === 'mjpeg' && player.img && player.img.naturalWidth > 0)) {
        clearInterval(timer);
        return;
      }
      tries += 1;
      if (tries > 24) {
        clearInterval(timer);
        if (!S.liveShown) showBootError('视频流连接失败', S.lastError || '长时间未收到模拟器画面，请检查模拟器是否已正常启动。');
        return;
      }
      if (tries % 3 === 0 && Date.now() - S.lastStreamStartAt > 9000) {
        reconnectStream(false);
      }
    }, 3000);
  }

  function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

  // Periodic watchdog + client state reporting
  let lastReportAt = 0;
  let reportTimer = null;
  function reportStateSoon() {
    if (reportTimer) return;
    reportTimer = setTimeout(() => {
      reportTimer = null;
      sendReport();
    }, 350);
  }
  function sendReport() {
    lastReportAt = Date.now();
    const st = window.__XCSimWindow.getStatus();
    fetch('/api/sim/windows', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'report_state', udid: UDID, state: st }),
    }).catch(() => {});
  }
  setInterval(sendReport, 2000);

  setInterval(() => {
    if (!player.running) return;
    const fc = (player.framesRendered || 0) + (player.mjpegFramesRendered || 0);
    if (fc !== S.lastFrameCount) {
      S.lastFrameCount = fc;
      S.lastFrameAdvanceAt = Date.now();
    }
    if (S.liveShown && (player.avccLive || player.mode === 'mjpeg')) {
      const dataIdleMs = Date.now() - (player._lastDataAt || Date.now());
      if (dataIdleMs > 12000 && Date.now() - S.lastReconnectAt > 12000) {
        handleStreamStall('watchdog-no-data');
      }
    }
    if (S.phase === 'live' && player.firstFrameRendered) S.connected = true;
    else if (!player.firstFrameRendered) S.connected = !!(player.connected);
    markLive();
  }, 3000);

  window.__XCSimPlayer = player;
  window.__XCSimWindow = {
    getStatus() {
      const mjpegVisible = !!(player.img && player.img.style.display !== 'none' && player.img.complete && player.img.naturalWidth > 0);
      return {
        udid: UDID,
        name: DEV_NAME,
        osText: OS_TEXT,
        phase: S.phase,
        deviceState: S.deviceState,
        connected: !!(player.connected || (player.mode === 'mjpeg' && player.running)),
        playerConnected: !!player.connected,
        mode: player.mode,
        avccLive: !!player.avccLive,
        stallRecovering: !!S.stallRecovering,
        modeReason: player.reason || '',
        fps: Math.round((player.fps || S.fps || 0) * 10) / 10,
        videoW: player.videoW || S.lastVideoW || 0,
        videoH: player.videoH || S.lastVideoH || 0,
        firstFrameRendered: !!(player.firstFrameRendered || mjpegVisible),
        avccFirstFrame: !!player.avccLive,
        framesRendered: player.framesRendered || 0,
        framesDecoded: player.framesDecoded || 0,
        droppedFrames: player.droppedFrames || 0,
        decoderState: player.decoder ? player.decoder.state : 'none',
        decodeQueueSize: player.decoder ? player.decoder.decodeQueueSize : -1,
        sawKeyframe: !!player.sawKeyframe,
        pendingChunks: (player._pendingChunks || []).length,
        lastDataAgeMs: Date.now() - (player._lastDataAt || 0),
        codec: player.codec || '',
        liveShown: S.liveShown,
        bootOverlayVisible: !bootOverlay.classList.contains('hidden'),
        lastError: S.lastError,
        alwaysOnTop,
        orientation: S.orientation,
        currentAspect: S.currentAspect,
        tunnelReady: S.tunnelReady,
        wsConnected: !!(typeof sender !== "undefined" && sender && sender.wsConnected),
        sizePresetIdx: S.sizePresetIdx,
      };
    },
    doHome,
    doLock,
    doScreenshot,
    doMultitask,
    doShake,
    rotate,
    setSizePreset,
    cycleSizePreset,
    setAlwaysOnTop,
    reconnect: () => reconnectStream(true),
    closeWindow,
    shutdownDevice: shutdownDeviceAndClose,
    openMenu: openContextMenu,
  };

  (function initGpuCapture() {
    const gpBtn = $('btn-gpu-capture');
    const panel = $('gpu-panel');
    if (!gpBtn || !panel) return;
    const bidEl = $('gpu-bid');
    const udidEl = $('gpu-udid');
    const stEl = $('gpu-st');
    const msgEl = $('gpu-msg');
    const resActs = $('gpu-res-acts');
    const replayHint = $('gpu-replay-hint');
    const openBtn = $('gpu-open');
    const dlLink = $('gpu-dl');
    const launchBtn = $('gpu-launch');
    const histEl = $('gpu-hist');

    udidEl.textContent = UDID.slice(0, 8) + '…';
    udidEl.title = UDID;
    const isValidBid = (s) => typeof s === 'string' && !!s.trim() && s.indexOf('$(') < 0 && s.indexOf('${') < 0 && s.indexOf(' ') < 0;
    let savedBid = '';
    try { savedBid = localStorage.getItem('xc_gpu_bundle') || ''; } catch (_) {}
    if (!isValidBid(savedBid)) savedBid = '';
    const qsBid = String(qs.get('bundleId') || qs.get('bundle') || '').trim();
    let usedFallbackBid = false;
    if (isValidBid(qsBid)) {
      bidEl.value = qsBid;
    } else if (savedBid) {
      bidEl.value = savedBid.trim();
    } else {
      bidEl.value = 'com.xcross.canary1.iosmetal';
      usedFallbackBid = true;
    }
    let userEditedBid = false;
    bidEl.addEventListener('input', () => {
      userEditedBid = true;
      usedFallbackBid = false;
      const v = bidEl.value.trim();
      try { if (isValidBid(v)) localStorage.setItem('xc_gpu_bundle', v); } catch (_) {}
    });

    let lastPath = '';
    let busy = false;
    let statusInFlight = false;
    let pollTimer = null;
    let confirmUntil = 0;
    let lastStatus = null;

    async function gpReq(url, body, timeoutMs) {
      const ctrl = new AbortController();
      const tm = setTimeout(() => ctrl.abort(), timeoutMs || 60000);
      try {
        const opt = { signal: ctrl.signal, method: body ? 'POST' : 'GET' };
        if (body) { opt.headers = { 'Content-Type': 'application/json' }; opt.body = JSON.stringify(body); }
        const r = await fetch(url, opt);
        return await r.json().catch(() => ({ ok: false, error: 'HTTP ' + r.status }));
      } catch (e) {
        return { ok: false, error: (e && e.name === 'AbortError') ? '请求超时' : String((e && e.message) || e) };
      } finally { clearTimeout(tm); }
    }

    function setMsg(text, isErr) {
      msgEl.style.display = text ? '' : 'none';
      msgEl.style.color = isErr ? '#ff7a70' : '#8ee6ae';
      msgEl.textContent = text || '';
    }

    function renderGpStatus(r) {
      lastStatus = r;
      const h = (r && r.helper) || {};
      let txt = '';
      if (!r || !r.ok) txt = '状态异常：' + ((r && r.error) || '');
      else if (r.procError) txt = r.procError;
      else if (!r.proc) txt = '目标 App 未运行（点下方按钮以抓帧模式启动）';
      else if (r.proc.paused) txt = '⚠ App 停在调试器断点，无法抓帧。请先在调试器点 Continue，或点下方按钮重启为独立抓帧进程。';
      else if (r.injected && h.mainResponsive === false && !busy) txt = '⚠ App 主线程无响应（可能停在断点或后台），请先在调试器 Continue 或切回前台。';
      else if (r.injected && h.capturing) txt = '正在抓帧… ' + (h.doneFrames || 0) + '/' + (h.targetFrames || '-');
      else if (r.injected) txt = '✅ 原生抓帧会话就绪（PID ' + r.proc.pid + '）';
      else txt = '⚠ App 运行中但未接入原生抓帧会话，请点下方「以抓帧模式启动 App」。';
      stEl.textContent = txt;
      const canCap = !!(r && r.ok && r.injected && r.proc && !r.proc.paused && h.mainResponsive !== false && !h.capturing && !busy);
      ['gpu-cap-1', 'gpu-cap-3', 'gpu-cap-t'].forEach((id) => { $(id).disabled = !canCap; });
    }

    async function syncGpInstalledApps() {
      if (!UDID || userEditedBid) return;
      const r = await gpReq('/api/gpu/capture/apps?udid=' + encodeURIComponent(UDID), null, 20000);
      if (!r || !r.ok || !Array.isArray(r.apps) || !r.apps.length) return;
      const cur = bidEl.value.trim();
      const curApp = r.apps.find((a) => a.bundleId === cur);
      const activeCap = r.activeCaptureBundle ? r.apps.find((a) => a.bundleId === r.activeCaptureBundle) : null;
      const runningApp = r.apps.find((a) => a.running);
      if (!curApp || !isValidBid(cur) || (usedFallbackBid && !curApp.running && (activeCap || runningApp))) {
        const pick = activeCap || runningApp || r.apps[0];
        if (pick && pick.bundleId) {
          bidEl.value = pick.bundleId;
          usedFallbackBid = false;
          try { localStorage.setItem('xc_gpu_bundle', pick.bundleId); } catch (_) {}
        }
      }
    }

    async function refreshGpStatus() {
      if (!panel.classList.contains('open') || busy || statusInFlight) return;
      statusInFlight = true;
      try {
        const cur = bidEl.value.trim();
        const r = await gpReq('/api/gpu/capture/status?udid=' + encodeURIComponent(UDID) + '&bundle=' + encodeURIComponent(cur), null, 45000);
        if (r && r.ok && r.bundle && r.bundle !== cur && (!isValidBid(cur) || r.resolvedFrom === cur)) {
          bidEl.value = r.bundle;
          try { localStorage.setItem('xc_gpu_bundle', r.bundle); } catch (_) {}
        }
        renderGpStatus(r);
      } finally {
        statusInFlight = false;
      }
    }

    async function openInWindowsRdg(tracePath, view) {
      if (!tracePath) return;
      const r = await gpReq('/api/gpu/capture/open', { path: tracePath, view: view || 'rdg' }, 35000);
      if (r && r.ok) {
        if (r.mode === 'browser_fallback') {
          window.open(r.url || ('/rdg-window.html?standalone=1&view=' + encodeURIComponent(view || 'rdg') + '&trace=' + encodeURIComponent(tracePath)), '_blank');
        }
        setMsg(r.hint || '已在独立 Windows RDG 调试器窗口打开。', false);
      } else {
        setMsg('打开 RDG 调试器失败：' + ((r && r.error) || ''), true);
      }
    }

    async function refreshGpHist() {
      if (!panel.classList.contains('open')) return;
      const r = await gpReq('/api/gpu/capture/list', null, 45000);
      const items = (r && r.ok && Array.isArray(r.items)) ? r.items.slice(0, 3) : [];
      histEl.innerHTML = items.length ? items.map((it) => {
        const label = (it.name || '').replace(/\.gputrace$/, '');
        const short = label.length > 22 ? ('…' + label.slice(-21)) : label;
        const safePath = String(it.path || '').replace(/"/g, '&quot;');
        return '<div class="gp-hrow"><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:172px" title="' +
          String(it.name || '').replace(/"/g, '&quot;') + '">' + short + '</span>' +
          '<span style="display:flex;gap:8px;flex:0 0 auto">' +
          '<a href="#" data-rdg="' + safePath + '" style="color:#818cf8;font-weight:600;text-decoration:none">RDG</a>' +
          '<a href="/api/gpu/capture/download?path=' + encodeURIComponent(it.path) + '" download style="color:#3ea6ff;text-decoration:none">下载</a>' +
          '</span></div>';
      }).join('') : '<div style="color:#8a8c96">暂无</div>';
      histEl.querySelectorAll('[data-rdg]').forEach((a) => {
        a.addEventListener('click', (ev) => {
          ev.preventDefault();
          openInWindowsRdg(a.getAttribute('data-rdg') || '', 'rdg');
        });
      });
    }

    function showResult(entry) {
      lastPath = entry.path;
      resActs.style.display = '';
      replayHint.style.display = '';
      dlLink.href = '/api/gpu/capture/download?path=' + encodeURIComponent(entry.path);
    }

    async function runGpCapture(scope, count, seconds) {
      if (busy) return;
      busy = true;
      renderGpStatus(lastStatus || { ok: false });
      setMsg('正在抓帧… 请保持 App 在前台持续渲染（抓帧瞬间卡顿属正常现象）', false);
      const t0 = Date.now();
      const timeoutMs = scope === 'time' ? ((seconds + 70) * 1000) : 130000;
      const r = await gpReq('/api/gpu/capture/capture', { udid: UDID, bundleId: bidEl.value.trim(), scope, count, seconds }, timeoutMs);
      busy = false;
      const dt = ((Date.now() - t0) / 1000).toFixed(1);
      if (r && r.ok) {
        const mb = ((r.bytes || 0) / (1024 * 1024)).toFixed(1);
        showResult(r);
        setMsg('抓帧成功（耗时 ' + dt + 's）：' + mb + ' MB，文件 ' + (r.name || ''), false);
      } else {
        setMsg('抓帧未完成：' + ((r && r.error) || '未知错误'), true);
      }
      await refreshGpStatus();
      await refreshGpHist();
    }

    $('gpu-cap-1').addEventListener('click', () => runGpCapture('frame', 1, 1));
    $('gpu-cap-3').addEventListener('click', () => runGpCapture('frame', 3, 1));
    $('gpu-cap-t').addEventListener('click', () => runGpCapture('time', 1, 2));

    launchBtn.addEventListener('click', async () => {
      if (busy) return;
      const now = Date.now();
      if (lastStatus && lastStatus.proc && confirmUntil < now) {
        confirmUntil = now + 4000;
        launchBtn.textContent = '确认重启该 App？（4 秒内再点确认）';
        setTimeout(() => { confirmUntil = 0; launchBtn.textContent = '以抓帧模式启动 App'; }, 4100);
        return;
      }
      confirmUntil = 0;
      launchBtn.textContent = '以抓帧模式启动 App';
      busy = true;
      renderGpStatus(lastStatus || { ok: false });
      setMsg('正在以原生抓帧会话启动 App（约 30–45 秒）…', false);
      const r = await gpReq('/api/gpu/capture/launch', { udid: UDID, bundleId: bidEl.value.trim(), terminate: true }, 105000);
      busy = false;
      if (r && r.ok && r.bundle && r.bundle !== bidEl.value.trim()) {
        bidEl.value = r.bundle;
        try { localStorage.setItem('xc_gpu_bundle', r.bundle); } catch (_) {}
      }
      setMsg(r.ok ? '已启动并建立原生抓帧会话（PID ' + (r.pid || '-') + '）' : (r.error || '启动失败') + (r.hint ? ' ' + r.hint : ''), !r.ok);
      await refreshGpStatus();
    });

    openBtn.addEventListener('click', () => openInWindowsRdg(lastPath, 'rdg'));
    const openResBtn = $('gpu-open-res');
    if (openResBtn) openResBtn.addEventListener('click', () => openInWindowsRdg(lastPath, 'resources'));
    const revealWinBtn = $('gpu-reveal-win');
    if (revealWinBtn) {
      revealWinBtn.addEventListener('click', async () => {
        if (!lastPath) return;
        setMsg('正在同步到本地并在 Windows 资源管理器中定位…', false);
        const r = await gpReq('/api/gpu/capture/reveal-local', { path: lastPath }, 95000);
        setMsg(r && r.ok ? (r.hint || '已在 Windows 资源管理器中显示。') : ('打开本地目录失败：' + ((r && r.error) || '')), !(r && r.ok));
      });
    }

    gpBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      const open = !panel.classList.contains('open');
      panel.classList.toggle('open', open);
      gpBtn.classList.toggle('active', open);
      if (open) {
        syncGpInstalledApps().finally(() => refreshGpStatus());
        refreshGpHist();
      }
    });
    panel.addEventListener('click', (e) => e.stopPropagation());
    panel.addEventListener('mousedown', (e) => e.stopPropagation());
    document.addEventListener('click', (e) => {
      if (panel.classList.contains('open') && !panel.contains(e.target) && e.target !== gpBtn && !gpBtn.contains(e.target)) {
        panel.classList.remove('open');
        gpBtn.classList.remove('active');
      }
    });
    pollTimer = setInterval(() => { if (document.hidden === false) refreshGpStatus(); }, 3000);
  })();

  window.addEventListener('beforeunload', () => {
    try { player.stop(); kb.releaseAll(); touch.releaseAll(); } catch (_) {}
  });

  startSession(false);
})();
