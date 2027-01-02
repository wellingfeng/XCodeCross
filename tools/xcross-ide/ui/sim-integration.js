(function () {
  'use strict';

  const DEFAULT_UDID = 'A25E5598-1470-4B0E-8B04-6DB6748FBDE7';
  const DEFAULT_BUNDLE = 'com.xcross.canary1.iosmetal';
  const DEFAULT_PROJ = 'D:\\XCodeCross\\samples\\canaries\\Canary1_iOSMetalApp';
  const DEFAULT_APP = 'D:\\XCodeCross\\.ultragamestudio\\temp\\canary_sim_debug_app\\Canary1_iOSMetalApp.app';
  const DEFAULT_BP_FILE = 'D:\\XCodeCross\\samples\\canaries\\Canary1_iOSMetalApp\\App\\main.mm';
  const DEFAULT_BP_LINE = 114;

  function $(id) { return document.getElementById(id); }
  function H() { return window.__XCInternal || null; }
  function P() { return window.XCSimPanel || null; }

  function injectIntegrationStyles() {
    if ($('xc-sim-int-style')) return;
    const st = document.createElement('style');
    st.id = 'xc-sim-int-style';
    st.textContent = [
      '.xc-inspector .xc-uihier-host { padding: 0 !important; overflow: auto !important; display: flex; flex-direction: column; }',
      '.xc-inspector .xc-uihier-host .xcs-ins { width: 100%; height: 100%; min-height: 360px; display: flex; flex-direction: column; flex: 1 1 auto; }',
      '.xc-inspector .xc-uihier-host .xcs-ins-tree { flex: 1 1 auto; min-height: 160px; overflow: auto; max-height: none; }',
      '.xc-sim-detached #navigator-panel, .xc-sim-detached #sash-nav, .xc-sim-detached #sash-debug,',
      '.xc-sim-detached #debug-area, .xc-sim-detached #inspector-panel, .xc-sim-detached #sash-insp,',
      '.xc-sim-detached .jump-bar, .xc-sim-detached #btn-toggle-insp, .xc-sim-detached #btn-toggle-debug { display: none !important; }',
      '.xc-sim-detached .xc-navigator { width: 0 !important; min-width: 0 !important; flex: 0 0 0 !important; }',
      '.xc-sim-detached .xc-center { flex: 1 1 auto !important; width: 100% !important; }',
      '.xc-sim-detached .editor-tabs { min-height: 34px; }',
    ].join('\n');
    document.head.appendChild(st);
  }

  function currentUdid() {
    const p = P();
    const st = p ? p.getState() : null;
    const h = H();
    if (h) {
      const at = h.getActiveTab ? h.getActiveTab() : null;
      if (at && at.kind === 'simulator') {
        if (st && st.udid) return st.udid;
        if (at.udid) return at.udid;
      }
      const selUdid = h.state.selectedSimUdid || '';
      const onSimDest = (h.state.selectedDestMeta && h.state.selectedDestMeta.kind === 'sim') ||
        String(h.state.selectedDest || '').indexOf('iphonesimulator|') === 0;
      if (selUdid && onSimDest) return selUdid;
    }
    if (st && st.udid) return st.udid;
    if (h) {
      const t = h.state.tabs.find((x) => x.kind === 'simulator' && x.udid);
      if (t) return t.udid;
    }
    return DEFAULT_UDID;
  }

  function currentBundleId() {
    const p = P();
    const st = p ? p.getState() : null;
    if (st && st.bundleId) return st.bundleId;
    return DEFAULT_BUNDLE;
  }

  function currentAppPath() {
    const p = P();
    const st = p ? p.getState() : null;
    if (st && st.appPath) return st.appPath;
    const h = H();
    if (h) {
      const t = h.state.tabs.find((x) => x.kind === 'simulator' && x.appPath);
      if (t) return t.appPath;
      const bs = h.state.build || {};
      if (bs.last_output_app && /iphonesimulator/i.test(String(bs.last_output_app))) return bs.last_output_app;
    }
    return DEFAULT_APP;
  }

  function currentProjectDir() {
    const h = H();
    if (h && h.state.workspace && h.state.workspace.project_dir) {
      const ws = String(h.state.workspace.project_dir);
      if (/Canary1_iOSMetalApp/i.test(ws) || /iphonesimulator/i.test(String((h.state.build || {}).last_output_app || ''))) return ws;
    }
    return DEFAULT_PROJ;
  }

  function open(opts) {
    opts = opts || {};
    const h = H();
    if (!h) return null;
    injectIntegrationStyles();
    const udid = opts.udid || currentUdid();
    let tab = h.state.tabs.find((t) => t.kind === 'simulator');
    if (tab) {
      if (opts.udid) tab.udid = opts.udid;
      if (opts.bundleId) tab.bundleId = opts.bundleId;
      if (opts.appPath) tab.appPath = opts.appPath;
      if (opts.title) tab.title = opts.title;
      h.activateTab(tab.id);
      return tab;
    }
    tab = {
      id: 'simulator-' + String(udid).replace(/[^A-Za-z0-9]/g, '').slice(0, 8),
      kind: 'simulator',
      title: opts.title || '实时模拟器',
      badge: 'file',
      udid: udid,
      bundleId: opts.bundleId || '',
      appPath: opts.appPath || '',
    };
    h.state.tabs.push(tab);
    h.activateTab(tab.id);
    return tab;
  }

  function close() {
    const h = H();
    if (!h) return;
    const sims = h.state.tabs.filter((t) => t.kind === 'simulator');
    for (const t of sims) h.closeTab(t.id);
    if (P() && P().getState().mounted) P().unmount();
  }

  function lookupCatalogSim(udid) {
    const cat = window.__XCSimCatalog;
    if (!cat || !Array.isArray(cat.simulators)) return null;
    const uu = String(udid || '').toUpperCase();
    return cat.simulators.find((s) => String(s.udid || '').toUpperCase() === uu) || null;
  }

  async function openWindow(opts) {
    opts = opts || {};
    const udid = opts.udid || currentUdid();
    const known = lookupCatalogSim(udid) || {};
    const body = {
      action: 'open',
      udid,
      name: opts.name || opts.title || known.name || 'iPhone Simulator',
      os_version: opts.os_version || known.os_version || '',
      runtime_name: opts.runtime_name || known.runtime_name || '',
      is_pad: opts.is_pad !== undefined ? !!opts.is_pad : !!known.is_pad,
      focus: opts.focus !== false,
      always_on_top: !!opts.always_on_top,
    };
    try {
      const r = await fetch('/api/sim/windows', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }).then((res) => res.json());
      refreshOpenWindowsCache();
      if (r && r.ok === false) {
        console.warn('[XCSimIDE] openWindow failed:', r.error);
        const h = H();
        if (h && h.showToast) h.showToast('打开模拟器窗口失败：' + (r.error || '未知错误'));
      }
      return r;
    } catch (e) {
      console.warn('[XCSimIDE] openWindow exception:', e);
      return { ok: false, error: (e && e.message) || String(e) };
    }
  }

  function openDetached(opts) {
    return openWindow(opts);
  }

  const openWindowsState = { list: [], at: 0, timer: null };
  async function refreshOpenWindowsCache() {
    try {
      const r = await fetch('/api/sim/windows', { cache: 'no-store' }).then((res) => res.json());
      if (r && Array.isArray(r.windows)) {
        openWindowsState.list = r.windows;
        openWindowsState.at = Date.now();
      }
    } catch (_) {}
    return openWindowsState.list;
  }
  function getOpenSimWindows() {
    if (Date.now() - openWindowsState.at > 2500) refreshOpenWindowsCache();
    return openWindowsState.list.slice();
  }
  openWindowsState.timer = setInterval(() => {
    if (!document.hidden) refreshOpenWindowsCache();
  }, 3500);
  refreshOpenWindowsCache();

  function applyDetachedLayout() {
    injectIntegrationStyles();
    document.body.classList.add('xc-sim-detached');
  }

  function renderHierarchyInspector(el) {
    const p = P();
    if (!p) {
      el.textContent = 'sim-panel 尚未加载';
      return;
    }
    if (el.dataset.xcAxMounted === '1' && el.childElementCount > 0 && p.getState().insp && p.getState().insp.container === el) {
      return;
    }
    el.dataset.xcAxMounted = '1';
    el.textContent = '';
    const tip = document.createElement('div');
    tip.style.cssText = 'padding:12px;color:var(--text-secondary);font-size:12px';
    tip.textContent = '正在连接模拟器并获取 UI 层级…';
    el.appendChild(tip);

    const S = p.getState();
    const targetUdid = currentUdid();
    const afterReady = () => {
      if (!el.isConnected) return;
      el.textContent = '';
      p.renderAXInspector(el);
      p.fetchAX().then(() => {
        if (el.isConnected && el.dataset.xcAxMounted === '1') p.renderAXInspector(el);
      }).catch(() => {});
    };
    if (!S.udid) {
      p.connect(targetUdid).then(afterReady, () => {
        tip.textContent = '模拟器连接失败：请先在「实时模拟器」标签页点击连接';
      });
    } else {
      afterReady();
    }
  }

  async function ensureSimConnected(udid) {
    const p = P();
    if (!p) throw new Error('模拟器面板未加载');
    const S = p.getState();
    if (S.connected && S.udid === udid && S.player && S.player.running) return S;
    await p.connect(udid);
    return p.getState();
  }

  async function runOnSimulator(opts) {
    opts = opts || {};
    const h = H();
    const udid = opts.udid || currentUdid();
    const bundleId = opts.bundleId || currentBundleId();
    const appPath = opts.appPath !== undefined ? opts.appPath : currentAppPath();
    await openWindow({ udid, focus: true });
    if (h) h.showToast('正在模拟器窗口中运行 ' + bundleId + '…');
    if (appPath) {
      try {
        await window.XCSim.httpJson('/api/sim/sync_install', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ app_path: appPath, udid, clean_install: false, timeout_s: 900 }),
        });
      } catch (e) {
        console.warn('[XCSimIDE] sync_install failed, launching existing bundle', e);
      }
    }
    const r = await window.XCSim.apiRpc('POST', '/devices/' + encodeURIComponent(udid) + '/launch', {
      bundle_id: bundleId,
      bundleId: bundleId,
      waitForDebugger: false,
    });
    const pidNum = Number(r && r.pid);
    const ok = !!(r && (r.ok === true || r.success === true) && (!('pid' in r) || pidNum > 0)) || (pidNum > 0);
    if (h) {
      h.showToast(ok ? ('已在模拟器启动 ' + bundleId) : ('启动返回：' + JSON.stringify(r).slice(0, 160)));
    }
    return { ok, udid, bundleId, response: r };
  }

  async function ensureDefaultBreakpoint(file, line) {
    const h = H();
    const bps = (h && h.state.debug && h.state.debug.breakpoints) || [];
    const exists = bps.some((b) => b && String(b.file || '').toLowerCase() === file.toLowerCase() && Number(b.line) === Number(line));
    if (!exists) {
      await window.XCSim.httpJson('/api/debug/breakpoint/toggle', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ file, line }),
      });
    }
  }

  async function startSimDebug(opts) {
    opts = opts || {};
    const h = H();
    const udid = opts.udid || currentUdid();
    const bundleId = opts.bundleId || currentBundleId();
    const appPath = opts.appPath || currentAppPath();
    const projectDir = opts.projectDir || currentProjectDir();
    const bpFile = opts.file || DEFAULT_BP_FILE;
    const bpLine = Number(opts.line || DEFAULT_BP_LINE);

    open({ udid, bundleId: opts.bundleId || bundleId, appPath });
    if (opts.withDefaultBp !== false && !opts.file) {
      await ensureDefaultBreakpoint(bpFile, bpLine);
    }
    if (h) {
      h.showToast('启动模拟器源码调试 (sim-dap)…');
      h.appendConsole('[sim-dap] 启动断点调试 bundle=' + bundleId + ' app=' + appPath + '\n', 'log-info');
    }
    const body = {
      mode: 'sim-dap',
      udid,
      device_udid: udid,
      app_path: appPath,
      bundle_id: bundleId,
      project_dir: projectDir,
      wait_for_debugger: opts.waitForDebugger !== false,
      stop_on_entry: !!opts.stopOnEntry,
      auto_run: true,
    };
    if (opts.dsymPath) body.dsym_path = opts.dsymPath;
    const res = await window.XCSim.httpJson('/api/debug/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const d = res.data || res;
    if (h) {
      if (d && d.ok !== false && res.ok !== false) {
        h.showToast('模拟器调试会话已启动（lldb-dap），断点命中后自动跳转源码');
      } else {
        h.showToast('模拟器调试启动失败: ' + ((d && (d.error || d.stop_reason)) || JSON.stringify(d).slice(0, 120)));
        h.appendConsole('[sim-dap] start error: ' + JSON.stringify(d) + '\n', 'log-err');
      }
    }
    return d;
  }

  function wireToolbar() {
    const btn = $('btn-sim-live');
    if (btn && !btn.dataset.xcSimWired) {
      btn.dataset.xcSimWired = '1';
      const I = window.XC_ICONS || window.ICONS;
      if (I && I.iphone) btn.innerHTML = I.iphone(15);
      btn.title = '打开模拟器窗口 (Simulator Window)';
      btn.addEventListener('click', () => openWindow({ udid: currentUdid(), focus: true }));
    }
  }

  function onReady() {
    injectIntegrationStyles();
    wireToolbar();
    const usp = new URLSearchParams(location.search);
    if (usp.get('detached') === '1') applyDetachedLayout();
    if (usp.get('view') === 'sim') {
      const udid = usp.get('udid') || DEFAULT_UDID;
      const t0 = open({ udid });
      const simId = (t0 && t0.id) || null;
      const reassert = () => {
        const h = H();
        if (!h || !simId) return;
        const exists = h.state.tabs.some((t) => t.id === simId);
        if (!exists) return;
        if (h.state.activeTabId !== simId) h.activateTab(simId);
      };
      reassert();
      setTimeout(reassert, 350);
      setTimeout(reassert, 1200);
    }
  }

  window.XCOpenSimulatorTab = open;
  window.XCOpenSimulatorWindow = openWindow;
  window.XCSimIDE = {
    DEFAULT_UDID,
    DEFAULT_BUNDLE,
    DEFAULT_APP,
    DEFAULT_PROJ,
    open,
    close,
    openWindow,
    openDetached,
    getOpenSimWindows,
    refreshOpenWindowsCache,
    runOnSimulator,
    startSimDebug,
    renderHierarchyInspector,
    applyDetachedLayout,
    currentUdid,
    currentAppPath,
    currentBundleId,
    currentProjectDir,
  };

  if (window.__XCReady && typeof window.__XCReady.then === 'function') {
    window.__XCReady.then(() => onReady()).catch(() => onReady());
  } else {
    setTimeout(onReady, 800);
  }
})();
