/* XCodeCross IDE — iOS Simulator panel UI, input bridge, logs, AX inspector, grid, crashes */
(function () {
  'use strict';

  const STYLE_ID = 'xc-sim-style';
  const LS_PREFIX = 'xc.sim.';
  const ROTATIONS = ['portrait', 'landscape_right', 'portrait_upside_down', 'landscape_left'];
  const MAX_LOG_DOM = 2000;
  const DEFAULT_BUNDLE = 'com.xcodecross.hello';

  const CSS = [
    '.xcs-root{position:relative;display:flex;flex-direction:column;width:100%;height:100%;min-height:0;overflow:hidden;background:var(--bg-editor,#1f1f24);color:var(--text-primary,rgba(244,246,250,0.94));font-family:var(--font-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif);font-size:12px;box-sizing:border-box;user-select:none;}',
    '.xcs-root *,.xcs-root *::before,.xcs-root *::after{box-sizing:border-box;}',
    '.xcs-root button{font-family:inherit;}',
    '.xcs-root button:disabled,.xcs-root input:disabled,.xcs-root select:disabled,.xcs-root textarea:disabled{opacity:0.4;cursor:not-allowed!important;}',
    '.xcs-tb{display:flex;align-items:center;gap:4px;padding:5px 8px;border-bottom:1px solid var(--border-subtle,rgba(255,255,255,0.08));overflow-x:auto;overflow-y:hidden;white-space:nowrap;flex-shrink:0;min-height:35px;background:var(--bg-editor-chrome,rgba(30,30,36,0.96));}',
    '.xcs-root ::-webkit-scrollbar{width:10px;height:10px;background:transparent;}',
    '.xcs-root ::-webkit-scrollbar-thumb{background-color:rgba(255,255,255,0.24);background-clip:padding-box;border:2px solid transparent;border-radius:999px;}',
    '.xcs-root ::-webkit-scrollbar-track,.xcs-root ::-webkit-scrollbar-button,.xcs-root ::-webkit-scrollbar-corner{background:transparent;}',
    '.xcs-btn{display:inline-flex;align-items:center;justify-content:center;gap:4px;height:25px;padding:0 8px;border-radius:6px;border:1px solid var(--border-glass,rgba(255,255,255,0.12));background:var(--glass-pill,rgba(255,255,255,0.06));color:var(--text-primary,rgba(244,246,250,0.94));font-size:11.5px;line-height:1;cursor:pointer;white-space:nowrap;flex-shrink:0;transition:background 0.12s ease,border-color 0.12s ease;}',
    '.xcs-btn:hover:not(:disabled){background:var(--glass-pill-hover,rgba(255,255,255,0.12));}',
    '.xcs-btn.xcs-on{background:var(--accent-soft,rgba(10,132,255,0.24));border-color:rgba(10,132,255,0.7);color:#fff;}',
    '.xcs-btn.xcs-primary{background:var(--accent-grad,linear-gradient(180deg,#0a84ff,#0071e3));border-color:rgba(10,132,255,0.6);color:#fff;}',
    '.xcs-btn.xcs-rec{background:rgba(255,69,58,0.28);border-color:#ff453a;color:#fff;}',
    '.xcs-btn.xcs-sm{height:22px;padding:0 7px;font-size:11px;}',
    '.xcs-sel,.xcs-input,.xcs-ta{height:25px;border-radius:6px;border:1px solid var(--border-glass,rgba(255,255,255,0.12));background:rgba(0,0,0,0.26);color:var(--text-primary,rgba(244,246,250,0.94));font-size:11.5px;padding:0 7px;outline:none;font-family:inherit;}',
    '.xcs-sel{max-width:170px;}',
    '.xcs-input:focus,.xcs-sel:focus,.xcs-ta:focus{border-color:var(--accent,#0a84ff);}',
    '.xcs-ta{padding:5px 7px;height:auto;min-height:52px;resize:vertical;font-family:var(--font-mono,monospace);width:100%;user-select:text;}',
    '.xcs-lbl{color:var(--text-secondary,rgba(235,235,245,0.68));font-size:11.5px;display:inline-flex;align-items:center;gap:4px;cursor:pointer;}',
    '.xcs-sep{width:1px;height:18px;background:var(--border-glass,rgba(255,255,255,0.12));margin:0 3px;flex-shrink:0;}',
    '.xcs-spacer{flex:1 1 auto;min-width:6px;}',
    '.xcs-badges{display:inline-flex;align-items:center;gap:5px;flex-shrink:0;}',
    '.xcs-badge{font-family:var(--font-mono,Consolas,monospace);font-size:10.5px;padding:2px 7px;border-radius:999px;background:rgba(255,255,255,0.06);border:1px solid var(--border-glass,rgba(255,255,255,0.1));color:var(--text-secondary,rgba(235,235,245,0.75));white-space:nowrap;}',
    '.xcs-dot{width:7px;height:7px;border-radius:50%;display:inline-block;flex-shrink:0;background:#8e8e93;}',
    '.xcs-dot.xcs-on{background:#30d158;}',
    '.xcs-dot.xcs-busy{background:#ffd60a;}',
    '.xcs-dot.xcs-err{background:#ff453a;}',
    '.xcs-banner-wrap{flex-shrink:0;display:flex;flex-direction:column;}',
    '.xcs-banner{display:none;align-items:center;gap:8px;padding:6px 12px;font-size:12px;line-height:1.35;border-bottom:1px solid rgba(0,0,0,0.25);}',
    '.xcs-banner.xcs-protected{background:rgba(255,214,10,0.18);color:#ffd60a;border-bottom-color:rgba(255,214,10,0.4);font-weight:600;}',
    'body.theme-light .xcs-banner.xcs-protected{color:#7a5200;background:#fff3bf;}',
    '.xcs-banner.xcs-err{background:rgba(255,69,58,0.18);color:#ff6961;border-bottom-color:rgba(255,69,58,0.4);}',
    '.xcs-banner.xcs-crash{background:rgba(255,69,58,0.22);color:#ff8a80;cursor:pointer;}',
    '.xcs-banner.xcs-crash:hover{background:rgba(255,69,58,0.3);}',
    '.xcs-banner.xcs-dl{background:rgba(48,209,88,0.14);color:#32d74b;}',
    '.xcs-banner.xcs-dl a{color:#32d74b;font-weight:600;text-decoration:underline;}',
    '.xcs-banner a.xcs-link{color:#64d2ff;text-decoration:underline;cursor:pointer;}',
    '.xcs-toolbox{flex-shrink:0;max-height:44%;overflow-y:auto;display:none;border-bottom:1px solid var(--border-subtle,rgba(255,255,255,0.1));background:rgba(0,0,0,0.14);padding:8px 10px;flex-wrap:wrap;gap:8px;}',
    '.xcs-toolbox.open{display:flex;}',
    '.xcs-group{flex:1 1 300px;min-width:250px;border:1px solid var(--border-glass,rgba(255,255,255,0.1));border-radius:8px;background:rgba(255,255,255,0.025);padding:7px 9px;display:flex;flex-direction:column;gap:6px;}',
    '.xcs-group-title{font-size:11.5px;font-weight:600;color:var(--text-secondary,rgba(235,235,245,0.75));margin-bottom:2px;}',
    '.xcs-row{display:flex;align-items:center;gap:5px;flex-wrap:wrap;}',
    '.xcs-row .xcs-grow{flex:1 1 100px;min-width:80px;}',
    '.xcs-main{position:relative;flex:1 1 auto;min-height:0;display:flex;flex-direction:column;overflow:hidden;}',
    '.xcs-stage{position:relative;flex:1 1 auto;min-height:120px;overflow:hidden;background:radial-gradient(ellipse at center,#1b1e26 0%,#12141a 75%);outline:none;touch-action:none;}',
    '.xcs-stage.xcs-kb-on:focus{box-shadow:inset 0 0 0 1px rgba(10,132,255,0.45);}',
    '.xcs-player-wrap{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;overflow:hidden;}',
    '.xcs-corner-tag{position:absolute;left:10px;top:10px;z-index:15;pointer-events:none;font-size:10.5px;line-height:1.3;padding:3px 9px;border-radius:999px;background:rgba(14,16,22,0.78);border:1px solid rgba(255,255,255,0.15);color:rgba(242,245,255,0.92);max-width:calc(100% - 20px);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}',
    '.xcs-ax-layer{position:absolute;inset:0;pointer-events:none;overflow:hidden;}',
    '.xcs-ax-box{position:absolute;pointer-events:none;border:1.5px solid rgba(50,215,75,0.95);background:rgba(50,215,75,0.14);box-shadow:0 0 0 1px rgba(0,0,0,0.35);z-index:6;}',
    '.xcs-ax-box.xcs-hover{border-color:rgba(100,210,255,0.98);background:rgba(100,210,255,0.16);z-index:5;}',
    '.xcs-ax-lbl{position:absolute;left:0;bottom:calc(100% + 2px);font-family:var(--font-mono,monospace);font-size:10px;line-height:1.35;background:rgba(10,18,26,0.92);color:#a6f7c4;padding:2px 5px;border-radius:4px;white-space:nowrap;max-width:260px;overflow:hidden;text-overflow:ellipsis;border:1px solid rgba(50,215,75,0.35);}',
    '.xcs-ax-box.xcs-hover .xcs-ax-lbl{color:#9fe6ff;border-color:rgba(100,210,255,0.4);bottom:auto;top:calc(100% + 3px);}',
    '.xcs-tdot{position:absolute;width:30px;height:30px;margin-left:-15px;margin-top:-15px;border-radius:50%;background:rgba(10,132,255,0.26);border:2px solid rgba(100,210,255,0.9);box-shadow:0 0 10px rgba(10,132,255,0.35);pointer-events:none;z-index:12;transition:opacity 0.15s ease,transform 0.15s ease;opacity:1;}',
    '.xcs-tdot.xcs-out{opacity:0;transform:scale(1.35);}',
    '.xcs-ax-bar{position:absolute;left:50%;bottom:10px;transform:translateX(-50%);z-index:18;display:none;align-items:center;gap:8px;background:rgba(16,20,28,0.92);border:1px solid rgba(50,215,75,0.45);border-radius:8px;padding:5px 10px;max-width:calc(100% - 24px);color:#d8ffe4;font-size:11.5px;box-shadow:0 8px 24px rgba(0,0,0,0.4);}',
    '.xcs-sash{height:5px;flex-shrink:0;cursor:row-resize;background:var(--bg-editor-chrome,rgba(40,40,48,0.95));border-top:1px solid var(--border-subtle,rgba(255,255,255,0.08));border-bottom:1px solid var(--border-subtle,rgba(255,255,255,0.06));display:none;}',
    '.xcs-sash:hover{background:rgba(10,132,255,0.4);}',
    '.xcs-logs{flex-shrink:0;height:180px;min-height:100px;max-height:70%;display:none;flex-direction:column;overflow:hidden;background:rgba(10,11,15,0.55);}',
    '.xcs-log-head{display:flex;align-items:center;gap:6px;padding:4px 8px;border-bottom:1px solid var(--border-subtle,rgba(255,255,255,0.08));background:var(--bg-editor-chrome,rgba(28,28,34,0.95));flex-shrink:0;flex-wrap:wrap;}',
    '.xcs-log-list{flex:1 1 auto;overflow-y:auto;padding:4px 8px;font-family:var(--font-mono,Consolas,monospace);font-size:11px;line-height:1.45;user-select:text;color:var(--text-primary,rgba(235,235,245,0.9));}',
    '.xcs-log-line{white-space:pre-wrap;word-break:break-word;padding:1px 0;border-bottom:1px solid rgba(255,255,255,0.025);}',
    '.xcs-log-time{color:#8e8e93;margin-right:7px;}',
    '.xcs-log-proc{color:#64d2ff;margin-right:7px;}',
    '.xcs-log-lvl{display:inline-block;min-width:42px;text-align:center;border-radius:3px;padding:0 4px;margin-right:7px;font-size:10px;font-weight:600;}',
    '.xcs-grid{position:absolute;inset:0;z-index:20;display:none;grid-template-columns:repeat(2,minmax(0,1fr));grid-template-rows:repeat(2,minmax(0,1fr));gap:8px;padding:8px;background:#13151b;}',
    '.xcs-gcard{display:flex;flex-direction:column;min-height:0;min-width:0;border:1px solid var(--border-glass,rgba(255,255,255,0.12));border-radius:10px;overflow:hidden;background:#1b1e27;cursor:pointer;transition:border-color 0.15s ease;}',
    '.xcs-gcard:hover{border-color:rgba(10,132,255,0.65);}',
    '.xcs-gcard.xcs-empty{cursor:default;align-items:center;justify-content:center;color:#6e6e73;opacity:0.6;}',
    '.xcs-gcard:hover.xcs-empty{border-color:var(--border-glass,rgba(255,255,255,0.12));}',
    '.xcs-gcard-head{display:flex;align-items:center;justify-content:space-between;gap:6px;padding:6px 10px;font-size:11.5px;background:rgba(0,0,0,0.25);border-bottom:1px solid rgba(255,255,255,0.06);flex-shrink:0;}',
    '.xcs-gbody{flex:1 1 auto;min-height:0;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:4px;overflow:hidden;gap:4px;}',
    '.xcs-gbody img{max-width:100%;max-height:100%;object-fit:contain;flex:0 1 auto;min-height:0;}',
    '.xcs-modal-mask{position:absolute;inset:0;z-index:100;background:rgba(0,0,0,0.52);display:flex;align-items:center;justify-content:center;padding:20px;}',
    '.xcs-modal{width:min(780px,96%);max-height:90%;display:flex;flex-direction:column;background:var(--bg-editor,#1f1f24);border:1px solid var(--border-glass,rgba(255,255,255,0.16));border-radius:12px;box-shadow:0 24px 70px rgba(0,0,0,0.55);overflow:hidden;}',
    '.xcs-modal-head{display:flex;align-items:center;justify-content:space-between;padding:10px 14px;border-bottom:1px solid var(--border-subtle,rgba(255,255,255,0.1));font-weight:600;}',
    '.xcs-modal-body{padding:12px 14px;overflow-y:auto;font-size:12px;line-height:1.5;user-select:text;}',
    '.xcs-pre{margin:6px 0 10px;padding:8px 10px;border-radius:6px;background:rgba(0,0,0,0.32);border:1px solid rgba(255,255,255,0.08);font-family:var(--font-mono,Consolas,monospace);font-size:11px;line-height:1.45;white-space:pre-wrap;word-break:break-word;max-height:320px;overflow:auto;user-select:text;}',
    '.xcs-toasts{position:absolute;right:12px;bottom:14px;z-index:120;display:flex;flex-direction:column;align-items:flex-end;gap:6px;pointer-events:none;}',
    '.xcs-toast{max-width:420px;padding:7px 12px;border-radius:8px;font-size:12px;line-height:1.4;background:rgba(28,30,38,0.95);color:#f2f4f8;border:1px solid rgba(255,255,255,0.16);box-shadow:0 8px 24px rgba(0,0,0,0.4);pointer-events:auto;transition:opacity 0.2s ease;word-break:break-word;}',
    '.xcs-toast.xcs-err{border-color:rgba(255,69,58,0.7);background:rgba(64,22,24,0.96);color:#ffd2cf;}',
    '.xcs-toast.xcs-warn{border-color:rgba(255,214,10,0.6);background:rgba(62,50,12,0.96);color:#ffe699;}',
    '.xcs-toast.xcs-out{opacity:0;}',
    '.xcs-ins{display:flex;flex-direction:column;height:100%;min-height:0;width:100%;font-family:var(--font-ui,sans-serif);font-size:11.5px;color:var(--text-primary,rgba(244,246,250,0.94));}',
    '.xcs-ins *,.xcs-ins *::before,.xcs-ins *::after{box-sizing:border-box;}',
    '.xcs-ins-bar{display:flex;align-items:center;gap:5px;padding:6px;border-bottom:1px solid var(--border-subtle,rgba(255,255,255,0.08));flex-shrink:0;}',
    '.xcs-ins-tree{flex:1 1 auto;overflow:auto;min-height:80px;padding:3px 0;}',
    '.xcs-ins-row{display:flex;align-items:center;gap:4px;padding:2px 6px;cursor:pointer;white-space:nowrap;line-height:1.5;font-size:11.5px;}',
    '.xcs-ins-row:hover{background:rgba(10,132,255,0.12);}',
    '.xcs-ins-row.xcs-sel{background:rgba(10,132,255,0.24);}',
    '.xcs-ins-caret{width:12px;flex-shrink:0;text-align:center;color:var(--text-muted,#8e8e93);font-size:10px;}',
    '.xcs-ins-role{color:#64d2ff;font-family:var(--font-mono,monospace);}',
    '.xcs-ins-lbl{color:var(--text-secondary,rgba(235,235,245,0.78));overflow:hidden;text-overflow:ellipsis;}',
    '.xcs-ins-detail{flex-shrink:0;height:38%;min-height:120px;display:flex;flex-direction:column;border-top:1px solid var(--border-subtle,rgba(255,255,255,0.1));background:rgba(0,0,0,0.18);}',
    '.xcs-ins-detail-head{display:flex;align-items:center;justify-content:space-between;gap:6px;padding:5px 7px;flex-shrink:0;}',
    '.xcs-ins-pre{margin:0 7px 7px;max-height:none;flex:1 1 auto;overflow:auto;min-height:40px;}',
  ].join('\n');

  function injectStyles() {
    if (document.getElementById(STYLE_ID)) return;
    const st = document.createElement('style');
    st.id = STYLE_ID;
    st.textContent = CSS;
    (document.head || document.documentElement).appendChild(st);
  }

  function el(tag, props, parent) {
    const n = document.createElement(tag);
    if (props) {
      for (const k of Object.keys(props)) {
        const v = props[k];
        if (k === 'class') n.className = v;
        else if (k === 'text') n.textContent = v;
        else if (k === 'style' && v && typeof v === 'object') Object.assign(n.style, v);
        else if (k === 'dataset' && v) Object.assign(n.dataset, v);
        else if (k === 'value') n.value = v;
        else if (k === 'checked') n.checked = !!v;
        else if (k === 'disabled') n.disabled = !!v;
        else n.setAttribute(k, String(v));
      }
    }
    if (parent) parent.appendChild(n);
    return n;
  }

  function btn(label, cls, onClick, opts) {
    const b = el('button', { class: 'xcs-btn' + (cls ? ' ' + cls : ''), text: label, type: 'button' });
    if (opts) {
      if (opts.title) b.title = opts.title;
      if (opts.ctrl) b.dataset.simCtrl = '1';
      if (opts.view) b.dataset.view = opts.view;
      if (opts.role) b.dataset.role = opts.role;
    }
    if (onClick) on(b, 'click', onClick);
    return b;
  }

  function on(node, ev, handler, opts) {
    node.addEventListener(ev, function (event) {
      try {
        const r = handler(event);
        if (r && typeof r.catch === 'function') r.catch((err) => uiError(err));
      } catch (err) {
        uiError(err);
      }
    }, opts);
  }

  function lsGet(key, fallback) {
    try {
      const v = window.localStorage.getItem(LS_PREFIX + key);
      return v === null || v === undefined ? fallback : v;
    } catch (_) {
      return fallback;
    }
  }

  function lsSet(key, value) {
    try {
      if (value === undefined || value === null) window.localStorage.removeItem(LS_PREFIX + key);
      else window.localStorage.setItem(LS_PREFIX + key, String(value));
    } catch (_) {}
  }

  function formatJson(v, maxLen) {
    let s;
    try { s = JSON.stringify(v, null, 2); } catch (_) { s = String(v); }
    if (typeof s !== 'string') s = String(v);
    if (maxLen && s.length > maxLen) s = s.slice(0, maxLen) + '\n... (truncated)';
    return s;
  }

  function enc(s) {
    return encodeURIComponent(String(s || ''));
  }

  function isInputTarget(t) {
    if (!t || !t.tagName) return false;
    const tag = String(t.tagName).toUpperCase();
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || !!t.isContentEditable;
  }

  const S = {
    built: false,
    mounted: false,
    host: null,
    hostSaved: null,
    udid: '',
    deviceInfo: null,
    devices: [],
    deviceSig: '',
    tunnel: null,
    lastEnsureAt: 0,
    connecting: false,
    connected: false,
    connectGen: 0,
    lastError: '',
    viewMode: 'screen',
    bundleId: lsGet('bundleId', DEFAULT_BUNDLE),
    appPath: lsGet('appPath', ''),
    waitForDebugger: lsGet('waitForDebugger', '0') === '1',
    appearance: lsGet('appearance', 'light') === 'dark' ? 'dark' : 'light',
    rotateIndex: Math.max(0, Math.min(3, Number(lsGet('rotateIndex', '0')) || 0)),
    keyboardCapture: lsGet('keyboardCapture', '1') !== '0',
    pickerEnabled: false,
    selectOnly: false,
    toolboxOpen: lsGet('toolboxOpen', '0') === '1',
    intervals: new Set(),
    timeouts: new Set(),
    ro: null,
    windowCleanups: [],
    wheelDx: 0,
    wheelDy: 0,
    wheelTimer: null,
    dots: new Map(),
    axRaw: null,
    axRootNodes: [],
    axFlat: [],
    axLW: 390,
    axLH: 844,
    axFetchBusy: false,
    axLastFetchAt: 0,
    axHoverNode: null,
    axSelected: null,
    lastHoverAt: 0,
    axSearch: '',
    axExpanded: new Set(),
    axExpandedInit: false,
    logLastSeq: 0,
    logLines: [],
    logFilter: '',
    logPaused: false,
    logTimer: null,
    logPollBusy: false,
    logHeight: 180,
    logTick: 0,
    crashBusy: false,
    crashKnown: new Set(),
    crashInit: false,
    crashAll: [],
    crashUnread: [],
    rec: {
      recording: false,
      recorder: null,
      chunks: [],
      canvas: null,
      ctx: null,
      timer: null,
      url: '',
      name: '',
      size: 0,
    },
    player: null,
    sender: null,
    touch: null,
    kb: null,
  };

  let UI = {};

  function addTimeout(fn, ms) {
    const id = setTimeout(() => {
      S.timeouts.delete(id);
      try { fn(); } catch (e) { uiError(e); }
    }, ms);
    S.timeouts.add(id);
    return id;
  }

  function addInterval(fn, ms) {
    const id = setInterval(() => {
      try { fn(); } catch (e) { uiError(e); }
    }, ms);
    S.intervals.add(id);
    return id;
  }

  function clearAllIntervals() {
    for (const id of S.intervals) clearInterval(id);
    S.intervals.clear();
    S.logTimer = null;
  }

  function clearAllTimeouts() {
    for (const id of S.timeouts) clearTimeout(id);
    S.timeouts.clear();
    S.wheelTimer = null;
  }

  function toast(msg, kind, ms) {
    if (!UI.toasts) return null;
    const t = el('div', { class: 'xcs-toast' + (kind === 'error' ? ' xcs-err' : kind === 'warn' ? ' xcs-warn' : ''), text: String(msg == null ? '' : msg) }, UI.toasts);
    while (UI.toasts.childElementCount > 4 && UI.toasts.firstElementChild) {
      UI.toasts.firstElementChild.remove();
    }
    setTimeout(() => {
      try {
        t.classList.add('xcs-toast-out');
        t.style.opacity = '0';
        setTimeout(() => { try { t.remove(); } catch (_) {} }, 230);
      } catch (_) {}
    }, ms || 2800);
    return t;
  }

  function uiError(err) {
    try { console.warn('[XCSimPanel]', err); } catch (_) {}
    const msg = err && err.message ? err.message : String(err || '未知错误');
    try { toast('模拟器操作失败: ' + msg, 'error'); } catch (_) {}
  }

  function modeLabel(mode) {
    if (mode === 'avcc') return 'AVCC·GPU';
    if (mode === 'mjpeg') return 'MJPEG 回退';
    return '未连接';
  }

  function deviceUdid(d) {
    return String((d && (d.udid || d.UDID || d.id)) || '');
  }

  function findDeviceRow(udid) {
    if (!udid) return null;
    const up = String(udid).toUpperCase();
    for (const d of S.devices) {
      if (deviceUdid(d).toUpperCase() === up) return d;
    }
    return null;
  }

  function isProtectedRow(d, udid) {
    const X = window.XCSim;
    if (d && X && X.isProtectedDevice && X.isProtectedDevice(d)) return true;
    if (d && (d.protected === true || d.protectedDevice === true)) return true;
    const u = String(udid || deviceUdid(d)).toUpperCase();
    const p = X && X.PROTECTED_UDID ? String(X.PROTECTED_UDID).toUpperCase() : '9F85E5B9-C9B8-47F5-87A3-B6164FD8D5CB';
    return u === p;
  }

  function isProtectedCurrent() {
    return isProtectedRow(S.deviceInfo || findDeviceRow(S.udid), S.udid);
  }

  let lastGuardToast = 0;
  function guardControl(label) {
    if (!isProtectedCurrent()) return false;
    const now = Date.now();
    if (now - lastGuardToast > 1800) {
      lastGuardToast = now;
      toast((label ? label + ': ' : '') + '保护设备只读，禁止控制', 'warn');
    }
    return true;
  }

  function buildDom() {
    if (S.built) return;
    const X = window.XCSim;
    const root = el('div', { class: 'xcs-root' });
    S.root = root;
    UI = { root };

    // Toolbar row 1
    const tb1 = el('div', { class: 'xcs-tb xcs-tb-main' }, root);
    UI.deviceSelect = el('select', { class: 'xcs-sel', title: '选择模拟器设备' }, tb1);
    UI.deviceSelect.dataset.role = 'deviceSelect';
    on(UI.deviceSelect, 'change', () => {
      const v = UI.deviceSelect.value;
      if (v && v !== S.udid) connect(v);
    });

    UI.btnConnect = btn('连接/重连', 'xcs-primary', () => connect(S.udid || undefined, true), { title: '确保隧道并连接选中设备' });
    tb1.appendChild(UI.btnConnect);
    tb1.appendChild(btn('Boot', '', () => doBoot(), { ctrl: true, title: '启动模拟器 (simctl boot)' }));
    tb1.appendChild(btn('关机', '', () => doShutdown(), { ctrl: true }));
    tb1.appendChild(btn('Home', '', () => doHome(), { ctrl: true }));
    tb1.appendChild(btn('回主屏手势(flick)', '', () => doFlickHome(), { ctrl: true }));
    tb1.appendChild(btn('多任务', '', () => doMultitask(), { ctrl: true }));
    tb1.appendChild(btn('锁屏', '', () => doLock(), { ctrl: true }));
    tb1.appendChild(btn('旋转↻', '', () => cycleRotate(), { ctrl: true, title: '循环切换方向' }));
    UI.rotateSelect = el('select', { class: 'xcs-sel' }, tb1);
    UI.rotateSelect.dataset.simCtrl = '1';
    UI.rotateSelect.title = '选择方向';
    const rotLabels = ['竖屏 portrait', '右横屏 landscape_right', '倒竖屏 portrait_upside_down', '左横屏 landscape_left'];
    for (let i = 0; i < ROTATIONS.length; i++) {
      el('option', { value: ROTATIONS[i], text: rotLabels[i] }, UI.rotateSelect);
    }
    UI.rotateSelect.value = ROTATIONS[S.rotateIndex];
    on(UI.rotateSelect, 'change', () => setRotation(UI.rotateSelect.value));

    tb1.appendChild(btn('明/暗', '', () => toggleAppearance(), { ctrl: true, title: '切换浅色/深色外观 appearance' }));
    tb1.appendChild(btn('Shake', '', () => doShake(), { ctrl: true }));
    tb1.appendChild(btn('键盘', '', () => doToggleKeyboard(), { ctrl: true, title: '唤起/收起模拟器软键盘' }));
    UI.btnShot = btn('截图', '', () => doScreenshot(), { title: '下载当前画面 PNG' });
    tb1.appendChild(UI.btnShot);
    UI.btnRec = btn('录像', '', () => toggleRecording(), { title: '开始/停止录制当前画面视频' });
    tb1.appendChild(UI.btnRec);

    const macSel = el('select', { class: 'xcs-sel', title: 'Mac 桌面窗口操作' }, tb1);
    UI.macWinSelect = macSel;
    macSel.dataset.simCtrl = '1';
    el('option', { value: '', text: 'Mac窗口' }, macSel);
    el('option', { value: 'show', text: '显示 Mac 窗口 (show)' }, macSel);
    el('option', { value: 'activate', text: '激活窗口 (activate)' }, macSel);
    el('option', { value: 'hide', text: '隐藏窗口 (hide)' }, macSel);
    el('option', { value: 'list', text: '列出窗口 (list)' }, macSel);
    on(macSel, 'change', () => {
      const v = macSel.value;
      macSel.value = '';
      if (v) doMacWindow(v);
    });

    tb1.appendChild(el('div', { class: 'xcs-spacer' }));

    const badges = el('div', { class: 'xcs-badges' }, tb1);
    UI.dot = el('span', { class: 'xcs-dot' }, badges);
    UI.badgeMode = el('span', { class: 'xcs-badge', text: '未连接' }, badges);
    UI.badgeFps = el('span', { class: 'xcs-badge', text: 'FPS 0' }, badges);
    UI.badgeRtt = el('span', { class: 'xcs-badge', text: 'RTT --ms' }, badges);
    UI.badgeRes = el('span', { class: 'xcs-badge', text: '--×--' }, badges);

    // Toolbar row 2
    const tb2 = el('div', { class: 'xcs-tb xcs-tb-sub' }, root);
    UI.btnToolbox = btn('工具箱', S.toolboxOpen ? 'xcs-on' : '', () => toggleToolbox(), { title: '展开/收起工具箱' });
    tb2.appendChild(UI.btnToolbox);
    UI.btnKbCap = btn('键盘捕获', S.keyboardCapture ? 'xcs-on' : '', () => toggleKeyboardCapture(), { title: '默认开启：画面聚焦时把按键发给模拟器（Ctrl/Cmd 组合键始终放行给 IDE）' });
    tb2.appendChild(UI.btnKbCap);
    UI.btnPicker = btn('拾取元素', '', () => togglePicker(), { title: '鼠标悬停画面时高亮 AX 元素并显示 role/label/identifier' });
    tb2.appendChild(UI.btnPicker);
    UI.btnSelectOnly = btn('仅选中', '', () => toggleSelectOnly(), { title: '开启后点击画面只选中 AX 元素，不发送触控' });
    tb2.appendChild(UI.btnSelectOnly);
    tb2.appendChild(btn('刷新 AX', '', () => fetchAX().then((r) => {
      if (r && r.ok !== false) toast('AX 树已刷新 (' + S.axFlat.length + ' 个节点)');
    }), { title: '拉取辅助功能 UI 树' }));

    const selWrap = el('div', { class: 'xcs-lbl' }, tb2);
    el('span', { text: '选择器点击' }, selWrap);
    UI.selectorInput = el('input', { class: 'xcs-input', type: 'text', placeholder: 'label / 文字', style: { width: '110px' } }, selWrap);
    on(UI.selectorInput, 'keydown', (e) => {
      e.stopPropagation();
      if (e.key === 'Enter') {
        e.preventDefault();
        doSelectorClick();
      }
    });
    UI.selectorBtn = btn('点击', 'xcs-sm', () => doSelectorClick(), { ctrl: true, title: '按 label 调用 tap_label' });
    selWrap.appendChild(UI.selectorBtn);

    tb2.appendChild(el('div', { class: 'xcs-spacer' }));
    UI.btnViewScreen = btn('画面', 'xcs-on', () => setViewMode('screen'), { view: 'screen' });
    UI.btnViewLogs = btn('画面+日志', '', () => setViewMode('logs'), { view: 'logs' });
    UI.btnViewGrid = btn('2x2 宫格', '', () => setViewMode('grid'), { view: 'grid' });
    tb2.appendChild(UI.btnViewScreen);
    tb2.appendChild(UI.btnViewLogs);
    tb2.appendChild(UI.btnViewGrid);

    // Banners
    const bw = el('div', { class: 'xcs-banner-wrap' }, root);
    UI.protectedBanner = el('div', { class: 'xcs-banner xcs-protected', text: '保护设备只读，禁止控制' }, bw);
    UI.errorBanner = el('div', { class: 'xcs-banner xcs-err' }, bw);
    UI.errorText = el('span', { text: '' }, UI.errorBanner);
    UI.errorRetry = btn('重试连接', 'xcs-sm', () => connect(S.udid || undefined, true));
    UI.errorBanner.appendChild(UI.errorRetry);
    UI.crashBanner = el('div', { class: 'xcs-banner xcs-crash', text: '检测到崩溃报告' }, bw);
    UI.crashBanner.title = '点击查看崩溃详情';
    on(UI.crashBanner, 'click', () => openCrashModal());
    UI.dlBanner = el('div', { class: 'xcs-banner xcs-dl' }, bw);
    UI.dlText = el('span', { text: '' }, UI.dlBanner);
    UI.dlLink = el('a', { class: 'xcs-link', text: '下载录像', href: '#' }, UI.dlBanner);
    UI.dlLink.setAttribute('download', 'sim-recording.webm');
    UI.dlClose = btn('关闭', 'xcs-sm', () => hideDownloadBanner());
    UI.dlBanner.appendChild(UI.dlClose);

    // Toolbox drawer
    buildToolbox(root);

    // Main content
    const main = el('div', { class: 'xcs-main' }, root);
    UI.main = main;

    const stage = el('div', { class: 'xcs-stage' + (S.keyboardCapture ? ' xcs-kb-on' : ''), tabindex: '0' }, main);
    UI.stage = stage;
    const playerWrap = el('div', { class: 'xcs-player-wrap' }, stage);
    UI.playerContainer = playerWrap;

    const axLayer = el('div', { class: 'xcs-ax-layer' }, playerWrap);
    UI.axLayer = axLayer;

    UI.cornerTag = el('div', { class: 'xcs-corner-tag', text: 'iOS 模拟器' }, stage);
    UI.axBar = el('div', { class: 'xcs-ax-bar' }, stage);
    UI.axBarLabel = el('span', { text: '' }, UI.axBar);
    UI.axBarTap = btn('点击此控件', 'xcs-sm', () => tapSelectedAX(), { ctrl: true });
    UI.axBarClose = btn('×', 'xcs-sm', () => clearAXSelection());
    UI.axBar.appendChild(UI.axBarTap);
    UI.axBar.appendChild(UI.axBarClose);

    const sash = el('div', { class: 'xcs-sash', title: '拖拽调整日志面板高度' }, main);
    UI.sash = sash;
    initSashDrag(sash);

    const logs = el('div', { class: 'xcs-logs' }, main);
    UI.logsPanel = logs;
    const lh = el('div', { class: 'xcs-log-head' }, logs);
    el('span', { class: 'xcs-lbl', text: '系统日志' }, lh);
    UI.logFilterInput = el('input', { class: 'xcs-input', type: 'text', placeholder: '过滤（正则或子串）', style: { width: '190px' } }, lh);
    on(UI.logFilterInput, 'input', () => {
      S.logFilter = UI.logFilterInput.value || '';
      renderLogList();
    });
    UI.btnLogPause = btn('暂停滚动', 'xcs-sm', () => toggleLogPause());
    lh.appendChild(UI.btnLogPause);
    UI.btnLogClear = btn('清空', 'xcs-sm', () => clearLogs());
    lh.appendChild(UI.btnLogClear);
    UI.logList = el('div', { class: 'xcs-log-list' }, logs);

    const grid = el('div', { class: 'xcs-grid' }, main);
    UI.gridView = grid;

    // Overlays
    UI.modalHolder = el('div', {}, root);
    UI.toasts = el('div', { class: 'xcs-toasts' }, root);

    // Player, InputSender and controllers
    S.player = new X.SimPlayer({
      container: playerWrap,
      padding: 12,
      firstFrameTimeoutMs: 12000,
      onModeChange: () => {
        updateStatusUI();
      },
      onFirstFrame: () => {
        updateStatusUI();
        if (S.player) S.player.fit();
      },
      onResize: () => {
        if (S.player) S.player.fit();
        updateStatusUI();
        drawSelectionBox();
        drawHoverBox(S.axHoverNode);
      },
      onFrame: () => {},
      onMetrics: () => updateStatusUI(),
      onError: (msg, fatal) => {
        if (fatal) {
          S.lastError = String(msg || '播放失败');
          updateStatusUI();
        }
      },
    });

    // Put AX layer inside player.box so percentage coords align with exact picture rect
    if (S.player.box) S.player.box.appendChild(axLayer);

    S.sender = new X.InputSender({
      onRtt: (ms) => {
        if (S.player) S.player.setRtt(ms);
        updateStatusUI();
      },
      onError: (err) => {
        if (S.mounted && S.connected) console.warn('[XCSimPanel] input error', err && err.message ? err.message : err);
      },
    });
    S.touch = new X.TouchController(S.sender);
    S.kb = new X.KeyboardController(S.sender);

    bindStageEvents();
    on(root, 'keydown', (e) => {
      if (isInputTarget(e.target) && !e.ctrlKey && !e.metaKey) e.stopPropagation();
    });
    refreshControlStates();
    updateStatusUI();
    applyViewVisibility();
    S.built = true;
  }

  function buildToolbox(parent) {
    const box = el('div', { class: 'xcs-toolbox' + (S.toolboxOpen ? ' open' : '') }, parent);
    UI.toolbox = box;

    // Group 1: lifecycle & app
    const g1 = el('div', { class: 'xcs-group' }, box);
    el('div', { class: 'xcs-group-title', text: '生命周期与应用' }, g1);

    const rPath = el('div', { class: 'xcs-row' }, g1);
    UI.appPathInput = el('input', { class: 'xcs-input xcs-grow', type: 'text', placeholder: 'Windows 本地 .app 或 .ipa 路径' }, rPath);
    UI.appPathInput.value = S.appPath;
    on(UI.appPathInput, 'input', () => { S.appPath = UI.appPathInput.value; lsSet('appPath', S.appPath); });
    rPath.appendChild(btn('安装', '', () => doInstall(false), { ctrl: true, title: 'POST /api/sim/sync_install' }));
    rPath.appendChild(btn('Clean Install', '', () => doInstall(true), { ctrl: true, title: '先卸载再 clean_install' }));

    const rBid = el('div', { class: 'xcs-row' }, g1);
    el('span', { class: 'xcs-lbl', text: 'Bundle ID' }, rBid);
    UI.bundleInput = el('input', { class: 'xcs-input xcs-grow', type: 'text', placeholder: 'com.example.app' }, rBid);
    UI.bundleInput.value = S.bundleId;
    on(UI.bundleInput, 'input', () => { S.bundleId = UI.bundleInput.value.trim(); lsSet('bundleId', S.bundleId); });
    const wLabel = el('label', { class: 'xcs-lbl' }, rBid);
    UI.waitChk = el('input', { type: 'checkbox' }, wLabel);
    UI.waitChk.checked = S.waitForDebugger;
    on(UI.waitChk, 'change', () => { S.waitForDebugger = !!UI.waitChk.checked; lsSet('waitForDebugger', S.waitForDebugger ? '1' : '0'); });
    el('span', { text: 'waitForDebugger' }, wLabel);

    const rLife = el('div', { class: 'xcs-row' }, g1);
    rLife.appendChild(btn('Launch', 'xcs-primary', () => doLaunch(), { ctrl: true }));
    rLife.appendChild(btn('Terminate', '', () => doTerminate(), { ctrl: true }));
    rLife.appendChild(btn('卸载', '', () => doUninstall(), { ctrl: true }));

    // Group 2: location & system
    const g2 = el('div', { class: 'xcs-group' }, box);
    el('div', { class: 'xcs-group-title', text: '位置与系统' }, g2);

    const rGps = el('div', { class: 'xcs-row' }, g2);
    UI.gpsLat = el('input', { class: 'xcs-input', type: 'text', placeholder: '纬度 lat', style: { width: '82px' } }, rGps);
    UI.gpsLon = el('input', { class: 'xcs-input', type: 'text', placeholder: '经度 lon', style: { width: '82px' } }, rGps);
    UI.gpsLat.value = lsGet('gpsLat', '37.323');
    UI.gpsLon.value = lsGet('gpsLon', '-122.032');
    rGps.appendChild(btn('设置GPS', '', () => doGps(true), { ctrl: true }));
    rGps.appendChild(btn('清除GPS', '', () => doGps(false), { ctrl: true }));

    const rUrl = el('div', { class: 'xcs-row' }, g2);
    UI.deepLinkInput = el('input', { class: 'xcs-input xcs-grow', type: 'text', placeholder: 'Deep Link URL，如 myapp://path' }, rUrl);
    UI.deepLinkInput.value = lsGet('deepLink', '');
    rUrl.appendChild(btn('打开', '', () => doOpenUrl(), { ctrl: true }));

    const rPush = el('div', { class: 'xcs-row' }, g2);
    el('span', { class: 'xcs-lbl', text: 'Push JSON' }, rPush);
    UI.pushTa = el('textarea', { class: 'xcs-ta', rows: '2' }, g2);
    UI.pushTa.value = lsGet('pushJson', '{"aps":{"alert":{"title":"Test","body":"Hello"},"sound":"default"}}');
    on(UI.pushTa, 'input', () => lsSet('pushJson', UI.pushTa.value));
    const rPushBtn = el('div', { class: 'xcs-row' }, g2);
    rPushBtn.appendChild(btn('发送Push', '', () => doPush(), { ctrl: true }));

    const rClip = el('div', { class: 'xcs-row' }, g2);
    UI.clipInput = el('input', { class: 'xcs-input xcs-grow', type: 'text', placeholder: '剪贴板内容' }, rClip);
    rClip.appendChild(btn('读', '', () => doClipboard('get'), { ctrl: true }));
    rClip.appendChild(btn('写', '', () => doClipboard('set'), { ctrl: true }));

    const rSb = el('div', { class: 'xcs-row' }, g2);
    UI.sbTime = el('input', { class: 'xcs-input', type: 'text', placeholder: '9:41', style: { width: '62px' } }, rSb);
    UI.sbTime.value = '9:41';
    UI.sbBat = el('input', { class: 'xcs-input', type: 'text', placeholder: '电量%', style: { width: '58px' } }, rSb);
    UI.sbBat.value = '100';
    rSb.appendChild(btn('Override', '', () => doStatusBar('override'), { ctrl: true }));
    rSb.appendChild(btn('Clear', '', () => doStatusBar('clear'), { ctrl: true }));

    const rFace = el('div', { class: 'xcs-row' }, g2);
    el('span', { class: 'xcs-lbl', text: 'Face ID' }, rFace);
    rFace.appendChild(btn('录入', '', () => doFaceId('enroll'), { ctrl: true }));
    rFace.appendChild(btn('取消录入', '', () => doFaceId('unenroll'), { ctrl: true }));
    rFace.appendChild(btn('匹配成功', '', () => doFaceId('match'), { ctrl: true }));
    rFace.appendChild(btn('匹配失败', '', () => doFaceId('fail'), { ctrl: true }));

    // Group 3: window & appearance
    const g3 = el('div', { class: 'xcs-group' }, box);
    el('div', { class: 'xcs-group-title', text: '窗口与外观' }, g3);
    const rW = el('div', { class: 'xcs-row' }, g3);
    rW.appendChild(btn('显示Mac窗口', '', () => doMacWindow('show'), { ctrl: true }));
    rW.appendChild(btn('隐藏窗口', '', () => doMacWindow('hide'), { ctrl: true }));
    rW.appendChild(btn('激活窗口', '', () => doMacWindow('activate'), { ctrl: true }));
    rW.appendChild(btn('列出窗口', '', () => doMacWindow('list')));

    const rW2 = el('div', { class: 'xcs-row' }, g3);
    rW2.appendChild(btn('刷新 AX', '', () => fetchAX()));
    rW2.appendChild(btn('查看崩溃报告', '', () => refreshCrashesThenShow()));
    rW2.appendChild(btn('刷新设备列表', '', () => refreshDevices(true).then(() => toast('设备列表已刷新'))));
  }

  function toggleToolbox() {
    S.toolboxOpen = !S.toolboxOpen;
    UI.toolbox.classList.toggle('open', S.toolboxOpen);
    UI.btnToolbox.classList.toggle('xcs-on', S.toolboxOpen);
    lsSet('toolboxOpen', S.toolboxOpen ? '1' : '0');
    setTimeout(() => { if (S.player) S.player.fit(); }, 30);
  }

  function toggleKeyboardCapture() {
    S.keyboardCapture = !S.keyboardCapture;
    lsSet('keyboardCapture', S.keyboardCapture ? '1' : '0');
    UI.btnKbCap.classList.toggle('xcs-on', S.keyboardCapture);
    UI.stage.classList.toggle('xcs-kb-on', S.keyboardCapture);
    if (!S.keyboardCapture && S.kb) S.kb.releaseAll();
    toast(S.keyboardCapture ? '键盘捕获已开启（点击画面聚焦后输入）' : '键盘捕获已关闭');
  }

  function togglePicker() {
    S.pickerEnabled = !S.pickerEnabled;
    UI.btnPicker.classList.toggle('xcs-on', S.pickerEnabled);
    if (!S.pickerEnabled) clearAXHover();
    else ensureAXCache();
  }

  function toggleSelectOnly() {
    S.selectOnly = !S.selectOnly;
    UI.btnSelectOnly.classList.toggle('xcs-on', S.selectOnly);
    if (S.selectOnly) {
      S.pickerEnabled = true;
      UI.btnPicker.classList.add('xcs-on');
      ensureAXCache();
    }
  }

  function toggleLogPause() {
    S.logPaused = !S.logPaused;
    UI.btnLogPause.classList.toggle('xcs-on', S.logPaused);
    UI.btnLogPause.textContent = '暂停滚动';
    if (!S.logPaused && UI.logList) UI.logList.scrollTop = UI.logList.scrollHeight;
  }

  function clearLogs() {
    S.logLines = [];
    if (UI.logList) UI.logList.textContent = '';
  }

  // ---------- RPC / tool helpers ----------

  function rpcOk(j) {
    return !!(window.XCSim && window.XCSim.isRpcSuccess(j));
  }

  function isMissingLike(j) {
    if (!j || typeof j !== 'object') return false;
    const X = window.XCSim;
    if (X && X.looksLikeMissingRoute && X.looksLikeMissingRoute(j)) return true;
    if (j.__httpStatus === 404 || j.__httpStatus === 405 || j.status === 404 || j.statusCode === 404) return true;
    const msg = String(j.error || j.message || '').toLowerCase();
    return /404|not found|no route|unknown tool|unknown route|unsupported tool|unknown command/.test(msg);
  }

  function unwrap(j) {
    const X = window.XCSim;
    return X && X.unwrapPayload ? X.unwrapPayload(j) : j;
  }

  function errText(j, fallback) {
    if (!j) return fallback || '请求失败';
    if (typeof j === 'string') return j;
    return String(j.error || j.message || j.detail || fallback || '请求失败');
  }

  async function callToolOnce(toolName, params) {
    const udid = S.udid;
    const p = Object.assign({}, params || {});
    const bodies = [
      {
        path: '/devices/' + enc(udid) + '/tool',
        body: Object.assign({}, p, { tool: toolName, name: toolName, args: p, params: p }),
      },
      {
        path: '/tool',
        body: Object.assign({}, p, { device: udid, udid, tool: toolName, name: toolName, args: p, params: p }),
      },
      {
        path: '/devices/' + enc(udid) + '/tools/' + enc(toolName),
        body: p,
      },
    ];
    let lastMissing = null;
    for (const attempt of bodies) {
      const r = await window.XCSim.apiRpc('POST', attempt.path, attempt.body);
      if (isMissingLike(r)) {
        lastMissing = r;
        continue;
      }
      return r;
    }
    // Direct action route fallback e.g. POST /devices/<udid>/rotate
    const direct = await window.XCSim.apiRpc('POST', '/devices/' + enc(udid) + '/' + enc(toolName), p);
    if (isMissingLike(direct) && lastMissing) return lastMissing;
    return direct;
  }

  async function callTool(toolNames, params) {
    const names = Array.isArray(toolNames) ? toolNames : [toolNames];
    let last = { ok: false, error: '未执行工具调用' };
    for (const name of names) {
      if (!name) continue;
      const r = await callToolOnce(name, params);
      last = r;
      if (rpcOk(r)) return r;
      if (!isMissingLike(r)) return r;
    }
    return last;
  }

  async function trySimctl(args, udid) {
    const u = udid || S.udid;
    const tries = [
      { path: '/devices/' + enc(u) + '/simctl', body: { args, udid: u, device: u } },
      { path: '/simctl', body: { args, udid: u, device: u } },
    ];
    for (const t of tries) {
      const r = await window.XCSim.apiRpc('POST', t.path, t.body);
      if (isMissingLike(r)) continue;
      if (rpcOk(r)) return { ok: true, data: r, via: 'simctl' };
      return { ok: false, data: r, error: errText(r, 'simctl 失败') };
    }
    const tr = await callTool(['simctl'], { args, udid: u });
    if (rpcOk(tr)) return { ok: true, data: tr, via: 'tool-simctl' };
    return { ok: false, data: tr, error: errText(tr, 'simctl 不可用') };
  }

  async function deviceAction(action, params, opts) {
    const o = opts || {};
    const udid = S.udid;
    const p = Object.assign({}, params || {});
    if (!o.skipTool) {
      const t = await callTool(o.toolNames || [action], Object.assign({ udid }, p));
      if (rpcOk(t)) return { ok: true, data: t, via: 'tool' };
      if (!isMissingLike(t) && !o.alwaysFallback) {
        return { ok: false, error: errText(t, action + ' 失败'), data: t };
      }
    }
    const restBody = Object.assign({ udid, device: udid }, p, o.bodyForRest || {});
    const restPaths = o.restPaths || ['/devices/' + enc(udid) + '/' + action, '/devices/' + action];
    for (const path of restPaths) {
      const r = await window.XCSim.apiRpc('POST', path, restBody);
      if (isMissingLike(r)) continue;
      if (rpcOk(r)) return { ok: true, data: r, via: 'rest' };
      if (o.simctlArgs) break;
      return { ok: false, error: errText(r, action + ' 失败'), data: r };
    }
    if (o.simctlArgs) {
      const s = await trySimctl(o.simctlArgs, udid);
      if (s.ok) return s;
      return s;
    }
    return { ok: false, error: action + ' 接口不可用' };
  }

  async function runControlAction(label, fn, successMsg) {
    if (guardControl(label)) return { ok: false, protected: true };
    try {
      const res = await fn();
      const ok = !!(res && res.ok !== false);
      if (!ok) toast(label + ' 失败: ' + (res && res.error ? res.error : '未知错误'), 'error');
      else if (successMsg) toast(successMsg);
      return res || { ok: true };
    } catch (e) {
      const msg = (e && e.message) || String(e);
      toast(label + ' 异常: ' + msg, 'error');
      return { ok: false, error: msg };
    }
  }

  async function sendHwButton(button, extra) {
    if (guardControl(button)) return { ok: false };
    try {
      const ok = await S.sender.sendButton(button, extra || {});
      if (ok) toast('已发送 ' + button);
      else toast(button + ' 输入发送失败', 'error');
      return { ok: !!ok };
    } catch (e) {
      toast(button + ' 失败: ' + ((e && e.message) || e), 'error');
      return { ok: false };
    }
  }

  function doBoot() {
    return runControlAction('Boot', async () => {
      const r = await deviceAction('boot', {}, {
        toolNames: ['boot'],
        restPaths: ['/devices/' + enc(S.udid) + '/boot', '/devices/boot'],
        simctlArgs: ['boot', S.udid],
      });
      setTimeout(() => { if (S.mounted) refreshDevices(false).catch(() => {}); }, 1500);
      return r;
    }, '已发送 Boot');
  }

  function doShutdown() {
    return runControlAction('关机', async () => {
      const r = await deviceAction('shutdown', {}, {
        toolNames: ['shutdown'],
        restPaths: ['/devices/' + enc(S.udid) + '/shutdown', '/devices/shutdown'],
        simctlArgs: ['shutdown', S.udid],
      });
      setTimeout(() => { if (S.mounted) refreshDevices(false).catch(() => {}); }, 1500);
      return r;
    }, '已发送关机');
  }

  function doHome() {
    return runControlAction('Home', async () => {
      const r = await deviceAction('home', {}, { toolNames: ['home', 'press_home', 'pressHome'], skipTool: false });
      if (r.ok) return r;
      const ok = await S.sender.sendButton('home');
      return { ok: !!ok };
    }, '已发送 Home');
  }

  function doLock() {
    return runControlAction('锁屏', async () => {
      const r = await deviceAction('lock', {}, { toolNames: ['lock', 'lock_screen', 'lockScreen'] });
      if (r.ok) return r;
      const ok = await S.sender.sendButton('lock');
      return { ok: !!ok };
    }, '已发送锁屏');
  }

  function doMultitask() {
    return runControlAction('多任务', async () => {
      const r = await deviceAction('app_switcher', {}, { toolNames: ['multitask', 'app_switcher', 'appSwitcher'] });
      if (r.ok) return r;
      const ok = await S.sender.sendButton('app_switcher');
      return { ok: !!ok };
    }, '已触发多任务');
  }

  function doShake() {
    return runControlAction('Shake', async () => {
      const r = await deviceAction('shake', {}, { toolNames: ['shake'] });
      if (r.ok) return r;
      const ok = await S.sender.sendButton('shake');
      return { ok: !!ok };
    }, '已发送 Shake');
  }

  function doToggleKeyboard() {
    return runControlAction('键盘', async () => {
      const r = await callTool(['keyboard', 'toggle_keyboard', 'software_keyboard'], { op: 'toggle', toggle: true });
      if (rpcOk(r)) return { ok: true, data: r };
      const ok = await S.sender.sendButton('keyboard');
      return { ok: !!ok };
    }, '已发送键盘切换');
  }

  async function doFlickHome() {
    if (guardControl('回主屏手势')) return { ok: false };
    try {
      const tr = await callTool(['flick', 'swipe_home', 'home_gesture'], { from: { x: 0.5, y: 0.97 }, to: { x: 0.5, y: 0.2 }, duration: 0.3 });
      if (rpcOk(tr)) {
        toast('已发送回主屏手势 (flick)');
        return { ok: true };
      }
      // Fallback: data-plane upward flick gesture from bottom edge to springboard
      const startY = 0.97, endY = 0.22, steps = 8;
      for (let i = 0; i <= steps; i++) {
        const y = startY + (endY - startY) * (i / steps);
        if (i === 0) {
          await S.sender.sendCritical({ type: 'touches', down: true, fingers: [{ slot: 1, x: 0.5, y }] });
        } else {
          S.sender.sendMove({ type: 'touches', down: true, fingers: [{ slot: 1, x: 0.5, y }] });
        }
        await window.XCSim.sleep(22);
      }
      await S.sender.sendCritical({ type: 'touches', down: false, fingers: [{ slot: 1, x: 0.5, y: endY }] });
      toast('已执行上滑回主屏手势');
      return { ok: true };
    } catch (e) {
      toast('flick 失败: ' + ((e && e.message) || e), 'error');
      return { ok: false, error: String(e) };
    }
  }

  function cycleRotate() {
    if (guardControl('旋转')) return;
    const next = (S.rotateIndex + 1) % ROTATIONS.length;
    UI.rotateSelect.value = ROTATIONS[next];
    setRotation(ROTATIONS[next]);
  }

  function setRotation(orientation) {
    if (guardControl('旋转')) {
      UI.rotateSelect.value = ROTATIONS[S.rotateIndex];
      return Promise.resolve({ ok: false });
    }
    const idx = ROTATIONS.indexOf(orientation);
    if (idx >= 0) {
      S.rotateIndex = idx;
      lsSet('rotateIndex', String(idx));
    }
    return runControlAction('旋转', async () => {
      const val = orientation;
      const r = await callTool('rotate', { orientation: val, rotation: val, value: val, direction: val });
      if (rpcOk(r)) return { ok: true, data: r };
      const rest = await window.XCSim.apiRpc('POST', '/devices/' + enc(S.udid) + '/rotate', { orientation: val, rotation: val });
      if (rpcOk(rest)) return { ok: true, data: rest };
      return { ok: false, error: errText(rest || r, 'rotate 失败') };
    }, '方向: ' + orientation);
  }

  function toggleAppearance() {
    if (guardControl('明/暗')) return Promise.resolve({ ok: false });
    S.appearance = S.appearance === 'light' ? 'dark' : 'light';
    lsSet('appearance', S.appearance);
    const styleVal = S.appearance;
    return runControlAction('明/暗', async () => {
      const r = await callTool('appearance', { appearance: styleVal, style: styleVal, mode: styleVal, value: styleVal });
      if (rpcOk(r)) return { ok: true, data: r };
      const rest = await window.XCSim.apiRpc('POST', '/devices/' + enc(S.udid) + '/appearance', { appearance: styleVal, style: styleVal });
      if (rpcOk(rest)) return { ok: true, data: rest };
      const sc = await trySimctl(['ui', S.udid, 'appearance', styleVal], S.udid);
      return sc.ok ? sc : { ok: false, error: errText(rest || r, 'appearance 失败') };
    }, '外观已切换为 ' + (styleVal === 'dark' ? '深色' : '浅色'));
  }

  function doScreenshot() {
    if (!S.udid) {
      toast('请先连接设备', 'warn');
      return;
    }
    const name = 'sim-' + String(S.udid).slice(0, 8) + '-' + Date.now() + '.png';
    const url = '/api/sim/screenshot?udid=' + enc(S.udid) + '&t=' + Date.now();
    try {
      const a = document.createElement('a');
      a.href = url;
      a.setAttribute('download', name);
      a.rel = 'noopener';
      document.body.appendChild(a);
      a.click();
      setTimeout(() => { try { a.remove(); } catch (_) {} }, 1000);
    } catch (e) {
      window.open(url, '_blank');
    }
    toast('截图下载已开始');
    postCaptureToServer().catch(() => {});
  }

  function doMacWindow(op) {
    if (op === 'list') {
      return (async () => {
        const r = await callTool('window', { op: 'list', action: 'list' });
        openJsonModal('Mac 窗口列表', r);
        return { ok: rpcOk(r), data: r };
      })().catch((e) => uiError(e));
    }
    return runControlAction('Mac窗口', async () => {
      const r = await callTool('window', { op, action: op });
      if (rpcOk(r)) return { ok: true, data: r };
      const rest = await window.XCSim.apiRpc('POST', '/devices/' + enc(S.udid) + '/window', { op, action: op, udid: S.udid });
      if (rpcOk(rest)) return { ok: true, data: rest };
      return { ok: false, error: errText(rest || r, 'window 工具不可用') };
    }, '窗口操作: ' + op);
  }

  async function syncInstallRequest(clean) {
    const appPath = (UI.appPathInput.value || '').trim();
    if (!appPath) {
      toast('请先输入 .app 或 .ipa 路径', 'warn');
      return { ok: false, error: 'missing app_path' };
    }
    S.appPath = appPath;
    lsSet('appPath', appPath);
    const r = await window.XCSim.httpJson('/api/sim/sync_install', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: { app_path: appPath, udid: S.udid, clean_install: !!clean },
      timeoutMs: 300000,
    });
    if (!r.ok || (r.data && r.data.ok === false)) {
      return { ok: false, error: (r.data && r.data.error) || r.error || '安装失败' };
    }
    return { ok: true, data: r.data };
  }

  async function doInstall(clean) {
    if (guardControl(clean ? 'Clean Install' : '安装')) return { ok: false };
    const appPath = (UI.appPathInput.value || '').trim();
    if (!appPath) {
      toast('请先输入 .app 或 .ipa 路径', 'warn');
      return { ok: false };
    }
    toast(clean ? '开始 Clean Install（卸载并安装）...' : '开始安装应用到模拟器...', 'warn', 4000);
    try {
      if (clean) {
        const bid = (UI.bundleInput.value || '').trim();
        if (bid) await doUninstall(true);
      }
      const r = await syncInstallRequest(clean);
      if (r.ok) toast(clean ? 'Clean Install 完成' : '安装完成');
      else toast('安装失败: ' + r.error, 'error', 5000);
      return r;
    } catch (e) {
      toast('安装异常: ' + ((e && e.message) || e), 'error');
      return { ok: false, error: String(e) };
    }
  }

  async function doLaunch(overrideBundle) {
    const bid = String(overrideBundle || UI.bundleInput.value || S.bundleId || '').trim();
    if (!bid) {
      toast('请填写 Bundle ID', 'warn');
      return { ok: false };
    }
    S.bundleId = bid;
    lsSet('bundleId', bid);
    return runControlAction('Launch', async () => {
      const w = !!(UI.waitChk && UI.waitChk.checked);
      const r = await callTool('launch', { bundleId: bid, bundle_id: bid, waitForDebugger: w, wait_for_debugger: w });
      if (rpcOk(r)) return { ok: true, data: r };
      const rest = await window.XCSim.apiRpc('POST', '/devices/' + enc(S.udid) + '/launch', { bundleId: bid, bundle_id: bid, waitForDebugger: w, udid: S.udid });
      if (rpcOk(rest)) return { ok: true, data: rest };
      const args = ['launch'].concat(w ? ['-w'] : [], [S.udid, bid]);
      const sc = await trySimctl(args, S.udid);
      if (sc.ok) return sc;
      return { ok: false, error: errText(rest || r, 'launch 失败') };
    }, '已启动 ' + bid);
  }

  function doTerminate(silent) {
    const bid = String(UI.bundleInput.value || S.bundleId || '').trim();
    if (!bid) {
      if (!silent) toast('请填写 Bundle ID', 'warn');
      return Promise.resolve({ ok: false });
    }
    return runControlAction('Terminate', async () => {
      const r = await deviceAction('terminate', { bundleId: bid, bundle_id: bid }, { toolNames: ['terminate'] });
      if (r.ok) return r;
      const sc = await trySimctl(['terminate', S.udid, bid], S.udid);
      if (sc.ok) return sc;
      return { ok: false, error: r.error || 'terminate 失败' };
    }, silent ? '' : '已终止 ' + bid);
  }

  function doUninstall(silent) {
    const bid = String(UI.bundleInput.value || S.bundleId || '').trim();
    if (!bid) {
      if (!silent) toast('请填写 Bundle ID', 'warn');
      return Promise.resolve({ ok: false });
    }
    return runControlAction('卸载', async () => {
      const r = await deviceAction('uninstall', { bundleId: bid, bundle_id: bid }, { toolNames: ['uninstall'] });
      if (r.ok) return r;
      const sc = await trySimctl(['uninstall', S.udid, bid], S.udid);
      if (sc.ok) return sc;
      return { ok: false, error: r.error || 'uninstall 失败' };
    }, silent ? '' : '已卸载 ' + bid);
  }

  function doGps(setIt) {
    return runControlAction(setIt ? '设置GPS' : '清除GPS', async () => {
      if (!setIt) {
        const r = await callTool(['location', 'gps', 'set_location'], { op: 'clear', clear: true });
        if (rpcOk(r)) return { ok: true };
        const sc = await trySimctl(['location', S.udid, 'clear'], S.udid);
        return sc.ok ? sc : { ok: false, error: sc.error };
      }
      const lat = Number(UI.gpsLat.value), lon = Number(UI.gpsLon.value);
      if (!Number.isFinite(lat) || !Number.isFinite(lon)) return { ok: false, error: '经纬度格式不正确' };
      lsSet('gpsLat', UI.gpsLat.value);
      lsSet('gpsLon', UI.gpsLon.value);
      const r = await callTool(['location', 'gps', 'set_location'], { lat, lon, latitude: lat, longitude: lon, op: 'set' });
      if (rpcOk(r)) return { ok: true };
      const sc = await trySimctl(['location', S.udid, 'set', lat + ',' + lon], S.udid);
      return sc.ok ? sc : { ok: false, error: sc.error };
    }, setIt ? 'GPS 已设置' : 'GPS 已清除');
  }

  function doOpenUrl() {
    const url = (UI.deepLinkInput.value || '').trim();
    if (!url) { toast('请输入 Deep Link URL', 'warn'); return Promise.resolve({ ok: false }); }
    lsSet('deepLink', url);
    return runControlAction('打开链接', async () => {
      const r = await callTool(['open_url', 'deeplink', 'openurl', 'open'], { url, link: url });
      if (rpcOk(r)) return { ok: true };
      const sc = await trySimctl(['openurl', S.udid, url], S.udid);
      return sc.ok ? sc : { ok: false, error: sc.error };
    }, '已打开 URL');
  }

  function doPush() {
    const raw = UI.pushTa.value || '';
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (e) {
      toast('Push JSON 格式无效: ' + e.message, 'error');
      return Promise.resolve({ ok: false });
    }
    const bid = (UI.bundleInput.value || S.bundleId || '').trim();
    lsSet('pushJson', raw);
    return runControlAction('发送Push', async () => {
      const r = await callTool(['push', 'send_push', 'push_notification'], { bundleId: bid, bundle_id: bid, payload: parsed, notification: parsed });
      if (rpcOk(r)) return { ok: true };
      const rest = await window.XCSim.apiRpc('POST', '/devices/' + enc(S.udid) + '/push', { bundleId: bid, payload: parsed, udid: S.udid });
      if (rpcOk(rest)) return { ok: true, data: rest };
      return { ok: false, error: errText(rest || r, 'push 工具不可用') };
    }, 'Push 已发送');
  }

  function doClipboard(op) {
    return runControlAction(op === 'get' ? '读取剪贴板' : '写入剪贴板', async () => {
      const text = UI.clipInput.value || '';
      const r = await callTool(['clipboard', 'pasteboard'], { op, action: op, text, value: text });
      if (rpcOk(r)) {
        if (op === 'get') {
          const u = unwrap(r) || {};
          const val = u.text !== undefined ? u.text : (u.value !== undefined ? u.value : (typeof r.text === 'string' ? r.text : ''));
          if (typeof val === 'string') UI.clipInput.value = val;
        }
        return { ok: true, data: r };
      }
      if (op === 'get') {
        const g = await window.XCSim.apiRpc('GET', '/devices/' + enc(S.udid) + '/clipboard');
        if (rpcOk(g)) {
          const u = unwrap(g) || g;
          if (typeof u === 'string') UI.clipInput.value = u;
          else if (u && typeof u.text === 'string') UI.clipInput.value = u.text;
          return { ok: true, data: g };
        }
      } else {
        const p = await window.XCSim.apiRpc('POST', '/devices/' + enc(S.udid) + '/clipboard', { text });
        if (rpcOk(p)) return { ok: true, data: p };
      }
      return { ok: false, error: 'clipboard 接口不可用' };
    }, op === 'get' ? '已读取剪贴板' : '已写入剪贴板');
  }

  function doStatusBar(op) {
    return runControlAction('状态栏 ' + op, async () => {
      const time = UI.sbTime.value || '9:41';
      const bat = Number(UI.sbBat.value || '100');
      if (op === 'clear') {
        const r = await callTool(['status_bar', 'statusbar'], { op: 'clear', action: 'clear' });
        if (rpcOk(r)) return { ok: true };
        const sc = await trySimctl(['status_bar', S.udid, 'clear'], S.udid);
        return sc.ok ? sc : { ok: false, error: sc.error };
      }
      const r = await callTool(['status_bar', 'statusbar'], { op: 'override', action: 'override', time, battery: bat, batteryLevel: bat });
      if (rpcOk(r)) return { ok: true };
      const sc = await trySimctl(['status_bar', S.udid, 'override', '--time', time, '--batteryLevel', String(bat)], S.udid);
      return sc.ok ? sc : { ok: false, error: sc.error };
    }, '状态栏 ' + op + ' 完成');
  }

  function doFaceId(op) {
    const mapLabel = { enroll: '录入', unenroll: '取消录入', match: '匹配成功', fail: '匹配失败' };
    return runControlAction('Face ID ' + (mapLabel[op] || op), async () => {
      const r = await callTool('faceid', { op, action: op });
      if (rpcOk(r)) return { ok: true, data: r };
      const rest = await window.XCSim.apiRpc('POST', '/devices/' + enc(S.udid) + '/faceid', { op, udid: S.udid });
      if (rpcOk(rest)) return { ok: true, data: rest };
      return { ok: false, error: errText(rest || r, 'faceid 失败') };
    }, 'Face ID: ' + (mapLabel[op] || op));
  }

  async function doSelectorClick() {
    const label = (UI.selectorInput.value || '').trim();
    if (!label) {
      toast('请输入选择器 label 文本', 'warn');
      return { ok: false };
    }
    if (guardControl('选择器点击')) return { ok: false };
    try {
      const r = await window.XCSim.apiRpc('POST', '/devices/' + enc(S.udid) + '/tap_label', { label });
      if (rpcOk(r)) {
        toast('已按选择器点击: ' + label);
        return { ok: true, data: r };
      }
      // Fallback: local AX tree lookup -> tap element center
      const node = matchByLabel(label);
      if (node) {
        await S.sender.sendTap(node.nx, node.ny);
        selectAXNode(node, { skipInspectorFocus: true });
        toast('已通过本地 AX 匹配点击: ' + label);
        return { ok: true };
      }
      toast('tap_label 失败: ' + errText(r, '未找到目标'), 'error');
      return { ok: false, error: errText(r) };
    } catch (e) {
      toast('选择器点击异常: ' + ((e && e.message) || e), 'error');
      return { ok: false };
    }
  }

  function openJsonModal(title, data) {
    openPanelModal(title, (body) => {
      el('pre', { class: 'xcs-pre', text: formatJson(data, 60000) }, body);
    });
  }

  function openPanelModal(title, fillFn) {
    closePanelModal();
    const mask = el('div', { class: 'xcs-modal-mask' }, UI.modalHolder);
    const modal = el('div', { class: 'xcs-modal' }, mask);
    const head = el('div', { class: 'xcs-modal-head' }, modal);
    el('span', { text: title }, head);
    head.appendChild(btn('关闭', 'xcs-sm', () => closePanelModal()));
    const body = el('div', { class: 'xcs-modal-body' }, modal);
    on(mask, 'click', (e) => {
      if (e.target === mask) closePanelModal();
    });
    S.activeModalMask = mask;
    try { fillFn(body); } catch (e) { uiError(e); }
    return mask;
  }

  function closePanelModal() {
    if (S.activeModalMask) {
      try { S.activeModalMask.remove(); } catch (_) {}
      S.activeModalMask = null;
    }
  }

  // ---------- Connection & devices ----------

  async function ensureTunnel(force) {
    const now = Date.now();
    if (!force && S.tunnel && S.tunnel.url && now - S.lastEnsureAt < 8000) return { ok: true, tunnel: S.tunnel };
    const X = window.XCSim;
    const r = await X.ensure();
    const data = r && r.data;
    const url = data && typeof data.url === 'string' ? data.url.replace(/\/+$/, '') : '';
    if (!r || !r.ok || !data || data.ok === false || !url) {
      const err = (data && data.error) || (r && r.error) || (url ? '' : 'Agent 未返回隧道地址 url');
      S.connected = false;
      S.lastError = '连接模拟器 Agent 失败: ' + String(err || 'ensure 返回失败');
      updateStatusUI();
      return { ok: false, error: S.lastError, raw: r };
    }
    S.tunnel = { url, token: data.token || '', raw: data };
    S.lastEnsureAt = now;
    if (Array.isArray(data.devices) && data.devices.length) {
      updateDevices(data.devices);
    }
    S.lastError = '';
    return { ok: true, tunnel: S.tunnel, devices: S.devices };
  }

  function extractDeviceArray(resp) {
    if (!resp) return null;
    if (Array.isArray(resp)) return resp;
    const u = unwrap(resp);
    if (Array.isArray(u)) return u;
    if (u && typeof u === 'object') {
      for (const k of ['devices', 'items', 'list']) {
        if (Array.isArray(u[k])) return u[k];
      }
      if (u.data && typeof u.data === 'object' && Array.isArray(u.data.devices)) return u.data.devices;
    }
    return null;
  }

  function normalizeDevice(d) {
    if (!d || typeof d !== 'object') return null;
    const udid = deviceUdid(d);
    if (!udid) return null;
    const row = Object.assign({}, d);
    row.udid = udid;
    if (row.name === undefined || row.name === '') row.name = udid;
    if (row.state === undefined) {
      if (row.stateNumber === 3) row.state = 'Booted';
      else if (row.stateNumber === 1) row.state = 'Shutdown';
    }
    if (isProtectedRow(d, udid)) row.protected = true;
    return row;
  }

  function updateDevices(list) {
    if (!Array.isArray(list)) return;
    const out = [];
    for (const item of list) {
      const n = normalizeDevice(item);
      if (n) out.push(n);
    }
    S.devices = out;
    const sig = out.map((d) => d.udid + ':' + (d.state || '') + ':' + (d.protected ? '1' : '0')).join('|');
    const curVal = S.udid || UI.deviceSelect.value || '';
    if (sig !== S.deviceSig) {
      S.deviceSig = sig;
      UI.deviceSelect.textContent = '';
      for (const d of out) {
        const label = (d.name || d.udid) + ' · ' + (d.state || '未知') + (isProtectedRow(d, d.udid) ? ' · 🔒 保护' : '');
        el('option', { value: d.udid, text: label }, UI.deviceSelect);
      }
    }
    if (curVal) {
      const found = out.some((d) => d.udid === curVal);
      if (found) UI.deviceSelect.value = curVal;
      else if (!out.length) el('option', { value: curVal, text: curVal }, UI.deviceSelect);
    }
    if (S.udid) {
      const cur = findDeviceRow(S.udid);
      if (cur) S.deviceInfo = cur;
    }
    refreshControlStates();
  }

  async function fetchDevicesFromTunnel(tunnel) {
    try {
      const r = await window.XCSim.httpJson(tunnel.url + '/devices?token=' + enc(tunnel.token), { method: 'GET', timeoutMs: 8000 });
      if (r.ok && r.data) {
        const arr = extractDeviceArray(r.data);
        if (arr && arr.length) return arr;
      }
    } catch (_) {}
    return null;
  }

  async function refreshDevices(manual) {
    const X = window.XCSim;
    const r = await X.apiRpc('GET', '/devices');
    let arr = extractDeviceArray(r);
    if (!arr || !arr.length) {
      if (S.tunnel && S.tunnel.url) {
        const direct = await fetchDevicesFromTunnel(S.tunnel);
        if (direct && direct.length) arr = direct;
      }
    }
    if (!arr || !arr.length) {
      const st = await X.status();
      if (st && st.ok && st.data && Array.isArray(st.data.devices)) arr = st.data.devices;
      else if (!S.tunnel || !S.tunnel.url) {
        if (manual) toast('拉取 /devices 失败: ' + errText(r, '无设备返回'), 'warn');
      }
    }
    if (arr && arr.length) updateDevices(arr);
    return S.devices;
  }

  function pickDefaultUdid(devices) {
    const nonProtected = devices.filter((d) => !isProtectedRow(d, d.udid));
    const pool = nonProtected.length ? nonProtected : devices;
    const remembered = lsGet('lastUdid', '');
    if (remembered) {
      const hit = devices.find((d) => d.udid.toUpperCase() === remembered.toUpperCase());
      if (hit && !isProtectedRow(hit, hit.udid)) return hit.udid;
    }
    const booted = pool.find((d) => String(d.state || '') === 'Booted' || d.stateNumber === 3);
    if (booted) return booted.udid;
    if (pool.length) return pool[0].udid;
    return devices.length ? devices[0].udid : '';
  }

  function startVideoStream() {
    if (!S.tunnel || !S.tunnel.url || !S.udid) return false;
    if (S.viewMode === 'grid') return false;
    try {
      const p = S.player.start({ url: S.tunnel.url, token: S.tunnel.token, udid: S.udid });
      if (p && typeof p.catch === 'function') p.catch((e) => onStreamError(e));
      S.connected = true;
      S.player._xcStreamGen = S.connectGen;
      return true;
    } catch (e) {
      onStreamError(e);
      return false;
    }
  }

  function onStreamError(err) {
    const msg = err && err.message ? err.message : String(err);
    S.connected = false;
    S.lastError = '视频流启动失败: ' + msg;
    updateStatusUI();
  }

  function connect(udid, forceEnsure) {
    return doConnect(udid, forceEnsure).catch((e) => {
      const msg = (e && e.message) || String(e);
      S.connecting = false;
      S.connected = false;
      S.lastError = '连接异常: ' + msg;
      updateStatusUI();
      return { ok: false, error: S.lastError };
    });
  }

  async function doConnect(udid, forceEnsure) {
    if (!S.built) buildDom();
    const gen = ++S.connectGen;
    S.connecting = true;
    updateStatusUI();

    const et = await ensureTunnel(!!forceEnsure || !S.tunnel);
    if (gen !== S.connectGen) return { ok: false, cancelled: true, error: '已被新的连接取代' };
    if (!et.ok) {
      S.connecting = false;
      S.player.stop();
      updateStatusUI();
      return { ok: false, error: et.error };
    }

    await refreshDevices(false);
    if (gen !== S.connectGen) return { ok: false, cancelled: true };

    let target = '';
    if (udid && typeof udid === 'string') target = udid;
    else if (S.udid && (!S.devices.length || findDeviceRow(S.udid))) target = S.udid;
    else target = pickDefaultUdid(S.devices);

    if (!target) {
      S.connecting = false;
      S.connected = false;
      S.lastError = '没有发现可用的模拟器设备（请先在 Xcode / simctl 中创建模拟器）';
      updateStatusUI();
      return { ok: false, error: S.lastError };
    }

    const changedDevice = S.udid !== target;
    S.udid = target;
    S.deviceInfo = findDeviceRow(target) || { udid: target, name: target };
    lsSet('lastUdid', target);
    if (S.devices.some((d) => d.udid === target)) UI.deviceSelect.value = target;

    if (S.viewMode === 'grid') {
      stopGridMode();
      S.viewMode = 'screen';
      applyViewVisibility();
    }

    S.player.stop();
    S.sender.setTarget({ url: S.tunnel.url, token: S.tunnel.token, udid: target }, target);
    S.sender.enabled = true;
    S.logLastSeq = 0;
    if (changedDevice) {
      S.logLines = [];
      if (UI.logList) UI.logList.textContent = '';
      S.crashKnown = new Set();
      S.crashInit = false;
      S.crashUnread = [];
      clearAXSelection();
      S.axRaw = null;
      S.axRootNodes = [];
      S.axFlat = [];
      S.axLastFetchAt = 0;
    }

    refreshControlStates();
    updateStatusUI();
    startVideoStream();
    S.connecting = false;
    S.connected = true;
    S.lastError = '';
    startSessionIntervals();
    updateStatusUI();

    fetchAX().catch(() => {});
    fetchCrashes().catch(() => {});
    if (S.viewMode === 'logs') ensureLogTimer(true);

    return { ok: true, udid: S.udid, url: S.tunnel.url, token: S.tunnel.token };
  }

  function startSessionIntervals() {
    clearAllIntervals();
    if (!S.mounted) return;
    // Metrics & connection state refresh
    addInterval(() => { updateStatusUI(); }, 500);

    // RTT probe via direct lightweight GET when idle
    addInterval(() => {
      if (!S.mounted || !S.connected || !S.tunnel || document.hidden) return;
      if (Date.now() - (S.sender._lastRttSentAt || 0) < 2000) return;
      const t0 = performance.now();
      fetch(S.tunnel.url + '/devices?token=' + enc(S.tunnel.token), { method: 'GET', cache: 'no-store' })
        .then(() => {
          const ms = performance.now() - t0;
          if (S.player) S.player.setRtt(ms);
          if (S.sender && !S.sender.rttMs) S.sender.rttMs = ms;
          updateStatusUI();
        })
        .catch(() => {});
    }, 3500);

    // Device list silent refresh
    addInterval(() => {
      if (!S.mounted || !S.connected || document.hidden) return;
      refreshDevices(false).catch(() => {});
    }, 10000);

    // Crash report polling every 10s
    addInterval(() => {
      if (!S.mounted || !S.connected || !S.udid || document.hidden) return;
      fetchCrashes().catch(() => {});
    }, 10000);

    if (S.viewMode === 'logs') ensureLogTimer(false);
  }

  function refreshControlStates() {
    if (!S.built) return;
    const prot = isProtectedCurrent();
    const nodes = S.root.querySelectorAll('[data-sim-ctrl="1"]');
    for (const n of nodes) {
      n.disabled = prot;
      n.classList.toggle('xcs-protected-disabled', prot);
    }
    UI.protectedBanner.style.display = prot ? 'flex' : 'none';
  }

  function updateStatusUI() {
    if (!S.built || !UI.badgeMode) return;
    const p = S.player;
    const mode = p ? p.mode : 'none';
    UI.badgeMode.textContent = modeLabel(mode);
    const fps = p ? (Math.round((p.fps || 0) * 10) / 10) : 0;
    UI.badgeFps.textContent = 'FPS ' + fps;
    const rtt = Math.round((p && p.rttMs) || (S.sender && S.sender.rttMs) || 0);
    UI.badgeRtt.textContent = rtt > 0 ? ('RTT ' + rtt + 'ms') : 'RTT --ms';
    const w = p ? (p.videoW || (p.canvas && p.canvas.width) || 0) : 0;
    const h = p ? (p.videoH || (p.canvas && p.canvas.height) || 0) : 0;
    UI.badgeRes.textContent = w && h ? (w + '×' + h) : '--×--';

    UI.dot.classList.remove('xcs-on', 'xcs-busy', 'xcs-err');
    if (S.connecting || (p && p.running && !S.connected)) UI.dot.classList.add('xcs-busy');
    else if (S.connected && S.player && S.player.running) UI.dot.classList.add('xcs-on');
    else if (S.lastError) UI.dot.classList.add('xcs-err');

    const devName = (S.deviceInfo && S.deviceInfo.name) || S.udid || '未选择设备';
    UI.cornerTag.textContent = devName + (S.udid ? ' (' + String(S.udid).slice(0, 8) + '…)' : '') + ' · ' + modeLabel(mode) + (S.keyboardCapture ? ' · 键盘捕获' : '');
    UI.deviceSelect.title = S.udid || '';

    if (S.lastError && !S.connected) {
      UI.errorBanner.style.display = 'flex';
      UI.errorText.textContent = S.lastError;
    } else {
      UI.errorBanner.style.display = 'none';
    }

    if (S.crashUnread.length > 0) {
      UI.crashBanner.style.display = 'flex';
      UI.crashBanner.textContent = '检测到崩溃报告 (' + S.crashUnread.length + ') — 点击查看详情';
    } else {
      UI.crashBanner.style.display = 'none';
    }
    updateAXBar();
  }

  // ---------- Input: pointer, wheel, keyboard ----------

  function clamp01Local(v) {
    const n = Number(v);
    if (!Number.isFinite(n)) return 0;
    return n < 0 ? 0 : n > 1 ? 1 : n;
  }

  function eventToNorm(e) {
    if (!S.player || typeof S.player.getVideoRect !== 'function') return null;
    const rect = S.player.getVideoRect();
    if (!rect || !(rect.width > 0) || !(rect.height > 0)) return null;
    return { x: (e.clientX - rect.left) / rect.width, y: (e.clientY - rect.top) / rect.height };
  }

  function placeDot(pointerId, nx, ny) {
    const host = S.player ? S.player.box : UI.stage;
    if (!host) return;
    const posLeft = (clamp01Local(nx) * 100).toFixed(3) + '%';
    const posTop = (clamp01Local(ny) * 100).toFixed(3) + '%';
    let dot = S.dots.get(pointerId);
    if (!dot || dot.parentNode !== host) {
      dot = el('div', { class: 'xcs-tdot' }, host);
      S.dots.set(pointerId, dot);
    }
    dot.style.left = posLeft;
    dot.style.top = posTop;
  }

  function fadeDot(pointerId) {
    const dot = S.dots.get(pointerId);
    if (!dot) return;
    S.dots.delete(pointerId);
    try { dot.classList.add('xcs-out'); } catch (_) {}
    setTimeout(() => { try { dot.remove(); } catch (_) {} }, 150);
  }

  function clearAllDots() {
    for (const [, dot] of S.dots) {
      try { dot.remove(); } catch (_) {}
    }
    S.dots.clear();
  }

  function bindStageEvents() {
    const stage = UI.stage;

    on(stage, 'pointerdown', (e) => {
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      try { stage.focus({ preventScroll: true }); } catch (_) { try { stage.focus(); } catch (__) {} }
      if (e.cancelable) e.preventDefault();

      const pt = eventToNorm(e);
      if (!pt || pt.x < 0 || pt.x > 1 || pt.y < 0 || pt.y > 1) return;

      if (S.selectOnly) {
        ensureAXCache();
        const node = matchAXAt(pt.x, pt.y);
        if (node) {
          selectAXNode(node, { fromCanvas: true });
          toast('已选中: ' + (node.role || '') + (node.label ? ' · ' + node.label : ''));
        } else {
          clearAXSelection();
          toast('该位置未匹配到 AX 元素（可点「刷新 AX」重试）', 'warn');
        }
        return;
      }

      if (guardControl('触控')) return;

      try { stage.setPointerCapture(e.pointerId); } catch (_) {}
      S.touch.down(e.pointerId, pt.x, pt.y, { altKey: !!e.altKey });
      placeDot(e.pointerId, pt.x, pt.y);
    });

    on(stage, 'pointermove', (e) => {
      const pt = eventToNorm(e);
      const isDown = S.touch && S.touch.activePointers.has(e.pointerId);
      if (isDown) {
        if (e.pointerType === 'mouse' && !(e.buttons & 1)) {
          S.touch.up(e.pointerId).catch(() => {});
          fadeDot(e.pointerId);
          return;
        }
        if (pt) {
          S.touch.move(e.pointerId, clamp01Local(pt.x), clamp01Local(pt.y));
          placeDot(e.pointerId, pt.x, pt.y);
        }
      }

      if ((S.pickerEnabled || S.selectOnly) && pt && pt.x >= 0 && pt.x <= 1 && pt.y >= 0 && pt.y <= 1) {
        const now = Date.now();
        if (now - S.lastHoverAt >= 80) {
          S.lastHoverAt = now;
          ensureAXCacheThrottled();
          const node = matchAXAt(pt.x, pt.y);
          if (node !== S.axHoverNode) {
            S.axHoverNode = node;
            drawHoverBox(node);
          }
        }
      } else if (S.axHoverNode) {
        clearAXHover();
      }
    });

    const endPointer = (e) => {
      const had = S.touch && S.touch.activePointers.has(e.pointerId);
      if (had) {
        const pt = e.type === 'pointercancel' ? null : eventToNorm(e);
        const cx = pt ? clamp01Local(pt.x) : undefined;
        const cy = pt ? clamp01Local(pt.y) : undefined;
        S.touch.up(e.pointerId, cx, cy).catch(() => {});
      }
      fadeDot(e.pointerId);
      try { stage.releasePointerCapture(e.pointerId); } catch (_) {}
    };
    on(stage, 'pointerup', endPointer);
    on(stage, 'pointercancel', endPointer);
    on(stage, 'lostpointercapture', (e) => {
      if (S.touch && S.touch.activePointers.has(e.pointerId)) {
        S.touch.up(e.pointerId).catch(() => {});
      }
      fadeDot(e.pointerId);
    });

    on(stage, 'contextmenu', (e) => {
      if (e.preventDefault) e.preventDefault();
    });

    on(stage, 'wheel', (e) => {
      if (e.preventDefault) e.preventDefault();
      if (e.stopPropagation) e.stopPropagation();
      if (guardControl('滚轮')) return;
      const unit = e.deltaMode === 1 ? 40 : e.deltaMode === 2 ? 400 : 1;
      S.wheelDx += (Number(e.deltaX) || 0) * unit;
      S.wheelDy += (Number(e.deltaY) || 0) * unit;
      const wpt = eventToNorm(e);
      if (wpt) { S.wheelX = clamp01Local(wpt.x); S.wheelY = clamp01Local(wpt.y); }
      if (!S.wheelTimer) {
        S.wheelTimer = addTimeout(() => {
          S.wheelTimer = null;
          const dx = S.wheelDx, dy = S.wheelDy, wx = S.wheelX, wy = S.wheelY;
          S.wheelDx = 0;
          S.wheelDy = 0;
          if ((dx || dy) && S.sender && !isProtectedCurrent()) {
            S.sender.sendScroll(dx, dy, wx, wy).catch(() => {});
          }
        }, 16);
      }
    }, { passive: false });

    on(stage, 'keydown', (e) => {
      if (isInputTarget(e.target)) return;
      if (e.ctrlKey || e.metaKey) return; // Let IDE shortcuts like Ctrl+S pass through
      if (!S.keyboardCapture) return;
      if (isProtectedCurrent()) return;
      const handled = S.kb.keyDown(e);
      if (handled) {
        if (e.preventDefault) e.preventDefault();
        if (e.stopPropagation) e.stopPropagation();
      }
    });

    on(stage, 'keyup', (e) => {
      if (isInputTarget(e.target)) return;
      if ((e.ctrlKey || e.metaKey) && !S.kb.pressed.has(e.code || '')) return;
      if (!S.keyboardCapture && !S.kb.pressed.has(e.code || '')) return;
      const handled = S.kb.keyUp(e);
      if (handled) {
        if (e.preventDefault) e.preventDefault();
        if (e.stopPropagation) e.stopPropagation();
      }
    });
  }

  function bindWindowListeners() {
    unbindWindowListeners();
    const add = (target, ev, fn, opts) => {
      target.addEventListener(ev, fn, opts);
      S.windowCleanups.push(() => {
        try { target.removeEventListener(ev, fn, opts); } catch (_) {}
      });
    };
    add(window, 'blur', () => {
      if (S.touch) S.touch.releaseAll();
      if (S.kb) S.kb.releaseAll();
      clearAllDots();
    });
    add(document, 'visibilitychange', () => {
      if (document.hidden) {
        if (S.touch) S.touch.releaseAll();
        if (S.kb) S.kb.releaseAll();
      }
    });
    add(window, 'pagehide', () => {
      if (S.touch) S.touch.releaseAll();
      if (S.kb) S.kb.releaseAll();
    });
  }

  function unbindWindowListeners() {
    for (const fn of S.windowCleanups.splice(0)) {
      try { fn(); } catch (_) {}
    }
  }

  // ---------- AX tree, matching, highlights, Inspector ----------

  function firstString(obj, keys) {
    if (!obj) return '';
    for (const k of keys) {
      const v = obj[k];
      if (typeof v === 'string' && v) return v;
    }
    return '';
  }

  function toNum(v) {
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }

  function rawRectOf(item) {
    if (!item || typeof item !== 'object') return null;
    const f = item.frame || item.bounds || item.rect || item.frameInWindow || item.boundingBox;
    let x = null, y = null, w = null, h = null;
    if (f && typeof f === 'object') {
      const o = f.origin && typeof f.origin === 'object' ? f.origin : f;
      const s = f.size && typeof f.size === 'object' ? f.size : f;
      x = toNum(o.x !== undefined ? o.x : o.left);
      y = toNum(o.y !== undefined ? o.y : o.top);
      w = toNum(s.width !== undefined ? s.width : s.w);
      h = toNum(s.height !== undefined ? s.height : s.h);
    } else if (Array.isArray(f) && f.length >= 4) {
      x = toNum(f[0]); y = toNum(f[1]); w = toNum(f[2]); h = toNum(f[3]);
    }
    if (x === null) x = toNum(item.x !== undefined ? item.x : item.left);
    if (y === null) y = toNum(item.y !== undefined ? item.y : item.top);
    if (w === null) w = toNum(item.width !== undefined ? item.width : item.w);
    if (h === null) h = toNum(item.height !== undefined ? item.height : item.h);
    if (x !== null && y !== null && w !== null && h !== null && w >= 0 && h >= 0) {
      return { x, y, w, h };
    }
    if (item.nx !== undefined || item.ny !== undefined) {
      const cx = toNum(item.nx) || 0, cy = toNum(item.ny) || 0;
      let nw = toNum(item.nw !== undefined ? item.nw : item.width);
      let nh = toNum(item.nh !== undefined ? item.nh : item.height);
      if (nw === null) nw = 0.1;
      if (nh === null) nh = 0.05;
      if (nw > 2) nw = nw / S.axLW;
      if (nh > 2) nh = nh / S.axLH;
      return { nx: cx, ny: cy, nw, nh, isCenterNorm: true };
    }
    return null;
  }

  function normalizeAXResponse(raw) {
    let d = raw;
    if (d && d.data && typeof d.data === 'object' && !Array.isArray(d.data) && (d.data.elements || d.data.tree || d.data.root || d.data.ax)) {
      d = d.data;
    } else if (d) {
      const u = unwrap(d);
      if (u && typeof u === 'object') d = u;
    }
    S.axRaw = raw || d;

    // Collect raw item list from various layouts
    let topArray = null;
    let rootObj = null;
    if (Array.isArray(d)) topArray = d;
    else if (d && typeof d === 'object') {
      for (const k of ['elements', 'items', 'nodes', 'list']) {
        if (Array.isArray(d[k])) { topArray = d[k]; break; }
      }
      if (!topArray && d.data && Array.isArray(d.data)) topArray = d.data;
      if (!topArray) {
        for (const k of ['tree', 'root', 'rootNode', 'hierarchy', 'ax']) {
          if (d[k] && typeof d[k] === 'object') { rootObj = d[k]; break; }
        }
      }
    }

    // Estimate logical dimensions
    let lw = toNum(d && (d.logicalWidth || d.logical_width || d.pointWidth || d.screenWidth)) || null;
    let lh = toNum(d && (d.logicalHeight || d.logical_height || d.pointHeight || d.screenHeight)) || null;
    const scale = toNum(d && (d.scale || d.scaleFactor)) || 0;

    // Gather sample frames to calibrate scale
    const samples = [];
    const scanSample = (it) => {
      if (!it || typeof it !== 'object') return;
      const r = rawRectOf(it);
      if (r && !r.isCenterNorm) samples.push(r);
      const ch = it.children || it.subviews || it.nodes || it.childElements || (Array.isArray(it.elements) ? it.elements : null);
      if (Array.isArray(ch) && samples.length < 400) for (const c of ch) scanSample(c);
    };
    const scanPool = topArray || (rootObj ? [rootObj] : []);
    for (const it of scanPool) scanSample(it);
    if (samples.length > 400) samples.length = 400;

    const normSampleCount = samples.filter((r) => r.w <= 1.5 && r.h <= 1.5 && r.x <= 1.2 && r.y <= 1.2 && (r.w < 0.95 || r.h < 0.95 || lw > 10)).length;
    const isNormGeom = samples.length > 0 && normSampleCount >= Math.max(1, Math.floor(samples.length * 0.6));

    let maxRight = 0, maxBottom = 0;
    for (const r of samples) {
      if (!isNormGeom) {
        if (r.x + r.w > maxRight && r.x + r.w < 100000) maxRight = r.x + r.w;
        if (r.y + r.h > maxBottom && r.y + r.h < 100000) maxBottom = r.y + r.h;
      }
    }

    const explicitW = toNum(d && d.width);
    const explicitH = toNum(d && d.height);
    if (lw === null) {
      if (explicitW) {
        if (maxRight > explicitW * 0.7 && maxRight < explicitW * 1.3) lw = explicitW;
        else if (scale >= 1 && Math.abs(maxRight - explicitW / scale) < explicitW / scale * 0.35) lw = explicitW / scale;
        else if (explicitW > 2000 && maxRight > 200) lw = maxRight || explicitW / 3;
        else lw = explicitW;
      } else lw = maxRight > 10 ? maxRight : 390;
    }
    if (lh === null) {
      if (explicitH) {
        if (maxBottom > explicitH * 0.7 && maxBottom < explicitH * 1.3) lh = explicitH;
        else if (scale >= 1 && Math.abs(maxBottom - explicitH / scale) < explicitH / scale * 0.35) lh = explicitH / scale;
        else if (explicitH > 2000 && maxBottom > 200) lh = maxBottom || explicitH / 3;
        else lh = explicitH;
      } else lh = maxBottom > 10 ? maxBottom : 844;
    }
    if (lw <= 0) lw = 390;
    if (lh <= 0) lh = 844;

    // Check if frames are in raw pixels relative to explicit pixel width (e.g. width=1170 while logicalWidth=390)
    if (explicitW && !toNum(d && d.logicalWidth) && lw === explicitW && scale >= 2 && maxRight <= lw / scale * 1.3) {
      lw = lw / scale;
    }
    S.axLW = lw;
    S.axLH = lh;

    const nodesOut = [];
    const flatOut = [];
    let counter = 0;
    let hasNested = false;

    const childListOf = (it) => {
      if (!it || typeof it !== 'object') return null;
      for (const k of ['children', 'subviews', 'nodes', 'childElements']) {
        if (Array.isArray(it[k])) return it[k];
      }
      if (Array.isArray(it.elements) && topArray !== it.elements) return it.elements;
      return null;
    };

    const buildNode = (it, depth, parent) => {
      if (!it || typeof it !== 'object') return null;
      const ch = childListOf(it);
      if (ch && ch.length) hasNested = true;
      const idx = counter++;
      const r = rawRectOf(it);
      let left = 0, top = 0, nw = 0, nh = 0, x = 0, y = 0, w = 0, h = 0;
      if (r) {
        if (r.isCenterNorm) {
          nw = Math.max(0, r.nw); nh = Math.max(0, r.nh);
          left = r.nx - nw / 2; top = r.ny - nh / 2;
          w = nw * lw; h = nh * lh;
          x = left * lw; y = top * lh;
        } else if (isNormGeom && r.w <= 1.5 && r.h <= 1.5 && r.x <= 1.2 && r.y <= 1.2) {
          left = r.x; top = r.y; nw = r.w; nh = r.h;
          x = left * lw; y = top * lh; w = nw * lw; h = nh * lh;
        } else {
          x = r.x; y = r.y; w = r.w; h = r.h;
          left = r.x / lw; top = r.y / lh; nw = r.w / lw; nh = r.h / lh;
        }
      }
      const label = firstString(it, ['label', 'accessibilityLabel', 'title', 'text', 'name']);
      const identifier = firstString(it, ['identifier', 'accessibilityIdentifier', 'testID', 'testId', 'automationId']);
      const role = firstString(it, ['role', 'type', 'roleDescription', 'className', 'class']) || 'Element';
      const value = typeof it.value === 'string' ? it.value : (it.value !== undefined && typeof it.value !== 'object' ? String(it.value) : '');
      const node = {
        key: 'ax' + idx,
        role,
        label,
        identifier,
        value,
        nx: left + nw / 2,
        ny: top + nh / 2,
        nw: Math.max(0, nw),
        nh: Math.max(0, nh),
        left,
        top,
        x, y, w, h,
        depth,
        raw: it,
        children: [],
      };
      nodesOut.push(node);
      if (nw > 0 && nh > 0) flatOut.push(node);
      if (ch && ch.length) {
        for (const c of ch) {
          const cn = buildNode(c, depth + 1, node);
          if (cn) node.children.push(cn);
        }
      }
      return node;
    };

    let roots = [];
    if (topArray) {
      // Detect flat array with depth/level fields and no nested children
      const anyDepth = topArray.some((it) => it && typeof it === 'object' && (it.depth !== undefined || it.level !== undefined || it.indent !== undefined));
      if (anyDepth && !hasNested) {
        const stack = [];
        const rootList = [];
        for (const it of topArray) {
          const dRaw = it ? (it.depth !== undefined ? it.depth : (it.level !== undefined ? it.level : it.indent)) : 0;
          let depth = Math.max(0, Number(dRaw) || 0);
          if (stack.length === 0 && rootList.length === 0) depth = 0;
          while (stack.length && stack[stack.length - 1].depth >= depth) stack.pop();
          const parentNode = stack.length ? stack[stack.length - 1].node : null;
          const realDepth = parentNode ? parentNode.depth + 1 : 0;
          const n = buildNode(it, realDepth, parentNode);
          if (!n) continue;
          if (parentNode) parentNode.children.push(n);
          else rootList.push(n);
          stack.push({ depth, node: n });
        }
        roots = rootList;
      } else {
        for (const it of topArray) {
          const n = buildNode(it, 0, null);
          if (n) roots.push(n);
        }
      }
    } else if (rootObj) {
      const n = buildNode(rootObj, 0, null);
      if (n) roots = [n];
    }

    S.axRootNodes = roots;
    // For hit-testing use all nodes with positive area (smallest containing rect wins)
    S.axFlat = flatOut.length ? flatOut : nodesOut.filter((n) => n.nw > 0 && n.nh > 0);

    // Initialize expanded set for top levels
    S.axExpanded = new Set();
    for (const n of roots) {
      S.axExpanded.add(n.key);
      for (const c of n.children) S.axExpanded.add(c.key);
    }
    S.axExpandedInit = true;
    S.axLastFetchAt = Date.now();

    if (S.axSelected) {
      const found = S.axFlat.find((n) => n.key === S.axSelected.key) || matchByIdentity(S.axSelected);
      S.axSelected = found || null;
    }
    drawSelectionBox();
    refreshInspectorDom();
    return { roots, flat: S.axFlat, logicalWidth: S.axLW, logicalHeight: S.axLH };
  }

  function matchByIdentity(prev) {
    if (!prev) return null;
    for (const n of S.axFlat) {
      if (n.identifier && prev.identifier && n.identifier === prev.identifier) return n;
      if (n.role === prev.role && n.label === prev.label && Math.abs(n.nx - prev.nx) < 0.01 && Math.abs(n.ny - prev.ny) < 0.01) return n;
    }
    return null;
  }

  function matchByLabel(text) {
    if (!text) return null;
    const q = String(text).toLowerCase();
    for (const n of S.axFlat) {
      if (n.label === text) return n;
    }
    for (const n of S.axFlat) {
      if (n.label && n.label.toLowerCase().includes(q)) return n;
      if (n.identifier && n.identifier.toLowerCase() === q) return n;
    }
    return null;
  }

  function matchAXAt(nx, ny) {
    let best = null, bestArea = Infinity, bestDepth = -1;
    for (const n of S.axFlat) {
      const l = n.left, t = n.top, w = n.nw, h = n.nh;
      if (w <= 0 || h <= 0 || w > 1.6 || h > 1.6) continue;
      if (nx >= l - 0.002 && nx <= l + w + 0.002 && ny >= t - 0.002 && ny <= t + h + 0.002) {
        const area = w * h;
        if (area < bestArea - 1e-9 || (Math.abs(area - bestArea) <= 1e-9 && n.depth > bestDepth)) {
          best = n; bestArea = area; bestDepth = n.depth;
        }
      }
    }
    if (best) return best;
    // Fallback: close to element center
    let bestD = 0.05;
    for (const n of S.axFlat) {
      const d = Math.hypot(n.nx - nx, n.ny - ny);
      if (d < bestD) { bestD = d; best = n; }
    }
    return best;
  }

  function drawBoxInLayer(layer, node, isHover) {
    layer.textContent = '';
    if (!node) return;
    const w = Math.max(0.4, node.nw * 100);
    const h = Math.max(0.4, node.nh * 100);
    const left = Math.max(0, Math.min(100, node.left * 100));
    const top = Math.max(0, Math.min(100, node.top * 100));
    const box = el('div', { class: 'xcs-ax-box' + (isHover ? ' xcs-hover' : '') }, layer);
    box.style.left = left + '%';
    box.style.top = top + '%';
    box.style.width = Math.min(w, 100 - left) + '%';
    box.style.height = Math.min(h, 100 - top) + '%';
    const parts = [node.role || 'Element'];
    if (node.label) parts.push(node.label);
    if (node.identifier) parts.push('#' + node.identifier);
    const lbl = el('div', { class: 'xcs-ax-lbl', text: parts.join(' · ') }, box);
    if (top < 0.07) {
      lbl.style.bottom = 'auto';
      lbl.style.top = 'calc(100% + 2px)';
    }
  }

  function drawSelectionBox() {
    if (!UI.axLayer) return;
    drawBoxInLayer(UI.axLayer, S.axSelected, false);
    updateAXBar();
    refreshInspectorDetail();
    refreshInspectorSelectionClasses();
  }

  function drawHoverBox(node) {
    if (!S.player || !S.player.box) return;
    let layer = UI.axHoverLayer;
    if (!layer || layer.parentNode !== S.player.box) {
      layer = el('div', { class: 'xcs-ax-layer', style: { zIndex: '5' } }, S.player.box);
      UI.axHoverLayer = layer;
    }
    drawBoxInLayer(layer, node, true);
  }

  function clearAXHover() {
    S.axHoverNode = null;
    if (UI.axHoverLayer) UI.axHoverLayer.textContent = '';
  }

  function selectAXNode(node, opts) {
    S.axSelected = node;
    drawSelectionBox();
    if (node) {
      S.axExpanded.add(node.key);
      for (const r of S.axRootNodes) expandAncestors(r, node.key);
    }
    if (S.insp && S.insp.treeEl) renderInspectorTree();
  }

  function expandAncestors(root, targetKey) {
    if (root.key === targetKey) return true;
    for (const c of root.children || []) {
      if (expandAncestors(c, targetKey)) {
        S.axExpanded.add(root.key);
        return true;
      }
    }
    return false;
  }

  function clearAXSelection() {
    S.axSelected = null;
    if (UI.axLayer) UI.axLayer.textContent = '';
    updateAXBar();
    refreshInspectorDetail();
    refreshInspectorSelectionClasses();
  }

  function updateAXBar() {
    if (!UI.axBar) return;
    if (!S.axSelected) {
      UI.axBar.style.display = 'none';
      return;
    }
    const n = S.axSelected;
    UI.axBar.style.display = 'flex';
    UI.axBarLabel.textContent = (n.role || 'Element') + (n.label ? ' · ' + n.label : '') + (n.identifier ? ' · #' + n.identifier : '') +
      '  [' + Math.round(n.x) + ',' + Math.round(n.y) + ' ' + Math.round(n.w) + '×' + Math.round(n.h) + ']';
  }

  function fetchAX() {
    const X = window.XCSim;
    if (!X || !S.udid) return Promise.resolve({ ok: false, error: '未选择设备 UDID' });
    if (S.axFetchBusy && S._axPromise) return S._axPromise;
    S.axFetchBusy = true;
    const udidAtStart = S.udid;
    S._axPromise = X.apiRpc('GET', '/devices/' + enc(udidAtStart) + '/ax')
      .then((r) => {
        if (r && rpcOk(r) && S.udid === udidAtStart) {
          try { normalizeAXResponse(r); } catch (e) { uiError(e); }
        }
        return r;
      })
      .catch((e) => ({ ok: false, error: String((e && e.message) || e) }))
      .finally(() => {
        S.axFetchBusy = false;
        S._axPromise = null;
      });
    return S._axPromise;
  }

  function ensureAXCache() {
    if (S.axFetchBusy || !S.udid) return;
    if (!S.axRaw || Date.now() - S.axLastFetchAt > 5000) fetchAX().catch(() => {});
  }

  function ensureAXCacheThrottled() {
    if (S.axFetchBusy || !S.udid) return;
    if (!S.axRaw || Date.now() - S.axLastFetchAt > 15000) fetchAX().catch(() => {});
  }

  function tapSelectedAX() {
    if (!S.axSelected || !S.sender) return Promise.resolve(false);
    if (guardControl('点击控件')) return Promise.resolve(false);
    const n = S.axSelected;
    return S.sender.sendTap(n.nx, n.ny).then((ok) => {
      toast(ok ? '已点击: ' + (n.label || n.role) : '点击发送失败', ok ? undefined : 'error');
      return ok;
    }).catch((e) => {
      toastErrorOnce('点击失败: ' + ((e && e.message) || e));
      return false;
    });
  }

  function toastErrorOnce(msg) {
    toast(msg, 'error');
  }

  function renderAXInspector(containerEl) {
    if (!containerEl) return;
    if (!S.built) {
      try { buildDom(); } catch (e) { uiError(e); }
    }
    containerEl.textContent = '';
    const wrap = el('div', { class: 'xcs-ins' }, containerEl);
    const bar = el('div', { class: 'xcs-ins-bar' }, wrap);
    const refreshBtn = btn('刷新 UI 树', 'xcs-sm', () => fetchAX().then((r) => {
      if (!r || r.ok === false) toast('获取 AX 失败: ' + ((r && r.error) || ''), 'error');
      renderInspectorTree();
      updateInspectorDetail();
    }));
    refreshBtn.textContent = '刷新 UI 树';
    bar.appendChild(refreshBtn);
    const search = el('input', { class: 'xcs-input', type: 'text', placeholder: '搜索 role / label / identifier', style: { flex: '1 1 auto', minWidth: '0', width: '100px' } }, bar);
    search.value = S.axSearch || '';
    on(search, 'input', () => {
      S.axSearch = search.value || '';
      renderInspectorTree();
    });
    on(search, 'keydown', (e) => { e.stopPropagation(); });

    const countEl = el('div', { class: 'xcs-lbl', text: '', style: { padding: '3px 8px 0' } }, wrap);
    const treeEl = el('div', { class: 'xcs-ins-tree' }, wrap);
    const detail = el('div', { class: 'xcs-ins-detail' }, wrap);
    const dHead = el('div', { class: 'xcs-ins-detail-head' }, detail);
    const dTitle = el('span', { class: 'xcs-lbl', text: '选中详情' }, dHead);
    dHead.appendChild(btn('点击此控件', 'xcs-sm xcs-primary', () => tapSelectedAX()));
    const dPre = el('pre', { class: 'xcs-pre xcs-ins-pre', text: '' }, detail);

    S.insp = {
      container: containerEl,
      root: wrap,
      treeEl,
      searchInput: search,
      detailPre: dPre,
      detailTitle: dTitle,
      countEl,
    };

    renderInspectorTree();
    updateInspectorDetail();
    if (!S.axRaw && S.udid && !S.axFetchBusy) {
      fetchAX().then(() => {
        if (S.insp && S.insp.container === containerEl) {
          renderInspectorTree();
          updateInspectorDetail();
        }
      }).catch(() => {});
    }
  }

  function renderInspectorTree() {
    const insp = S.insp;
    if (!insp || !insp.treeEl) return;
    const box = insp.treeEl;
    box.textContent = '';
    const q = String(S.axSearch || '').trim().toLowerCase();

    const matchSelf = (n) => {
      if (!q) return true;
      return (n.role && n.role.toLowerCase().includes(q)) ||
        (n.label && n.label.toLowerCase().includes(q)) ||
        (n.identifier && n.identifier.toLowerCase().includes(q)) ||
        (n.value && n.value.toLowerCase().includes(q));
    };
    const subtreeMatch = (n) => {
      if (matchSelf(n)) return true;
      for (const c of n.children || []) {
        if (subtreeMatch(c)) return true;
      }
      return false;
    };

    let visibleCount = 0;
    const renderNode = (n) => {
      const children = n.children || [];
      const isMatchBranch = !q || subtreeMatch(n);
      if (!isMatchBranch) return;
      visibleCount++;
      const expanded = q ? true : S.axExpanded.has(n.key);
      const hasKids = children.length > 0;

      const row = el('div', { class: 'xcs-ins-row' + (S.axSelected && S.axSelected.key === n.key ? ' xcs-sel' : '') }, box);
      row.style.paddingLeft = (4 + Math.min(n.depth, 30) * 12) + 'px';
      row.dataset.axKey = n.key;
      const caret = el('span', { class: 'xcs-ins-caret', text: hasKids ? (expanded ? '▾' : '▸') : '·' }, row);
      el('span', { class: 'xcs-ins-role', text: n.role || 'Element' }, row);
      let lblText = n.label || '';
      if (n.identifier) lblText += (lblText ? ' ' : '') + '[' + n.identifier + ']';
      if (!lblText && n.value) lblText = n.value.length > 60 ? n.value.slice(0, 60) + '…' : n.value;
      if (lblText) el('span', { class: 'xcs-ins-lbl', text: lblText }, row);

      on(caret, 'click', (e) => {
        e.stopPropagation();
        if (!hasKids) return;
        if (S.axExpanded.has(n.key)) S.axExpanded.delete(n.key);
        else S.axExpanded.add(n.key);
        renderInspectorTree();
      });
      on(row, 'click', () => {
        S.axSelected = n;
        drawSelectionBox();
        updateInspectorDetail();
      });

      if (hasKids && expanded) {
        for (const c of children) renderNode(c);
      }
    };

    if (S.axRootNodes && S.axRootNodes.length) {
      for (const r of S.axRootNodes) renderNode(r);
    } else {
      const hint = el('div', { class: 'xcs-lbl', text: S.udid ? (S.axFetchBusy ? '正在加载 AX 树…' : '暂无 AX 数据，点击「刷新 UI 树」获取') : '未连接模拟器' }, box);
      hint.style.padding = '10px';
    }
    if (insp.countEl) {
      insp.countEl.textContent = '可见节点 ' + visibleCount + ' / 共 ' + S.axFlat.length;
    }
  }

  function refreshInspectorDom() {
    if (S.insp && S.insp.treeEl) {
      renderInspectorTree();
      updateInspectorDetail();
    }
  }

  function refreshInspectorSelectionClasses() {
    const insp = S.insp;
    if (!insp || !insp.treeEl) return;
    const rows = insp.treeEl.querySelectorAll('.xcs-ins-row');
    const selKey = S.axSelected ? S.axSelected.key : '';
    for (const r of rows) {
      r.classList.toggle('xcs-sel', !!selKey && r.dataset.axKey === selKey);
    }
  }

  function updateInspectorDetail() {
    const insp = S.insp;
    if (!insp || !insp.detailPre) return;
    const n = S.axSelected;
    if (!n) {
      insp.detailTitle.textContent = '选中详情（点击节点查看）';
      insp.detailPre.textContent = '未选中元素';
      return;
    }
    insp.detailTitle.textContent = (n.role || 'Element') + (n.label ? ' · ' + n.label : '');
    insp.detailPre.textContent = formatJson({
      role: n.role,
      label: n.label,
      identifier: n.identifier,
      frame: { x: Math.round(n.x * 10) / 10, y: Math.round(n.y * 10) / 10, width: Math.round(n.w * 10) / 10, height: Math.round(n.h * 10) / 10 },
      normalized: { nx: n.nx, ny: n.ny, nw: n.nw, nh: n.nh },
      raw: n.raw,
    }, 30000);
  }

  function refreshInspectorDetail() {
    updateInspectorDetail();
  }
  // ---------- Logs ----------

  function levelInfo(rawLevel) {
    const lv = String(rawLevel || 'Info').toLowerCase();
    if (lv === 'error' || lv === 'err' || lv === 'critical') return { label: 'Error', color: '#ff453a', bg: 'rgba(255,69,58,0.16)' };
    if (lv === 'fault') return { label: 'Fault', color: '#ff9f0a', bg: 'rgba(255,159,10,0.16)' };
    if (lv === 'warn' || lv === 'warning') return { label: 'Warn', color: '#ffd60a', bg: 'rgba(255,214,10,0.14)' };
    if (lv === 'debug' || lv === 'verbose' || lv === 'trace') return { label: 'Debug', color: '#8e8e93', bg: 'rgba(142,142,147,0.12)' };
    return { label: 'Info', color: '#e5e5ea', bg: 'rgba(229,229,234,0.1)' };
  }

  function formatLogTime(v) {
    if (v === null || v === undefined || v === '') return '';
    if (typeof v === 'number' || /^\d{10,13}(\.\d+)?$/.test(String(v))) {
      let ms = Number(v);
      if (ms < 1e11) ms *= 1000;
      const d = new Date(ms);
      if (!isNaN(d.getTime())) {
        const p = (n, l) => String(n).padStart(l || 2, '0');
        return p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds()) + '.' + p(d.getMilliseconds(), 3);
      }
    }
    const s = String(v);
    const m = s.match(/(\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?)/);
    return m ? m[1] : s.slice(0, 23);
  }

  function normalizeLogItem(it) {
    if (it === null || it === undefined) return null;
    if (typeof it === 'string') {
      return { seq: null, time: '', proc: '', level: { label: 'Info', color: '#e5e5ea', bg: 'rgba(229,229,234,0.1)' }, msg: it, search: it };
    }
    const msg = escTextLocal(it.message !== undefined ? it.message : (it.msg !== undefined ? it.msg : (it.text !== undefined ? it.text : (it.line || ''))));
    const proc = String(it.process || it.processName || it.sender || it.proc || it.image || '');
    const time = formatLogTime(it.time !== undefined ? it.time : (it.timestamp !== undefined ? it.timestamp : (it.ts !== undefined ? it.ts : it.date)));
    const level = levelInfo(it.level || it.type || it.severity);
    const seqNum = Number(it.seq);
    return {
      seq: Number.isFinite(seqNum) ? seqNum : null,
      time,
      proc,
      level,
      msg,
      search: (time + ' ' + proc + ' ' + level.label + ' ' + msg),
    };
  }

  function escTextLocal(v) {
    if (v === null || v === undefined) return '';
    if (typeof v === 'string') return v;
    if (typeof v === 'number' || typeof v === 'boolean') return String(v);
    try { return JSON.stringify(v); } catch (_) { return String(v); }
  }

  function matchLogFilter(searchText) {
    const f = (S.logFilter || '').trim();
    if (!f) return true;
    let pat = f, flags = 'i';
    if (f.length >= 2 && f[0] === '/' && f.lastIndexOf('/') > 0) {
      const lastSlash = f.lastIndexOf('/');
      pat = f.slice(1, lastSlash);
      const fl = f.slice(lastSlash + 1);
      if (/^[gimsuy]*$/.test(fl)) flags = fl.replace(/g/g, '');
    }
    try {
      return new RegExp(pat, flags).test(searchText);
    } catch (_) {
      return searchText.toLowerCase().includes(f.toLowerCase());
    }
  }

  function buildLogLineNode(item) {
    const row = el('div', { class: 'xcs-log-line' });
    if (item.time) el('span', { class: 'xcs-log-time', text: item.time }, row);
    if (item.proc) el('span', { class: 'xcs-log-proc', text: item.proc }, row);
    const lv = el('span', { class: 'xcs-log-lvl', text: item.level.label }, row);
    lv.style.color = item.level.color;
    lv.style.background = item.level.bg;
    el('span', { class: 'xcs-log-msg', text: item.msg }, row);
    return row;
  }

  function renderLogList() {
    if (!UI.logList) return;
    UI.logList.textContent = '';
    const frag = document.createDocumentFragment ? document.createDocumentFragment() : UI.logList;
    let shown = 0;
    for (const item of S.logLines) {
      if (!matchLogFilter(item.search)) continue;
      frag.appendChild(buildLogLineNode(item));
      shown++;
    }
    if (frag !== UI.logList) UI.logList.appendChild(frag);
    while (UI.logList.childElementCount > MAX_LOG_DOM && UI.logList.firstElementChild) {
      UI.logList.removeChild(UI.logList.firstElementChild);
    }
    if (!S.logPaused) UI.logList.scrollTop = UI.logList.scrollHeight;
    return shown;
  }

  function extractLogArray(r) {
    if (!r) return [];
    if (Array.isArray(r)) return r;
    const u = unwrap(r) || r;
    if (Array.isArray(u)) return u;
    for (const obj of [u, r]) {
      if (!obj || typeof obj !== 'object') continue;
      for (const k of ['logs', 'entries', 'items', 'lines', 'messages']) {
        if (Array.isArray(obj[k])) return obj[k];
      }
    }
    return [];
  }

  async function pollLogsOnce() {
    if (S.logPollBusy || !S.udid || !S.mounted) return;
    S.logPollBusy = true;
    const targetUdid = S.udid;
    try {
      const urlPath = '/devices/' + enc(targetUdid) + '/logs?since=' + encodeURIComponent(String(S.logLastSeq));
      const r = await window.XCSim.apiRpc('GET', urlPath);
      if (!S.mounted || S.udid !== targetUdid) return;
      if (r && !rpcOk(r) && !Array.isArray(r)) return;
      const arr = extractLogArray(r);
      const withSeq = [];
      const noSeq = [];
      for (let i = 0; i < arr.length; i++) {
        const n = normalizeLogItem(arr[i]);
        if (!n) continue;
        if (n.seq !== null && isFinite(n.seq) && n.seq > 0) withSeq.push(n);
        else noSeq.push(n);
      }
      withSeq.sort(function (a, b) { return a.seq - b.seq; });
      const accepted = [];
      for (let i = 0; i < withSeq.length; i++) {
        const n = withSeq[i];
        if (n.seq <= S.logLastSeq) continue;
        S.logLastSeq = n.seq;
        accepted.push(n);
      }
      for (let j = 0; j < noSeq.length; j++) accepted.push(noSeq[j]);

      if (accepted.length) {
        for (let k = 0; k < accepted.length; k++) {
          const item = accepted[k];
          S.logLines.push(item);
          if (UI.logList && matchLogFilter(item.search)) {
            UI.logList.appendChild(buildLogLineNode(item));
          }
        }
        if (S.logLines.length > MAX_LOG_DOM) {
          S.logLines.splice(0, S.logLines.length - MAX_LOG_DOM);
        }
        if (UI.logList) {
          while (UI.logList.childElementCount > MAX_LOG_DOM && UI.logList.firstElementChild) {
            UI.logList.removeChild(UI.logList.firstElementChild);
          }
          if (!S.logPaused) UI.logList.scrollTop = UI.logList.scrollHeight;
        }
      }
    } catch (e) {
      try { console.warn('[XCSimPanel] logs poll error', e && e.message ? e.message : e); } catch (_) {}
    } finally {
      S.logPollBusy = false;
    }
  }

  function ensureLogTimer(immediate) {
    if (S.logTimer) {
      clearInterval(S.logTimer);
      S.intervals.delete(S.logTimer);
      S.logTimer = null;
    }
    if (!S.mounted) return;
    if (immediate) pollLogsOnce().catch(function () {});
    S.logTimer = addInterval(function () {
      S.logTick = (S.logTick + 1) % 2;
      if (document.hidden && S.logTick === 1) return;
      pollLogsOnce().catch(function () {});
    }, 1000);
  }

  function stopLogTimer() {
    if (S.logTimer) {
      clearInterval(S.logTimer);
      S.intervals.delete(S.logTimer);
      S.logTimer = null;
    }
  }

  // ---------- Crashes ----------

  function extractCrashArray(r) {
    if (!r) return [];
    if (Array.isArray(r)) return r;
    const u = unwrap(r) || r;
    if (Array.isArray(u)) return u;
    for (const obj of [u, r]) {
      if (!obj || typeof obj !== 'object') continue;
      for (const k of ['crashes', 'reports', 'items', 'list', 'files']) {
        if (Array.isArray(obj[k])) return obj[k];
      }
    }
    return [];
  }

  function extractFrames(c) {
    if (!c || typeof c !== 'object') return [];
    if (Array.isArray(c.frames)) return c.frames;
    if (c.exception && typeof c.exception === 'object' && Array.isArray(c.exception.frames)) return c.exception.frames;
    if (Array.isArray(c.threads) && c.threads.length) {
      for (const t of c.threads) {
        if (t && (t.crashed || t.triggered) && Array.isArray(t.frames)) return t.frames;
      }
      if (c.threads[0] && Array.isArray(c.threads[0].frames)) return c.threads[0].frames;
    }
    if (Array.isArray(c.backtrace)) return c.backtrace;
    if (Array.isArray(c.stack)) return c.stack;
    return [];
  }

  function formatFrame(f) {
    if (f === null || f === undefined) return '';
    if (typeof f === 'string' || typeof f === 'number') return String(f);
    if (typeof f === 'object') {
      const img = f.image || f.binary || f.imageName || f.module || f.library || '';
      const sym = f.symbol || f.symbolName || f.name || f.function || '';
      const off = f.offset !== undefined ? f.offset : (f.symbolOffset !== undefined ? f.symbolOffset : '');
      const addr = f.address || f.ip || '';
      const parts = [];
      if (img) parts.push(String(img));
      if (sym) parts.push(String(sym) + (off !== '' ? ' + ' + String(off) : ''));
      else if (addr) parts.push(String(addr));
      if (f.line !== undefined) parts.push('line ' + f.line);
      if (parts.length) return parts.join('  ');
    }
    try { return JSON.stringify(f); } catch (_) { return String(f); }
  }

  function normalizeCrashItem(c) {
    const obj = (c && typeof c === 'object') ? c : { message: String(c) };
    const path = String(obj.path || obj.filePath || obj.file || obj.url || obj.name || obj.filename || obj.id || JSON.stringify(obj).slice(0, 120));
    const ex = obj.exception !== undefined ? obj.exception : (obj.exceptionName || obj.exceptionType || obj.reason || '');
    const term = obj.termination !== undefined ? obj.termination : (obj.terminationReason || obj.terminationNamespace || '');
    return {
      key: path,
      path,
      name: String(obj.name || obj.filename || (path.split('/').pop()) || 'crash'),
      time: obj.time || obj.timestamp || obj.date || '',
      exception: ex,
      termination: term,
      frames: extractFrames(obj),
      raw: obj,
    };
  }

  async function fetchCrashes() {
    if (!S.udid || S.crashBusy) return;
    S.crashBusy = true;
    const udidAt = S.udid;
    try {
      const r = await window.XCSim.apiRpc('GET', '/devices/' + enc(udidAt) + '/crashes');
      if (S.udid !== udidAt) return;
      if (r && !rpcOk(r) && !Array.isArray(r)) return;
      const arr = extractCrashArray(r);
      const mapped = [];
      for (const raw of arr) {
        const n = normalizeCrashItem(raw);
        if (n) mapped.push(n);
      }
      const nextKnown = new Set();
      const unread = [];
      for (const item of mapped) {
        nextKnown.add(item.key);
        if (!S.crashInit) {
          unread.push(item);
        } else if (!S.crashKnown.has(item.key)) {
          unread.push(item);
        }
      }
      // Merge previously read paths that remain so we don't re-alert them
      for (const k of S.crashKnown) nextKnown.add(k);
      S.crashKnown = nextKnown;
      S.crashInit = true;
      S.crashAll = mapped;
      if (unread.length) {
        const have = new Set(S.crashUnread.map((u) => u.key));
        for (const u of unread) if (!have.has(u.key)) S.crashUnread.push(u);
      }
      updateStatusUI();
    } catch (e) {
      try { console.warn('[XCSimPanel] crashes poll error', e); } catch (_) {}
    } finally {
      S.crashBusy = false;
    }
  }

  function openCrashModal() {
    S.crashUnread = [];
    updateStatusUI();
    const renderBody = (body) => {
      if (!S.crashAll || !S.crashAll.length) {
        el('div', { class: 'xcs-lbl', text: '暂无崩溃报告。新出现的崩溃路径会自动在此提示。' }, body);
        return;
      }
      for (const c of S.crashAll) {
        const card = el('div', { style: { border: '1px solid rgba(255,255,255,0.12)', borderRadius: '8px', padding: '10px', marginBottom: '12px' } }, body);
        el('div', { style: { fontWeight: '600', marginBottom: '4px', color: '#ff8a80' }, text: c.name }, card);
        el('div', { style: { fontSize: '11px', color: '#8e8e93', marginBottom: '8px', wordBreak: 'break-all' }, text: (c.time ? String(c.time) + ' · ' : '') + c.path }, card);

        el('div', { style: { fontWeight: '600', fontSize: '11.5px' }, text: 'exception / 异常' }, card);
        el('pre', { class: 'xcs-pre', text: c.exception ? (typeof c.exception === 'string' ? c.exception : formatJson(c.exception)) : '无 exception 字段' }, card);

        el('div', { style: { fontWeight: '600', fontSize: '11.5px' }, text: 'termination / 终止原因' }, card);
        el('pre', { class: 'xcs-pre', text: c.termination ? (typeof c.termination === 'string' ? c.termination : formatJson(c.termination)) : '无 termination 字段' }, card);

        el('div', { style: { fontWeight: '600', fontSize: '11.5px' }, text: 'frames / 调用栈 (' + (c.frames ? c.frames.length : 0) + ')' }, card);
        if (c.frames && c.frames.length) {
          const listEl = el('pre', { class: 'xcs-pre', style: { maxHeight: '180px' } }, card);
          listEl.textContent = c.frames.map(function (f, i) { return String(i).padStart(3, ' ') + '  ' + formatFrame(f); }).join('\n');
        } else {
          el('div', { class: 'xcs-lbl', text: '无 frames 列表（见下方原始 JSON）' }, card);
        }

        el('details', {}, card);
        const det = card.lastElementChild;
        el('summary', { class: 'xcs-lbl', text: '原始 JSON' }, det);
        el('pre', { class: 'xcs-pre', text: formatJson(c.raw, 40000) }, det);
      }
    };
    openPanelModal('崩溃报告详情 (' + S.udid.slice(0, 8) + ')', renderBody);
  }

  function refreshCrashesThenShow() {
    return fetchCrashes().then(function () {
      openCrashModal();
    }).catch(function () {
      openCrashModal();
    });
  }

  // ---------- Grid mode ----------

  function stopGridMode() {
    S.gridGen = (S.gridGen || 0) + 1;
    if (S.gridTimer) {
      clearInterval(S.gridTimer);
      S.intervals.delete(S.gridTimer);
      S.gridTimer = null;
    }
    if (UI.gridView) UI.gridView.textContent = '';
  }

  function enterGridMode() {
    const X = window.XCSim;
    stopGridMode();
    const gen = S.gridGen;
    if (S.player) S.player.stop();
    updateStatusUI();

    const finish = (devices) => {
      if (S.viewMode !== 'grid' || gen !== S.gridGen) return;
      const nonProt = (devices || []).filter(function (d) {
        const row = normalizeDevice(d);
        return row && !isProtectedRow(row, row.udid);
      }).map(function (d) { return normalizeDevice(d); });

      nonProt.sort(function (a, b) {
        const ab = (String(a.state) === 'Booted' || a.stateNumber === 3) ? 0 : 1;
        const bb = (String(b.state) === 'Booted' || b.stateNumber === 3) ? 0 : 1;
        return ab - bb;
      });
      const chosen = nonProt.slice(0, 4);
      renderGridCards(chosen, gen);
      refreshGridThumbs(gen);
      if (S.gridTimer) {
        clearInterval(S.gridTimer);
        S.intervals.delete(S.gridTimer);
      }
      S.gridTimer = addInterval(function () { refreshGridThumbs(gen); }, 1000);
      S.intervals.add(S.gridTimer);
    };

    // Fetch fresh status/ensure list, fall back to cached devices
    X.status().then(function (st) {
      let list = null;
      if (st && st.ok && st.data) {
        list = st.data.devices || (st.data.data && st.data.data.devices) || null;
        if (!list && Array.isArray(st.data)) list = st.data;
      }
      if (list && list.length) { finish(list); return; }
      if (S.devices && S.devices.length) { finish(S.devices); return; }
      refreshDevices(false).then(function (ds) { finish(ds || []); }).catch(function () { finish(S.devices || []); });
    }).catch(function () {
      if (S.devices && S.devices.length) finish(S.devices);
      else refreshDevices(false).then(function (ds) { finish(ds || []); }).catch(function () { finish([]); });
    });
  }

  function renderGridCards(devices, gen) {
    const box = UI.gridView;
    if (!box) return;
    box.textContent = '';
    S.gridSlots = [];
    for (let i = 0; i < 4; i++) {
      const d = devices[i];
      if (!d) {
        const empty = el('div', { class: 'xcs-gcard xcs-empty' }, box);
        el('div', { text: '空设备槽位（无更多非保护模拟器）' }, empty);
        S.gridSlots.push(null);
        continue;
      }
      const card = el('div', { class: 'xcs-gcard', title: '点击切换到该设备全帧率画面' }, box);
      const head = el('div', { class: 'xcs-gcard-head' }, card);
      el('span', { text: d.name || d.udid.slice(0, 12), style: { overflow: 'hidden', textOverflow: 'ellipsis' } }, head);
      el('span', { class: 'xcs-badge', text: String(d.state || 'unknown') }, head);
      const body = el('div', { class: 'xcs-gbody' }, card);
      const img = el('img', { alt: d.name || d.udid, draggable: 'false' }, body);
      img.style.display = 'none';
      const msg = el('div', { class: 'xcs-lbl', text: '正在拉取缩略图…' }, body);
      const slot = { udid: d.udid, img, msg, name: d.name };
      S.gridSlots.push(slot);
      on(card, 'click', function () {
        if (S.viewMode !== 'grid') return;
        stopGridMode();
        S.viewMode = 'screen';
        applyViewVisibility();
        connect(d.udid).catch(function (e) { uiError(e); });
      });
    }
  }

  function refreshGridThumbs(gen) {
    if (!S.mounted || S.viewMode !== 'grid' || gen !== S.gridGen) return;
    const slots = S.gridSlots || [];
    for (let i = 0; i < slots.length; i++) {
      const slot = slots[i];
      if (!slot) continue;
      try {
        const probe = new Image();
        const src = '/api/sim/screenshot?udid=' + enc(slot.udid) + '&t=' + Date.now();
        probe.onload = function () {
          if (!S.mounted || S.viewMode !== 'grid' || gen !== S.gridGen) return;
          try {
            slot.img.src = src;
            slot.img.style.display = '';
            slot.msg.style.display = 'none';
          } catch (_) {}
        };
        probe.onerror = function () {};
        probe.src = src;
      } catch (_) {}
    }
  }

  // ---------- Recording ----------

  function pickRecMime() {
    if (typeof window.MediaRecorder !== 'function') return '';
    const candidates = ['video/webm;codecs=vp9', 'video/webm;codecs=vp8', 'video/webm', 'video/mp4'];
    for (const m of candidates) {
      try {
        if (!window.MediaRecorder.isTypeSupported || window.MediaRecorder.isTypeSupported(m)) return m;
      } catch (_) {}
    }
    return '';
  }

  function toggleRecording() {
    if (S.rec.recording) {
      stopRecording();
      return;
    }
    startRecording();
  }

  function startRecording() {
    if (guardControl('录像')) return;
    if (S.rec.recording) return;
    if (!S.player || typeof window.MediaRecorder !== 'function') {
      toast('当前环境不支持录像或播放器未初始化', 'error');
      return;
    }
    const src = S.player.getActiveDisplayElement();
    const w = Math.max(2, (S.player.videoW || S.player.canvas.width || src.naturalWidth || 390)) & ~1;
    const h = Math.max(2, (S.player.videoH || S.player.canvas.height || src.naturalHeight || 844)) & ~1;
    const recCanvas = document.createElement('canvas');
    recCanvas.width = w;
    recCanvas.height = h;
    const ctx = recCanvas.getContext('2d');
    if (!ctx) { toast('无法创建录像画布', 'error'); return; }

    const rec = S.rec;
    rec.canvas = recCanvas;
    rec.ctx = ctx;
    rec.chunks = [];
    rec.tainted = false;
    rec.proxyImg = null;

    const drawOnce = function () {
      try {
        const elSrc = rec.proxyImg && rec.proxyImg.complete ? rec.proxyImg : S.player.getActiveDisplayElement();
        ctx.drawImage(elSrc, 0, 0, w, h);
      } catch (_) {}
    };
    drawOnce();
    try {
      recCanvas.toDataURL('image/png');
    } catch (_) {
      rec.tainted = true;
    }

    if (rec.tainted) {
      // Cross-origin MJPEG <img> taints canvas; compose from same-origin screenshot proxy instead
      rec.proxyImg = new Image();
      rec.proxyImg.crossOrigin = 'anonymous';
      const pullProxy = function () {
        if (!rec.recording) return;
        const u = '/api/sim/screenshot?udid=' + enc(S.udid) + '&t=' + Date.now();
        const im = new Image();
        im.onload = function () {
          if (!rec.recording) return;
          rec.proxyImg = im;
        };
        im.src = u;
      };
      pullProxy();
      rec.proxyTimer = addInterval(pullProxy, 500);
    }

    let stream;
    try {
      stream = recCanvas.captureStream(30);
    } catch (e) {
      toast('无法捕获画布视频流: ' + ((e && e.message) || e), 'error');
      return;
    }
    drawOnce();

    const mime = pickRecMime();
    let recorder;
    try {
      recorder = mime ? new window.MediaRecorder(stream, { mimeType: mime, videoBitsPerSecond: 6000000 }) : new window.MediaRecorder(stream);
    } catch (_) {
      try { recorder = new window.MediaRecorder(stream); } catch (e) {
        toast('创建 MediaRecorder 失败: ' + ((e && e.message) || e), 'error');
        return;
      }
    }

    rec.recorder = recorder;
    rec.mime = recorder.mimeType || mime || 'video/webm';
    recorder.ondataavailable = function (ev) {
      if (ev.data && ev.data.size > 0) rec.chunks.push(ev.data);
    };
    recorder.onstop = function () {
      try {
        if (rec.proxyTimer) {
          clearInterval(rec.proxyTimer);
          S.intervals.delete(rec.proxyTimer);
          rec.proxyTimer = null;
        }
        const blob = new Blob(rec.chunks || [], { type: rec.mime || 'video/webm' });
        if (rec.url) {
          try { URL.revokeObjectURL(rec.url); } catch (_) {}
        }
        const ext = rec.mime.indexOf('mp4') >= 0 ? 'mp4' : 'webm';
        rec.name = 'sim-' + String(S.udid || 'device').slice(0, 8) + '-' + Date.now() + '.' + ext;
        rec.url = URL.createObjectURL(blob);
        rec.size = blob.size;
        UI.dlText.textContent = '录像已生成 (' + Math.round(blob.size / 1024) + ' KB)';
        UI.dlLink.href = rec.url;
        UI.dlLink.textContent = '下载 ' + rec.name;
        UI.dlLink.setAttribute('download', rec.name);
        UI.dlBanner.style.display = 'flex';
        toast('录像完成，可点击顶部下载链接保存', 'warn', 4000);
      } catch (e) {
        uiError(e);
      }
    };

    rec.recording = true;
    rec.timer = addInterval(function () { drawOnce(); }, 33);
    try {
      recorder.start(250);
      UI.btnRec.classList.add('xcs-rec');
      UI.btnRec.title = '停止录像并生成下载链接';
      toast('录像中… 再次点击「录像」停止');
    } catch (e) {
      rec.recording = false;
      if (rec.timer) { clearInterval(rec.timer); S.intervals.delete(rec.timer); rec.timer = null; }
      toast('开始录像失败: ' + ((e && e.message) || e), 'error');
    }
  }

  function stopRecording() {
    const rec = S.rec;
    if (!rec.recording) return;
    rec.recording = false;
    if (rec.timer) {
      clearInterval(rec.timer);
      S.intervals.delete(rec.timer);
      rec.timer = null;
    }
    if (UI.btnRec) {
      UI.btnRec.classList.remove('xcs-rec');
      UI.btnRec.title = '开始/停止录制当前画面视频';
    }
    try {
      if (rec.recorder && rec.recorder.state !== 'inactive') rec.recorder.stop();
    } catch (e) {
      uiError(e);
    }
    rec.recorder = null;
  }

  function hideDownloadBanner() {
    if (UI.dlBanner) UI.dlBanner.style.display = 'none';
  }

  // ---------- View modes & sash ----------

  function applyViewVisibility() {
    if (!S.built) return;
    const mode = S.viewMode;
    UI.btnViewScreen.classList.toggle('xcs-on', mode === 'screen');
    UI.btnViewLogs.classList.toggle('xcs-on', mode === 'logs');
    UI.btnViewGrid.classList.toggle('xcs-on', mode === 'grid');

    UI.gridView.style.display = mode === 'grid' ? 'grid' : 'none';
    UI.stage.style.display = mode === 'grid' ? 'none' : 'block';
    UI.logsPanel.style.display = mode === 'logs' ? 'flex' : 'none';
    UI.sash.style.display = mode === 'logs' ? 'block' : 'none';
    UI.logsPanel.style.height = S.logHeight + 'px';
    if (mode !== 'grid') UI.gridView.style.display = 'none';
    updateStatusUI();
  }

  function setViewMode(mode) {
    if (mode !== 'screen' && mode !== 'logs' && mode !== 'grid') return;
    const prev = S.viewMode;
    S.viewMode = mode;

    if (mode === 'grid') {
      applyViewVisibility();
      enterGridMode();
      return;
    }

    if (prev === 'grid') {
      stopGridMode();
      if (S.tunnel && S.udid) {
        startVideoStream();
        S.connected = true;
      }
    }
    applyViewVisibility();
    if (mode === 'logs') {
      ensureLogTimer(true);
    } else {
      stopLogTimer();
    }
    if (S.player) setTimeout(function () { S.player.fit(); }, 20);
  }

  function initSashDrag(sash) {
    let dragging = false;
    let startY = 0;
    let startH = 0;
    on(sash, 'pointerdown', function (e) {
      if (e.button !== 0) return;
      e.preventDefault();
      dragging = true;
      startY = e.clientY;
      startH = UI.logsPanel.getBoundingClientRect().height || S.logHeight || 180;
      try { sash.setPointerCapture(e.pointerId); } catch (_) {}
    });
    on(sash, 'pointermove', function (e) {
      if (!dragging) return;
      const dy = e.clientY - startY;
      const maxH = Math.max(150, (UI.main.clientHeight || 600) * 0.7);
      let h = startH - dy;
      if (h < 100) h = 100;
      if (h > maxH) h = maxH;
      S.logHeight = Math.round(h);
      UI.logsPanel.style.height = S.logHeight + 'px';
      if (S.player) S.player.fit();
    });
    const end = function (e) {
      if (!dragging) return;
      dragging = false;
      try { sash.releasePointerCapture(e.pointerId); } catch (_) {}
    };
    on(sash, 'pointerup', end);
    on(sash, 'pointercancel', end);
  }

  // ---------- Mount / unmount lifecycle ----------

  function observeLayout() {
    if (S.ro) {
      try { S.ro.disconnect(); } catch (_) {}
      S.ro = null;
    }
    if (typeof window.ResizeObserver === 'function' && S.playerContainer) {
      S.ro = new window.ResizeObserver(function () {
        if (!S.mounted || !S.player) return;
        try { S.player.fit(); } catch (_) {}
      });
      try { S.ro.observe(UI.playerContainer); } catch (_) {}
      try { S.ro.observe(S.root); } catch (_) {}
    }
  }

  function attachToHost(altView) {
    if (!altView || altView.nodeType !== 1) return false;
    if (S.host !== altView) {
      if (S.host) restoreHost(S.host);
      S.hostSaved = {
        className: altView.className,
        padding: altView.style.padding,
        overflow: altView.style.overflow,
      };
      S.host = altView;
      altView.style.padding = '0';
      altView.style.overflow = 'hidden';
    }
    if (String(altView.className || '').indexOf('alt-view') >= 0 && String(altView.className).split(/\s+/).indexOf('active') < 0) {
      altView.classList.add('active');
    }
    if (S.root.parentNode !== altView) altView.appendChild(S.root);
    return true;
  }

  function restoreHost(h) {
    if (!h) return;
    try {
      if (S.root && S.root.parentNode === h) S.root.remove();
    } catch (_) {}
    if (S.hostSaved && S.host === h) {
      try {
        h.className = S.hostSaved.className;
        h.style.padding = S.hostSaved.padding || '';
        h.style.overflow = S.hostSaved.overflow || '';
      } catch (_) {}
    }
  }

  function mount(altView, tab) {
    return (async function () {
      if (!window.XCSim) {
        console.error('[XCSimPanel] window.XCSim missing; load /sim-client.js before /sim-panel.js');
        return null;
      }
      injectStyles();
      if (!S.built) buildDom();
      const host = (altView && altView.nodeType === 1) ? altView : S.host;
      if (!attachToHost(host)) return null;

      const t = tab || {};
      if (t.bundleId) {
        S.bundleId = String(t.bundleId);
        if (UI.bundleInput) UI.bundleInput.value = S.bundleId;
        lsSet('bundleId', S.bundleId);
      }
      if (t.appPath) {
        S.appPath = String(t.appPath);
        if (UI.appPathInput) UI.appPathInput.value = S.appPath;
        lsSet('appPath', S.appPath);
      }

      const wasMounted = S.mounted;
      S.mounted = true;
      bindWindowListeners();
      observeLayout();
      applyViewVisibility();
      refreshControlStates();
      if (UI.bundleInput && UI.bundleInput.value !== S.bundleId) UI.bundleInput.value = S.bundleId;

      if (t.udid && t.udid !== S.udid) {
        await connect(t.udid).catch(function () { return { ok: false }; });
      } else if (!S.connected || !S.player.running || !S.tunnel) {
        await connect(t.udid || undefined).catch(function () { return { ok: false }; });
      } else {
        // Already connected to target: ensure background timers are running and view fits
        startSessionIntervals();
        if (S.viewMode === 'logs') ensureLogTimer(true);
        S.player.fit();
      }

      if (t.autoLaunch) {
        const bid = typeof t.autoLaunch === 'string' ? t.autoLaunch : (t.bundleId || S.bundleId);
        if (bid) {
          doLaunch(bid).catch(function (e) { uiError(e); });
        }
      }
      setTimeout(function () { if (S.mounted && S.player) S.player.fit(); }, 30);
      return S.root;
    })().catch(function (e) {
      uiError(e);
      return null;
    });
  }

  function unmount() {
    if (!S.built) return;
    const wasMounted = S.mounted;
    S.mounted = false;
    S.connectGen += 1;
    S.connecting = false;

    // Release active fingers/keys before disabling sender
    try { if (S.touch) S.touch.releaseAll(); } catch (_) {}
    try { if (S.kb) S.kb.releaseAll(); } catch (_) {}
    setTimeout(function () {
      if (!S.mounted && S.sender) {
        try { S.sender.reset(); S.sender.enabled = false; } catch (_) {}
      }
    }, 200);

    // Stop recorder (still emits download blob for user)
    try { stopRecording(); } catch (_) {}

    // Stop AVCC stream, close VideoDecoder, clear MJPEG img src, clear player timers
    try { if (S.player) S.player.stop(); } catch (_) {}
    S.connected = false;

    // Clear all tracked intervals and timeouts (logs, crashes, grid, metrics, RTT, wheel, etc.)
    clearAllIntervals();
    clearAllTimeouts();
    clearAllDots();

    if (S.ro) {
      try { S.ro.disconnect(); } catch (_) {}
      S.ro = null;
    }
    unbindWindowListeners();
    closePanelModal();

    if (S.host) {
      restoreHost(S.host);
      S.host = null;
    } else if (S.root && S.root.parentNode) {
      try { S.root.remove(); } catch (_) {}
    }

    // Preserve S.root DOM, S.axRaw / ax tree cache, logLines, bundleId input, S.insp handle, and rec.url download link
    if (wasMounted) updateStatusUI();
  }

  // ---------- Public capture / input / metrics APIs ----------

  function getCanvasDataURL() {
    if (!S.built || !S.player) return null;
    try {
      if (typeof S.player.getCanvasDataURL === 'function') {
        const d = S.player.getCanvasDataURL();
        if (d) return d;
      }
      const c = S.player.canvas;
      if (c && c.width > 0 && c.height > 0 && (S.player.firstFrameRendered || S.player.framesDecoded > 0)) {
        return c.toDataURL('image/png');
      }
      return null;
    } catch (_) {
      return null;
    }
  }

  function getCanvasPNGBase64() {
    const d = getCanvasDataURL();
    if (!d || typeof d !== 'string') return null;
    const idx = d.indexOf(',');
    return idx >= 0 ? d.slice(idx + 1) : d;
  }

  function blobToDataURL(blob) {
    return new Promise(function (resolve) {
      try {
        const fr = new FileReader();
        fr.onload = function () { resolve(typeof fr.result === 'string' ? fr.result : null); };
        fr.onerror = function () { resolve(null); };
        fr.readAsDataURL(blob);
      } catch (_) {
        resolve(null);
      }
    });
  }

  async function postCaptureToServer() {
    try {
      let dataURL = getCanvasDataURL();
      if (!dataURL && S.udid && typeof fetch === 'function') {
        try {
          const res = await fetch('/api/sim/screenshot?udid=' + enc(S.udid) + '&t=' + Date.now(), { cache: 'no-store' });
          if (res.ok) {
            const b = await res.blob();
            if (b && b.size > 0) dataURL = await blobToDataURL(b);
          }
        } catch (_) {}
      }
      if (!dataURL) return { ok: false, error: '画面尚未就绪' };
      const r = await fetch('/api/sim/capture_frame', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ image: dataURL }),
      });
      const text = await r.text();
      let parsed = null;
      try { parsed = text ? JSON.parse(text) : null; } catch (_) {}
      if (!r.ok || (parsed && parsed.ok === false)) {
        return { ok: false, status: r.status, error: (parsed && parsed.error) || text || ('HTTP ' + r.status) };
      }
      return { ok: true, data: parsed };
    } catch (e) {
      return { ok: false, error: (e && e.message) ? e.message : String(e) };
    }
  }

  function sendTap(nx, ny) {
    if (typeof nx !== 'number') nx = Number(nx);
    if (typeof ny !== 'number') ny = Number(ny);
    if (!isFinite(nx) || !isFinite(ny)) return Promise.resolve(false);
    nx = Math.max(0, Math.min(1, nx));
    ny = Math.max(0, Math.min(1, ny));
    if (!S.built || !S.sender) {
      if (!window.XCSim) return Promise.resolve(false);
      buildDom();
    }
    return S.sender.sendTap(nx, ny).catch(function () { return false; });
  }

  function sendKeyText(text) {
    if (!S.built) buildDom();
    const s = String(text == null ? '' : text);
    return S.sender.sendText(s).catch(function () { return false; });
  }

  function getMetrics() {
    const p = S.player;
    const mode = p && (p.mode === 'avcc' || p.mode === 'mjpeg') ? p.mode : 'none';
    return {
      ok: true,
      udid: S.udid || '',
      mode,
      width: p && p.canvas ? (p.canvas.width || 0) : 0,
      height: p && p.canvas ? (p.canvas.height || 0) : 0,
      fps: p ? (Math.round((p.fps || 0) * 10) / 10) : 0,
      rttMs: p ? Math.round((p.rttMs || (S.sender && S.sender.rttMs) || 0)) : 0,
      bitrateKbps: p ? Math.round(p.bitrateKbps || 0) : 0,
      framesDecoded: p ? (p.framesDecoded || 0) : 0,
      protectedDevice: !!isProtectedCurrent(),
      connected: !!S.connected,
    };
  }

  window.XCSimPanel = {
    mount,
    unmount,
    connect,
    sendTap,
    getCanvasDataURL,
    getCanvasPNGBase64,
    postCaptureToServer,
    getMetrics,
    fetchAX,
    sendKeyText,
    renderAXInspector,
    setViewMode,
    refreshDevices,
    getState: function () { return S; },
  };

  window.XCSimulatorInspectorRender = renderAXInspector;
})();
