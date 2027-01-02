/* XCodeCross — Real Interactive Metal Render Dependency Graph (RDG) Debugger */
(function () {
  'use strict';

  const URL_QS = new URLSearchParams(window.location.search || '');
  const IS_STANDALONE = !!window.__XC_RDG_WINDOW__ || URL_QS.get('standalone') === '1';
  const WIN_ID = URL_QS.get('winId') || '';
  const WIN_SEQ = URL_QS.get('winSeq') || '';

  function ipcSend(msg) {
    try {
      if (window.__XCROSS_FRAMELESS__ && window.ipc && typeof window.ipc.postMessage === 'function') {
        window.ipc.postMessage(msg);
        return true;
      }
    } catch (_) {}
    return false;
  }

  let winAlwaysOnTop = URL_QS.get('always_on_top') === '1';
  let winMaximized = false;
  let openRdgWindowsCache = [];

  if (IS_STANDALONE) {
    window.__xcSyncWindowState = function (st) {
      if (!st) return;
      if (typeof st.maximized === 'boolean') {
        winMaximized = st.maximized;
        document.documentElement.classList.toggle('xc-maximized', st.maximized);
        document.documentElement.classList.toggle('window-maximized', st.maximized);
      }
      if (typeof st.focused === 'boolean') {
        document.documentElement.classList.toggle('window-unfocused', !st.focused);
      }
    };
    window.__xcSimHostEvent = function (ev) {
      if (ev && typeof ev.alwaysOnTop === 'boolean') {
        winAlwaysOnTop = ev.alwaysOnTop;
        if (ST.open) render();
      }
    };
  }

  const ST = {
    open: false,
    page: 'rdg', // 'rdg' | 'summary' | 'resources' | 'insights' | 'live'
    traces: [],
    tracePath: '',
    offline: false,
    rdg: null,
    loading: false,
    loadError: '',
    activeMenu: '',
    infoModal: null, // { title, html }

    // RDG interactive canvas state
    layoutDir: 'LR', // 'LR' | 'TB'
    frameFilter: 'all', // 'all' | '0' | '1' ...
    edgeFilter: 'all', // 'all' | 'RAW' | 'HAZARD' | 'SYNC'
    searchText: '',
    warnOnly: false,
    showThumbs: true,
    showEdgeLabels: true,
    inspectorOpen: true,
    selectedEncId: null,
    selectedEdgeId: null,

    // Pan & zoom (viewport transform)
    panX: 40,
    panY: 40,
    zoom: 1,
    needAutoFit: true,
    lastLayout: null,

    // Resources tab state
    resScope: 'pass', // 'pass' | 'all'
    resViewMode: 'quad', // 'single' | 'quad'
    resSelectedKey: '',
    resSearch: '',
    resChannel: 'rgba', // 'rgba' | 'r' | 'g' | 'b' | 'luma'
    resZoom: 'fit', // 'fit' | '50' | '100' | '200'
    hoverCoord: null,
    lightbox: null, // { url, title, meta }

    // Live GPU Counters & Bandwidth tab state
    liveSources: [],
    liveSelectedSource: '',
    liveProfile: 13,
    liveRunning: false,
    livePaused: false,
    livePhase: '',
    liveHistory: [],
    liveCategories: {},
    liveCounterStats: {},
    liveTarget: null,
    liveError: '',
    liveSearch: '',
    liveCatFilter: 'all',
    liveHoverIdx: -1,
    liveHiddenSeries: {},
    livePollTimer: null,
    liveEventSource: null,
  };

  // ---------- Helpers ----------
  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function fmtBytes(b) {
    const n = Number(b) || 0;
    if (n >= 1073741824) return (n / 1073741824).toFixed(2) + ' GB';
    if (n >= 1048576) return (n / 1048576).toFixed(2) + ' MB';
    if (n >= 1024) return (n / 1024).toFixed(1) + ' KB';
    return Math.round(n) + ' B';
  }

  function safeImgUrl(url) {
    if (!url) return '';
    const s = String(url);
    const idx = s.indexOf('/api/raw-file?path=');
    if (idx === 0) {
      const raw = s.slice('/api/raw-file?path='.length);
      try {
        const dec = decodeURIComponent(raw);
        return '/api/raw-file?path=' + encodeURIComponent(dec);
      } catch (_) {
        return '/api/raw-file?path=' + encodeURIComponent(raw);
      }
    }
    return s;
  }

  function shortLoadStore(a) {
    const l = (a.loadAction || 'DontCare').replace('DontCare', 'DC');
    const st = (a.storeAction || 'DontCare')
      .replace('DontCare', 'DC')
      .replace('MultisampleResolve', 'Resolve')
      .replace('StoreAndResolve', 'Store+Res')
      .replace('StoreAndMultisampleResolve', 'Store+Res');
    return l + '→' + st;
  }

  function depColor(kind) {
    const k = String(kind || '').toUpperCase();
    if (k === 'RAW') return '#38bdf8';
    if (k === 'WAR') return '#f59e0b';
    if (k === 'WAW') return '#f472b6';
    if (k === 'FENCE' || k === 'EVENT') return '#a78bfa';
    if (k === 'ALIAS') return '#2dd4bf';
    if (k === 'PRESENT') return '#4ade80';
    return '#94a3b8';
  }

  function depDash(kind) {
    const k = String(kind || '').toUpperCase();
    if (k === 'WAR') return '6,4';
    if (k === 'WAW') return '3,3';
    if (k === 'FENCE' || k === 'EVENT') return '8,3,2,3';
    if (k === 'ALIAS') return '2,4';
    return '';
  }

  // Derive logical frames separated by `hasPresent` CommandBuffers
  function computeLogicalFrames(rdg) {
    const cbs = (rdg && rdg.commandBuffers) || [];
    const cbFrame = {};
    let cur = 0;
    let maxFrame = 0;
    cbs.forEach((cb, idx) => {
      cbFrame[cb.id] = cur;
      maxFrame = cur;
      if (cb.hasPresent && idx < cbs.length - 1) {
        cur += 1;
      }
    });
    const encFrame = {};
    ((rdg && rdg.encoders) || []).forEach((e) => {
      encFrame[e.id] = cbFrame[e.commandBufferId] != null ? cbFrame[e.commandBufferId] : 0;
    });
    return { cbFrame, encFrame, frameCount: maxFrame + 1 };
  }

  function getFilteredData() {
    const rdg = ST.rdg;
    if (!rdg) return { encoders: [], edges: [], cbs: [], frames: { cbFrame: {}, encFrame: {}, frameCount: 1 } };
    const frames = computeLogicalFrames(rdg);
    const q = ST.searchText.trim().toLowerCase();
    const insByEnc = {};
    (rdg.insights || []).forEach((it) => {
      if (it.encoderId) (insByEnc[it.encoderId] = insByEnc[it.encoderId] || []).push(it);
    });

    let encoders = (rdg.encoders || []).slice();
    if (ST.frameFilter !== 'all') {
      const fIdx = Number(ST.frameFilter);
      encoders = encoders.filter((e) => frames.encFrame[e.id] === fIdx);
    }

    const activeEncSet = new Set(encoders.map((e) => e.id));
    let edges = (rdg.edges || []).filter((ed) => activeEncSet.has(ed.from) && activeEncSet.has(ed.to));

    if (ST.edgeFilter === 'RAW') {
      edges = edges.filter((ed) => ed.depKind === 'RAW');
    } else if (ST.edgeFilter === 'HAZARD') {
      edges = edges.filter((ed) => ed.depKind === 'WAR' || ed.depKind === 'WAW');
    } else if (ST.edgeFilter === 'SYNC') {
      edges = edges.filter((ed) => ed.depKind === 'FENCE' || ed.depKind === 'EVENT' || ed.depKind === 'ALIAS');
    }

    const matchedEncIds = new Set();
    const matchedEdgeIds = new Set();
    if (q) {
      encoders.forEach((e) => {
        const hay = [
          e.label, e.id, e.type,
          ...(e.debugGroups || []),
          ...(e.attachments || []).map((a) => a.label + ' ' + a.pixelFormat),
          ...(e.reads || []).map((r) => r.label),
          ...(e.writes || []).map((w) => w.label),
        ].join(' ').toLowerCase();
        if (hay.includes(q)) matchedEncIds.add(e.id);
      });
      edges.forEach((ed) => {
        const hay = (ed.resourceLabel + ' ' + ed.depKind + ' ' + ed.pixelFormat).toLowerCase();
        if (hay.includes(q)) {
          matchedEdgeIds.add(ed.id);
          matchedEncIds.add(ed.from);
          matchedEncIds.add(ed.to);
        }
      });
    }

    const cbs = (rdg.commandBuffers || []).filter((cb) => {
      if (ST.frameFilter === 'all') return true;
      return frames.cbFrame[cb.id] === Number(ST.frameFilter);
    });

    return { encoders, edges, cbs, frames, insByEnc, matchedEncIds, matchedEdgeIds, hasQuery: !!q };
  }

  // ---------- Dynamic DAG Layout Engine ----------
  function computeDagLayout(filtered) {
    const { encoders, edges, cbs } = filtered;
    const isLR = ST.layoutDir === 'LR';
    const nodeW = isLR ? 286 : 268;
    const gapMain = isLR ? 150 : 104;
    const gapCross = isLR ? 44 : 48;
    const padX = 56;
    const padY = 64;

    const encById = {};
    encoders.forEach((e) => { encById[e.id] = e; });

    // Compute compact topological layers from filtered edges so layout is always dense & clean
    const preds = {};
    encoders.forEach((e) => { preds[e.id] = []; });
    const orderIdx = {};
    encoders.forEach((e, i) => { orderIdx[e.id] = i; });
    edges.forEach((ed) => {
      if (orderIdx[ed.from] != null && orderIdx[ed.to] != null && orderIdx[ed.from] < orderIdx[ed.to]) {
        if (preds[ed.to].indexOf(ed.from) < 0) preds[ed.to].push(ed.from);
      }
    });

    const layerOf = {};
    encoders.forEach((e) => {
      if (!preds[e.id].length) {
        layerOf[e.id] = 0;
      } else {
        let mx = 0;
        preds[e.id].forEach((p) => { mx = Math.max(mx, layerOf[p] != null ? layerOf[p] : 0); });
        layerOf[e.id] = mx + 1;
      }
    });

    // Append virtual Present Drawable output nodes for CommandBuffers with hasPresent
    const virtualNodes = [];
    const virtualEdges = [];
    cbs.forEach((cb) => {
      if (!cb.hasPresent) return;
      const cbEncs = (cb.encoders || []).map((id) => encById[id]).filter(Boolean);
      if (!cbEncs.length) return;
      // Pick last render encoder with drawable, else last encoder in CB
      let src = null;
      for (let i = cbEncs.length - 1; i >= 0; i--) {
        if ((cbEncs[i].attachments || []).some((a) => a.isDrawable)) {
          src = cbEncs[i];
          break;
        }
      }
      if (!src) src = cbEncs[cbEncs.length - 1];
      const vId = 'present_' + cb.id;
      const vLayer = (layerOf[src.id] != null ? layerOf[src.id] : 0) + 1;
      const drvAtt = (src.attachments || []).find((a) => a.isDrawable) || null;
      virtualNodes.push({
        id: vId,
        isPresentNode: true,
        commandBufferId: cb.id,
        label: 'Present Drawable',
        sub: drvAtt ? (drvAtt.width + '×' + drvAtt.height + ' ' + drvAtt.pixelFormat) : cb.label,
        previewUrl: drvAtt ? drvAtt.previewUrl : '',
        layer: vLayer,
        w: isLR ? 210 : 220,
        h: drvAtt && drvAtt.previewUrl && ST.showThumbs ? 92 : 52,
      });
      virtualEdges.push({
        id: 'vedge_' + cb.id,
        from: src.id,
        to: vId,
        depKind: 'PRESENT',
        resourceLabel: drvAtt ? drvAtt.label : 'Display Drawable',
        dimensions: drvAtt ? (drvAtt.width + '×' + drvAtt.height) : '',
        pixelFormat: drvAtt ? drvAtt.pixelFormat : '',
        virtual: true,
      });
    });

    // Estimate each real encoder card height dynamically
    const nodeDims = {};
    encoders.forEach((e) => {
      const atts = e.attachments || [];
      const shownAtts = Math.min(atts.length, 6);
      let h = 36 + 26 + 24; // head + stats + foot
      if (e.debugGroups && e.debugGroups.length) h += 22;
      if (shownAtts > 0) {
        h += 12 + shownAtts * 44 + (shownAtts - 1) * 5;
        if (atts.length > 6) h += 18;
      } else {
        // Compute/Blit reads/writes summary row
        const rwCount = Math.min(3, (e.reads || []).filter((r) => r.kind === 'texture').length + (e.writes || []).filter((w) => w.kind === 'texture').length);
        h += rwCount > 0 ? (12 + rwCount * 28) : 28;
      }
      nodeDims[e.id] = { w: nodeW, h };
    });

    // Group nodes by layer
    const layers = {};
    encoders.forEach((e) => {
      const l = layerOf[e.id] || 0;
      (layers[l] = layers[l] || []).push({ id: e.id, enc: e, w: nodeDims[e.id].w, h: nodeDims[e.id].h });
    });
    virtualNodes.forEach((vn) => {
      (layers[vn.layer] = layers[vn.layer] || []).push({ id: vn.id, vnode: vn, w: vn.w, h: vn.h });
    });

    const layerKeys = Object.keys(layers).map(Number).sort((a, b) => a - b);

    // Position nodes
    const positions = {};
    let mainCursor = isLR ? padX : padY;
    let maxW = 600;
    let maxH = 400;

    // First compute cross-axis span of each layer to vertically/horizontally center smaller layers nicely
    const layerCrossSpan = {};
    const layerMainSpan = {};
    let maxCrossSpan = 0;
    layerKeys.forEach((lk) => {
      const arr = layers[lk];
      let cross = 0;
      let mainMax = 0;
      arr.forEach((item, idx) => {
        cross += (isLR ? item.h : item.w) + (idx > 0 ? gapCross : 0);
        mainMax = Math.max(mainMax, isLR ? item.w : item.h);
      });
      layerCrossSpan[lk] = cross;
      layerMainSpan[lk] = mainMax;
      maxCrossSpan = Math.max(maxCrossSpan, cross);
    });

    layerKeys.forEach((lk) => {
      const arr = layers[lk];
      const startCross = (isLR ? padY : padX) + Math.max(0, (maxCrossSpan - layerCrossSpan[lk]) / 2);
      let crossCursor = startCross;
      arr.forEach((item) => {
        const x = isLR ? mainCursor : crossCursor;
        const y = isLR ? crossCursor : mainCursor;
        positions[item.id] = { x, y, w: item.w, h: item.h };
        maxW = Math.max(maxW, x + item.w + padX);
        maxH = Math.max(maxH, y + item.h + padY);
        crossCursor += (isLR ? item.h : item.w) + gapCross;
      });
      mainCursor += layerMainSpan[lk] + gapMain;
    });

    // Compute CommandBuffer bounding boxes (skip overlapping boxes that span disconnected rows)
    const cbBoxes = [];
    cbs.forEach((cb) => {
      const ids = (cb.encoders || []).filter((id) => positions[id]);
      if (!ids.length) return;
      let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
      ids.forEach((id) => {
        const p = positions[id];
        minX = Math.min(minX, p.x);
        minY = Math.min(minY, p.y);
        maxX = Math.max(maxX, p.x + p.w);
        maxY = Math.max(maxY, p.y + p.h);
      });
      const overlapsForeign = encoders.some((other) => {
        if (ids.indexOf(other.id) >= 0) return false;
        const op = positions[other.id];
        if (!op) return false;
        return !(op.x + op.w < minX - 6 || op.x > maxX + 6 || op.y + op.h < minY - 6 || op.y > maxY + 6);
      });
      if (overlapsForeign) return;
      cbBoxes.push({
        id: cb.id,
        label: cb.label || cb.id,
        hasPresent: !!cb.hasPresent,
        x: minX - 14,
        y: minY - 22,
        w: (maxX - minX) + 28,
        h: (maxY - minY) + 34,
      });
    });

    // Route all edges (real + virtual present edges)
    const allEdges = edges.concat(virtualEdges);
    // Group parallel edges between same (from, to) pair to separate curves cleanly
    const pairBuckets = {};
    allEdges.forEach((ed) => {
      const key = ed.from + '->' + ed.to;
      (pairBuckets[key] = pairBuckets[key] || []).push(ed);
    });

    const routedEdges = [];
    allEdges.forEach((ed) => {
      const p1 = positions[ed.from];
      const p2 = positions[ed.to];
      if (!p1 || !p2) return;
      const key = ed.from + '->' + ed.to;
      const bucket = pairBuckets[key];
      const bIdx = bucket.indexOf(ed);
      const bCnt = bucket.length;
      const spread = (bIdx - (bCnt - 1) / 2);

      let x1, y1, x2, y2, cx1, cy1, cx2, cy2, lx, ly;
      if (isLR) {
        const slotOff1 = Math.max(-p1.h * 0.34, Math.min(p1.h * 0.34, spread * 18));
        const slotOff2 = Math.max(-p2.h * 0.34, Math.min(p2.h * 0.34, spread * 18));
        x1 = p1.x + p1.w;
        y1 = p1.y + p1.h / 2 + slotOff1;
        x2 = p2.x;
        y2 = p2.y + p2.h / 2 + slotOff2;
        const dx = x2 - x1;
        if (dx >= 24) {
          const bend = Math.max(48, Math.min(200, dx * 0.45));
          cx1 = x1 + bend;
          cy1 = y1 + spread * 12;
          cx2 = x2 - bend;
          cy2 = y2 + spread * 12;
        } else {
          // Back/cross edge arc
          const arc = 64 + Math.abs(spread) * 26;
          cx1 = x1 + arc;
          cy1 = y1 - arc;
          cx2 = x2 - arc;
          cy2 = y2 - arc;
        }
        lx = 0.125 * x1 + 0.375 * cx1 + 0.375 * cx2 + 0.125 * x2;
        ly = 0.125 * y1 + 0.375 * cy1 + 0.375 * cy2 + 0.125 * y2;
      } else {
        const slotOff1 = Math.max(-p1.w * 0.34, Math.min(p1.w * 0.34, spread * 24));
        const slotOff2 = Math.max(-p2.w * 0.34, Math.min(p2.w * 0.34, spread * 24));
        x1 = p1.x + p1.w / 2 + slotOff1;
        y1 = p1.y + p1.h;
        x2 = p2.x + p2.w / 2 + slotOff2;
        y2 = p2.y;
        const dy = y2 - y1;
        const bend = Math.max(40, Math.min(180, Math.abs(dy) * 0.45));
        cx1 = x1 + spread * 14;
        cy1 = y1 + bend;
        cx2 = x2 + spread * 14;
        cy2 = y2 - bend;
        lx = 0.125 * x1 + 0.375 * cx1 + 0.375 * cx2 + 0.125 * x2;
        ly = 0.125 * y1 + 0.375 * cy1 + 0.375 * cy2 + 0.125 * y2;
      }

      const d = `M ${x1.toFixed(1)},${y1.toFixed(1)} C ${cx1.toFixed(1)},${cy1.toFixed(1)} ${cx2.toFixed(1)},${cy2.toFixed(1)} ${x2.toFixed(1)},${y2.toFixed(1)}`;
      routedEdges.push({ edge: ed, d, lx, ly, bCnt, bIdx });
    });

    return {
      width: Math.ceil(maxW + 60),
      height: Math.ceil(maxH + 60),
      positions,
      virtualNodes,
      cbBoxes,
      routedEdges,
      layerOf,
    };
  }

  function computeWindowTitleText() {
    if (ST.page === 'live') return '实时 GPU Counters';
    const rawName = (ST.rdg && ST.rdg.traceName) || (ST.tracePath ? ST.tracePath.split(/[\\/]/).pop() : '') || '';
    const shortName = rawName.replace(/\.gputrace$/i, '').replace(/\.zip$/i, '');
    const seqTag = WIN_SEQ ? (' #' + WIN_SEQ) : '';
    return shortName ? ('Metal RDG' + seqTag + ' — ' + shortName) : ('XCodeCross Metal RDG 调试器' + seqTag);
  }

  function renderMenuBar() {
    if (!IS_STANDALONE) return '';
    const menus = [
      { key: 'app', label: ST.page === 'live' ? '实时 GPU Counters' : 'Metal RDG', cls: 'app' },
      { key: 'file', label: '文件' },
      { key: 'view', label: '视图' },
      { key: 'graph', label: '依赖图' },
      { key: 'tools', label: '工具' },
      { key: 'window', label: '窗口' },
      { key: 'help', label: '帮助' },
    ];
    return (
      '<div class="xrdg-menubar" id="xrdg-menubar" data-drag-region>' +
        '<div class="xrdg-mb-left">' +
          '<span class="xrdg-mb-ico"><svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.3"><rect x="2" y="4" width="6" height="6" rx="1.5"/><rect x="16" y="4" width="6" height="6" rx="1.5"/><rect x="9" y="14" width="6" height="6" rx="1.5"/><path d="M8 7h8M5 10v3a2 2 0 0 0 2 2h2M19 10v3a2 2 0 0 1-2 2h-2"/></svg></span>' +
          '<nav class="xrdg-mb-nav" role="menubar" aria-label="Metal RDG 菜单栏">' +
            menus.map((m) =>
              '<button type="button" class="xrdg-mb-item' + (m.cls ? (' ' + m.cls) : '') + (ST.activeMenu === m.key ? ' active' : '') + '" data-menu="' + m.key + '" role="menuitem">' + esc(m.label) + '</button>'
            ).join('') +
          '</nav>' +
        '</div>' +
        '<div class="xrdg-mb-drag" data-drag-region title="按住拖动移动窗口 · 双击最大化/还原">' +
          (WIN_SEQ ? '<span class="xrdg-win-seq">#' + esc(WIN_SEQ) + '</span>' : '') +
          '<span class="xrdg-mb-title" id="xrdg-mb-title">' + esc(computeWindowTitleText()) + '</span>' +
          (winAlwaysOnTop ? '<span class="xrdg-mb-pin">置顶</span>' : '') +
        '</div>' +
        '<div class="xrdg-mb-right">' +
          '<div class="xrdg-win-pill" aria-label="窗口控制">' +
            '<button type="button" class="xrdg-win-dot red" data-act="win-close" title="关闭窗口 (Ctrl+W)">' +
              '<svg viewBox="0 0 12 12" width="8" height="8"><path d="M3 3L9 9M9 3L3 9" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"/></svg>' +
            '</button>' +
            '<button type="button" class="xrdg-win-dot amber" data-act="win-min" title="最小化">' +
              '<svg viewBox="0 0 12 12" width="8" height="8"><path d="M2.2 6H9.8" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"/></svg>' +
            '</button>' +
            '<button type="button" class="xrdg-win-dot green" data-act="win-max" title="最大化 / 还原">' +
              '<svg viewBox="0 0 12 12" width="8" height="8"><path d="M3 7.2V9H4.8M9 4.8V3H7.2M3.2 8.8L8.8 3.2" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"/></svg>' +
            '</button>' +
          '</div>' +
        '</div>' +
      '</div>'
    );
  }

  // ---------- Render Components ----------
  function renderTopbar() {
    const rdg = ST.rdg;
    const sum = (rdg && rdg.summary) || {};
    const insCount = Number(sum.insightCount || 0);
    const encCount = Number(sum.encoderCount || 0);
    const resCount = Number(sum.resourceCount || 0);

    // Build trace selector options
    const opts = [];
    const seen = new Set();
    if (ST.tracePath) {
      const leaf = ST.tracePath.split(/[\\/]/).pop() || ST.tracePath;
      opts.push({ path: ST.tracePath, label: leaf });
      seen.add(ST.tracePath.toLowerCase());
    }
    (ST.traces || []).forEach((t) => {
      if (!t || !t.path) return;
      const k = t.path.toLowerCase();
      if (seen.has(k)) return;
      seen.add(k);
      const sz = t.bytes ? (' (' + fmtBytes(t.bytes) + ')') : '';
      opts.push({ path: t.path, label: (t.name || t.path) + sz });
    });

    const selectHtml = opts.length
      ? '<select id="xrdg-trace-select" class="xrdg-select" title="切换已抓取的 .gputrace">' +
          opts.map((o) => '<option value="' + esc(o.path) + '"' + (o.path === ST.tracePath ? ' selected' : '') + '>' + esc(o.label) + '</option>').join('') +
        '</select>'
      : '<span style="color:#8b97ad;font-size:11.5px">暂无本地抓帧文件</span>';

    const tabs = [
      { id: 'rdg', label: 'RDG 依赖图', badge: encCount ? String(encCount) : '' },
      { id: 'summary', label: '帧总览', badge: '' },
      { id: 'resources', label: '绑定资源 & RT', badge: resCount ? String(resCount) : '' },
      { id: 'insights', label: 'TBDR 洞察', badge: insCount ? String(insCount) : '', warn: insCount > 0 },
      { id: 'live', label: '实时 GPU Counters', badge: ST.liveRunning ? 'LIVE' : '' },
    ];

    return (
      '<div class="xrdg-topbar"' + (IS_STANDALONE ? ' data-drag-region' : '') + '>' +
        (!IS_STANDALONE
          ? '<div class="xrdg-brand">' +
              '<div class="xrdg-brand-dot"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2"><rect x="2" y="4" width="6" height="6" rx="1.5"/><rect x="16" y="4" width="6" height="6" rx="1.5"/><rect x="9" y="14" width="6" height="6" rx="1.5"/><path d="M8 7h8M5 10v3a2 2 0 0 0 2 2h2M19 10v3a2 2 0 0 1-2 2h-2"/></svg></div>' +
              '<span>Metal RDG 调试器</span>' +
            '</div>'
          : '') +
        '<div class="xrdg-trace-picker">' +
          selectHtml +
          '<button class="xrdg-btn icon-only" data-act="reload-trace" title="重新解析当前 .gputrace">&#x21BB;</button>' +
          '<button class="xrdg-btn" data-act="open-new-window" title="打开新的独立 RDG 窗口，支持多窗口同时对比 (Ctrl+N)">+ 新窗口</button>' +
        '</div>' +
        '<div class="xrdg-drag-spacer" data-drag-region></div>' +
        '<div class="xrdg-tabs">' +
          tabs.map((t) =>
            '<button class="xrdg-tab' + (ST.page === t.id ? ' active' : '') + '" data-act="switch-page" data-page="' + t.id + '">' +
              esc(t.label) +
              (t.badge ? '<span class="xrdg-badge' + (t.warn ? ' warn' : '') + '">' + esc(t.badge) + '</span>' : '') +
            '</button>'
          ).join('') +
        '</div>' +
        '<div class="xrdg-actions">' +
          '<button class="xrdg-btn" data-act="export-json" title="导出完整 xc_rdg_v1.json">导出 JSON</button>' +
          (!IS_STANDALONE ? '<button class="xrdg-btn danger" data-act="close-overlay" title="关闭 RDG 调试器 (Esc)">关闭 &times;</button>' : '') +
        '</div>' +
      '</div>'
    );
  }

  function liveViewMode() {
    if (ST.liveRunning && ST.liveTarget && (ST.liveTarget.mode === 'windows' || ST.liveTarget.mode === 'usb')) {
      return ST.liveTarget.mode;
    }
    const sel = (ST.liveSources || []).find((s) => s.id === ST.liveSelectedSource);
    if (sel) return sel.mode === 'usb' ? 'usb' : 'windows';
    if (ST.liveTarget && (ST.liveTarget.mode === 'windows' || ST.liveTarget.mode === 'usb')) return ST.liveTarget.mode;
    return 'windows';
  }

  function renderMetaStrip() {
    if (ST.page === 'live') {
      const hist = ST.liveHistory || [];
      const latest = hist.length ? hist[hist.length - 1] : null;
      const tgt = ST.liveTarget || {};
      const mode = liveViewMode();
      const modeLabel = mode === 'windows' ? '本机 Windows GPU' : 'USB iOS 真机';
      let body = '';
      if (mode === 'windows') {
        const badge = latest
          ? '<span class="xrdg-meta-pill ok">Windows NVML/PDH 实测</span>'
          : (ST.liveRunning ? '<span class="xrdg-meta-pill ok">LIVE 采集中</span>' : '<span class="xrdg-meta-pill">本机 GPU 计数器就绪</span>');
        const scope = tgt.pid ? ((tgt.processName || '目标进程') + ' (PID ' + tgt.pid + ')') : '本机整机';
        body = badge +
          '<span class="xrdg-meta-kv">GPU:<b>' + esc(tgt.gpuName || (latest && latest.deviceName) || '本机 GPU') + '</b></span>' +
          '<span class="xrdg-meta-kv">采集对象:<b>' + esc(scope) + '</b></span>' +
          '<span class="xrdg-meta-kv">样本点数:<b>' + hist.length + '</b>' + (latest && latest.counterCount ? (' (' + latest.counterCount + ' 项硬件指标)') : '') + '</span>' +
          (ST.livePhase ? '<span style="color:#93c5fd">' + esc(ST.livePhase) + '</span>' : '');
      } else {
        const hwBadge = latest
          ? (latest.hwMeasured ? '<span class="xrdg-meta-pill ok">USB 真机 APS 硬件实测</span>' : '<span class="xrdg-meta-pill warn">USB 快轨计数</span>')
          : (ST.liveRunning ? '<span class="xrdg-meta-pill ok">LIVE 采集中</span>' : '<span class="xrdg-meta-pill">USB 真机计数器就绪</span>');
        body = hwBadge +
          '<span class="xrdg-meta-kv">GPU:<b>' + esc(tgt.gpuName || (latest && latest.deviceName) || 'iOS GPU') + '</b></span>' +
          '<span class="xrdg-meta-kv">USB 设备:<b>' + esc(tgt.deviceName || tgt.udid || '未选择') + '</b></span>' +
          '<span class="xrdg-meta-kv">APS Profile:<b>' + esc(tgt.profile || ST.liveProfile || 13) + '</b></span>' +
          '<span class="xrdg-meta-kv">样本点数:<b>' + hist.length + '</b></span>' +
          (ST.livePhase ? '<span style="color:#93c5fd">' + esc(ST.livePhase) + '</span>' : '');
      }
      return '<div class="xrdg-meta-strip" data-live-mode="' + modeLabel + '">' + body + '</div>';
    }
    if (!ST.rdg) {
      return '<div class="xrdg-meta-strip"><span>' + (ST.loading ? '正在解析真实 .gputrace 数据...' : (ST.loadError ? ('解析失败：' + esc(ST.loadError)) : '请选择一个 .gputrace 开始分析')) + '</span></div>';
    }
    const rdg = ST.rdg;
    const s = rdg.summary || {};
    const srcLabel = rdg.source === 'hybrid' ? 'Hybrid (Sidecar + MTSP)' : (rdg.source === 'gputrace_mtsp' ? '离线 MTSP 二进制解析' : (rdg.source || 'Live'));
    const totalDraws = (rdg.encoders || []).reduce((acc, e) => acc + (e.drawCount || 0), 0);
    const totalDisp = (rdg.encoders || []).reduce((acc, e) => acc + (e.dispatchCount || 0), 0);
    return (
      '<div class="xrdg-meta-strip">' +
        '<span class="xrdg-meta-pill ok">' + esc(srcLabel) + '</span>' +
        '<span class="xrdg-meta-kv">GPU:<b>' + esc(rdg.deviceName || 'Metal GPU') + '</b></span>' +
        '<span class="xrdg-meta-kv">CommandBuffers:<b>' + (s.commandBufferCount || 0) + '</b></span>' +
        '<span class="xrdg-meta-kv">Passes:<b>' + (s.encoderCount || 0) + '</b> (' + (s.renderPassCount || 0) + 'R / ' + (s.computePassCount || 0) + 'C / ' + (s.blitPassCount || 0) + 'B)</span>' +
        '<span class="xrdg-meta-kv">Draws/Dispatches:<b>' + totalDraws + ' / ' + totalDisp + '</b></span>' +
        '<span class="xrdg-meta-kv">依赖边:<b>' + (s.edgeCount || 0) + '</b> (RAW ' + (s.rawEdgeCount || 0) + ' · WAR ' + (s.warEdgeCount || 0) + ' · Sync ' + (s.syncEdgeCount || 0) + ')</span>' +
        '<span class="xrdg-meta-kv">TBDR 附件带宽:<b>' + fmtBytes(s.totalAnalyticalAttachmentBytes || 0) + '</b> (Load ' + fmtBytes(s.totalAnalyticalLoadBytes || 0) + ' / Store ' + fmtBytes(s.totalAnalyticalStoreBytes || 0) + ')</span>' +
        (s.totalWastedBandwidthBytes > 0
          ? '<span class="xrdg-meta-pill warn">可省带宽 ' + fmtBytes(s.totalWastedBandwidthBytes) + '</span>'
          : '') +
      '</div>'
    );
  }

  // ---------- Page 1: Real Interactive RDG Graph ----------
  function renderRdgPage() {
    if (ST.loading) {
      return '<div class="xrdg-center-state"><div class="xrdg-spinner"></div><div>正在解析 <b>' + esc(ST.tracePath.split(/[\\/]/).pop()) + '</b> 的 MTSP 命令流与纹理缩略图...</div></div>';
    }
    if (ST.loadError || !ST.rdg) {
      return (
        '<div class="xrdg-center-state">' +
          '<div style="color:#f87171;font-weight:700;font-size:14px">无法加载 RDG 数据</div>' +
          '<div style="max-width:560px;color:#9ba5b8">' + esc(ST.loadError || '未找到有效的 .gputrace 文件') + '</div>' +
          '<button class="xrdg-btn primary" data-act="reload-trace">重试解析</button>' +
        '</div>'
      );
    }

    const filtered = getFilteredData();
    const layout = computeDagLayout(filtered);
    ST.lastLayout = layout;

    const { encoders, edges, cbs, frames, insByEnc, matchedEncIds, matchedEdgeIds, hasQuery } = filtered;
    const encById = {};
    encoders.forEach((e) => { encById[e.id] = e; });

    // Compute lineage highlight set when an encoder or edge is selected
    const relatedEncIds = new Set();
    const relatedEdgeIds = new Set();
    const hasFocus = !!(ST.selectedEncId && encById[ST.selectedEncId]) || !!ST.selectedEdgeId;
    if (ST.selectedEncId && encById[ST.selectedEncId]) {
      relatedEncIds.add(ST.selectedEncId);
      layout.routedEdges.forEach(({ edge }) => {
        if (edge.from === ST.selectedEncId || edge.to === ST.selectedEncId) {
          relatedEdgeIds.add(edge.id);
          relatedEncIds.add(edge.from);
          relatedEncIds.add(edge.to);
        }
      });
    } else if (ST.selectedEdgeId) {
      const found = layout.routedEdges.find((r) => r.edge.id === ST.selectedEdgeId);
      if (found) {
        relatedEdgeIds.add(found.edge.id);
        relatedEncIds.add(found.edge.from);
        relatedEncIds.add(found.edge.to);
      }
    }

    // ---- 1. Left Sidebar Tree (100% real CommandBuffers & Encoders) ----
    let treeHtml = '';
    cbs.forEach((cb) => {
      const cbEncs = (cb.encoders || []).map((id) => encById[id]).filter(Boolean);
      if (!cbEncs.length) return;
      const fTag = frames.frameCount > 1 ? ('F' + (frames.cbFrame[cb.id] + 1) + ' · ') : '';
      treeHtml += '<div class="xrdg-cb-group">';
      treeHtml += '<div class="xrdg-cb-header" data-act="focus-cb" data-cb="' + esc(cb.id) + '" title="点击聚焦该 CommandBuffer">' +
        '<span>&#x25BE;</span>' +
        '<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' + esc(fTag + (cb.label || cb.id)) + '</span>' +
        (cb.hasPresent ? '<span class="xrdg-cb-present">Present</span>' : '') +
      '</div>';

      cbEncs.forEach((enc) => {
        const isSel = ST.selectedEncId === enc.id;
        const warnCnt = (insByEnc[enc.id] || []).length;
        const isDim = (hasQuery && !matchedEncIds.has(enc.id)) || (ST.warnOnly && warnCnt === 0);
        const bw = (enc.bandwidth || {}).analyticalAttachmentBytes || 0;
        const opsTxt = enc.type === 'render'
          ? ((enc.drawCount || 0) + ' draws')
          : (enc.type === 'compute' ? ((enc.dispatchCount || 0) + ' dispatches') : ((enc.blitCount || 0) + ' blits'));
        const thumbs = (enc.attachments || []).filter((a) => a.previewUrl).slice(0, 4);

        treeHtml += '<div class="xrdg-pass-item' + (isSel ? ' selected' : '') + (isDim ? ' dimmed' : '') + '" data-act="select-enc" data-enc="' + esc(enc.id) + '" data-center="1">' +
          '<div class="xrdg-pass-row1">' +
            '<span class="xrdg-type-dot ' + esc(enc.type) + '"></span>' +
            '<span style="color:#64748b;font-size:10px">#' + enc.index + '</span>' +
            '<span class="xrdg-pass-name" title="' + esc(enc.label) + '">' + esc(enc.label) + '</span>' +
            (warnCnt ? '<span class="xrdg-node-warn">&#x26A0; ' + warnCnt + '</span>' : '') +
          '</div>' +
          '<div class="xrdg-pass-sub">' +
            '<span>' + esc(opsTxt) + '</span>' +
            '<span>&middot;</span>' +
            '<span>' + fmtBytes(bw) + '</span>' +
            '<span>&middot;</span>' +
            '<span>L' + (layout.layerOf[enc.id] || 0) + '</span>' +
          '</div>' +
          (thumbs.length && ST.showThumbs
            ? '<div class="xrdg-pass-thumbs">' + thumbs.map((a) => '<img src="' + esc(safeImgUrl(a.previewUrl)) + '" title="' + esc(a.label) + '"/>').join('') + '</div>'
            : '') +
        '</div>';
      });
      treeHtml += '</div>';
    });

    if (!treeHtml) {
      treeHtml = '<div style="padding:18px;text-align:center;color:#7c889e">当前筛选条件下无 Pass</div>';
    }

    const sidebarHtml =
      '<div class="xrdg-sidebar">' +
        '<div class="xrdg-sidebar-head">' +
          '<input id="xrdg-search-input" class="xrdg-input" placeholder="过滤 Pass / 资源 / DebugGroup..." value="' + esc(ST.searchText) + '"/>' +
          '<div style="display:flex;justify-content:space-between;font-size:10.5px;color:#8390a6">' +
            '<span>' + encoders.length + ' Passes · ' + edges.length + ' 依赖边</span>' +
            '<span style="cursor:pointer;color:#60a5fa" data-act="clear-selection">清除选中</span>' +
          '</div>' +
        '</div>' +
        '<div class="xrdg-tree">' + treeHtml + '</div>' +
      '</div>';

    // ---- 2. Center Interactive DAG Canvas ----
    // CommandBuffer boxes
    let cbBoxesHtml = '';
    layout.cbBoxes.forEach((b) => {
      cbBoxesHtml += '<div class="xrdg-cb-box" style="left:' + b.x + 'px;top:' + b.y + 'px;width:' + b.w + 'px;height:' + b.h + 'px">' +
        '<div class="xrdg-cb-box-title">' + esc(b.label) + (b.hasPresent ? ' · Present' : '') + '</div>' +
      '</div>';
    });

    // SVG Edges with arrowheads
    const markerKinds = ['RAW', 'WAR', 'WAW', 'FENCE', 'EVENT', 'ALIAS', 'PRESENT'];
    let defsHtml = '<defs>';
    markerKinds.forEach((k) => {
      defsHtml += '<marker id="xrdg-arr-' + k + '" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">' +
        '<path d="M 0 1 L 10 5 L 0 9 z" fill="' + depColor(k) + '"/>' +
      '</marker>';
    });
    defsHtml += '</defs>';

    let edgesSvgInner = defsHtml;
    layout.routedEdges.forEach(({ edge, d, lx, ly }) => {
      const k = String(edge.depKind || 'RAW').toUpperCase();
      const col = depColor(k);
      const dash = depDash(k);
      const isSel = ST.selectedEdgeId === edge.id;
      const isRel = relatedEdgeIds.has(edge.id);
      const isDim = (hasFocus && !isRel) || (hasQuery && !matchedEdgeIds.has(edge.id) && !matchedEncIds.has(edge.from) && !matchedEncIds.has(edge.to));
      const lbl = edge.resourceLabel || k;
      const shortLbl = lbl.length > 22 ? (lbl.slice(0, 20) + '…') : lbl;
      const tagW = Math.max(46, shortLbl.length * 6.4 + 14);
      const arrId = markerKinds.indexOf(k) >= 0 ? k : 'RAW';

      edgesSvgInner += '<g class="xrdg-edge-group' + (isSel ? ' selected' : '') + (isDim ? ' dimmed' : '') + '" data-act="select-edge" data-edge="' + esc(edge.id) + '" data-tip-edge="' + esc(edge.id) + '">' +
        '<path class="xrdg-edge-hit" d="' + d + '"/>' +
        '<path class="xrdg-edge-path" d="' + d + '" stroke="' + col + '"' + (dash ? ' stroke-dasharray="' + dash + '"' : '') + ' marker-end="url(#xrdg-arr-' + arrId + ')"/>' +
        (ST.showEdgeLabels && (!isDim || isRel)
          ? '<rect class="xrdg-edge-label-bg" x="' + (lx - tagW / 2).toFixed(1) + '" y="' + (ly - 9).toFixed(1) + '" width="' + tagW.toFixed(1) + '" height="18" style="stroke:' + (isSel ? '#3b82f6' : col) + '"/>' +
            '<text class="xrdg-edge-label-txt" x="' + lx.toFixed(1) + '" y="' + (ly + 3.5).toFixed(1) + '" text-anchor="middle">' + esc(shortLbl) + '</text>'
          : '') +
      '</g>';
    });

    const edgesSvgHtml = '<svg class="xrdg-edges-svg" width="' + layout.width + '" height="' + layout.height + '" viewBox="0 0 ' + layout.width + ' ' + layout.height + '">' + edgesSvgInner + '</svg>';

    // Real Encoder Nodes
    let nodesHtml = '';
    encoders.forEach((enc) => {
      const pos = layout.positions[enc.id];
      if (!pos) return;
      const isSel = ST.selectedEncId === enc.id;
      const isRel = relatedEncIds.has(enc.id) && !isSel;
      const warnCnt = (insByEnc[enc.id] || []).length;
      const isDim = (hasFocus && !relatedEncIds.has(enc.id)) || (hasQuery && !matchedEncIds.has(enc.id)) || (ST.warnOnly && warnCnt === 0);
      const bw = enc.bandwidth || {};
      const attBw = bw.analyticalAttachmentBytes || 0;
      const opsLabel = enc.type === 'render'
        ? ((enc.drawCount || 0) + ' Draws')
        : (enc.type === 'compute' ? ((enc.dispatchCount || 0) + ' Dispatches') : ((enc.blitCount || 0) + ' Blits'));
      const inEdgeCnt = edges.filter((ed) => ed.to === enc.id).length;
      const outEdgeCnt = edges.filter((ed) => ed.from === enc.id).length;

      let bodyHtml = '';
      if (enc.debugGroups && enc.debugGroups.length) {
        bodyHtml += '<div class="xrdg-node-groups" title="' + esc(enc.debugGroups.join(' / ')) + '">' + esc(enc.debugGroups.join(' › ')) + '</div>';
      }

      const atts = enc.attachments || [];
      if (atts.length) {
        bodyHtml += '<div class="xrdg-node-atts">';
        atts.slice(0, 6).forEach((a) => {
          const isMemless = a.storageMode === 'Memoryless';
          const isWarnLoad = a.loadAction === 'Load' && !isMemless;
          const thumbHtml = ST.showThumbs && a.previewUrl
            ? '<img class="xrdg-att-thumb" src="' + esc(safeImgUrl(a.previewUrl)) + '" alt=""/>'
            : '<div class="xrdg-att-ph">' + esc(a.slot.replace('color', 'C').replace('depth', 'D').replace('stencil', 'S')) + '</div>';
          bodyHtml += '<div class="xrdg-att-row" title="' + esc(a.slot + ': ' + a.label + ' (' + a.width + '×' + a.height + ' ' + a.pixelFormat + ', ' + a.storageMode + ', ' + a.loadAction + ' -> ' + a.storeAction + ')') + '">' +
            thumbHtml +
            '<div class="xrdg-att-info">' +
              '<div class="xrdg-att-name">' + esc(a.label || a.slot) + '</div>' +
              '<div class="xrdg-att-meta">' + esc(a.slot) + ' · ' + a.width + '×' + a.height + ' · ' + esc(a.pixelFormat) + '</div>' +
            '</div>' +
            '<span class="xrdg-ls-pill' + (isMemless ? ' memless' : (isWarnLoad ? ' load-warn' : '')) + '">' + esc(isMemless ? 'Memless' : shortLoadStore(a)) + '</span>' +
          '</div>';
        });
        if (atts.length > 6) {
          bodyHtml += '<div style="font-size:10px;color:#7c889e;text-align:center">+' + (atts.length - 6) + ' 个附件...</div>';
        }
        bodyHtml += '</div>';
      } else {
        const rwTex = []
          .concat((enc.reads || []).filter((r) => r.kind === 'texture').map((r) => ({ dir: 'IN', item: r })))
          .concat((enc.writes || []).filter((w) => w.kind === 'texture').map((w) => ({ dir: 'OUT', item: w })));
        bodyHtml += '<div class="xrdg-node-atts">';
        if (rwTex.length) {
          rwTex.slice(0, 3).forEach(({ dir, item }) => {
            bodyHtml += '<div class="xrdg-att-row" style="padding:3px 6px">' +
              '<span class="xrdg-dep-badge ' + (dir === 'IN' ? 'RAW' : 'WAR') + '">' + dir + '</span>' +
              '<div class="xrdg-att-info"><div class="xrdg-att-name">' + esc(item.label || item.resourceId) + '</div></div>' +
            '</div>';
          });
        } else {
          bodyHtml += '<div style="font-size:10.5px;color:#7c889e;padding:4px 2px">Buffer / 无纹理附件 (' + (enc.reads || []).length + ' R / ' + (enc.writes || []).length + ' W)</div>';
        }
        bodyHtml += '</div>';
      }

      nodesHtml +=
        '<div class="xrdg-node ' + esc(enc.type) + (isSel ? ' selected' : '') + (isRel ? ' related' : '') + (isDim ? ' dimmed' : '') + '" ' +
          'style="left:' + pos.x + 'px;top:' + pos.y + 'px;width:' + pos.w + 'px" ' +
          'data-act="select-enc" data-enc="' + esc(enc.id) + '" data-dbl-res="' + esc(enc.id) + '">' +
          '<div class="xrdg-node-head">' +
            '<span class="xrdg-node-idx">#' + enc.index + '</span>' +
            '<span class="xrdg-node-title" title="' + esc(enc.label) + '">' + esc(enc.label) + '</span>' +
            (warnCnt ? '<span class="xrdg-node-warn">&#x26A0; ' + warnCnt + '</span>' : '') +
          '</div>' +
          '<div class="xrdg-node-stats">' +
            '<span>' + esc(enc.type.toUpperCase()) + ' · ' + esc(opsLabel) + '</span>' +
            '<span>TBDR ' + fmtBytes(attBw) + '</span>' +
          '</div>' +
          bodyHtml +
          '<div class="xrdg-node-foot">' +
            '<span>&#x2190; ' + inEdgeCnt + ' 输入依赖 · ' + (enc.reads || []).length + ' 绑定读</span>' +
            '<span>' + outEdgeCnt + ' 输出依赖 &#x2192;</span>' +
          '</div>' +
        '</div>';
    });

    // Virtual Present Drawable nodes
    layout.virtualNodes.forEach((vn) => {
      const pos = layout.positions[vn.id];
      if (!pos) return;
      const isDim = hasFocus && !relatedEncIds.has(vn.id);
      nodesHtml +=
        '<div class="xrdg-node present' + (isDim ? ' dimmed' : '') + '" style="left:' + pos.x + 'px;top:' + pos.y + 'px;width:' + pos.w + 'px">' +
          '<div class="xrdg-node-head">' +
            '<span class="xrdg-node-idx" style="background:rgba(34,197,94,.28);color:#86efac">OUT</span>' +
            '<span class="xrdg-node-title">' + esc(vn.label) + '</span>' +
          '</div>' +
          (vn.previewUrl && ST.showThumbs
            ? '<div style="padding:6px 8px;display:flex;align-items:center;gap:8px">' +
                '<img class="xrdg-att-thumb" style="width:40px;height:40px;flex:0 0 40px" src="' + esc(safeImgUrl(vn.previewUrl)) + '"/>' +
                '<div style="font-size:10.5px;color:#cbd5e1;overflow:hidden;text-overflow:ellipsis">' + esc(vn.sub) + '</div>' +
              '</div>'
            : '<div style="padding:5px 10px;font-size:10.5px;color:#94a3b8">' + esc(vn.sub) + '</div>') +
        '</div>';
    });

    // Frame selector when multiple logical frames exist
    let frameBtns = '';
    if (frames.frameCount > 1) {
      frameBtns = '<select id="xrdg-frame-select" class="xrdg-select" style="height:24px;font-size:11px;max-width:120px" title="按 Present 帧筛选">' +
        '<option value="all"' + (ST.frameFilter === 'all' ? ' selected' : '') + '>全部 (' + frames.frameCount + ' 帧)</option>';
      for (let i = 0; i < frames.frameCount; i++) {
        frameBtns += '<option value="' + i + '"' + (ST.frameFilter === String(i) ? ' selected' : '') + '>仅第 ' + (i + 1) + ' 帧</option>';
      }
      frameBtns += '</select>';
    }

    const canvasColHtml =
      '<div class="xrdg-canvas-col">' +
        '<div id="xrdg-viewport" class="xrdg-viewport">' +
          '<div class="xrdg-legend">' +
            '<span class="xrdg-legend-item"><span class="xrdg-legend-line" style="background:#38bdf8"></span>RAW 写后读</span>' +
            '<span class="xrdg-legend-item"><span class="xrdg-legend-line" style="border-top:2px dashed #f59e0b"></span>WAR 复用</span>' +
            '<span class="xrdg-legend-item"><span class="xrdg-legend-line" style="border-top:2px dotted #a78bfa"></span>Fence 同步</span>' +
            '<span class="xrdg-legend-item"><span class="xrdg-legend-line" style="background:#4ade80"></span>Present</span>' +
            '<span style="color:#64748b">| 拖拽平移 · 滚轮缩放 · 双击看 RT 大图</span>' +
          '</div>' +
          '<div id="xrdg-stage" class="xrdg-stage" style="width:' + layout.width + 'px;height:' + layout.height + 'px;transform:translate(' + ST.panX.toFixed(1) + 'px,' + ST.panY.toFixed(1) + 'px) scale(' + ST.zoom.toFixed(3) + ')">' +
            cbBoxesHtml +
            edgesSvgHtml +
            nodesHtml +
          '</div>' +
        '</div>' +
        '<div class="xrdg-canvas-bar">' +
          frameBtns +
          '<select id="xrdg-edge-filter" class="xrdg-select" style="height:24px;font-size:11px;max-width:130px" title="过滤依赖边类型">' +
            '<option value="all"' + (ST.edgeFilter === 'all' ? ' selected' : '') + '>全部依赖边</option>' +
            '<option value="RAW"' + (ST.edgeFilter === 'RAW' ? ' selected' : '') + '>仅数据流 (RAW)</option>' +
            '<option value="HAZARD"' + (ST.edgeFilter === 'HAZARD' ? ' selected' : '') + '>仅资源复用 (WAR/WAW)</option>' +
            '<option value="SYNC"' + (ST.edgeFilter === 'SYNC' ? ' selected' : '') + '>仅同步 (Fence/Alias)</option>' +
          '</select>' +
          '<button class="xrdg-btn' + (ST.layoutDir === 'LR' ? ' active' : '') + '" style="height:24px;font-size:11px" data-act="toggle-layout">方向: ' + (ST.layoutDir === 'LR' ? '左→右' : '上→下') + '</button>' +
          '<button class="xrdg-btn' + (ST.showThumbs ? ' active' : '') + '" style="height:24px;font-size:11px" data-act="toggle-thumbs">缩略图</button>' +
          '<button class="xrdg-btn' + (ST.showEdgeLabels ? ' active' : '') + '" style="height:24px;font-size:11px" data-act="toggle-edge-labels">边标签</button>' +
          '<button class="xrdg-btn' + (ST.warnOnly ? ' active' : '') + '" style="height:24px;font-size:11px" data-act="toggle-warn-only">仅看警告</button>' +
          '<div style="margin-left:auto;display:flex;align-items:center;gap:6px">' +
            '<div class="xrdg-zoom-grp">' +
              '<button class="xrdg-btn icon-only" style="height:20px;width:22px;border:none;background:transparent" data-act="zoom-out" title="缩小">&minus;</button>' +
              '<span id="xrdg-zoom-val" class="xrdg-zoom-val" data-act="zoom-reset" title="重置为 100%">' + Math.round(ST.zoom * 100) + '%</span>' +
              '<button class="xrdg-btn icon-only" style="height:20px;width:22px;border:none;background:transparent" data-act="zoom-in" title="放大">+</button>' +
            '</div>' +
            '<button class="xrdg-btn" style="height:24px;font-size:11px" data-act="zoom-fit" title="适应画布">适应窗口</button>' +
            '<button class="xrdg-btn' + (ST.inspectorOpen ? ' active' : '') + '" style="height:24px;font-size:11px" data-act="toggle-inspector">属性面板</button>' +
          '</div>' +
        '</div>' +
      '</div>';

    // ---- 3. Right Inspector Panel ----
    const inspectorHtml = renderInspector(filtered);

    return sidebarHtml + canvasColHtml + inspectorHtml;
  }

  function renderInspector(filtered) {
    if (!ST.inspectorOpen) return '<div class="xrdg-inspector hidden"></div>';
    const rdg = ST.rdg;
    const { encoders, edges, insByEnc } = filtered;
    const encById = {};
    (rdg.encoders || []).forEach((e) => { encById[e.id] = e; });

    // Edge selected mode
    if (ST.selectedEdgeId) {
      const edge = (rdg.edges || []).find((ed) => ed.id === ST.selectedEdgeId);
      if (edge) {
        const res = (rdg.resources || {})[edge.resourceId] || {};
        const fromEnc = encById[edge.from];
        const toEnc = encById[edge.to];
        // Find all producers & consumers of this resource across the frame
        const producers = [];
        const consumers = [];
        (rdg.encoders || []).forEach((e) => {
          const writesAtt = (e.attachments || []).some((a) => a.resourceId === edge.resourceId && a.storeAction !== 'DontCare');
          const writesRw = (e.writes || []).some((w) => w.resourceId === edge.resourceId);
          const readsAtt = (e.attachments || []).some((a) => a.resourceId === edge.resourceId && a.loadAction === 'Load');
          const readsRw = (e.reads || []).some((r) => r.resourceId === edge.resourceId);
          if (writesAtt || writesRw) producers.push(e);
          if (readsAtt || readsRw) consumers.push(e);
        });

        return (
          '<div class="xrdg-inspector">' +
            '<div class="xrdg-insp-head">' +
              '<div>' +
                '<div class="xrdg-insp-title"><span class="xrdg-dep-badge ' + esc(edge.depKind) + '">' + esc(edge.depKind) + '</span>' + esc(edge.resourceLabel) + '</div>' +
                '<div class="xrdg-insp-sub">' + esc(edge.dimensions || '') + ' ' + esc(edge.pixelFormat || '') + (edge.bytes ? (' · ' + fmtBytes(edge.bytes)) : '') + '</div>' +
              '</div>' +
              '<button class="xrdg-btn icon-only" data-act="clear-selection" title="关闭">&times;</button>' +
            '</div>' +
            '<div class="xrdg-insp-scroll">' +
              (res.previewUrl
                ? '<div class="xrdg-sec"><div class="xrdg-checker" style="height:170px;cursor:pointer" data-act="open-lightbox" data-url="' + esc(safeImgUrl(res.previewUrl)) + '" data-title="' + esc(res.label || edge.resourceLabel) + '" data-meta="' + esc((res.width || 0) + '×' + (res.height || 0) + ' ' + (res.pixelFormat || '')) + '">' +
                    '<img src="' + esc(safeImgUrl(res.previewUrl)) + '" style="max-width:100%;max-height:100%;object-fit:contain"/>' +
                  '</div></div>'
                : '') +
              '<div class="xrdg-sec">' +
                '<div class="xrdg-sec-title">依赖连接</div>' +
                '<div class="xrdg-list-card clickable" data-act="select-enc" data-enc="' + esc(edge.from) + '" data-center="1"><b>上游 Pass:</b> #' + (fromEnc ? fromEnc.index : '?') + ' ' + esc(fromEnc ? fromEnc.label : edge.from) + '</div>' +
                '<div class="xrdg-list-card clickable" data-act="select-enc" data-enc="' + esc(edge.to) + '" data-center="1"><b>下游 Pass:</b> #' + (toEnc ? toEnc.index : '?') + ' ' + esc(toEnc ? toEnc.label : edge.to) + '</div>' +
              '</div>' +
              '<div class="xrdg-sec">' +
                '<div class="xrdg-sec-title">资源属性</div>' +
                '<div class="xrdg-kv-grid">' +
                  '<div class="xrdg-stat-box"><div class="k">资源 ID</div><div class="v" style="font-size:11px">' + esc(edge.resourceId) + '</div></div>' +
                  '<div class="xrdg-stat-box"><div class="k">存储模式</div><div class="v">' + esc(res.storageMode || '-') + '</div></div>' +
                  '<div class="xrdg-stat-box"><div class="k">角色</div><div class="v">' + esc(edge.role || '-') + '</div></div>' +
                  '<div class="xrdg-stat-box"><div class="k">显存估算</div><div class="v">' + fmtBytes(res.byteSize || edge.bytes || 0) + '</div></div>' +
                '</div>' +
              '</div>' +
              '<div class="xrdg-sec">' +
                '<div class="xrdg-sec-title">全帧写入者 (' + producers.length + ')</div>' +
                producers.map((p) => '<div class="xrdg-list-card clickable" data-act="select-enc" data-enc="' + esc(p.id) + '" data-center="1">#' + p.index + ' ' + esc(p.label) + '</div>').join('') +
              '</div>' +
              '<div class="xrdg-sec">' +
                '<div class="xrdg-sec-title">全帧读取者 (' + consumers.length + ')</div>' +
                (consumers.length
                  ? consumers.map((c) => '<div class="xrdg-list-card clickable" data-act="select-enc" data-enc="' + esc(c.id) + '" data-center="1">#' + c.index + ' ' + esc(c.label) + '</div>').join('')
                  : '<div style="color:#7c889e">无后续读取</div>') +
              '</div>' +
            '</div>' +
          '</div>'
        );
      }
    }

    // Encoder selected mode (fallback to first encoder if none selected)
    const enc = (ST.selectedEncId && encById[ST.selectedEncId]) || encoders[0];
    if (!enc) {
      return '<div class="xrdg-inspector"><div class="xrdg-center-state">点击任意 Pass 或连线查看详情</div></div>';
    }

    const cb = (rdg.commandBuffers || []).find((c) => c.id === enc.commandBufferId);
    const bw = enc.bandwidth || {};
    const loadB = bw.analyticalLoadBytes || 0;
    const storeB = bw.analyticalStoreBytes || 0;
    const resB = bw.analyticalResolveBytes || 0;
    const sampB = bw.analyticalSampleReadBytes || 0;
    const totB = Math.max(1, loadB + storeB + resB + sampB);

    const inEdges = edges.filter((ed) => ed.to === enc.id);
    const outEdges = edges.filter((ed) => ed.from === enc.id);
    const insList = insByEnc[enc.id] || [];

    return (
      '<div class="xrdg-inspector">' +
        '<div class="xrdg-insp-head">' +
          '<div>' +
            '<div class="xrdg-insp-title">#' + enc.index + ' ' + esc(enc.label) + '</div>' +
            '<div class="xrdg-insp-sub">' + esc(enc.type.toUpperCase()) + ' · ' + esc(cb ? cb.label : enc.commandBufferId) + '</div>' +
          '</div>' +
          '<button class="xrdg-btn" style="height:24px;font-size:11px" data-act="open-pass-resources" data-enc="' + esc(enc.id) + '">RT 大图</button>' +
        '</div>' +
        '<div class="xrdg-insp-scroll">' +
          '<div class="xrdg-sec">' +
            '<div class="xrdg-kv-grid">' +
              '<div class="xrdg-stat-box"><div class="k">Draws / Dispatches / Blits</div><div class="v">' + (enc.drawCount || 0) + ' / ' + (enc.dispatchCount || 0) + ' / ' + (enc.blitCount || 0) + '</div></div>' +
              '<div class="xrdg-stat-box"><div class="k">TBDR 附件流量</div><div class="v">' + fmtBytes(bw.analyticalAttachmentBytes || 0) + '</div></div>' +
              '<div class="xrdg-stat-box"><div class="k">采样读估算</div><div class="v">' + fmtBytes(sampB) + '</div></div>' +
              '<div class="xrdg-stat-box"><div class="k">拓扑层级 / GPU 耗时</div><div class="v">L' + (enc.layer || 0) + ' · ' + (enc.gpuTimeUs > 0 ? (enc.gpuTimeUs.toFixed(1) + ' μs') : 'N/A') + '</div></div>' +
            '</div>' +
          '</div>' +

          '<div class="xrdg-sec">' +
            '<div class="xrdg-sec-title"><span>TBDR 带宽拆解</span><span>' + fmtBytes(loadB + storeB + resB + sampB) + '</span></div>' +
            '<div class="xrdg-bw-bar">' +
              '<div style="width:' + (loadB * 100 / totB).toFixed(1) + '%;background:#f59e0b" title="Load ' + fmtBytes(loadB) + '"></div>' +
              '<div style="width:' + (storeB * 100 / totB).toFixed(1) + '%;background:#3b82f6" title="Store ' + fmtBytes(storeB) + '"></div>' +
              '<div style="width:' + (resB * 100 / totB).toFixed(1) + '%;background:#22c55e" title="Resolve ' + fmtBytes(resB) + '"></div>' +
              '<div style="width:' + (sampB * 100 / totB).toFixed(1) + '%;background:#a855f7" title="Sampled ' + fmtBytes(sampB) + '"></div>' +
            '</div>' +
            '<div style="display:flex;flex-wrap:wrap;gap:8px;font-size:10.5px;color:#94a3b8">' +
              '<span><b style="color:#fbbf24">●</b> Load ' + fmtBytes(loadB) + '</span>' +
              '<span><b style="color:#60a5fa">●</b> Store ' + fmtBytes(storeB) + '</span>' +
              (resB ? '<span><b style="color:#4ade80">●</b> Resolve ' + fmtBytes(resB) + '</span>' : '') +
              '<span><b style="color:#c084fc">●</b> Sample ' + fmtBytes(sampB) + '</span>' +
            '</div>' +
          '</div>' +

          (insList.length
            ? '<div class="xrdg-sec"><div class="xrdg-sec-title" style="color:#fbbf24">TBDR 洞察 (' + insList.length + ')</div>' +
                insList.map((it) =>
                  '<div class="xrdg-list-card" style="border-color:rgba(245,158,11,.4);background:rgba(245,158,11,.08)">' +
                    '<div style="font-weight:700;color:#fbbf24">' + esc(it.title) + '</div>' +
                    '<div style="font-size:11px;color:#dce2ee;margin-top:3px">' + esc(it.detail) + '</div>' +
                    '<div style="font-size:10.5px;color:#94a3b8;margin-top:3px">建议：' + esc(it.recommendation) + '</div>' +
                  '</div>'
                ).join('') +
              '</div>'
            : '') +

          ((enc.attachments || []).length
            ? '<div class="xrdg-sec"><div class="xrdg-sec-title">Render Attachments (' + enc.attachments.length + ')</div>' +
                enc.attachments.map((a) =>
                  '<div class="xrdg-list-card" style="display:flex;gap:8px;align-items:center">' +
                    (a.previewUrl
                      ? '<img class="xrdg-att-thumb" style="width:42px;height:42px;flex:0 0 42px;cursor:pointer" src="' + esc(safeImgUrl(a.previewUrl)) + '" data-act="open-lightbox" data-url="' + esc(safeImgUrl(a.previewUrl)) + '" data-title="' + esc(a.label) + '" data-meta="' + esc(a.slot + ' · ' + a.width + '×' + a.height + ' ' + a.pixelFormat + ' · ' + a.storageMode + ' · ' + a.loadAction + ' → ' + a.storeAction) + '"/>'
                      : '<div class="xrdg-att-ph" style="width:42px;height:42px;flex:0 0 42px">' + esc(a.slot) + '</div>') +
                    '<div style="flex:1;min-width:0">' +
                      '<div style="font-weight:600;color:#eef2f9;word-break:break-word">' + esc(a.label) + '</div>' +
                      '<div style="font-size:10.5px;color:#8f9bb2">' + esc(a.slot) + ' · ' + a.width + '×' + a.height + ' · ' + esc(a.pixelFormat) + '</div>' +
                      '<div style="font-size:10.5px;color:#cbd5e1;margin-top:2px">' + esc(a.storageMode) + ' · <b>' + esc(a.loadAction) + ' → ' + esc(a.storeAction) + '</b> · ' + fmtBytes(a.analyticalTotalBytes) + '</div>' +
                    '</div>' +
                  '</div>'
                ).join('') +
              '</div>'
            : '') +

          '<div class="xrdg-sec">' +
            '<div class="xrdg-sec-title">上游依赖 (' + inEdges.length + ')</div>' +
            (inEdges.length
              ? inEdges.map((ed) => {
                  const pe = encById[ed.from];
                  return '<div class="xrdg-list-card clickable" data-act="select-enc" data-enc="' + esc(ed.from) + '" data-center="1">' +
                    '<div><span class="xrdg-dep-badge ' + esc(ed.depKind) + '">' + esc(ed.depKind) + '</span><b>' + esc(ed.resourceLabel) + '</b></div>' +
                    '<div style="font-size:10.5px;color:#8f9bb2;margin-top:2px">来自 #' + (pe ? pe.index : '?') + ' ' + esc(pe ? pe.label : ed.from) + ' (' + esc(ed.dimensions) + ' ' + esc(ed.pixelFormat) + ')</div>' +
                  '</div>';
                }).join('')
              : '<div style="color:#64748b;font-size:11px">无上游依赖（根 Pass）</div>') +
          '</div>' +

          '<div class="xrdg-sec">' +
            '<div class="xrdg-sec-title">下游依赖 (' + outEdges.length + ')</div>' +
            (outEdges.length
              ? outEdges.map((ed) => {
                  const ne = encById[ed.to];
                  return '<div class="xrdg-list-card clickable" data-act="select-enc" data-enc="' + esc(ed.to) + '" data-center="1">' +
                    '<div><span class="xrdg-dep-badge ' + esc(ed.depKind) + '">' + esc(ed.depKind) + '</span><b>' + esc(ed.resourceLabel) + '</b></div>' +
                    '<div style="font-size:10.5px;color:#8f9bb2;margin-top:2px">流向 #' + (ne ? ne.index : '?') + ' ' + esc(ne ? ne.label : ed.to) + '</div>' +
                  '</div>';
                }).join('')
              : '<div style="color:#64748b;font-size:11px">无下游依赖（末端 Pass）</div>') +
          '</div>' +

          '<div class="xrdg-sec">' +
            '<div class="xrdg-sec-title">Shader 绑定读 (' + (enc.reads || []).length + ') / 写 (' + (enc.writes || []).length + ')</div>' +
            ((enc.reads || []).slice(0, 16).map((r) =>
              '<div style="display:flex;justify-content:space-between;gap:6px;padding:3px 0;border-bottom:1px solid #212733;font-size:11px">' +
                '<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="' + esc(r.label) + '"><span style="color:#60a5fa">R</span> ' + esc(r.label || r.resourceId) + '</span>' +
                '<span style="color:#7c889e;flex-shrink:0">' + esc(r.stage + ':' + r.slot) + ' ' + esc(r.kind) + '</span>' +
              '</div>'
            ).join('') || '<div style="color:#64748b;font-size:11px">无绑定资源</div>') +
            ((enc.reads || []).length > 16 ? '<div style="font-size:10.5px;color:#60a5fa;margin-top:5px;cursor:pointer" data-act="open-pass-resources" data-enc="' + esc(enc.id) + '">查看全部 ' + enc.reads.length + ' 项绑定资源 →</div>' : '') +
          '</div>' +
        '</div>' +
      '</div>'
    );
  }

  // ---------- Page 2: Summary ----------
  function renderSummaryPage() {
    if (!ST.rdg) return '<div class="xrdg-center-state">暂无可展示的帧总览</div>';
    const rdg = ST.rdg;
    const s = rdg.summary || {};
    const encs = rdg.encoders || [];

    // Locate final Drawable preview
    let drvAtt = null;
    for (let i = encs.length - 1; i >= 0; i--) {
      const found = (encs[i].attachments || []).find((a) => a.isDrawable && a.previewUrl);
      if (found) { drvAtt = found; break; }
    }
    if (!drvAtt) {
      const th = (rdg.thumbnails || []).find((t) => t.isDrawable && t.previewUrl) || (rdg.thumbnails || []).find((t) => t.previewUrl);
      if (th) drvAtt = { label: th.rawFile, width: th.width, height: th.height, pixelFormat: th.pixelFormat, previewUrl: th.previewUrl };
    }

    const totalDraws = encs.reduce((a, e) => a + (e.drawCount || 0), 0);
    const totalDisp = encs.reduce((a, e) => a + (e.dispatchCount || 0), 0);
    const totalBlits = encs.reduce((a, e) => a + (e.blitCount || 0), 0);
    const maxPassBw = Math.max(1, ...encs.map((e) => (e.bandwidth || {}).analyticalAttachmentBytes || 0));

    const sortedPasses = encs.slice().sort((a, b) => ((b.bandwidth || {}).analyticalAttachmentBytes || 0) - ((a.bandwidth || {}).analyticalAttachmentBytes || 0));

    return (
      '<div class="xrdg-page-scroll">' +
        '<div class="xrdg-grid-2">' +
          '<div class="xrdg-card">' +
            '<div class="xrdg-card-h"><span>最终渲染画面 (Drawable)</span>' +
              (drvAtt ? '<span style="font-size:11px;color:#8f9bb2;font-weight:500">' + drvAtt.width + '×' + drvAtt.height + ' · ' + esc(drvAtt.pixelFormat) + '</span>' : '') +
            '</div>' +
            '<div class="xrdg-checker" style="height:340px;padding:10px">' +
              (drvAtt && drvAtt.previewUrl
                ? '<img src="' + esc(safeImgUrl(drvAtt.previewUrl)) + '" style="max-width:100%;max-height:100%;object-fit:contain;cursor:pointer" data-act="open-lightbox" data-url="' + esc(safeImgUrl(drvAtt.previewUrl)) + '" data-title="' + esc(drvAtt.label) + '" data-meta="' + esc(drvAtt.width + '×' + drvAtt.height + ' ' + drvAtt.pixelFormat) + '"/>'
                : '<span style="color:#7c889e">该 trace 未包含 Drawable 像素数据</span>') +
            '</div>' +
          '</div>' +
          '<div class="xrdg-card">' +
            '<div class="xrdg-card-h"><span>帧执行概览</span><button class="xrdg-btn primary" style="height:24px;font-size:11px" data-act="switch-page" data-page="rdg">打开 RDG 依赖图</button></div>' +
            '<div class="xrdg-kv-grid" style="grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px">' +
              '<div class="xrdg-stat-box"><div class="k">CommandBuffers</div><div class="v">' + (s.commandBufferCount || 0) + '</div></div>' +
              '<div class="xrdg-stat-box"><div class="k">Render Passes</div><div class="v">' + (s.renderPassCount || 0) + '</div></div>' +
              '<div class="xrdg-stat-box"><div class="k">Compute / Blit</div><div class="v">' + (s.computePassCount || 0) + ' / ' + (s.blitPassCount || 0) + '</div></div>' +
              '<div class="xrdg-stat-box"><div class="k">Draw Calls</div><div class="v">' + totalDraws + '</div></div>' +
              '<div class="xrdg-stat-box"><div class="k">Dispatch / Blit</div><div class="v">' + totalDisp + ' / ' + totalBlits + '</div></div>' +
              '<div class="xrdg-stat-box"><div class="k">依赖边 (RAW/WAR)</div><div class="v">' + (s.edgeCount || 0) + ' (' + (s.rawEdgeCount || 0) + '/' + (s.warEdgeCount || 0) + ')</div></div>' +
              '<div class="xrdg-stat-box"><div class="k">TBDR Load 读</div><div class="v" style="color:#fbbf24">' + fmtBytes(s.totalAnalyticalLoadBytes || 0) + '</div></div>' +
              '<div class="xrdg-stat-box"><div class="k">TBDR Store 写</div><div class="v" style="color:#60a5fa">' + fmtBytes(s.totalAnalyticalStoreBytes || 0) + '</div></div>' +
              '<div class="xrdg-stat-box"><div class="k">Shader 采样估算</div><div class="v" style="color:#c084fc">' + fmtBytes(s.totalAnalyticalSampleReadBytes || 0) + '</div></div>' +
            '</div>' +
            '<div style="font-size:11.5px;color:#94a3b8;line-height:1.7">' +
              '<div><b>Trace 文件：</b>' + esc(rdg.traceName || ST.tracePath) + '</div>' +
              '<div><b>GPU 设备：</b>' + esc(rdg.deviceName || 'Metal GPU') + ' · <b>资源总数：</b>' + (s.textureCount || 0) + ' 纹理 / ' + (s.bufferCount || 0) + ' Buffer</div>' +
              '<div><b>TBDR 洞察：</b>' + (s.insightCount || 0) + ' 条 · 可节省带宽 ' + fmtBytes(s.totalWastedBandwidthBytes || 0) + ' · 可省 Memoryless 显存 ' + fmtBytes(s.totalMemorylessRamSavingsBytes || 0) + '</div>' +
            '</div>' +
          '</div>' +
        '</div>' +

        '<div class="xrdg-card" style="margin-bottom:16px">' +
          '<div class="xrdg-card-h"><span>Pass TBDR 附件带宽排行</span><span style="font-size:11px;color:#8f9bb2;font-weight:400">点击任意行跳转 RDG 对应节点</span></div>' +
          '<table class="xrdg-table">' +
            '<thead><tr><th>#</th><th>Pass 名称</th><th>类型</th><th>Draws/Disp</th><th>Load</th><th>Store</th><th>附件总流量</th><th style="width:220px">占比</th></tr></thead>' +
            '<tbody>' +
              sortedPasses.map((e) => {
                const bw = e.bandwidth || {};
                const att = bw.analyticalAttachmentBytes || 0;
                const pct = Math.min(100, att * 100 / maxPassBw);
                return '<tr class="clickable" data-act="jump-enc" data-enc="' + esc(e.id) + '">' +
                  '<td>#' + e.index + '</td>' +
                  '<td><b>' + esc(e.label) + '</b></td>' +
                  '<td>' + esc(e.type) + '</td>' +
                  '<td>' + (e.drawCount || 0) + ' / ' + (e.dispatchCount || 0) + '</td>' +
                  '<td style="color:#fbbf24">' + fmtBytes(bw.analyticalLoadBytes || 0) + '</td>' +
                  '<td style="color:#60a5fa">' + fmtBytes(bw.analyticalStoreBytes || 0) + '</td>' +
                  '<td><b>' + fmtBytes(att) + '</b></td>' +
                  '<td><div style="height:8px;background:#101319;border-radius:4px;overflow:hidden"><div style="width:' + pct.toFixed(1) + '%;height:100%;background:linear-gradient(90deg,#3b82f6,#38bdf8)"></div></div></td>' +
                '</tr>';
              }).join('') +
            '</tbody>' +
          '</table>' +
        '</div>' +

        renderThumbWallCard(rdg) +
      '</div>'
    );
  }

  function renderThumbWallCard(rdg) {
    const texRes = Object.values(rdg.resources || {}).filter((r) => r && r.kind === 'texture' && r.previewUrl);
    if (!texRes.length) return '';
    return (
      '<div class="xrdg-card">' +
        '<div class="xrdg-card-h"><span>本帧已解码 Render Target / 纹理缩略图 (' + texRes.length + ')</span></div>' +
        '<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(175px,1fr));gap:10px">' +
          texRes.map((r) =>
            '<div class="xrdg-list-card clickable" style="margin:0;padding:8px" data-act="open-lightbox" data-url="' + esc(safeImgUrl(r.previewUrl)) + '" data-title="' + esc(r.label) + '" data-meta="' + esc(r.width + '×' + r.height + ' · ' + r.pixelFormat + ' · ' + r.storageMode + ' · ' + fmtBytes(r.byteSize)) + '">' +
              '<div class="xrdg-checker" style="height:110px;margin-bottom:6px"><img src="' + esc(safeImgUrl(r.previewUrl)) + '" style="max-width:100%;max-height:100%;object-fit:contain"/></div>' +
              '<div style="font-weight:600;font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="' + esc(r.label) + '">' + esc(r.label) + '</div>' +
              '<div style="font-size:10px;color:#8b97ad">' + r.width + '×' + r.height + ' · ' + esc(r.pixelFormat) + '</div>' +
            '</div>'
          ).join('') +
        '</div>' +
      '</div>'
    );
  }

  // ---------- Page 3: Bound Resources & RT Preview ----------
  function collectResourcesForView() {
    const rdg = ST.rdg;
    if (!rdg) return { items: [], pass: null };
    const encs = rdg.encoders || [];
    const pass = (ST.selectedEncId && encs.find((e) => e.id === ST.selectedEncId)) || encs[0] || null;
    const resMap = rdg.resources || {};
    const items = [];

    if (ST.resScope === 'pass' && pass) {
      (pass.attachments || []).forEach((a, idx) => {
        items.push({
          key: 'att_' + idx + '_' + a.resourceId,
          group: 'Attachment',
          binding: a.slot,
          label: a.label || a.resourceId,
          kind: 'texture',
          usage: a.loadAction + ' → ' + a.storeAction,
          format: a.pixelFormat || '-',
          dims: a.width && a.height ? (a.width + '×' + a.height) : '-',
          width: a.width || 0,
          height: a.height || 0,
          storageMode: a.storageMode || '-',
          bytes: a.analyticalTotalBytes || (resMap[a.resourceId] || {}).byteSize || 0,
          previewUrl: a.previewUrl || (resMap[a.resourceId] || {}).previewUrl || '',
        });
      });
      (pass.reads || []).forEach((r, idx) => {
        const res = resMap[r.resourceId] || {};
        items.push({
          key: 'rd_' + idx + '_' + r.resourceId,
          group: 'Read',
          binding: (r.stage || '') + ':' + r.slot,
          label: r.label || res.label || r.resourceId,
          kind: r.kind || res.kind || 'texture',
          usage: 'Read',
          format: r.pixelFormat || res.pixelFormat || (r.kind === 'buffer' ? 'Buffer' : '-'),
          dims: r.dimensions || (res.width ? (res.width + '×' + res.height) : '-'),
          width: res.width || 0,
          height: res.height || 0,
          storageMode: res.storageMode || '-',
          bytes: r.byteSize || res.byteSize || 0,
          previewUrl: res.previewUrl || '',
        });
      });
      (pass.writes || []).forEach((w, idx) => {
        const res = resMap[w.resourceId] || {};
        items.push({
          key: 'wr_' + idx + '_' + w.resourceId,
          group: 'Write',
          binding: (w.stage || '') + ':' + w.slot,
          label: w.label || res.label || w.resourceId,
          kind: w.kind || res.kind || 'texture',
          usage: 'Write',
          format: w.pixelFormat || res.pixelFormat || '-',
          dims: w.dimensions || (res.width ? (res.width + '×' + res.height) : '-'),
          width: res.width || 0,
          height: res.height || 0,
          storageMode: res.storageMode || '-',
          bytes: w.byteSize || res.byteSize || 0,
          previewUrl: res.previewUrl || '',
        });
      });
    } else {
      Object.values(resMap).forEach((r) => {
        if (!r || !r.id) return;
        items.push({
          key: 'all_' + r.id,
          group: r.kind === 'texture' ? 'Texture' : (r.kind === 'buffer' ? 'Buffer' : r.kind),
          binding: r.id,
          label: r.label || r.id,
          kind: r.kind || 'texture',
          usage: r.storageMode || '-',
          format: r.pixelFormat || (r.kind === 'buffer' ? 'Buffer' : '-'),
          dims: r.width ? (r.width + '×' + r.height) : '-',
          width: r.width || 0,
          height: r.height || 0,
          storageMode: r.storageMode || '-',
          bytes: r.byteSize || 0,
          previewUrl: r.previewUrl || '',
        });
      });
    }

    const q = ST.resSearch.trim().toLowerCase();
    const filtered = q
      ? items.filter((it) => (it.label + ' ' + it.binding + ' ' + it.format + ' ' + it.group).toLowerCase().includes(q))
      : items;
    return { items: filtered, pass };
  }

  function channelFilterCss(ch) {
    if (ch === 'r') return 'url(#xrdg-ch-r)';
    if (ch === 'g') return 'url(#xrdg-ch-g)';
    if (ch === 'b') return 'url(#xrdg-ch-b)';
    if (ch === 'luma') return 'grayscale(100%)';
    return 'none';
  }

  function renderResourcesPage() {
    if (!ST.rdg) return '<div class="xrdg-center-state">暂无资源数据</div>';
    const encs = ST.rdg.encoders || [];
    const { items, pass } = collectResourcesForView();
    const previewables = items.filter((it) => it.previewUrl);
    let selItem = items.find((it) => it.key === ST.resSelectedKey) || previewables[0] || items[0] || null;
    if (selItem && ST.resSelectedKey !== selItem.key) ST.resSelectedKey = selItem.key;

    const svgFilters =
      '<svg width="0" height="0" style="position:absolute">' +
        '<filter id="xrdg-ch-r"><feColorMatrix type="matrix" values="1 0 0 0 0  1 0 0 0 0  1 0 0 0 0  0 0 0 1 0"/></filter>' +
        '<filter id="xrdg-ch-g"><feColorMatrix type="matrix" values="0 1 0 0 0  0 1 0 0 0  0 1 0 0 0  0 0 0 1 0"/></filter>' +
        '<filter id="xrdg-ch-b"><feColorMatrix type="matrix" values="0 0 1 0 0  0 0 1 0 0  0 0 1 0 0  0 0 0 1 0"/></filter>' +
      '</svg>';

    let rightBody = '';
    const fCss = channelFilterCss(ST.resChannel);
    if (ST.resViewMode === 'quad' && previewables.length > 1) {
      const cells = previewables.slice(0, 4);
      rightBody = '<div class="xrdg-quad-grid">' +
        cells.map((it) =>
          '<div class="xrdg-quad-cell' + (selItem && selItem.key === it.key ? ' active' : '') + '" data-act="select-res-single" data-key="' + esc(it.key) + '">' +
            '<div class="xrdg-quad-cell-h">' +
              '<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' + esc(it.binding + ': ' + it.label) + '</span>' +
              '<span style="color:#8f9bb2;font-weight:400;flex-shrink:0">' + esc(it.dims + ' ' + it.format) + '</span>' +
            '</div>' +
            '<div class="xrdg-quad-cell-img">' +
              '<img src="' + esc(safeImgUrl(it.previewUrl)) + '" style="filter:' + fCss + '"/>' +
            '</div>' +
          '</div>'
        ).join('') +
      '</div>';
    } else if (selItem && selItem.previewUrl) {
      const zStyle = ST.resZoom === 'fit'
        ? 'max-width:100%;max-height:100%;object-fit:contain;'
        : ('width:' + Math.max(64, Math.round((selItem.width || 512) * (Number(ST.resZoom) / 100))) + 'px;height:auto;');
      rightBody =
        '<div class="xrdg-checker" style="padding:12px;max-width:100%;max-height:100%;overflow:auto">' +
          '<img id="xrdg-rt-img" src="' + esc(safeImgUrl(selItem.previewUrl)) + '" data-w="' + (selItem.width || 0) + '" data-h="' + (selItem.height || 0) + '" style="display:block;cursor:crosshair;filter:' + fCss + ';' + zStyle + '"/>' +
        '</div>';
    } else {
      rightBody = '<div class="xrdg-center-state"><div>' + (selItem ? ('资源「' + esc(selItem.label) + '」为 ' + esc(selItem.format) + '，无可视化像素预览') : '当前 Pass 没有可预览的纹理附件') + '</div></div>';
    }

    return (
      svgFilters +
      '<div class="xrdg-res-split">' +
        '<div class="xrdg-res-list-pane">' +
          '<div class="xrdg-res-toolbar">' +
            '<select id="xrdg-res-pass-select" class="xrdg-select" style="max-width:210px">' +
              encs.map((e) => '<option value="' + esc(e.id) + '"' + (pass && pass.id === e.id ? ' selected' : '') + '>#' + e.index + ' ' + esc(e.label) + '</option>').join('') +
            '</select>' +
            '<button class="xrdg-btn' + (ST.resScope === 'pass' ? ' active' : '') + '" style="height:26px" data-act="res-scope" data-val="pass">当前 Pass</button>' +
            '<button class="xrdg-btn' + (ST.resScope === 'all' ? ' active' : '') + '" style="height:26px" data-act="res-scope" data-val="all">全帧资源</button>' +
            '<input id="xrdg-res-search" class="xrdg-input" style="flex:1;min-width:120px" placeholder="搜索资源名 / 格式..." value="' + esc(ST.resSearch) + '"/>' +
          '</div>' +
          '<div style="flex:1;overflow-y:auto">' +
            '<table class="xrdg-table">' +
              '<thead><tr><th></th><th>资源名称</th><th>绑定/槽位</th><th>尺寸 / 格式</th><th>用法</th><th>大小</th></tr></thead>' +
              '<tbody>' +
                items.map((it) =>
                  '<tr class="clickable' + (selItem && selItem.key === it.key ? ' selected' : '') + '" data-act="select-res" data-key="' + esc(it.key) + '">' +
                    '<td style="width:32px">' + (it.previewUrl ? '<img src="' + esc(safeImgUrl(it.previewUrl)) + '" style="width:24px;height:24px;object-fit:cover;border-radius:3px;border:1px solid #333c4d;display:block"/>' : '<span style="color:#64748b">—</span>') + '</td>' +
                    '<td><b>' + esc(it.label) + '</b><div style="font-size:10px;color:#7c889e">' + esc(it.group) + '</div></td>' +
                    '<td>' + esc(it.binding) + '</td>' +
                    '<td>' + esc(it.dims) + '<div style="font-size:10px;color:#8f9bb2">' + esc(it.format) + '</div></td>' +
                    '<td>' + esc(it.usage) + '</td>' +
                    '<td>' + fmtBytes(it.bytes) + '</td>' +
                  '</tr>'
                ).join('') +
              '</tbody>' +
            '</table>' +
          '</div>' +
        '</div>' +

        '<div class="xrdg-res-preview-pane">' +
          '<div class="xrdg-res-toolbar">' +
            '<button class="xrdg-btn' + (ST.resViewMode === 'quad' ? ' active' : '') + '" style="height:26px" data-act="res-mode" data-val="quad">四宫格 (RT)</button>' +
            '<button class="xrdg-btn' + (ST.resViewMode === 'single' ? ' active' : '') + '" style="height:26px" data-act="res-mode" data-val="single">单图放大</button>' +
            '<span style="color:#374154">|</span>' +
            ['rgba', 'r', 'g', 'b', 'luma'].map((ch) =>
              '<button class="xrdg-btn' + (ST.resChannel === ch ? ' active' : '') + '" style="height:26px;padding:0 8px" data-act="res-channel" data-val="' + ch + '">' + ch.toUpperCase() + '</button>'
            ).join('') +
            (ST.resViewMode === 'single'
              ? '<select id="xrdg-res-zoom" class="xrdg-select" style="height:26px;margin-left:auto;max-width:90px">' +
                  [['fit', '适应'], ['50', '50%'], ['100', '100%'], ['200', '200%']].map(([v, l]) =>
                    '<option value="' + v + '"' + (ST.resZoom === v ? ' selected' : '') + '>' + l + '</option>'
                  ).join('') +
                '</select>'
              : '') +
          '</div>' +
          '<div class="xrdg-res-canvas">' + rightBody + '</div>' +
          '<div class="xrdg-canvas-bar" style="justify-content:space-between">' +
            '<span style="color:#cbd5e1">' + (selItem ? ('<b>' + esc(selItem.label) + '</b> · ' + esc(selItem.dims) + ' · ' + esc(selItem.format) + ' · ' + esc(selItem.storageMode)) : '') + '</span>' +
            '<span id="xrdg-hover-coord" style="font-family:ui-monospace,monospace;color:#93c5fd">' + (ST.hoverCoord ? ('X: ' + ST.hoverCoord.x + '  Y: ' + ST.hoverCoord.y) : '悬浮单图查看像素坐标') + '</span>' +
          '</div>' +
        '</div>' +
      '</div>'
    );
  }

  // ---------- Page 4: TBDR Insights ----------
  function renderInsightsPage() {
    if (!ST.rdg) return '<div class="xrdg-center-state">暂无洞察数据</div>';
    const rdg = ST.rdg;
    const s = rdg.summary || {};
    const ins = rdg.insights || [];

    return (
      '<div class="xrdg-page-scroll">' +
        '<div class="xrdg-kv-grid" style="grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:16px">' +
          '<div class="xrdg-stat-box"><div class="k">诊断条目</div><div class="v">' + ins.length + '</div></div>' +
          '<div class="xrdg-stat-box"><div class="k">可节省冗余带宽</div><div class="v" style="color:#fbbf24">' + fmtBytes(s.totalWastedBandwidthBytes || 0) + '</div></div>' +
          '<div class="xrdg-stat-box"><div class="k">Memoryless 可省显存</div><div class="v" style="color:#34d399">' + fmtBytes(s.totalMemorylessRamSavingsBytes || 0) + '</div></div>' +
          '<div class="xrdg-stat-box"><div class="k">全帧 TBDR 附件总流量</div><div class="v">' + fmtBytes(s.totalAnalyticalAttachmentBytes || 0) + '</div></div>' +
        '</div>' +

        (ins.length
          ? '<div class="xrdg-card">' +
              '<div class="xrdg-card-h"><span>Apple Silicon TBDR 诊断结果 (' + ins.length + ')</span></div>' +
              ins.map((it) => {
                const col = it.severity === 'high' ? '#f87171' : (it.severity === 'medium' ? '#fbbf24' : '#38bdf8');
                return '<div class="xrdg-list-card clickable" style="padding:10px 12px;margin-bottom:8px;border-left:3px solid ' + col + '" data-act="jump-enc" data-enc="' + esc(it.encoderId) + '">' +
                  '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px">' +
                    '<div style="font-weight:700;font-size:12.5px;color:' + col + '">' + esc(it.title) + '</div>' +
                    '<span class="xrdg-meta-pill">' + (it.savedBytes ? ('可省 ' + fmtBytes(it.savedBytes)) : esc(it.rule)) + '</span>' +
                  '</div>' +
                  '<div style="margin-top:4px;color:#e2e8f0">' + esc(it.detail) + '</div>' +
                  '<div style="margin-top:4px;color:#94a3b8;font-size:11px"><b>优化建议：</b>' + esc(it.recommendation) + ' · <span style="color:#60a5fa">点击跳转到 RDG Pass「' + esc(it.encoderLabel) + '」</span></div>' +
                '</div>';
              }).join('') +
            '</div>'
          : '<div class="xrdg-card" style="text-align:center;padding:30px">' +
              '<div style="font-size:14px;font-weight:700;color:#34d399;margin-bottom:6px">未检测到冗余 Load/Store 或可设 Memoryless 的瞬态附件</div>' +
              '<div style="color:#94a3b8">当前抓帧的 RenderPass Load/Store Action 配置良好；你仍可在「RDG 依赖图」和「帧总览」检查各 Pass 的真实 TBDR 附件流量分布。</div>' +
            '</div>') +
      '</div>'
    );
  }

  // ---------- Page 5: Real-Time Hardware GPU Counters (Bandwidth, Internal Memory, Instructions, Limiters) ----------
  function fmtLiveNum(v, digits, suffix) {
    if (v == null || Number.isNaN(Number(v))) return '--';
    const n = Number(v);
    if (Math.abs(n) >= 1e9) return (n / 1e9).toFixed(2) + 'G' + (suffix ? ' ' + suffix : '');
    if (Math.abs(n) >= 1e6) return (n / 1e6).toFixed(2) + 'M' + (suffix ? ' ' + suffix : '');
    if (Math.abs(n) >= 1e4 && digits === 0) return (n / 1e3).toFixed(1) + 'K' + (suffix ? ' ' + suffix : '');
    return n.toFixed(digits != null ? digits : 2) + (suffix ? ' ' + suffix : '');
  }

  function renderMultiSeriesChart(chartId, title, unitLabel, hist, seriesDefs, opts) {
    opts = opts || {};
    const W = 620, H = 196, padL = 46, padR = 14, padT = 12, padB = 24;
    const innerW = W - padL - padR;
    const innerH = H - padT - padB;
    const activeDefs = seriesDefs.filter((s) => !ST.liveHiddenSeries[chartId + ':' + s.key]);

    // Determine Y max
    let maxVal = opts.fixedMax || 0;
    if (!opts.fixedMax) {
      maxVal = opts.minMax || 1.0;
      hist.forEach((pt) => {
        activeDefs.forEach((sd) => {
          const v = pt[sd.key];
          if (typeof v === 'number' && Number.isFinite(v) && v > maxVal) maxVal = v;
        });
      });
      maxVal = maxVal * 1.12;
    }

    const latest = hist.length ? hist[hist.length - 1] : null;
    const hoverIdx = (ST.liveHoverIdx >= 0 && ST.liveHoverIdx < hist.length) ? ST.liveHoverIdx : -1;
    const refPt = hoverIdx >= 0 ? hist[hoverIdx] : latest;

    const legendHtml = seriesDefs.map((sd) => {
      const k = chartId + ':' + sd.key;
      const isOff = !!ST.liveHiddenSeries[k];
      const curV = refPt && typeof refPt[sd.key] === 'number' ? fmtLiveNum(refPt[sd.key], sd.digits != null ? sd.digits : 2, '') : '--';
      return (
        '<button type="button" class="xlive-leg-chip' + (isOff ? ' off' : '') + '" data-act="live-toggle-series" data-skey="' + esc(k) + '" title="点击显示/隐藏 ' + esc(sd.label) + '">' +
          '<span class="xlive-leg-swatch" style="background:' + sd.color + '"></span>' +
          '<span>' + esc(sd.label) + '</span>' +
          '<b style="color:' + sd.color + '">' + esc(curV) + '</b>' +
        '</button>'
      );
    }).join('');

    let svgHtml = '';
    if (hist.length >= 2) {
      let grid = '';
      for (let i = 0; i <= 4; i++) {
        const y = padT + (innerH * i / 4);
        const val = maxVal * (1 - i / 4);
        const lbl = val >= 100 ? val.toFixed(0) : (val >= 10 ? val.toFixed(1) : val.toFixed(2));
        grid += '<line x1="' + padL + '" y1="' + y.toFixed(1) + '" x2="' + (W - padR) + '" y2="' + y.toFixed(1) + '" stroke="#1e2533" stroke-width="1"/>';
        grid += '<text x="' + (padL - 6) + '" y="' + (y + 3.5).toFixed(1) + '" text-anchor="end" font-size="9.5" fill="#7c889e">' + lbl + '</text>';
      }

      // X-axis time ticks using actual sampled timestamps at each tick index
      for (let i = 0; i <= 4; i++) {
        const x = padL + (innerW * i / 4);
        const sIdx = Math.min(hist.length - 1, Math.round((hist.length - 1) * (i / 4)));
        const tVal = Number(hist[sIdx].elapsedSec || 0);
        grid += '<text x="' + x.toFixed(1) + '" y="' + (H - 6) + '" text-anchor="middle" font-size="9.5" fill="#64748b">' + tVal.toFixed(1) + 's</text>';
      }

      let lines = '';
      activeDefs.forEach((sd) => {
        const pts = [];
        hist.forEach((pt, idx) => {
          const raw = pt[sd.key];
          if (typeof raw !== 'number' || !Number.isFinite(raw)) return;
          const x = padL + (idx / Math.max(1, hist.length - 1)) * innerW;
          const y = padT + innerH - Math.max(0, Math.min(1, raw / maxVal)) * innerH;
          pts.push(x.toFixed(1) + ',' + y.toFixed(1));
        });
        if (pts.length >= 2) {
          if (sd.area) {
            const firstX = pts[0].split(',')[0];
            const lastX = pts[pts.length - 1].split(',')[0];
            const baseY = (padT + innerH).toFixed(1);
            lines += '<polygon fill="' + sd.color + '" fill-opacity="0.10" points="' + firstX + ',' + baseY + ' ' + pts.join(' ') + ' ' + lastX + ',' + baseY + '"/>';
          }
          lines += '<polyline fill="none" stroke="' + sd.color + '" stroke-width="' + (sd.width || 1.7) + '"' + (sd.dash ? ' stroke-dasharray="' + sd.dash + '"' : '') + ' points="' + pts.join(' ') + '"/>';
        }
      });

      // Synchronized crosshair
      let cross = '';
      if (hoverIdx >= 0) {
        const cx = padL + (hoverIdx / Math.max(1, hist.length - 1)) * innerW;
        cross += '<line x1="' + cx.toFixed(1) + '" y1="' + padT + '" x2="' + cx.toFixed(1) + '" y2="' + (padT + innerH) + '" stroke="#93c5fd" stroke-width="1" stroke-dasharray="3,2"/>';
        activeDefs.forEach((sd) => {
          const raw = hist[hoverIdx][sd.key];
          if (typeof raw !== 'number' || !Number.isFinite(raw)) return;
          const cy = padT + innerH - Math.max(0, Math.min(1, raw / maxVal)) * innerH;
          cross += '<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="3.2" fill="' + sd.color + '" stroke="#0e1117" stroke-width="1.2"/>';
        });
      }

      svgHtml =
        '<svg viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none">' +
          grid + lines + cross +
        '</svg>';
    } else {
      svgHtml =
        '<div style="height:100%;display:flex;align-items:center;justify-content:center;color:#7c889e;font-size:11.5px;padding:0 16px;text-align:center">' +
          (ST.liveRunning
            ? esc(ST.livePhase || (liveViewMode() === 'windows' ? '正在初始化本机 Windows GPU 采样（NVML + PDH）...' : '正在采集首批 USB 真机硬件 APS 计数器窗口...'))
            : (liveViewMode() === 'windows' ? '点击「开始实时采样」查看本机 GPU 利用率、显存、频率与功耗曲线' : '点击「开始实时采样」启动 USB 真机硬件 APS 连续曲线')) +
        '</div>';
    }

    return (
      '<div class="xlive-chart-card">' +
        '<div class="xlive-chart-head">' +
          '<div><span class="xlive-chart-title">' + esc(title) + '</span><span class="xlive-chart-unit">' + esc(unitLabel) + '</span></div>' +
          (hoverIdx >= 0 ? '<span style="font-size:10.5px;color:#93c5fd" class="xlive-mono">@ ' + Number(hist[hoverIdx].elapsedSec || 0).toFixed(2) + 's</span>' : '') +
        '</div>' +
        '<div class="xlive-legend">' + legendHtml + '</div>' +
        '<div class="xlive-svg-wrap" data-live-chart="' + esc(chartId) + '">' + svgHtml + '</div>' +
      '</div>'
    );
  }

  function renderLivePage() {
    const isWin = liveViewMode() === 'windows';
    const tgt = ST.liveTarget || {};
    const hist = ST.liveHistory || [];
    const latest = hist.length ? hist[hist.length - 1] : null;
    const hoverIdx = (ST.liveHoverIdx >= 0 && ST.liveHoverIdx < hist.length) ? ST.liveHoverIdx : -1;
    const cur = hoverIdx >= 0 ? hist[hoverIdx] : latest;
    const num = (v, digits, unit) => (v != null && Number.isFinite(Number(v))) ? fmtLiveNum(Number(v), digits, unit) : '--';

    const srcOpts = (ST.liveSources || []).map((s) =>
      '<option value="' + esc(s.id) + '"' + (ST.liveSelectedSource === s.id ? ' selected' : '') + '>' + esc(s.name) + '</option>'
    ).join('');
    const selSrc = (ST.liveSources || []).find((s) => s.id === ST.liveSelectedSource) || (ST.liveSources || [])[0] || null;

    const hasAf = hist.some((p) => typeof p.afReadGBps === 'number' || typeof p.afWriteGBps === 'number');
    const hasExplicitInst = hist.some((p) => typeof p.totalAluInst === 'number' && p.totalAluInst > 0);

    // 1. System / External Memory & LLC Bandwidth
    const sysSeries = [
      { key: 'totalGBps', label: 'GPU Total', color: '#38bdf8', width: 2.1, area: true },
      { key: 'readGBps', label: 'GPU Read', color: '#4ade80', width: 1.6 },
      { key: 'writeGBps', label: 'GPU Write', color: '#f59e0b', width: 1.6 },
      { key: 'llcGBps', label: 'LLC (L2/L3)', color: '#c084fc', width: 1.5, dash: '5,3' },
    ];
    if (hasAf) {
      sysSeries.push({ key: 'afReadGBps', label: 'AF Read', color: '#2dd4bf', width: 1.3 });
      sysSeries.push({ key: 'afWriteGBps', label: 'AF Write', color: '#fb7185', width: 1.3 });
    }

    // 2. Internal Memory / L1 / Tile (Imageblock) / Buffer Bandwidth
    const intSeries = [
      { key: 'l1ReadGBps', label: 'L1 Read', color: '#38bdf8', width: 1.9, area: true },
      { key: 'l1WriteGBps', label: 'L1 Write', color: '#818cf8', width: 1.7 },
      { key: 'tileReadGBps', label: 'Tile/ImgBlk R', color: '#4ade80', width: 1.7 },
      { key: 'tileWriteGBps', label: 'Tile/ImgBlk W', color: '#fbbf24', width: 1.6 },
      { key: 'bufferReadGBps', label: 'Buffer L1 R', color: '#f472b6', width: 1.5 },
      { key: 'tgReadGBps', label: 'Threadgroup R', color: '#2dd4bf', width: 1.3, dash: '4,2' },
    ];

    // 3. Instruction Throughput & ALU Sub-Pipelines
    const instSeries = [
      { key: 'instThroughputLim', label: 'Inst Limiter', color: '#f87171', width: 1.9, area: true, digits: 1 },
      { key: 'instThroughputUtil', label: 'Inst Throughput', color: '#38bdf8', width: 1.9, digits: 1 },
      { key: 'aluUtil', label: 'ALU Util', color: '#4ade80', width: 1.7, digits: 1 },
      { key: 'f32Util', label: 'F32', color: '#fbbf24', width: 1.5, digits: 1 },
      { key: 'f16Util', label: 'F16', color: '#c084fc', width: 1.5, digits: 1 },
      { key: 'intComplexUtil', label: 'Int&Complex', color: '#2dd4bf', width: 1.4, digits: 1 },
      { key: 'ctrlFlowUtil', label: 'Ctrl Flow', color: '#94a3b8', width: 1.3, dash: '3,2', digits: 1 },
    ];

    // 4. Occupancy, SIMD & Texture/Buffer/Launch Limiters
    const limSeries = [
      { key: 'topLimiter', label: 'Top Limiter', color: '#f87171', width: 1.9, digits: 1 },
      { key: 'totalOccupancy', label: 'Occupancy', color: '#38bdf8', width: 1.8, area: true, digits: 1 },
      { key: 'fsLaunchLim', label: 'Frag Launch Lim', color: '#f59e0b', width: 1.5, digits: 1 },
      { key: 'texWriteLim', label: 'Tex Write Lim', color: '#4ade80', width: 1.5, digits: 1 },
      { key: 'texCacheLim', label: 'Tex Cache Lim', color: '#c084fc', width: 1.5, digits: 1 },
      { key: 'bufferL1MissPct', label: 'Buf L1 Miss%', color: '#fb7185', width: 1.4, dash: '4,2', digits: 1 },
      { key: 'llcLim', label: 'LLC Limiter', color: '#2dd4bf', width: 1.4, dash: '3,2', digits: 1 },
    ];

    // Category counter table
    const cats = ST.liveCategories || {};
    const catKeys = Object.keys(cats);
    const activeCat = (ST.liveCatFilter === 'all' || cats[ST.liveCatFilter]) ? ST.liveCatFilter : 'all';
    const statsMap = ST.liveCounterStats || {};
    const q = (ST.liveSearch || '').trim().toLowerCase();

    const flatRows = [];
    catKeys.forEach((ck) => {
      if (activeCat !== 'all' && ck !== activeCat) return;
      (cats[ck] || []).forEach((it) => {
        if (q && !(it.name + ' ' + ck + ' ' + (it.unit || '')).toLowerCase().includes(q)) return;
        const st = statsMap[it.name] || {};
        flatRows.push({
          cat: ck,
          name: it.name,
          value: it.value,
          unit: it.unit || '',
          avg: st.avg != null ? st.avg : it.value,
          peak: st.peak != null ? st.peak : it.value,
        });
      });
    });

    const totalCounters = catKeys.reduce((acc, k) => acc + ((cats[k] || []).length), 0);

    const effPid = isWin ? Number((ST.liveRunning && tgt.pid) ? tgt.pid : (selSrc && selSrc.pid ? selSrc.pid : (tgt.pid || 0))) : 0;
    const effProcName = (selSrc && selSrc.pid === effPid && selSrc.processName) ? selSrc.processName : (tgt.processName || ('PID ' + effPid));

    const winKpiHtml =
      '<div class="xlive-kpi-grid">' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>GPU 核心利用率</span><span style="color:#38bdf8">%</span></div>' +
          '<div class="xlive-kpi-val" style="color:#38bdf8">' + num(cur && cur.winGpuUtil, 1, '%') + '</div>' +
          '<div class="xlive-kpi-sub">显存控制器 ' + num(cur && cur.winMemCtrlUtil, 1, '%') + '</div>' +
        '</div>' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>显存占用</span><span style="color:#60a5fa">MiB</span></div>' +
          '<div class="xlive-kpi-val" style="color:#60a5fa">' + num(cur && cur.winVramUsedMB, 0, ' MiB') + '</div>' +
          '<div class="xlive-kpi-sub">共 ' + num(cur && cur.winVramTotalMB, 0, ' MiB') + ' · ' + num(cur && cur.winVramUsedPct, 1, '%') + '</div>' +
        '</div>' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>3D / Copy 引擎利用率</span><span style="color:#4ade80">%</span></div>' +
          '<div class="xlive-kpi-val" style="color:#4ade80">' + num(cur && cur.win3DEngineUtil, 1, '%') + '</div>' +
          '<div class="xlive-kpi-sub">Copy ' + num(cur && cur.winCopyEngineUtil, 1, '%') + '</div>' +
        '</div>' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>Video Decode 利用率</span><span style="color:#c084fc">%</span></div>' +
          '<div class="xlive-kpi-val" style="color:#c084fc">' + num(cur && cur.winVideoDecUtil, 1, '%') + '</div>' +
          '<div class="xlive-kpi-sub">Video Encode ' + num(cur && cur.winVideoEncUtil, 1, '%') + '</div>' +
        '</div>' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>GPU 功耗</span><span style="color:#fbbf24">W</span></div>' +
          '<div class="xlive-kpi-val" style="color:#fbbf24">' + num(cur && cur.winPowerW, 1, ' W') + '</div>' +
          '<div class="xlive-kpi-sub">功耗上限 ' + num(cur && cur.winPowerLimitW, 0, ' W') + '</div>' +
        '</div>' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>GPU 温度 / 风扇</span><span style="color:#fb7185">°C</span></div>' +
          '<div class="xlive-kpi-val" style="color:#fb7185">' + num(cur && cur.winTempC, 1, ' °C') + '</div>' +
          '<div class="xlive-kpi-sub">风扇转速 ' + num(cur && cur.winFanPct, 0, '%') + '</div>' +
        '</div>' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>核心 / 显存频率</span><span style="color:#2dd4bf">MHz</span></div>' +
          '<div class="xlive-kpi-val" style="color:#2dd4bf">' + num(cur && cur.winCoreClockMHz, 0, ' MHz') + '</div>' +
          '<div class="xlive-kpi-sub">显存 ' + num(cur && cur.winMemClockMHz, 0, ' MHz') + '</div>' +
        '</div>' +
        (effPid
          ? '<div class="xlive-kpi">' +
              '<div class="xlive-kpi-label"><span>目标进程 GPU</span><span style="color:#a78bfa">%</span></div>' +
              '<div class="xlive-kpi-val" style="color:#a78bfa">' + num(cur && cur.winProcGpu3DUtil, 1, '%') + '</div>' +
              '<div class="xlive-kpi-sub">' + esc(effProcName) + ' · 显存 ' + num(cur && cur.winProcGpuMemMB, 0, ' MiB') + '</div>' +
            '</div>'
          : '<div class="xlive-kpi">' +
              '<div class="xlive-kpi-label"><span>专用 / 共享显存</span><span style="color:#a78bfa">MiB</span></div>' +
              '<div class="xlive-kpi-val" style="color:#a78bfa">' + num(cur && cur.winVramDedicatedMB, 0, ' MiB') + '</div>' +
              '<div class="xlive-kpi-sub">共享显存 ' + num(cur && cur.winVramSharedMB, 0, ' MiB') + '</div>' +
            '</div>') +
      '</div>';

    const winChartsHtml =
      '<div class="xlive-charts-grid">' +
        renderMultiSeriesChart('win_util', 'GPU 核心与引擎利用率', '% · NVML + Windows PDH', hist, [
          { key: 'winGpuUtil', label: 'GPU 核心', color: '#38bdf8', width: 2.1, area: true, digits: 1 },
          { key: 'win3DEngineUtil', label: '3D 引擎', color: '#4ade80', width: 1.7, digits: 1 },
          { key: 'winCopyEngineUtil', label: 'Copy', color: '#f59e0b', width: 1.5, digits: 1 },
          { key: 'winVideoDecUtil', label: 'Video Dec', color: '#c084fc', width: 1.4, digits: 1 },
          { key: 'winVideoEncUtil', label: 'Video Enc', color: '#fb7185', width: 1.4, dash: '4,2', digits: 1 },
        ], { fixedMax: 100 }) +
        renderMultiSeriesChart('win_vram', '显存占用', 'MiB · NVML + PDH', hist, [
          { key: 'winVramUsedMB', label: '已用显存', color: '#38bdf8', width: 2.1, area: true, digits: 0 },
          { key: 'winVramDedicatedMB', label: '专用显存', color: '#4ade80', width: 1.5, digits: 0 },
          { key: 'winVramSharedMB', label: '共享显存', color: '#f59e0b', width: 1.5, digits: 0 },
        ], { minMax: 1024 }) +
        renderMultiSeriesChart('win_clk', '核心 / 显存频率', 'MHz · NVML', hist, [
          { key: 'winCoreClockMHz', label: '核心频率', color: '#38bdf8', width: 2.0, area: true, digits: 0 },
          { key: 'winMemClockMHz', label: '显存频率', color: '#c084fc', width: 1.7, digits: 0 },
        ], {}) +
        (effPid
          ? renderMultiSeriesChart('win_proc', '目标进程 GPU 利用率', '% · PDH 进程引擎 · ' + effProcName, hist, [
              { key: 'winProcGpu3DUtil', label: '进程 3D', color: '#4ade80', width: 2.0, area: true, digits: 1 },
              { key: 'winProcAllGpuUtil', label: '进程全部引擎', color: '#38bdf8', width: 1.7, digits: 1 },
            ], { fixedMax: 100 })
          : renderMultiSeriesChart('win_pwr', 'GPU 功耗', 'W · NVML', hist, [
              { key: 'winPowerW', label: '功耗', color: '#f59e0b', width: 2.1, area: true, digits: 1 },
            ], { minMax: 50 })) +
      '</div>';

    const usbKpiHtml =
      '<div class="xlive-kpi-grid">' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>System Memory Bandwidth</span><span style="color:#38bdf8">GB/s</span></div>' +
          '<div class="xlive-kpi-val" style="color:#38bdf8">' + (cur ? fmtLiveNum(cur.totalGBps, 2, 'GB/s') : '--') + '</div>' +
          '<div class="xlive-kpi-sub">Read ' + (cur ? fmtLiveNum(cur.readGBps, 2, '') : '--') + ' · Write ' + (cur ? fmtLiveNum(cur.writeGBps, 2, 'GB/s') : '--') + '</div>' +
        '</div>' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>Last Level Cache (LLC)</span><span style="color:#c084fc">GB/s</span></div>' +
          '<div class="xlive-kpi-val" style="color:#c084fc">' + (cur && cur.llcGBps != null ? fmtLiveNum(cur.llcGBps, 2, 'GB/s') : '--') + '</div>' +
          '<div class="xlive-kpi-sub">Util ' + (cur ? fmtLiveNum(cur.llcUtil, 1, '%') : '--') + ' · Limiter ' + (cur ? fmtLiveNum(cur.llcLim, 1, '%') : '--') + '</div>' +
        '</div>' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>Internal Memory (L1)</span><span style="color:#60a5fa">GiB/s</span></div>' +
          '<div class="xlive-kpi-val" style="color:#60a5fa">' + (cur && cur.l1ReadGBps != null ? fmtLiveNum((cur.l1ReadGBps || 0) + (cur.l1WriteGBps || 0), 1, 'GiB/s') : '--') + '</div>' +
          '<div class="xlive-kpi-sub">L1 R ' + (cur ? fmtLiveNum(cur.l1ReadGBps, 1, '') : '--') + ' · W ' + (cur ? fmtLiveNum(cur.l1WriteGBps, 1, 'GiB/s') : '--') + '</div>' +
        '</div>' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>Tile (Imageblock) &amp; Buffer L1</span><span style="color:#4ade80">GiB/s</span></div>' +
          '<div class="xlive-kpi-val" style="color:#4ade80">' + (cur && cur.tileReadGBps != null ? fmtLiveNum((cur.tileReadGBps || 0) + (cur.tileWriteGBps || 0), 1, 'GiB/s') : '--') + '</div>' +
          '<div class="xlive-kpi-sub">Tile R/W ' + (cur ? fmtLiveNum(cur.tileReadGBps, 1, '') : '--') + '/' + (cur ? fmtLiveNum(cur.tileWriteGBps, 1, '') : '--') + ' · Buf ' + (cur ? fmtLiveNum(cur.bufferReadGBps, 1, '') : '--') + '</div>' +
        '</div>' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>Instruction Throughput</span><span style="color:#fbbf24">% Peak</span></div>' +
          '<div class="xlive-kpi-val" style="color:#fbbf24">' + (cur && cur.instThroughputUtil != null ? fmtLiveNum(cur.instThroughputUtil, 1, '%') : (hasExplicitInst && cur ? fmtLiveNum(cur.totalAluInst, 0, 'inst') : '--')) + '</div>' +
          '<div class="xlive-kpi-sub">Inst Limiter ' + (cur ? fmtLiveNum(cur.instThroughputLim, 1, '%') : '--') + ' · CtrlFlow ' + (cur ? fmtLiveNum(cur.ctrlFlowUtil, 1, '%') : '--') + '</div>' +
        '</div>' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>ALU &amp; Precision Pipelines</span><span style="color:#2dd4bf">% Peak</span></div>' +
          '<div class="xlive-kpi-val" style="color:#2dd4bf">' + (cur && cur.aluUtil != null ? fmtLiveNum(cur.aluUtil, 1, '%') : '--') + '</div>' +
          '<div class="xlive-kpi-sub">F32 ' + (cur ? fmtLiveNum(cur.f32Util, 1, '%') : '--') + ' · F16 ' + (cur ? fmtLiveNum(cur.f16Util, 1, '%') : '--') + ' · Int ' + (cur ? fmtLiveNum(cur.intComplexUtil, 1, '%') : '--') + '</div>' +
        '</div>' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>Occupancy &amp; SIMD Inflight</span><span style="color:#a78bfa">Per Core</span></div>' +
          '<div class="xlive-kpi-val" style="color:#a78bfa">' + (cur && cur.totalOccupancy != null ? fmtLiveNum(cur.totalOccupancy, 1, '%') : '--') + '</div>' +
          '<div class="xlive-kpi-sub">SIMD ' + (cur ? fmtLiveNum(cur.simdTotal, 1, '') : '--') + ' (FS ' + (cur ? fmtLiveNum(cur.simdFragment, 1, '') : '--') + ' / CS ' + (cur ? fmtLiveNum(cur.simdCompute, 1, '') : '--') + ')</div>' +
        '</div>' +
        '<div class="xlive-kpi">' +
          '<div class="xlive-kpi-label"><span>Top Limiter &amp; Cache Miss</span><span style="color:#f87171">' + esc((cur && cur.topLimiterName) || 'Bottleneck') + '</span></div>' +
          '<div class="xlive-kpi-val" style="color:#f87171">' + (cur && cur.topLimiter != null ? fmtLiveNum(cur.topLimiter, 1, '%') : (cur ? fmtLiveNum(cur.gpuUtilPct, 1, '%') : '--')) + '</div>' +
          '<div class="xlive-kpi-sub">TexW ' + (cur ? fmtLiveNum(cur.texWriteLim, 1, '%') : '--') + ' · BufMiss ' + (cur ? fmtLiveNum(cur.bufferL1MissPct, 1, '%') : '--') + (cur && cur.vramInUseMB != null ? (' · ' + cur.vramInUseMB + ' MB') : '') + '</div>' +
        '</div>' +
      '</div>';

    const usbChartsHtml =
      '<div class="xlive-charts-grid">' +
        renderMultiSeriesChart('sys_bw', '系统外部内存 & LLC 硬件带宽', 'GB/s · 悬浮同步读数', hist, sysSeries, { minMax: 1.0 }) +
        renderMultiSeriesChart('int_bw', '片内 Internal Memory / Tile / Buffer 带宽', 'GiB/s · L1 / Imageblock / Buffer', hist, intSeries, { minMax: 5.0 }) +
        renderMultiSeriesChart('inst_alu', '指令吞吐 & ALU 子管线 (F32 / F16 / Int / CtrlFlow)', '% Peak Performance', hist, instSeries, { fixedMax: 100 }) +
        renderMultiSeriesChart('occ_lim', 'Occupancy、Shader Launch & Texture/Cache 瓶颈', '% Peak / Miss Rate', hist, limSeries, { fixedMax: 100 }) +
      '</div>';

    return (
      '<div class="xrdg-page-scroll" id="xrdg-live-scroll">' +
        '<div class="xrdg-card" style="margin-bottom:12px">' +
          '<div class="xlive-toolbar">' +
            '<span style="font-weight:700;color:#eef2f9">采集目标</span>' +
            '<select id="xrdg-live-src" class="xrdg-select" style="max-width:460px;min-width:260px">' +
              (srcOpts || '<option value="">未检测到可用采集源</option>') +
            '</select>' +
            '<button class="xrdg-btn ' + (ST.liveRunning ? 'danger' : 'primary') + '" data-act="live-toggle">' +
              (ST.liveRunning ? '&#x25A0; 停止采样' : '&#x25B6; 开始实时采样') +
            '</button>' +
            (ST.liveRunning
              ? '<button class="xrdg-btn' + (ST.livePaused ? ' active' : '') + '" data-act="live-pause">' + (ST.livePaused ? '继续滚屏' : '暂停滚屏') + '</button>'
              : '') +
            '<button class="xrdg-btn" data-act="live-clear" title="清空当前波形历史">清空</button>' +
            '<button class="xrdg-btn" data-act="live-refresh-sources" title="重新探测本机 GPU / 进程与 USB 设备">&#x21BB; 刷新源</button>' +
            (hist.length > 0 ? '<button class="xrdg-btn" data-act="live-export-csv" title="导出完整硬件计数器 CSV">导出 CSV</button>' : '') +
            '<div style="margin-left:auto;display:flex;align-items:center;gap:6px">' +
              (ST.liveRunning
                ? '<span class="xlive-pill hw live-dot">' + (ST.livePaused ? 'PAUSED' : (isWin ? 'GPU LIVE' : 'HW APS LIVE')) + '</span>'
                : '<span class="xlive-pill">IDLE</span>') +
            '</div>' +
          '</div>' +
          (ST.liveError ? '<div style="margin-top:8px;color:#f87171;font-size:11.5px">&#x26A0; ' + esc(ST.liveError) + '</div>' : '') +
        '</div>' +

        (isWin ? winKpiHtml : usbKpiHtml) +
        (isWin ? winChartsHtml : usbChartsHtml) +

        '<div class="xrdg-card">' +
          '<div class="xrdg-card-h" style="flex-wrap:wrap;gap:8px">' +
            '<span>' + (isWin ? '本机 GPU 实时指标明细' : 'USB 真机实时硬件计数器明细') + ' (' + flatRows.length + ' / ' + totalCounters + ')</span>' +
            '<div class="xlive-cat-tabs">' +
              '<button class="xlive-cat-tab' + (activeCat === 'all' ? ' active' : '') + '" data-act="live-cat" data-cat="all">全部</button>' +
              catKeys.map((ck) =>
                '<button class="xlive-cat-tab' + (activeCat === ck ? ' active' : '') + '" data-act="live-cat" data-cat="' + esc(ck) + '">' + esc(ck) + ' (' + (cats[ck] || []).length + ')</button>'
              ).join('') +
            '</div>' +
            '<input id="xrdg-live-search" class="xrdg-input" style="max-width:240px;margin-left:auto" placeholder="' + (isWin ? '搜索指标 (显存 / 功耗 / 利用率)...' : '搜索计数器名 (Bandwidth / ALU / L1)...') + '" value="' + esc(ST.liveSearch) + '"/>' +
          '</div>' +
          (flatRows.length
            ? '<div style="max-height:360px;overflow-y:auto">' +
                '<table class="xrdg-table">' +
                  '<thead><tr><th>硬件计数器</th><th>分类</th><th style="text-align:right">当前值</th><th style="text-align:right">滑动均值</th><th style="text-align:right">峰值</th><th>占比 / 趋势</th></tr></thead>' +
                  '<tbody>' +
                    flatRows.map((r) => {
                      const pct = r.unit === '%'
                        ? Math.max(0, Math.min(100, Number(r.value || 0)))
                        : (r.peak > 0 ? Math.max(2, Math.min(100, (Number(r.value || 0) / Number(r.peak)) * 100)) : 0);
                      const col = r.unit === '%' && r.value >= 75 ? '#f87171' : (r.unit.indexOf('B/s') >= 0 ? '#38bdf8' : '#4ade80');
                      return '<tr>' +
                        '<td><b>' + esc(r.name) + '</b></td>' +
                        '<td style="color:#8f9bb2;font-size:11px">' + esc(r.cat) + '</td>' +
                        '<td style="text-align:right" class="xlive-mono"><b style="color:' + col + '">' + esc(fmtLiveNum(r.value, 2, r.unit)) + '</b></td>' +
                        '<td style="text-align:right;color:#cbd5e1" class="xlive-mono">' + esc(fmtLiveNum(r.avg, 2, '')) + '</td>' +
                        '<td style="text-align:right;color:#94a3b8" class="xlive-mono">' + esc(fmtLiveNum(r.peak, 2, '')) + '</td>' +
                        '<td><span class="xlive-bar-bg"><span class="xlive-bar-fill" style="width:' + pct.toFixed(1) + '%;background:' + col + '"></span></span></td>' +
                      '</tr>';
                    }).join('') +
                  '</tbody>' +
                '</table>' +
              '</div>'
            : '<div style="padding:20px;text-align:center;color:#7c889e">' +
                (ST.liveRunning ? '等待首批硬件计数器返回后自动填充明细表...' : '尚未开始采样，或当前过滤条件无匹配项') +
              '</div>') +
        '</div>' +
      '</div>'
    );
  }

  function renderInfoModal() {
    if (!ST.infoModal) return '';
    return (
      '<div class="xrdg-modal-mask" data-act="close-info-modal">' +
        '<div class="xrdg-modal-card" onclick="event.stopPropagation()">' +
          '<div class="xrdg-modal-head">' +
            '<span>' + esc(ST.infoModal.title || '') + '</span>' +
            '<button type="button" class="xrdg-btn" data-act="close-info-modal">关闭 &times;</button>' +
          '</div>' +
          '<div class="xrdg-modal-body">' + (ST.infoModal.html || '') + '</div>' +
        '</div>' +
      '</div>'
    );
  }

  // ---------- Native Menu Bar Dropdowns (Standalone Window) ----------
  function closeMenuDropdown() {
    ST.activeMenu = '';
    document.querySelectorAll('.xrdg-menu-pop').forEach((el) => el.remove());
    document.querySelectorAll('.xrdg-mb-item.active').forEach((el) => el.classList.remove('active'));
  }

  async function refreshOpenRdgWindows() {
    try {
      const r = await fetch('/api/gpu/rdg/windows');
      const j = await r.json();
      if (j && j.ok && Array.isArray(j.windows)) openRdgWindowsCache = j.windows;
    } catch (_) {}
    return openRdgWindowsCache;
  }

  function arrangeWindow(mode) {
    fetch('/api/gpu/rdg/window/arrange', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode, winId: WIN_ID }),
    }).catch(() => {});
  }

  function buildStandaloneMenu(key) {
    switch (key) {
      case 'app':
        return [
          {
            label: '关于 Metal RDG & 实时带宽调试器',
            action: () => {
              ST.infoModal = {
                title: '关于 XCodeCross Metal RDG 调试器',
                html:
                  '<p style="margin-top:0">Windows 原生离线 Metal 帧分析与实时带宽监控工具，支持多窗口并行对比不同 <code>.gputrace</code> 或同一帧的不同分析视图。</p>' +
                  '<ul style="padding-left:18px;margin:8px 0 0;color:#9fb0c9">' +
                    '<li>支持自由拖拽标题栏移动窗口、双击最大化、8 向拖拽边缘缩放窗口大小</li>' +
                    '<li>支持同时开启多个独立 RDG / 实时带宽窗口，不遮挡 XCodeCross 主 IDE</li>' +
                    '<li>离线 MTSP 二进制解析 + RT 纹理通道预览 + TBDR 带宽诊断</li>' +
                  '</ul>',
              };
              render();
            },
          },
          { sep: true },
          { label: '新建 RDG 窗口', shortcut: 'Ctrl+N', action: () => openWindow({ path: ST.tracePath, view: 'rdg' }) },
          { label: '新建实时带宽监控窗口', action: () => openWindow({ path: ST.tracePath, view: 'live' }) },
          { sep: true },
          { label: '重新加载当前窗口', shortcut: 'Ctrl+R', action: () => { if (!ipcSend('reload')) location.reload(); } },
          { label: '关闭当前窗口', shortcut: 'Ctrl+W', danger: true, action: () => { stopLivePoll(); if (!ipcSend('close')) window.close(); } },
        ];

      case 'file': {
        const items = [
          { label: '新建 RDG 窗口', shortcut: 'Ctrl+N', action: () => openWindow({ path: ST.tracePath, view: ST.page }) },
          { label: '重新解析当前 .gputrace', action: () => { if (ST.tracePath) loadTrace(ST.tracePath, false); else loadTracesAndOpenLatest(); } },
          {
            label: '在 Windows 资源管理器中显示',
            disabled: !ST.tracePath,
            action: () => {
              fetch('/api/gpu/capture/reveal-local', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ path: ST.tracePath }),
              }).catch(() => {});
            },
          },
          {
            label: '导出完整 xc_rdg_v1.json',
            disabled: !ST.rdg,
            action: () => {
              const btn = document.querySelector('[data-act="export-json"]');
              if (btn) btn.click();
            },
          },
          { sep: true },
          { header: '当前窗口切换 .gputrace' },
        ];
        const list = (ST.traces || []).slice(0, 8);
        if (!list.length) {
          items.push({ label: '暂无本地 .gputrace', disabled: true });
        } else {
          list.forEach((t) => {
            items.push({
              label: t.name || t.path,
              checked: t.path === ST.tracePath,
              action: () => loadTrace(t.path, false),
            });
          });
          items.push({ sep: true });
          items.push({ header: '在新独立窗口中对比打开' });
          list.slice(0, 5).forEach((t) => {
            items.push({
              label: '新窗口：' + (t.name || t.path),
              action: () => openWindow({ path: t.path, view: ST.page }),
            });
          });
        }
        return items;
      }

      case 'view':
        return [
          { label: 'RDG 依赖图', shortcut: 'Ctrl+1', checked: ST.page === 'rdg', action: () => setView('rdg') },
          { label: '帧总览', shortcut: 'Ctrl+2', checked: ST.page === 'summary', action: () => setView('summary') },
          { label: '绑定资源 & RT 预览', shortcut: 'Ctrl+3', checked: ST.page === 'resources', action: () => setView('resources') },
          { label: 'TBDR 洞察', shortcut: 'Ctrl+4', checked: ST.page === 'insights', action: () => setView('insights') },
          { label: '实时带宽监控', shortcut: 'Ctrl+5', checked: ST.page === 'live', action: () => setView('live') },
          { sep: true },
          { label: '显示右侧属性检查器', checked: ST.inspectorOpen, action: () => { ST.inspectorOpen = !ST.inspectorOpen; render(); } },
          { sep: true },
          { label: '画布放大', shortcut: 'Ctrl+=', disabled: ST.page !== 'rdg', action: () => { ST.zoom = Math.min(2.5, ST.zoom * 1.2); applyStageTransform(); } },
          { label: '画布缩小', shortcut: 'Ctrl+-', disabled: ST.page !== 'rdg', action: () => { ST.zoom = Math.max(0.15, ST.zoom / 1.2); applyStageTransform(); } },
          { label: '缩放 100%', shortcut: 'Ctrl+0', disabled: ST.page !== 'rdg', action: () => { ST.zoom = 1.0; applyStageTransform(); } },
          { label: '适应窗口', shortcut: 'Ctrl+F', disabled: ST.page !== 'rdg', action: () => fitToViewport() },
        ];

      case 'graph':
        return [
          { label: '排版方向：左 → 右 (LR)', checked: ST.layoutDir === 'LR', action: () => { ST.layoutDir = 'LR'; ST.needAutoFit = true; render(); } },
          { label: '排版方向：上 → 下 (TB)', checked: ST.layoutDir === 'TB', action: () => { ST.layoutDir = 'TB'; ST.needAutoFit = true; render(); } },
          { sep: true },
          { label: '节点显示 RT 缩略图', checked: ST.showThumbs, action: () => { ST.showThumbs = !ST.showThumbs; ST.needAutoFit = true; render(); } },
          { label: '显示依赖边标签', checked: ST.showEdgeLabels, action: () => { ST.showEdgeLabels = !ST.showEdgeLabels; render(); } },
          { label: '仅高亮有 TBDR 警告的 Pass', checked: ST.warnOnly, action: () => { ST.warnOnly = !ST.warnOnly; render(); } },
          { sep: true },
          { header: '依赖边过滤' },
          { label: '全部依赖边', checked: ST.edgeFilter === 'all', action: () => { ST.edgeFilter = 'all'; render(); } },
          { label: '仅 RAW 写后读', checked: ST.edgeFilter === 'RAW', action: () => { ST.edgeFilter = 'RAW'; render(); } },
          { label: '仅 WAR / WAW 复用冒险', checked: ST.edgeFilter === 'HAZARD', action: () => { ST.edgeFilter = 'HAZARD'; render(); } },
          { label: '仅 Fence / Event / Alias 同步', checked: ST.edgeFilter === 'SYNC', action: () => { ST.edgeFilter = 'SYNC'; render(); } },
          { sep: true },
          { label: '清除当前节点/边选中', action: () => { ST.selectedEncId = null; ST.selectedEdgeId = null; render(); } },
        ];

      case 'tools':
        return [
          {
            label: ST.liveRunning ? '停止实时带宽采样' : '开始实时带宽采样',
            action: () => {
              if (ST.page !== 'live') setView('live');
              setTimeout(() => toggleLive(), 80);
            },
          },
          { label: '在新窗口打开实时带宽监控', action: () => openWindow({ path: ST.tracePath, view: 'live' }) },
          { label: '在新窗口打开绑定资源 & RT 预览', action: () => openWindow({ path: ST.tracePath, view: 'resources' }) },
          { sep: true },
          {
            label: '切换到 XCodeCross 主 IDE 窗口',
            action: () => {
              fetch('/api/gpu/rdg/window/focus-ide', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: '{}',
              }).catch(() => {});
            },
          },
        ];

      case 'window': {
        const items = [
          { label: '最小化', action: () => ipcSend('minimize') },
          { label: winMaximized ? '还原窗口大小' : '最大化窗口', action: () => ipcSend('maximize') },
          { label: '切换全屏', shortcut: 'F11', action: () => { if (!ipcSend('fullscreen')) ipcSend('maximize'); } },
          {
            label: '始终置顶 (Always on Top)',
            checked: winAlwaysOnTop,
            action: () => {
              winAlwaysOnTop = !winAlwaysOnTop;
              ipcSend('always_on_top:' + (winAlwaysOnTop ? '1' : '0'));
              render();
            },
          },
          { sep: true },
          { header: '窗口尺寸与排布' },
          { label: '紧凑尺寸 (1040 × 680)', action: () => ipcSend('size:1040x680') },
          { label: '标准尺寸 (1280 × 820)', action: () => ipcSend('size:1280x820') },
          { label: '大屏尺寸 (1480 × 920)', action: () => ipcSend('size:1480x920') },
          { label: '贴靠屏幕左半侧', action: () => arrangeWindow('left') },
          { label: '贴靠屏幕右半侧', action: () => arrangeWindow('right') },
          { label: '屏幕居中', action: () => arrangeWindow('center') },
          { label: '并排平铺全部 RDG 窗口', action: () => arrangeWindow('tile') },
          { label: '层叠排布全部 RDG 窗口', action: () => arrangeWindow('cascade') },
          { sep: true },
          { label: '新建独立 RDG 窗口', shortcut: 'Ctrl+N', action: () => openWindow({ path: ST.tracePath, view: ST.page }) },
          { sep: true },
          { header: '已打开的 RDG 窗口 (' + openRdgWindowsCache.length + ')' },
        ];
        if (!openRdgWindowsCache.length) {
          items.push({ label: '仅当前窗口', disabled: true });
        } else {
          openRdgWindowsCache.forEach((w) => {
            items.push({
              label: w.title || ('RDG #' + w.winSeq),
              checked: w.winId === WIN_ID,
              action: () => {
                fetch('/api/gpu/rdg/window/focus', {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({ winId: w.winId }),
                }).catch(() => {});
              },
            });
          });
        }
        items.push({ sep: true });
        items.push({ label: '关闭当前窗口', shortcut: 'Ctrl+W', danger: true, action: () => { stopLivePoll(); if (!ipcSend('close')) window.close(); } });
        return items;
      }

      case 'help':
        return [
          {
            label: '快捷键与窗口操作参考',
            action: () => {
              ST.infoModal = {
                title: '快捷键与窗口操作',
                html:
                  '<table>' +
                    '<tr><td>移动窗口</td><td>按住顶部菜单栏空白区拖动</td></tr>' +
                    '<tr><td>缩放窗口大小</td><td>拖拽窗口四边或四角边缘</td></tr>' +
                    '<tr><td>最大化 / 还原</td><td>双击顶部标题栏或点右上角绿点</td></tr>' +
                    '<tr><td>新建独立 RDG 窗口</td><td><code>Ctrl + N</code></td></tr>' +
                    '<tr><td>关闭当前 RDG 窗口</td><td><code>Ctrl + W</code></td></tr>' +
                    '<tr><td>切换视图标签</td><td><code>Ctrl + 1</code> ~ <code>Ctrl + 5</code></td></tr>' +
                    '<tr><td>适应画布 / 缩放 100%</td><td><code>Ctrl + F</code> / <code>Ctrl + 0</code></td></tr>' +
                    '<tr><td>全屏切换</td><td><code>F11</code></td></tr>' +
                  '</table>',
              };
              render();
            },
          },
          { sep: true },
          { label: '打开开发者工具 (DevTools)', action: () => ipcSend('devtools') },
        ];

      default:
        return [];
    }
  }

  async function openMenuDropdown(key, anchorEl) {
    closeMenuDropdown();
    ST.activeMenu = key;
    if (anchorEl) anchorEl.classList.add('active');
    if (key === 'window') {
      await refreshOpenRdgWindows();
      if (ST.activeMenu !== key) return;
    }
    const items = buildStandaloneMenu(key);
    const pop = document.createElement('div');
    pop.className = 'xrdg-menu-pop';
    pop.addEventListener('click', (ev) => ev.stopPropagation());
    items.forEach((it) => {
      if (!it) return;
      if (it.sep) {
        const sep = document.createElement('div');
        sep.className = 'xrdg-menu-sep';
        pop.appendChild(sep);
        return;
      }
      if (it.header) {
        const hdr = document.createElement('div');
        hdr.className = 'xrdg-menu-hdr';
        hdr.textContent = it.header;
        pop.appendChild(hdr);
        return;
      }
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'xrdg-menu-item' + (it.disabled ? ' disabled' : '') + (it.danger ? ' danger' : '');
      btn.innerHTML =
        '<span class="xrdg-menu-chk">' + (it.checked ? '✓' : '') + '</span>' +
        '<span class="xrdg-menu-lbl">' + esc(it.label) + '</span>' +
        (it.shortcut ? '<span class="xrdg-menu-sc">' + esc(it.shortcut) + '</span>' : '');
      btn.addEventListener('click', (ev) => {
        ev.stopPropagation();
        if (it.disabled) return;
        closeMenuDropdown();
        if (it.action) it.action();
      });
      pop.appendChild(btn);
    });
    document.body.appendChild(pop);
    const rect = anchorEl ? anchorEl.getBoundingClientRect() : { left: 10, bottom: 32 };
    const pr = pop.getBoundingClientRect();
    let left = rect.left;
    if (left + pr.width > window.innerWidth - 8) left = Math.max(8, window.innerWidth - pr.width - 8);
    pop.style.left = left + 'px';
    pop.style.top = (rect.bottom + 3) + 'px';
  }

  function renderLightbox() {
    if (!ST.lightbox) return '';
    return (
      '<div class="xrdg-lightbox" data-act="close-lightbox">' +
        '<div class="xrdg-lightbox-box" onclick="event.stopPropagation()">' +
          '<div style="padding:10px 14px;border-bottom:1px solid #2b3342;display:flex;justify-content:space-between;align-items:center;gap:14px">' +
            '<div><b>' + esc(ST.lightbox.title) + '</b><div style="font-size:11px;color:#8f9bb2">' + esc(ST.lightbox.meta || '') + '</div></div>' +
            '<button class="xrdg-btn" data-act="close-lightbox">关闭 &times;</button>' +
          '</div>' +
          '<div class="xrdg-checker" style="padding:16px;overflow:auto;max-height:78vh">' +
            '<img src="' + esc(ST.lightbox.url) + '" style="max-width:82vw;max-height:72vh;object-fit:contain;display:block"/>' +
          '</div>' +
        '</div>' +
      '</div>'
    );
  }

  // ---------- Viewport Transform & Auto-Fit ----------
  function applyStageTransform() {
    const stage = document.getElementById('xrdg-stage');
    if (stage) {
      stage.style.transform = `translate(${ST.panX.toFixed(1)}px, ${ST.panY.toFixed(1)}px) scale(${ST.zoom.toFixed(3)})`;
    }
    const zv = document.getElementById('xrdg-zoom-val');
    if (zv) zv.textContent = Math.round(ST.zoom * 100) + '%';
  }

  function fitToViewport() {
    const vp = document.getElementById('xrdg-viewport');
    const layout = ST.lastLayout;
    if (!vp || !layout) return;
    const rect = vp.getBoundingClientRect();
    if (rect.width < 40 || rect.height < 40) return;
    const scaleX = (rect.width - 48) / Math.max(1, layout.width);
    const scaleY = (rect.height - 60) / Math.max(1, layout.height);
    ST.zoom = Math.max(0.2, Math.min(1.05, Math.min(scaleX, scaleY)));
    ST.panX = Math.max(18, (rect.width - layout.width * ST.zoom) / 2);
    ST.panY = Math.max(36, (rect.height - layout.height * ST.zoom) / 2);
    applyStageTransform();
  }

  function centerOnNode(nodeId) {
    const vp = document.getElementById('xrdg-viewport');
    const layout = ST.lastLayout;
    if (!vp || !layout || !layout.positions[nodeId]) return;
    const rect = vp.getBoundingClientRect();
    const p = layout.positions[nodeId];
    ST.panX = rect.width / 2 - (p.x + p.w / 2) * ST.zoom;
    ST.panY = rect.height / 2 - (p.y + p.h / 2) * ST.zoom;
    applyStageTransform();
  }

  // ---------- Main Render ----------
  function ensureOverlay() {
    let ov = document.getElementById('xc-rdg-overlay');
    if (!ov) {
      ov = document.createElement('div');
      ov.id = 'xc-rdg-overlay';
      document.body.appendChild(ov);
    }
    let tip = document.getElementById('xrdg-tooltip');
    if (!tip) {
      tip = document.createElement('div');
      tip.id = 'xrdg-tooltip';
      tip.className = 'xrdg-tooltip';
      document.body.appendChild(tip);
    }
    if (!ov.dataset.boundV2) {
      ov.dataset.boundV2 = '1';
      ov.addEventListener('click', onRootClick);
      ov.addEventListener('dblclick', onRootDblClick);
      ov.addEventListener('input', onRootInput);
      ov.addEventListener('change', onRootChange);
      ov.addEventListener('mousedown', onMouseDown);
      ov.addEventListener('wheel', onWheel, { passive: false });
      ov.addEventListener('mousemove', onMouseMove);
      window.addEventListener('mouseup', onMouseUp);
      window.addEventListener('keydown', onKeyDown);
      if (IS_STANDALONE) {
        document.addEventListener('mousedown', (ev) => {
          if (ST.activeMenu && !ev.target.closest('.xrdg-menu-pop') && !ev.target.closest('.xrdg-mb-item')) {
            closeMenuDropdown();
          }
        }, true);
        window.addEventListener('blur', () => {
          winDragPending = null;
          closeMenuDropdown();
        });
      }
    }
    return ov;
  }

  function render() {
    const ov = ensureOverlay();
    if (!ST.open) {
      ov.className = '';
      ov.innerHTML = '';
      closeMenuDropdown();
      const tip = document.getElementById('xrdg-tooltip');
      if (tip) tip.style.display = 'none';
      return;
    }
    ov.className = IS_STANDALONE ? 'open standalone' : 'open';
    let bodyHtml = '';
    if (ST.page === 'rdg') bodyHtml = renderRdgPage();
    else if (ST.page === 'summary') bodyHtml = renderSummaryPage();
    else if (ST.page === 'resources') bodyHtml = renderResourcesPage();
    else if (ST.page === 'insights') bodyHtml = renderInsightsPage();
    else if (ST.page === 'live') bodyHtml = renderLivePage();

    ov.innerHTML =
      renderMenuBar() +
      renderTopbar() +
      renderMetaStrip() +
      '<div class="xrdg-body">' + bodyHtml + '</div>' +
      renderLightbox() +
      renderInfoModal();

    if (IS_STANDALONE) {
      ov.querySelectorAll('.xrdg-mb-item').forEach((btn) => {
        btn.addEventListener('click', (ev) => {
          ev.stopPropagation();
          const key = btn.getAttribute('data-menu') || '';
          if (ST.activeMenu === key) closeMenuDropdown();
          else openMenuDropdown(key, btn);
        });
        btn.addEventListener('mouseenter', () => {
          const key = btn.getAttribute('data-menu') || '';
          if (ST.activeMenu && ST.activeMenu !== key) {
            openMenuDropdown(key, btn);
          }
        });
      });
    }

    if (ST.page === 'rdg' && ST.needAutoFit && ST.lastLayout) {
      ST.needAutoFit = false;
      requestAnimationFrame(() => fitToViewport());
    }
  }

  // ---------- Pointer / Pan / Zoom / Hover ----------
  let dragState = null;
  let winDragPending = null;

  function onMouseDown(ev) {
    if (ev.button !== 0) return;
    if (IS_STANDALONE) {
      const dragRegion = ev.target && ev.target.closest ? ev.target.closest('[data-drag-region]') : null;
      if (dragRegion && ev.detail === 1 && !ev.target.closest('button, select, input, a, option, .xrdg-mb-nav, .xrdg-win-pill, .xrdg-tabs')) {
        winDragPending = { x: ev.screenX, y: ev.screenY };
        return;
      }
    }
    const vp = ev.target && ev.target.closest ? ev.target.closest('#xrdg-viewport') : null;
    if (!vp) return;
    if (ev.target.closest('.xrdg-node, .xrdg-edge-group, button, select, input')) return;
    dragState = { startX: ev.clientX, startY: ev.clientY, origX: ST.panX, origY: ST.panY, moved: false };
    vp.classList.add('panning');
  }

  function onMouseMove(ev) {
    if (winDragPending) {
      if (Math.abs(ev.screenX - winDragPending.x) >= 4 || Math.abs(ev.screenY - winDragPending.y) >= 4) {
        winDragPending = null;
        ipcSend('drag_window');
      }
      return;
    }
    // 1. Canvas pan
    if (dragState) {
      const dx = ev.clientX - dragState.startX;
      const dy = ev.clientY - dragState.startY;
      if (Math.abs(dx) > 3 || Math.abs(dy) > 3) dragState.moved = true;
      ST.panX = dragState.origX + dx;
      ST.panY = dragState.origY + dy;
      applyStageTransform();
      return;
    }

    // 2. RT single image pixel coordinate hover
    const rtImg = ev.target && ev.target.id === 'xrdg-rt-img' ? ev.target : null;
    if (rtImg) {
      const rect = rtImg.getBoundingClientRect();
      const tw = Number(rtImg.getAttribute('data-w')) || rtImg.naturalWidth || 1;
      const th = Number(rtImg.getAttribute('data-h')) || rtImg.naturalHeight || 1;
      const rx = Math.max(0, Math.min(tw - 1, Math.floor(((ev.clientX - rect.left) / Math.max(1, rect.width)) * tw)));
      const ry = Math.max(0, Math.min(th - 1, Math.floor(((ev.clientY - rect.top) / Math.max(1, rect.height)) * th)));
      ST.hoverCoord = { x: rx, y: ry };
      const el = document.getElementById('xrdg-hover-coord');
      if (el) el.textContent = `X: ${rx}  Y: ${ry}  (${tw}×${th})`;
    }

    // 2b. Live GPU Counters synchronized crosshair hover
    if (ST.page === 'live' && ST.liveHistory && ST.liveHistory.length >= 2) {
      const chartBox = ev.target && ev.target.closest ? ev.target.closest('[data-live-chart]') : null;
      if (chartBox) {
        const rect = chartBox.getBoundingClientRect();
        // Match SVG viewBox padding (padL=46, padR=14 on W=620)
        const leftFrac = 46 / 620;
        const rightFrac = 14 / 620;
        const rel = ((ev.clientX - rect.left) / Math.max(1, rect.width) - leftFrac) / Math.max(0.1, 1 - leftFrac - rightFrac);
        const clamped = Math.max(0, Math.min(1, rel));
        const idx = Math.round(clamped * (ST.liveHistory.length - 1));
        if (idx !== ST.liveHoverIdx) {
          ST.liveHoverIdx = idx;
          renderLivePreservingScroll();
        }
        return;
      } else if (ST.liveHoverIdx !== -1) {
        ST.liveHoverIdx = -1;
        renderLivePreservingScroll();
      }
    }

    // 3. Edge hover tooltip
    const tip = document.getElementById('xrdg-tooltip');
    if (!tip) return;
    const eg = ev.target && ev.target.closest ? ev.target.closest('[data-tip-edge]') : null;
    if (eg && ST.rdg) {
      const eid = eg.getAttribute('data-tip-edge');
      const ed = (ST.rdg.edges || []).find((x) => x.id === eid);
      if (ed) {
        const encById = {};
        (ST.rdg.encoders || []).forEach((e) => { encById[e.id] = e; });
        const f = encById[ed.from];
        const t = encById[ed.to];
        tip.innerHTML =
          '<div><span class="xrdg-dep-badge ' + esc(ed.depKind) + '">' + esc(ed.depKind) + '</span><b>' + esc(ed.resourceLabel) + '</b></div>' +
          '<div style="color:#94a3b8;margin-top:3px">#' + (f ? f.index : '?') + ' ' + esc(f ? f.label : ed.from) + ' → #' + (t ? t.index : '?') + ' ' + esc(t ? t.label : ed.to) + '</div>' +
          (ed.dimensions ? '<div style="color:#cbd5e1;margin-top:2px">' + esc(ed.dimensions) + ' · ' + esc(ed.pixelFormat) + (ed.bytes ? (' · ' + fmtBytes(ed.bytes)) : '') + '</div>' : '');
        tip.style.display = 'block';
        tip.style.left = Math.min(window.innerWidth - 330, ev.clientX + 14) + 'px';
        tip.style.top = Math.min(window.innerHeight - 90, ev.clientY + 14) + 'px';
        return;
      }
    }
    tip.style.display = 'none';
  }

  function onMouseUp() {
    winDragPending = null;
    if (!dragState) return;
    const vp = document.getElementById('xrdg-viewport');
    if (vp) vp.classList.remove('panning');
    dragState = null;
  }

  function onWheel(ev) {
    const vp = ev.target && ev.target.closest ? ev.target.closest('#xrdg-viewport') : null;
    if (!vp) return;
    ev.preventDefault();
    const rect = vp.getBoundingClientRect();
    const mx = ev.clientX - rect.left;
    const my = ev.clientY - rect.top;
    const factor = ev.deltaY < 0 ? 1.12 : (1 / 1.12);
    const oldZoom = ST.zoom;
    const newZoom = Math.max(0.15, Math.min(2.5, oldZoom * factor));
    ST.panX = mx - (mx - ST.panX) * (newZoom / oldZoom);
    ST.panY = my - (my - ST.panY) * (newZoom / oldZoom);
    ST.zoom = newZoom;
    applyStageTransform();
  }

  function onKeyDown(ev) {
    if (!ST.open) return;
    if (IS_STANDALONE && ev.key === 'F11') {
      ev.preventDefault();
      if (!ipcSend('fullscreen')) ipcSend('maximize');
      return;
    }
    if (IS_STANDALONE && ev.ctrlKey && !ev.altKey && !ev.shiftKey) {
      const k = (ev.key || '').toLowerCase();
      if (k === 'n') {
        ev.preventDefault();
        openWindow({ path: ST.tracePath, view: ST.page });
        return;
      }
      if (k === 'w') {
        ev.preventDefault();
        stopLivePoll();
        if (!ipcSend('close')) window.close();
        return;
      }
      if (k === 'r') {
        ev.preventDefault();
        if (!ipcSend('reload')) location.reload();
        return;
      }
      if (k === '1') { ev.preventDefault(); setView('rdg'); return; }
      if (k === '2') { ev.preventDefault(); setView('summary'); return; }
      if (k === '3') { ev.preventDefault(); setView('resources'); return; }
      if (k === '4') { ev.preventDefault(); setView('insights'); return; }
      if (k === '5') { ev.preventDefault(); setView('live'); return; }
      if (k === '0' && ST.page === 'rdg') { ev.preventDefault(); ST.zoom = 1.0; applyStageTransform(); return; }
      if (k === 'f' && ST.page === 'rdg') { ev.preventDefault(); fitToViewport(); return; }
      if ((k === '=' || k === '+') && ST.page === 'rdg') { ev.preventDefault(); ST.zoom = Math.min(2.5, ST.zoom * 1.2); applyStageTransform(); return; }
      if (k === '-' && ST.page === 'rdg') { ev.preventDefault(); ST.zoom = Math.max(0.15, ST.zoom / 1.2); applyStageTransform(); return; }
    }
    if (ev.key === 'Escape') {
      if (ST.activeMenu) {
        closeMenuDropdown();
      } else if (ST.infoModal) {
        ST.infoModal = null;
        render();
      } else if (ST.lightbox) {
        ST.lightbox = null;
        render();
      } else if (IS_STANDALONE) {
        if (ST.selectedEncId || ST.selectedEdgeId) {
          ST.selectedEncId = null;
          ST.selectedEdgeId = null;
          render();
        }
      } else {
        close();
      }
    }
  }

  // ---------- Events ----------
  function onRootDblClick(ev) {
    if (IS_STANDALONE) {
      const dragRegion = ev.target && ev.target.closest ? ev.target.closest('[data-drag-region]') : null;
      if (dragRegion && !ev.target.closest('button, select, input, a, option, .xrdg-mb-nav, .xrdg-win-pill, .xrdg-tabs')) {
        ev.preventDefault();
        ev.stopPropagation();
        winDragPending = null;
        ipcSend('maximize');
        return;
      }
    }
    const el = ev.target && ev.target.closest ? ev.target.closest('[data-dbl-res]') : null;
    if (!el) return;
    const encId = el.getAttribute('data-dbl-res');
    if (encId) {
      ST.selectedEncId = encId;
      ST.selectedEdgeId = null;
      ST.resScope = 'pass';
      ST.resSelectedKey = '';
      ST.page = 'resources';
      render();
    }
  }

  function onRootInput(ev) {
    if (!ev.target) return;
    if (ev.target.id === 'xrdg-search-input') {
      ST.searchText = ev.target.value || '';
      const pos = ev.target.selectionStart;
      render();
      const inp = document.getElementById('xrdg-search-input');
      if (inp) { inp.focus(); try { inp.setSelectionRange(pos, pos); } catch (_) {} }
    } else if (ev.target.id === 'xrdg-res-search') {
      ST.resSearch = ev.target.value || '';
      const pos = ev.target.selectionStart;
      render();
      const inp = document.getElementById('xrdg-res-search');
      if (inp) { inp.focus(); try { inp.setSelectionRange(pos, pos); } catch (_) {} }
    } else if (ev.target.id === 'xrdg-live-search') {
      ST.liveSearch = ev.target.value || '';
      const pos = ev.target.selectionStart;
      renderLivePreservingScroll();
      const inp = document.getElementById('xrdg-live-search');
      if (inp) { inp.focus(); try { inp.setSelectionRange(pos, pos); } catch (_) {} }
    }
  }

  async function onRootChange(ev) {
    if (!ev.target) return;
    const id = ev.target.id;
    if (id === 'xrdg-trace-select') {
      loadTrace(ev.target.value, false);
    } else if (id === 'xrdg-frame-select') {
      ST.frameFilter = ev.target.value || 'all';
      ST.needAutoFit = true;
      render();
    } else if (id === 'xrdg-edge-filter') {
      ST.edgeFilter = ev.target.value || 'all';
      render();
    } else if (id === 'xrdg-res-pass-select') {
      ST.selectedEncId = ev.target.value;
      ST.resSelectedKey = '';
      render();
    } else if (id === 'xrdg-res-zoom') {
      ST.resZoom = ev.target.value || 'fit';
      render();
    } else if (id === 'xrdg-live-src') {
      const nextId = ev.target.value;
      try { ev.target.blur(); } catch (_) {}
      if (nextId === ST.liveSelectedSource) { renderLivePreservingScroll(); return; }
      ST.liveSelectedSource = nextId;
      ST.liveHistory = [];
      ST.liveCounterStats = {};
      ST.liveCategories = {};
      ST.liveHoverIdx = -1;
      if (ST.liveRunning) {
        stopLivePoll();
        try { await fetch('/api/gpu/bandwidth/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }); } catch (_) {}
        ST.liveRunning = false;
        await toggleLive();
      } else {
        renderLivePreservingScroll();
      }
    } else if (id === 'xrdg-live-profile') {
      ST.liveProfile = Number(ev.target.value) || 13;
      renderLivePreservingScroll();
    }
  }

  function onRootClick(ev) {
    const t = ev.target && ev.target.closest ? ev.target.closest('[data-act]') : null;
    if (!t) return;
    const act = t.getAttribute('data-act');
    ev.stopPropagation();

    switch (act) {
      case 'close-overlay':
        close();
        break;
      case 'win-min':
        ipcSend('minimize');
        break;
      case 'win-max':
        ipcSend('maximize');
        break;
      case 'win-close':
        stopLivePoll();
        if (!ipcSend('close')) window.close();
        break;
      case 'open-new-window': {
        // Pick a different trace if another exists so side-by-side compare is instant, or open current trace
        let nextPath = ST.tracePath || '';
        if (Array.isArray(ST.traces) && ST.traces.length > 1) {
          const other = ST.traces.find((x) => x.path !== ST.tracePath);
          if (other && other.path) nextPath = other.path;
        }
        openWindow({ path: nextPath, view: ST.page });
        break;
      }
      case 'switch-page':
        setView(t.getAttribute('data-page') || 'rdg');
        break;
      case 'reload-trace':
        if (ST.tracePath) loadTrace(ST.tracePath, false);
        else loadTracesAndOpenLatest();
        break;
      case 'export-json': {
        if (!ST.rdg) return;
        const blob = new Blob([JSON.stringify(ST.rdg, null, 2)], { type: 'application/json' });
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = (ST.rdg.traceName || 'xc_rdg_v1').replace(/[^A-Za-z0-9._-]+/g, '_') + '.rdg.json';
        document.body.appendChild(a);
        a.click();
        setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 500);
        break;
      }
      case 'select-enc': {
        const eid = t.getAttribute('data-enc');
        ST.selectedEncId = eid;
        ST.selectedEdgeId = null;
        ST.inspectorOpen = true;
        const shouldCenter = t.getAttribute('data-center') === '1';
        render();
        if (shouldCenter) requestAnimationFrame(() => centerOnNode(eid));
        break;
      }
      case 'focus-cb': {
        const cbId = t.getAttribute('data-cb');
        const cb = ST.rdg && (ST.rdg.commandBuffers || []).find((c) => c.id === cbId);
        if (cb && cb.encoders && cb.encoders.length) {
          ST.selectedEncId = cb.encoders[0];
          ST.selectedEdgeId = null;
          render();
          requestAnimationFrame(() => centerOnNode(cb.encoders[0]));
        }
        break;
      }
      case 'select-edge': {
        const edgeId = t.getAttribute('data-edge');
        ST.selectedEdgeId = edgeId;
        ST.selectedEncId = null;
        ST.inspectorOpen = true;
        render();
        break;
      }
      case 'clear-selection':
        ST.selectedEncId = null;
        ST.selectedEdgeId = null;
        render();
        break;
      case 'jump-enc': {
        const eid = t.getAttribute('data-enc');
        ST.selectedEncId = eid;
        ST.selectedEdgeId = null;
        ST.page = 'rdg';
        ST.inspectorOpen = true;
        ST.needAutoFit = false;
        render();
        requestAnimationFrame(() => centerOnNode(eid));
        break;
      }
      case 'open-pass-resources': {
        const eid = t.getAttribute('data-enc');
        if (eid) ST.selectedEncId = eid;
        ST.resScope = 'pass';
        ST.resSelectedKey = '';
        ST.page = 'resources';
        render();
        break;
      }
      case 'toggle-layout':
        ST.layoutDir = ST.layoutDir === 'LR' ? 'TB' : 'LR';
        ST.needAutoFit = true;
        render();
        break;
      case 'toggle-thumbs':
        ST.showThumbs = !ST.showThumbs;
        ST.needAutoFit = true;
        render();
        break;
      case 'toggle-edge-labels':
        ST.showEdgeLabels = !ST.showEdgeLabels;
        render();
        break;
      case 'toggle-warn-only':
        ST.warnOnly = !ST.warnOnly;
        render();
        break;
      case 'toggle-inspector':
        ST.inspectorOpen = !ST.inspectorOpen;
        render();
        break;
      case 'zoom-in':
        ST.zoom = Math.min(2.5, ST.zoom * 1.2);
        applyStageTransform();
        break;
      case 'zoom-out':
        ST.zoom = Math.max(0.15, ST.zoom / 1.2);
        applyStageTransform();
        break;
      case 'zoom-reset':
        ST.zoom = 1.0;
        applyStageTransform();
        break;
      case 'zoom-fit':
        fitToViewport();
        break;
      case 'res-scope':
        ST.resScope = t.getAttribute('data-val') || 'pass';
        ST.resSelectedKey = '';
        render();
        break;
      case 'res-mode':
        ST.resViewMode = t.getAttribute('data-val') || 'quad';
        render();
        break;
      case 'res-channel':
        ST.resChannel = t.getAttribute('data-val') || 'rgba';
        render();
        break;
      case 'select-res':
        ST.resSelectedKey = t.getAttribute('data-key') || '';
        ST.resViewMode = 'single';
        ST.hoverCoord = null;
        render();
        break;
      case 'select-res-single':
        ST.resSelectedKey = t.getAttribute('data-key') || '';
        ST.resViewMode = 'single';
        ST.hoverCoord = null;
        render();
        break;
      case 'open-lightbox':
        ST.lightbox = {
          url: t.getAttribute('data-url') || '',
          title: t.getAttribute('data-title') || 'Texture Preview',
          meta: t.getAttribute('data-meta') || '',
        };
        render();
        break;
      case 'close-lightbox':
        ST.lightbox = null;
        render();
        break;
      case 'close-info-modal':
        ST.infoModal = null;
        render();
        break;
      case 'live-toggle':
        toggleLive();
        break;
      case 'live-pause':
        ST.livePaused = !ST.livePaused;
        renderLivePreservingScroll();
        break;
      case 'live-clear':
        fetch('/api/gpu/bandwidth/clear', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }).catch(() => {});
        ST.liveHistory = [];
        ST.liveCounterStats = {};
        ST.liveHoverIdx = -1;
        renderLivePreservingScroll();
        break;
      case 'live-refresh-sources':
        loadLiveSources().then(() => { if (ST.open && ST.page === 'live') renderLivePreservingScroll(); });
        break;
      case 'live-export-csv': {
        const a = document.createElement('a');
        a.href = '/api/gpu/bandwidth/export.csv';
        a.download = 'xcross_gpu_counters_live.csv';
        document.body.appendChild(a);
        a.click();
        a.remove();
        break;
      }
      case 'live-cat':
        ST.liveCatFilter = t.getAttribute('data-cat') || 'all';
        renderLivePreservingScroll();
        break;
      case 'live-toggle-series': {
        const skey = t.getAttribute('data-skey') || '';
        if (skey) {
          ST.liveHiddenSeries[skey] = !ST.liveHiddenSeries[skey];
          renderLivePreservingScroll();
        }
        break;
      }
    }
  }

  // ---------- Backend Data Fetch ----------
  async function fetchTracesList() {
    try {
      const r = await fetch('/api/gpu/rdg/traces');
      const j = await r.json();
      if (j && j.ok && Array.isArray(j.items)) {
        ST.traces = j.items;
      }
    } catch (_) {}
  }

  function syncWindowTitle() {
    if (!IS_STANDALONE) return;
    const title = computeWindowTitleText();
    document.title = title;
    const el = document.getElementById('xrdg-mb-title');
    if (el) el.textContent = title;
    ipcSend('title:' + title);
    if (WIN_ID) {
      fetch('/api/gpu/rdg/window/meta', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ winId: WIN_ID, tracePath: ST.tracePath, view: ST.page, title }),
      }).catch(() => {});
    }
  }

  async function openWindow(opts) {
    opts = opts || {};
    const view = normalizeView(opts.view || opts.tab || 'rdg');
    const path = opts.path || '';
    const offline = !!opts.offline;
    try {
      const r = await fetch('/api/gpu/rdg/window/open', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path, view, offline }),
      });
      const j = await r.json();
      if (j && j.ok) {
        if (j.mode === 'browser_fallback' && j.url) {
          window.open(j.url, '_blank');
        }
        return j;
      }
    } catch (_) {}
    const qs = new URLSearchParams({ standalone: '1', view });
    if (path) qs.set('trace', path);
    if (offline) qs.set('offline', '1');
    window.open('/rdg-window.html?' + qs.toString(), '_blank');
    return { ok: true, mode: 'browser_fallback' };
  }

  async function loadTrace(path, offline) {
    ST.tracePath = path || '';
    ST.offline = !!offline;
    ST.loading = true;
    ST.loadError = '';
    ST.selectedEncId = null;
    ST.selectedEdgeId = null;
    ST.frameFilter = 'all';
    ST.needAutoFit = true;
    syncWindowTitle();
    if (ST.open) render();

    try {
      const u = '/api/gpu/rdg/analyze?path=' + encodeURIComponent(ST.tracePath) + '&offline=' + (ST.offline ? '1' : '0');
      const r = await fetch(u);
      const j = await r.json();
      if (j && j.ok && j.rdg) {
        ST.rdg = j.rdg;
        if (j.rdg.tracePath) ST.tracePath = j.rdg.tracePath;
        const frames = computeLogicalFrames(j.rdg);
        ST.frameFilter = frames.frameCount > 1 ? '0' : 'all';
        ST.selectedEncId = null;
        ST.selectedEdgeId = null;
        await fetchTracesList();
        syncWindowTitle();
      } else {
        ST.rdg = null;
        ST.loadError = (j && (j.error || j.message)) || '后端解析 .gputrace 失败';
      }
    } catch (e) {
      ST.rdg = null;
      ST.loadError = String(e);
    }
    ST.loading = false;
    if (ST.open) render();
  }

  async function loadTracesAndOpenLatest() {
    await fetchTracesList();
    if (ST.traces.length) {
      await loadTrace(ST.traces[0].path, false);
    } else {
      ST.rdg = null;
      ST.loadError = '尚未抓取任何 .gputrace，请先点击抓帧按钮抓 1 帧。';
      render();
    }
  }

  // ---------- Live GPU Counters Streaming (SSE + Snapshot Sync) ----------
  function renderLivePreservingScroll() {
    if (!ST.open || ST.page !== 'live') return;
    const activeNow = document.activeElement;
    if (activeNow && activeNow.id === 'xrdg-live-src') return;
    const sc = document.getElementById('xrdg-live-scroll');
    const top = sc ? sc.scrollTop : 0;
    const activeEl = document.activeElement;
    const wasSearch = activeEl && activeEl.id === 'xrdg-live-search';
    const selStart = wasSearch ? activeEl.selectionStart : null;
    render();
    const sc2 = document.getElementById('xrdg-live-scroll');
    if (sc2) sc2.scrollTop = top;
    if (wasSearch) {
      const inp = document.getElementById('xrdg-live-search');
      if (inp) {
        inp.focus();
        try { if (selStart != null) inp.setSelectionRange(selStart, selStart); } catch (_) {}
      }
    }
  }

  function applyLiveSnapshot(sj) {
    if (!sj) return;
    ST.liveRunning = !!sj.running;
    ST.liveError = sj.error || '';
    if (sj.phase !== undefined) ST.livePhase = sj.phase || '';
    if (sj.profile) ST.liveProfile = Number(sj.profile) || ST.liveProfile;
    if (sj.target) ST.liveTarget = sj.target;
    if (sj.running && sj.target) {
      const runId = sj.target.mode === 'usb'
        ? ('usb:' + (sj.target.udid || ''))
        : (sj.target.pid ? ('windows:pid:' + sj.target.pid) : 'windows:gpu');
      if (ST.liveSelectedSource !== runId && (ST.liveSources || []).some((s) => s.id === runId)) {
        ST.liveSelectedSource = runId;
      }
    }
    if (!ST.livePaused) {
      if (Array.isArray(sj.history)) ST.liveHistory = sj.history.slice(-240);
      if (sj.categories) ST.liveCategories = sj.categories;
      if (sj.counterStats) ST.liveCounterStats = sj.counterStats;
    }
  }

  async function loadLiveSources() {
    try {
      const r = await fetch('/api/gpu/bandwidth/devices');
      const j = await r.json();
      if (j && Array.isArray(j.sources)) {
        ST.liveSources = j.sources;
        const exists = j.sources.some((s) => s.id === ST.liveSelectedSource);
        if ((!ST.liveSelectedSource || !exists) && j.sources.length) {
          ST.liveSelectedSource = j.sources[0].id;
        }
      }
      // Also hydrate current snapshot in case sampling is already running
      const sr = await fetch('/api/gpu/bandwidth/snapshot');
      const sj = await sr.json();
      if (sj && sj.ok) {
        applyLiveSnapshot(sj);
        if (sj.running) startLiveStream();
      }
    } catch (_) {}
  }

  function stopLivePoll() {
    if (ST.livePollTimer) {
      clearInterval(ST.livePollTimer);
      ST.livePollTimer = null;
    }
    if (ST.liveEventSource) {
      try { ST.liveEventSource.close(); } catch (_) {}
      ST.liveEventSource = null;
    }
  }

  function startLiveStream() {
    stopLivePoll();
    try {
      const es = new EventSource('/api/gpu/bandwidth/stream');
      ST.liveEventSource = es;
      es.addEventListener('snapshot', (ev) => {
        try {
          applyLiveSnapshot(JSON.parse(ev.data));
          if (ST.open && ST.page === 'live') renderLivePreservingScroll();
        } catch (_) {}
      });
      es.addEventListener('target', (ev) => {
        try {
          ST.liveTarget = JSON.parse(ev.data);
          if (ST.open && ST.page === 'live') renderLivePreservingScroll();
        } catch (_) {}
      });
      es.addEventListener('status', (ev) => {
        try {
          const d = JSON.parse(ev.data);
          if (typeof d.running === 'boolean') ST.liveRunning = d.running;
          if (d.phase !== undefined) ST.livePhase = d.phase || '';
          if (d.error) ST.liveError = d.error;
          if (ST.open && ST.page === 'live') renderLivePreservingScroll();
          if (!ST.liveRunning) stopLivePoll();
        } catch (_) {}
      });
      es.addEventListener('error', (ev) => {
        if (ev && ev.data) {
          try {
            const d = JSON.parse(ev.data);
            if (d.error) ST.liveError = d.error;
            if (ST.open && ST.page === 'live') renderLivePreservingScroll();
          } catch (_) {}
        }
      });
      let rafPending = false;
      es.addEventListener('sample', (ev) => {
        if (ST.livePaused) return;
        try {
          const pt = JSON.parse(ev.data);
          if (pt._categories) {
            ST.liveCategories = pt._categories;
            delete pt._categories;
          }
          ST.liveHistory.push(pt);
          if (ST.liveHistory.length > 240) ST.liveHistory.shift();
          if (!rafPending) {
            rafPending = true;
            setTimeout(() => {
              rafPending = false;
              if (ST.open && ST.page === 'live') renderLivePreservingScroll();
            }, 180);
          }
        } catch (_) {}
      });
    } catch (_) {}

    // Lightweight periodic snapshot sync to keep counterStats (avg/peak) exact
    ST.livePollTimer = setInterval(async () => {
      if (!ST.open || ST.page !== 'live') return;
      try {
        const sr = await fetch('/api/gpu/bandwidth/snapshot');
        const sj = await sr.json();
        if (!sj) return;
        applyLiveSnapshot(sj);
        renderLivePreservingScroll();
        if (!ST.liveRunning) stopLivePoll();
      } catch (_) {}
    }, 2000);
  }

  async function toggleLive() {
    if (ST.liveRunning) {
      stopLivePoll();
      try { await fetch('/api/gpu/bandwidth/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }); } catch (_) {}
      ST.liveRunning = false;
      ST.livePaused = false;
      ST.livePhase = '';
      renderLivePreservingScroll();
      return;
    }
    const sel = (ST.liveSources || []).find((s) => s.id === ST.liveSelectedSource) || (ST.liveSources || [])[0] || null;
    if (!sel) {
      ST.liveError = '未找到可用采集源，请点击「刷新源」重试。';
      renderLivePreservingScroll();
      return;
    }
    ST.liveError = '';
    ST.livePaused = false;
    ST.liveHoverIdx = -1;
    const isWinSel = sel.mode === 'windows';
    const reqBody = isWinSel
      ? { mode: 'windows', pid: Number(sel.pid) || 0, processName: sel.processName || '', intervalMs: 500, bucketMs: 100 }
      : { mode: 'usb', udid: sel.udid || '', profile: Number(ST.liveProfile) || 13, intervalMs: 500, bucketMs: 100 };
    try {
      const r = await fetch('/api/gpu/bandwidth/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(reqBody),
      });
      const j = await r.json();
      if (j && j.ok) {
        ST.liveRunning = true;
        ST.liveHistory = [];
        ST.liveCounterStats = {};
        ST.liveTarget = isWinSel
          ? { mode: 'windows', gpuName: sel.gpuName || '', deviceName: sel.gpuName || '', pid: Number(sel.pid) || 0, processName: sel.processName || '', transport: 'Windows NVML + PDH' }
          : { mode: 'usb', udid: sel.udid || '', deviceName: sel.name || '' };
        ST.livePhase = isWinSel ? '正在初始化本机 Windows GPU 采样...' : '正在初始化硬件 APS 采集...';
        startLiveStream();
      } else {
        ST.liveError = (j && j.error) || '启动采样失败';
      }
    } catch (e) {
      ST.liveError = String(e);
    }
    renderLivePreservingScroll();
  }

  // ---------- Public API ----------
  function normalizeView(v) {
    const map = {
      rdg: 'rdg',
      deps: 'rdg',
      fit: 'rdg',
      heatmap: 'rdg',
      summary: 'summary',
      waterfall: 'summary',
      bound: 'resources',
      resources: 'resources',
      insights: 'insights',
      live: 'live',
    };
    return map[v] || 'rdg';
  }

  function setView(v) {
    ST.page = normalizeView(v);
    if (ST.page === 'rdg') ST.needAutoFit = true;
    if (ST.page === 'live') {
      loadLiveSources().then(() => { if (ST.open && ST.page === 'live') render(); });
    } else {
      stopLivePoll();
    }
    syncWindowTitle();
    render();
  }

  async function openInline(opts) {
    opts = opts || {};
    ST.open = true;
    ST.page = normalizeView(opts.view || opts.tab || 'rdg');
    ST.needAutoFit = true;
    ensureOverlay();
    render();
    syncWindowTitle();
    if (ST.page === 'live') {
      await loadLiveSources();
      syncWindowTitle();
      render();
      return;
    }
    await fetchTracesList();

    const targetPath = opts.path || ST.tracePath || (ST.traces[0] && ST.traces[0].path) || '';
    if (targetPath && (!ST.rdg || ST.tracePath !== targetPath || opts.reload)) {
      await loadTrace(targetPath, !!opts.offline);
    } else if (!targetPath) {
      ST.loadError = '尚未找到本地 .gputrace（可将 .gputrace 放入 D:\\XCodeCross\\captures\\ 或点击菜单 File → Open 打开）。';
      render();
    } else {
      syncWindowTitle();
      render();
    }
    if (ST.page === 'live') {
      await loadLiveSources();
      render();
    }
  }

  async function open(opts) {
    opts = opts || {};
    if (!IS_STANDALONE && !opts.inline) {
      return openWindow(opts);
    }
    return openInline(opts);
  }

  function close() {
    if (IS_STANDALONE) {
      stopLivePoll();
      if (!ipcSend('close')) window.close();
      return;
    }
    ST.open = false;
    ST.lightbox = null;
    stopLivePoll();
    render();
  }

  function getState() {
    return {
      open: ST.open,
      standalone: IS_STANDALONE,
      winId: WIN_ID,
      winSeq: WIN_SEQ,
      page: ST.page,
      tracePath: ST.tracePath,
      rdgLoaded: !!ST.rdg,
      encoderCount: ST.rdg && ST.rdg.encoders ? ST.rdg.encoders.length : 0,
      edgeCount: ST.rdg && ST.rdg.edges ? ST.rdg.edges.length : 0,
      insightsCount: ST.rdg && ST.rdg.insights ? ST.rdg.insights.length : 0,
      zoom: ST.zoom,
      layoutDir: ST.layoutDir,
    };
  }

  // ---------- Toolbar Button & Boot ----------
  function injectToolbarButton() {
    if (IS_STANDALONE) return;
    const ref = document.getElementById('btn-theme') || document.getElementById('btn-open');
    if (!ref || !ref.parentElement) return;
    if (!document.getElementById('btn-open-rdg')) {
      const btn = document.createElement('button');
      btn.id = 'btn-open-rdg';
      btn.className = 'xc-icon-btn round';
      btn.title = '打开独立 Metal RDG 调试器窗口（Windows 本地分析 .gputrace）';
      btn.innerHTML = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="6" height="6" rx="1.5"/><rect x="16" y="4" width="6" height="6" rx="1.5"/><rect x="9" y="14" width="6" height="6" rx="1.5"/><path d="M8 7h8M5 10v3a2 2 0 0 0 2 2h2M19 10v3a2 2 0 0 1-2 2h-2"/></svg>';
      btn.addEventListener('click', () => openWindow({ view: 'rdg' }));
      ref.parentElement.insertBefore(btn, ref);
    }
    if (!document.getElementById('btn-open-live-gpu')) {
      const lbtn = document.createElement('button');
      lbtn.id = 'btn-open-live-gpu';
      lbtn.className = 'xc-icon-btn round';
      lbtn.title = '打开实时 GPU Counters 监控（本机 Windows GPU / USB 真机）';
      lbtn.innerHTML = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>';
      lbtn.addEventListener('click', () => openWindow({ view: 'live' }));
      ref.parentElement.insertBefore(lbtn, ref);
    }
  }

  function bindStandaloneResizeEdges() {
    if (!IS_STANDALONE) return;
    document.querySelectorAll('[data-resize]').forEach((el) => {
      el.addEventListener('mousedown', (e) => {
        if (e.button !== 0) return;
        e.preventDefault();
        e.stopPropagation();
        const dir = el.getAttribute('data-resize');
        if (dir) ipcSend('resize:' + dir);
      });
    });
  }

  window.XCGpuRdg = {
    open,
    openInline,
    openWindow,
    close,
    loadTrace,
    switchTab: setView,
    setView,
    getState,
    fitToViewport,
  };

  function boot() {
    if (IS_STANDALONE) {
      bindStandaloneResizeEdges();
      openInline({
        view: URL_QS.get('view') || 'rdg',
        path: URL_QS.get('trace') || '',
        offline: URL_QS.get('offline') === '1',
      });
      return;
    }
    injectToolbarButton();
    if (URL_QS.get('rdg') === '1') {
      openInline({
        view: URL_QS.get('view') || 'rdg',
        path: URL_QS.get('trace') || '',
        offline: URL_QS.get('offline') === '1',
      });
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else setTimeout(boot, 50);
})();
