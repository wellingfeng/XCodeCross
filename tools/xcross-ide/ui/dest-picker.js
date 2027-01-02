/**
 * XCodeCross IDE — Windows Native Run Destination Picker & USB Devices/Signing Manager.
 * Runs 100% locally on Windows without any Mac / SSH connection:
 * lists USB-connected iOS physical devices + local Windows cross-compile build targets.
 */
(function () {
  'use strict';

  const LS_RECENT = 'xcross.ide.recentDests.v1';
  const LS_LAST = 'xcross.ide.lastDest.v1';

  let catalog = { ok: true, simulators: [], devices: [], runtimes: [], device_types: [], default_udid: '', loaded: false, usb: { ok: false, count: 0, error: '' } };
  let inflight = null;
  let popEl = null;
  let popAnchor = null;
  let popTimer = null;
  let popFocusIdx = -1;
  let modalEl = null;
  let modalTimer = null;
  let modalSignBarOpen = false;

  function H() { return window.__XCInternal || null; }
  function IC() { return window.XC_ICONS || {}; }
  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function isProtectedUdid() {
    return false;
  }
  function iconHtml(name, size) {
    const ic = IC();
    const fn = ic[name] || ic.iphone;
    return fn ? fn(size || 14) : '';
  }
  function svgWrap(inner, size) {
    return `<svg width="${size || 13}" height="${size || 13}" viewBox="0 0 16 16" fill="none" aria-hidden="true" style="display:block">${inner}</svg>`;
  }
  function lockSvg() {
    return svgWrap('<rect x="3.5" y="7" width="9" height="7" rx="1.5" stroke="currentColor" stroke-width="1.35"/><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2" stroke="currentColor" stroke-width="1.35"/>', 11);
  }

  function toast(msg) {
    const h = H();
    if (h && h.showToast) h.showToast(msg);
  }
  function logLine(text, cls) {
    const h = H();
    if (h && h.appendConsole) h.appendConsole(text + '\n', cls || 'log-info');
  }

  async function fetchCatalog(force, opts) {
    opts = opts || {};
    if (inflight) return inflight;
    const usbUrl = '/api/ext/usb/list' + (force ? '?refresh=1' : '');
    inflight = fetch(usbUrl, { cache: 'no-store' })
      .then((r) => r.json())
      .catch((e) => ({ ok: false, error: (e && e.message) || String(e), devices: [] }))
      .then((usbRes) => {
        const devices = Array.isArray(usbRes && usbRes.devices) ? usbRes.devices : [];
        catalog.ok = true;
        catalog.simulators = [];
        catalog.devices = devices;
        catalog.usb = {
          ok: !!(usbRes && usbRes.ok),
          ts: (usbRes && usbRes.ts) || 0,
          error: (usbRes && usbRes.error) || '',
          monitoring: !!(usbRes && usbRes.monitoring),
          count: devices.length,
        };
        catalog.loaded = true;
        window.__XCSimCatalog = catalog;
        window.__XCUsbDevices = devices;
        if (_knownDeviceUdids === null) {
          _knownDeviceUdids = new Set(devices.map((d) => String((d && d.udid) || '').toUpperCase()).filter(Boolean));
        }
        reconcileDeviceSelection();
        return catalog;
      })
      .catch((e) => ({ ok: false, error: (e && e.message) || String(e), devices: [] }))
      .finally(() => { inflight = null; });
    return inflight;
  }

  function isValidDestValue(v) {
    if (typeof v !== 'string') return false;
    if (v === 'iphoneos|arm64' || v === 'iphonesimulator|arm64') return true;
    return v.indexOf('iphoneos|arm64|') === 0;
  }

  function getRecentValues() {
    try {
      const arr = JSON.parse(localStorage.getItem(LS_RECENT) || '[]');
      return Array.isArray(arr) ? arr.filter(isValidDestValue) : [];
    } catch (_) { return []; }
  }

  function pushRecent(value) {
    if (!value) return;
    const next = [value].concat(getRecentValues().filter((v) => v !== value)).slice(0, 6);
    try {
      localStorage.setItem(LS_RECENT, JSON.stringify(next));
      localStorage.setItem(LS_LAST, JSON.stringify({ value }));
    } catch (_) {}
  }

  function clearRecent() {
    try { localStorage.removeItem(LS_RECENT); } catch (_) {}
    renderPopoverList();
  }

  function getDevices() {
    return Array.isArray(catalog.devices) ? catalog.devices : [];
  }

  function findDevice(udid) {
    const up = String(udid || '').toUpperCase();
    if (!up) return null;
    return getDevices().find((d) => String(d.udid || '').toUpperCase() === up) || null;
  }

  function deviceEntry(d) {
    const udid = String(d && d.udid || '');
    const sdk = 'iphoneos';
    const value = sdk + '|arm64|' + udid;
    const isPad = !!((d && d.is_pad) || /^ipad/i.test(String((d && d.product_type) || '')));
    const model = (d && (d.model_label || d.product_type)) || (isPad ? 'iPad' : 'iPhone');
    const osLabel = (d && (d.os_label || (d.product_version ? 'iOS ' + d.product_version : ''))) || '';
    return {
      kind: 'device',
      value,
      label: (d && d.name) || model || 'iOS Device',
      capsuleLabel: (d && d.name) || model || 'iOS Device',
      icon: isPad ? 'ipad' : 'iphone',
      sdk,
      archs: 'arm64',
      udid,
      device: d || {},
      tip: `${model}${osLabel ? ' · ' + osLabel : ''} · ${(d && d.connection_type) || 'USB'} · ${udid}`,
    };
  }

  function allEntries() {
    const devices = getDevices().filter((d) => d && d.udid).map(deviceEntry);
    const build = [
      { kind: 'build', value: 'iphoneos|arm64', label: 'Any iOS Device (arm64)', capsuleLabel: 'Any iOS Device (arm64)', icon: 'iphone', sdk: 'iphoneos', archs: 'arm64', tip: 'Windows 本地交叉编译 iOS 真机 .ipa (arm64)' },
      { kind: 'build', value: 'iphonesimulator|arm64', label: 'iOS Sim App (arm64 · 仅编译)', capsuleLabel: 'iOS Sim App (仅编译)', icon: 'iphone', sdk: 'iphonesimulator', archs: 'arm64', tip: '使用 iphonesimulator SDK 在 Windows 本地交叉编译 .app 产物（仅编译，不运行模拟器）' },
    ];
    const byValue = {};
    devices.concat(build).forEach((e) => { byValue[e.value] = e; });
    const recent = getRecentValues().map((v) => byValue[v]).filter(Boolean);
    return { devices, build, recent };
  }

  function entryMatches(e, q) {
    const query = String(q || '').trim().toLowerCase();
    if (!query) return true;
    const s = e.sim || {};
    const d = e.device || {};
    const nameHay = [
      e.label, s.udid || '', s.runtime_name || '', s.os_version || '',
      d.name || '', d.udid || '', d.product_type || '', d.product_version || '',
      d.os_label || '', d.model_label || '', d.connection_type || '',
    ].join(' ').toLowerCase();
    if (nameHay.includes(query)) return true;
    return query.split(/\s+/).every((tok) => !tok || nameHay.includes(tok));
  }

  function deviceRightBadges(d) {
    let out = '';
    if (d && d.product_type) out += `<span class="xdp-tag">${esc(d.product_type)}</span>`;
    if (d && d.product_version) out += `<span class="xdp-tag">iOS ${esc(d.product_version)}</span>`;
    if (d && (d.connection_type || 'USB')) out += `<span class="xdp-tag">${esc(d.connection_type || 'USB')}</span>`;
    if (d && d.ready) out += `<span class="xdp-dot" title="已准备就绪（DDI / RSD 隧道可用）"></span>`;
    else if (d && d.status === 'preparing') out += `<span class="xdp-tag">准备中…</span>`;
    else if (d && d.status === 'needs_setup') out += `<span class="xdp-tag" title="${esc(d.prepare_error || '')}">待准备</span>`;
    return out;
  }

  function buildPopoverGroups(q) {
    const d = allEntries();
    const groups = [];
    const pushGroup = (title, items) => {
      const filtered = (items || []).filter((e) => entryMatches(e, q));
      if (filtered.length) groups.push({ title, items: filtered });
    };
    pushGroup('Recent', q ? [] : d.recent);
    pushGroup('iOS Devices (USB)', d.devices);
    pushGroup('Build Targets (Windows 本地交叉编译)', d.build);
    return groups;
  }

  function injectStyles() {
    if (document.getElementById('xc-dest-picker-style')) return;
    const st = document.createElement('style');
    st.id = 'xc-dest-picker-style';
    st.textContent = [
      '.xc-popover.xc-dest-popover { width: 372px; max-width: calc(100vw - 20px); max-height: calc(100vh - 90px); padding: 0; display: flex; flex-direction: column; overflow: hidden; }',
      '.xdp-filter-bar { flex: 0 0 auto; display: flex; align-items: center; gap: 6px; padding: 9px 10px 7px; border-bottom: 1px solid var(--border-subtle); }',
      '.xdp-filter-box { flex: 1 1 auto; display: flex; align-items: center; gap: 6px; height: 28px; padding: 0 8px; border-radius: 7px; background: var(--glass-recessed); border: 1px solid var(--border-subtle); color: var(--text-muted); }',
      '.xdp-filter-box:focus-within { border-color: var(--accent); box-shadow: 0 0 0 2px rgba(10,132,255,.22); }',
      '.xdp-filter-box input { flex: 1 1 auto; min-width: 0; border: none; outline: none; background: transparent; color: var(--text-primary); font-family: var(--font-ui); font-size: 12.5px; }',
      '.xdp-filter-box input::placeholder { color: var(--text-muted); }',
      '.xdp-clear-btn { border: none; background: transparent; color: var(--text-muted); cursor: pointer; padding: 0 2px; font-size: 14px; line-height: 1; display: none; }',
      '.xdp-icon-btn { width: 28px; height: 28px; flex: 0 0 auto; border-radius: 7px; border: 1px solid var(--border-subtle); background: var(--glass-recessed); color: var(--text-secondary); cursor: pointer; display: inline-flex; align-items: center; justify-content: center; }',
      '.xdp-icon-btn:hover { color: var(--text-primary); background: var(--bg-hover); }',
      '.xdp-icon-btn.spinning svg { animation: xdpSpin .8s linear infinite; }',
      '@keyframes xdpSpin { to { transform: rotate(360deg); } }',
      '.xdp-scroll { flex: 0 1 auto; min-height: 0; overflow-y: auto; padding: 4px 6px 6px; }',
      '.xdp-hdr { padding: 5px 9px 2px; font-size: 11.5px; font-weight: 500; color: var(--text-secondary); letter-spacing: 0; text-transform: none; }',
      '.xdp-row { position: relative; padding-top: 4px; padding-bottom: 4px; }',
      '.xdp-row.xdp-selected { background: var(--accent); color: #fff; }',
      '.xdp-row.xdp-selected .pop-sub, .xdp-row.xdp-selected .pop-check, .xdp-row.xdp-selected .pop-ico, .xdp-row.xdp-selected .xdp-tag { color: rgba(255,255,255,.92) !important; }',
      '.xdp-row.xdp-focus:not(.xdp-selected) { background: var(--bg-hover); }',
      '.xdp-row.xdp-protected { color: var(--text-muted); }',
      '.xdp-tag { font-size: 10.5px; color: var(--text-muted); flex-shrink: 0; display: inline-flex; align-items: center; gap: 3px; font-family: var(--font-ui); }',
      '.xdp-tag.mono { font-family: var(--font-mono); font-size: 10px; opacity: .9; }',
      '.xdp-tag.lock { color: #d69e2e; }',
      '.xdp-dot { width: 7px; height: 7px; border-radius: 50%; background: #30d158; flex-shrink: 0; box-shadow: 0 0 5px rgba(48,209,88,.45); }',
      '.xdp-footer { flex: 0 0 auto; padding: 4px 6px 5px; border-top: 1px solid var(--border-subtle); }',
      '.xdp-foot-btn { width: 100%; border: none; background: transparent; color: var(--text-primary); font-family: var(--font-ui); font-size: 12px; text-align: left; padding: 6px 9px; border-radius: 6px; cursor: pointer; display: flex; align-items: center; justify-content: space-between; }',
      '.xdp-foot-btn:hover { background: var(--accent); color: #fff; }',
      '.xdp-foot-btn:disabled { opacity: .4; cursor: default; }',
      '.xdp-foot-btn:disabled:hover { background: transparent; color: var(--text-primary); }',
      '.xdp-status { padding: 10px 12px; font-size: 11.5px; color: var(--text-secondary); display: flex; align-items: center; justify-content: space-between; gap: 8px; }',
      '.xc-pop-item.sub-open { background: var(--bg-hover); }',
      '.xc-pop-item.sub-open:hover { background: var(--accent); color: #fff; }',
      '.xc-menu-group-hdr { font-size: 11px !important; font-weight: 500 !important; color: var(--text-secondary) !important; text-transform: none !important; letter-spacing: 0 !important; padding: 6px 9px 2px !important; }',
      '.xc-popover.xc-submenu { z-index: 2100; min-width: 235px; max-width: 380px; max-height: min(560px, calc(100vh - 60px)); overflow-y: auto; }',
      '.xc-popover.xc-submenu .xc-pop-item { padding-top: 4px; padding-bottom: 4px; }',
      '.xdp-modal-backdrop { position: fixed; inset: 0; z-index: 3000; background: rgba(0,0,0,.42); backdrop-filter: blur(4px); display: flex; align-items: center; justify-content: center; }',
      '.xdp-modal { width: 920px; max-width: 95vw; height: 650px; max-height: 90vh; background: var(--bg-editor); color: var(--text-primary); border: 1px solid var(--border-glass-strong); border-radius: 13px; box-shadow: var(--shadow-popover); display: flex; flex-direction: column; overflow: hidden; font-family: var(--font-ui); }',
      '.xdp-modal-head { flex: 0 0 auto; display: flex; align-items: center; justify-content: space-between; padding: 13px 16px 11px; border-bottom: 1px solid var(--border-subtle); }',
      '.xdp-modal-title { font-size: 14px; font-weight: 600; }',
      '.xdp-modal-sub { font-size: 11px; color: var(--text-muted); margin-top: 2px; }',
      '.xdp-modal-toolbar { flex: 0 0 auto; display: flex; align-items: center; gap: 8px; padding: 9px 14px; border-bottom: 1px solid var(--border-subtle); }',
      '.xdp-btn { border: 1px solid var(--border-subtle); background: var(--glass-recessed); color: var(--text-primary); border-radius: 6px; padding: 4px 10px; font-family: var(--font-ui); font-size: 11.5px; cursor: pointer; display: inline-flex; align-items: center; gap: 4px; }',
      '.xdp-btn:hover:not(:disabled) { background: var(--bg-hover); }',
      '.xdp-btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }',
      '.xdp-btn.primary:hover:not(:disabled) { background: var(--accent); filter: brightness(1.08); }',
      '.xdp-btn:disabled { opacity: .38; cursor: default; }',
      '.xdp-btn.sm { padding: 3px 8px; font-size: 11px; }',
      '.xdp-new-bar { flex: 0 0 auto; display: none; align-items: center; gap: 8px; padding: 9px 14px; border-bottom: 1px solid var(--border-subtle); background: var(--glass-recessed); flex-wrap: wrap; }',
      '.xdp-new-bar.open { display: flex; }',
      '.xdp-new-bar input, .xdp-new-bar select { height: 28px; border-radius: 6px; border: 1px solid var(--border-subtle); background: var(--bg-editor); color: var(--text-primary); padding: 0 8px; font-size: 12px; outline: none; }',
      '.xdp-modal-body { flex: 1 1 auto; min-height: 0; overflow: auto; }',
      '.xdp-table { width: 100%; border-collapse: collapse; font-size: 12px; }',
      '.xdp-table th { position: sticky; top: 0; z-index: 2; background: var(--bg-editor); color: var(--text-muted); font-weight: 600; font-size: 11px; text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border-subtle); }',
      '.xdp-table td { padding: 6px 10px; border-bottom: 1px solid var(--border-subtle); vertical-align: middle; }',
      '.xdp-table tbody tr:hover td { background: var(--bg-hover); }',
      '.xdp-table tbody tr.current td { background: rgba(10,132,255,.10); }',
      '.xdp-udid { font-family: var(--font-mono); font-size: 10.5px; color: var(--text-secondary); cursor: pointer; }',
      '.xdp-ops { display: flex; align-items: center; gap: 5px; flex-wrap: nowrap; }',
      '.xdp-pill { display: inline-flex; align-items: center; gap: 5px; font-size: 11px; color: var(--text-secondary); }',
    ].join('\n');
    document.head.appendChild(st);
  }

  function isPopoverOpen() {
    return !!(popEl && popEl.isConnected);
  }

  function closeDestinationPopover() {
    clearInterval(popTimer);
    popTimer = null;
    popFocusIdx = -1;
    if (popEl) {
      try { popEl.remove(); } catch (_) {}
      popEl = null;
    }
    const h = H();
    if (h && h.closePopover) h.closePopover();
  }

  function renderPopoverList() {
    if (!isPopoverOpen()) return;
    const scroll = popEl.querySelector('.xdp-scroll');
    const inp = popEl.querySelector('.xdp-filter');
    if (!scroll || !inp) return;
    const q = inp.value.trim();
    const groups = buildPopoverGroups(q);
    const curVal = (H() && H().state.selectedDest) || '';
    const ic = IC();

    let html = '';
    if (!q && !getDevices().length) {
      const usbNote = !catalog.loaded
        ? '正在扫描本机 USB 设备…'
        : '未检测到 USB 连接的 iPhone / iPad（接入设备后可一键编译签装）';
      html += `<div class="xdp-hdr">iOS Devices (USB)</div><div class="xdp-status" style="padding:6px 10px 8px"><span>${esc(usbNote)}</span></div>`;
    }
    if (!groups.length) {
      html += `<div class="xdp-status"><span>没有匹配「${esc(q)}」的 Run Destination</span></div>`;
    }
    for (const g of groups) {
      html += `<div class="xdp-hdr">${esc(g.title)}</div>`;
      for (const e of g.items) {
        const sel = e.value === curVal || (curVal === e.value);
        const prot = !!(e.sim && e.sim.protected);
        const right = e.device
          ? deviceRightBadges(e.device)
          : '<span class="xdp-tag">' + esc(e.archs || 'arm64') + '</span>';
        html += `<button type="button" class="xc-pop-item xdp-row${sel ? ' xdp-selected' : ''}${prot ? ' xdp-protected' : ''}" data-val="${esc(e.value)}" title="${esc(e.tip || e.label)}">` +
          `<span class="pop-check">${sel && ic.check ? ic.check(12) : ''}</span>` +
          `<span class="pop-ico">${iconHtml(e.icon, 13)}</span>` +
          `<span class="pop-main">${esc(e.label)}</span>` +
          right +
          `</button>`;
      }
    }
    const prevRows = Array.from(scroll.querySelectorAll('.xdp-row'));
    const prevFocusVal = (popFocusIdx >= 0 && prevRows[popFocusIdx]) ? prevRows[popFocusIdx].getAttribute('data-val') : null;
    scroll.innerHTML = html;
    const nextRows = Array.from(scroll.querySelectorAll('.xdp-row'));
    const nextIdx = prevFocusVal ? nextRows.findIndex((r) => r.getAttribute('data-val') === prevFocusVal) : -1;
    popFocusIdx = nextIdx;
    nextRows.forEach((r, i) => r.classList.toggle('xdp-focus', i === popFocusIdx));
  }

  function focusPopoverRow(delta) {
    if (!isPopoverOpen()) return;
    const rows = Array.from(popEl.querySelectorAll('.xdp-row'));
    if (!rows.length) return;
    popFocusIdx = delta === 0 ? 0 : (popFocusIdx < 0 ? (delta > 0 ? 0 : rows.length - 1) : (popFocusIdx + delta + rows.length) % rows.length);
    rows.forEach((r, i) => r.classList.toggle('xdp-focus', i === popFocusIdx));
    rows[popFocusIdx].scrollIntoView({ block: 'nearest' });
  }

  function entryByValue(val) {
    const d = allEntries();
    return d.devices.concat(d.build).find((e) => e.value === val) || null;
  }

  function findSchemeForSdk(sdk) {
    const h = H();
    const schemes = (h && h.state.workspace && h.state.workspace.schemes) || [];
    let sc = schemes.find((s) => s.sdk === sdk);
    if (!sc && sdk === 'iphoneos') sc = schemes.find((s) => /ios/i.test(s.name));
    if (!sc && sdk === 'iphonesimulator') sc = schemes.find((s) => /ios/i.test(s.name) && s.sdk !== 'iphoneos');
    return sc || null;
  }

  async function ensureBooted() {
    return { ok: false, error: '纯 Windows 本地模式不支持模拟器启动' };
  }

  function selectDestination(entryOrValue, opts) {
    opts = opts || {};
    const h = H();
    if (!h) return false;
    const entry = typeof entryOrValue === 'string' ? entryByValue(entryOrValue) : entryOrValue;
    if (!entry) return false;

    if (entry.kind === 'device') {
      const d = entry.device || findDevice(entry.udid) || {};
      const udid = entry.udid || d.udid;
      if (!udid) return false;
      const value = 'iphoneos|arm64|' + udid;
      h.state.selectedDest = value;
      h.state.selectedSimUdid = '';
      h.state.selectedDeviceUdid = udid;
      h.state.selectedDestMeta = {
        value,
        label: entry.capsuleLabel || entry.label,
        icon: entry.icon || ((d.is_pad || /^ipad/i.test(String(d.product_type || ''))) ? 'ipad' : 'iphone'),
        kind: 'device',
        udid,
        detail: entry.tip || '',
      };
      const sc = findSchemeForSdk('iphoneos');
      if (sc && h.state.workspace) h.state.selectedScheme = sc.name;
      h.state.selectedDbgMode = 'usb-ios-live';
      h.syncCapsuleUI();
      pushRecent(value);
      if (!opts.keepOpen) closeDestinationPopover();
      if (!opts.silent) {
        toast(`已选择真机：${entry.label}（${d.product_type || d.device_family || 'iOS'} ${d.os_label || ''}）`.trim());
        logLine(`[Device] Run Destination → ${entry.label} (${udid})`);
      }
      if (d.udid && d.status && d.status !== 'ready') {
        (h.apiPost ? h.apiPost('/api/ext/usb/action', { action: 'prepare', udid }) : Promise.resolve()).catch(() => {});
      }
      return true;
    }

    if (entry.kind !== 'build') return false;

    const sdk = entry.sdk || String(entry.value || '').split('|')[0] || 'iphoneos';
    h.state.selectedDest = entry.value;
    h.state.selectedSimUdid = '';
    h.state.selectedDeviceUdid = '';
    h.state.selectedDestMeta = {
      value: entry.value,
      label: entry.capsuleLabel || entry.label,
      icon: entry.icon || 'iphone',
      kind: entry.kind,
    };
    if (sdk === 'iphoneos') {
      const devs = getDevices();
      const pick = devs.length === 1 ? devs[0] : (devs.find((x) => x.ready) || devs[0] || null);
      if (pick && pick.udid) {
        return selectDestination(deviceEntry(pick), opts);
      }
      const sc = findSchemeForSdk('iphoneos');
      if (sc && h.state.workspace) h.state.selectedScheme = sc.name;
      h.state.selectedDbgMode = 'usb-ios-live';
    } else if (sdk === 'iphonesimulator') {
      const sc = findSchemeForSdk('iphonesimulator');
      if (sc && h.state.workspace) h.state.selectedScheme = sc.name;
      h.state.selectedDbgMode = 'local-lldb';
    }
    h.syncCapsuleUI();
    pushRecent(entry.value);
    if (!opts.keepOpen) closeDestinationPopover();
    toast('Run Destination: ' + (entry.capsuleLabel || entry.label) + (sdk === 'iphoneos' ? '（未连接 USB 真机时仅本地编译）' : ''));
    return true;
  }

  function getSelectedUdid() {
    return '';
  }

  function openDestinationPopover(anchorEl) {
    injectStyles();
    const h = H();
    if (h && h.activePopover === popEl && isPopoverOpen()) {
      closeDestinationPopover();
      return popEl;
    }
    closeDestinationPopover();
    popAnchor = anchorEl || document.getElementById('btn-dest-pick');

    popEl = document.createElement('div');
    popEl.className = 'xc-popover xc-dest-popover';
    popEl.id = 'xc-dest-popover';
    popEl.innerHTML =
      `<div class="xdp-filter-bar">` +
        `<div class="xdp-filter-box">` +
          svgWrap('<circle cx="7" cy="7" r="4.5" stroke="currentColor" stroke-width="1.4"/><path d="M10.5 10.5L14 14" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>', 13) +
          `<input class="xdp-filter" type="text" placeholder="Filter" autocomplete="off" spellcheck="false">` +
          `<button type="button" class="xdp-clear-btn" title="清空过滤">×</button>` +
        `</div>` +
        `<button type="button" class="xdp-icon-btn" data-role="refresh" title="刷新 Windows USB 设备列表">` +
          (IC().refresh ? IC().refresh(14) : svgWrap('<path d="M13 8a5 5 0 1 1-1.5-3.6" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/><path d="M12.5 2v2.6H10" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>', 14)) +
        `</button>` +
      `</div>` +
      `<div class="xdp-scroll"></div>` +
      `<div class="xdp-footer">` +
        `<button type="button" class="xdp-foot-btn" data-act="manage"><span>Manage Devices &amp; Signing…</span><span style="opacity:.55;font-size:10.5px">Ctrl+Shift+2</span></button>` +
        `<button type="button" class="xdp-foot-btn" data-act="clear-recent"><span>Clear Recent</span></button>` +
      `</div>`;

    popEl.addEventListener('click', (ev) => {
      ev.stopPropagation();
      const refreshBtn = ev.target.closest('[data-role="refresh"]');
      if (refreshBtn) {
        refreshBtn.classList.add('spinning');
        fetchCatalog(true).then(() => renderPopoverList()).finally(() => refreshBtn.classList.remove('spinning'));
        return;
      }
      const clearBtn = ev.target.closest('.xdp-clear-btn');
      if (clearBtn) {
        const inp = popEl.querySelector('.xdp-filter');
        inp.value = '';
        popEl.querySelector('.xdp-clear-btn').style.display = 'none';
        renderPopoverList();
        inp.focus();
        return;
      }
      const row = ev.target.closest('.xdp-row');
      if (row) {
        const e = entryByValue(row.getAttribute('data-val'));
        if (e) selectDestination(e);
        return;
      }
      const foot = ev.target.closest('.xdp-foot-btn');
      if (foot) {
        const act = foot.getAttribute('data-act');
        if (act === 'manage') {
          closeDestinationPopover();
          openManageModal();
        } else if (act === 'clear-recent') {
          clearRecent();
        }
      }
    });

    const inp = popEl.querySelector('.xdp-filter');
    inp.addEventListener('input', () => {
      popFocusIdx = -1;
      popEl.querySelector('.xdp-clear-btn').style.display = inp.value ? 'block' : 'none';
      renderPopoverList();
    });
    inp.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowDown') { e.preventDefault(); focusPopoverRow(1); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); focusPopoverRow(-1); }
      else if (e.key === 'Enter') {
        e.preventDefault();
        const rows = Array.from(popEl.querySelectorAll('.xdp-row'));
        const target = rows[popFocusIdx >= 0 ? popFocusIdx : 0];
        if (target) target.click();
      } else if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        closeDestinationPopover();
      }
    });

    document.body.appendChild(popEl);
    renderPopoverList();

    const rect = popAnchor ? popAnchor.getBoundingClientRect() : { left: 300, right: 360, bottom: 44 };
    const width = popEl.offsetWidth || 372;
    let left = rect.left;
    if (left + width > window.innerWidth - 8) left = Math.max(8, window.innerWidth - width - 8);
    if (left < 8) left = 8;
    const top = Math.min(rect.bottom + 5, window.innerHeight - 80);
    popEl.style.left = `${left}px`;
    popEl.style.top = `${top}px`;
    popEl.style.maxHeight = `${Math.max(240, window.innerHeight - top - 10)}px`;

    if (h && h.setActivePopover) h.setActivePopover(popEl);

    setTimeout(() => { if (isPopoverOpen()) inp.focus(); }, 20);
    popTimer = setInterval(() => {
      if (!isPopoverOpen() || document.hidden) return;
      fetchCatalog(false).then(() => renderPopoverList());
    }, 4000);
    fetchCatalog(true).then(() => { if (isPopoverOpen()) renderPopoverList(); });
    return popEl;
  }

  function getMenuItems() {
    const d = allEntries();
    const curVal = (H() && H().state.selectedDest) || '';
    const out = [];
    const mapEntry = (e) => {
      let sub = '';
      if (e.sim) {
        const tags = [];
        if (e.sim.duplicate_name) tags.push(String(e.sim.udid).slice(0, 8).toUpperCase());
        if (e.sim.protected) tags.push('受保护');
        else if (e.sim.busy_lane) tags.push('Lane');
        if (String(e.sim.state) === 'Booted') tags.push('已启动');
        sub = tags.join(' · ');
      } else if (e.device) {
        const d = e.device;
        const tags = [];
        if (d.product_type) tags.push(d.product_type);
        if (d.os_label) tags.push(d.os_label);
        tags.push(d.connection_type || 'USB');
        if (d.ready) tags.push('就绪');
        else if (d.status === 'preparing') tags.push('准备中');
        sub = tags.join(' · ');
      } else if (e.kind === 'build') sub = e.value.indexOf('iphonesimulator') === 0 ? 'iphonesimulator · 仅编译' : 'arm64 · Windows';
      return {
        label: e.label,
        sub,
        checked: e.value === curVal,
        iconHtml: iconHtml(e.icon, 13),
        action: () => selectDestination(e),
      };
    };
    const addGroup = (title, items) => {
      if (!items.length) return;
      out.push({ header: title });
      items.forEach((e) => out.push(mapEntry(e)));
    };
    addGroup('Recent', d.recent);
    if (out.length) out.push({ sep: true });
    if (d.devices.length) {
      addGroup('iOS Devices (USB)', d.devices);
      out.push({ sep: true });
    }
    addGroup('Build Targets (Windows)', d.build);
    out.push({ sep: true });
    out.push({ label: 'Manage Devices & Signing…', shortcut: 'Ctrl+Shift+2', action: () => openManageModal() });
    out.push({ label: 'Clear Recent', disabled: !getRecentValues().length, action: clearRecent });
    return out;
  }

  function isManageOpen() { return !!(modalEl && modalEl.isConnected); }

  function closeManageModal() {
    clearInterval(modalTimer);
    modalTimer = null;
    modalSignBarOpen = false;
    if (modalEl) {
      try { modalEl.remove(); } catch (_) {}
      modalEl = null;
    }
  }

  function renderManageTable() {
    if (!isManageOpen()) return;
    const curDevice = currentDeviceUdid();
    const devices = getDevices();
    const usbWrap = modalEl.querySelector('[data-role="usb-section"]');
    if (usbWrap) {
      const usbErr = (catalog.usb && catalog.usb.error) || '';
      if (!devices.length) {
        usbWrap.innerHTML =
          `<div class="xdp-hdr" style="padding:9px 12px 3px;font-size:11.5px">iOS 真机 (Windows USB 直连)</div>` +
          `<div class="xdp-status"><span>${esc(usbErr || '当前未检测到 USB 连接的 iPhone / iPad（插入并解锁、信任此电脑后会自动出现在这里）')}</span></div>`;
      } else {
        const rows = devices.map((d) => {
          const udid = String(d.udid || '');
          const isCur = udid === curDevice;
          const ready = !!d.ready;
          const preparing = d.status === 'preparing';
          const statusText = ready ? '已连接 · 就绪' : (preparing ? '准备中…' : (d.status === 'needs_setup' ? '待准备' : '已连接'));
          const dot = ready
            ? '<span class="xdp-dot" title="DDI / RSD 隧道就绪"></span>'
            : `<span style="width:7px;height:7px;border-radius:50%;background:${preparing ? '#ffd60a' : 'var(--text-muted)'};opacity:${preparing ? '.95' : '.45'};display:inline-block"></span>`;
          const model = esc(d.model_label || d.product_type || d.device_family || 'iOS Device');
          const os = esc(d.os_label || ('iOS ' + (d.product_version || '')));
          return `<tr class="${isCur ? 'current' : ''}" data-kind="device" data-udid="${esc(udid)}">` +
            `<td><span class="xdp-pill">${dot}${esc(statusText)}</span></td>` +
            `<td style="font-weight:${isCur ? '600' : '400'}">${esc(d.name || model)} <span class="xdp-tag">${esc(d.connection_type || 'USB')}</span></td>` +
            `<td>${os}</td>` +
            `<td style="color:var(--text-secondary)">${model}</td>` +
            `<td><span class="xdp-udid" data-act="copy" title="点击复制 UDID">${esc(udid)}</span></td>` +
            `<td><div class="xdp-ops">` +
              `<button type="button" class="xdp-btn sm primary" data-act="connect" title="设为 Run Destination（编译并安装到此真机）">选择</button>` +
              `<button type="button" class="xdp-btn sm" data-act="prepare" ${ready || preparing ? 'disabled' : ''} title="配对 / 挂载 DDI / 测试 RSD 隧道">准备</button>` +
              `<button type="button" class="xdp-btn sm" data-act="shot" title="抓取当前真机屏幕">截屏</button>` +
            `</div></td>` +
          `</tr>`;
        }).join('');
        usbWrap.innerHTML =
          `<div class="xdp-hdr" style="padding:9px 12px 3px;font-size:11.5px">iOS 真机 (Windows USB 直连)</div>` +
          `<table class="xdp-table"><thead><tr><th style="width:120px">状态</th><th>名称</th><th style="width:105px">系统</th><th style="width:145px">型号</th><th style="width:255px">UDID</th><th style="width:190px">操作</th></tr></thead><tbody>${rows}</tbody></table>`;
      }
    }
    const summary = modalEl.querySelector('[data-role="summary"]');
    if (summary) {
      const readyCnt = devices.filter((d) => d && d.ready).length;
      summary.textContent = `已连接 USB 真机 ${devices.length} 台（就绪 ${readyCnt} 台）· 纯 Windows 本地模式`;
    }
  }

  function openManageModal() {
    injectStyles();
    if (isManageOpen()) return modalEl;
    closePopoverIfAny();

    modalEl = document.createElement('div');
    modalEl.className = 'xdp-modal-backdrop';
    modalEl.id = 'xc-devices-simulators-modal';
    modalEl.innerHTML =
      `<div class="xdp-modal" role="dialog" aria-label="Devices and Signing">` +
        `<div class="xdp-modal-head">` +
          `<div><div class="xdp-modal-title">Devices &amp; Signing (Windows USB)</div>` +
          `<div class="xdp-modal-sub">Windows 本地 USB 真机管理与签名配置 · 选择真机即设为 Run Destination</div></div>` +
          `<button type="button" class="xdp-btn" data-mact="close" style="font-size:15px;line-height:1;padding:4px 9px">×</button>` +
        `</div>` +
        `<div class="xdp-modal-toolbar">` +
          `<button type="button" class="xdp-btn primary" data-mact="toggle-sign" title="配置免费 Apple ID (plumesign) 或开发证书 .p12 与 .mobileprovision">iOS 签名配置…</button>` +
          `<button type="button" class="xdp-btn" data-mact="refresh">刷新 USB 设备</button>` +
          `<span style="flex:1"></span>` +
          `<span data-role="summary" style="font-size:11px;color:var(--text-muted)"></span>` +
        `</div>` +
        `<div class="xdp-new-bar xdp-sign-bar" style="flex-direction:column;align-items:stretch;gap:8px">` +
          `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap" data-role="apple-login-row">` +
            `<span style="font-size:11.5px;font-weight:600;color:var(--text-primary)">免费 Apple ID (plumesign · 0元)</span>` +
            `<span data-role="apple-sign-status" style="font-size:11px;color:var(--text-muted)">正在检查登录状态…</span>` +
            `<span style="flex:1"></span>` +
            `<button type="button" class="xdp-btn sm" data-mact="apple-logout" style="display:none">注销账号</button>` +
          `</div>` +
          `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap" data-role="apple-cred-row">` +
            `<input type="email" name="apple_email" placeholder="Apple ID 邮箱（免费个人账号即可）" style="width:225px" autocomplete="username">` +
            `<input type="password" name="apple_password" placeholder="Apple ID 密码（不落盘）" style="width:165px" autocomplete="current-password">` +
            `<button type="button" class="xdp-btn primary" data-mact="apple-login">登录 Apple ID</button>` +
          `</div>` +
          `<div style="display:none;align-items:center;gap:6px;flex-wrap:wrap" data-role="apple-2fa-row">` +
            `<input type="text" name="apple_2fa" placeholder="输入 6 位 Apple 双重认证验证码" maxlength="12" style="width:210px" autocomplete="one-time-code">` +
            `<button type="button" class="xdp-btn primary" data-mact="apple-2fa-submit">提交验证码</button>` +
            `<button type="button" class="xdp-btn" data-mact="apple-2fa-sms" style="display:none">改发短信 (SMS)</button>` +
            `<button type="button" class="xdp-btn" data-mact="apple-2fa-cancel">取消</button>` +
            `<span data-role="apple-2fa-hint" style="font-size:11px;color:var(--text-muted)"></span>` +
          `</div>` +
          `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;padding-top:6px;border-top:1px solid var(--border-subtle,rgba(255,255,255,.08))">` +
            `<span style="font-size:11px;color:var(--text-muted)">或手动 P12：</span>` +
            `<input type="file" name="sign_p12" accept=".p12,.pfx" title="Apple 开发证书 P12" style="width:175px">` +
            `<input type="file" name="sign_profile" accept=".mobileprovision,.provisionprofile" title="开发描述文件" style="width:210px">` +
            `<input type="password" name="sign_password" placeholder="P12 密码" style="width:105px" autocomplete="off">` +
            `<input type="text" name="sign_bundle_id" placeholder="Bundle ID（可选）" style="width:165px">` +
            `<button type="button" class="xdp-btn" data-mact="save-sign">保存并校验</button>` +
            `<span data-role="sign-status" style="font-size:11px;color:var(--text-muted)"></span>` +
          `</div>` +
        `</div>` +
        `<div class="xdp-modal-body"><div data-role="usb-section"></div></div>` +
      `</div>`;

    let appleLoginSessionId = '';
    const refreshAppleSignStatus = () => {
      if (!isManageOpen()) return;
      const stEl = modalEl.querySelector('[data-role="apple-sign-status"]');
      const credRow = modalEl.querySelector('[data-role="apple-cred-row"]');
      const tfaRow = modalEl.querySelector('[data-role="apple-2fa-row"]');
      const outBtn = modalEl.querySelector('[data-mact="apple-logout"]');
      if (!stEl) return;
      fetch('/api/ext/sign/apple/status')
        .then((r) => r.json())
        .then((d) => {
          if (!isManageOpen()) return;
          if (d && d.logged_in) {
            stEl.style.color = '#30d158';
            stEl.textContent = `已登录 · ${d.selected_email}${d.team_id ? ' (Team ' + d.team_id + ')' : ''} · 选真机点 Run 自动注册 UDID 并续签 7 天签名`;
            if (credRow) credRow.style.display = 'none';
            if (tfaRow) tfaRow.style.display = 'none';
            if (outBtn) outBtn.style.display = '';
          } else if (d && d.installed) {
            stEl.style.color = 'var(--text-muted)';
            stEl.textContent = '未登录 · 首次登录缓存本地会话，后续选 iPad 点 Run 一键自动签名续签';
            if (credRow) credRow.style.display = 'flex';
            if (outBtn) outBtn.style.display = 'none';
          } else {
            stEl.style.color = '#ff9f0a';
            stEl.textContent = '未检测到 plumesign.exe（需放置在 toolchain/plumesign/）';
            if (credRow) credRow.style.display = 'none';
            if (outBtn) outBtn.style.display = 'none';
          }
        })
        .catch(() => {
          if (stEl) stEl.textContent = '无法读取 plumesign 状态';
        });
    };

    modalEl.addEventListener('click', (ev) => {
      if (ev.target === modalEl) { closeManageModal(); return; }
      ev.stopPropagation();
      const btn = ev.target.closest('[data-act], [data-mact]');
      if (!btn || btn.disabled) return;
      const mact = btn.getAttribute('data-mact');
      if (mact) {
        if (mact === 'close') closeManageModal();
        else if (mact === 'refresh') {
          btn.disabled = true;
          fetchCatalog(true).then(() => { renderManageTable(); refreshAppleSignStatus(); }).finally(() => { btn.disabled = false; });
        } else if (mact === 'toggle-sign') {
          modalSignBarOpen = !modalSignBarOpen;
          modalEl.querySelector('.xdp-sign-bar').classList.toggle('open', modalSignBarOpen);
          if (modalSignBarOpen) refreshAppleSignStatus();
        } else if (mact === 'apple-login') {
          const emEl = modalEl.querySelector('input[name="apple_email"]');
          const pwEl = modalEl.querySelector('input[name="apple_password"]');
          const stEl = modalEl.querySelector('[data-role="apple-sign-status"]');
          const tfaRow = modalEl.querySelector('[data-role="apple-2fa-row"]');
          const tfaHint = modalEl.querySelector('[data-role="apple-2fa-hint"]');
          const smsBtn = modalEl.querySelector('[data-mact="apple-2fa-sms"]');
          const email = (emEl && emEl.value || '').trim();
          const password = (pwEl && pwEl.value) || '';
          if (!email || !password) { toast('请填写 Apple ID 邮箱和密码'); return; }
          btn.disabled = true;
          if (stEl) { stEl.style.color = 'var(--text-muted)'; stEl.textContent = '正在连接 Apple 认证服务（Anisette）…'; }
          H().apiPost('/api/ext/sign/apple/login/start', { email, password }).then((r) => {
            btn.disabled = false;
            if (pwEl) pwEl.value = '';
            if (r && r.state === 'succeeded') {
              appleLoginSessionId = '';
              toast('免费 Apple ID 登录成功，真机一键签名已就绪');
              refreshAppleSignStatus();
              fetchCatalog(true).then(() => renderManageTable());
            } else if (r && r.state === 'awaiting_2fa') {
              appleLoginSessionId = r.session_id || '';
              if (stEl) { stEl.style.color = '#ffd60a'; stEl.textContent = '等待双重认证 (2FA) 验证码…'; }
              if (tfaRow) tfaRow.style.display = 'flex';
              if (tfaHint) tfaHint.textContent = r.prompt || '请输入受信任设备收到的 6 位验证码';
              if (smsBtn) smsBtn.style.display = r.can_sms ? '' : 'none';
              const codeEl = modalEl.querySelector('input[name="apple_2fa"]');
              if (codeEl) { codeEl.value = ''; codeEl.focus(); }
            } else {
              const msg = (r && r.error) || 'Apple ID 登录失败';
              if (stEl) { stEl.style.color = '#ff453a'; stEl.textContent = msg; }
              toast(msg);
            }
          }).catch((e) => {
            btn.disabled = false;
            const msg = String((e && e.message) || e);
            if (stEl) { stEl.style.color = '#ff453a'; stEl.textContent = msg; }
            toast('登录异常：' + msg);
          });
        } else if (mact === 'apple-2fa-submit' || mact === 'apple-2fa-sms') {
          const codeEl = modalEl.querySelector('input[name="apple_2fa"]');
          const stEl = modalEl.querySelector('[data-role="apple-sign-status"]');
          const tfaHint = modalEl.querySelector('[data-role="apple-2fa-hint"]');
          const code = mact === 'apple-2fa-sms' ? 'sms' : ((codeEl && codeEl.value) || '').trim();
          if (!appleLoginSessionId) { toast('登录会话已过期，请重新点击登录'); return; }
          if (!code) { toast('请输入 6 位验证码'); return; }
          btn.disabled = true;
          if (stEl) { stEl.style.color = 'var(--text-muted)'; stEl.textContent = code === 'sms' ? '正在请求短信验证码…' : '正在校验 2FA 验证码…'; }
          H().apiPost('/api/ext/sign/apple/login/code', { session_id: appleLoginSessionId, code }).then((r) => {
            btn.disabled = false;
            if (r && r.state === 'succeeded') {
              appleLoginSessionId = '';
              toast('免费 Apple ID 登录成功！现在可直接选 iPad 点 Run 编译签装');
              refreshAppleSignStatus();
              fetchCatalog(true).then(() => renderManageTable());
            } else if (r && r.state === 'awaiting_2fa') {
              if (tfaHint) tfaHint.textContent = r.prompt || '请输入短信收到的 6 位验证码';
              if (codeEl) { codeEl.value = ''; codeEl.focus(); }
            } else {
              appleLoginSessionId = '';
              const msg = (r && r.error) || '验证码校验失败';
              if (stEl) { stEl.style.color = '#ff453a'; stEl.textContent = msg; }
              toast(msg);
            }
          }).catch((e) => {
            btn.disabled = false;
            toast('提交验证码失败：' + ((e && e.message) || e));
          });
        } else if (mact === 'apple-2fa-cancel') {
          const tfaRow = modalEl.querySelector('[data-role="apple-2fa-row"]');
          if (tfaRow) tfaRow.style.display = 'none';
          if (appleLoginSessionId) {
            H().apiPost('/api/ext/sign/apple/login/cancel', { session_id: appleLoginSessionId }).catch(() => {});
            appleLoginSessionId = '';
          }
          refreshAppleSignStatus();
        } else if (mact === 'apple-logout') {
          btn.disabled = true;
          H().apiPost('/api/ext/sign/apple/logout', {}).then(() => {
            btn.disabled = false;
            toast('已注销 plumesign 免费 Apple ID');
            refreshAppleSignStatus();
            fetchCatalog(true).then(() => renderManageTable());
          }).catch((e) => {
            btn.disabled = false;
            toast('注销失败：' + ((e && e.message) || e));
          });
        } else if (mact === 'save-sign') {
          const p12El = modalEl.querySelector('input[name="sign_p12"]');
          const prEl = modalEl.querySelector('input[name="sign_profile"]');
          const pwEl = modalEl.querySelector('input[name="sign_password"]');
          const bidEl = modalEl.querySelector('input[name="sign_bundle_id"]');
          const stEl = modalEl.querySelector('[data-role="sign-status"]');
          if (!p12El || !prEl) return;
          if (!p12El.files || !p12El.files[0]) {
            if (stEl) stEl.textContent = '请选择 .p12 证书文件';
            toast('请选择 Apple 开发证书 .p12 文件');
            return;
          }
          const toB64 = (file) => new Promise((resolve, reject) => {
            const fr = new FileReader();
            fr.onload = () => {
              const s = String(fr.result || '');
              resolve(s.includes(',') ? s.split(',')[1] : s);
            };
            fr.onerror = () => reject(new Error('读取文件失败'));
            fr.readAsDataURL(file);
          });
          btn.disabled = true;
          if (stEl) stEl.textContent = '正在保存并校验…';
          (async () => {
            const body = {
              p12_base64: await toB64(p12El.files[0]),
              p12_filename: p12El.files[0].name,
            };
            if (prEl.files && prEl.files[0]) {
              body.mobileprovision_base64 = await toB64(prEl.files[0]);
              body.mobileprovision_filename = prEl.files[0].name;
            }
            if (pwEl && pwEl.value) body.p12_password = pwEl.value;
            if (bidEl && bidEl.value.trim()) body.bundle_id = bidEl.value.trim();
            const curDev = getDevices()[0];
            if (curDev && curDev.udid) body.udid = curDev.udid;
            const r = await H().apiPost('/api/ext/sign/ios/save', body);
            btn.disabled = false;
            if (r && r.ok) {
              if (stEl) stEl.textContent = `签名可用：Team ${r.team_id} · ${r.profile_name || 'profile'}`;
              toast(`iOS 签名已保存并校验通过（Team ${r.team_id}）`);
              if (pwEl) pwEl.value = '';
              fetchCatalog(true).then(() => renderManageTable());
            } else {
              const msg = (r && (r.error || r.hint)) || '校验失败';
              if (stEl) stEl.textContent = msg;
              toast('签名校验失败：' + msg);
            }
          })().catch((e) => {
            btn.disabled = false;
            if (stEl) stEl.textContent = String((e && e.message) || e);
            toast('保存签名失败：' + ((e && e.message) || e));
          });
        }
        return;
      }
      const act = btn.getAttribute('data-act');
      const tr = btn.closest('tr[data-udid]');
      const udid = tr && tr.getAttribute('data-udid');
      const rowKind = tr && tr.getAttribute('data-kind');
      if (rowKind === 'device') {
        const d = findDevice(udid);
        if (!d) return;
        if (act === 'copy') {
          try { navigator.clipboard.writeText(udid); } catch (_) {}
          toast('已复制 UDID ' + udid);
          return;
        }
        if (act === 'connect') {
          closeManageModal();
          selectDestination(deviceEntry(d));
          return;
        }
        if (act === 'prepare') {
          btn.disabled = true;
          toast(`正在准备 ${d.name || 'iOS 设备'}（配对 / DDI / RSD 隧道）…`);
          H().apiPost('/api/ext/usb/action', { action: 'prepare', udid }).then((r) => {
            if (r && r.ok) toast(`${d.name || '设备'} 已准备就绪`);
            else toast(`${d.name || '设备'} 准备失败：` + ((r && (r.error || ((r.prepare || {}).hint))) || '未知错误'));
            return fetchCatalog(true);
          }).then(() => { if (isManageOpen()) renderManageTable(); }).catch((e) => {
            toast('操作异常：' + ((e && e.message) || e));
            btn.disabled = false;
          });
          return;
        }
        if (act === 'shot') {
          btn.disabled = true;
          toast(`正在截取 ${d.name || '设备'} 屏幕…`);
          H().apiPost('/api/ext/usb/action', { action: 'screenshot', udid }).then((r) => {
            const cli = (r && r.cli) || {};
            const dr = cli.device_result || {};
            const data = (dr && dr.data) || {};
            const p = data.path || r.path || '';
            if (r && r.ok && p) {
              toast('截屏已保存：' + p);
              logLine(`[Device] Screenshot: ${p}`);
              try { window.open('/api/raw-file?path=' + encodeURIComponent(p), '_blank'); } catch (_) {}
            } else {
              toast('截屏失败：' + ((r && r.error) || (dr && dr.error) || '无返回路径'));
            }
          }).finally(() => { btn.disabled = false; });
          return;
        }
        return;
      }
    });

    document.body.appendChild(modalEl);
    fetchCatalog(true).then(() => renderManageTable());
    renderManageTable();
    modalTimer = setInterval(() => {
      if (!isManageOpen() || document.hidden) return;
      fetchCatalog(true).then(() => renderManageTable());
    }, 3000);
    return modalEl;
  }

  function closePopoverIfAny() {
    const h = H();
    if (h && h.closePopover) h.closePopover();
  }

  function handleEscape() {
    if (isManageOpen()) { closeManageModal(); return true; }
    if (isPopoverOpen()) { closeDestinationPopover(); return true; }
    return false;
  }

  let _knownDeviceUdids = null;

  function currentDeviceUdid() {
    const h = H();
    if (!h) return '';
    const parts = String(h.state.selectedDest || '').split('|');
    if (parts[0] === 'iphoneos' && parts[2]) return parts[2];
    return h.state.selectedDeviceUdid || '';
  }

  function reconcileDeviceSelection() {
    const h = H();
    if (!h || !h.state) return;
    const raw = String(h.state.selectedDest || '');
    const parts = raw.split('|');
    const devices = getDevices();
    if (parts[0] !== 'iphoneos') return;
    const curUdid = parts[2] || '';
    if (curUdid) {
      const d = findDevice(curUdid);
      if (!d) {
        if (devices.length) {
          const pick = devices.find((x) => x.ready) || devices[0];
          const value = 'iphoneos|arm64|' + pick.udid;
          h.state.selectedDest = value;
          h.state.selectedDeviceUdid = pick.udid;
          h.state.selectedDestMeta = {
            value,
            label: pick.name || 'iOS Device',
            icon: (pick.is_pad || /^ipad/i.test(String(pick.product_type || ''))) ? 'ipad' : 'iphone',
            kind: 'device',
            udid: pick.udid,
            detail: `${pick.product_type || ''} ${pick.os_label || ''}`.trim(),
          };
          h.syncCapsuleUI();
          pushRecent(value);
          toast(`已选真机已断开，切换到 ${pick.name || pick.udid}`);
        } else {
          h.state.selectedDest = 'iphoneos|arm64';
          h.state.selectedDestMeta = null;
          h.state.selectedDeviceUdid = '';
          h.syncCapsuleUI();
          toast('已选 iOS 真机已断开，恢复为 Any iOS Device (arm64)');
        }
        return;
      }
      const value = 'iphoneos|arm64|' + d.udid;
      h.state.selectedDest = value;
      h.state.selectedDeviceUdid = d.udid;
      h.state.selectedDestMeta = {
        value,
        label: d.name || 'iOS Device',
        icon: (d.is_pad || /^ipad/i.test(String(d.product_type || ''))) ? 'ipad' : 'iphone',
        kind: 'device',
        udid: d.udid,
        detail: `${d.product_type || ''} ${d.os_label || ''}`.trim(),
      };
      h.syncCapsuleUI();
      return;
    }
    if (devices.length === 1 && devices[0].udid) {
      const d = devices[0];
      const value = 'iphoneos|arm64|' + d.udid;
      h.state.selectedDest = value;
      h.state.selectedDeviceUdid = d.udid;
      h.state.selectedDestMeta = {
        value,
        label: d.name || 'iOS Device',
        icon: (d.is_pad || /^ipad/i.test(String(d.product_type || ''))) ? 'ipad' : 'iphone',
        kind: 'device',
        udid: d.udid,
        detail: `${d.product_type || ''} ${d.os_label || ''}`.trim(),
      };
      h.syncCapsuleUI();
    }
  }

  function applyDevices(devices) {
    const arr = Array.isArray(devices) ? devices : [];
    catalog.devices = arr;
    catalog.usb = Object.assign({}, catalog.usb || {}, { ok: true, count: arr.length, ts: Date.now() / 1000 });
    catalog.loaded = true;
    window.__XCSimCatalog = catalog;
    window.__XCUsbDevices = arr;
    const nextSet = new Set(arr.map((d) => String((d && d.udid) || '').toUpperCase()).filter(Boolean));
    if (_knownDeviceUdids === null) {
      _knownDeviceUdids = nextSet;
    } else {
      arr.forEach((d) => {
        const up = String((d && d.udid) || '').toUpperCase();
        if (up && !_knownDeviceUdids.has(up)) {
          toast(`检测到 iOS 真机：${d.name || d.model_label || up.slice(0, 8)}（${d.product_type || ''} ${d.os_label || ''}），已加入 Run Destination`.trim());
          logLine(`[Device] Connected: ${d.name || ''} (${d.udid})`);
        }
      });
      _knownDeviceUdids = nextSet;
    }
    reconcileDeviceSelection();
    if (isPopoverOpen()) renderPopoverList();
    if (isManageOpen()) renderManageTable();
    return catalog;
  }

  function syncInitialSelection() {
    const h = H();
    if (!h) return;

    let savedLast = '';
    try {
      const last = JSON.parse(localStorage.getItem(LS_LAST) || 'null');
      if (last && last.value) savedLast = String(last.value);
    } catch (_) {}
    if (!isValidDestValue(savedLast)) {
      savedLast = '';
      try { localStorage.removeItem(LS_LAST); } catch (_) {}
    }

    if (savedLast.indexOf('iphoneos|arm64|') === 0) {
      const udid = savedLast.split('|')[2] || '';
      const dev = findDevice(udid);
      if (dev) {
        selectDestination(deviceEntry(dev), { keepOpen: true, silent: true });
        return;
      }
    }
    if (savedLast === 'iphonesimulator|arm64') {
      const e = entryByValue('iphonesimulator|arm64');
      if (e) selectDestination(e, { keepOpen: true, silent: true });
      return;
    }
    const devs = getDevices();
    const pick = devs.find((d) => d && d.ready && d.udid) || (devs.find((d) => d && d.udid) || null);
    if (pick) {
      selectDestination(deviceEntry(pick), { keepOpen: true, silent: true });
      return;
    }
    const anyIos = entryByValue('iphoneos|arm64');
    if (anyIos) {
      h.state.selectedDest = 'iphoneos|arm64';
      h.state.selectedDeviceUdid = '';
      h.state.selectedSimUdid = '';
      h.state.selectedDestMeta = null;
      h.syncCapsuleUI();
    }
  }

  function init() {
    injectStyles();
    fetchCatalog(false).then(() => {
      syncInitialSelection();
    });
    setInterval(() => {
      if (document.hidden || isPopoverOpen() || isManageOpen()) return;
      fetchCatalog(false).catch(() => {});
    }, 6000);
    window.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      if (isManageOpen()) {
        e.preventDefault();
        e.stopPropagation();
        closeManageModal();
      } else if (isPopoverOpen()) {
        e.preventDefault();
        e.stopPropagation();
        closeDestinationPopover();
      }
    }, true);

    document.getElementById('btn-dest-pick')?.addEventListener('contextmenu', (e) => {
      e.preventDefault();
      openManageModal();
    });
  }

  window.XCDestPicker = {
    fetchCatalog,
    openDestinationPopover,
    closeDestinationPopover,
    openManageModal,
    closeManageModal,
    handleEscape,
    getMenuItems,
    getSelectedUdid,
    getSelectedDeviceUdid: currentDeviceUdid,
    getDevices,
    findDevice,
    deviceEntry,
    applyDevices,
    selectDestination,
    ensureBooted,
    getCatalog: () => catalog,
    isPopoverOpen,
    isManageOpen,
    init,
  };

  if (window.__XCReady && typeof window.__XCReady.then === 'function') {
    window.__XCReady.then(() => init()).catch(() => init());
  } else {
    setTimeout(init, 900);
  }
})();
