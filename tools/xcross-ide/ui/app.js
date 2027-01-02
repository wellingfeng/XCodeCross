/**
 * XCodeCross IDE Frontend Controller — Xcode 26.6 Liquid Glass Edition
 * Full Xcode workflow: Project Navigator (strict chevron vs selection behavior),
 * Multi-tab Monaco Editor with Jump Bar history, Liquid Glass Popover Menus,
 * Resizable Split Panes, Real Build/Clean/Run, Live LLDB Debugger & Profiler Viewer.
 */
(function () {
  const ICONS = window.XC_ICONS;
  const renderFileIcon = window.renderFileIcon;

  const DESTINATIONS = [
    { value: 'iphoneos|arm64', label: 'Any iOS Device (arm64)', sub: 'arm64 · Windows 本地交叉编译 / USB 真机', icon: 'iphone' },
    { value: 'iphonesimulator|arm64', label: 'iOS Sim App (arm64 · 仅编译)', sub: 'iphonesimulator · 仅本地交叉编译 .app，不运行模拟器', icon: 'iphone' },
  ];

  const DBG_MODES = [
    { value: 'local-lldb', label: 'Windows 本地 LLDB', sub: '本机符号/断点 (lldb.exe)' },
    { value: 'usb-ios-live', label: 'USB iOS 真机 LLDB', sub: 'Windows USB 直连真机调试' },
  ];

  const state = {
    workspace: null,
    profiler: null,
    recent: [],
    doctor: null,
    build: { status: 'idle', diagnostics: [], reports: [] },
    debug: { status: 'idle', breakpoints: [], threads: [], frames: [], variables: [], registers: [] },
    gitChanges: [],
    activeNav: 'project',
    activeInsp: 'file',
    activeDbgPane: 'vars',
    theme: 'xcode-dark',
    minimapEnabled: true,
    wordWrap: false,
    windowMaximized: false,
    selectedScheme: '',
    selectedDest: 'iphoneos|arm64',
    selectedSimUdid: '',
    selectedDeviceUdid: '',
    selectedDestMeta: null,
    selectedConfig: 'Debug',
    selectedDbgMode: 'local-lldb',
    expandedGroups: new Set(),
    selectedTreeId: null,
    tabs: [],
    activeTabId: null,
    tabHistory: [],
    tabHistoryIdx: -1,
    selectedProjectTarget: null,
    selectedProjectTab: 'general',
    projectSettingsFilter: '',
    searchQuery: '',
    searchResults: [],
  };

  let monacoReady = false;
  let editor = null;
  let editorModels = new Map();
  let breakpointDecorations = [];
  let execDecorations = [];
  let suppressModelChange = false;
  let activePopover = null;
  let activeMenuKey = null;
  let toastTimer = null;

  const $ = (id) => document.getElementById(id);

  // ---- Native Frameless Desktop Host IPC Bridge ----
  function ipcSend(msg) {
    try {
      if (
        document.documentElement.classList.contains('xc-frameless') &&
        window.ipc &&
        typeof window.ipc.postMessage === 'function'
      ) {
        window.ipc.postMessage(String(msg));
        return true;
      }
    } catch (_) {}
    return false;
  }

  window.__xcSyncWindowState = function (info) {
    if (!info) return;
    if (typeof info.focused === 'boolean') {
      document.documentElement.classList.toggle('window-unfocused', !info.focused);
    }
    if (typeof info.maximized === 'boolean') {
      state.windowMaximized = info.maximized;
      document.documentElement.classList.toggle('window-maximized', info.maximized);
      const btnMax = $('btn-win-max');
      if (btnMax) btnMax.title = info.maximized ? '还原窗口' : '最大化窗口';
    }
  };

  // ---- API & Helpers ----
  async function apiGet(url) {
    const r = await fetch(url);
    return r.json();
  }
  async function apiPost(url, body) {
    const r = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    return r.json();
  }
  function escHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  function showToast(msg) {
    const t = $('xc-toast');
    t.innerHTML = `${ICONS.check(13)}<span>${escHtml(msg)}</span>`;
    t.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.remove('show'), 2100);
  }
  function appendConsole(text, cls = '') {
    const out = $('console-output');
    const span = document.createElement('span');
    if (cls) span.className = cls;
    span.textContent = text;
    out.appendChild(span);
    out.scrollTop = out.scrollHeight;
  }

  // ---- Inject Crisp SF Symbols SVG Icons into Static Shell ----
  function mountStaticIcons() {
    if ($('menubar-brand-ico')) $('menubar-brand-ico').innerHTML = ICONS.blueprint(15);
    $('btn-toggle-nav').innerHTML = ICONS.sidebarLeft(15);
    $('btn-reveal-nav').innerHTML = ICONS.sidebarLeft(15);
    $('btn-build').innerHTML = ICONS.hammer(14);
    $('btn-clean').innerHTML = ICONS.clean(14);
    $('btn-stop').innerHTML = ICONS.stop(12);
    $('btn-run').innerHTML = ICONS.play(13);
    $('project-badge-ico').innerHTML = ICONS.blueprint(16);
    $('ico-scheme').innerHTML = ICONS.blueprint(13);
    $('ico-cap-chev').innerHTML = ICONS.chevronRight(11);
    $('ico-dest').innerHTML = ICONS.iphone(14);

    $('btn-open').innerHTML = ICONS.folderOpen(15);
    $('btn-theme').innerHTML = ICONS.themeHalf(15);
    $('btn-toggle-debug').innerHTML = ICONS.panelBottom(15);
    $('btn-toggle-insp').innerHTML = ICONS.sidebarRight(15);

    const navIconMap = {
      project: ICONS.navProject(14),
      git: ICONS.navGit(14),
      find: ICONS.navFind(14),
      issues: ICONS.navIssues(14),
      debug: ICONS.navDebug(14),
      breakpoints: ICONS.navBreakpoints(14),
      reports: ICONS.navReports(14),
      profiler: ICONS.navProfiler(14),
    };
    $('nav-tab-bar').querySelectorAll('.nav-tab').forEach((btn) => {
      const badge = btn.querySelector('.nav-badge-count');
      btn.innerHTML = navIconMap[btn.dataset.nav] || '';
      if (badge) btn.appendChild(badge);
    });

    const inspIconMap = {
      file: ICONS.inspFile(14),
      symbols: ICONS.inspSymbols(14),
      toolchain: ICONS.inspToolchain(14),
    };
    $('insp-tab-bar').querySelectorAll('.nav-tab').forEach((btn) => {
      btn.innerHTML = inspIconMap[btn.dataset.insp] || '';
    });

    $('btn-new-file').innerHTML = ICONS.plus(14);
    $('nav-filter-ico').innerHTML = ICONS.navFind(12);
    $('btn-filter-clear').innerHTML = ICONS.close(11);

    $('btn-nav-back').innerHTML = ICONS.chevronLeft(12);
    $('btn-nav-fwd').innerHTML = ICONS.chevronRight(12);
    $('jump-grid-ico').innerHTML = ICONS.grid2x2(13);
    $('ico-jump-chev').innerHTML = ICONS.chevronDown(11);
    $('btn-save').innerHTML = ICONS.save(13);
    $('btn-minimap').innerHTML = ICONS.minimap(14);

    $('ico-dbg-chev').innerHTML = ICONS.chevronDown(11);
    $('btn-dbg-start').innerHTML = ICONS.debugRun(14);
    $('btn-dbg-cont').innerHTML = ICONS.dbgContinue(13);
    $('btn-dbg-pause').innerHTML = ICONS.dbgPause(13);
    $('btn-dbg-over').innerHTML = ICONS.dbgStepOver(14);
    $('btn-dbg-into').innerHTML = ICONS.dbgStepInto(14);
    $('btn-dbg-out').innerHTML = ICONS.dbgStepOut(14);
    $('btn-dbg-stop').innerHTML = ICONS.stop(12);
    $('btn-clear-console').innerHTML = ICONS.trash(13);

    $('btn-close-open').innerHTML = ICONS.close(13);
    $('btn-close-input').innerHTML = ICONS.close(13);
    if ($('btn-close-info')) $('btn-close-info').innerHTML = ICONS.close(13);
  }

  // ---- Custom Frosted Glass Popover Menu ----
  function closePopover() {
    if (activePopover) {
      activePopover.remove();
      activePopover = null;
    }
    document.querySelectorAll('.xc-submenu').forEach((el) => el.remove());
    document.querySelectorAll('.xc-pop-item.sub-open').forEach((el) => el.classList.remove('sub-open'));
    if (activeMenuKey) {
      document.querySelectorAll('.mb-item.active').forEach((b) => b.classList.remove('active'));
      activeMenuKey = null;
    }
  }

  function openGlassMenu(anchorEl, { header = '', items = [], selectedValue = null, alignRight = false, onSelect }) {
    closePopover();
    const pop = document.createElement('div');
    pop.className = 'xc-popover';
    if (header) {
      const hdr = document.createElement('div');
      hdr.className = 'xc-pop-header';
      hdr.textContent = header;
      pop.appendChild(hdr);
    }
    if (!items.length) {
      const empty = document.createElement('div');
      empty.style.cssText = 'padding:8px 10px;color:var(--text-muted);font-size:11.5px';
      empty.textContent = '无可用选项';
      pop.appendChild(empty);
    } else {
      for (const it of items) {
        const btn = document.createElement('button');
        btn.className = 'xc-pop-item';
        const isSel = selectedValue != null && String(it.value) === String(selectedValue);
        btn.innerHTML =
          `<span class="pop-check">${isSel ? ICONS.check(12) : ''}</span>` +
          (it.iconHtml ? `<span class="pop-ico">${it.iconHtml}</span>` : '') +
          `<span class="pop-main">${escHtml(it.label)}</span>` +
          (it.sub ? `<span class="pop-sub">${escHtml(it.sub)}</span>` : '');
        btn.addEventListener('click', (ev) => {
          ev.stopPropagation();
          closePopover();
          if (onSelect) onSelect(it);
        });
        pop.appendChild(btn);
      }
    }
    document.body.appendChild(pop);
    activePopover = pop;

    const rect = anchorEl.getBoundingClientRect();
    const popRect = pop.getBoundingClientRect();
    let left = alignRight ? (rect.right - popRect.width) : rect.left;
    let top = rect.bottom + 6;
    if (left + popRect.width > window.innerWidth - 10) left = window.innerWidth - popRect.width - 10;
    if (left < 10) left = 10;
    if (top + popRect.height > window.innerHeight - 10) {
      top = Math.max(10, rect.top - popRect.height - 6);
    }
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;
  }

  // ---- Reusable Frosted Glass Input Dialog (Replaces prompt()) ----
  function openInputDialog({ title, fields, onSubmit }) {
    $('input-modal-title').textContent = title;
    const box = $('input-modal-fields');
    box.innerHTML = '';
    const inputs = {};
    for (const f of fields) {
      const wrap = document.createElement('div');
      wrap.style.marginBottom = '10px';
      wrap.innerHTML = `<div style="font-size:11.5px;color:var(--text-secondary);margin-bottom:5px">${escHtml(f.label)}</div>`;
      const inp = document.createElement('input');
      inp.className = 'text-input';
      inp.placeholder = f.placeholder || '';
      inp.value = f.value || '';
      wrap.appendChild(inp);
      box.appendChild(wrap);
      inputs[f.key] = inp;
    }
    const modal = $('input-modal');
    modal.classList.add('open');
    const firstKey = fields[0] && fields[0].key;
    if (firstKey) setTimeout(() => inputs[firstKey].focus(), 30);

    const cleanup = () => {
      modal.classList.remove('open');
      $('btn-input-ok').onclick = null;
      $('btn-input-cancel').onclick = null;
      $('btn-close-input').onclick = null;
    };
    const submit = () => {
      const vals = {};
      for (const f of fields) vals[f.key] = inputs[f.key].value.trim();
      cleanup();
      if (onSubmit) onSubmit(vals);
    };
    $('btn-input-ok').onclick = submit;
    $('btn-input-cancel').onclick = cleanup;
    $('btn-close-input').onclick = cleanup;
    Object.values(inputs).forEach((inp) => {
      inp.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') submit();
        if (e.key === 'Escape') cleanup();
      });
    });
  }

  // ---- Resizable Split Panes ----
  function bindResizers() {
    function makeDrag(sashEl, axis, onStart, onMove) {
      if (!sashEl) return;
      sashEl.addEventListener('mousedown', (e) => {
        e.preventDefault();
        sashEl.classList.add('dragging');
        const ctx = onStart(e);
        const move = (ev) => {
          onMove(ev, ctx);
          if (editor) editor.layout();
        };
        const up = () => {
          sashEl.classList.remove('dragging');
          window.removeEventListener('mousemove', move);
          window.removeEventListener('mouseup', up);
          if (editor) editor.layout();
        };
        window.addEventListener('mousemove', move);
        window.addEventListener('mouseup', up);
      });
    }

    makeDrag($('sash-nav'), 'x',
      (e) => ({ x: e.clientX, w: $('navigator-panel').getBoundingClientRect().width }),
      (ev, ctx) => {
        const nw = Math.max(205, Math.min(440, ctx.w + (ev.clientX - ctx.x)));
        $('navigator-panel').style.width = `${nw}px`;
      }
    );

    makeDrag($('sash-insp'), 'x',
      (e) => ({ x: e.clientX, w: $('inspector-panel').getBoundingClientRect().width }),
      (ev, ctx) => {
        const nw = Math.max(210, Math.min(420, ctx.w - (ev.clientX - ctx.x)));
        $('inspector-panel').style.width = `${nw}px`;
      }
    );

    makeDrag($('sash-debug'), 'y',
      (e) => ({ y: e.clientY, h: $('debug-area').getBoundingClientRect().height }),
      (ev, ctx) => {
        const nh = Math.max(130, Math.min(window.innerHeight * 0.62, ctx.h - (ev.clientY - ctx.y)));
        $('debug-area').style.height = `${nh}px`;
      }
    );

    makeDrag($('sash-dbg-vars'), 'x',
      (e) => ({ x: e.clientX, w: $('debug-vars-pane').getBoundingClientRect().width }),
      (ev, ctx) => {
        const nw = Math.max(180, Math.min(560, ctx.w + (ev.clientX - ctx.x)));
        $('debug-vars-pane').style.width = `${nw}px`;
      }
    );
  }

  // ---- Monaco Init ----
  function initMonaco() {
    return new Promise((resolve) => {
      window.require.config({ paths: { vs: '/vendor/monaco/vs' } });
      window.require(['vs/editor/editor.main'], () => {
        window.registerXcodeLanguagesAndThemes(window.monaco);
        editor = window.monaco.editor.create($('monaco-host'), {
          value: '// 选择左侧文件开始编辑，或在行号左侧点击设置断点\n',
          language: 'objective-c',
          theme: state.theme,
          automaticLayout: true,
          fontFamily: '"SF Mono", "JetBrains Mono", "Cascadia Mono", "Cascadia Code", Consolas, monospace',
          fontSize: 13,
          lineHeight: 20,
          lineNumbersMinChars: 4,
          glyphMargin: true,
          folding: true,
          padding: { top: 8, bottom: 16 },
          minimap: { enabled: true, scale: 1, showSlider: 'mouseover', renderCharacters: true },
          scrollbar: {
            verticalScrollbarSize: 9,
            horizontalScrollbarSize: 9,
            useShadows: false,
            verticalHasArrows: false,
            horizontalHasArrows: false,
          },
          overviewRulerBorder: false,
          scrollBeyondLastLine: false,
          smoothScrolling: true,
          renderWhitespace: 'selection',
          renderLineHighlight: 'all',
          tabSize: 4,
          insertSpaces: true,
        });

        editor.onDidChangeCursorPosition((e) => {
          const tab = getActiveTab();
          if (tab && tab.kind === 'file') {
            $('sb-right').textContent = `Line: ${e.position.lineNumber} Col: ${e.position.column} · UTF-8`;
          }
        });

        editor.onDidChangeModelContent(() => {
          if (suppressModelChange) return;
          const tab = getActiveTab();
          if (tab && tab.kind === 'file') {
            tab.content = editor.getValue();
            tab.dirty = tab.content !== tab.savedContent;
            renderEditorTabs();
            if (state.activeNav === 'project') renderNavigator();
          }
        });

        editor.onMouseDown((e) => {
          if (
            e.target.type === window.monaco.editor.MouseTargetType.GUTTER_GLYPH_MARGIN ||
            e.target.type === window.monaco.editor.MouseTargetType.GUTTER_LINE_NUMBERS
          ) {
            const tab = getActiveTab();
            const line = e.target.position && e.target.position.lineNumber;
            if (tab && tab.kind === 'file' && line) {
              toggleBreakpoint(tab.path, line);
            }
          }
        });

        editor.addCommand(window.monaco.KeyMod.CtrlCmd | window.monaco.KeyCode.KeyS, () => saveActiveTab());
        editor.addCommand(window.monaco.KeyMod.CtrlCmd | window.monaco.KeyCode.KeyB, () => triggerBuild('build'));
        editor.addCommand(window.monaco.KeyMod.CtrlCmd | window.monaco.KeyCode.KeyR, () => triggerBuild('run'));

        monacoReady = true;
        resolve();
      });
    });
  }

  // ---- Tabs & Navigation History ----
  function getActiveTab() {
    return state.tabs.find((t) => t.id === state.activeTabId) || null;
  }

  function pushHistory(tabId) {
    if (!tabId) return;
    if (state.tabHistory[state.tabHistoryIdx] === tabId) return;
    state.tabHistory = state.tabHistory.slice(0, state.tabHistoryIdx + 1);
    state.tabHistory.push(tabId);
    state.tabHistoryIdx = state.tabHistory.length - 1;
    updateHistoryButtons();
  }

  function updateHistoryButtons() {
    $('btn-nav-back').disabled = state.tabHistoryIdx <= 0;
    $('btn-nav-fwd').disabled = state.tabHistoryIdx >= state.tabHistory.length - 1;
  }

  function renderEditorTabs() {
    const el = $('editor-tabs');
    el.innerHTML = '';
    for (const tab of state.tabs) {
      const div = document.createElement('div');
      div.className = 'editor-tab' + (tab.id === state.activeTabId ? ' active' : '');
      div.innerHTML =
        `${renderFileIcon(tab.badge || 'file', 13)}` +
        `<span>${escHtml(tab.title)}</span>` +
        `${tab.dirty ? '<span class="dirty-dot" title="未保存修改"></span>' : ''}` +
        `<span class="tab-close" data-close="${escHtml(tab.id)}" title="关闭标签">${ICONS.close(10)}</span>`;
      div.addEventListener('click', (ev) => {
        const closeEl = ev.target.closest('[data-close]');
        if (closeEl) {
          closeTab(closeEl.dataset.close);
          return;
        }
        activateTab(tab.id);
      });
      el.appendChild(div);
    }
  }

  function closeTab(id) {
    const idx = state.tabs.findIndex((t) => t.id === id);
    if (idx === -1) return;
    state.tabs.splice(idx, 1);
    if (state.activeTabId === id) {
      const next = state.tabs[Math.min(idx, state.tabs.length - 1)];
      state.activeTabId = next ? next.id : null;
    }
    renderEditorTabs();
    renderActiveTab();
    renderInspector();
    if (state.activeNav === 'project') renderNavigator();
  }

  function activateTab(id, { recordHistory = true } = {}) {
    state.activeTabId = id;
    if (recordHistory) pushHistory(id);
    const tab = getActiveTab();
    if (tab && tab.kind === 'project' && state.workspace && state.workspace.tree) {
      state.selectedTreeId = state.workspace.tree.id;
    } else if (tab && tab.path) {
      state.selectedTreeId = null;
    }
    renderEditorTabs();
    renderActiveTab();
    renderInspector();
    if (state.activeNav === 'project') renderNavigator();
  }

  async function openFile(filePath, line = 0) {
    const existing = state.tabs.find((t) => t.kind === 'file' && t.path.toLowerCase() === filePath.toLowerCase());
    if (existing) {
      activateTab(existing.id);
      if (line > 0 && editor) {
        editor.revealLineInCenter(line);
        editor.setPosition({ lineNumber: line, column: 1 });
        editor.focus();
      }
      return;
    }
    const res = await apiGet('/api/file?path=' + encodeURIComponent(filePath));
    if (!res.ok) {
      appendConsole(`[Open Error] ${res.error}\n`, 'log-err');
      return;
    }
    const f = res.file;
    const badge = inferBadgeFromName(f.name, f.kind);
    const tab = {
      id: 'file:' + f.path,
      kind: 'file',
      title: f.name,
      path: f.path,
      badge,
      dirty: false,
      fileData: f,
      plistMode: f.kind === 'plist' ? 'table' : 'code',
      content: f.content || '',
      savedContent: f.content || '',
      symbols: f.symbols || [],
    };
    state.tabs.push(tab);
    activateTab(tab.id);
    if (line > 0 && editor && (f.kind === 'text' || f.kind === 'plist')) {
      setTimeout(() => {
        editor.revealLineInCenter(line);
        editor.setPosition({ lineNumber: line, column: 1 });
        editor.focus();
      }, 30);
    }
  }

  function openProjectEditorTab() {
    if (!state.workspace) return;
    const id = 'project:' + state.workspace.path;
    let tab = state.tabs.find((t) => t.id === id);
    if (!tab) {
      tab = {
        id,
        kind: 'project',
        title: state.workspace.name,
        path: state.workspace.path,
        badge: 'xcodeproj',
        dirty: false,
      };
      state.tabs.unshift(tab);
    }
    if (!state.selectedProjectTarget && state.workspace.targets && state.workspace.targets.length) {
      const appT = state.workspace.targets.find((t) => String(t.product_type || '').indexOf('application') >= 0 && !/mac/i.test(t.name));
      state.selectedProjectTarget = (appT || state.workspace.targets[0]).name;
    }
    activateTab(id);
  }

  function openProfilerTab(profData) {
    state.profiler = profData;
    const id = 'profiler:' + profData.path;
    let tab = state.tabs.find((t) => t.id === id);
    if (!tab) {
      tab = {
        id,
        kind: 'profiler',
        title: profData.name,
        path: profData.path,
        badge: 'profiler',
        profilerData: profData,
      };
      state.tabs.push(tab);
    } else {
      tab.profilerData = profData;
    }
    activateTab(id);
  }

  function inferBadgeFromName(name, kind) {
    if (kind === 'xcassets') return 'xcassets';
    if (kind === 'image') return 'image';
    const low = name.toLowerCase();
    if (low.endsWith('.m')) return 'objc';
    if (low.endsWith('.mm')) return 'objcpp';
    if (low.endsWith('.h') || low.endsWith('.hpp')) return 'header';
    if (low.endsWith('.metal')) return 'metal';
    if (low.endsWith('.swift')) return 'swift';
    if (low.endsWith('.c') || low.endsWith('.cpp') || low.endsWith('.cc')) return 'cpp';
    if (low.endsWith('.xcconfig')) return 'xcconfig';
    if (low.endsWith('.plist') || low.endsWith('.entitlements')) return 'plist';
    if (low.endsWith('.storyboard') || low.endsWith('.xib')) return 'storyboard';
    if (low.endsWith('.md')) return 'doc';
    return 'file';
  }

  function renderJumpCrumbs(segments) {
    const el = $('jump-crumbs');
    el.innerHTML = '';
    segments.forEach((seg, idx) => {
      if (idx > 0) {
        const sep = document.createElement('span');
        sep.className = 'crumb-sep';
        sep.innerHTML = ICONS.chevronRight(10);
        el.appendChild(sep);
      }
      const item = document.createElement('span');
      item.className = 'crumb-seg' + (idx === segments.length - 1 ? ' current' : '');
      item.innerHTML = `${seg.iconHtml || ''}<span>${escHtml(seg.label)}</span>`;
      if (seg.onClick) item.addEventListener('click', seg.onClick);
      el.appendChild(item);
    });
  }

  function renderActiveTab() {
    const tab = getActiveTab();
    const monacoHost = $('monaco-host');
    const altView = $('alt-view');
    const btnPlist = $('btn-plist-mode');
    btnPlist.style.display = 'none';

    if (!tab) {
      monacoHost.style.display = 'none';
      altView.className = 'alt-view active';
      altView.innerHTML = `<div style="padding:56px 24px;text-align:center;color:var(--text-secondary)">
        <div style="display:inline-flex;margin-bottom:14px">${ICONS.blueprint(46)}</div>
        <h2 style="margin:0 0 8px;color:var(--text-primary);font-weight:600">XCodeCross IDE for Windows</h2>
        <p style="margin:0 0 20px;font-size:12.5px">XCodeCross 桌面体验 · 语法着色 · 原生交叉编译 · LLDB 断点调试 · Instruments 性能查看</p>
        <button class="btn-primary" id="btn-welcome-open">${ICONS.folderOpen(14)}<span>打开工程或 Profiler 文件</span></button>
      </div>`;
      const wb = altView.querySelector('#btn-welcome-open');
      if (wb) wb.addEventListener('click', () => $('btn-open').click());
      renderJumpCrumbs([{ label: 'No Selection' }]);
      $('lbl-jump-sym').textContent = 'No Symbol';
      $('sb-left').textContent = 'XCodeCross IDE · Ready';
      $('sb-right').textContent = 'No File Selected';
      return;
    }

    if (tab.kind === 'simulator') {
      tab.kind = 'file';
    }

    if (tab.kind === 'project') {
      monacoHost.style.display = 'none';
      altView.className = 'alt-view active';
      renderJumpCrumbs([
        { label: state.workspace.name, iconHtml: renderFileIcon('xcodeproj', 13) },
        { label: 'Project & Targets' },
      ]);
      $('lbl-jump-sym').textContent = state.selectedProjectTarget === '__PROJECT__' ? 'Project Settings' : (state.selectedProjectTarget || 'Targets');
      $('sb-left').textContent = `XCODEPROJ · ${(state.workspace.targets || []).length} Targets · ${(state.workspace.schemes || []).length} Schemes`;
      $('sb-right').textContent = `Configuration: ${state.selectedConfig}`;
      renderProjectEditor(altView);
      return;
    }

    if (tab.kind === 'profiler') {
      monacoHost.style.display = 'none';
      altView.className = 'alt-view active';
      renderJumpCrumbs([
        { label: 'Instruments / Profiler', iconHtml: renderFileIcon('profiler', 13) },
        { label: tab.profilerData.name },
      ]);
      $('lbl-jump-sym').textContent = tab.profilerData.kind || 'Profiler';
      $('sb-left').textContent = `PROFILER · ${(tab.profilerData.kind || 'artifact').toUpperCase()}`;
      $('sb-right').textContent = tab.profilerData.path;
      renderProfilerView(altView, tab.profilerData);
      return;
    }

    const f = tab.fileData;
    const crumbs = [];
    if (state.workspace) {
      crumbs.push({
        label: state.workspace.name,
        iconHtml: renderFileIcon('xcodeproj', 13),
        onClick: () => openProjectEditorTab(),
      });
    }
    if (state.workspace && tab.path.toLowerCase().startsWith(state.workspace.project_dir.toLowerCase())) {
      const parts = tab.path.slice(state.workspace.project_dir.length + 1).split(/[\\/]+/).filter(Boolean);
      parts.forEach((p, idx) => {
        const isLast = idx === parts.length - 1;
        crumbs.push({
          label: p,
          iconHtml: isLast ? renderFileIcon(tab.badge, 13) : renderFileIcon('group', 13),
        });
      });
    } else {
      crumbs.push({ label: tab.title, iconHtml: renderFileIcon(tab.badge, 13) });
    }
    renderJumpCrumbs(crumbs);

    if (f.kind === 'plist') {
      btnPlist.style.display = 'inline-flex';
      btnPlist.innerHTML = `${ICONS.tableView(13)}<span>${tab.plistMode === 'table' ? 'XML' : '表格'}</span>`;
    }

    if (f.kind === 'xcassets') {
      monacoHost.style.display = 'none';
      altView.className = 'alt-view active';
      $('lbl-jump-sym').textContent = `${(f.items || []).length} Assets`;
      $('sb-left').textContent = `ASSET CATALOG · ${(f.items || []).length} Sets`;
      $('sb-right').textContent = f.name;
      renderXcassetsView(altView, f);
      return;
    }
    if (f.kind === 'image') {
      monacoHost.style.display = 'none';
      altView.className = 'alt-view active';
      $('lbl-jump-sym').textContent = 'Image Preview';
      $('sb-left').textContent = `IMAGE · ${(f.size / 1024).toFixed(1)} KB`;
      $('sb-right').textContent = f.name;
      altView.innerHTML = `<div style="text-align:center;padding:28px"><img src="${f.data_url}" style="max-width:90%;max-height:70vh;border-radius:10px;border:1px solid var(--border-glass);box-shadow:var(--shadow-sheet)"/><div style="margin-top:12px;color:var(--text-secondary)">${escHtml(f.name)} (${(f.size / 1024).toFixed(1)} KB)</div></div>`;
      return;
    }
    if (f.kind === 'binary') {
      monacoHost.style.display = 'none';
      altView.className = 'alt-view active';
      $('lbl-jump-sym').textContent = 'Binary Preview';
      $('sb-left').textContent = `BINARY · ${(f.size || 0).toLocaleString()} bytes`;
      $('sb-right').textContent = f.name;
      altView.innerHTML = `<h3 style="margin-top:0">${escHtml(f.name)}</h3><p style="color:var(--text-secondary)">${escHtml(f.message)}</p><pre style="font-family:var(--font-mono);font-size:11.5px;white-space:pre-wrap;background:var(--glass-recessed);padding:14px;border-radius:10px">${escHtml(f.hex_preview || '')}</pre>`;
      return;
    }
    if (f.kind === 'plist' && tab.plistMode === 'table') {
      monacoHost.style.display = 'none';
      altView.className = 'alt-view active';
      $('lbl-jump-sym').textContent = 'Property List';
      $('sb-left').textContent = `PLIST (${(f.format || 'xml').toUpperCase()}) · ${(f.size || 0).toLocaleString()} bytes`;
      $('sb-right').textContent = f.name;
      renderPlistTable(altView, f);
      return;
    }

    // Monaco Code Editor
    altView.className = 'alt-view';
    monacoHost.style.display = 'block';
    if (!monacoReady || !editor) return;

    const lang = f.language || 'plaintext';
    let model = editorModels.get(tab.path);
    if (!model) {
      model = window.monaco.editor.createModel(tab.content, lang);
      editorModels.set(tab.path, model);
    } else if (model.getValue() !== tab.content) {
      suppressModelChange = true;
      model.setValue(tab.content);
      suppressModelChange = false;
    }
    suppressModelChange = true;
    editor.setModel(model);
    suppressModelChange = false;
    editor.layout();

    const syms = tab.symbols || [];
    $('lbl-jump-sym').textContent = syms.length ? syms[0].name : 'No Symbol';
    refreshEditorDecorations();
    refreshDiagnosticsMarkers();
    const pos = editor.getPosition() || { lineNumber: 1, column: 1 };
    $('sb-left').textContent = `${lang.toUpperCase()} · ${f.eol || 'LF'} · ${(f.size || 0).toLocaleString()} bytes`;
    $('sb-right').textContent = `Line: ${pos.lineNumber} Col: ${pos.column} · UTF-8`;
  }

  function refreshEditorDecorations() {
    if (!editor || !monacoReady) return;
    const tab = getActiveTab();
    if (!tab || tab.kind !== 'file') return;

    const bps = (state.debug.breakpoints || []).filter((b) => b.file.toLowerCase() === tab.path.toLowerCase());
    const bpDecs = bps.map((b) => ({
      range: new window.monaco.Range(b.line, 1, b.line, 1),
      options: {
        isWholeLine: false,
        glyphMarginClassName: 'xc-bp-glyph' + (b.enabled ? '' : ' xc-bp-disabled'),
        glyphMarginHoverMessage: { value: `**Breakpoint** line ${b.line}` },
      },
    }));
    breakpointDecorations = editor.deltaDecorations(breakpointDecorations, bpDecs);

    const execDecs = [];
    if (
      state.debug.status === 'paused' &&
      state.debug.stopped_file &&
      state.debug.stopped_file.toLowerCase() === tab.path.toLowerCase() &&
      state.debug.stopped_line > 0
    ) {
      const ln = state.debug.stopped_line;
      execDecs.push({
        range: new window.monaco.Range(ln, 1, ln, 1),
        options: {
          isWholeLine: true,
          className: 'xc-exec-line',
          glyphMarginClassName: 'xc-exec-glyph',
          glyphMarginHoverMessage: { value: `**LLDB Stopped** (${state.debug.stop_reason || 'breakpoint'})` },
        },
      });
    }
    execDecorations = editor.deltaDecorations(execDecorations, execDecs);
  }

  function refreshDiagnosticsMarkers() {
    if (!editor || !monacoReady) return;
    const tab = getActiveTab();
    if (!tab || tab.kind !== 'file') return;
    const model = editor.getModel();
    if (!model) return;
    const diags = (state.build.diagnostics || []).filter((d) =>
      d.file.toLowerCase() === tab.path.toLowerCase() ||
      d.file.toLowerCase().endsWith('\\' + tab.title.toLowerCase()) ||
      d.file.toLowerCase().endsWith('/' + tab.title.toLowerCase())
    );
    const markers = diags.map((d) => ({
      startLineNumber: d.line,
      endLineNumber: d.line,
      startColumn: d.col || 1,
      endColumn: (d.col || 1) + 12,
      message: d.message,
      severity: d.severity === 'error'
        ? window.monaco.MarkerSeverity.Error
        : d.severity === 'warning'
          ? window.monaco.MarkerSeverity.Warning
          : window.monaco.MarkerSeverity.Info,
    }));
    window.monaco.editor.setModelMarkers(model, 'xcross-clang', markers);
  }

  async function saveActiveTab() {
    const tab = getActiveTab();
    if (!tab || tab.kind !== 'file') return;
    const res = await apiPost('/api/file/save', { path: tab.path, content: tab.content });
    if (res.ok) {
      tab.savedContent = tab.content;
      tab.dirty = false;
      tab.symbols = res.symbols || tab.symbols;
      renderEditorTabs();
      if (state.activeNav === 'project') renderNavigator();
      appendConsole(`[Saved] ${tab.path} (${res.size} bytes)\n`, 'log-meta');
      showToast(`已保存 ${tab.title}`);
      refreshGitStatus();
    } else {
      appendConsole(`[Save Error] ${res.error}\n`, 'log-err');
    }
  }

  // ---- Project Editor View ----
  function renderProjectEditor(el) {
    const ws = state.workspace;
    if (!ws) return;
    const targets = ws.targets || [];
    const selTargetObj = targets.find((t) => t.name === state.selectedProjectTarget);
    const activeCfg = state.selectedConfig || 'Debug';

    let leftHtml = `<div class="pe-group-hdr">Project</div>
      <div class="pe-target-item ${state.selectedProjectTarget === '__PROJECT__' ? 'active' : ''}" data-ptarget="__PROJECT__">${renderFileIcon('xcodeproj', 14)}<span>${escHtml(ws.name)}</span></div>
      <div class="pe-group-hdr">Targets</div>`;
    for (const t of targets) {
      const ico = t.kind === 'metal_library' ? renderFileIcon('metal', 14) : renderFileIcon('product', 14);
      leftHtml += `<div class="pe-target-item ${state.selectedProjectTarget === t.name ? 'active' : ''}" data-ptarget="${escHtml(t.name)}">${ico}<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escHtml(t.name)}</span></div>`;
    }

    const tabs = [
      ['general', 'General'],
      ['settings', 'Build Settings'],
      ['phases', 'Build Phases'],
      ['schemes', 'Schemes'],
    ];
    let tabsHtml = '<div class="pe-tabs">';
    for (const [k, label] of tabs) {
      tabsHtml += `<button class="pe-tab ${state.selectedProjectTab === k ? 'active' : ''}" data-ptab="${k}">${label}</button>`;
    }
    tabsHtml += '</div>';

    let bodyHtml = '';
    if (state.selectedProjectTab === 'general') {
      if (!selTargetObj) {
        bodyHtml = `<div class="phase-box"><h4>Project: ${escHtml(ws.name)}</h4>
          <table class="xc-table">
            <tr><td style="width:180px;color:var(--text-secondary)">Path</td><td><code>${escHtml(ws.path)}</code></td></tr>
            <tr><td style="color:var(--text-secondary)">Configurations</td><td><code>${escHtml((ws.configurations || []).join(', '))}</code></td></tr>
            <tr><td style="color:var(--text-secondary)">Targets</td><td>${targets.length}</td></tr>
          </table></div>`;
      } else {
        const cfgSettings = (selTargetObj.build_settings && selTargetObj.build_settings[activeCfg]) || {};
        bodyHtml = `<div class="phase-box">
          <h4>Identity & Deployment (${escHtml(selTargetObj.name)} · ${escHtml(activeCfg)})</h4>
          <table class="xc-table">
            <tr><td style="width:210px;color:var(--text-secondary)">Product Name</td><td><code>${escHtml(selTargetObj.product_name)}</code></td></tr>
            <tr><td style="color:var(--text-secondary)">Target Kind</td><td><code>${escHtml(selTargetObj.kind)} (${escHtml(selTargetObj.product_type)})</code></td></tr>
            <tr><td style="color:var(--text-secondary)">Bundle Identifier</td><td><code>${escHtml(cfgSettings.PRODUCT_BUNDLE_IDENTIFIER || 'Inherited')}</code></td></tr>
            <tr><td style="color:var(--text-secondary)">SDKROOT</td><td><code>${escHtml(selTargetObj.sdkroot)}</code></td></tr>
            <tr><td style="color:var(--text-secondary)">Info.plist</td><td><code>${escHtml(cfgSettings.INFOPLIST_FILE || '—')}</code></td></tr>
            <tr><td style="color:var(--text-secondary)">Dependencies</td><td><code>${escHtml((selTargetObj.dependencies || []).join(', ') || 'None')}</code></td></tr>
          </table></div>`;
      }
    } else if (state.selectedProjectTab === 'settings') {
      const settingsObj = selTargetObj
        ? ((selTargetObj.build_settings && selTargetObj.build_settings[activeCfg]) || {})
        : ((ws.project_settings && ws.project_settings[activeCfg]) || {});
      const fLow = (state.projectSettingsFilter || '').toLowerCase();
      const keys = Object.keys(settingsObj).sort().filter((k) => {
        if (!fLow) return true;
        const v = String(settingsObj[k] || '').toLowerCase();
        return k.toLowerCase().includes(fLow) || v.includes(fLow);
      });
      bodyHtml = `<div style="display:flex;gap:8px;margin-bottom:12px;align-items:center;flex-wrap:wrap">
        <div class="nav-filter-wrap" style="max-width:260px">
          ${ICONS.navFind(12)}
          <input class="nav-filter" id="pe-settings-filter" value="${escHtml(state.projectSettingsFilter)}" placeholder="筛选 Build Settings..." />
        </div>
        <span style="color:var(--text-secondary);font-size:11.5px">配置 <b>${escHtml(activeCfg)}</b> · 回车直接写回 <code>project.pbxproj</code></span>
        <button class="btn-secondary" style="margin-left:auto" id="btn-add-setting">${ICONS.plus(12)}<span>新增 Setting</span></button>
      </div>
      <table class="xc-table"><thead><tr><th style="width:38%">Setting Key</th><th>Value (${escHtml(activeCfg)})</th><th style="width:74px">操作</th></tr></thead><tbody>`;
      for (const k of keys) {
        const val = Array.isArray(settingsObj[k]) ? settingsObj[k].join(' ') : String(settingsObj[k]);
        bodyHtml += `<tr><td><code>${escHtml(k)}</code></td>
          <td><input class="inline-input" data-skey="${escHtml(k)}" data-orig="${escHtml(val)}" value="${escHtml(val)}" /></td>
          <td><button class="btn-secondary" data-save-setting="${escHtml(k)}">保存</button></td></tr>`;
      }
      bodyHtml += '</tbody></table>';
    } else if (state.selectedProjectTab === 'phases') {
      if (!selTargetObj) {
        bodyHtml = '<p style="color:var(--text-secondary)">请在左侧选择一个 Target 查看 Build Phases。</p>';
      } else {
        for (const ph of selTargetObj.phases || []) {
          bodyHtml += `<div class="phase-box"><b>${escHtml(ph.name)}</b> <span style="color:var(--text-muted)">(${ph.files.length} items)</span>`;
          if (ph.shell_script) {
            bodyHtml += `<pre>${escHtml(ph.shell_script)}</pre>`;
          } else if (ph.files.length) {
            bodyHtml += '<div style="margin-top:8px;display:flex;flex-wrap:wrap;gap:6px">';
            for (const f of ph.files) {
              bodyHtml += `<span class="btn-secondary" style="font-size:11px;padding:3px 8px" data-open-phase-file="${escHtml(f.path)}">${escHtml(f.name)}</span>`;
            }
            bodyHtml += '</div>';
          }
          bodyHtml += '</div>';
        }
      }
    } else if (state.selectedProjectTab === 'schemes') {
      bodyHtml = '<table class="xc-table"><thead><tr><th>Scheme</th><th>Target</th><th>Default Config</th><th>SDK</th></tr></thead><tbody>';
      for (const sc of ws.schemes || []) {
        bodyHtml += `<tr><td><b>${escHtml(sc.name)}</b></td><td>${escHtml(sc.target)}</td><td>${escHtml(sc.configuration)}</td><td><code>${escHtml(sc.sdk)}</code></td></tr>`;
      }
      bodyHtml += '</tbody></table>';
    }

    el.innerHTML = `<div class="pe-layout"><div class="pe-left">${leftHtml}</div><div class="pe-right">${tabsHtml}${bodyHtml}</div></div>`;

    el.querySelectorAll('[data-ptarget]').forEach((n) => n.addEventListener('click', () => {
      state.selectedProjectTarget = n.dataset.ptarget;
      renderActiveTab();
    }));
    el.querySelectorAll('[data-ptab]').forEach((n) => n.addEventListener('click', () => {
      state.selectedProjectTab = n.dataset.ptab;
      renderProjectEditor(el);
    }));
    el.querySelectorAll('[data-open-phase-file]').forEach((n) => n.addEventListener('click', () => openFile(n.dataset.openPhaseFile)));

    const filterInp = el.querySelector('#pe-settings-filter');
    if (filterInp) {
      filterInp.addEventListener('input', (ev) => {
        state.projectSettingsFilter = ev.target.value;
        const caretPos = ev.target.selectionStart;
        renderProjectEditor(el);
        const nextInp = el.querySelector('#pe-settings-filter');
        if (nextInp) { nextInp.focus(); nextInp.setSelectionRange(caretPos, caretPos); }
      });
    }

    const saveKey = async (k, val) => {
      const res = await apiPost('/api/pbxproj/setting', {
        target: state.selectedProjectTarget === '__PROJECT__' ? null : state.selectedProjectTarget,
        configuration: activeCfg,
        key: k,
        value: val,
      });
      if (res.ok) {
        state.workspace = res.workspace;
        appendConsole(`[pbxproj] Updated ${k} = ${val} (${activeCfg})\n`, 'log-meta');
        showToast(`已写回 ${k}`);
        renderProjectEditor(el);
      } else {
        appendConsole(`[pbxproj Error] ${res.error}\n`, 'log-err');
      }
    };

    el.querySelectorAll('input[data-skey]').forEach((inp) => {
      const k = inp.dataset.skey;
      const btn = el.querySelector(`button[data-save-setting="${CSS.escape(k)}"]`);
      inp.addEventListener('input', () => {
        const mod = inp.value !== inp.dataset.orig;
        inp.classList.toggle('modified', mod);
        if (btn) btn.classList.toggle('highlight', mod);
      });
      inp.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') saveKey(k, inp.value);
      });
    });

    el.querySelectorAll('[data-save-setting]').forEach((btn) => btn.addEventListener('click', () => {
      const k = btn.dataset.saveSetting;
      const inp = el.querySelector(`input[data-skey="${CSS.escape(k)}"]`);
      saveKey(k, inp.value);
    }));

    const addBtn = el.querySelector('#btn-add-setting');
    if (addBtn) {
      addBtn.addEventListener('click', () => {
        openInputDialog({
          title: `新增 Build Setting (${activeCfg})`,
          fields: [
            { key: 'key', label: 'Build Setting Key', placeholder: '例如 GCC_PREPROCESSOR_DEFINITIONS' },
            { key: 'value', label: 'Value', placeholder: '例如 DEBUG=1' },
          ],
          onSubmit: async ({ key, value }) => {
            if (!key) return;
            await saveKey(key, value);
          },
        });
      });
    }
  }

  // ---- Plist Table Viewer ----
  function renderPlistTable(el, f) {
    const obj = f.structured;
    if (!obj || typeof obj !== 'object') {
      el.innerHTML = `<pre>${escHtml(f.content)}</pre>`;
      return;
    }
    let rows = '';
    (function walk(node, prefix = '') {
      for (const [k, v] of Object.entries(node)) {
        const fullKey = prefix ? `${prefix}.${k}` : k;
        const t = Array.isArray(v) ? 'Array' : (v && typeof v === 'object' ? 'Dictionary' : typeof v);
        const disp = (v && typeof v === 'object') ? JSON.stringify(v) : String(v);
        rows += `<tr><td><code>${escHtml(fullKey)}</code></td><td style="color:var(--accent-purple)">${escHtml(t)}</td><td><code>${escHtml(disp)}</code></td></tr>`;
      }
    })(obj);
    el.innerHTML = `<h3 style="margin-top:0">${escHtml(f.name)} <span style="font-size:11.5px;color:var(--text-secondary)">(${escHtml(f.format)} plist)</span></h3>
      <table class="xc-table"><thead><tr><th style="width:36%">Key</th><th style="width:14%">Type</th><th>Value</th></tr></thead><tbody>${rows}</tbody></table>`;
  }

  // ---- Asset Catalog Viewer ----
  function renderXcassetsView(el, f) {
    let cards = '';
    for (const item of f.items || []) {
      const img = item.images && item.images[0];
      const imgHtml = img
        ? `<img src="/api/raw-file?path=${encodeURIComponent(img.path)}" />`
        : `<div style="height:64px;display:flex;align-items:center;justify-content:center;color:var(--text-muted)">${ICONS.treeAssets(28)}</div>`;
      cards += `<div class="asset-card">${imgHtml}<div style="font-weight:600;font-size:12px">${escHtml(item.name)}</div><div style="font-size:10.5px;color:var(--text-secondary)">.${escHtml(item.type)} (${item.images.length} files)</div></div>`;
    }
    el.innerHTML = `<h3 style="margin-top:0">${escHtml(f.name)} <span style="color:var(--text-secondary);font-size:12px">(${(f.items || []).length} asset sets)</span></h3><div class="asset-grid">${cards}</div>`;
  }

  // ---- Profiler / Instruments Viewer ----
  function renderProfilerView(el, prof) {
    const sum = prof.summary || {};
    let cards = '<div class="metric-grid">';
    for (const [k, v] of Object.entries(sum)) {
      if (typeof v === 'object' && v !== null) continue;
      cards += `<div class="metric-card"><div class="metric-label">${escHtml(k)}</div><div class="metric-val" style="font-size:14px">${escHtml(v)}</div></div>`;
    }
    cards += '</div>';

    let extra = '';
    if (prof.hotspots && prof.hotspots.length) {
      extra += `<h4>Hotspots / Call Tree Top Functions</h4><table class="xc-table"><thead><tr><th>Symbol / Function</th><th style="width:90px">Self</th><th style="width:100px">Total</th><th style="width:150px">Weight %</th></tr></thead><tbody>`;
      for (const h of prof.hotspots) {
        extra += `<tr><td><code>${escHtml(h.symbol)}</code></td><td>${escHtml(h.self_samples)}</td><td>${escHtml(h.total_samples)}</td>
          <td>${escHtml(h.pct)}%<div class="hotbar-track"><div class="hotbar-fill" style="width:${Math.min(100, Number(h.pct) || 0)}%"></div></div></td></tr>`;
      }
      extra += '</tbody></table>';
    }
    if (prof.frames && prof.frames.length) {
      extra += `<h4>Crashed Thread Backtrace</h4><table class="xc-table"><thead><tr><th>#</th><th>Module</th><th>Symbol</th><th>Source</th></tr></thead><tbody>`;
      for (const fr of prof.frames) {
        extra += `<tr><td>${fr.index}</td><td><code>${escHtml(fr.module)}</code></td><td><code>${escHtml(fr.symbol)}</code></td><td>${escHtml(fr.source_file)}${fr.source_line ? ':' + fr.source_line : ''}</td></tr>`;
      }
      extra += '</tbody></table>';
    }
    if (prof.files && prof.files.length) {
      extra += `<h4>Bundle Contents (${prof.files.length} files)</h4><table class="xc-table"><thead><tr><th>Relative Path</th><th>Size</th></tr></thead><tbody>`;
      for (const bf of prof.files) {
        extra += `<tr style="cursor:pointer" data-prof-open="${escHtml(bf.path)}"><td><code>${escHtml(bf.rel)}</code></td><td>${(bf.size / 1024).toFixed(1)} KB</td></tr>`;
      }
      extra += '</tbody></table>';
    }
    if (prof.report_html) {
      extra += `<h4>Embedded Instruments HTML Report</h4><iframe src="/api/raw-file?path=${encodeURIComponent(prof.report_html)}" style="width:100%;height:520px;border:1px solid var(--border-glass);border-radius:10px;background:#fff"></iframe>`;
    }
    if (prof.raw_preview && !prof.report_html) {
      extra += `<h4>Raw Preview</h4><pre style="background:var(--glass-recessed);padding:12px;border-radius:10px;overflow:auto;font-family:var(--font-mono);font-size:11.5px">${escHtml(prof.raw_preview)}</pre>`;
    }

    el.innerHTML = `<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px">
      <div style="display:flex;align-items:center;gap:10px">
        <span style="color:var(--accent)">${ICONS.navProfiler(22)}</span>
        <div><h3 style="margin:0">${escHtml(prof.name)}</h3><div style="color:var(--text-secondary);font-size:11.5px">${escHtml(prof.path)}</div></div>
      </div>
      <span class="btn-secondary">${escHtml(prof.kind)}</span>
    </div>${cards}${extra}`;

    el.querySelectorAll('[data-prof-open]').forEach((tr) => tr.addEventListener('click', () => openFile(tr.dataset.profOpen)));
  }

  // ---- Left Navigator Rendering (STRICT Xcode 26.6 Tree Behavior) ----
  function renderNavigator() {
    const body = $('nav-body');
    const filter = ($('nav-filter').value || '').trim().toLowerCase();
    $('btn-filter-clear').classList.toggle('visible', filter.length > 0);
    body.innerHTML = '';

    if (state.activeNav === 'project') {
      if (!state.workspace || !state.workspace.tree) {
        body.innerHTML = '<div style="padding:14px;color:var(--text-muted)">尚未打开工程</div>';
        return;
      }
      const frag = document.createDocumentFragment();
      const activeTab = getActiveTab();

      function renderNode(node, depth) {
        const hasChildren = Array.isArray(node.children) && node.children.length > 0;
        const matchesFilter = !filter || node.name.toLowerCase().includes(filter);
        let childMatches = false;
        if (filter && hasChildren) {
          const check = (n) => n.name.toLowerCase().includes(filter) || (n.children || []).some(check);
          childMatches = node.children.some(check);
        }
        if (filter && !matchesFilter && !childMatches) return;

        const expanded = filter ? true : state.expandedGroups.has(node.id);
        const row = document.createElement('div');

        const isProjectRoot = node.isa === 'PBXProject';
        let isSelected = false;
        if (isProjectRoot) {
          isSelected = (activeTab && activeTab.kind === 'project') || state.selectedTreeId === node.id;
        } else if (activeTab && activeTab.kind === 'file' && node.path) {
          isSelected = activeTab.path.toLowerCase() === node.path.toLowerCase();
        } else if (state.selectedTreeId && state.selectedTreeId === node.id) {
          isSelected = true;
        }

        row.className = 'tree-row' + (isSelected ? ' selected' : '') + (isProjectRoot ? ' root-project' : '');
        row.style.paddingLeft = (6 + depth * 13) + 'px';
        row.dataset.nodeId = node.id;
        row.dataset.isa = node.isa || '';

        const isDirty = state.tabs.some((t) => t.dirty && t.path && node.path && t.path.toLowerCase() === node.path.toLowerCase());
        const caretBtn = document.createElement('button');
        caretBtn.type = 'button';
        caretBtn.className = 'tree-caret-btn' + (hasChildren ? (expanded ? ' expanded' : '') : ' leaf');
        caretBtn.title = expanded ? '收起' : '展开';
        caretBtn.innerHTML = hasChildren ? ICONS.chevronRight(10) : '';
        if (hasChildren) {
          // Clicking ONLY the chevron toggles expand/collapse WITHOUT opening tabs or losing selection
          caretBtn.addEventListener('click', (ev) => {
            ev.stopPropagation();
            if (state.expandedGroups.has(node.id)) state.expandedGroups.delete(node.id);
            else state.expandedGroups.add(node.id);
            renderNavigator();
          });
        }

        const iconSpan = document.createElement('span');
        iconSpan.innerHTML = renderFileIcon(node.badge, 15);
        const labelSpan = document.createElement('span');
        labelSpan.className = 'tree-label';
        labelSpan.textContent = node.name;
        labelSpan.title = node.path || node.name;

        row.appendChild(caretBtn);
        row.appendChild(iconSpan.firstElementChild);
        row.appendChild(labelSpan);
        if (isDirty) {
          const dot = document.createElement('span');
          dot.className = 'dirty-dot';
          row.appendChild(dot);
        }

        // Strict Xcode behavior:
        // 1. Clicking the root PBXProject row selects it & opens Project Editor and NEVER collapses its children!
        // 2. Double-clicking root PBXProject (or clicking its chevron) intentionally toggles collapse.
        // 3. Clicking a child group toggles expand/collapse cleanly.
        // 4. Clicking a file opens it.
        row.addEventListener('click', () => {
          state.selectedTreeId = node.id;
          if (isProjectRoot) {
            openProjectEditorTab();
            return;
          }
          if (hasChildren) {
            if (state.expandedGroups.has(node.id)) state.expandedGroups.delete(node.id);
            else state.expandedGroups.add(node.id);
            renderNavigator();
          } else if (node.path) {
            openFile(node.path);
          }
        });

        if (isProjectRoot) {
          row.addEventListener('dblclick', () => {
            if (state.expandedGroups.has(node.id)) state.expandedGroups.delete(node.id);
            else state.expandedGroups.add(node.id);
            renderNavigator();
          });
        }

        frag.appendChild(row);
        if (hasChildren && expanded) {
          for (const ch of node.children) renderNode(ch, depth + 1);
        }
      }
      renderNode(state.workspace.tree, 0);
      body.appendChild(frag);
      return;
    }

    if (state.activeNav === 'git') {
      body.innerHTML = `<div style="padding:6px 8px;display:flex;justify-content:space-between;align-items:center"><span class="insp-title" style="margin:0">Git Working Tree</span><button class="xc-icon-btn small" id="btn-git-ref" title="刷新">${ICONS.refresh(13)}</button></div>`;
      if (!state.gitChanges.length) {
        body.innerHTML += '<div style="padding:12px 8px;color:var(--text-muted)">工作区干净，无未提交修改</div>';
      } else {
        for (const ch of state.gitChanges) {
          const d = document.createElement('div');
          d.className = 'nav-item-card';
          d.innerHTML = `<b style="color:var(--accent-orange)">${escHtml(ch.status)}</b> ${escHtml(ch.rel)}`;
          d.addEventListener('click', () => openFile(ch.path));
          body.appendChild(d);
        }
      }
      const ref = body.querySelector('#btn-git-ref');
      if (ref) ref.addEventListener('click', refreshGitStatus);
      return;
    }

    if (state.activeNav === 'find') {
      body.innerHTML = `<div style="padding:6px 4px;display:flex;gap:5px">
        <div class="nav-filter-wrap" style="flex:1">
          ${ICONS.navFind(12)}
          <input class="nav-filter" id="find-q" value="${escHtml(state.searchQuery)}" placeholder="在工程内搜索..." />
        </div>
        <button class="btn-secondary" style="padding:0 10px;height:26px" id="btn-do-find">搜索</button>
      </div><div id="find-res"></div>`;
      const runFind = async () => {
        state.searchQuery = body.querySelector('#find-q').value;
        const r = await apiGet('/api/search?q=' + encodeURIComponent(state.searchQuery));
        state.searchResults = r.results || [];
        renderNavigator();
      };
      body.querySelector('#btn-do-find').addEventListener('click', runFind);
      body.querySelector('#find-q').addEventListener('keydown', (e) => { if (e.key === 'Enter') runFind(); });
      const resBox = body.querySelector('#find-res');
      for (const item of state.searchResults) {
        const d = document.createElement('div');
        d.className = 'nav-item-card';
        d.innerHTML = `<div><b>${escHtml(item.rel)}</b> <span style="color:var(--accent)">:${item.line}</span></div><div class="nav-item-sub">${escHtml(item.preview)}</div>`;
        d.addEventListener('click', () => openFile(item.path, item.line));
        resBox.appendChild(d);
      }
      return;
    }

    if (state.activeNav === 'issues') {
      const diags = state.build.diagnostics || [];
      if (!diags.length) {
        body.innerHTML = `<div style="padding:14px 8px;color:var(--text-muted);display:flex;align-items:center;gap:6px"><span style="color:var(--accent-green)">${ICONS.check(14)}</span>无编译错误或警告</div>`;
        return;
      }
      for (const d of diags) {
        const card = document.createElement('div');
        card.className = 'nav-item-card';
        const icon = d.severity === 'error'
          ? `<span style="color:var(--accent-red);vertical-align:-2px;display:inline-flex">${ICONS.errCircle(12)}</span>`
          : `<span style="color:var(--accent-orange);vertical-align:-2px;display:inline-flex">${ICONS.warnTri(12)}</span>`;
        card.innerHTML = `<div style="display:flex;align-items:center;gap:6px">${icon}<span>${escHtml(d.message)}</span></div><div class="nav-item-sub">${escHtml(d.file)}:${d.line}</div>`;
        card.addEventListener('click', () => openFile(d.file, d.line));
        body.appendChild(card);
      }
      return;
    }

    if (state.activeNav === 'debug') {
      const frames = state.debug.frames || [];
      const threads = state.debug.threads || [];
      body.innerHTML = `<div style="padding:6px 8px;font-size:11.5px;color:var(--text-secondary)">Status: <b>${escHtml(state.debug.status)}</b>${state.debug.pid ? ' · PID ' + state.debug.pid : ''}</div>`;
      if (!frames.length && !threads.length) {
        body.innerHTML += '<div style="padding:10px 8px;color:var(--text-muted)">无活动调试会话</div>';
        return;
      }
      for (const fr of frames) {
        const card = document.createElement('div');
        card.className = 'nav-item-card';
        card.innerHTML = `<div><span style="color:var(--accent)">#${fr.index}</span> ${escHtml(fr.func)}</div><div class="nav-item-sub">${escHtml(fr.module)} ${fr.display_file ? '· ' + escHtml(fr.display_file) + ':' + fr.line : ''}</div>`;
        if (fr.file && fr.line) card.addEventListener('click', () => openFile(fr.file, fr.line));
        body.appendChild(card);
      }
      return;
    }

    if (state.activeNav === 'breakpoints') {
      const bps = state.debug.breakpoints || [];
      body.innerHTML = `<div style="padding:6px 8px;display:flex;justify-content:space-between;align-items:center"><span class="insp-title" style="margin:0">Breakpoints (${bps.length})</span><button class="xc-icon-btn small" id="btn-bp-clear" title="清空全部断点">${ICONS.trash(12)}</button></div>`;
      body.querySelector('#btn-bp-clear').addEventListener('click', async () => {
        const r = await apiPost('/api/debug/breakpoint/clear');
        if (r.ok) { state.debug.breakpoints = []; renderNavigator(); refreshEditorDecorations(); }
      });
      if (!bps.length) {
        body.innerHTML += '<div style="padding:10px 8px;color:var(--text-muted)">点击编辑器左侧行号栏添加断点</div>';
      }
      for (const bp of bps) {
        const card = document.createElement('div');
        card.className = 'nav-item-card';
        card.innerHTML = `<div style="display:flex;align-items:center;gap:7px">
          <input class="xc-checkbox" type="checkbox" ${bp.enabled ? 'checked' : ''} data-bp-chk="${escHtml(bp.id)}" />
          <span style="color:var(--accent);display:inline-flex">${ICONS.navBreakpoints(13)}</span>
          <b>${escHtml(bp.name)}</b><span style="color:var(--text-secondary)">:${bp.line}</span>
        </div><div class="nav-item-sub" style="padding-left:22px">${escHtml(bp.file)}</div>`;
        card.addEventListener('click', (ev) => {
          if (ev.target.type === 'checkbox') return;
          openFile(bp.file, bp.line);
        });
        card.querySelector('input').addEventListener('change', async (ev) => {
          const r = await apiPost('/api/debug/breakpoint/enable', { id: bp.id, enabled: ev.target.checked });
          if (r.ok) { state.debug.breakpoints = r.breakpoints; refreshEditorDecorations(); }
        });
        body.appendChild(card);
      }
      return;
    }

    if (state.activeNav === 'reports') {
      const reps = state.build.reports || [];
      if (!reps.length) {
        body.innerHTML = '<div style="padding:12px 8px;color:var(--text-muted)">尚无构建记录</div>';
        return;
      }
      for (const r of reps) {
        const card = document.createElement('div');
        card.className = 'nav-item-card';
        const icon = r.status === 'succeeded'
          ? `<span style="color:var(--accent-green);display:inline-flex">${ICONS.check(12)}</span>`
          : `<span style="color:var(--accent-red);display:inline-flex">${ICONS.errCircle(12)}</span>`;
        card.innerHTML = `<div style="display:flex;align-items:center;gap:6px">${icon}<span>${escHtml(r.title)}</span></div><div class="nav-item-sub">${r.duration_sec}s · ${r.errors} err / ${r.warnings} warn</div>`;
        card.addEventListener('click', () => {
          $('console-output').textContent = r.log_tail || '';
        });
        body.appendChild(card);
      }
      return;
    }

    if (state.activeNav === 'profiler') {
      body.innerHTML = `<div style="padding:6px">
        <div class="insp-title">Instruments / Profiler 工具</div>
        <button class="btn-primary" style="width:100%;margin-bottom:7px" id="btn-prof-open-any">${ICONS.folderOpen(13)}<span>打开 Trace / Crash / Profile</span></button>
        <button class="btn-secondary" style="width:100%;margin-bottom:7px" id="btn-inst-templates">${ICONS.navProfiler(13)}<span>查看 13 套 Instruments 模板</span></button>
        <button class="btn-secondary" style="width:100%;margin-bottom:7px" id="btn-inst-probe">${ICONS.iphone(13)}<span>探测连接 iPhone 性能通道</span></button>
        <div class="insp-title" style="margin-top:14px">支持后缀一键打开</div>
        <div style="font-size:11px;color:var(--text-secondary);line-height:1.7">
          <code>.trace</code> · <code>.gputrace</code> · <code>.xcresult</code> · <code>.ips</code> · <code>.crash</code> · <code>.wpaProfile</code> · <code>.ktrace</code> · <code>.speedscope</code> · <code>capture.json</code> · <code>perfetto.json</code> · <code>time-profile.xml</code>
        </div>
      </div>`;
      body.querySelector('#btn-prof-open-any').addEventListener('click', () => $('btn-open').click());
      body.querySelector('#btn-inst-templates').addEventListener('click', async () => {
        appendConsole('[Instruments] Querying 13 built-in templates...\n', 'log-meta');
        const r = await apiPost('/api/profiler/instruments', { action: 'counters', args: ['--category', 'templates'] });
        appendConsole((r.stdout || r.stderr || '') + '\n');
      });
      body.querySelector('#btn-inst-probe').addEventListener('click', async () => {
        appendConsole('[Instruments] Probing connected iPhone/iPad...\n', 'log-meta');
        const r = await apiPost('/api/profiler/instruments', { action: 'probe' });
        appendConsole((r.stdout || r.stderr || '') + '\n');
      });
    }
  }

  // ---- Right Inspector Rendering ----
  function renderInspector() {
    const el = $('insp-body');
    const tab = getActiveTab();

    if (state.activeInsp === 'file') {
      if (!tab || tab.kind !== 'file') {
        el.innerHTML = '<div style="color:var(--text-muted);padding:4px">选择源码或资源文件以查看 File Inspector</div>';
        return;
      }
      const f = tab.fileData;
      const nodeTargets = findNodeTargets(state.workspace && state.workspace.tree, tab.path);
      const allTargets = (state.workspace && state.workspace.targets) || [];
      let tHtml = '';
      for (const t of allTargets) {
        const checked = nodeTargets.includes(t.name);
        tHtml += `<label class="xc-check-row"><input class="xc-checkbox" type="checkbox" ${checked ? 'checked' : ''} disabled /><span>${escHtml(t.name)}</span></label>`;
      }
      el.innerHTML = `<div class="insp-section">
          <div class="insp-title">Identity and Type</div>
          <div class="insp-kv"><span class="insp-k">Name</span><span class="insp-v" title="${escHtml(f.name)}">${escHtml(f.name)}</span></div>
          <div class="insp-kv"><span class="insp-k">Type</span><span class="insp-v">${escHtml(f.language || f.kind)}</span></div>
          <div class="insp-kv"><span class="insp-k">Encoding</span><span class="insp-v">UTF-8 (${escHtml(f.eol || 'LF')})</span></div>
          <div class="insp-kv"><span class="insp-k">Size</span><span class="insp-v">${(f.size || 0).toLocaleString()} B</span></div>
          <div style="margin-top:8px;font-size:11px;color:var(--text-secondary)">Full Path</div>
          <div class="insp-path-row" title="${escHtml(f.path)}">
            <span class="insp-path-text">${escHtml(f.path)}</span>
            <button class="xc-icon-btn small" id="btn-copy-path" title="复制完整路径">${ICONS.copy(12)}</button>
          </div>
        </div>
        <div class="insp-section">
          <div class="insp-title">Target Membership</div>
          ${tHtml || '<div style="color:var(--text-muted)">无所属 Target</div>'}
        </div>`;
      const cp = el.querySelector('#btn-copy-path');
      if (cp) {
        cp.addEventListener('click', () => {
          navigator.clipboard && navigator.clipboard.writeText(f.path);
          showToast('已复制文件路径');
        });
      }
      return;
    }

    if (state.activeInsp === 'symbols') {
      const syms = (tab && tab.symbols) || [];
      if (!syms.length) {
        el.innerHTML = '<div style="color:var(--text-muted);padding:4px">当前文件无符号大纲</div>';
        return;
      }
      el.innerHTML = '<div class="insp-title">Document Symbols</div>';
      for (const s of syms) {
        const d = document.createElement('div');
        d.className = 'nav-item-card';
        d.innerHTML = `<div style="display:flex;align-items:center;justify-content:space-between;gap:6px"><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escHtml(s.name)}</span><span style="color:var(--text-muted);font-family:var(--font-mono);font-size:10.5px">:${s.line}</span></div>`;
        d.addEventListener('click', () => {
          if (editor) {
            editor.revealLineInCenter(s.line);
            editor.setPosition({ lineNumber: s.line, column: 1 });
            editor.focus();
          }
        });
        el.appendChild(d);
      }
      return;
    }

    if (state.activeInsp === 'toolchain') {
      const doc = state.doctor;
      if (!doc) {
        el.innerHTML = '<div style="color:var(--text-muted);padding:4px">加载工具链状态中...</div>';
        loadDoctor();
        return;
      }
      const ap = doc.active_profile || {};
      const sdks = ap.sdks || {};
      el.innerHTML = `<div class="insp-section">
          <div class="insp-title">Active Xcode Profile</div>
          <div class="insp-kv"><span class="insp-k">Profile</span><span class="insp-v">${escHtml(ap.name || 'N/A')}</span></div>
          <div class="insp-kv"><span class="insp-k">Xcode</span><span class="insp-v">${escHtml(ap.xcode_version || '')} (${escHtml(ap.xcode_build || '')})</span></div>
          <div class="insp-kv"><span class="insp-k">Driver</span><span class="insp-v" style="color:var(--accent-green)">${doc.driver_ok ? 'READY' : 'ERROR'}</span></div>
        </div>
        <div class="insp-section">
          <div class="insp-title">Installed Apple SDKs</div>
          ${Object.entries(sdks).map(([k, v]) => `<div class="insp-kv"><span class="insp-k">${escHtml(k)}</span><span class="insp-v" style="color:${v.exists ? 'var(--accent-green)' : 'var(--accent-red)'}">${escHtml(v.version)}</span></div>`).join('')}
        </div>
        <div class="insp-section">
          <div class="insp-title">Build Artifacts</div>
          <div class="insp-kv"><span class="insp-k">.app</span><span class="insp-v" title="${escHtml(state.build.last_output_app || '')}">${escHtml(state.build.last_output_app ? state.build.last_output_app.split(/[\\/]/).pop() : '—')}</span></div>
          <div class="insp-kv"><span class="insp-k">.ipa</span><span class="insp-v">${escHtml(state.build.last_output_ipa ? state.build.last_output_ipa.split(/[\\/]/).pop() : '—')}</span></div>
          <div class="insp-kv"><span class="insp-k">.dmg</span><span class="insp-v">${escHtml(state.build.last_output_dmg ? state.build.last_output_dmg.split(/[\\/]/).pop() : '—')}</span></div>
        </div>`;
    }
  }

  function findNodeTargets(node, path) {
    if (!node || !path) return [];
    if (node.path && node.path.toLowerCase() === path.toLowerCase() && Array.isArray(node.targets)) return node.targets;
    for (const c of node.children || []) {
      const r = findNodeTargets(c, path);
      if (r.length) return r;
    }
    return [];
  }

  // ---- Debug Pane Rendering ----
  function renderDebugPane() {
    const el = $('vars-list');
    $('dbg-status-badge').textContent = `LLDB: ${state.debug.status}${state.debug.stop_reason ? ' · ' + state.debug.stop_reason : ''}`;
    el.innerHTML = '';

    if (state.activeDbgPane === 'vars') {
      const vars = state.debug.variables || [];
      if (!vars.length) {
        el.innerHTML = '<div style="color:var(--text-muted);padding:8px">暂无局部变量（命中 LLDB 断点后自动显示）</div>';
        return;
      }
      for (const v of vars) {
        const r = document.createElement('div');
        r.className = 'var-row';
        r.innerHTML = `<span class="var-name">${escHtml(v.name)}</span><span class="var-type">${escHtml(v.type)}</span><span class="var-val">${escHtml(v.value)}</span>`;
        el.appendChild(r);
      }
    } else if (state.activeDbgPane === 'frames') {
      const frames = state.debug.frames || [];
      if (!frames.length) {
        el.innerHTML = '<div style="color:var(--text-muted);padding:8px">暂无调用栈</div>';
        return;
      }
      for (const fr of frames) {
        const r = document.createElement('div');
        r.className = 'var-row';
        r.style.cursor = 'pointer';
        r.innerHTML = `<span class="var-name">#${fr.index} ${escHtml(fr.module)}</span><span class="var-val">${escHtml(fr.func)} ${fr.display_file ? '(' + escHtml(fr.display_file) + ':' + fr.line + ')' : ''}</span>`;
        if (fr.file && fr.line) r.addEventListener('click', () => openFile(fr.file, fr.line));
        el.appendChild(r);
      }
    } else if (state.activeDbgPane === 'regs') {
      const regs = state.debug.registers || [];
      if (!regs.length) {
        el.innerHTML = '<div style="color:var(--text-muted);padding:8px">暂无寄存器快照</div>';
        return;
      }
      for (const rg of regs) {
        const r = document.createElement('div');
        r.className = 'var-row';
        r.innerHTML = `<span class="var-name">${escHtml(rg.name)}</span><span class="var-val">${escHtml(rg.value)}</span>`;
        el.appendChild(r);
      }
    }
  }

  // ---- Capsule Selectors Sync ----
  function resolveDestCapsule() {
    const parts = String(state.selectedDest || '').split('|');
    const udid = parts[0] === 'iphoneos' ? (parts[2] || '') : '';
    if (state.selectedDestMeta && state.selectedDestMeta.value === state.selectedDest && state.selectedDestMeta.label && (parts[0] !== 'iphonesimulator' || state.selectedDestMeta.kind === 'build')) {
      return state.selectedDestMeta;
    }
    if (udid) {
      const devs = (window.XCDestPicker && window.XCDestPicker.getDevices)
        ? window.XCDestPicker.getDevices()
        : ((window.__XCSimCatalog && window.__XCSimCatalog.devices) || []);
      const dev = devs.find((d) => String(d.udid || '').toUpperCase() === udid.toUpperCase());
      if (dev) {
        const isPad = !!(dev.is_pad || /^ipad/i.test(String(dev.product_type || '')));
        return {
          label: dev.name || 'iOS Device',
          icon: isPad ? 'ipad' : 'iphone',
          tip: `${dev.product_type || ''} ${dev.os_label || ''} · ${udid}`.trim(),
        };
      }
    }
    const dObj = DESTINATIONS.find((d) => d.value === state.selectedDest) || DESTINATIONS[0];
    return { label: dObj.label, icon: dObj.icon, tip: dObj.sub || dObj.label };
  }

  function syncCapsuleUI() {
    $('lbl-scheme').textContent = state.selectedScheme || 'No Scheme';
    const dObj = resolveDestCapsule();
    $('lbl-dest').textContent = dObj.label;
    $('lbl-dest').title = dObj.tip || dObj.label;
    const iconFn = ICONS[dObj.icon] || ICONS.iphone;
    $('ico-dest').innerHTML = iconFn(14);
    $('lbl-config').textContent = state.selectedConfig;
    const mObj = DBG_MODES.find((m) => m.value === state.selectedDbgMode) || DBG_MODES[0];
    $('lbl-dbg-mode').textContent = mObj.label;
  }

  function populateSchemes() {
    const schemes = (state.workspace && state.workspace.schemes) || [];
    state.selectedScheme = (state.workspace && state.workspace.default_scheme) || (schemes[0] ? schemes[0].name : '');
    syncDestWithScheme();
    syncCapsuleUI();
  }

  function syncDestWithScheme() {
    const devices = (window.XCDestPicker && window.XCDestPicker.getDevices)
      ? window.XCDestPicker.getDevices()
      : [];
    const curParts = String(state.selectedDest || '').split('|');
    const curDevUdid = (curParts[0] === 'iphoneos' && curParts[2]) ? curParts[2] : '';
    const curDev = curDevUdid
      ? devices.find((d) => String(d.udid || '').toUpperCase() === String(curDevUdid).toUpperCase())
      : null;
    state.selectedSimUdid = '';
    const setDeviceDest = (d) => {
      const isPad = !!(d.is_pad || /^ipad/i.test(String(d.product_type || '')));
      const value = 'iphoneos|arm64|' + d.udid;
      state.selectedDest = value;
      state.selectedDeviceUdid = d.udid;
      state.selectedDestMeta = {
        value,
        label: d.name || 'iOS Device',
        icon: isPad ? 'ipad' : 'iphone',
        kind: 'device',
        udid: d.udid,
        detail: `${d.product_type || ''} ${d.os_label || ''}`.trim(),
      };
      state.selectedDbgMode = 'usb-ios-live';
    };

    const isBuildOnlyDest = state.selectedDest === 'iphonesimulator|arm64' && state.selectedDestMeta && state.selectedDestMeta.kind === 'build';
    if (isBuildOnlyDest) {
      state.selectedDeviceUdid = '';
      state.selectedDbgMode = 'local-lldb';
      syncCapsuleUI();
      return;
    }
    if (curDev) {
      setDeviceDest(curDev);
    } else {
      const pick = devices.find((d) => d.ready) || devices[0] || null;
      if (pick && pick.udid) {
        setDeviceDest(pick);
      } else {
        state.selectedDest = 'iphoneos|arm64';
        state.selectedDeviceUdid = '';
        state.selectedDestMeta = null;
        state.selectedDbgMode = 'local-lldb';
      }
    }
    syncCapsuleUI();
  }

  function resolveBuildSimUdid() {
    return '';
  }

  function resolveBuildDeviceUdid(sdk) {
    if (sdk !== 'iphoneos') return '';
    const parts = String(state.selectedDest || '').split('|');
    if (parts[0] === 'iphoneos' && parts[2]) return parts[2];
    if (state.selectedDeviceUdid) return state.selectedDeviceUdid;
    const devs = (window.XCDestPicker && window.XCDestPicker.getDevices)
      ? window.XCDestPicker.getDevices()
      : ((window.__XCSimCatalog && window.__XCSimCatalog.devices) || []);
    if (devs.length === 1 && devs[0].udid) return devs[0].udid;
    return '';
  }

  function runCurrentTarget() {
    return triggerBuild('run');
  }

  // ---- Build / Debug Actions ----
  async function triggerBuild(action) {
    if (!state.workspace) {
      appendConsole('[Build] 请先打开一个 .xcodeproj 工程\n', 'log-err');
      return;
    }
    for (const t of state.tabs) {
      if (t.dirty && t.kind === 'file') {
        const r = await apiPost('/api/file/save', { path: t.path, content: t.content });
        if (r.ok) { t.savedContent = t.content; t.dirty = false; }
      }
    }
    renderEditorTabs();

    const [sdk, archStr] = (state.selectedDest || 'iphoneos|arm64').split('|');
    const deviceUdid = resolveBuildDeviceUdid(sdk);
    $('debug-area').classList.remove('hidden');
    $('sash-debug').style.display = '';
    $('btn-toggle-debug').classList.add('active');

    const body = {
      project: state.workspace.path,
      action,
      scheme: state.selectedScheme,
      sdk,
      archs: (archStr || 'arm64').split(','),
      configuration: state.selectedConfig,
      run_after: action === 'run',
    };
    if (deviceUdid) body.device_udid = deviceUdid;
    if (sdk === 'iphoneos' && action === 'run') {
      const devs = (window.XCDestPicker && window.XCDestPicker.getDevices)
        ? window.XCDestPicker.getDevices()
        : ((window.__XCSimCatalog && window.__XCSimCatalog.devices) || []);
      const dev = devs.find((d) => String(d.udid || '').toUpperCase() === String(deviceUdid || '').toUpperCase());
      if (dev) appendConsole(`[Device] 编译并安装到 ${dev.name || dev.udid} (${dev.product_type || ''} ${dev.os_label || ''})…\n`, 'log-meta');
    }
    const res = await apiPost('/api/build/start', body);
    if (!res.ok) appendConsole(`[Build] ${res.error}\n`, 'log-err');
    return res;
  }

  async function toggleBreakpoint(file, line) {
    const r = await apiPost('/api/debug/breakpoint/toggle', { file, line });
    if (r.ok) {
      state.debug.breakpoints = r.breakpoints || [];
      refreshEditorDecorations();
      if (state.activeNav === 'breakpoints') renderNavigator();
    }
  }

  async function startDebugger() {
    $('debug-area').classList.remove('hidden');
    $('sash-debug').style.display = '';
    $('btn-toggle-debug').classList.add('active');
    const mode = (state.selectedDbgMode === 'usb-ios' || state.selectedDbgMode === 'usb-ios-live')
      ? state.selectedDbgMode
      : 'local-lldb';
    const res = await apiPost('/api/debug/start', {
      mode,
      project_dir: state.workspace ? state.workspace.project_dir : '',
      auto_run: true,
      ...((mode === 'usb-ios' || mode === 'usb-ios-live') && resolveBuildDeviceUdid('iphoneos')
        ? { udid: resolveBuildDeviceUdid('iphoneos') }
        : {}),
    });
    if (!res.ok) appendConsole(`[LLDB] ${res.error}\n`, 'log-err');
  }

  async function sendDebugAction(action, command = '') {
    const r = await apiPost('/api/debug/action', { action, command });
    if (!r.ok) appendConsole(`[LLDB] ${r.error}\n`, 'log-err');
  }

  function updateActivityPill(data) {
    const dot = $('status-dot');
    const txt = $('status-text');
    const cap = $('xc-capsule');
    dot.className = 'status-dot';
    cap.classList.toggle('is-building', data.status === 'building');

    if (data.status === 'building') {
      dot.classList.add('building');
      $('btn-stop').classList.add('enabled');
    } else if (data.status === 'failed') {
      dot.classList.add('failed');
      $('btn-stop').classList.remove('enabled');
    } else {
      $('btn-stop').classList.remove('enabled');
    }
    if (data.message) txt.textContent = data.message;

    const errs = (state.build.diagnostics || []).filter((d) => d.severity === 'error').length;
    const warns = (state.build.diagnostics || []).filter((d) => d.severity === 'warning').length;
    $('pill-err').style.display = errs ? 'inline-flex' : 'none';
    $('pill-err').innerHTML = `${ICONS.errCircle(11)}<span>${errs}</span>`;
    $('pill-warn').style.display = warns ? 'inline-flex' : 'none';
    $('pill-warn').innerHTML = `${ICONS.warnTri(11)}<span>${warns}</span>`;
    $('nav-issue-count').style.display = (errs + warns) ? 'flex' : 'none';
    $('nav-issue-count').textContent = String(errs + warns);
  }

  // ---- Workspace Apply & SSE ----
  function applyWorkspace(ws) {
    state.workspace = ws;
    const titleStr = ws ? `${ws.name} — XCodeCross IDE` : 'XCodeCross IDE';
    $('project-title').textContent = ws ? ws.name : 'XCodeCross IDE';
    if ($('menubar-window-title')) $('menubar-window-title').textContent = titleStr;
    document.title = titleStr;
    ipcSend(`title:${titleStr}`);
    state.expandedGroups.clear();
    if (ws && ws.tree) {
      state.expandedGroups.add(ws.tree.id);
      for (const ch of ws.tree.children || []) {
        if (['Renderer', 'Application', 'Assets', 'Sources', 'App', 'Configuration'].includes(ch.name)) {
          state.expandedGroups.add(ch.id);
        }
      }
    }
    populateSchemes();
    renderNavigator();
    refreshGitStatus();
    if (ws && ws.initial_file) {
      openFile(ws.initial_file);
    } else if (ws && ws.tree) {
      const firstSrc = findPreferredSource(ws.tree);
      if (firstSrc) openFile(firstSrc);
      else openProjectEditorTab();
    }
  }

  function findPreferredSource(node) {
    const preferred = ['AAPLRenderer.m', 'main.mm', 'main.m', 'README.md'];
    const all = [];
    (function walk(n) {
      if (!n) return;
      if (!n.is_dir && n.path && n.exists !== false) all.push(n);
      for (const c of n.children || []) walk(c);
    })(node);
    for (const p of preferred) {
      const m = all.find((x) => x.name.toLowerCase() === p.toLowerCase());
      if (m) return m.path;
    }
    const code = all.find((x) => /\.(m|mm|metal|cpp|c|swift|h)$/i.test(x.name));
    return code ? code.path : (all[0] ? all[0].path : null);
  }

  async function refreshGitStatus() {
    const r = await apiGet('/api/git/status');
    state.gitChanges = r.changes || [];
    if (state.activeNav === 'git') renderNavigator();
  }

  async function loadDoctor() {
    state.doctor = await apiGet('/api/doctor');
    if (state.activeInsp === 'toolchain') renderInspector();
  }

  function connectSSE() {
    const es = new EventSource('/api/events');
    es.addEventListener('build_log', (ev) => {
      const d = JSON.parse(ev.data);
      const cls = d.stream === 'meta' ? 'log-meta' : d.stream === 'stderr' ? 'log-err' : '';
      appendConsole(d.line, cls);
    });
    es.addEventListener('build_diagnostic', (ev) => {
      const d = JSON.parse(ev.data);
      state.build.diagnostics.push(d);
      updateActivityPill({ status: state.build.status });
      refreshDiagnosticsMarkers();
      if (state.activeNav === 'issues') renderNavigator();
    });
    es.addEventListener('build_status', async (ev) => {
      const d = JSON.parse(ev.data);
      state.build.status = d.status;
      if (d.status === 'building') state.build.diagnostics = [];
      const full = await apiGet('/api/state');
      if (full.build) state.build = full.build;
      updateActivityPill(d);
      refreshDiagnosticsMarkers();
      if (state.activeNav === 'reports' || state.activeNav === 'issues') renderNavigator();
      if (state.activeInsp === 'toolchain') renderInspector();
    });
    es.addEventListener('debug_log', (ev) => {
      const d = JSON.parse(ev.data);
      const cls = d.stream === 'meta' ? 'log-meta' : d.stream === 'stderr' ? 'log-err' : d.stream === 'input' ? 'log-input' : '';
      appendConsole(d.line, cls);
    });
    es.addEventListener('debug_state', (ev) => {
      const d = JSON.parse(ev.data);
      state.debug = d;
      $('btn-dbg-stop').classList.toggle('enabled', d.status === 'running' || d.status === 'paused');
      renderDebugPane();
      if (d.status === 'paused' && d.stopped_file && d.stopped_line > 0) {
        openFile(d.stopped_file, d.stopped_line).then(() => refreshEditorDecorations());
      } else {
        refreshEditorDecorations();
      }
      if (state.activeNav === 'debug') renderNavigator();
    });
    es.addEventListener('breakpoints_changed', (ev) => {
      const d = JSON.parse(ev.data);
      state.debug.breakpoints = d.breakpoints || [];
      refreshEditorDecorations();
      if (state.activeNav === 'breakpoints') renderNavigator();
    });
    es.addEventListener('workspace_opened', (ev) => {
      const d = JSON.parse(ev.data);
      if (d.workspace) applyWorkspace(d.workspace);
    });
    es.addEventListener('open_profiler', (ev) => {
      const d = JSON.parse(ev.data);
      if (d.profiler) openProfilerTab(d.profiler);
    });
    es.addEventListener('open_gpu_rdg', (ev) => {
      try {
        const d = JSON.parse(ev.data);
        if (window.XCGpuRdg && window.XCGpuRdg.openWindow) {
          window.XCGpuRdg.openWindow({ view: d.view || 'rdg', path: d.path || '' });
        }
      } catch (_) {}
    });
    es.addEventListener('usb_devices', (ev) => {
      try {
        const d = JSON.parse(ev.data);
        if (window.XCDestPicker && window.XCDestPicker.applyDevices) {
          window.XCDestPicker.applyDevices(d.devices || []);
        }
      } catch (_) {}
    });
    es.addEventListener('usb_run_started', (ev) => {
      try {
        const d = JSON.parse(ev.data);
        if (d.ok) {
          const shot = (d.screenshots && d.screenshots[0]) || '';
          showToast(`真机运行成功：${d.bundle_id || 'App'}（pid=${d.pid || '?'}${shot ? '，已抓取截屏' : ''}）`);
          appendConsole(`[Device] Run OK: bundle=${d.bundle_id || ''} pid=${d.pid || ''} run_dir=${d.run_dir || ''}\n`, 'log-info');
          if (shot) appendConsole(`[Device] Screenshot: ${shot}\n`, 'log-info');
        } else if (d.error) {
          showToast(`真机运行失败：${d.error}`);
        }
      } catch (_) {}
    });
  }

  // ---- Wire UI Events ----
  function toggleNavigator() {
    const nav = $('navigator-panel');
    const collapsed = !nav.classList.contains('hidden');
    nav.classList.toggle('hidden', collapsed);
    $('sash-nav').style.display = collapsed ? 'none' : '';
    $('xc-shell').classList.toggle('nav-collapsed', collapsed);
    if (editor) setTimeout(() => editor.layout(), 20);
  }

  function bindEvents() {
    document.addEventListener('click', (e) => {
      if (activePopover && !activePopover.contains(e.target) && !e.target.closest('.xc-submenu')) closePopover();
    });

    // Suppress default WebView2 browser context menu on native IDE chrome (keep Monaco & inputs intact)
    document.addEventListener('contextmenu', (e) => {
      if (e.target.closest('#monaco-host, input, textarea, .console-output, .vars-list')) return;
      e.preventDefault();
    });

    $('btn-toggle-nav').addEventListener('click', toggleNavigator);
    $('btn-reveal-nav').addEventListener('click', toggleNavigator);

    $('btn-toggle-insp').addEventListener('click', () => {
      const hide = !$('inspector-panel').classList.contains('hidden');
      $('inspector-panel').classList.toggle('hidden', hide);
      $('sash-insp').style.display = hide ? 'none' : '';
      $('btn-toggle-insp').classList.toggle('active', !hide);
      if (editor) setTimeout(() => editor.layout(), 20);
    });

    $('btn-toggle-debug').addEventListener('click', () => {
      const hide = !$('debug-area').classList.contains('hidden');
      $('debug-area').classList.toggle('hidden', hide);
      $('sash-debug').style.display = hide ? 'none' : '';
      $('btn-toggle-debug').classList.toggle('active', !hide);
      if (editor) setTimeout(() => editor.layout(), 20);
    });

    $('btn-theme').addEventListener('click', toggleTheme);

    // Frameless Native Window Controls (Right Mac 3-Button Cluster)
    $('btn-win-min').addEventListener('click', (e) => {
      e.stopPropagation();
      if (!ipcSend('minimize')) showToast('请在独立桌面窗口中使用最小化');
    });
    $('btn-win-max').addEventListener('click', (e) => {
      e.stopPropagation();
      if (!ipcSend('maximize')) {
        if (!document.fullscreenElement) document.documentElement.requestFullscreen?.().catch(() => {});
        else document.exitFullscreen?.().catch(() => {});
      }
    });
    $('btn-win-close').addEventListener('click', (e) => {
      e.stopPropagation();
      if (!ipcSend('close')) window.close();
    });

    // Frameless Window Drag (4px threshold avoids Win32 modal loop stealing double-click) & Double-Click Maximize
    const DRAG_EXCLUDE = 'button, input, select, a, .menubar-nav, .xc-win-controls';
    let dragPending = null;
    const clearDragPending = () => { dragPending = null; };

    document.addEventListener('mousedown', (e) => {
      if (e.button !== 0 || e.detail !== 1) {
        clearDragPending();
        return;
      }
      if (!e.target.closest('[data-drag-region]') || e.target.closest(DRAG_EXCLUDE)) return;
      dragPending = { x: e.screenX, y: e.screenY };
    });

    document.addEventListener('mousemove', (e) => {
      if (!dragPending) return;
      if ((e.buttons & 1) === 0) {
        clearDragPending();
        return;
      }
      const dx = Math.abs(e.screenX - dragPending.x);
      const dy = Math.abs(e.screenY - dragPending.y);
      if (dx >= 4 || dy >= 4) {
        clearDragPending();
        ipcSend('drag_window');
      }
    });

    document.addEventListener('mouseup', clearDragPending);
    window.addEventListener('blur', clearDragPending);

    document.addEventListener('dblclick', (e) => {
      if (e.button !== 0) return;
      if (!e.target.closest('[data-drag-region]') || e.target.closest(DRAG_EXCLUDE)) return;
      e.preventDefault();
      e.stopPropagation();
      clearDragPending();
      ipcSend('maximize');
    });

    // Frameless 8-Way Edge Resize Handles
    document.querySelectorAll('[data-resize]').forEach((edge) => {
      edge.addEventListener('mousedown', (e) => {
        if (e.button !== 0) return;
        e.preventDefault();
        ipcSend(`resize:${edge.dataset.resize}`);
      });
    });

    // Integrated Xcode 26.6 Menu Bar (Click + Native Hover Switch)
    $('menubar-nav').querySelectorAll('.mb-item').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const key = btn.dataset.menu;
        if (activeMenuKey === key) {
          closePopover();
        } else {
          openMenuBarDropdown(key, btn);
        }
      });
      btn.addEventListener('mouseenter', () => {
        if (activeMenuKey && activeMenuKey !== btn.dataset.menu) {
          openMenuBarDropdown(btn.dataset.menu, btn);
        }
      });
    });

    if ($('btn-close-info')) {
      $('btn-close-info').addEventListener('click', () => $('info-modal').classList.remove('open'));
    }

    $('project-badge').addEventListener('click', () => openProjectEditorTab());
    $('btn-build').addEventListener('click', () => triggerBuild('build'));
    $('btn-run').addEventListener('click', () => {
      runCurrentTarget();
    });
    $('btn-clean').addEventListener('click', () => triggerBuild('clean'));
    $('btn-stop').addEventListener('click', async () => {
      await apiPost('/api/build/stop');
      await sendDebugAction('stop');
    });

    // Liquid Glass Capsule Popovers
    $('btn-scheme-pick').addEventListener('click', (ev) => {
      ev.stopPropagation();
      const schemes = (state.workspace && state.workspace.schemes) || [];
      openGlassMenu($('btn-scheme-pick'), {
        header: 'Schemes',
        selectedValue: state.selectedScheme,
        items: schemes.map((s) => ({
          value: s.name,
          label: s.name,
          sub: s.sdk,
          iconHtml: ICONS.blueprint(13),
        })),
        onSelect: (it) => {
          state.selectedScheme = it.value;
          syncDestWithScheme();
        },
      });
    });

    $('btn-dest-pick').addEventListener('click', (ev) => {
      ev.stopPropagation();
      if (window.XCDestPicker) {
        window.XCDestPicker.openDestinationPopover($('btn-dest-pick'));
        return;
      }
      openGlassMenu($('btn-dest-pick'), {
        header: 'Run Destinations',
        selectedValue: state.selectedDest,
        items: DESTINATIONS.map((d) => ({
          value: d.value,
          label: d.label,
          sub: d.sub,
          iconHtml: ICONS[d.icon](14),
        })),
        onSelect: (it) => {
          state.selectedDest = it.value;
          syncCapsuleUI();
        },
      });
    });

    $('btn-config-pick').addEventListener('click', (ev) => {
      ev.stopPropagation();
      const cfgs = (state.workspace && state.workspace.configurations && state.workspace.configurations.length)
        ? state.workspace.configurations
        : ['Debug', 'Release'];
      openGlassMenu($('btn-config-pick'), {
        header: 'Build Configuration',
        selectedValue: state.selectedConfig,
        items: cfgs.map((c) => ({ value: c, label: c })),
        onSelect: (it) => {
          state.selectedConfig = it.value;
          syncCapsuleUI();
          const tab = getActiveTab();
          if (tab && tab.kind === 'project') renderActiveTab();
        },
      });
    });

    $('btn-dbg-mode').addEventListener('click', (ev) => {
      ev.stopPropagation();
      openGlassMenu($('btn-dbg-mode'), {
        header: 'LLDB Backend',
        selectedValue: state.selectedDbgMode,
        items: DBG_MODES.map((m) => ({ value: m.value, label: m.label, sub: m.sub })),
        onSelect: (it) => {
          state.selectedDbgMode = it.value;
          syncCapsuleUI();
        },
      });
    });

    (function initGpuCaptureUI() {
      const btn = $('btn-gpu-capture');
      if (!btn) return;
      if (!$('xc-gpu-style')) {
        const st = document.createElement('style');
        st.id = 'xc-gpu-style';
        st.textContent = [
          '#btn-gpu-capture:hover { background: #1a86ff !important; }',
          '.xc-gpu-pop { width: 348px; max-width: 92vw; max-height: calc(100vh - 90px); overflow-y: auto; padding: 12px 13px; background: rgba(43,45,49,0.98); border-color: rgba(255,255,255,0.16); color: #e8e9ec; font-size: 12px; line-height: 1.42; }',
          '.xc-gpu-hdr { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; }',
          '.xc-gpu-title { font-size: 12.5px; font-weight: 600; color: #f2f3f5; }',
          '.xc-gpu-sub { font-size: 10.5px; color: #9a9ca3; }',
          '.xc-gpu-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin: 7px 0; }',
          '.xc-gpu-lbl { color: #d4d6da; min-width: 68px; }',
          '.xc-gpu-in, .xc-gpu-sel { background: #1e1f23; border: 1px solid rgba(255,255,255,0.18); color: #eceef2; border-radius: 6px; padding: 4px 7px; font-size: 12px; outline: none; }',
          '.xc-gpu-in:focus, .xc-gpu-sel:focus { border-color: #007aff; }',
          '.xc-gpu-desc { color: #9a9ca3; font-size: 11px; margin: 8px 0 10px; line-height: 1.4; }',
          '.xc-gpu-sec { border-top: 1px solid rgba(255,255,255,0.09); margin-top: 9px; padding-top: 9px; }',
          '.xc-gpu-status { border-radius: 7px; padding: 8px 9px; background: rgba(0,0,0,0.22); border: 1px solid rgba(255,255,255,0.08); margin: 8px 0; }',
          '.xc-gpu-dot { display: inline-block; width: 7px; height: 7px; border-radius: 50%; margin-right: 6px; vertical-align: 1px; }',
          '.xc-gpu-btn { display: inline-flex; align-items: center; justify-content: center; gap: 5px; border-radius: 6px; border: 1px solid rgba(255,255,255,0.18); background: #3a3c42; color: #f0f1f4; padding: 5px 10px; font-size: 11.5px; cursor: default; text-decoration: none; user-select: none; }',
          '.xc-gpu-btn:hover { background: #4a4d55; }',
          '.xc-gpu-btn.primary { background: #007aff; border-color: #007aff; color: #fff; font-weight: 600; width: 100%; height: 30px; font-size: 12.5px; }',
          '.xc-gpu-btn.primary:hover { background: #1a86ff; }',
          '.xc-gpu-btn.primary:disabled { opacity: 0.45; pointer-events: none; }',
          '.xc-gpu-btn.secondary { width: 100%; margin-bottom: 7px; }',
          '.xc-gpu-item { display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 5px 0; border-bottom: 1px solid rgba(255,255,255,0.05); font-size: 11px; }',
          '.xc-gpu-a { color: #3ea6ff; text-decoration: none; cursor: default; padding: 2px 4px; border-radius: 4px; white-space: nowrap; }',
          '.xc-gpu-a:hover { background: rgba(62,166,255,0.14); }',
          '.xc-gpu-hint { font-size: 10.5px; color: #c9a15b; margin-top: 6px; line-height: 1.38; }',
          '.xc-gpu-ok { color: #42d77d; }',
          '.xc-gpu-err { color: #ff7a70; }',
        ].join('\n');
        document.head.appendChild(st);
      }

      async function gpuReq(url, body, timeoutMs) {
        const ctrl = new AbortController();
        const tm = setTimeout(() => ctrl.abort(), timeoutMs || 60000);
        try {
          const opt = { signal: ctrl.signal, method: body ? 'POST' : 'GET' };
          if (body) {
            opt.headers = { 'Content-Type': 'application/json' };
            opt.body = JSON.stringify(body);
          }
          const r = await fetch(url, opt);
          return await r.json().catch(() => ({ ok: false, error: 'HTTP ' + r.status }));
        } catch (e) {
          return { ok: false, error: (e && e.name === 'AbortError') ? '请求超时（后端无响应，请稍后重试）' : String((e && e.message) || e) };
        } finally {
          clearTimeout(tm);
        }
      }

      function fmtMB(b) {
        const n = Number(b || 0);
        if (!n) return '0 MB';
        return (n / (1024 * 1024)).toFixed(n > 10 * 1024 * 1024 ? 0 : 1) + ' MB';
      }

      function openGpuPopover() {
        closePopover();
        const pop = document.createElement('div');
        pop.className = 'xc-popover xc-gpu-pop';
        pop.innerHTML = [
          '<div class="xc-gpu-hdr">',
          '  <span style="display:inline-flex;color:#fff;background:#007aff;border-radius:6px;padding:4px 5px;line-height:1">',
          '    <svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor"><path d="M9.2 5.2 10.5 3.4h3l1.3 1.8h3.4c1.3 0 2.3 1 2.3 2.3v9.6c0 1.3-1 2.3-2.3 2.3H5.8c-1.3 0-2.3-1-2.3-2.3V7.5c0-1.3 1-2.3 2.3-2.3h3.4zm2.8 4a4.2 4.2 0 1 0 0 8.4 4.2 4.2 0 0 0 0-8.4zm0 1.9a2.3 2.3 0 1 1 0 4.6 2.3 2.3 0 0 1 0-4.6z"/></svg>',
          '  </span>',
          '  <div><div class="xc-gpu-title">Metal GPU Trace &amp; RDG 调试器</div><div class="xc-gpu-sub">Windows 本地离线分析 · .gputrace / 实时 GPU Counters</div></div>',
          '</div>',
          '<div style="display:flex;gap:6px;margin-bottom:8px">',
          '  <button class="xc-gpu-btn primary" id="gpu-open-rdg" style="flex:1">打开 RDG 调试器</button>',
          '  <button class="xc-gpu-btn" id="gpu-open-live" style="flex:1;height:30px">实时 GPU Counters</button>',
          '</div>',
          '<button class="xc-gpu-btn secondary" id="gpu-open-local">打开本地 .gputrace 文件…</button>',
          '<div id="gpu-msg" style="margin-top:6px;font-size:11.5px;display:none"></div>',
          '<div class="xc-gpu-sec" id="gpu-hist-sec"><div style="color:#b8bac2;font-weight:600;font-size:11px;margin-bottom:4px">本地 captures 目录 (.gputrace)</div><div id="gpu-hist" style="color:#8f9198;font-size:11px">加载中…</div></div>',
          '<div class="xc-gpu-hint">所有帧分析（RDG 依赖图、RT 纹理预览、TBDR 带宽洞察）均在 Windows 本地 XCodeCross IDE 内离线完成，本地目录：D:\\XCodeCross\\captures\\。</div>',
        ].join('\n');
        pop.addEventListener('click', (e) => e.stopPropagation());
        pop.addEventListener('mousedown', (e) => e.stopPropagation());
        document.body.appendChild(pop);
        activePopover = pop;
        btn.style.background = '#0a84ff';

        const msgEl = pop.querySelector('#gpu-msg');
        const histEl = pop.querySelector('#gpu-hist');
        function showMsg(html, isErr) {
          msgEl.style.display = html ? '' : 'none';
          msgEl.className = isErr ? 'xc-gpu-err' : '';
          msgEl.innerHTML = html || '';
        }

        pop.querySelector('#gpu-open-rdg').addEventListener('click', () => {
          closePopover();
          if (window.XCGpuRdg) window.XCGpuRdg.openWindow({ view: 'rdg' });
        });
        pop.querySelector('#gpu-open-live').addEventListener('click', () => {
          closePopover();
          if (window.XCGpuRdg) window.XCGpuRdg.openWindow({ view: 'live' });
        });
        pop.querySelector('#gpu-open-local').addEventListener('click', () => {
          closePopover();
          $('btn-open').click();
        });

        async function refreshHistory() {
          const r = await gpuReq('/api/gpu/capture/list', null, 15000);
          if (!pop.isConnected) return;
          const items = (r && r.ok && Array.isArray(r.items)) ? r.items.slice(0, 6) : [];
          if (!items.length) {
            histEl.innerHTML = '<span style="color:#8f9198">D:\\XCodeCross\\captures\\ 下暂无本地 .gputrace</span>';
            return;
          }
          histEl.innerHTML = items.map((it) => {
            const pEnc = encodeURIComponent(it.path);
            const short = (it.name || '').replace(/\.gputrace(\.zip)?$/i, '');
            const label = short.length > 28 ? ('…' + short.slice(-27)) : short;
            return '<div class="xc-gpu-item"><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:168px" title="' +
              escHtml(it.name || '') + '">' + escHtml(label) + '</span>' +
              '<span style="color:#9a9ca3;flex:0 0 auto">' + fmtMB(it.bytes) + '</span>' +
              '<span style="flex:0 0 auto"><a class="xc-gpu-a" data-rdg="' + escHtml(it.path) + '" style="color:#818cf8;font-weight:600">RDG</a>' +
              '<a class="xc-gpu-a" data-res="' + escHtml(it.path) + '">资源</a>' +
              '<a class="xc-gpu-a" data-reveal="' + escHtml(it.path) + '">目录</a>' +
              '<a class="xc-gpu-a" href="/api/gpu/capture/download?path=' + pEnc + '" download>下载</a></span></div>';
          }).join('');
          histEl.querySelectorAll('[data-rdg]').forEach((el) => {
            el.addEventListener('click', () => {
              const p = el.getAttribute('data-rdg') || '';
              closePopover();
              if (window.XCGpuRdg) window.XCGpuRdg.openWindow({ view: 'rdg', path: p });
            });
          });
          histEl.querySelectorAll('[data-res]').forEach((el) => {
            el.addEventListener('click', () => {
              const p = el.getAttribute('data-res') || '';
              closePopover();
              if (window.XCGpuRdg) window.XCGpuRdg.openWindow({ view: 'resources', path: p });
            });
          });
          histEl.querySelectorAll('[data-reveal]').forEach((el) => {
            el.addEventListener('click', async () => {
              const r2 = await gpuReq('/api/gpu/capture/reveal-local', { path: el.getAttribute('data-reveal') }, 15000);
              showMsg(r2.ok ? escHtml(r2.hint || '已在 Windows 资源管理器中显示。') : ('打开本地目录失败：' + escHtml(r2.error || '')), !r2.ok);
            });
          });
        }

        refreshHistory();

        const rect = btn.getBoundingClientRect();
        const pr = pop.getBoundingClientRect();
        let left = rect.left;
        if (left + pr.width > window.innerWidth - 10) left = window.innerWidth - pr.width - 10;
        left = Math.max(8, left);
        let top = rect.bottom + 6;
        if (top + pr.height > window.innerHeight - 8) top = Math.max(8, rect.top - pr.height - 6);
        pop.style.left = left + 'px';
        pop.style.top = top + 'px';
      }

      btn.addEventListener('click', (ev) => {
        ev.stopPropagation();
        const cur = activePopover;
        if (cur && cur.classList.contains('xc-gpu-pop')) {
          closePopover();
          btn.style.background = '#007aff';
        } else {
          openGpuPopover();
        }
      });
    })();

    $('btn-jump-symbols').addEventListener('click', (ev) => {
      ev.stopPropagation();
      const tab = getActiveTab();
      const syms = (tab && tab.symbols) || [];
      openGlassMenu($('btn-jump-symbols'), {
        header: 'Document Symbols',
        alignRight: true,
        items: syms.map((s) => ({
          value: String(s.line),
          label: s.name,
          sub: `:${s.line}`,
          iconHtml: s.kind === 'mark' ? '' : ICONS.inspSymbols(12),
        })),
        onSelect: (it) => {
          const ln = parseInt(it.value, 10);
          $('lbl-jump-sym').textContent = it.label;
          if (ln > 0 && editor) {
            editor.revealLineInCenter(ln);
            editor.setPosition({ lineNumber: ln, column: 1 });
            editor.focus();
          }
        },
      });
    });

    $('btn-nav-back').addEventListener('click', () => {
      if (state.tabHistoryIdx > 0) {
        state.tabHistoryIdx--;
        const id = state.tabHistory[state.tabHistoryIdx];
        if (state.tabs.some((t) => t.id === id)) activateTab(id, { recordHistory: false });
        updateHistoryButtons();
      }
    });
    $('btn-nav-fwd').addEventListener('click', () => {
      if (state.tabHistoryIdx < state.tabHistory.length - 1) {
        state.tabHistoryIdx++;
        const id = state.tabHistory[state.tabHistoryIdx];
        if (state.tabs.some((t) => t.id === id)) activateTab(id, { recordHistory: false });
        updateHistoryButtons();
      }
    });

    $('btn-save').addEventListener('click', saveActiveTab);
    $('btn-minimap').addEventListener('click', () => {
      state.minimapEnabled = !state.minimapEnabled;
      $('btn-minimap').classList.toggle('active', state.minimapEnabled);
      if (editor) editor.updateOptions({ minimap: { enabled: state.minimapEnabled } });
    });

    $('btn-plist-mode').addEventListener('click', () => {
      const tab = getActiveTab();
      if (tab && tab.fileData && tab.fileData.kind === 'plist') {
        tab.plistMode = tab.plistMode === 'table' ? 'code' : 'table';
        renderActiveTab();
      }
    });

    $('nav-tab-bar').querySelectorAll('.nav-tab').forEach((btn) => {
      btn.addEventListener('click', () => {
        $('nav-tab-bar').querySelectorAll('.nav-tab').forEach((b) => b.classList.remove('active'));
        btn.classList.add('active');
        state.activeNav = btn.dataset.nav;
        renderNavigator();
      });
    });

    $('insp-tab-bar').querySelectorAll('.nav-tab').forEach((btn) => {
      btn.addEventListener('click', () => {
        $('insp-tab-bar').querySelectorAll('.nav-tab').forEach((b) => b.classList.remove('active'));
        btn.classList.add('active');
        state.activeInsp = btn.dataset.insp;
        renderInspector();
      });
    });

    document.querySelectorAll('[data-dpane]').forEach((btn) => {
      btn.addEventListener('click', () => {
        document.querySelectorAll('[data-dpane]').forEach((b) => b.classList.remove('active'));
        btn.classList.add('active');
        state.activeDbgPane = btn.dataset.dpane;
        renderDebugPane();
      });
    });

    $('nav-filter').addEventListener('input', () => {
      if (state.activeNav === 'project') renderNavigator();
    });
    $('btn-filter-clear').addEventListener('click', () => {
      $('nav-filter').value = '';
      renderNavigator();
    });

    $('pill-err').addEventListener('click', () => document.querySelector('[data-nav="issues"]').click());
    $('pill-warn').addEventListener('click', () => document.querySelector('[data-nav="issues"]').click());

    $('btn-new-file').addEventListener('click', () => {
      if (!state.workspace) return;
      openInputDialog({
        title: '新建源码文件',
        fields: [{ key: 'rel', label: '相对工程目录的路径', placeholder: '例如 Renderer/MyHelper.m 或 Renderer/Shaders/Custom.metal' }],
        onSubmit: async ({ rel }) => {
          if (!rel) return;
          const full = state.workspace.project_dir + '\\' + rel.replace(/\//g, '\\');
          const r = await apiPost('/api/file/create', { path: full, content: '// Created in XCodeCross IDE\n' });
          if (r.ok) { showToast(`已创建 ${rel}`); openFile(full); }
          else appendConsole(`[New File Error] ${r.error}\n`, 'log-err');
        },
      });
    });

    // Debug controls
    $('btn-dbg-start').addEventListener('click', startDebugger);
    $('btn-dbg-cont').addEventListener('click', () => sendDebugAction('continue'));
    $('btn-dbg-pause').addEventListener('click', () => sendDebugAction('pause'));
    $('btn-dbg-over').addEventListener('click', () => sendDebugAction('step_over'));
    $('btn-dbg-into').addEventListener('click', () => sendDebugAction('step_into'));
    $('btn-dbg-out').addEventListener('click', () => sendDebugAction('step_out'));
    $('btn-dbg-stop').addEventListener('click', () => sendDebugAction('stop'));
    $('btn-clear-console').addEventListener('click', () => { $('console-output').textContent = ''; });
    $('lldb-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && e.target.value.trim()) {
        sendDebugAction('console', e.target.value.trim());
        e.target.value = '';
      }
    });

    // Open modal
    $('btn-open').addEventListener('click', () => {
      const box = $('recent-list');
      box.innerHTML = '';
      for (const r of state.recent || []) {
        const d = document.createElement('div');
        d.className = 'nav-item-card';
        d.innerHTML = `<div style="display:flex;align-items:center;gap:7px">${renderFileIcon('xcodeproj', 14)}<b>${escHtml(r.name)}</b></div><div class="nav-item-sub" style="padding-left:21px">${escHtml(r.path)}</div>`;
        d.addEventListener('click', () => openFromPath(r.path));
        box.appendChild(d);
      }
      $('open-modal').classList.add('open');
      $('open-path-input').focus();
    });
    $('btn-close-open').addEventListener('click', () => $('open-modal').classList.remove('open'));
    $('btn-do-open').addEventListener('click', () => openFromPath($('open-path-input').value.trim()));
    $('open-path-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') openFromPath(e.target.value.trim());
    });

    // Click backdrop to close modals
    ['open-modal', 'input-modal', 'info-modal'].forEach((mid) => {
      const el = $(mid);
      if (el) el.addEventListener('click', (ev) => {
        if (ev.target === el) el.classList.remove('open');
      });
    });

    // Global keyboard shortcuts
    window.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        if (window.XCDestPicker && window.XCDestPicker.handleEscape()) { e.preventDefault(); return; }
        closePopover();
        ['open-modal', 'input-modal', 'info-modal'].forEach((mid) => {
          const el = $(mid);
          if (el) el.classList.remove('open');
        });
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.shiftKey && (e.code === 'Digit2' || e.key === '@' || e.key === '2')) {
        e.preventDefault();
        if (window.XCDestPicker) window.XCDestPicker.openManageModal();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key === '0') { e.preventDefault(); toggleNavigator(); }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'o') { e.preventDefault(); $('btn-open').click(); }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') { e.preventDefault(); saveActiveTab(); }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'w') {
        e.preventDefault();
        if (state.activeTabId) closeTab(state.activeTabId);
      }
      if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        triggerBuild('clean');
      } else if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === 'f') {
        e.preventDefault();
        focusWorkspaceFind();
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'b') {
        e.preventDefault();
        triggerBuild('build');
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'r') {
        e.preventDefault();
        runCurrentTarget();
      } else if ((e.ctrlKey || e.metaKey) && e.key === '.') {
        e.preventDefault();
        $('btn-stop').click();
      }
      if (e.key === 'F5') { e.preventDefault(); state.debug.status === 'paused' ? sendDebugAction('continue') : startDebugger(); }
      if (e.key === 'F9') { e.preventDefault(); toggleBreakpointAtCursor(); }
      if (e.key === 'F10') { e.preventDefault(); sendDebugAction('step_over'); }
      if (e.key === 'F11') { e.preventDefault(); sendDebugAction('step_into'); }
    });
  }

  // ---- Integrated Xcode 26.6 Menu Bar Engine ----
  function toggleTheme() {
    state.theme = state.theme === 'xcode-dark' ? 'xcode-light' : 'xcode-dark';
    const isLight = state.theme === 'xcode-light';
    document.body.classList.toggle('theme-light', isLight);
    const mc = $('meta-theme-color');
    if (mc) mc.content = isLight ? '#e5e8ef' : '#13151b';
    if (monacoReady) window.monaco.editor.setTheme(state.theme);
    ipcSend(isLight ? 'theme:light' : 'theme:dark');
  }

  function switchNavigatorTab(navKey) {
    if ($('navigator-panel').classList.contains('hidden')) toggleNavigator();
    const btn = $('nav-tab-bar').querySelector(`[data-nav="${navKey}"]`);
    if (btn) btn.click();
  }

  function focusWorkspaceFind() {
    switchNavigatorTab('find');
    setTimeout(() => {
      const inp = $('nav-body').querySelector('input');
      if (inp) { inp.focus(); inp.select(); }
    }, 30);
  }

  function runEditorAction(actionId) {
    if (!editor) return;
    editor.focus();
    const act = editor.getAction(actionId);
    if (act) act.run();
    else editor.trigger('menu', actionId, null);
  }

  function toggleBreakpointAtCursor() {
    const tab = getActiveTab();
    if (!tab || tab.kind !== 'file' || !editor) return;
    const pos = editor.getPosition();
    if (pos && pos.lineNumber > 0) toggleBreakpoint(tab.path, pos.lineNumber);
  }

  function resetSplitLayout() {
    $('navigator-panel').style.width = '';
    $('inspector-panel').style.width = '';
    $('debug-area').style.height = '';
    $('debug-vars-pane').style.width = '';
    $('navigator-panel').classList.remove('hidden');
    $('sash-nav').style.display = '';
    $('xc-shell').classList.remove('nav-collapsed');
    $('inspector-panel').classList.remove('hidden');
    $('sash-insp').style.display = '';
    $('btn-toggle-insp').classList.add('active');
    $('debug-area').classList.remove('hidden');
    $('sash-debug').style.display = '';
    $('btn-toggle-debug').classList.add('active');
    if (editor) setTimeout(() => editor.layout(), 25);
    showToast('已重置面板布局');
  }

  function showInfoModal(title, html) {
    $('info-modal-title').textContent = title;
    $('info-modal-body').innerHTML = html;
    $('info-modal').classList.add('open');
  }

  function buildMenuItems(key) {
    const navVisible = !$('navigator-panel').classList.contains('hidden');
    const dbgVisible = !$('debug-area').classList.contains('hidden');
    const inspVisible = !$('inspector-panel').classList.contains('hidden');
    const activeTab = getActiveTab();
    const isCodeTab = !!(activeTab && activeTab.kind === 'file');
    const isPlistTab = !!(activeTab && activeTab.fileData && activeTab.fileData.kind === 'plist');

    switch (key) {
      case 'xcross':
        return [
          {
            label: 'About XCodeCross IDE',
            action: () => {
              const prof = (state.doctor && state.doctor.active_profile && state.doctor.active_profile.name) || 'Active Apple SDK Profile';
              showInfoModal('关于 XCodeCross IDE', `
                <div style="display:flex;align-items:center;gap:14px;margin-bottom:14px">
                  <div style="flex-shrink:0">${ICONS.blueprint(42)}</div>
                  <div>
                    <div style="font-size:15px;font-weight:700">XCodeCross IDE</div>
                    <div style="font-size:12px;color:var(--text-secondary);margin-top:2px">Windows 原生 Apple 交叉编译 / 调试 / Profiler 集成开发环境</div>
                    <div style="font-size:11px;color:var(--text-muted);margin-top:4px;font-family:var(--font-mono)">XCodeCross Liquid Glass UI · Frameless WebView2 Host · ${escHtml(prof)}</div>
                  </div>
                </div>
                <div class="phase-box" style="margin-bottom:0;font-size:12px;color:var(--text-secondary)">
                  支持 <code>.xcodeproj</code> / <code>.xcworkspace</code> AST 解析、ObjC/ObjC++/Metal/Swift 语法着色、Universal arm64+x86_64 增量编译、LLDB 真断点调试与 Instruments / Crash 性能分析。
                </div>
              `);
            },
          },
          { sep: true },
          {
            label: 'Check Toolchain (xcross doctor)',
            action: () => {
              if (!inspVisible) $('btn-toggle-insp').click();
              const btn = $('insp-tab-bar').querySelector('[data-insp="toolchain"]');
              if (btn) btn.click();
              loadDoctor();
              showToast('正在刷新 XCodeCross 工具链诊断');
            },
          },
          {
            label: state.theme === 'xcode-dark' ? 'Switch to Light Appearance' : 'Switch to Dark Appearance',
            action: toggleTheme,
          },
          { sep: true },
          {
            label: 'Open Developer Tools',
            action: () => { if (!ipcSend('devtools')) showToast('按 F12 打开浏览器开发者工具'); },
          },
          { label: 'Reload IDE Window', action: () => location.reload() },
          { sep: true },
          { label: 'Quit XCodeCross IDE', shortcut: 'Alt+F4', action: () => { if (!ipcSend('close')) window.close(); } },
        ];

      case 'file': {
        const recentItems = (state.recent || []).slice(0, 6).map((r) => ({
          label: `Open Recent: ${r.name}`,
          action: () => openFromPath(r.path),
        }));
        return [
          { label: 'New File…', action: () => $('btn-new-file').click(), disabled: !state.workspace },
          { label: 'Open Project / File / Profiler…', shortcut: 'Ctrl+O', action: () => $('btn-open').click() },
          ...(recentItems.length ? [{ sep: true }, ...recentItems] : []),
          { sep: true },
          { label: 'Save', shortcut: 'Ctrl+S', action: saveActiveTab, disabled: !isCodeTab },
          { label: 'Close Tab', shortcut: 'Ctrl+W', action: () => { if (state.activeTabId) closeTab(state.activeTabId); }, disabled: !state.activeTabId },
          { sep: true },
          { label: 'Close Window', action: () => { if (!ipcSend('close')) window.close(); } },
        ];
      }

      case 'edit':
        return [
          { label: 'Undo', shortcut: 'Ctrl+Z', action: () => runEditorAction('undo'), disabled: !isCodeTab },
          { label: 'Redo', shortcut: 'Ctrl+Y', action: () => runEditorAction('redo'), disabled: !isCodeTab },
          { sep: true },
          { label: 'Cut', shortcut: 'Ctrl+X', action: () => { if (editor) { editor.focus(); document.execCommand('cut'); } }, disabled: !isCodeTab },
          { label: 'Copy', shortcut: 'Ctrl+C', action: () => { if (editor) { editor.focus(); document.execCommand('copy'); } }, disabled: !isCodeTab },
          { label: 'Select All', shortcut: 'Ctrl+A', action: () => runEditorAction('editor.action.selectAll'), disabled: !isCodeTab },
          { sep: true },
          { label: 'Format Document', shortcut: 'Shift+Alt+F', action: () => runEditorAction('editor.action.formatDocument'), disabled: !isCodeTab },
        ];

      case 'view':
        return [
          { label: 'Project Navigator', checked: navVisible && state.activeNav === 'project', action: () => switchNavigatorTab('project') },
          { label: 'Source Control Navigator', checked: navVisible && state.activeNav === 'git', action: () => switchNavigatorTab('git') },
          { label: 'Find Navigator', checked: navVisible && state.activeNav === 'find', action: () => switchNavigatorTab('find') },
          { label: 'Issue Navigator', checked: navVisible && state.activeNav === 'issues', action: () => switchNavigatorTab('issues') },
          { label: 'Debug Navigator', checked: navVisible && state.activeNav === 'debug', action: () => switchNavigatorTab('debug') },
          { label: 'Breakpoint Navigator', checked: navVisible && state.activeNav === 'breakpoints', action: () => switchNavigatorTab('breakpoints') },
          { label: 'Report Navigator', checked: navVisible && state.activeNav === 'reports', action: () => switchNavigatorTab('reports') },
          { label: 'Profiler / Instruments', checked: navVisible && state.activeNav === 'profiler', action: () => switchNavigatorTab('profiler') },
          { sep: true },
          { label: navVisible ? 'Hide Navigator' : 'Show Navigator', shortcut: 'Ctrl+0', checked: navVisible, action: toggleNavigator },
          { label: dbgVisible ? 'Hide Debug Area' : 'Show Debug Area', checked: dbgVisible, action: () => $('btn-toggle-debug').click() },
          { label: inspVisible ? 'Hide Inspectors' : 'Show Inspectors', checked: inspVisible, action: () => $('btn-toggle-insp').click() },
          { sep: true },
          { label: 'Dark Appearance', checked: state.theme === 'xcode-dark', action: () => { if (state.theme !== 'xcode-dark') toggleTheme(); } },
          { label: 'Light Appearance', checked: state.theme === 'xcode-light', action: () => { if (state.theme !== 'xcode-light') toggleTheme(); } },
        ];

      case 'find':
        return [
          { label: 'Find in File…', shortcut: 'Ctrl+F', action: () => runEditorAction('actions.find'), disabled: !isCodeTab },
          { label: 'Find and Replace…', shortcut: 'Ctrl+H', action: () => runEditorAction('editor.action.startFindReplaceAction'), disabled: !isCodeTab },
          { sep: true },
          { label: 'Find in Workspace…', shortcut: 'Ctrl+Shift+F', action: focusWorkspaceFind },
          { label: 'Jump to Symbol…', action: () => $('btn-jump-symbols').click(), disabled: !isCodeTab },
        ];

      case 'navigate':
        return [
          { label: 'Go Back', action: () => $('btn-nav-back').click(), disabled: state.tabHistoryIdx <= 0 },
          { label: 'Go Forward', action: () => $('btn-nav-fwd').click(), disabled: state.tabHistoryIdx >= state.tabHistory.length - 1 },
          { sep: true },
          { label: 'Open Project Settings', action: openProjectEditorTab, disabled: !state.workspace },
          { label: 'Go to Line…', shortcut: 'Ctrl+G', action: () => runEditorAction('editor.action.gotoLine'), disabled: !isCodeTab },
          {
            label: 'Reveal in Project Navigator',
            disabled: !isCodeTab,
            action: () => {
              switchNavigatorTab('project');
              if (activeTab && activeTab.path) {
                state.selectedTreeId = activeTab.path;
                renderNavigator();
              }
            },
          },
        ];

      case 'editor':
        return [
          { label: 'Minimap', checked: state.minimapEnabled, action: () => $('btn-minimap').click() },
          {
            label: 'Word Wrap',
            checked: state.wordWrap,
            action: () => {
              state.wordWrap = !state.wordWrap;
              if (editor) editor.updateOptions({ wordWrap: state.wordWrap ? 'on' : 'off' });
            },
          },
          { sep: true },
          { label: 'Toggle Line Comment', shortcut: 'Ctrl+/', action: () => runEditorAction('editor.action.commentLine'), disabled: !isCodeTab },
          { label: 'Fold All', action: () => runEditorAction('editor.foldAll'), disabled: !isCodeTab },
          { label: 'Unfold All', action: () => runEditorAction('editor.unfoldAll'), disabled: !isCodeTab },
          { sep: true },
          { label: 'Switch Plist Table / Raw XML', action: () => $('btn-plist-mode').click(), disabled: !isPlistTab },
        ];

      case 'product': {
        const schemes = (state.workspace && state.workspace.schemes) || [];
        const schemeItems = schemes.map((s) => ({
          label: s.name,
          sub: s.sdk || '',
          checked: state.selectedScheme === s.name,
          iconHtml: ICONS.blueprint(13),
          action: () => { state.selectedScheme = s.name; syncDestWithScheme(); },
        }));
        const destSubmenu = () => (window.XCDestPicker
          ? window.XCDestPicker.getMenuItems()
          : DESTINATIONS.map((d) => ({
            label: d.label,
            sub: d.sub || '',
            checked: state.selectedDest === d.value,
            iconHtml: ICONS[d.icon](13),
            action: () => { state.selectedDest = d.value; state.selectedDestMeta = null; syncCapsuleUI(); },
          })));
        return [
          { label: 'Run', shortcut: 'Ctrl+R', action: runCurrentTarget, disabled: !state.workspace },
          { label: 'Build', shortcut: 'Ctrl+B', action: () => triggerBuild('build'), disabled: !state.workspace },
          { label: 'Clean Build Folder', shortcut: 'Ctrl+Shift+K', action: () => triggerBuild('clean'), disabled: !state.workspace },
          { label: 'Stop', shortcut: 'Ctrl+.', action: () => $('btn-stop').click() },
          { sep: true },
          ...(schemeItems.length ? [{ label: 'Scheme', submenu: schemeItems }] : []),
          { label: 'Destination', submenu: destSubmenu },
          { sep: true },
          {
            label: 'Configuration: Debug',
            checked: state.selectedConfig === 'Debug',
            action: () => { state.selectedConfig = 'Debug'; syncCapsuleUI(); },
          },
          {
            label: 'Configuration: Release',
            checked: state.selectedConfig === 'Release',
            action: () => { state.selectedConfig = 'Release'; syncCapsuleUI(); },
          },
          { sep: true },
          { label: 'Devices & Signing (Windows USB)…', shortcut: 'Ctrl+Shift+2', action: () => { if (window.XCDestPicker) window.XCDestPicker.openManageModal(); } },
        ];
      }

      case 'debug':
        return [
          { label: 'Start LLDB Debugging', shortcut: 'F5', action: startDebugger },
          { label: 'Continue', action: () => sendDebugAction('continue') },
          { label: 'Pause', action: () => sendDebugAction('pause') },
          { sep: true },
          { label: 'Step Over', shortcut: 'F10', action: () => sendDebugAction('step_over') },
          { label: 'Step Into', shortcut: 'F11', action: () => sendDebugAction('step_into') },
          { label: 'Step Out', action: () => sendDebugAction('step_out') },
          { label: 'Stop Debugging', action: () => sendDebugAction('stop') },
          { sep: true },
          { label: 'Toggle Breakpoint at Current Line', shortcut: 'F9', action: toggleBreakpointAtCursor, disabled: !isCodeTab },
          {
            label: 'Clear All Breakpoints',
            disabled: !(state.debug.breakpoints && state.debug.breakpoints.length),
            action: async () => {
              for (const bp of [...(state.debug.breakpoints || [])]) {
                await apiPost('/api/debug/breakpoint/toggle', { file: bp.file, line: bp.line });
              }
              showToast('已清空所有断点');
            },
          },
          { sep: true },
          { label: 'Metal RDG 调试器 (新建独立窗口)', action: () => { if (window.XCGpuRdg) window.XCGpuRdg.openWindow({ view: 'rdg' }); } },
          { label: '实时 GPU Counters (本机 / USB 真机)', action: () => { if (window.XCGpuRdg) window.XCGpuRdg.openWindow({ view: 'live' }); } },
          { label: 'Clear Console', action: () => $('btn-clear-console').click() },
        ];

      case 'integrate':
        return [
          { label: 'Refresh Git Status', action: () => { refreshGitStatus(); showToast('已刷新 Git 变更状态'); } },
          { label: 'Open Source Control Navigator', action: () => switchNavigatorTab('git') },
        ];

      case 'window':
        return [
          { label: 'Minimize', action: () => $('btn-win-min').click() },
          { label: state.windowMaximized ? 'Restore Window' : 'Zoom / Maximize', action: () => $('btn-win-max').click() },
          { label: 'Toggle Fullscreen', action: () => { if (!ipcSend('fullscreen')) $('btn-win-max').click(); } },
          { sep: true },
          { label: 'Reset Split Pane Layout', action: resetSplitLayout },
          { sep: true },
          {
            label: 'Metal RDG 调试器 (新建独立窗口)',
            action: () => { if (window.XCGpuRdg) window.XCGpuRdg.openWindow({ view: 'rdg' }); },
          },
          {
            label: '实时 GPU Counters (本机 / USB 真机)',
            action: () => { if (window.XCGpuRdg) window.XCGpuRdg.openWindow({ view: 'live' }); },
          },
          {
            label: '并排平铺所有 RDG 窗口',
            action: () => { apiPost('/api/gpu/rdg/window/arrange', { mode: 'tile' }).catch(() => {}); },
          },
          {
            label: '已打开的 RDG 窗口',
            submenu: () => {
              const wins = window.__XCRdgOpenWindows || [];
              if (!wins.length) return [{ label: '暂无已打开的 RDG 窗口', disabled: true }];
              return wins.map((w) => ({
                label: w.title || ('Metal RDG #' + w.winSeq),
                action: () => { apiPost('/api/gpu/rdg/window/focus', { winId: w.winId }).catch(() => {}); },
              }));
            },
          },
          { sep: true },
          { label: 'Devices & Signing (Windows USB)', shortcut: 'Ctrl+Shift+2', action: () => { if (window.XCDestPicker) window.XCDestPicker.openManageModal(); } },
        ];

      case 'help':
        return [
          {
            label: 'Keyboard Shortcuts',
            action: () => showInfoModal('快捷键参考', `
              <table class="xc-table">
                <thead><tr><th>功能</th><th>快捷键</th></tr></thead>
                <tbody>
                  <tr><td>编译工程 (Build)</td><td><code>Ctrl + B</code></td></tr>
                  <tr><td>编译并运行 (Run)</td><td><code>Ctrl + R</code></td></tr>
                  <tr><td>清理构建目录 (Clean)</td><td><code>Ctrl + Shift + K</code></td></tr>
                  <tr><td>停止构建 / 调试</td><td><code>Ctrl + .</code></td></tr>
                  <tr><td>保存当前文件</td><td><code>Ctrl + S</code></td></tr>
                  <tr><td>关闭当前标签页</td><td><code>Ctrl + W</code></td></tr>
                  <tr><td>显示 / 隐藏左侧导航栏</td><td><code>Ctrl + 0</code></td></tr>
                  <tr><td>全局搜索</td><td><code>Ctrl + Shift + F</code></td></tr>
                  <tr><td>启动 / 继续 LLDB 调试</td><td><code>F5</code></td></tr>
                  <tr><td>切换当前行断点</td><td><code>F9</code></td></tr>
                  <tr><td>单步跳过 / 进入</td><td><code>F10</code> / <code>F11</code></td></tr>
                </tbody>
              </table>
            `),
          },
          { label: 'Check Toolchain Environment (xcross doctor)', action: () => {
            if (!inspVisible) $('btn-toggle-insp').click();
            const btn = $('insp-tab-bar').querySelector('[data-insp="toolchain"]');
            if (btn) btn.click();
            loadDoctor();
          }},
          { sep: true },
          { label: 'Reload UI', action: () => location.reload() },
        ];

      default:
        return [];
    }
  }

  function openMenuBarDropdown(key, anchorEl) {
    closePopover();
    activeMenuKey = key;
    anchorEl.classList.add('active');
    if (window.XCDestPicker) {
      window.XCDestPicker.fetchCatalog(false);
    }
    if (key === 'window') {
      fetch('/api/gpu/rdg/windows').then((r) => r.json()).then((j) => {
        if (j && j.ok && Array.isArray(j.windows)) window.__XCRdgOpenWindows = j.windows;
      }).catch(() => {});
    }

    const hoverTimers = new Map();

    function closeSubmenusFromDepth(depth) {
      document.querySelectorAll('.xc-submenu').forEach((el) => {
        if (Number(el.dataset.depth || 1) >= depth) el.remove();
      });
      document.querySelectorAll('.xc-pop-item.sub-open').forEach((el) => {
        const d = Number(el.dataset.subDepth || 1);
        if (d >= depth) {
          el.classList.remove('sub-open');
          el.setAttribute('aria-expanded', 'false');
        }
      });
    }

    function positionSubmenu(sub, btn) {
      const r = btn.getBoundingClientRect();
      const sr = sub.getBoundingClientRect();
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      let left = r.right - 2;
      if (left + sr.width > vw - 8) left = Math.max(8, r.left - sr.width + 2);
      let top = r.top - 6;
      if (top + sub.offsetHeight > vh - 10) top = Math.max(10, vh - 10 - sub.offsetHeight);
      const maxH = Math.max(160, vh - 12 - top);
      sub.style.maxHeight = `${maxH}px`;
      sub.style.left = `${left}px`;
      sub.style.top = `${top}px`;
    }

    function populateMenuItems(container, items, depth, anchorForSub) {
      for (const it of items || []) {
        if (!it) continue;
        if (it.sep) {
          const sep = document.createElement('div');
          sep.className = 'xc-menu-sep';
          container.appendChild(sep);
          continue;
        }
        if (it.header) {
          const hdr = document.createElement('div');
          hdr.className = 'xc-pop-header xc-menu-group-hdr';
          hdr.textContent = it.header;
          container.appendChild(hdr);
          continue;
        }
        const hasSub = !!it.submenu;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'xc-pop-item' + (it.disabled ? ' disabled' : '');
        const iconHtml = it.iconHtml ? `<span class="pop-ico">${it.iconHtml}</span>` : '';
        btn.innerHTML =
          `<span class="pop-check">${it.checked ? ICONS.check(12) : ''}</span>` + iconHtml +
          `<span class="pop-main">${escHtml(it.label)}</span>` +
          (it.sub ? `<span class="pop-sub">${escHtml(it.sub)}</span>` : '') +
          (it.shortcut ? `<span class="xc-menu-shortcut">${escHtml(it.shortcut)}</span>` : '') +
          (hasSub ? `<span class="xc-menu-shortcut" style="margin-left:6px">▸</span>` : '');
        if (hasSub) {
          btn.dataset.subDepth = String(depth);
          btn.setAttribute('aria-haspopup', 'true');
          btn.setAttribute('aria-expanded', 'false');
        }

        const openSub = () => {
          if (!hasSub || it.disabled) return;
          closeSubmenusFromDepth(depth);
          document.querySelectorAll(`.xc-pop-item[data-sub-depth="${depth}"]`).forEach((b) => {
            if (b !== btn) { b.classList.remove('sub-open'); b.setAttribute('aria-expanded', 'false'); }
          });
          btn.classList.add('sub-open');
          btn.setAttribute('aria-expanded', 'true');

          const sub = document.createElement('div');
          sub.className = 'xc-popover xc-menu-dropdown xc-submenu';
          sub.dataset.depth = String(depth);
          sub.addEventListener('click', (ev) => ev.stopPropagation());
          const raw = typeof it.submenu === 'function' ? it.submenu() : it.submenu;
          populateMenuItems(sub, raw || [], depth + 1, btn);
          document.body.appendChild(sub);
          positionSubmenu(sub, btn);
        };

        btn.addEventListener('mouseenter', () => {
          clearTimeout(hoverTimers.get(btn));
          hoverTimers.set(btn, setTimeout(() => {
            if (!document.body.contains(btn)) return;
            if (hasSub) {
              const existing = document.querySelector(`.xc-submenu[data-depth="${depth}"]`);
              const curOpen = btn.classList.contains('sub-open');
              if (!curOpen || !existing) openSub();
            } else {
              closeSubmenusFromDepth(depth);
            }
          }, 140));
        });
        btn.addEventListener('mouseleave', () => {
          clearTimeout(hoverTimers.get(btn));
          hoverTimers.delete(btn);
        });

        btn.addEventListener('click', (ev) => {
          ev.stopPropagation();
          if (it.disabled) return;
          if (hasSub) {
            if (btn.classList.contains('sub-open') && document.querySelector(`.xc-submenu[data-depth="${depth}"]`)) {
              closeSubmenusFromDepth(depth);
            } else {
              openSub();
            }
            return;
          }
          closePopover();
          if (it.action) it.action();
        });
        container.appendChild(btn);
      }
    }

    const pop = document.createElement('div');
    pop.className = 'xc-popover xc-menu-dropdown';
    pop.dataset.depth = '0';
    populateMenuItems(pop, buildMenuItems(key), 1, anchorEl);

    document.body.appendChild(pop);
    activePopover = pop;

    const rect = anchorEl.getBoundingClientRect();
    const popRect = pop.getBoundingClientRect();
    let left = rect.left;
    const top = rect.bottom + 3;
    if (left + popRect.width > window.innerWidth - 8) {
      left = Math.max(8, window.innerWidth - popRect.width - 8);
    }
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;
  }

  async function openFromPath(p) {
    if (!p) return;
    $('open-modal').classList.remove('open');
    const r = await apiPost('/api/open', { path: p });
    if (!r.ok) {
      appendConsole(`[Open Error] ${r.error}\n`, 'log-err');
      return;
    }
    if (r.mode === 'profiler') {
      openProfilerTab(r.profiler);
    } else if (r.workspace) {
      applyWorkspace(r.workspace);
    }
  }

  // ---- Boot ----
  async function boot() {
    mountStaticIcons();
    bindResizers();
    bindEvents();
    syncCapsuleUI();
    await initMonaco();
    connectSSE();
    const st = await apiGet('/api/state');
    state.recent = st.recent || [];
    state.build = st.build || state.build;
    state.debug = st.debug || state.debug;
    renderDebugPane();
    if (st.profiler) {
      openProfilerTab(st.profiler);
    } else if (st.workspace) {
      applyWorkspace(st.workspace);
    } else if (state.recent.length) {
      const def = state.recent.find((r) => r.name.toLowerCase().includes('deferred')) || state.recent[0];
      await openFromPath(def.path);
    } else {
      renderActiveTab();
    }
    loadDoctor();
  }

  window.__XCInternal = {
    state,
    get editor() { return editor; },
    editorModels,
    openFile,
    openFromPath,
    openProjectEditor: openProjectEditorTab,
    openProjectEditorTab,
    applyWorkspace,
    renderActiveTab,
    renderDebugPane,
    refreshEditorDecorations,
    refreshDiagnosticsMarkers,
    showToast,
    appendConsole,
    saveActiveTab,
    getActiveTab,
    apiGet,
    apiPost,
    renderNavigator,
    activateTab,
    closeTab,
    renderEditorTabs,
    renderInspector,
    startDebugger,
    sendDebugAction,
    toggleBreakpoint,
    reloadCurrentProject: async () => { const w = state.workspace; if (w && w.path) await openFromPath(w.path); },
    closePopover,
    openGlassMenu,
    syncCapsuleUI,
    syncDestWithScheme,
    triggerBuild,
    runCurrentTarget,
    openMenuBarDropdown,
    showInfoModal,
    openInputDialog,
    get activePopover() { return activePopover; },
    setActivePopover: (el) => {
      closePopover();
      activePopover = el;
      return el;
    },
  };
  window.__XCReady = boot();
})();
