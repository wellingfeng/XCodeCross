/* XCodeCross IDE Pro Extensions — clangd LSP, debug UX, workspace tooling & glass panels.
 * Pure additive extension. Does not modify app.js, index.html, styles.css or server.py.
 * Depends on host bridge window.__XCInternal and Monaco global window.monaco.
 */
(function () {
  'use strict';

  var SRC_LANGS = ['objective-c', 'objective-cpp', 'c', 'cpp', 'c++', 'metal'];
  var DEFAULT_BUNDLE_ID = 'com.xcross.canary1.iosmetal';

  var LSP_KIND_NAMES = {
    1: 'Text', 2: 'Method', 3: 'Function', 4: 'Constructor', 5: 'Field',
    6: 'Variable', 7: 'Class', 8: 'Interface', 9: 'Module', 10: 'Property',
    11: 'Unit', 12: 'Value', 13: 'Enum', 14: 'Keyword', 15: 'Snippet',
    16: 'Color', 17: 'File', 18: 'Reference', 19: 'Folder', 20: 'EnumMember',
    21: 'Constant', 22: 'Struct', 23: 'Event', 24: 'Operator', 25: 'TypeParameter'
  };

  var LSP_SYM_KIND_NAMES = {
    1: 'File', 2: 'Module', 3: 'Namespace', 4: 'Package', 5: 'Class', 6: 'Method',
    7: 'Property', 8: 'Field', 9: 'Constructor', 10: 'Enum', 11: 'Interface',
    12: 'Function', 13: 'Variable', 14: 'Constant', 15: 'String', 16: 'Number',
    17: 'Boolean', 18: 'Array', 19: 'Object', 20: 'Key', 21: 'Null', 22: 'EnumMember',
    23: 'Struct', 24: 'Event', 25: 'Operator', 26: 'TypeParameter'
  };

  var DBG_MODES = {
    'local-lldb': {
      label: 'Windows 本地 LLDB',
      title: 'Windows 本地 LLDB 调试',
      sub: '本机 Windows lldb.exe 离线符号 / 断点会话',
      sdk: 'iphoneos'
    },
    'usb-ios-live': {
      label: 'USB iOS 真机 LLDB',
      title: 'USB iOS 真机实时调试',
      sub: 'Windows USB 直连真机 · Live 调试 · 自动拉取符号',
      sdk: 'iphoneos'
    }
  };

  var PERMISSION_TEMPLATES = [
    { key: 'NSCameraUsageDescription', label: '相机权限', short: '相机', def: '需要访问相机以拍摄照片或扫描二维码。' },
    { key: 'NSPhotoLibraryUsageDescription', label: '相册读取', short: '相册读取', def: '需要访问照片图库以选择图片。' },
    { key: 'NSPhotoLibraryAddUsageDescription', label: '相册写入', short: '相册写入', def: '需要保存图片到照片图库。' },
    { key: 'NSMicrophoneUsageDescription', label: '麦克风权限', short: '麦克风', def: '需要使用麦克风录制音频。' },
    { key: 'NSLocationWhenInUseUsageDescription', label: '定位（使用时）', short: '定位', def: '需要在使用期间获取您的位置信息。' },
    { key: 'NSBluetoothAlwaysUsageDescription', label: '蓝牙权限', short: '蓝牙', def: '需要连接蓝牙外设以完成数据传输。' },
    { key: 'NSFaceIDUsageDescription', label: 'Face ID 面容识别', short: 'Face ID', def: '需要使用面容 ID 验证您的身份。' },
    { key: 'NSContactsUsageDescription', label: '通讯录权限', short: '通讯录', def: '需要访问通讯录以邀请联系人。' },
    { key: 'NSLocalNetworkUsageDescription', label: '本地网络权限', short: '本地网络', def: '需要访问本地网络以发现并连接附近设备。' },
    { key: 'UIBackgroundModes', label: '后台音频模式', short: '后台音频', def: 'audio', isBackgroundAudio: true }
  ];

  var COMMON_PLIST_KEYS = [
    { key: 'CFBundleDisplayName', label: 'App 显示名称 (CFBundleDisplayName)', def: 'Canary' },
    { key: 'CFBundleShortVersionString', label: '版本号 (CFBundleShortVersionString)', def: '1.0' },
    { key: 'CFBundleVersion', label: '构建号 (CFBundleVersion)', def: '1' },
    { key: 'MinimumOSVersion', label: '最低系统版本 (MinimumOSVersion)', def: '15.0' },
    { key: 'CFBundleName', label: 'Bundle 名称 (CFBundleName)', def: 'Canary' },
    { key: 'CFBundleIdentifier', label: 'Bundle ID (CFBundleIdentifier)', def: '$(PRODUCT_BUNDLE_IDENTIFIER)' },
    { key: 'UILaunchStoryboardName', label: '启动屏名称 (UILaunchStoryboardName)', def: 'LaunchScreen' },
    { key: 'UIApplicationSupportsIndirectInputEvents', label: '支持间接输入事件', def: true, valueType: 'bool' },
    { key: 'UISupportedInterfaceOrientations', label: '支持界面方向 (数组)', def: ['UIInterfaceOrientationPortrait'], valueType: 'array' },
    { key: 'ITSAppUsesNonExemptEncryption', label: '使用非豁免加密 (布尔)', def: false, valueType: 'bool' }
  ];

  var PLIST_KEY_LABELS = {
    CFBundleDisplayName: '显示名称', CFBundleShortVersionString: '短版本号', CFBundleVersion: '构建版本',
    CFBundleIdentifier: 'Bundle 标识符', CFBundleName: 'Bundle 名称', CFBundleExecutable: '可执行文件',
    CFBundlePackageType: '包类型', CFBundleInfoDictionaryVersion: 'Plist 版本', CFBundleSupportedPlatforms: '支持平台',
    MinimumOSVersion: '最低系统版本', DTPlatformName: '构建平台', DTSDKName: '构建 SDK',
    UIApplicationSupportsIndirectInputEvents: '间接输入事件', UILaunchStoryboardName: '启动 Storyboard',
    UISupportedInterfaceOrientations: '界面方向', 'UISupportedInterfaceOrientations~ipad': 'iPad 界面方向',
    UIRequiresFullScreen: '要求全屏', ITSAppUsesNonExemptEncryption: '非豁免加密声明',
    NSAppTransportSecurity: 'App 传输安全 (ATS)', NSAllowsArbitraryLoads: '允许任意网络加载',
    NSCameraUsageDescription: '相机使用说明', NSMicrophoneUsageDescription: '麦克风使用说明',
    NSPhotoLibraryUsageDescription: '相册读取说明', NSPhotoLibraryAddUsageDescription: '相册写入说明',
    NSLocationWhenInUseUsageDescription: '使用时定位说明', NSLocationAlwaysAndWhenInUseUsageDescription: '始终定位说明',
    NSBluetoothAlwaysUsageDescription: '蓝牙使用说明', NSFaceIDUsageDescription: 'Face ID 使用说明',
    NSContactsUsageDescription: '通讯录使用说明', NSLocalNetworkUsageDescription: '本地网络说明',
    UIBackgroundModes: '后台运行模式', LSRequiresIPhoneOS: '需要 iOS 设备', CADisableMinimumFrameDurationOnPhone: '高刷新率 (ProMotion)'
  };

  var BS_GROUPS = [
    { id: 'all', label: '全部', re: null },
    { id: 'compiler', label: '编译 GCC/Clang', re: /^(GCC_|CLANG_|LLVM_|OTHER_CFLAGS|OTHER_CPLUSPLUSFLAGS|WARNING_CFLAGS|VALIDATE_PRODUCT|ENABLE_STRICT_OBJC_MSGSEND)/ },
    { id: 'paths', label: '搜索路径 Search Paths', re: /(SEARCH_PATH|_PATHS$|^HEADER_SEARCH|^FRAMEWORK_SEARCH|^LIBRARY_SEARCH|^SYSTEM_HEADER_SEARCH|^USER_HEADER_SEARCH|^SWIFT_INCLUDE_PATHS|^LD_RUNPATH_SEARCH_PATHS)/ },
    { id: 'linker', label: '链接 LINK/LD', re: /^(LINK_|LD_|OTHER_LDFLAGS|LDFLAGS|DYLIB_|DEAD_CODE_STRIPPING|MACH_O_TYPE|EXPORTED_SYMBOLS_FILE|UNEXPORTED_SYMBOLS_FILE)/ },
    { id: 'pack', label: '打包签名', re: /^(INFOPLIST_|PRODUCT_|CODE_SIGN|DEVELOPMENT_TEAM|PROVISIONING_|MARKETING_VERSION|CURRENT_PROJECT_VERSION|ASSETCATALOG|GENERATE_INFOPLIST|TARGETED_DEVICE_FAMILY|IPHONEOS_DEPLOYMENT_TARGET|MACOSX_DEPLOYMENT_TARGET|SDKROOT)/ }
  ];

  var SVG = {
    tools: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/></svg>',
    comp: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M8 3H5a2 2 0 0 0-2 2v3m18 0V5a2 2 0 0 0-2-2h-3m0 18h3a2 2 0 0 0 2-2v-3M3 16v3a2 2 0 0 0 2 2h3"/></svg>',
    split: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="3" y="4" width="18" height="16" rx="2"/><line x1="12" y1="4" x2="12" y2="20"/></svg>',
    fmt: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="4" y1="6" x2="20" y2="6"/><line x1="4" y1="12" x2="14" y2="12"/><line x1="4" y1="18" x2="17" y2="18"/></svg>',
    search: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>'
  };

  var S = {
    host: null,
    initialized: false,
    lspReady: false,
    lspStarting: false,
    lspReadyDetail: '',
    lspLastError: '',
    lspDiags: [],
    lspDiagsByFile: {},
    clangTidyDiagsByFile: {},
    lspOpenDocs: {},
    lspSentContent: {},
    lspChangeTimers: {},
    lspDocSubs: {},
    sse: null,
    sseStarted: false,
    dbgModeState: { mode: 'local-lldb', lane: '' },
    overridePane: null,
    activeXcpPane: null,
    expandedRefs: {},
    expandCache: {},
    expandingRefs: {},
    varsTimer: null,
    varsObserver: null,
    varsSuppress: false,
    varsDelegated: false,
    watchesCache: [],
    devLogs: [],
    devLogStreamId: '',
    devLogSource: 'usb',
    devLogFilter: '',
    devLogRunning: false,
    devLogSeen: {},
    devLogTimer: null,
    activePanel: null,
    panels: {},
    panelOrder: [],
    menus: [],
    toolsMenuEl: null,
    dbgMenuEl: null,
    split: { pane: null, editor: null, path: '', line: 1, decorations: [] },
    qo: { open: false, mode: 'mixed', root: null, box: null, input: null, list: null, items: [], selected: 0, filesCache: null, filesCacheAt: 0, symTimer: null, docSyms: null, symCache: {}, symSeq: 0 },
    git: { diffEditor: null, models: [], selectedRel: '', sideBySide: true, changes: [], branches: [], current: '' },
    fileCacheByDir: {},
    refPreviewCache: {},
    bpDecorations: [],
    execDecorations: [],
    quickTipsTimer: null,
    lightClassSync: null
  };

  function xcpNoop() { return undefined; }
  function ignoreErr() { return undefined; }
  function sleep(ms) { return new Promise(function (resolve) { setTimeout(resolve, ms); }); }

  function getHost() { return S.host || window.__XCInternal || null; }
  function getMonaco() { return window.monaco || null; }
  function hostState() {
    var h = getHost();
    return (h && h.state) ? h.state : {};
  }

  function $id(id) { return document.getElementById(id); }

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function normPath(p) {
    return String(p || '').replace(/\//g, '\\').replace(/\\+/g, '\\').toLowerCase();
  }

  function eqPath(a, b) {
    if (!a || !b) return false;
    return normPath(a) === normPath(b);
  }

  function baseName(p) {
    var s = String(p || '').replace(/[\\/]+$/, '');
    var idx = Math.max(s.lastIndexOf('\\'), s.lastIndexOf('/'));
    return idx >= 0 ? s.slice(idx + 1) : s;
  }

  function dirName(p) {
    var s = String(p || '');
    var idx = Math.max(s.lastIndexOf('\\'), s.lastIndexOf('/'));
    return idx >= 0 ? s.slice(0, idx) : '';
  }

  function extOf(p) {
    var b = baseName(p);
    var i = b.lastIndexOf('.');
    return i >= 0 ? b.slice(i).toLowerCase() : '';
  }

  function joinPath(a, b) {
    var as = String(a || '');
    var bs = String(b || '');
    if (!as) return bs;
    if (!bs) return as;
    if (/^[A-Za-z]:[\\/]/.test(bs) || bs.charAt(0) === '\\' || bs.charAt(0) === '/') return bs;
    return as.replace(/[\\/]+$/, '') + '\\' + bs.replace(/^[\\/]+/, '');
  }

  function toAbsPath(p, baseDir) {
    var s = String(p || '').trim();
    if (!s) return '';
    if (/^[A-Za-z]:[\\/]/.test(s) || s.indexOf('\\\\') === 0 || s.charAt(0) === '/') return s;
    return joinPath(baseDir || projectDir(), s);
  }

  function isAbsPath(p) {
    return /^[A-Za-z]:[\\/]/.test(String(p || '')) || String(p || '').indexOf('\\\\') === 0;
  }

  function isSourcePath(p) {
    return /\.(m|mm|h|hh|hpp|hxx|c|cc|cpp|cxx|metal)$/i.test(String(p || ''));
  }

  function langForPath(p) {
    var e = extOf(p);
    if (e === '.m' || e === '.h') return 'objective-c';
    if (e === '.mm') return 'objective-cpp';
    if (e === '.c') return 'c';
    if (e === '.cc' || e === '.cpp' || e === '.cxx' || e === '.hpp' || e === '.hh' || e === '.hxx') return 'cpp';
    if (e === '.metal') return 'metal';
    if (e === '.plist' || e === '.entitlements' || e === '.xml') return 'xml';
    if (e === '.json') return 'json';
    if (e === '.md') return 'markdown';
    return 'plaintext';
  }

  function toast(msg, kind) {
    var text = String(msg == null ? '' : msg);
    var h = getHost();
    try {
      if (h && typeof h.showToast === 'function') {
        h.showToast(text);
        return;
      }
    } catch (e) {
      ignoreErr(e);
    }
    try {
      var box = $id('xcp-toast-box');
      if (!box) {
        box = document.createElement('div');
        box.id = 'xcp-toast-box';
        box.className = 'xcp-toast-box';
        document.body.appendChild(box);
      }
      box.textContent = text;
      box.style.display = '';
      if (kind === 'error') box.style.borderColor = 'rgba(255,69,58,0.55)';
      else box.style.borderColor = '';
      if (S.quickTipsTimer) clearTimeout(S.quickTipsTimer);
      S.quickTipsTimer = setTimeout(function () {
        if (box && box.parentNode) box.style.display = 'none';
      }, 3200);
    } catch (e2) {
      ignoreErr(e2);
    }
  }

  function handleAsyncErr(err) {
    var msg = err && err.message ? err.message : String(err);
    toast('操作失败: ' + msg, 'error');
    return undefined;
  }

  function safeFn(fn) {
    return function (ev) {
      try {
        var r = fn(ev);
        if (r && typeof r.catch === 'function') r.catch(handleAsyncErr);
        return r;
      } catch (e) {
        return handleAsyncErr(e);
      }
    };
  }

  function el(tag, cls, text) {
    var d = document.createElement(tag);
    if (cls) d.className = cls;
    if (text !== undefined && text !== null) d.textContent = String(text);
    return d;
  }

  function mkBtn(text, cls, fn, title) {
    var b = el('button', cls || 'xcp-btn', text);
    b.type = 'button';
    if (title) b.title = title;
    if (fn) b.addEventListener('click', safeFn(fn));
    return b;
  }

  function mkInput(val, placeholder, cls, type) {
    var i = document.createElement('input');
    i.type = type || 'text';
    i.className = cls || 'xcp-input';
    if (val !== undefined && val !== null) i.value = typeof val === 'string' ? val : String(val);
    if (placeholder) i.placeholder = placeholder;
    return i;
  }

  function mkSelect(options, value, onChange, cls) {
    var s = document.createElement('select');
    s.className = cls || 'xcp-select';
    (options || []).forEach(function (opt) {
      var o = document.createElement('option');
      if (opt && typeof opt === 'object') {
        o.value = String(opt.value);
        o.textContent = String(opt.label);
      } else {
        o.value = String(opt);
        o.textContent = String(opt);
      }
      s.appendChild(o);
    });
    if (value !== undefined && value !== null) s.value = String(value);
    if (onChange) s.addEventListener('change', safeFn(onChange));
    return s;
  }

  function mkLabel(text) { return el('span', 'xcp-lbl', text); }

  function badge(text, tone) {
    return el('span', 'xcp-badge' + (tone ? ' xcp-badge-' + tone : ''), text);
  }

  function mkCard(titleText, rightNode) {
    var card = el('div', 'xcp-card');
    if (titleText) {
      var hdr = el('div', 'xcp-card-hdr');
      hdr.appendChild(el('span', '', titleText));
      if (rightNode) hdr.appendChild(rightNode);
      card.appendChild(hdr);
    }
    var body = el('div', 'xcp-col');
    card.appendChild(body);
    return { card: card, body: body };
  }

  function clearNode(n) {
    while (n && n.firstChild) n.removeChild(n.firstChild);
  }

  function withTimeout(promise, ms, fallbackValue) {
    var t = null;
    var guard = new Promise(function (resolve) {
      t = setTimeout(function () { resolve(fallbackValue); }, ms);
    });
    return Promise.race([promise, guard]).then(function (v) {
      if (t) clearTimeout(t);
      return v;
    });
  }

  function fmtBytes(n) {
    var v = Number(n) || 0;
    if (v < 1024) return v + ' B';
    if (v < 1024 * 1024) return (v / 1024).toFixed(1) + ' KB';
    return (v / (1024 * 1024)).toFixed(2) + ' MB';
  }

  function fmtTime(v) {
    if (v === undefined || v === null || v === '') return '';
    var n = Number(v);
    var d;
    if (!isNaN(n) && isFinite(n) && n > 0) {
      d = new Date(n < 1e11 ? n * 1000 : n);
    } else {
      d = new Date(String(v));
    }
    if (isNaN(d.getTime())) return String(v);
    var pad = function (x) { return x < 10 ? '0' + x : String(x); };
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
      ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
  }

  async function reqGet(url, params, opts) {
    var finalUrl = url;
    if (params && typeof params === 'object') {
      var usp = new URLSearchParams();
      Object.keys(params).forEach(function (k) {
        if (params[k] !== undefined && params[k] !== null) usp.append(k, String(params[k]));
      });
      var qs = usp.toString();
      if (qs) finalUrl += (url.indexOf('?') >= 0 ? '&' : '?') + qs;
    }
    var ctrl = null;
    var timer = null;
    if (opts && opts.timeoutMs > 0 && typeof AbortController === 'function') {
      ctrl = new AbortController();
      timer = setTimeout(function () { ctrl.abort(); }, opts.timeoutMs);
    }
    try {
      var r = await fetch(finalUrl, {
        method: 'GET',
        headers: { 'Accept': 'application/json' },
        signal: ctrl ? ctrl.signal : undefined
      });
      var txt = await r.text();
      var d;
      try { d = JSON.parse(txt); } catch (pe) { ignoreErr(pe); d = { ok: r.ok, error: txt || ('HTTP ' + r.status) }; }
      if (!r.ok && d && d.ok === undefined) d.ok = false;
      if (d && typeof d === 'object') d._httpStatus = r.status;
      return d;
    } catch (err) {
      var msg = String(err && err.message ? err.message : err);
      if (!(opts && opts.silent)) toast('请求失败 (' + url + '): ' + msg, 'error');
      return { ok: false, error: String(err) };
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  async function reqPost(url, body, opts) {
    var ctrl = null;
    var timer = null;
    if (opts && opts.timeoutMs > 0 && typeof AbortController === 'function') {
      ctrl = new AbortController();
      timer = setTimeout(function () { ctrl.abort(); }, opts.timeoutMs);
    }
    try {
      var r = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
        body: JSON.stringify(body || {}),
        signal: ctrl ? ctrl.signal : undefined
      });
      var txt = await r.text();
      var d;
      try { d = JSON.parse(txt); } catch (pe) { ignoreErr(pe); d = { ok: r.ok, error: txt || ('HTTP ' + r.status) }; }
      if (!r.ok && d && d.ok === undefined) d.ok = false;
      if (d && typeof d === 'object') d._httpStatus = r.status;
      return d;
    } catch (err) {
      var msg = String(err && err.message ? err.message : err);
      if (!(opts && opts.silent)) toast('请求失败 (' + url + '): ' + msg, 'error');
      return { ok: false, error: String(err) };
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  function projectDir() {
    var ws = hostState().workspace || {};
    if (ws.project_dir) return String(ws.project_dir);
    var p = String(ws.path || '');
    if (/\.xcodeproj$/i.test(p) || /\.xcworkspace$/i.test(p)) return dirName(p);
    return p;
  }

  function xcodeprojPath() {
    var ws = hostState().workspace || {};
    var p = String(ws.path || ws.xcodeproj || '');
    if (/\.xcworkspace$/i.test(p)) return '';
    if (/\.xcodeproj$/i.test(p)) return p;
    if (ws.xcodeproj) return String(ws.xcodeproj);
    return '';
  }

  function inferConfiguration() {
    var st = hostState();
    return st.selectedConfig || 'Debug';
  }

  function inferSdk(mode) {
    var st = hostState();
    var m = mode || S.dbgModeState.mode || '';
    if (m === 'usb-ios-live') return 'iphoneos';
    if (m === 'local-lldb') return 'iphoneos';
    var dest = String(st.selectedDest || st.selectedDestination || '');
    var part = dest.split('|')[0].toLowerCase();
    if (part === 'iphoneos' || part === 'iphonesimulator') return part;
    if (dest.toLowerCase().indexOf('iphonesimulator') >= 0) return 'iphonesimulator';
    return 'iphoneos';
  }

  function getTargetList() {
    var ws = hostState().workspace || {};
    return Array.isArray(ws.targets) ? ws.targets : [];
  }

  function pickAppTarget() {
    var st = hostState();
    var targets = getTargetList();
    var names = targets.map(function (t) { return t.name; });
    if (st.selectedScheme && names.indexOf(st.selectedScheme) >= 0) {
      return targets[names.indexOf(st.selectedScheme)];
    }
    if (st.applicationTarget && names.indexOf(st.applicationTarget) >= 0) {
      return targets[names.indexOf(st.applicationTarget)];
    }
    var app = null;
    for (var i = 0; i < targets.length; i++) {
      var t = targets[i];
      if (t.kind === 'application' || String(t.product_type || '').indexOf('application') >= 0) { app = t; break; }
    }
    return app || targets[0] || null;
  }

  function settingsForTargetCfg(target, cfg) {
    if (!target) return {};
    var bags = target.build_settings || target.settings || target.configurations || {};
    var s = bags[cfg];
    if (!s) s = bags.Debug || bags.Release;
    if (!s && typeof bags === 'object') {
      var keys = Object.keys(bags);
      for (var i = 0; i < keys.length; i++) {
        if (bags[keys[i]] && typeof bags[keys[i]] === 'object' && !Array.isArray(bags[keys[i]])) {
          s = bags[keys[i]];
          break;
        }
      }
    }
    return (s && typeof s === 'object') ? s : {};
  }

  function expandBuildVars(raw, targetName) {
    var pd = projectDir();
    var st = hostState();
    var cfg = inferConfiguration();
    var t = pickAppTarget();
    var tset = settingsForTargetCfg(t, cfg);
    var s = String(raw == null ? '' : raw);
    return s
      .replace(/\$\(SRCROOT\)|\$\{SRCROOT\}|\$\(PROJECT_DIR\)|\$\{PROJECT_DIR\}/g, pd)
      .replace(/\$\(TARGET_NAME\)|\$\{TARGET_NAME\}/g, targetName || (t && t.name) || '')
      .replace(/\$\(CONFIGURATION\)|\$\{CONFIGURATION\}/g, cfg)
      .replace(/\$\(INFOPLIST_NAME\)/g, st.infoPlistName || 'Info.plist');
  }

  function guessBundleId() {
    var targets = getTargetList();
    var st = hostState();
    var cfg = inferConfiguration();
    var preferred = [];
    var appT = pickAppTarget();
    if (appT) preferred.push(appT);
    targets.forEach(function (t) { if (preferred.indexOf(t) < 0) preferred.push(t); });
    for (var i = 0; i < preferred.length; i++) {
      var t2 = preferred[i];
      var tCfg = settingsForTargetCfg(t2, cfg);
      var cands = [tCfg, (t2.build_settings || {})[cfg] || {}];
      for (var j = 0; j < cands.length; j++) {
        var v = cands[j] && cands[j].PRODUCT_BUNDLE_IDENTIFIER;
        if (Array.isArray(v)) v = v.join(' ');
        v = String(v == null ? '' : v).trim();
        if (v && v.indexOf('$(') < 0) return v;
      }
    }
    var expanded = expandBuildVars((function () {
      for (var k = 0; k < preferred.length; k++) {
        var v = settingsForTargetCfg(preferred[k], cfg).PRODUCT_BUNDLE_IDENTIFIER;
        if (v) return v;
      }
      return '';
    })());
    if (expanded && expanded.indexOf('$(') < 0 && expanded.indexOf('.') >= 0) return expanded;
    void st;
    return DEFAULT_BUNDLE_ID;
  }

  function uriToFsPath(u) {
    if (!u) return '';
    var s = String(u);
    if (s.indexOf('file:') !== 0) return s;
    try {
      var mu = getMonaco() && getMonaco().Uri;
      if (mu && typeof mu.parse === 'function') {
        var parsed = mu.parse(s);
        if (parsed && parsed.fsPath) return parsed.fsPath;
      }
    } catch (e) { ignoreErr(e); }
    try {
      var p = decodeURIComponent(s.replace(/^file:\/\//i, ''));
      if (/^\/[A-Za-z]:/.test(p)) p = p.slice(1);
      return p.replace(/\//g, '\\');
    } catch (e2) {
      return s;
    }
  }

  function pathToUri(p) {
    var m = getMonaco();
    if (!m || !m.Uri) return null;
    if (typeof m.Uri.file === 'function') return m.Uri.file(p);
    return m.Uri.parse('file:///' + encodeURIComponent(String(p).replace(/\\/g, '/')).replace(/%3A/gi, ':').replace(/%2F/gi, '/'));
  }

  function activeTabInfo() {
    var h = getHost();
    var st = hostState();
    if (h && typeof h.getActiveTab === 'function') {
      try {
        var t = h.getActiveTab();
        if (t) return t;
      } catch (e) { ignoreErr(e); }
    }
    var tabs = Array.isArray(st.tabs) ? st.tabs : [];
    for (var i = 0; i < tabs.length; i++) {
      if (tabs[i] && tabs[i].id === st.activeTabId) return tabs[i];
    }
    return null;
  }

  function pathForModel(model) {
    if (!model) return '';
    var cached = '';
    try { cached = model._xcpFilePath || ''; } catch (e) { ignoreErr(e); }
    if (cached) return cached;
    var h = getHost();
    if (h && h.editorModels) {
      var em = h.editorModels;
      try {
        if (typeof em.forEach === 'function') {
          em.forEach(function (v, k) { if (v === model && !cached && typeof k === 'string') cached = k; });
        } else if (typeof em === 'object') {
          Object.keys(em).forEach(function (k) { if (em[k] === model && !cached) cached = k; });
        }
      } catch (e2) { ignoreErr(e2); }
      if (cached) {
        try { model._xcpFilePath = cached; } catch (e3) { ignoreErr(e3); }
        return cached;
      }
    }
    var m = getMonaco();
    if (m && m.editor && typeof m.editor.getModels === 'function') {
      try {
        if (typeof m.editor.getModel === 'function' && m.Uri && typeof m.Uri.file === 'function') {
          // Match against open tabs first for inmemory models.
          var st2 = hostState();
          var tabs2 = Array.isArray(st2.tabs) ? st2.tabs : [];
          for (var i = 0; i < tabs2.length; i++) {
            var tb = tabs2[i];
            if (!tb || !tb.path) continue;
            var em2 = h && h.editorModels;
            var mapped = null;
            if (em2 && typeof em2.get === 'function') mapped = em2.get(tb.path);
            if (!mapped && em2 && typeof em2 === 'object') mapped = em2[tb.path];
            if (mapped === model) {
              cached = tb.path;
              break;
            }
          }
        }
      } catch (e4) { ignoreErr(e4); }
    }
    if (!cached) {
      var tab = activeTabInfo();
      var ed = h && h.editor;
      if (tab && tab.path && ed && typeof ed.getModel === 'function' && ed.getModel() === model) cached = tab.path;
    }
    if (!cached) {
      try {
        var uri = model.uri;
        if (uri && uri.scheme === 'file' && uri.fsPath && uri.fsPath.indexOf('/model/') < 0) cached = uri.fsPath;
      } catch (e5) { ignoreErr(e5); }
    }
    if (cached) {
      try { model._xcpFilePath = cached; } catch (e6) { ignoreErr(e6); }
    }
    return cached;
  }

  function findModelForFile(file) {
    if (!file) return null;
    var m = getMonaco();
    var h = getHost();
    var em = h && h.editorModels;
    if (em && typeof em.get === 'function') {
      var direct = em.get(file);
      if (direct) {
        try { direct._xcpFilePath = file; } catch (e) { ignoreErr(e); }
        return direct;
      }
    }
    if (m && m.editor && typeof m.editor.getModels === 'function') {
      var models = m.editor.getModels();
      for (var i = 0; i < models.length; i++) {
        var mod = models[i];
        try {
          if (!mod || (typeof mod.isDisposed === 'function' && mod.isDisposed())) continue;
          var p = pathForModel(mod);
          if (eqPath(p, file)) {
            mod._xcpFilePath = file;
            return mod;
          }
          if (mod.uri && mod.uri.scheme === 'file' && eqPath(mod.uri.fsPath, file)) {
            mod._xcpFilePath = file;
            return mod;
          }
        } catch (e2) { ignoreErr(e2); }
      }
    }
    if (em && typeof em.forEach === 'function') {
      var found = null;
      em.forEach(function (v, k) { if (!found && typeof k === 'string' && eqPath(k, file)) found = v; });
      return found || null;
    }
    return null;
  }

  async function readFileContent(path) {
    var model = findModelForFile(path);
    if (model && typeof model.getValue === 'function') {
      return { ok: true, content: model.getValue(), model: model };
    }
    var r = await reqGet('/api/file', { path: path }, { silent: true });
    if (r && r.ok && r.file) return { ok: true, content: r.file.content || '', file: r.file };
    return { ok: false, error: (r && r.error) || '读取文件失败', content: '' };
  }

  async function openTargetFile(file, line, character) {
    if (!file) return false;
    var h = getHost();
    var ln = Math.max(0, parseInt(line, 10) || 0);
    var col = Math.max(1, parseInt(character, 10) || 1);
    var done = false;
    try {
      if (h && typeof h.openFile === 'function') {
        await h.openFile(file, ln > 0 ? ln : 0);
        done = true;
      }
    } catch (e) { ignoreErr(e); }
    if (!done) {
      try {
        var h2 = getHost();
        if (h2 && typeof h2.apiGet === 'function') {
          var res = await h2.apiGet('/api/file?path=' + encodeURIComponent(file));
          var st = hostState();
          if (res && res.ok && res.file && Array.isArray(st.tabs)) {
            var tab = { id: 'file:' + res.file.path, kind: 'file', title: res.file.name, path: res.file.path, dirty: false, fileData: res.file, content: res.file.content || '', savedContent: res.file.content || '', plistMode: res.file.kind === 'plist' ? 'table' : 'code', symbols: res.file.symbols || [] };
            st.tabs.push(tab);
            st.activeTabId = tab.id;
            if (typeof h2.renderActiveTab === 'function') h2.renderActiveTab();
          }
        }
      } catch (e2) { ignoreErr(e2); }
    }
    if (ln > 0) {
      var applyPos = function () {
        var h3 = getHost();
        var ed = h3 && h3.editor;
        if (ed && typeof ed.setPosition === 'function') {
          try {
            ed.revealLineInCenter(ln);
            ed.setPosition({ lineNumber: ln, column: col });
            if (typeof ed.focus === 'function' && character !== undefined) ed.focus();
          } catch (e3) { ignoreErr(e3); }
        }
      };
      applyPos();
      setTimeout(applyPos, 40);
      setTimeout(applyPos, 140);
    }
    return true;
  }

  // ======================= LSP lifecycle & sync =======================

  function inferLspSdk() {
    var dest = String(hostState().selectedDest || '');
    var part = dest.split('|')[0].toLowerCase();
    if (part === 'iphonesimulator' || part === 'iphoneos') return part;
    return inferSdk('local-lldb');
  }

  function updateLspStatusChip(running, extraText) {
    S.lspReady = !!running;
    var chip = $id('xcp-lsp-status');
    if (chip) {
      var dot = chip.querySelector('.xcp-lsp-dot');
      if (dot) dot.className = 'xcp-lsp-dot ' + (running ? 'xcp-ok' : 'xcp-off');
      var label = chip.querySelector('.xcp-lsp-label');
      var txt = extraText || (running ? 'clangd: 就绪' : 'clangd: 未启动');
      if (label) label.textContent = txt;
      else chip.textContent = txt;
      chip.title = running
        ? 'clangd 语言服务运行中（点击重启 clangd）'
        : ('clangd 未运行' + (S.lspLastError ? '：' + S.lspLastError : '') + '（点击启动/重启）');
    }
  }

  function getLspFileKey(p) { return normPath(p); }

  async function lspSendOpen(path, content) {
    if (!path) return false;
    var key = getLspFileKey(path);
    var txt = typeof content === 'string' ? content : '';
    if (S.lspOpenDocs[key] && S.lspSentContent[key] === txt) return true;
    var r = await reqPost('/api/ext/lsp/open', { path: path, file_path: path, content: txt, text: txt }, { silent: true });
    if (r && r.ok !== false) {
      if (!S.lspReady) updateLspStatusChip(true);
      S.lspOpenDocs[key] = path;
      S.lspSentContent[key] = txt;
      return true;
    }
    return false;
  }

  async function lspSendChange(path, content) {
    var key = getLspFileKey(path);
    if (!S.lspOpenDocs[key]) {
      return lspSendOpen(path, content);
    }
    if (S.lspSentContent[key] === content) return true;
    S.lspSentContent[key] = content;
    var r = await reqPost('/api/ext/lsp/change', { path: path, file_path: path, content: content, text: content }, { silent: true });
    return !!(r && r.ok !== false);
  }

  function scheduleLspChange(path, content, delayMs) {
    var key = getLspFileKey(path);
    if (S.lspChangeTimers[key]) clearTimeout(S.lspChangeTimers[key]);
    S.lspChangeTimers[key] = setTimeout(function () {
      delete S.lspChangeTimers[key];
      lspSendChange(path, content).then(function () { return undefined; }, ignoreErr);
    }, delayMs == null ? 280 : delayMs);
  }

  async function ensureModelSynced(model) {
    var p = pathForModel(model);
    if (!p || !isSourcePath(p)) return '';
    try {
      var content = model.getValue();
      var key = getLspFileKey(p);
      if (!S.lspOpenDocs[key]) await lspSendOpen(p, content);
      else if (S.lspSentContent[key] !== content) await lspSendChange(p, content);
      return p;
    } catch (e) {
      ignoreErr(e);
      return p;
    }
  }

  async function openAllKnownModelsToLsp() {
    var m = getMonaco();
    var seen = {};
    if (m && m.editor && typeof m.editor.getModels === 'function') {
      m.editor.getModels().forEach(function (mod) {
        try {
          var p = pathForModel(mod);
          if (p && isSourcePath(p) && !seen[normPath(p)]) {
            seen[normPath(p)] = true;
            lspSendOpen(p, mod.getValue());
          }
        } catch (e) { ignoreErr(e); }
      });
    }
  }

  async function syncLspStatusFromServer() {
    var r = await reqGet('/api/ext/lsp/status', null, { silent: true, timeoutMs: 6000 });
    if (r && r.ok !== false) {
      var running = !!(r.running || (r.status && r.status.running));
      S.lspLastError = running ? '' : String(r.init_error || '');
      updateLspStatusChip(running);
      if (running && !S.lspBootstrappedDocsDone) {
        S.lspBootstrappedDocsDone = true;
        openAllKnownModelsToLsp();
      }
    }
  }

  async function ensureLspStarted(force) {
    if (S.lspStarting) return false;
    var xp = xcodeprojPath();
    var pd = projectDir();
    if (!xp && !pd) {
      toast('请先打开一个 .xcodeproj 工程再启动 clangd');
      return false;
    }
    if (!force) {
      var st = await reqGet('/api/ext/lsp/status', null, { silent: true, timeoutMs: 5000 });
      var stRunning = !!(st && st.ok !== false && (st.running || (st.status && st.status.running)));
      if (stRunning) {
        updateLspStatusChip(true);
        openAllKnownModelsToLsp();
        return true;
      }
    }
    S.lspStarting = true;
    updateLspStatusChip(false, force ? 'clangd: 重启中…' : 'clangd: 启动中…');
    try {
      var url = force ? '/api/ext/lsp/restart' : '/api/ext/lsp/start';
      var body = {
        xcodeproj: xp,
        project: xp,
        path: xp,
        project_dir: pd,
        configuration: inferConfiguration(),
        sdk: inferLspSdk()
      };
      var t = pickAppTarget();
      if (t && t.name) body.target = t.name;
      if (force) body.force = true;
      var r = await reqPost(url, body, { silent: true, timeoutMs: 45000 });
    if (r && r.ok !== false && (r.running !== false)) {
        updateLspStatusChip(true);
        S.lspLastError = '';
        setTimeout(function () { openAllKnownModelsToLsp(); }, 600);
        setTimeout(function () { syncLspStatusFromServer(); }, 2000);
        S.lspStarting = false;
        return true;
      }
      S.lspLastError = String((r && (r.error || r.message)) || 'clangd 启动未成功');
      updateLspStatusChip(false);
      toast('clangd 启动失败: ' + S.lspLastError, 'error');
    } catch (e) {
      S.lspLastError = String(e);
      updateLspStatusChip(false);
      toast('clangd 启动异常: ' + S.lspLastError, 'error');
    }
    S.lspStarting = false;
    return false;
  }

  async function restartLsp() {
    return ensureLspStarted(true);
  }

  // ======================= Diagnostics & markers =======================

  function toMonacoSeverity(sev) {
    var m = getMonaco();
    var MS = (m && m.MarkerSeverity) || { Error: 8, Warning: 4, Info: 2, Hint: 1 };
    var s = sev;
    if (typeof s === 'string') {
      var low = s.toLowerCase();
      if (low === 'error') s = 1;
      else if (low === 'warning' || low === 'warn') s = 2;
      else if (low === 'info' || low === 'information') s = 3;
      else if (low === 'hint') s = 4;
      else s = 2;
    }
    if (s === 1) return MS.Error != null ? MS.Error : 8;
    if (s === 3) return MS.Info != null ? MS.Info : 2;
    if (s === 4) return MS.Hint != null ? MS.Hint : 1;
    return MS.Warning != null ? MS.Warning : 4;
  }

  function normDiagItem(d, defaultFile) {
    var rng = (d && d.range) || {};
    var st = rng.start || {};
    var en = rng.end || {};
    var sl = d.start_line != null ? d.start_line : (d.line != null ? d.line : (st.line != null ? st.line + 1 : 1));
    var sc = d.start_col != null ? d.start_col : (d.col != null ? d.col : (d.column != null ? d.column : (st.character != null ? st.character + 1 : 1)));
    var eln = d.end_line != null ? d.end_line : (st.line != null ? (en.line != null ? en.line + 1 : sl) : (d.endLine || sl));
    var ec = d.end_col != null ? d.end_col : (en.character != null ? en.character + 1 : (d.endColumn || (Number(sc) + 8)));
    sl = Math.max(1, parseInt(sl, 10) || 1);
    sc = Math.max(1, parseInt(sc, 10) || 1);
    eln = Math.max(sl, parseInt(eln, 10) || sl);
    ec = Math.max(1, parseInt(ec, 10) || (sc + 1));
    var sevNum = d.severity;
    if (typeof sevNum !== 'number') {
      var nm = String(d.severity_name || sevNum || 'warning').toLowerCase();
      sevNum = nm === 'error' ? 1 : nm === 'hint' ? 4 : (nm === 'info' || nm === 'information' ? 3 : 2);
    }
    return {
      file: String(d.file || defaultFile || ''),
      startLineNumber: sl,
      startColumn: sc,
      endLineNumber: eln,
      endColumn: Math.max(sc + 1, ec),
      severityNum: sevNum,
      message: String(d.message || d.msg || ''),
      code: d.code != null ? String(d.code) : '',
      source: d.source || 'clangd'
    };
  }

  function rebuildFlatLspDiags() {
    var out = [];
    Object.keys(S.lspDiagsByFile).forEach(function (k) {
      (S.lspDiagsByFile[k] || []).forEach(function (d) { out.push(d); });
    });
    S.lspDiags = out;
    updateDiagBadge();
  }

  function updateDiagBadge() {
    var el = $id('xcp-diag-badge');
    if (!el) return;
    var errs = 0, warns = 0;
    S.lspDiags.forEach(function (d) {
      if (d.severityNum === 1) errs++;
      else if (d.severityNum === 2) warns++;
    });
    el.textContent = '✕ ' + errs + '   ⚠ ' + warns;
    el.className = 'xcp-sb-chip xcp-diag-badge' + (errs > 0 ? ' xcp-has-err' : (warns > 0 ? ' xcp-has-warn' : ''));
  }

  function applyLspDiagnostics(file, list) {
    if (!file) return;
    var m = getMonaco();
    var items = (Array.isArray(list) ? list : []).map(function (d) { return normDiagItem(d || {}, file); });
    S.lspDiagsByFile[normPath(file)] = items;
    rebuildFlatLspDiags();
    if (m && m.editor && typeof m.editor.setModelMarkers === 'function') {
      var model = findModelForFile(file);
      if (!model && m.Uri && typeof m.Uri.file === 'function' && typeof m.editor.getModel === 'function') {
        model = m.editor.getModel(m.Uri.file(file));
      }
      if (model) {
        try {
          var markers = items.map(function (d) {
            return {
              severity: toMonacoSeverity(d.severityNum),
              message: d.message,
              startLineNumber: d.startLineNumber,
              startColumn: d.startColumn,
              endLineNumber: d.endLineNumber,
              endColumn: Math.max(d.endColumn, d.startColumn + 1),
              code: d.code || undefined,
              source: d.source || 'clangd'
            };
          });
          m.editor.setModelMarkers(model, 'clangd', markers);
        } catch (e) { ignoreErr(e); }
      }
    }
    if (S.activePanel === 'diagnostics' && typeof S.panels.diagnostics === 'function') {
      try { S.panels.diagnostics.refresh(); } catch (e2) { ignoreErr(e2); }
    }
  }

  async function fetchLspDiagnosticsForOpenModels() {
    var m = getMonaco();
    if (!m || !m.editor || typeof m.editor.getModels !== 'function') return;
    var seen = {};
    var models = m.editor.getModels();
    for (var i = 0; i < models.length; i++) {
      try {
        var p = pathForModel(models[i]);
        if (!p || !isSourcePath(p) || seen[normPath(p)]) continue;
        seen[normPath(p)] = true;
        var r = await reqGet('/api/ext/lsp/diagnostics', { path: p }, { silent: true, timeoutMs: 8000 });
        if (r && r.ok !== false && Array.isArray(r.diagnostics) && r.diagnostics.length) {
          applyLspDiagnostics(p, r.diagnostics);
        }
      } catch (e) { ignoreErr(e); }
    }
  }

  // ======================= SSE events =======================

  function ensureSse() {
    if (S.sseStarted || typeof EventSource !== 'function') return;
    S.sseStarted = true;
    try {
      var es = new EventSource('/api/events');
      S.sse = es;
      es.addEventListener('lsp_diagnostics', function (ev) {
        try {
          var d = JSON.parse(ev.data);
          if (d && d.file) applyLspDiagnostics(d.file, d.diagnostics || []);
        } catch (e) { ignoreErr(e); }
      });
      es.addEventListener('debug_state', function (ev) {
        try {
          var d = JSON.parse(ev.data);
          var h = getHost();
          if (h && h.state) h.state.debug = d;
          scheduleVarTreeRefresh(60);
          refreshDebugDecorations();
          syncDebugModeLabel();
          if (S.activeXcpPane === 'watch') scheduleWatchValuesRefresh();
        } catch (e) { ignoreErr(e); }
      });
      es.addEventListener('breakpoints_changed', function (ev) {
        try {
          var d = JSON.parse(ev.data);
          var st = hostState();
          if (st.debug && d && Array.isArray(d.breakpoints)) {
            st.debug.breakpoints = d.breakpoints;
          }
          if (S.activeXcpPane === 'bps') renderBpsIntoVarsList(true);
        } catch (e) { ignoreErr(e); }
      });
      var logHandler = function (ev) {
        try {
          var d = JSON.parse(ev.data);
          if (!d) return;
          if (d.stream_id && S.devLogStreamId && String(d.stream_id) !== String(S.devLogStreamId)) return;
          var txt = d.line || d.text || d.message || d.log || '';
          if (!txt && typeof d === 'string') txt = d;
          if (txt) ingestDeviceLogItem({ line: String(txt).replace(/[\r\n]+$/, ''), level: d.level || d.severity || '', stream_id: d.stream_id });
        } catch (e) { ignoreErr(e); }
      };
      ['device_log', 'device_logs', 'device_log_line', 'log_stream', 'sim_log', 'app_log'].forEach(function (evName) {
        es.addEventListener(evName, logHandler);
      });
      es.addEventListener('workspace_opened', function () {
        S.filesCacheAt = 0;
        S.lspOpenDocs = {};
        S.lspSentContent = {};
        S.lspDiagsByFile = {};
        rebuildFlatLspDiags();
        S.lspBootstrappedDocsDone = false;
        setTimeout(function () { ensureLspStarted(false); }, 1200);
      });
    } catch (e) {
      ignoreErr(e);
    }
  }

  function refreshDebugDecorations() {
    var h = getHost();
    try {
      if (h && typeof h.refreshEditorDecorations === 'function') h.refreshEditorDecorations();
    } catch (e) { ignoreErr(e); }
    var m = getMonaco();
    var ed = h && h.editor;
    if (!m || !ed || typeof ed.deltaDecorations !== 'function') return;
    try {
      var model = ed.getModel();
      if (!model) return;
      var bps = (hostState().debug && hostState().debug.breakpoints) || [];
      var fp = pathForModel(model);
      var lineDecs = [];
      bps.forEach(function (b) {
        if (!b || !b.file || !b.line || !eqPath(b.file, fp)) return;
        if (b.kind === 'symbol' || b.kind === 'exception') return;
        lineDecs.push({
          range: new m.Range(b.line, 1, b.line, 1),
          options: { isWholeLine: true, className: 'xcp-bp-line', linesDecorationsClassName: 'xcp-bp-gutter-dot' }
        });
      });
      S.bpDecorations = ed.deltaDecorations(S.bpDecorations, lineDecs);
    } catch (e2) { ignoreErr(e2); }
  }

  // ======================= File edits / WorkspaceEdit conversion =======================

  function convPosRange(r, defaultLine) {
    var m = getMonaco();
    var sl = r.start_line != null ? r.start_line : (r.startLineNumber != null ? r.startLineNumber : (r.start && r.start.line != null ? r.start.line + 1 : (defaultLine || 1)));
    var sc = r.start_col != null ? r.start_col : (r.startColumn != null ? r.startColumn : (r.start && r.start.character != null ? r.start.character + 1 : 1));
    var eln = r.end_line != null ? r.end_line : (r.endLineNumber != null ? r.endLineNumber : (r.end && r.end.line != null ? r.end.line + 1 : sl));
    var ec = r.end_col != null ? r.end_col : (r.endColumn != null ? r.endColumn : (r.end && r.end.character != null ? r.end.character + 1 : sc));
    sl = Math.max(1, parseInt(sl, 10) || 1);
    sc = Math.max(1, parseInt(sc, 10) || 1);
    eln = Math.max(1, parseInt(eln, 10) || sl);
    ec = Math.max(1, parseInt(ec, 10) || sc);
    if (m && m.Range) {
      try { return new m.Range(sl, sc, eln, ec); } catch (e) { ignoreErr(e); }
    }
    return { startLineNumber: sl, startColumn: sc, endLineNumber: eln, endColumn: ec };
  }

  function locToMonaco(loc) {
    if (!loc) return null;
    var fp = loc.file || loc.path || (loc.uri ? uriToFsPath(loc.uri) : '');
    if (!fp) return null;
    var ln = loc.line || loc.startLine || 1;
    var ch = loc.character || loc.col || loc.startColumn || 1;
    var endLn = loc.end_line || loc.endLine || ln;
    var endCh = loc.end_character || loc.endColumn || (ch + 1);
    var uri = pathToUri(fp);
    if (!uri) return null;
    var m = getMonaco();
    var range = m.Range ? new m.Range(ln, ch, endLn, endCh) : { startLineNumber: ln, startColumn: ch, endLineNumber: endLn, endColumn: endCh };
    return { uri: uri, range: range };
  }

  function normalizeTextEditsList(eds, defaultLine) {
    var out = [];
    (Array.isArray(eds) ? eds : []).forEach(function (e) {
      if (!e) return;
      if (e.range) {
        out.push({ range: convPosRange(e.range, defaultLine), text: e.newText != null ? e.newText : (e.new_text != null ? e.new_text : (e.text || '')) });
      } else if (e.start_line != null || e.startLineNumber != null) {
        out.push({ range: convPosRange(e, defaultLine), text: e.new_text != null ? e.new_text : (e.newText || '') });
      }
    });
    return out;
  }

  function groupEditsByFile(res) {
    var byFile = {};
    var add = function (file, eds) {
      if (!file || !eds || !eds.length) return;
      var key = normPath(file);
      if (!byFile[key]) byFile[key] = { file: file, edits: [] };
      byFile[key].edits = byFile[key].edits.concat(eds);
    };
    if (res && Array.isArray(res.file_edits)) {
      res.file_edits.forEach(function (grp) {
        if (grp && typeof grp === 'object' && !Array.isArray(grp)) {
          add(grp.file || grp.path || '', normalizeTextEditsList(grp.edits));
        }
      });
    } else if (res && res.file_edits && typeof res.file_edits === 'object') {
      Object.keys(res.file_edits).forEach(function (k) {
        var f = k.indexOf('file:') === 0 ? uriToFsPath(k) : k;
        add(f, normalizeTextEditsList(res.file_edits[k]));
      });
    }
    if (res && Array.isArray(res.edits)) {
      add(res.file || res.path || (pathForModel(hostState().editor && hostState().editor.getModel ? getHost().editor.getModel() : null) || ''), normalizeTextEditsList(res.edits));
    }
    var ws = res && (res.edit || (res.result && res.result.edit) || res.workspaceEdit);
    if (!ws && res && (res.changes || res.documentChanges)) ws = res;
    if (ws) {
      if (ws.changes && typeof ws.changes === 'object') {
        Object.keys(ws.changes).forEach(function (k) {
          var f = k.indexOf('file:') === 0 ? uriToFsPath(k) : k;
          add(f, normalizeTextEditsList(ws.changes[k]));
        });
      }
      (ws.documentChanges || []).forEach(function (dc) {
        if (dc && dc.textDocument) {
          var f = uriToFsPath(dc.textDocument.uri || '');
          add(f, normalizeTextEditsList(dc.edits));
        }
      });
    }
    return byFile;
  }

  function uriForModelTarget(file) {
    var mod = findModelForFile(file);
    if (mod && mod.uri) return mod.uri;
    return pathToUri(file);
  }

  async function ensureModelExistsForUri(file, content) {
    var m = getMonaco();
    var targetUri = uriForModelTarget(file);
    if (m.editor && typeof m.editor.getModel === 'function') {
      var existing = m.editor.getModel(targetUri);
      if (existing) return existing;
    }
    var text = content;
    if (typeof text !== 'string') {
      var r = await readFileContent(file);
      text = r.ok ? r.content : '';
    }
    if (!m.editor || typeof m.editor.createModel !== 'function') return null;
    try {
      var mod = m.editor.createModel(text, langForPath(file), targetUri);
      mod._xcpFilePath = file;
      return mod;
    } catch (e) {
      try {
        var m2 = m.editor.createModel(text, langForPath(file));
        m2._xcpFilePath = file;
        return m2;
      } catch (e2) { ignoreErr(e2); return null; }
    }
  }

  function syncTabsAndDiskForFile(file, text, saveToDisk) {
    var st = hostState();
    var tabs = Array.isArray(st.tabs) ? st.tabs : [];
    tabs.forEach(function (t) {
      if (t && t.kind === 'file' && eqPath(t.path, file)) {
        t.content = text;
        t.dirty = text !== t.savedContent;
        if (saveToDisk) {
          t.savedContent = text;
          t.dirty = false;
        }
      }
    });
    var model = findModelForFile(file);
    if (model) {
      var p = pathForModel(model);
      if (p) lspSendChange(p, text);
    }
    if (saveToDisk) {
      reqPost('/api/file/save', { path: file, content: text }, { silent: true }).then(function (r) {
        if (r && r.ok) {
          var st2 = hostState();
          (st2.tabs || []).forEach(function (t) {
            if (t && t.kind === 'file' && eqPath(t.path, file)) { t.savedContent = text; t.dirty = false; }
          });
        }
      }, ignoreErr);
      reqPost('/api/ext/lsp/save', { path: file, file_path: file, content: text, text: text }, { silent: true }).then(ignoreErr, ignoreErr);
    }
  }

  function schedulePersistFilesAfterMonacoEdit(files) {
    var uniq = {};
    (files || []).forEach(function (f) { if (f) uniq[normPath(f)] = f; });
    var runPersist = function () {
      Object.keys(uniq).forEach(function (k) {
        var f = uniq[k];
        var model = findModelForFile(f);
        var uriMod = null;
        try {
          var m = getMonaco();
          if (m && m.editor && typeof m.editor.getModel === 'function') {
            uriMod = m.editor.getModel(pathToUri(f));
          }
        } catch (e) { ignoreErr(e); }
        var text = model ? model.getValue() : (uriMod ? uriMod.getValue() : null);
        if (typeof text === 'string') syncTabsAndDiskForFile(f, text, true);
      });
      var h = getHost();
      try { if (h && typeof h.renderNavigator === 'function' && hostState().activeNav === 'project') h.renderNavigator(); } catch (e2) { ignoreErr(e2); }
    };
    setTimeout(runPersist, 140);
    setTimeout(runPersist, 480);
  }

  async function applyFileEditsToBackend(fileEdits, saveToDisk) {
    var groups = Array.isArray(fileEdits) ? fileEdits : [];
    for (var i = 0; i < groups.length; i++) {
      var grp = groups[i];
      if (!grp || !grp.file) continue;
      var file = grp.file;
      var edits = normalizeTextEditsList(grp.edits || []);
      if (!edits.length) continue;
      var model = findModelForFile(file);
      if (model && typeof model.applyEdits === 'function') {
        try {
          model.pushStackElement && model.pushStackElement();
          model.applyEdits(edits.map(function (e) { return { range: e.range, text: e.text }; }));
          model.pushStackElement && model.pushStackElement();
          syncTabsAndDiskForFile(file, model.getValue(), saveToDisk !== false);
          continue;
        } catch (e) { ignoreErr(e); }
      }
      var r = await readFileContent(file);
      var text = r.ok ? r.content : '';
      var m = getMonaco();
      var lines = text.split(/\r?\n/);
      var offsets = [0];
      var acc = 0;
      for (var ln = 0; ln < lines.length; ln++) {
        offsets.push(acc + lines[ln].length + 1);
        acc += lines[ln].length + 1;
      }
      var posOf = function (lineNumber, col) {
        var idx = Math.min(Math.max(lineNumber - 1, 0), lines.length - 1);
        var base = offsets[idx] || 0;
        return Math.min(base + Math.max(col - 1, 0), text.length);
      };
      var ops = edits.map(function (e) {
        return { s: posOf(e.range.startLineNumber, e.range.startColumn), t: posOf(e.range.endLineNumber, e.range.endColumn), text: e.text };
      }).sort(function (a, b) { return b.s - a.s; });
      for (var j = 0; j < ops.length; j++) {
        text = text.slice(0, ops[j].s) + ops[j].text + text.slice(ops[j].t);
      }
      void m;
      await reqPost('/api/file/save', { path: file, content: text }, { silent: true });
      if (model && typeof model.setValue === 'function') model.setValue(text);
      syncTabsAndDiskForFile(file, text, true);
    }
  }

  async function buildWorkspaceEdits(byFile) {
    var m = getMonaco();
    var out = [];
    var files = [];
    for (var key of Object.keys(byFile)) {
      var grp = byFile[key];
      if (!grp.edits.length) continue;
      var targetUri = uriForModelTarget(grp.file);
      await ensureModelExistsForUri(grp.file, undefined);
      var existing = m.editor.getModel(targetUri);
      var versionId = undefined;
      var arr = grp.edits.map(function (e) {
        var r = e.range;
        var rangeObj = { startLineNumber: r.startLineNumber, startColumn: r.startColumn, endLineNumber: r.endLineNumber, endColumn: r.endColumn };
        return {
          resource: existing ? existing.uri : targetUri,
          versionId: versionId,
          textEdit: { range: rangeObj, text: e.text }
        };
      });
      out = out.concat(arr);
      files.push(grp.file);
    }
    schedulePersistFilesAfterMonacoEdit(files);
    return { edits: out };
  }

  async function formatActiveDocument() {
    var h = getHost();
    var ed = h && h.editor;
    if (!ed || typeof ed.getModel !== 'function') { toast('没有活动编辑器'); return false; }
    var model = ed.getModel();
    if (!model) { toast('没有活动文档'); return false; }
    var fp = pathForModel(model);
    var text = model.getValue();
    if (fp) await ensureModelSynced(model);
    var res = await reqPost('/api/ext/lsp/format', { path: fp || '', file_path: fp || '', content: text, text: text }, { silent: true, timeoutMs: 30000 });
    var formatted = res && res.ok !== false && typeof res.formatted === 'string' ? res.formatted : null;
    if (formatted !== null) {
      var m = getMonaco();
      var range = typeof model.getFullModelRange === 'function' ? model.getFullModelRange() : { startLineNumber: 1, startColumn: 1, endLineNumber: model.getLineCount(), endColumn: model.getLineMaxColumn(model.getLineCount()) };
      ed.pushUndoStop && ed.pushUndoStop();
      ed.executeEdits('xcp-clang-format', [{ range: range, text: formatted }]);
      ed.pushUndoStop && ed.pushUndoStop();
      void m;
      var newText = model.getValue();
      var st = hostState();
      (st.tabs || []).forEach(function (t) {
        if (t && t.kind === 'file' && eqPath(t.path, fp)) {
          t.content = newText;
          t.dirty = t.content !== t.savedContent;
        }
      });
      if (fp) {
        lspSendChange(fp, newText);
        reqPost('/api/file/save', { path: fp, content: newText }, { silent: true }).then(function (r) {
          if (r && r.ok) {
            (st.tabs || []).forEach(function (t) {
              if (t && t.kind === 'file' && eqPath(t.path, fp)) { t.savedContent = newText; t.dirty = false; }
            });
          }
        }, ignoreErr);
      }
      toast('clang-format 已格式化当前文档');
      return true;
    }
    try {
      if (typeof ed.getAction === 'function') {
        var act = ed.getAction('editor.action.formatDocument');
        if (act) { await act.run(); toast('已执行 Monaco 默认格式化'); return true; }
      }
    } catch (e) { ignoreErr(e); }
    toast('格式化失败: ' + ((res && (res.error || res.message)) || 'clang-format 未返回结果'), 'error');
    return false;
  }

  async function triggerCompletion() {
    var h = getHost();
    var ed = h && h.editor;
    if (!ed) { toast('编辑器尚未就绪'); return false; }
    var model = ed.getModel && ed.getModel();
    if (model) await ensureModelSynced(model);
    if (typeof ed.focus === 'function') ed.focus();
    if (typeof ed.trigger === 'function') ed.trigger('xcp-ide', 'editor.action.triggerSuggest', {});
    await sleep(260);
    return true;
  }

  async function triggerHover(line, ch) {
    var h = getHost();
    var ed = h && h.editor;
    if (!ed) { toast('编辑器尚未就绪'); return false; }
    if (line && typeof ed.setPosition === 'function') {
      ed.setPosition({ lineNumber: parseInt(line, 10) || 1, column: parseInt(ch, 10) || 1 });
      ed.revealLineInCenter(parseInt(line, 10) || 1);
    }
    if (typeof ed.focus === 'function') ed.focus();
    if (typeof ed.trigger === 'function') ed.trigger('xcp-ide', 'editor.action.showHover', {});
    await sleep(280);
    return true;
  }

  function lspKindToMonacoKind(kind) {
    var m = getMonaco();
    var K = (m && m.languages && m.languages.CompletionItemKind) || {};
    var name = '';
    if (typeof kind === 'number') name = LSP_KIND_NAMES[kind] || '';
    else if (typeof kind === 'string' && kind) {
      var s = kind.charAt(0).toUpperCase() + kind.slice(1);
      name = s;
    }
    if (name && K[name] !== undefined) return K[name];
    if (K.Text !== undefined) return K.Text;
    if (K.Property !== undefined) return K.Property;
    return 18;
  }

  function lspSymKindToMonacoKind(kind) {
    var m = getMonaco();
    var SK = (m && m.languages && m.languages.SymbolKind) || {};
    var name = typeof kind === 'number' ? (LSP_SYM_KIND_NAMES[kind] || '') : String(kind || '');
    if (name && SK[name] !== undefined) return SK[name];
    return SK.Function !== undefined ? SK.Function : 11;
  }

  function registerLspProviders() {
    if (S.providersRegistered) return true;
    var m = getMonaco();
    if (!m || !m.languages) return false;
    var L = m.languages;
    var reg = function (name, fn) { if (typeof L[name] === 'function') { try { fn(L[name]); } catch (e) { ignoreErr(e); } } };
    var lspPosBody = function (model, position) {
      var p = pathForModel(model);
      return { path: p, file_path: p, line: position.lineNumber, character: position.column };
    };

    reg('registerCompletionItemProvider', function (fn) {
      fn(SRC_LANGS, {
        triggerCharacters: ['.', '>', ':', '(', ' ', '@', '[', '<'],
        provideCompletionItems: async function (model, position, context) {
          var p = pathForModel(model);
          if (!p || !isSourcePath(p)) return { suggestions: [] };
          await ensureModelSynced(model);
          var trig = (context && context.triggerCharacter) || '';
          var r = await reqPost('/api/ext/lsp/completion', {
            path: p, file_path: p, line: position.lineNumber, character: position.column,
            trigger: trig, trigger_char: trig
          }, { silent: true, timeoutMs: 20000 });
          var items = (r && Array.isArray(r.items)) ? r.items : (r && Array.isArray(r.suggestions) ? r.suggestions : []);
          var ruleObj = L.CompletionItemInsertTextRule || {};
          var snippetRule = ruleObj.InsertAsSnippet != null ? ruleObj.InsertAsSnippet : 4;
          var suggestions = items.map(function (it, idx) {
            var doc = it.documentation;
            var docObj = null;
            if (doc && typeof doc === 'object' && doc.value) docObj = { value: doc.value, isTrusted: true };
            else if (doc) docObj = { value: String(doc), isTrusted: true };
            var item = {
              label: it.label,
              kind: lspKindToMonacoKind(it.kind),
              insertText: it.insertText || it.label || '',
              detail: it.detail || '',
              documentation: docObj || undefined,
              sortText: it.sortText || (String(idx).padStart(5, '0')),
              filterText: it.filterText || it.label
            };
            if (it.is_snippet) item.insertTextRules = snippetRule;
            if (it.range) item.range = convPosRange(it.range, position.lineNumber);
            return item;
          });
          return { suggestions: suggestions, incomplete: !!(r && r.is_incomplete) };
        }
      });
    });

    reg('registerDefinitionProvider', function (fn) {
      fn(SRC_LANGS, {
        provideDefinition: async function (model, position) {
          if (!pathForModel(model)) return [];
          await ensureModelSynced(model);
          var r = await reqPost('/api/ext/lsp/definition', lspPosBody(model, position), { silent: true, timeoutMs: 15000 });
          var locs = (r && Array.isArray(r.locations)) ? r.locations : (Array.isArray(r) ? r : []);
          return locs.map(locToMonaco).filter(Boolean);
        }
      });
    });

    reg('registerDeclarationProvider', function (fn) {
      fn(SRC_LANGS, {
        provideDeclaration: async function (model, position) {
          if (!pathForModel(model)) return [];
          await ensureModelSynced(model);
          var r = await reqPost('/api/ext/lsp/declaration', lspPosBody(model, position), { silent: true, timeoutMs: 15000 });
          var locs = (r && Array.isArray(r.locations)) ? r.locations : [];
          return locs.map(locToMonaco).filter(Boolean);
        }
      });
    });

    reg('registerReferenceProvider', function (fn) {
      fn(SRC_LANGS, {
        provideReferences: async function (model, position) {
          if (!pathForModel(model)) return [];
          await ensureModelSyncSafe(model);
          var r = await reqPost('/api/ext/lsp/references', lspPosBody(model, position), { silent: true, timeoutMs: 25000 });
          var locs = (r && Array.isArray(r.locations)) ? r.locations : [];
          return locs.map(locToMonaco).filter(Boolean);
        }
      });
    });

    reg('registerHoverProvider', function (fn) {
      fn(SRC_LANGS, {
        provideHover: async function (model, position) {
          var p = pathForModel(model);
          if (!p) return null;
          await ensureModelSynced(model);
          var posArgs = lspPosBody(model, position);
          var clangdP = reqPost('/api/ext/lsp/hover', posArgs, { silent: true, timeoutMs: 12000 });
          var dbg = hostState().debug || {};
          var lldbP = Promise.resolve(null);
          if (dbg.status === 'paused' || dbg.status === 'running' && dbg.stopped_file) {
            var expr = '';
            try {
              var ed = getHost() && getHost().editor;
              var sel = ed && ed.getSelection && ed.getSelection();
              if (sel && !sel.isEmpty() && model.getValueInRange) {
                var selTxt = model.getValueInRange(sel).trim();
                if (selTxt && selTxt.length < 120 && selTxt.indexOf('\n') < 0) expr = selTxt;
              }
              if (!expr && model.getWordAtPosition) {
                var w = model.getWordAtPosition(position);
                if (w && w.word) expr = w.word;
              }
            } catch (e) { ignoreErr(e); }
            if (expr) {
              lldbP = reqPost('/api/ext/debug/eval', { exprs: [expr] }, { silent: true, timeoutMs: 6000 });
            }
          }
          var both = await Promise.all([clangdP, lldbP]);
          var parts = [];
          var hoverRes = both[0];
          var md = hoverRes && (hoverRes.markdown || (typeof hoverRes.contents === 'string' ? hoverRes.contents : ''));
          if (md) parts.push(String(md));
          var ev = both[1];
          if (ev && Array.isArray(ev.results) && ev.results.length) {
            var it = ev.results[0] || {};
            var val = it.summary != null && it.summary !== '' ? it.summary : (it.value != null ? it.value : '');
            var typeStr = it.type ? '  : ' + it.type : '';
            var block = '**LLDB 当前值**\n\n```text\n' + exprLabelFromResult(it) + ' = ' + String(val) + (typeStr ? '   (' + it.type + ')' : '') + '\n```';
            if (it.error && !val) block = '**LLDB 求值**\n\n```text\n' + String(it.error) + '\n```';
            parts.unshift(block);
          }
          if (!parts.length) return null;
          return { contents: [{ value: parts.join('\n\n---\n\n'), isTrusted: true }] };
        }
      });
    });

    reg('registerSignatureHelpProvider', function (fn) {
      fn(SRC_LANGS, {
        signatureHelpTriggerCharacters: ['(', ','],
        signatureHelpRetriggerCharacters: [','],
        provideSignatureHelp: async function (model, position) {
          if (!pathForModel(model)) return null;
          await ensureModelSynced(model);
          var r = await reqPost('/api/ext/lsp/signatureHelp', lspPosBody(model, position), { silent: true, timeoutMs: 15000 });
          var sigs = (r && Array.isArray(r.signatures)) ? r.signatures : [];
          if (!sigs.length) return null;
          var normSigs = sigs.map(function (s) {
            var doc = s.documentation;
            var dval = doc ? (typeof doc === 'object' ? { value: doc.value || '' } : { value: String(doc) }) : undefined;
            return {
              label: String(s.label || ''),
              documentation: dval,
              parameters: (s.parameters || []).map(function (pa) {
                var lbl = pa && pa.label;
                if (Array.isArray(lbl) && lbl.length === 2) {
                  var src = String(s.label || '');
                  lbl = src.slice(lbl[0], lbl[1]);
                }
                var pdoc = pa && pa.documentation;
                return { label: String(lbl || ''), documentation: pdoc ? (typeof pdoc === 'object' ? { value: pdoc.value || '' } : String(pdoc)) : undefined };
              })
            };
          });
          return {
            value: {
              signatures: normSigs,
              activeSignature: Number(r.activeSignature || 0),
              activeParameter: Number(r.activeParameter || 0)
            },
            dispose: xcpNoop
          };
        }
      });
    });

    reg('registerDocumentSymbolProvider', function (fn) {
      fn(SRC_LANGS, {
        provideDocumentSymbols: async function (model) {
          var p = pathForModel(model);
          if (!p) return [];
          await ensureModelSynced(model);
          var r = await reqPost('/api/ext/lsp/documentSymbol', { path: p, file_path: p }, { silent: true, timeoutMs: 15000 });
          var list = (r && Array.isArray(r.symbols)) ? r.symbols : [];
          return list.map(function (s) {
            var ln = Number(s.line || 1) || 1;
            var ch = Number(s.character || 1) || 1;
            var eln = Number(s.end_line || ln) || ln;
            var ech = Number(s.end_character || (ch + Math.max(1, String(s.name || '').length))) || ch;
            var range = { startLineNumber: Math.min(ln, eln), startColumn: 1, endLineNumber: eln, endColumn: ech };
            var selRange = { startLineNumber: ln, startColumn: ch, endLineNumber: ln, endColumn: ch + Math.max(1, String(s.name || '').length) };
            return {
              name: String(s.name || ''),
              detail: s.detail || s.container || '',
              kind: lspSymKindToMonacoKind(s.kind),
              range: range,
              selectionRange: selRange,
              tags: []
            };
          });
        }
      });
    });

    reg('registerRenameProvider', function (fn) {
      fn(SRC_LANGS, {
        resolveRenameLocation: async function (model, position) {
          var word = model.getWordAtPosition ? model.getWordAtPosition(position) : null;
          var range = word
            ? { startLineNumber: position.lineNumber, startColumn: word.startColumn, endLineNumber: position.lineNumber, endColumn: word.endColumn }
            : { startLineNumber: position.lineNumber, startColumn: position.column, endLineNumber: position.lineNumber, endColumn: position.column + 1 };
          return { range: range, text: word ? word.word : '' };
        },
        provideRenameEdits: async function (model, position, newName) {
          var p = pathForModel(model);
          if (!p) return { edits: [], rejectReason: '未找到文件路径' };
          await ensureModelSynced(model);
          var r = await reqPost('/api/ext/lsp/rename', {
            path: p, file_path: p, line: position.lineNumber, character: position.column, newName: newName, new_name: newName
          }, { silent: true, timeoutMs: 30000 });
          var byFile = groupEditsByFile(r || {});
          var fileKeys = Object.keys(byFile);
          if (!fileKeys.length) {
            return { edits: [], rejectReason: (r && r.error) ? (typeof r.error === 'string' ? r.error : JSON.stringify(r.error)) : 'clangd 未返回重命名编辑（请确认 clangd 已启动且符号可重命名）' };
          }
          return buildWorkspaceEdits(byFile);
        }
      });
    });

    reg('registerCodeActionProvider', function (fn) {
      fn(SRC_LANGS, {
        provideCodeActions: async function (model, range, context) {
          var p = pathForModel(model);
          if (!p) return { actions: [], dispose: xcpNoop };
          await ensureModelSynced(model);
          var startLine = range && range.startLineNumber ? range.startLineNumber : (context && context.range ? context.range.startLineNumber : 1);
          var startCol = range && range.startColumn ? range.startColumn : 1;
          var body = { path: p, file_path: p, line: startLine, character: startCol };
          var r = await reqPost('/api/ext/lsp/codeAction', body, { silent: true, timeoutMs: 25000 });
          var acts = (r && Array.isArray(r.actions)) ? r.actions : [];
          var out = [];
          for (var ai = 0; ai < acts.length; ai++) {
            var a = acts[ai];
            var byFile = groupEditsByFile(a);
            var flat = [];
            var filesList = [];
            var keys = Object.keys(byFile);
            for (var ki = 0; ki < keys.length; ki++) {
              var grp = byFile[keys[ki]];
              if (!grp.edits.length) continue;
              var mod = await ensureModelExistsForUri(grp.file, undefined);
              var targetUri = mod && mod.uri ? mod.uri : uriForModelTarget(grp.file);
              grp.edits.forEach(function (e) {
                var r0 = e.range;
                flat.push({
                  resource: targetUri,
                  versionId: undefined,
                  textEdit: {
                    range: { startLineNumber: r0.startLineNumber, startColumn: r0.startColumn, endLineNumber: r0.endLineNumber, endColumn: r0.endColumn },
                    text: e.text
                  }
                });
              });
              if (filesList.indexOf(grp.file) < 0) filesList.push(grp.file);
            }
            if (flat.length) {
              var itemOut = { title: String(a.title || 'Quick Fix'), kind: a.kind || 'quickfix', edit: { edits: flat } };
              if (typeof L.registerCommand === 'function') {
                itemOut.command = { id: 'xcp.afterCodeAction', title: itemOut.title, arguments: [filesList] };
              }
              out.push(itemOut);
            }
          }
          return { actions: out, dispose: xcpNoop };
        }
      });
    });

    var fmtFn = L.registerDocumentFormattingEditProvider || L.registerDocumentFormattingEditProvider || L.registerDocumentFormattingProvider;
    if (typeof fmtFn === 'function') {
      try {
        fmtFn.call(L, SRC_LANGS, {
          provideDocumentFormattingEdits: async function (model) {
            var p = pathForModel(model);
            var txt = model.getValue();
            var r = await reqPost('/api/ext/lsp/format', { path: p || '', file_path: p || '', content: txt, text: txt }, { silent: true, timeoutMs: 30000 });
            if (!r || r.ok === false || typeof r.formatted !== 'string') return [];
            var range = typeof model.getFullModelRange === 'function' ? model.getFullModelRange() : convPosRange({ start_line: 1, start_col: 1, end_line: model.getLineCount(), end_col: 99999 });
            var out = [{ range: range, text: r.formatted }];
            if (p) {
              setTimeout(function () { syncTabsAndDiskForFile(p, model.getValue(), true); }, 150);
            }
            return out;
          }
        });
      } catch (e) { ignoreErr(e); }
    }

    if (!S.codeActionCmdRegistered && typeof L.registerCommand === 'function') {
      try {
        L.registerCommand('xcp.afterCodeAction', function (filesList) {
          if (Array.isArray(filesList) && filesList.length) schedulePersistFilesAfterMonacoEdit(filesList);
          return true;
        });
        S.codeActionCmdRegistered = true;
      } catch (e) { ignoreErr(e); }
    }
    S.providersRegistered = true;
    return true;
  }

  function exprLabelFromResult(it) {
    return it.expr || it.name || 'expr';
  }

  function ensureModelSyncSafe(model) {
    return ensureModelSynced(model);
  }

  function ensureModelsForFileList(files) {
    (files || []).forEach(function (f) {
      var targetUri = uriForModelTarget(f);
      var m = getMonaco();
      if (m && m.editor && typeof m.editor.getModel === 'function' && m.editor.getModel(targetUri)) return;
      readFileContent(f).then(function (r) {
        ensureModelExistsForUri(f, r.ok ? r.content : '');
      }, ignoreErr);
    });
  }

  function registerEditorOpenerBridge() {
    var m = getMonaco();
    if (S.editorOpenerRegistered || !m || !m.editor || typeof m.editor.registerEditorOpener !== 'function') return;
    try {
      m.editor.registerEditorOpener({
        openCodeEditor: function (source, resource, selection) {
          var p = resource ? (resource.fsPath || (resource.scheme === 'file' ? uriToFsPath(resource.path) : '')) : '';
          if (!p && resource && resource.path) p = resource.path;
          var line = selection ? (selection.lineNumber || selection.startLineNumber || (selection.range && selection.range.startLineNumber) || 1) : 1;
          var col = selection ? (selection.column || selection.startColumn || (selection.range && selection.range.startColumn) || 1) : 1;
          if (!p) return Promise.resolve(false);
          return openTargetFile(p, line, col).then(function () { return true; }, function () { return false; });
        }
      });
      S.editorOpenerRegistered = true;
    } catch (e) {
      ignoreErr(e);
    }
  }

  // ======================= Debug Mode, Variables Tree, Watch, Breakpoints, Device Logs =======================

  function currentDbgMode() {
    var st = hostState();
    var m = (st && st.selectedDbgMode) || S.dbgModeState.mode || 'local-lldb';
    return DBG_MODES[m] ? m : 'local-lldb';
  }

  function syncDebugModeLabel() {
    var lbl = $id('lbl-dbg-mode');
    if (!lbl) return;
    var mode = currentDbgMode();
    S.dbgModeState.mode = mode;
    var info = DBG_MODES[mode];
    if (info) lbl.textContent = info.label;
    var badgeEl = $id('dbg-status-badge');
    var dbg = hostState().debug || {};
    if (badgeEl && dbg.status) {
      badgeEl.textContent = 'LLDB: ' + dbg.status + (dbg.stopped_line ? (' @ ' + baseName(dbg.stopped_file || '') + ':' + dbg.stopped_line) : '');
    }
  }

  function setDebugMode(mode, lane) {
    if (mode && DBG_MODES[mode]) S.dbgModeState.mode = mode;
    if (lane) S.dbgModeState.lane = lane;
    var h = getHost();
    if (h && h.state) {
      if (h.state.debug) h.state.debug.mode = S.dbgModeState.mode;
      h.state.selectedDbgMode = S.dbgModeState.mode;
      if (typeof h.syncCapsuleUI === 'function') h.syncCapsuleUI();
    }
    syncDebugModeLabel();
    return Object.assign({}, S.dbgModeState);
  }

  function closeMenus() {
    S.menus.forEach(function (m) { if (m && m.parentNode) m.parentNode.removeChild(m); });
    S.menus = [];
    S.toolsMenuEl = null;
    S.dbgMenuEl = null;
  }

  function buildStartDebugPayload(extra) {
    var mode = (extra && extra.mode) || currentDbgMode();
    var bid = (extra && extra.bundle_id) || guessBundleId() || DEFAULT_BUNDLE_ID;
    var pd = projectDir();
    var xp = xcodeprojPath();
    return Object.assign({
      mode: mode,
      bundle_id: bid,
      project_dir: pd,
      xcodeproj: xp,
      auto_run: true
    }, extra || {});
  }

  async function startDebugSession(extra) {
    var payload = buildStartDebugPayload(extra);
    setDebugMode(payload.mode, payload.lane);
    toast('启动调试: ' + (DBG_MODES[payload.mode] ? DBG_MODES[payload.mode].label : payload.mode));
    var r = await reqPost('/api/debug/start', payload, { timeoutMs: 60000 });
    syncDebugModeLabel();
    return r;
  }

  async function stopDebugSession() {
    var r = await reqPost('/api/ext/debug/stop', {}, { silent: true, timeoutMs: 15000 });
    if (!r || r.ok === false) {
      r = await reqPost('/api/debug/action', { action: 'stop' }, { silent: true, timeoutMs: 15000 });
    }
    syncDebugModeLabel();
    return r;
  }

  function openDebugModeMenu(anchor) {
    if (S.dbgMenuEl) { closeMenus(); return; }
    closeMenus();
    var menu = el('div', 'xcp-menu');
    menu.appendChild(el('div', 'xcp-menu-title', 'LLDB 调试后端'));
    Object.keys(DBG_MODES).forEach(function (k) {
      var info = DBG_MODES[k];
      var isCur = currentDbgMode() === k;
      var item = el('button', 'xcp-menu-item' + (isCur ? ' xcp-menu-checked' : ''));
      var left = el('div', 'xcp-menu-label');
      var txtWrap = el('div');
      txtWrap.appendChild(el('div', '', (isCur ? '✓ ' : '') + info.title));
      txtWrap.appendChild(el('span', 'xcp-menu-sub', info.sub));
      left.appendChild(txtWrap);
      item.appendChild(left);
      item.appendChild(el('span', 'xcp-menu-hint', info.sdk));
      item.addEventListener('click', function () {
        setDebugMode(k, '');
        closeMenus();
        toast('已切换调试后端: ' + info.label);
      });
      menu.appendChild(item);
    });
    document.body.appendChild(menu);
    var rect = anchor.getBoundingClientRect();
    var mh = menu.offsetHeight || 220;
    var top = Math.max(8, rect.top - mh - 6);
    var leftPos = Math.min(window.innerWidth - 320, Math.max(8, rect.left));
    menu.style.top = top + 'px';
    menu.style.left = leftPos + 'px';
    S.dbgMenuEl = menu;
    S.menus.push(menu);
  }

  function activeNativeDebugTab() {
    var active = document.querySelector('#debug-vars-pane .pane-subbar .subtab.active');
    return active ? (active.getAttribute('data-dpane') || 'vars') : 'vars';
  }

  function selectDebugTab(tab) {
    var bar = document.querySelector('#debug-vars-pane .pane-subbar');
    if (!bar) return;
    var btns = bar.querySelectorAll('.subtab');
    var matched = null;
    btns.forEach(function (b) {
      var k = b.getAttribute('data-dpane') || b.getAttribute('data-xcp-dpane');
      if (k === tab) matched = b;
    });
    if (!matched) return;
    btns.forEach(function (b) { b.classList.remove('active'); });
    matched.classList.add('active');
    var xcpKey = matched.getAttribute('data-xcp-dpane');
    if (xcpKey) {
      S.activeXcpPane = xcpKey;
      if (xcpKey === 'watch') renderWatchPane(true);
      else if (xcpKey === 'bps') renderBpsIntoVarsList(true);
      else if (xcpKey === 'devlogs') renderDevLogsPane();
    } else {
      S.activeXcpPane = null;
      var h = getHost();
      if (h && h.state) h.state.activeDebugPane = tab;
      if (h && typeof h.renderDebugPane === 'function') h.renderDebugPane();
      if (tab === 'vars') scheduleVarTreeRefresh(30);
    }
  }

  function scheduleVarTreeRefresh(delayMs) {
    if (S.activeXcpPane) return;
    if (activeNativeDebugTab() !== 'vars') return;
    if (S.varsTimer) clearTimeout(S.varsTimer);
    S.varsTimer = setTimeout(function () {
      S.varsTimer = null;
      renderVarTreeIntoVarsList();
    }, delayMs || 40);
  }

  function renderVarNodeRows(container, nodes, depth) {
    (nodes || []).forEach(function (v) {
      if (!v) return;
      var row = el('div', 'xcp-var-row');
      row.style.paddingLeft = (6 + depth * 14) + 'px';
      var ref = v.ref || v.variable_ref || '';
      var hasKids = (Number(v.num_children || 0) > 0) || (Array.isArray(v.children) && v.children.length > 0);
      var isExp = !!(ref && S.expandedRefs[ref]);
      var arrow = el('span', 'xcp-var-arrow', hasKids ? (isExp ? '▾' : '▸') : ' ');
      if (hasKids && ref) {
        arrow.addEventListener('click', async function (ev) {
          ev.stopPropagation();
          if (S.expandedRefs[ref]) {
            delete S.expandedRefs[ref];
            renderVarTreeIntoVarsList();
            return;
          }
          S.expandedRefs[ref] = true;
          if ((!v.children || !v.children.length) && !S.expandCache[ref] && !S.expandingRefs[ref]) {
            S.expandingRefs[ref] = true;
            renderVarTreeIntoVarsList();
            var res = await reqPost('/api/ext/debug/expand', { ref: ref }, { silent: true, timeoutMs: 12000 });
            delete S.expandingRefs[ref];
            if (res && Array.isArray(res.children)) S.expandCache[ref] = res.children;
          }
          renderVarTreeIntoVarsList();
        });
      }
      row.appendChild(arrow);
      row.appendChild(el('span', 'xcp-var-name', String(v.name || '?')));
      if (v.type) row.appendChild(el('span', 'xcp-var-type', String(v.type)));
      var valStr = (v.summary != null && v.summary !== '') ? String(v.summary) : String(v.value != null ? v.value : '');
      var valEl = el('span', 'xcp-var-val', valStr);
      valEl.title = valStr;
      row.appendChild(valEl);
      if (depth === 0 && v.name) {
        var wb = el('button', 'xcp-var-watch-btn', '+Watch');
        wb.title = '添加到 Watch 观察列表';
        wb.addEventListener('click', function (ev) {
          ev.stopPropagation();
          addWatchExpr(v.name);
        });
        row.appendChild(wb);
      }
      container.appendChild(row);
      if (isExp) {
        var kids = (Array.isArray(v.children) && v.children.length) ? v.children : (S.expandCache[ref] || []);
        if (S.expandingRefs[ref]) {
          var loading = el('div', 'xcp-var-empty', '展开中...');
          loading.style.paddingLeft = (22 + depth * 14) + 'px';
          container.appendChild(loading);
        } else if (kids.length) {
          renderVarNodeRows(container, kids, depth + 1);
        }
      }
    });
  }

  function renderVarTreeIntoVarsList() {
    if (S.activeXcpPane || activeNativeDebugTab() !== 'vars') return;
    var host = $id('vars-list');
    if (!host) return;
    var dbg = hostState().debug || {};
    var vars = Array.isArray(dbg.variables) ? dbg.variables : [];
    if (!vars.length) return;
    S.varsSuppress = true;
    try {
      clearNode(host);
      var tree = el('div', 'xcp-var-tree');
      renderVarNodeRows(tree, vars, 0);
      host.appendChild(tree);
    } finally {
      setTimeout(function () { S.varsSuppress = false; }, 20);
    }
  }

  async function addWatchExpr(expr) {
    var ex = String(expr || '').trim();
    if (!ex) return { ok: false, error: 'empty expr' };
    var r = await reqPost('/api/ext/debug/watch/add', { expr: ex }, { silent: true, timeoutMs: 12000 });
    if (r && Array.isArray(r.watches)) S.watchesCache = r.watches;
    toast('已添加 Watch: ' + ex);
    if (S.activeXcpPane === 'watch') renderWatchPane(true);
    return r;
  }

  async function removeWatchExpr(expr) {
    var r = await reqPost('/api/ext/debug/watch/remove', { expr: expr }, { silent: true, timeoutMs: 12000 });
    if (r && Array.isArray(r.watches)) S.watchesCache = r.watches;
    if (S.activeXcpPane === 'watch') renderWatchPane(false);
    return r;
  }

  async function scheduleWatchValuesRefresh() {
    var r = await reqGet('/api/ext/debug/watches', null, { silent: true, timeoutMs: 8000 });
    if (r && Array.isArray(r.watches)) S.watchesCache = r.watches;
    var dbg = hostState().debug || {};
    if (dbg.status === 'paused' && S.watchesCache.length) {
      var exprs = S.watchesCache.map(function (w) { return typeof w === 'string' ? w : (w.expr || ''); }).filter(Boolean);
      if (exprs.length) {
        var ev = await reqPost('/api/ext/debug/eval', { exprs: exprs }, { silent: true, timeoutMs: 10000 });
        if (ev && Array.isArray(ev.results)) {
          S.watchesCache = exprs.map(function (ex, idx) {
            var it = ev.results[idx] || {};
            return { expr: ex, type: it.type || '', value: it.summary || it.value || it.error || '', error: it.error || '' };
          });
        }
      }
    }
    if (S.activeXcpPane === 'watch') renderWatchPane(false);
  }

  async function renderWatchPane(fetchFirst) {
    var host = $id('vars-list');
    if (!host) return;
    if (fetchFirst) await scheduleWatchValuesRefresh();
    S.varsSuppress = true;
    try {
      clearNode(host);
      var wrap = el('div');
      wrap.style.padding = '6px';
      var bar = el('div', 'xcp-row');
      bar.style.marginBottom = '8px';
      var inp = mkInput('', '添加 Watch 表达式，如 asum / self.device / i', 'xcp-input xcp-grow');
      var addBtn = mkBtn('+ 添加', 'xcp-btn xcp-btn-sm xcp-btn-primary', async function () {
        if (!inp.value.trim()) return;
        await addWatchExpr(inp.value.trim());
        inp.value = '';
        await scheduleWatchValuesRefresh();
      });
      var refBtn = mkBtn('刷新', 'xcp-btn xcp-btn-sm', function () { scheduleWatchValuesRefresh(); });
      inp.addEventListener('keydown', function (e) { if (e.key === 'Enter') addBtn.click(); });
      bar.appendChild(inp);
      bar.appendChild(addBtn);
      bar.appendChild(refBtn);
      wrap.appendChild(bar);

      var list = S.watchesCache || [];
      if (!list.length) {
        wrap.appendChild(el('div', 'xcp-var-empty', '暂无 Watch 表达式。输入变量名或表达式添加，暂停断点时自动求值。'));
      } else {
        var tbl = el('table', 'xcp-wtable');
        tbl.innerHTML = '<thead><tr><th>表达式</th><th>类型</th><th>值</th><th></th></tr></thead>';
        var tb = el('tbody');
        list.forEach(function (w) {
          var expr = typeof w === 'string' ? w : (w.expr || '');
          var tr = el('tr');
          tr.appendChild(el('td', 'xcp-var-name', expr));
          tr.appendChild(el('td', 'xcp-var-type', w.type || ''));
          tr.appendChild(el('td', 'xcp-mono', String(w.summary || w.value || w.error || '<未暂停>')));
          var tdAct = el('td');
          tdAct.appendChild(mkBtn('×', 'xcp-btn xcp-btn-sm xcp-btn-ghost', function () { removeWatchExpr(expr); }, '移除'));
          tr.appendChild(tdAct);
          tb.appendChild(tr);
        });
        tbl.appendChild(tb);
        wrap.appendChild(tbl);
      }
      host.appendChild(wrap);
    } finally {
      setTimeout(function () { S.varsSuppress = false; }, 20);
    }
  }

  async function upsertBreakpointExt(bp) {
    var r = await reqPost('/api/ext/debug/breakpoint/upsert', bp, { silent: true, timeoutMs: 12000 });
    if (r && Array.isArray(r.breakpoints) && hostState().debug) {
      hostState().debug.breakpoints = r.breakpoints;
    }
    refreshDebugDecorations();
    if (S.activeXcpPane === 'bps') renderBpsIntoVarsList(false);
    return r;
  }

  function renderBpsIntoVarsList() {
    var host = $id('vars-list');
    if (!host) return;
    S.varsSuppress = true;
    try {
      clearNode(host);
      var wrap = el('div');
      wrap.style.padding = '6px';
      var bar = el('div', 'xcp-row');
      bar.style.marginBottom = '8px';
      bar.style.flexWrap = 'wrap';
      var symInp = mkInput('', '符号名（如 arch_label）', 'xcp-input xcp-grow');
      bar.appendChild(symInp);
      bar.appendChild(mkBtn('+ 符号断点', 'xcp-btn xcp-btn-sm xcp-btn-primary', async function () {
        var sym = symInp.value.trim() || 'arch_label';
        await upsertBreakpointExt({ kind: 'symbol', symbol: sym, enabled: true });
        symInp.value = '';
        toast('已添加符号断点: ' + sym);
      }));
      bar.appendChild(mkBtn('+ C++ 异常断点', 'xcp-btn xcp-btn-sm', async function () {
        await upsertBreakpointExt({ kind: 'exception', exception_lang: 'c++', enabled: true });
        toast('已添加 C++ 异常断点');
      }));
      bar.appendChild(mkBtn('+ ObjC 异常断点', 'xcp-btn xcp-btn-sm', async function () {
        await upsertBreakpointExt({ kind: 'exception', exception_lang: 'objc', enabled: true });
        toast('已添加 ObjC 异常断点');
      }));
      wrap.appendChild(bar);

      var bps = (hostState().debug && hostState().debug.breakpoints) || [];
      if (!bps.length) {
        wrap.appendChild(el('div', 'xcp-var-empty', '暂无断点。点击代码行号栏或上方按钮添加行/条件/符号/异常断点。'));
      } else {
        bps.forEach(function (bp) {
          var row = el('div', 'xcp-bp-item');
          var chk = document.createElement('input');
          chk.type = 'checkbox';
          chk.checked = bp.enabled !== false;
          chk.addEventListener('change', function () {
            upsertBreakpointExt(Object.assign({}, bp, { enabled: chk.checked }));
          });
          row.appendChild(chk);
          var info = el('div', 'xcp-bp-title');
          var kind = bp.kind || (bp.symbol ? 'symbol' : (bp.exception_lang || bp.exc_lang ? 'exception' : 'line'));
          var label = kind === 'symbol' ? ('[Symbol] ' + (bp.symbol || bp.name))
            : kind === 'exception' ? ('[Exception] ' + (bp.exception_lang || bp.exc_lang || 'c++'))
            : (baseName(bp.file || bp.name || '') + ':' + bp.line);
          info.appendChild(el('div', 'xcp-mono', label));
          if (bp.condition) info.appendChild(el('span', 'xcp-bp-cond', 'if (' + bp.condition + ')'));
          info.addEventListener('click', function () {
            if (bp.file && bp.line) openTargetFile(bp.file, bp.line, 1);
          });
          row.appendChild(info);
          var condInp = mkInput(bp.condition || '', '条件表达式', 'xcp-input');
          condInp.style.width = '115px';
          condInp.style.height = '24px';
          condInp.addEventListener('change', function () {
            upsertBreakpointExt(Object.assign({}, bp, { condition: condInp.value.trim() }));
          });
          row.appendChild(condInp);
          row.appendChild(mkBtn('×', 'xcp-btn xcp-btn-sm xcp-btn-ghost', async function () {
            var r = await reqPost('/api/ext/debug/breakpoint/delete', { id: bp.id }, { silent: true });
            if (r && Array.isArray(r.breakpoints) && hostState().debug) hostState().debug.breakpoints = r.breakpoints;
            refreshDebugDecorations();
            renderBpsIntoVarsList();
          }, '删除断点'));
          wrap.appendChild(row);
        });
      }
      host.appendChild(wrap);
    } finally {
      setTimeout(function () { S.varsSuppress = false; }, 20);
    }
  }

  function ingestDeviceLogItem(item) {
    if (!item || !item.line) return;
    S.devLogs.push(item);
    if (S.devLogs.length > 1200) S.devLogs = S.devLogs.slice(-900);
    if (S.activeXcpPane === 'devlogs') {
      var view = document.querySelector('#vars-list .xcp-log-view');
      if (view) {
        appendDevLogNode(view, item);
        view.scrollTop = view.scrollHeight;
      }
    }
  }

  function appendDevLogNode(view, item) {
    var line = String(item.line || '');
    var flt = (S.devLogFilter || '').trim().toLowerCase();
    if (flt && line.toLowerCase().indexOf(flt) < 0) return;
    var cls = 'xcp-log-line';
    var low = line.toLowerCase();
    if (line.indexOf('[Canary') >= 0 || low.indexOf('canary') >= 0) cls += ' xcp-log-canary';
    else if (low.indexOf('fault') >= 0 || low.indexOf('fatal') >= 0) cls += ' xcp-log-err xcp-log-fault';
    else if (low.indexOf('error') >= 0) cls += ' xcp-log-err';
    else if (low.indexOf('warn') >= 0) cls += ' xcp-log-warn';
    view.appendChild(el('div', cls, line));
  }

  async function startDeviceLogs(opts) {
    var o = opts || {};
    var src = 'usb';
    S.devLogSource = src;
    var body = Object.assign({
      source: src,
      udid: o.udid || '',
      process: o.process || '',
      filter: o.filter || S.devLogFilter || ''
    }, o);
    var r = await reqPost('/api/ext/logs/start', body, { timeoutMs: 20000 });
    if (r && r.ok !== false) {
      S.devLogStreamId = r.stream_id || '';
      S.devLogRunning = true;
      var hist = await reqGet('/api/ext/logs/history', { stream_id: S.devLogStreamId, limit: 200 }, { silent: true });
      if (hist && Array.isArray(hist.logs)) {
        hist.logs.forEach(function (x) { ingestDeviceLogItem(typeof x === 'string' ? { line: x } : x); });
      }
      if (S.activeXcpPane === 'devlogs') renderDevLogsPane();
    }
    return r;
  }

  async function stopDeviceLogs() {
    var r = await reqPost('/api/ext/logs/stop', { stream_id: S.devLogStreamId }, { silent: true });
    S.devLogRunning = false;
    S.devLogStreamId = '';
    if (S.activeXcpPane === 'devlogs') renderDevLogsPane();
    return r;
  }

  function renderDevLogsPane() {
    var host = $id('vars-list');
    if (!host) return;
    S.varsSuppress = true;
    try {
      clearNode(host);
      var wrap = el('div', 'xcp-devlogs-wrap');
      wrap.style.padding = '6px';
      var bar = el('div', 'xcp-row');
      var sel = mkSelect([
        { value: 'usb', label: 'USB iOS 真机 (Windows)' }
      ], 'usb', function (v) { S.devLogSource = v; });
      var fltInp = mkInput(S.devLogFilter, '过滤关键词，如 Canary', 'xcp-input xcp-grow');
      fltInp.addEventListener('input', function () { S.devLogFilter = fltInp.value; renderDevLogsPane(); });
      var btnToggle = mkBtn(S.devLogRunning ? '停止日志流' : '启动日志流', 'xcp-btn xcp-btn-sm ' + (S.devLogRunning ? 'xcp-btn-danger' : 'xcp-btn-primary'), function () {
        if (S.devLogRunning) stopDeviceLogs(); else startDeviceLogs({ source: 'usb' });
      });
      var btnClr = mkBtn('清空', 'xcp-btn xcp-btn-sm', function () { S.devLogs = []; renderDevLogsPane(); });
      bar.appendChild(sel);
      bar.appendChild(fltInp);
      bar.appendChild(btnToggle);
      bar.appendChild(btnClr);
      wrap.appendChild(bar);
      var view = el('div', 'xcp-log-view');
      if (!S.devLogs.length) {
        view.appendChild(el('div', 'xcp-var-empty', S.devLogRunning ? '已连接实时日志流，等待 USB 真机 App 日志输出...' : '点击「启动日志流」实时捕获 Windows USB 直连 iPhone / iPad 系统日志。'));
      } else {
        S.devLogs.forEach(function (it) { appendDevLogNode(view, it); });
        view.scrollTop = view.scrollHeight;
      }
      wrap.appendChild(view);
      host.appendChild(wrap);
    } finally {
      setTimeout(function () { S.varsSuppress = false; }, 20);
    }
  }

  function mountDebugSubtabs() {
    var bar = document.querySelector('#debug-vars-pane .pane-subbar');
    if (!bar || bar.getAttribute('data-xcp-mounted')) return;
    bar.setAttribute('data-xcp-mounted', '1');
    bar.classList.add('xcp-subbar-tight');
    bar.querySelectorAll('.subtab').forEach(function (b) {
      b.addEventListener('click', function () {
        S.activeXcpPane = null;
        if (b.getAttribute('data-dpane') === 'vars') scheduleVarTreeRefresh(50);
      });
    });
    [
      { key: 'watch', label: 'Watch' },
      { key: 'bps', label: 'Breakpoints' },
      { key: 'devlogs', label: 'Device Logs' }
    ].forEach(function (t) {
      var b = el('button', 'subtab xcp-subtab', t.label);
      b.setAttribute('data-xcp-dpane', t.key);
      b.addEventListener('click', function () { selectDebugTab(t.key); });
      bar.appendChild(b);
    });
    var varsHost = $id('vars-list');
    if (varsHost && typeof MutationObserver === 'function' && !S.varsObserver) {
      S.varsObserver = new MutationObserver(function () {
        if (S.varsSuppress || S.activeXcpPane) return;
        if (activeNativeDebugTab() === 'vars') scheduleVarTreeRefresh(40);
      });
      S.varsObserver.observe(varsHost, { childList: true, subtree: false });
    }
  }

  // ======================= Split Editor, Quick Open, LSP Actions =======================

  async function openSplit(filePath, line) {
    var stage = document.querySelector('.editor-stage');
    var monHost = $id('monaco-host');
    var altView = $id('alt-view');
    var m = getMonaco();
    if (!stage || !monHost || !m) return false;
    var target = filePath || '';
    if (!target) {
      var cur = activeTabInfo();
      if (cur && cur.path) {
        var comp = await reqGet('/api/ext/ide/companion', { path: cur.path }, { silent: true });
        target = (comp && comp.companion) || cur.path;
      }
    }
    if (!target) { toast('未找到可分屏打开的文件'); return false; }
    var abs = toAbsPath(target, projectDir());
    var r = await readFileContent(abs);
    if (!r.ok) { toast('读取分屏文件失败: ' + (r.error || abs), 'error'); return false; }

    stage.classList.add('xcp-split-mode');
    monHost.classList.add('xcp-host-monaco');
    if (altView) altView.classList.add('xcp-host-alt');
    if (!S.split.pane) {
      var pane = el('div', 'xcp-split-pane');
      var hdr = el('div', 'xcp-split-hdr');
      var title = el('div', 'xcp-split-title', baseName(abs));
      var sub = el('span', 'xcp-split-sub', abs);
      title.appendChild(sub);
      var closeB = mkBtn('×', 'xcp-btn xcp-btn-sm xcp-btn-ghost', closeSplit, '关闭分屏');
      hdr.appendChild(title);
      hdr.appendChild(closeB);
      var body = el('div', 'xcp-split-body');
      body.style.flex = '1 1 auto';
      body.style.minHeight = '0';
      pane.appendChild(hdr);
      pane.appendChild(body);
      stage.appendChild(pane);
      S.split.pane = pane;
      S.split.titleEl = title;
      S.split.bodyEl = body;
      S.split.editor = m.editor.create(body, {
        value: r.content,
        language: langForPath(abs),
        theme: document.body.classList.contains('light-theme') ? 'xcode-light' : 'xcode-dark',
        automaticLayout: true,
        minimap: { enabled: false },
        fontSize: 12.5,
        readOnly: false
      });
    } else {
      clearNode(S.split.titleEl);
      S.split.titleEl.appendChild(document.createTextNode(baseName(abs)));
      S.split.titleEl.appendChild(el('span', 'xcp-split-sub', abs));
      var mod = await ensureModelExistsForUri(abs, r.content);
      if (mod && S.split.editor) S.split.editor.setModel(mod);
      else if (S.split.editor) S.split.editor.setValue(r.content);
    }
    S.split.path = abs;
    S.split.line = parseInt(line, 10) || 1;
    if (S.split.editor) {
      S.split.editor.revealLineInCenter(S.split.line);
      S.split.editor.layout();
    }
    var h = getHost();
    if (h && h.editor && typeof h.editor.layout === 'function') setTimeout(function () { h.editor.layout(); }, 30);
    return true;
  }

  function closeSplit() {
    var stage = document.querySelector('.editor-stage');
    var monHost = $id('monaco-host');
    var altView = $id('alt-view');
    if (S.split.editor) { try { S.split.editor.dispose(); } catch (e) { ignoreErr(e); } S.split.editor = null; }
    if (S.split.pane && S.split.pane.parentNode) S.split.pane.parentNode.removeChild(S.split.pane);
    S.split.pane = null;
    S.split.path = '';
    if (stage) stage.classList.remove('xcp-split-mode');
    if (monHost) monHost.classList.remove('xcp-host-monaco');
    if (altView) altView.classList.remove('xcp-host-alt');
    var h = getHost();
    if (h && h.editor && typeof h.editor.layout === 'function') setTimeout(function () { h.editor.layout(); }, 30);
  }

  async function toggleCompanionFile() {
    var cur = activeTabInfo();
    if (!cur || !cur.path) { toast('当前没有打开源码文件'); return false; }
    var r = await reqGet('/api/ext/ide/companion', { path: cur.path }, { silent: true });
    if (r && r.companion) {
      await openTargetFile(r.companion, 1, 1);
      return true;
    }
    toast('未找到对应的头文件/实现文件');
    return false;
  }

  function closeQuickOpen() {
    if (S.qo.root && S.qo.root.parentNode) S.qo.root.parentNode.removeChild(S.qo.root);
    S.qo.root = null;
    S.qo.open = false;
  }

  async function refreshQuickOpenItems(query) {
    var q = String(query || '').trim();
    var seq = ++S.qo.symSeq;
    var items = [];
    if (!S.qo.filesCache || Date.now() - S.qo.filesCacheAt > 15000) {
      var fr = await reqGet('/api/ext/ide/files', { max_files: 3000 }, { silent: true, timeoutMs: 8000 });
      S.qo.filesCache = (fr && Array.isArray(fr.files)) ? fr.files : [];
      S.qo.filesCacheAt = Date.now();
    }
    var ql = q.toLowerCase();
    (S.qo.filesCache || []).forEach(function (f) {
      var p = typeof f === 'string' ? f : (f.path || f.abs_path || '');
      var nm = baseName(p);
      if (!ql || nm.toLowerCase().indexOf(ql) >= 0 || p.toLowerCase().indexOf(ql) >= 0) {
        items.push({ kind: 'File', name: nm, path: p, line: 1, sub: p });
      }
    });
    if (q.length >= 2) {
      var sr = await reqGet('/api/ext/ide/symbols', { query: q, limit: 40 }, { silent: true, timeoutMs: 8000 });
      if (seq !== S.qo.symSeq) return;
      ((sr && sr.symbols) || []).forEach(function (s) {
        items.push({ kind: s.kind || 'Symbol', name: s.name || '', path: s.file || s.path || '', line: s.line || 1, sub: baseName(s.file || s.path || '') + ':' + (s.line || 1) });
      });
    }
    if (seq !== S.qo.symSeq) return;
    S.qo.items = items.slice(0, 60);
    S.qo.selected = 0;
    renderQuickOpenList();
  }

  function renderQuickOpenList() {
    if (!S.qo.list) return;
    clearNode(S.qo.list);
    if (!S.qo.items.length) {
      S.qo.list.appendChild(el('div', 'xcp-empty', '未找到匹配的文件或符号'));
      return;
    }
    S.qo.items.forEach(function (it, idx) {
      var row = el('div', 'xcp-qo-item' + (idx === S.qo.selected ? ' xcp-sel' : ''));
      row.appendChild(el('span', 'xcp-qo-kind', it.kind));
      var main = el('div', 'xcp-qo-main');
      main.appendChild(el('div', 'xcp-qo-name', it.name));
      main.appendChild(el('div', 'xcp-qo-path', it.sub));
      row.appendChild(main);
      row.addEventListener('click', function () {
        closeQuickOpen();
        if (it.path) openTargetFile(it.path, it.line || 1, 1);
      });
      S.qo.list.appendChild(row);
    });
  }

  async function openQuickOpen(mode, initialQuery) {
    closeQuickOpen();
    S.qo.open = true;
    S.qo.mode = mode || 'mixed';
    var bd = el('div', 'xcp-qo-backdrop');
    var box = el('div', 'xcp-qo-box');
    var wrap = el('div', 'xcp-qo-input-wrap');
    var ico = el('span');
    ico.innerHTML = SVG.search;
    var inp = el('input', 'xcp-qo-input');
    inp.placeholder = 'Open Quickly — 搜索文件名或 C/C++/ObjC 符号 (Esc 关闭)...';
    inp.value = initialQuery || '';
    wrap.appendChild(ico);
    wrap.appendChild(inp);
    var list = el('div', 'xcp-qo-list');
    var foot = el('div', 'xcp-qo-foot', '↑/↓ 选择 · Enter 打开 · Esc 关闭');
    box.appendChild(wrap);
    box.appendChild(list);
    box.appendChild(foot);
    bd.appendChild(box);
    bd.addEventListener('click', function (e) { if (e.target === bd) closeQuickOpen(); });
    document.body.appendChild(bd);
    S.qo.root = bd;
    S.qo.box = box;
    S.qo.input = inp;
    S.qo.list = list;
    inp.focus();
    inp.addEventListener('input', function () { refreshQuickOpenItems(inp.value); });
    inp.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { closeQuickOpen(); return; }
      if (e.key === 'ArrowDown') { e.preventDefault(); S.qo.selected = Math.min(S.qo.items.length - 1, S.qo.selected + 1); renderQuickOpenList(); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); S.qo.selected = Math.max(0, S.qo.selected - 1); renderQuickOpenList(); }
      else if (e.key === 'Enter' && S.qo.items[S.qo.selected]) {
        var it = S.qo.items[S.qo.selected];
        closeQuickOpen();
        if (it.path) openTargetFile(it.path, it.line || 1, 1);
      }
    });
    await refreshQuickOpenItems(inp.value);
    return true;
  }

  async function gotoDefinitionAtCursor() {
    var h = getHost();
    var ed = h && h.editor;
    if (!ed) return null;
    var model = ed.getModel();
    var pos = ed.getPosition();
    if (!model || !pos) return null;
    var p = pathForModel(model);
    await ensureModelSynced(model);
    var r = await reqPost('/api/ext/lsp/definition', { path: p, file_path: p, line: pos.lineNumber, character: pos.column }, { silent: true, timeoutMs: 15000 });
    var locs = (r && Array.isArray(r.locations)) ? r.locations : [];
    if (locs.length) {
      var first = locs[0];
      await openTargetFile(first.file || first.path, first.line || 1, first.character || first.col || 1);
    }
    return r;
  }

  async function findReferencesAtCursor() {
    var h = getHost();
    var ed = h && h.editor;
    if (!ed) return null;
    var model = ed.getModel();
    var pos = ed.getPosition();
    if (!model || !pos) return null;
    var p = pathForModel(model);
    await ensureModelSynced(model);
    var r = await reqPost('/api/ext/lsp/references', { path: p, file_path: p, line: pos.lineNumber, character: pos.column }, { silent: true, timeoutMs: 25000 });
    var locs = (r && Array.isArray(r.locations)) ? r.locations : [];
    openPanel('references', { locations: locs, symbol: (model.getWordAtPosition && model.getWordAtPosition(pos) && model.getWordAtPosition(pos).word) || '' });
    return r;
  }

  async function renameSymbolAtCursor(newName, applyDisk) {
    var h = getHost();
    var ed = h && h.editor;
    if (!ed) return null;
    var model = ed.getModel();
    var pos = ed.getPosition();
    if (!model || !pos) return null;
    var p = pathForModel(model);
    await ensureModelSynced(model);
    var r = await reqPost('/api/ext/lsp/rename', { path: p, file_path: p, line: pos.lineNumber, character: pos.column, newName: newName, new_name: newName }, { silent: true, timeoutMs: 25000 });
    if (r && r.ok !== false && applyDisk !== false) {
      await applyFileEditsToBackend(r, true);
    }
    return r;
  }

  async function showSignatureHelpAtCursor() {
    var h = getHost();
    var ed = h && h.editor;
    if (!ed) return null;
    var model = ed.getModel();
    var pos = ed.getPosition();
    if (!model || !pos) return null;
    await ensureModelSynced(model);
    if (typeof ed.focus === 'function') ed.focus();
    if (typeof ed.trigger === 'function') ed.trigger('xcp-ide', 'editor.action.triggerParameterHints', {});
    var p = pathForModel(model);
    return reqPost('/api/ext/lsp/signatureHelp', { path: p, file_path: p, line: pos.lineNumber, character: pos.column }, { silent: true, timeoutMs: 15000 });
  }

  async function getCodeActionsAtCursor() {
    var h = getHost();
    var ed = h && h.editor;
    if (!ed) return null;
    var model = ed.getModel();
    var pos = ed.getPosition();
    if (!model || !pos) return null;
    var p = pathForModel(model);
    await ensureModelSynced(model);
    return reqPost('/api/ext/lsp/codeAction', { path: p, file_path: p, line: pos.lineNumber, character: pos.column }, { silent: true, timeoutMs: 20000 });
  }

  // ======================= Glass Drawer Shell =======================

  function closePanel() {
    if (S.git.diffEditor) { try { S.git.diffEditor.dispose(); } catch (e) { ignoreErr(e); } S.git.diffEditor = null; }
    (S.git.models || []).forEach(function (m) { try { m.dispose(); } catch (e) { ignoreErr(e); } });
    S.git.models = [];
    var bd = $id('xcp-drawer-backdrop');
    if (bd && bd.parentNode) bd.parentNode.removeChild(bd);
    S.activePanel = null;
  }

  function createDrawer(title, subtitle) {
    closePanel();
    var bd = el('div', 'xcp-drawer-backdrop');
    bd.id = 'xcp-drawer-backdrop';
    var dr = el('div', 'xcp-drawer');
    var hdr = el('div', 'xcp-drawer-hdr');
    var tw = el('div', 'xcp-drawer-title-wrap');
    tw.appendChild(el('div', 'xcp-drawer-title', title));
    if (subtitle) tw.appendChild(el('div', 'xcp-drawer-sub', subtitle));
    var cb = el('button', 'xcp-drawer-close', '×');
    cb.title = '关闭面板 (Esc)';
    cb.addEventListener('click', closePanel);
    hdr.appendChild(tw);
    hdr.appendChild(cb);
    var body = el('div', 'xcp-drawer-body');
    dr.appendChild(hdr);
    dr.appendChild(body);
    bd.appendChild(dr);
    bd.addEventListener('click', function (e) { if (e.target === bd) closePanel(); });
    document.body.appendChild(bd);
    return { backdrop: bd, drawer: dr, body: body };
  }

  function renderReferencesPanel(body, opts) {
    var locs = (opts && opts.locations) || [];
    var sym = (opts && opts.symbol) || '';
    var sum = el('div', 'xcp-analyze-sum');
    sum.appendChild(el('span', '', '符号: '));
    sum.appendChild(badge(sym || 'Selected Symbol', 'blue'));
    sum.appendChild(badge(locs.length + ' 处引用', 'green'));
    body.appendChild(sum);
    if (!locs.length) {
      body.appendChild(el('div', 'xcp-empty', '未找到引用位置。请确保 clangd 已就绪并将光标放在符号上。'));
      return;
    }
    var card = mkCard('引用列表 (Find References)', null);
    locs.forEach(function (loc) {
      var fp = loc.file || loc.path || '';
      var ln = Number(loc.line || 1);
      var col = Number(loc.character || loc.col || 1);
      var row = el('div', 'xcp-ref-row');
      row.appendChild(badge(baseName(fp) + ':' + ln, 'blue'));
      var right = el('div', 'xcp-grow');
      right.appendChild(el('div', 'xcp-ref-code', loc.preview || loc.text || (fp + ':' + ln + ':' + col)));
      row.appendChild(right);
      row.addEventListener('click', function () { closePanel(); openTargetFile(fp, ln, col); });
      card.body.appendChild(row);
    });
    body.appendChild(card.card);
  }

  async function renderDiagnosticsPanel(body) {
    await fetchLspDiagnosticsForOpenModels();
    var list = S.lspDiags || [];
    var isErr = function (d) { return d.severityNum === 1 || d.severity === 'error' || d.severity_name === 'error'; };
    var isWarn = function (d) { return d.severityNum === 2 || d.severity === 'warning' || d.severity_name === 'warning'; };
    var errs = list.filter(isErr).length;
    var warns = list.filter(isWarn).length;
    var sum = el('div', 'xcp-analyze-sum');
    sum.appendChild(badge('Errors: ' + errs, errs ? 'red' : 'green'));
    sum.appendChild(badge('Warnings: ' + warns, warns ? 'orange' : 'blue'));
    sum.appendChild(mkBtn('刷新诊断', 'xcp-btn xcp-btn-sm', async function () {
      await fetchLspDiagnosticsForOpenModels();
      openPanel('diagnostics');
    }));
    body.appendChild(sum);
    if (!list.length) {
      body.appendChild(el('div', 'xcp-empty', '当前无实时 LSP 诊断问题。'));
      return;
    }
    var card = mkCard('实时语法诊断 (clangd)', null);
    list.forEach(function (d) {
      var errFlag = isErr(d);
      var ln = d.startLineNumber || d.line || d.start_line || 1;
      var col = d.startColumn || d.col || d.start_col || 1;
      var row = el('div', 'xcp-diag-row');
      row.appendChild(badge(errFlag ? 'ERROR' : 'WARN', errFlag ? 'red' : 'orange'));
      var info = el('div', 'xcp-grow');
      info.appendChild(el('div', 'xcp-mono', baseName(d.file) + ':' + ln + ':' + col));
      info.appendChild(el('div', '', d.message));
      row.appendChild(info);
      row.addEventListener('click', function () { closePanel(); openTargetFile(d.file, ln, col); });
      card.body.appendChild(row);
    });
    body.appendChild(card.card);
  }

  async function renderRenamePreviewPanel(body, opts) {
    var oldName = (opts && opts.oldName) || 'atomic_sum';
    var newName = (opts && opts.newName) || (oldName + '_renamed');
    var filePath = (opts && opts.path) || '';
    var line = Number((opts && opts.line) || 1);
    var col = Number((opts && opts.character) || 1);
    var fileEdits = (opts && opts.file_edits) || null;
    if (!fileEdits && filePath) {
      var r = await reqPost('/api/ext/lsp/rename', {
        path: filePath, file_path: filePath, line: line, character: col, newName: newName, new_name: newName
      }, { silent: true, timeoutMs: 25000 });
      fileEdits = (r && (r.file_edits || r.changes)) || {};
    }
    var byFile = groupEditsByFile(Array.isArray(fileEdits) ? { file_edits: fileEdits } : { file_edits: fileEdits });
    var keys = Object.keys(byFile);
    var totalEdits = keys.reduce(function (acc, k) { return acc + (byFile[k].edits || []).length; }, 0);

    var bar = el('div', 'xcp-toolbar');
    bar.appendChild(badge('原符号: ' + oldName, 'blue'));
    var nameInp = mkInput(newName, '输入新符号名称', 'xcp-input xcp-grow');
    var applyBtn = mkBtn('应用到全部 ' + keys.length + ' 个文件', 'xcp-btn xcp-btn-sm xcp-btn-primary', async function () {
      var nn = nameInp.value.trim();
      if (!nn || !filePath) return;
      var rr = await reqPost('/api/ext/lsp/rename', {
        path: filePath, file_path: filePath, line: line, character: col, newName: nn, new_name: nn
      }, { silent: true, timeoutMs: 25000 });
      var grouped = groupEditsByFile(rr || {});
      var list = Object.keys(grouped).map(function (k) { return grouped[k]; });
      await applyFileEditsToBackend(list, true);
      toast('已完成跨文件重命名: ' + oldName + ' → ' + nn);
      closePanel();
    });
    bar.appendChild(nameInp);
    bar.appendChild(applyBtn);
    body.appendChild(bar);

    var sum = el('div', 'xcp-analyze-sum');
    sum.appendChild(badge('受影响文件: ' + keys.length, 'green'));
    sum.appendChild(badge('精准替换处: ' + totalEdits, 'blue'));
    sum.appendChild(badge(oldName + ' → ' + newName, 'orange'));
    body.appendChild(sum);

    var card = mkCard('跨文件 Rename 编辑预览 (clangd WorkspaceEdit)', null);
    keys.forEach(function (k) {
      var grp = byFile[k];
      (grp.edits || []).forEach(function (ed) {
        var r0 = ed.range || {};
        var ln0 = r0.startLineNumber || 1;
        var col0 = r0.startColumn || 1;
        var row = el('div', 'xcp-ref-row');
        row.appendChild(badge(baseName(grp.file) + ':' + ln0 + ':' + col0, 'blue'));
        var right = el('div', 'xcp-grow');
        right.appendChild(el('div', 'xcp-mono', grp.file));
        right.appendChild(el('div', 'xcp-muted', '替换 "' + oldName + '" → "' + (ed.text || newName) + '"'));
        row.appendChild(right);
        row.addEventListener('click', function () { closePanel(); openTargetFile(grp.file, ln0, col0); });
        card.body.appendChild(row);
      });
    });
    body.appendChild(card.card);
  }

  // ======================= Stage 3 & Stage 4 Panels =======================

  async function renderBuildSettingsPanel(body, opts) {
    var filterInit = (opts && opts.filter) || '';
    var loading = el('div', 'xcp-empty', '正在读取 .xcodeproj Build Settings...');
    body.appendChild(loading);
    var ov = await reqGet('/api/ext/project/overview', null, { silent: true, timeoutMs: 15000 });
    clearNode(body);
    if (!ov || ov.ok === false) {
      body.appendChild(el('div', 'xcp-err-box', '读取工程配置失败: ' + ((ov && ov.error) || '请先打开 .xcodeproj')));
      return;
    }
    var targets = Array.isArray(ov.targets) ? ov.targets : [];
    var appTarget = targets.find(function (t) { return t && t.kind === 'application'; }) || targets[0];
    var curTarget = (opts && opts.target) || (appTarget && (appTarget.name || appTarget)) || '';
    var curCfg = (opts && opts.configuration) || inferConfiguration() || 'Debug';
    var curGrp = 'all';
    var filterStr = filterInit;

    var bar = el('div', 'xcp-toolbar');
    var tSel = mkSelect(targets.map(function (t) { var n = typeof t === 'string' ? t : t.name; return { value: n, label: 'Target: ' + n }; }), curTarget, function (v) { curTarget = v; drawTable(); });
    var cSel = mkSelect(['Debug', 'Release'].map(function (c) { return { value: c, label: c }; }), curCfg, function (v) { curCfg = v; drawTable(); });
    var fltInp = mkInput(filterStr, '搜索 Build Setting 键或值，如 IPHONEOS / INFOPLIST', 'xcp-input xcp-grow');
    var addBtn = mkBtn('+ 新增设置', 'xcp-btn xcp-btn-sm xcp-btn-primary', function () {
      var host = getHost();
      if (host && host.openInputDialog) {
        host.openInputDialog({
          title: '新增 Build Setting',
          fields: [
            { key: 'key', label: 'Build Setting 键名', placeholder: '如 GCC_PREPROCESSOR_DEFINITIONS' },
            { key: 'value', label: '值', placeholder: '输入设置值' }
          ],
          onSubmit: async function (vals) {
            var k = (vals.key || '').trim();
            var v = vals.value || '';
            if (!k) { toast('请输入 Build Setting 键名'); return; }
            var r = await reqPost('/api/ext/project/build-setting', { target: curTarget, configuration: curCfg, key: k, value: v });
            if (r && r.ok !== false) { toast('已写入 ' + k); openPanel('buildSettings', { target: curTarget, configuration: curCfg, filter: filterStr }); }
          }
        });
        return;
      }
      var k = prompt('Build Setting 键名（如 GCC_PREPROCESSOR_DEFINITIONS）:');
      if (!k) return;
      var v = prompt('值:', '');
      if (v === null) return;
      reqPost('/api/ext/project/build-setting', { target: curTarget, configuration: curCfg, key: k.trim(), value: v }).then(function (r) {
        if (r && r.ok !== false) { toast('已写入 ' + k); openPanel('buildSettings', { target: curTarget, configuration: curCfg, filter: filterStr }); }
      });
    });
    bar.appendChild(tSel);
    bar.appendChild(cSel);
    bar.appendChild(fltInp);
    bar.appendChild(addBtn);
    body.appendChild(bar);

    var chips = el('div', 'xcp-row');
    chips.style.flexWrap = 'wrap';
    BS_GROUPS.forEach(function (g) {
      var c = el('button', 'xcp-chip' + (g.id === curGrp ? ' xcp-chip-on' : ''), g.label);
      c.addEventListener('click', function () {
        curGrp = g.id;
        chips.querySelectorAll('.xcp-chip').forEach(function (x) { x.classList.remove('xcp-chip-on'); });
        c.classList.add('xcp-chip-on');
        drawTable();
      });
      chips.appendChild(c);
    });
    body.appendChild(chips);

    var wrap = el('div', 'xcp-table-wrap');
    body.appendChild(wrap);

    function getMap() {
      var projByCfg = ov.project_settings || {};
      var projMap = projByCfg[curCfg] || projByCfg.Debug || projByCfg.Release || {};
      var tObj = targets.find(function (t) { return (typeof t === 'string' ? t : t.name) === curTarget; }) || targets[0] || {};
      var bsByCfg = tObj.build_settings || (ov.build_settings && ov.build_settings[curTarget]) || {};
      var cfgMap = bsByCfg[curCfg] || bsByCfg.Debug || bsByCfg.Release || {};
      return Object.assign({}, (projMap && typeof projMap === 'object' ? projMap : {}), (cfgMap && typeof cfgMap === 'object' ? cfgMap : {}));
    }

    function drawTable() {
      clearNode(wrap);
      var map = getMap();
      var grp = BS_GROUPS.find(function (g) { return g.id === curGrp; });
      var q = (fltInp.value || '').trim().toLowerCase();
      var keys = Object.keys(map).sort().filter(function (k) {
        if (grp && grp.re && !grp.re.test(k)) return false;
        if (!q) return true;
        var vs = Array.isArray(map[k]) ? map[k].join(' ') : String(map[k] == null ? '' : map[k]);
        return k.toLowerCase().indexOf(q) >= 0 || vs.toLowerCase().indexOf(q) >= 0;
      });
      if (!keys.length) {
        wrap.appendChild(el('div', 'xcp-empty', '未匹配到 Build Settings（可清空筛选或切换 Configuration）。'));
        return;
      }
      var tbl = el('table', 'xcp-table');
      tbl.innerHTML = '<thead><tr><th style="width:36%">Setting Key</th><th>Value (' + esc(curCfg) + ')</th><th style="width:92px">操作</th></tr></thead>';
      var tb = el('tbody');
      keys.forEach(function (k) {
        var rawV = map[k];
        var strV = Array.isArray(rawV) ? rawV.join(' ') : String(rawV == null ? '' : rawV);
        var tr = el('tr');
        tr.appendChild(el('td', 'xcp-bs-key', k));
        var tdV = el('td');
        var inp = mkInput(strV, '', 'xcp-input xcp-bs-val');
        inp.addEventListener('input', function () { tr.classList.add('xcp-bs-mod'); });
        tdV.appendChild(inp);
        tr.appendChild(tdV);
        var tdA = el('td');
        var actRow = el('div', 'xcp-row');
        actRow.appendChild(mkBtn('保存', 'xcp-btn xcp-btn-sm xcp-btn-primary', async function () {
          var r = await reqPost('/api/ext/project/build-setting', { target: curTarget, configuration: curCfg, key: k, value: inp.value });
          if (r && r.ok !== false) { map[k] = inp.value; tr.classList.remove('xcp-bs-mod'); toast('已保存 ' + k); }
        }));
        tdA.appendChild(actRow);
        tr.appendChild(tdA);
        tb.appendChild(tr);
      });
      tbl.appendChild(tb);
      wrap.appendChild(tbl);
    }

    fltInp.addEventListener('input', function () { filterStr = fltInp.value; drawTable(); });
    drawTable();
  }

  async function renderBuildPhasesPanel(body, opts) {
    body.appendChild(el('div', 'xcp-empty', '正在读取 Build Phases...'));
    var ov = await reqGet('/api/ext/project/overview', null, { silent: true, timeoutMs: 15000 });
    clearNode(body);
    if (!ov || ov.ok === false) {
      body.appendChild(el('div', 'xcp-err-box', '读取工程 Build Phases 失败: ' + ((ov && ov.error) || '请先打开工程')));
      return;
    }
    var targets = Array.isArray(ov.targets) ? ov.targets : [];
    var appTarget = targets.find(function (t) { return t && t.kind === 'application'; }) || targets[0];
    var curTarget = (opts && opts.target) || (appTarget && appTarget.name) || '';

    var bar = el('div', 'xcp-toolbar');
    var tSel = mkSelect(targets.map(function (t) { return { value: t.name, label: 'Target: ' + t.name + ' (' + (t.product_type || '') + ')' }; }), curTarget, function (v) { curTarget = v; draw(); });
    var newFileInp = mkInput('', '新建文件名，如 App/XCrossHelper.m', 'xcp-input xcp-grow');
    var addFileBtn = mkBtn('+ 新建源码并加入编译', 'xcp-btn xcp-btn-sm xcp-btn-primary', async function () {
      var rel = newFileInp.value.trim();
      if (!rel) { toast('请输入相对路径，如 App/XCrossHelper.m', 'error'); return; }
      var stub = '// Generated by XCodeCross IDE\n#import <Foundation/Foundation.h>\nint xcross_helper_ping(void) { return 42; }\n';
      var r = await reqPost('/api/ext/project/add-file', { target: curTarget, path: rel, phase: 'sources', create_if_missing: true, content: stub });
      if (r && r.ok !== false) {
        toast('已写入磁盘并加入 Compile Sources: ' + rel);
        var h = getHost();
        if (h && typeof h.reloadCurrentProject === 'function') await h.reloadCurrentProject();
        openPanel('buildPhases', { target: curTarget });
      }
    });
    var addShellBtn = mkBtn('+ Run Script Phase', 'xcp-btn xcp-btn-sm', async function () {
      var r = await reqPost('/api/ext/project/add-shell-phase', { target: curTarget, name: 'XCodeCross Run Script', script: 'echo "XCodeCross Build Phase OK"' });
      if (r && r.ok !== false) { toast('已添加 Run Script Phase'); openPanel('buildPhases', { target: curTarget }); }
    });
    bar.appendChild(tSel);
    bar.appendChild(newFileInp);
    bar.appendChild(addFileBtn);
    bar.appendChild(addShellBtn);
    body.appendChild(bar);

    var host = el('div', 'xcp-col');
    body.appendChild(host);

    function draw() {
      clearNode(host);
      var tObj = targets.find(function (t) { return t.name === curTarget; }) || targets[0];
      if (!tObj) { host.appendChild(el('div', 'xcp-empty', '未找到 Target')); return; }
      var phases = Array.isArray(tObj.phases) ? tObj.phases : (Array.isArray(tObj.build_phases) ? tObj.build_phases : []);
      if (!phases.length) { host.appendChild(el('div', 'xcp-empty', '当前 Target 无 Build Phases 数据')); return; }
      phases.forEach(function (ph) {
        var card = el('div', 'xcp-phase-card');
        var files = Array.isArray(ph.files) ? ph.files : [];
        var hdr = el('div', 'xcp-phase-hdr');
        hdr.appendChild(el('span', '', (ph.name || ph.isa || 'Build Phase') + ' (' + files.length + ')'));
        hdr.appendChild(badge(ph.isa || ph.type || 'Phase', 'blue'));
        card.appendChild(hdr);
        if (ph.shell_script) {
          var pre = el('pre', 'xcp-pre', ph.shell_script);
          pre.style.margin = '8px';
          card.appendChild(pre);
        } else {
          var list = el('div', 'xcp-phase-list');
          if (!files.length) {
            list.appendChild(el('div', 'xcp-empty', '(空)'));
          } else {
            files.forEach(function (f) {
              var fp = typeof f === 'string' ? f : (f.path || f.file || f.name || '');
              var nm = typeof f === 'string' ? baseName(f) : (f.name || baseName(fp));
              var row = el('div', 'xcp-file-row');
              var fnEl = el('span', 'xcp-file-name', nm + (fp && fp !== nm ? ('  —  ' + fp) : ''));
              fnEl.addEventListener('click', function () {
                if (fp) { closePanel(); openTargetFile(toAbsPath(fp, projectDir()), 1, 1); }
              });
              row.appendChild(fnEl);
              row.appendChild(mkBtn('移除', 'xcp-btn xcp-btn-sm xcp-btn-ghost', async function () {
                var r = await reqPost('/api/ext/project/remove-file', { target: curTarget, path: fp || nm, delete_from_disk: false });
                if (r && r.ok !== false) { toast('已从工程移除: ' + nm); openPanel('buildPhases', { target: curTarget }); }
              }));
              list.appendChild(row);
            });
          }
          card.appendChild(list);
        }
        host.appendChild(card);
      });
    }
    draw();
  }

  async function renderInfoPlistPanel(body, opts) {
    var mode = (opts && opts.mode) || 'info';
    body.appendChild(el('div', 'xcp-empty', '正在加载 Info.plist / Entitlements...'));
    var res = await reqGet('/api/ext/project/plist', { mode: mode }, { silent: true, timeoutMs: 12000 });
    clearNode(body);

    var bar = el('div', 'xcp-toolbar');
    bar.appendChild(mkBtn('Info.plist', 'xcp-btn xcp-btn-sm ' + (mode === 'info' ? 'xcp-btn-primary' : ''), function () { openPanel('infoPlist', { mode: 'info' }); }));
    bar.appendChild(mkBtn('Entitlements', 'xcp-btn xcp-btn-sm ' + (mode === 'entitlements' ? 'xcp-btn-primary' : ''), function () { openPanel('infoPlist', { mode: 'entitlements' }); }));
    if (res && res.path) bar.appendChild(badge(res.path, 'blue'));
    body.appendChild(bar);

    if (!res || res.ok === false) {
      body.appendChild(el('div', 'xcp-err-box', '读取 Plist 失败: ' + ((res && res.error) || '未找到文件')));
      return;
    }
    var data = (res.data && typeof res.data === 'object') ? res.data : {};
    var plistPath = res.path || '';

    if (mode === 'info') {
      var permCard = mkCard('iOS 权限模板一键写入（Privacy Usage Descriptions）', null);
      var grid = el('div', 'xcp-perm-grid');
      PERMISSION_TEMPLATES.forEach(function (pt) {
        var written = Object.prototype.hasOwnProperty.call(data, pt.key);
        var btn = el('button', 'xcp-perm-card' + (written ? ' xcp-written' : ''));
        btn.appendChild(el('span', 'xcp-perm-name', (written ? '✓ ' : '+ ') + pt.label));
        btn.appendChild(el('span', 'xcp-perm-key', pt.key));
        btn.addEventListener('click', async function () {
          var val = pt.isBackgroundAudio ? ['audio'] : pt.def;
          var r = await reqPost('/api/ext/project/plist', { path: plistPath, mode: mode, key: pt.key, value: val });
          if (r && r.ok !== false) { toast('已写入 ' + pt.key); openPanel('infoPlist', { mode: mode }); }
        });
        grid.appendChild(btn);
      });
      permCard.body.appendChild(grid);
      body.appendChild(permCard.card);
    }

    var kvCard = mkCard('键值列表 (' + Object.keys(data).length + ' 项)', null);
    var addRow = el('div', 'xcp-row');
    addRow.style.marginBottom = '10px';
    var kInp = mkInput('', 'Key（如 NSCameraUsageDescription）', 'xcp-input');
    kInp.style.width = '260px';
    var vInp = mkInput('', 'Value（字符串 / JSON 数组 / true / false）', 'xcp-input xcp-grow');
    var saveNewBtn = mkBtn('写入键值', 'xcp-btn xcp-btn-sm xcp-btn-primary', async function () {
      var k = kInp.value.trim();
      if (!k) return;
      var val = vInp.value;
      if (val === 'true') val = true;
      else if (val === 'false') val = false;
      else if (val.startsWith('[') || val.startsWith('{')) { try { val = JSON.parse(val); } catch (e) { ignoreErr(e); } }
      var r = await reqPost('/api/ext/project/plist', { path: plistPath, mode: mode, key: k, value: val });
      if (r && r.ok !== false) { toast('已写入 ' + k); openPanel('infoPlist', { mode: mode }); }
    });
    addRow.appendChild(kInp);
    addRow.appendChild(vInp);
    addRow.appendChild(saveNewBtn);
    kvCard.body.appendChild(addRow);

    var tbl = el('table', 'xcp-table');
    tbl.innerHTML = '<thead><tr><th style="width:32%">Key</th><th style="width:18%">说明</th><th>Value</th><th style="width:110px">操作</th></tr></thead>';
    var tb = el('tbody');
    Object.keys(data).sort().forEach(function (k) {
      var raw = data[k];
      var strV = typeof raw === 'object' ? JSON.stringify(raw) : String(raw);
      var tr = el('tr');
      tr.appendChild(el('td', 'xcp-bs-key', k));
      tr.appendChild(el('td', 'xcp-muted', PLIST_KEY_LABELS[k] || ''));
      var tdV = el('td');
      var inp = mkInput(strV, '', 'xcp-input xcp-bs-val');
      tdV.appendChild(inp);
      tr.appendChild(tdV);
      var tdA = el('td');
      var ar = el('div', 'xcp-row');
      ar.appendChild(mkBtn('保存', 'xcp-btn xcp-btn-sm xcp-btn-primary', async function () {
        var val = inp.value;
        if (val === 'true') val = true;
        else if (val === 'false') val = false;
        else if (val.startsWith('[') || val.startsWith('{')) { try { val = JSON.parse(val); } catch (e) { ignoreErr(e); } }
        var r = await reqPost('/api/ext/project/plist', { path: plistPath, mode: mode, key: k, value: val });
        if (r && r.ok !== false) toast('已更新 ' + k);
      }));
      ar.appendChild(mkBtn('删', 'xcp-btn xcp-btn-sm xcp-btn-ghost', async function () {
        var r = await reqPost('/api/ext/project/plist', { path: plistPath, mode: mode, key: k, delete: true });
        if (r && r.ok !== false) { toast('已删除 ' + k); openPanel('infoPlist', { mode: mode }); }
      }));
      tdA.appendChild(ar);
      tr.appendChild(tdA);
      tb.appendChild(tr);
    });
    tbl.appendChild(tb);
    kvCard.body.appendChild(tbl);
    body.appendChild(kvCard.card);
  }

  async function renderSigningPanel(body, opts) {
    body.appendChild(el('div', 'xcp-empty', '正在扫描本地证书、描述文件与免费 Apple ID (plumesign) 状态...'));
    var bothRes = await Promise.all([
      reqGet('/api/ext/sign/list', null, { silent: true, timeoutMs: 15000 }),
      reqGet('/api/ext/sign/apple/status', { version: '1' }, { silent: true, timeoutMs: 10000 })
    ]);
    var listRes = bothRes[0] || {};
    var appleRes = bothRes[1] || {};
    clearNode(body);

    // Free Apple ID one-click signing card (plumesign)
    var appleCard = mkCard('免费 Apple ID 一键自动签名 (plumesign · 0元 · 7天自动续签)', null);
    var appleStatusRow = el('div', 'xcp-row');
    appleStatusRow.style.marginBottom = '8px';
    var appleBadge = badge(
      appleRes.logged_in
        ? ('已登录 · ' + appleRes.selected_email + (appleRes.team_id ? (' · Team ' + appleRes.team_id) : ''))
        : (appleRes.installed ? '未登录 · 首次登录缓存本地会话' : '未安装 plumesign.exe'),
      appleRes.logged_in ? 'green' : (appleRes.installed ? 'blue' : 'red')
    );
    appleStatusRow.appendChild(appleBadge);
    if (appleRes.version) appleStatusRow.appendChild(el('span', 'xcp-muted', appleRes.version));
    var appleMsg = el('div', 'xcp-muted', '');
    appleCard.body.appendChild(appleStatusRow);

    var loginSid = '';
    if (appleRes.logged_in) {
      var loggedRow = el('div', 'xcp-row');
      loggedRow.appendChild(el('span', 'xcp-muted xcp-grow', '选定 USB iPad 后点击 Run 即自动注册 UDID、签发 7 天个人开发签名并安装启动。'));
      loggedRow.appendChild(mkBtn('注销 Apple ID', 'xcp-btn xcp-btn-sm', async function () {
        var r = await reqPost('/api/ext/sign/apple/logout', {});
        if (r && r.ok) { toast('已注销免费 Apple ID'); openPanel('signing'); }
      }));
      appleCard.body.appendChild(loggedRow);
    } else if (appleRes.installed) {
      var loginRow = el('div', 'xcp-row');
      var emInp = mkInput('', '免费 Apple ID 邮箱', 'xcp-input');
      emInp.type = 'email';
      emInp.style.width = '230px';
      var pwInp = mkInput('', 'Apple ID 密码（仅用于一次认证，不保存）', 'xcp-input');
      pwInp.type = 'password';
      pwInp.style.width = '220px';
      var tfaRow = el('div', 'xcp-row');
      tfaRow.style.marginTop = '6px';
      tfaRow.style.display = 'none';
      var codeInp = mkInput('', '输入 6 位 Apple 2FA 验证码', 'xcp-input');
      codeInp.style.width = '210px';
      var smsBtn = mkBtn('改发短信 (SMS)', 'xcp-btn xcp-btn-sm', async function () {
        if (!loginSid) return;
        appleMsg.textContent = '正在请求短信验证码…';
        var r = await reqPost('/api/ext/sign/apple/login/code', { session_id: loginSid, code: 'sms' }, { timeoutMs: 35000 });
        if (r && r.state === 'awaiting_2fa') { appleMsg.textContent = r.prompt || '请输入短信收到的 6 位验证码'; codeInp.focus(); }
        else appleMsg.textContent = (r && r.error) || '短信请求失败';
      });
      smsBtn.style.display = 'none';
      var submitCodeBtn = mkBtn('提交验证码', 'xcp-btn xcp-btn-sm xcp-btn-primary', async function () {
        if (!loginSid || !codeInp.value.trim()) { toast('请输入 6 位验证码', 'error'); return; }
        appleMsg.textContent = '正在校验 2FA 验证码…';
        var r = await reqPost('/api/ext/sign/apple/login/code', { session_id: loginSid, code: codeInp.value.trim() }, { timeoutMs: 35000 });
        if (r && r.state === 'succeeded') {
          toast('免费 Apple ID 登录成功');
          openPanel('signing');
        } else if (r && r.state === 'awaiting_2fa') {
          appleMsg.textContent = r.prompt || '请继续输入验证码';
          codeInp.value = '';
          codeInp.focus();
        } else {
          appleMsg.textContent = (r && r.error) || '验证码校验失败';
          toast(appleMsg.textContent, 'error');
        }
      });
      tfaRow.appendChild(codeInp);
      tfaRow.appendChild(submitCodeBtn);
      tfaRow.appendChild(smsBtn);

      var loginBtn = mkBtn('登录免费 Apple ID', 'xcp-btn xcp-btn-sm xcp-btn-primary', async function () {
        if (!emInp.value.trim() || !pwInp.value) { toast('请填写邮箱与密码', 'error'); return; }
        appleMsg.textContent = '正在连接 Apple 认证服务（Anisette）…';
        var r = await reqPost('/api/ext/sign/apple/login/start', { email: emInp.value.trim(), password: pwInp.value }, { timeoutMs: 35000 });
        pwInp.value = '';
        if (r && r.state === 'succeeded') {
          toast('免费 Apple ID 登录成功');
          openPanel('signing');
        } else if (r && r.state === 'awaiting_2fa') {
          loginSid = r.session_id || '';
          tfaRow.style.display = 'flex';
          smsBtn.style.display = r.can_sms ? '' : 'none';
          appleMsg.textContent = r.prompt || '请输入受信任设备收到的 6 位验证码';
          codeInp.focus();
        } else {
          appleMsg.textContent = (r && r.error) || '登录失败';
          toast(appleMsg.textContent, 'error');
        }
      });
      loginRow.appendChild(emInp);
      loginRow.appendChild(pwInp);
      loginRow.appendChild(loginBtn);
      appleCard.body.appendChild(loginRow);
      appleCard.body.appendChild(tfaRow);
    }
    appleCard.body.appendChild(appleMsg);
    body.appendChild(appleCard.card);

    var cols = el('div', 'xcp-sign-cols');
    var leftCol = el('div', 'xcp-col');
    var rightCol = el('div', 'xcp-col');
    cols.appendChild(leftCol);
    cols.appendChild(rightCol);
    body.appendChild(cols);

    var certOut = el('pre', 'xcp-pre', '点击左侧或输入 .p12 / .cer 路径解析证书详情...');
    var provOut = el('pre', 'xcp-pre', '点击左侧或输入 .mobileprovision 路径解析描述文件...');
    var signOut = el('pre', 'xcp-pre', '执行 Ad-hoc / p12 签名或校验后在此展示结果...');

    var certCard = mkCard('离线证书解析 (.p12 / .cer / .pem)', null);
    var cRow = el('div', 'xcp-row');
    var cPath = mkInput((opts && opts.cert_path) || '', '证书文件路径 (.p12 / .cer)', 'xcp-input xcp-grow');
    var cPwd = mkInput((opts && opts.cert_password) || '', '密码（可空）', 'xcp-input');
    cPwd.style.width = '110px';
    var cBtn = mkBtn('解析证书', 'xcp-btn xcp-btn-sm xcp-btn-primary', async function () {
      if (!cPath.value.trim()) return;
      var r = await reqPost('/api/ext/sign/cert', { path: cPath.value.trim(), password: cPwd.value });
      certOut.textContent = JSON.stringify(r, null, 2);
    });
    cRow.appendChild(cPath); cRow.appendChild(cPwd); cRow.appendChild(cBtn);
    certCard.body.appendChild(cRow);
    var certs = (listRes && Array.isArray(listRes.certificates)) ? listRes.certificates : [];
    certs.slice(0, 6).forEach(function (item) {
      var p = typeof item === 'string' ? item : (item.path || '');
      var cc = el('div', 'xcp-cert-card');
      cc.appendChild(el('div', 'xcp-mono', baseName(p)));
      cc.appendChild(el('div', 'xcp-muted', p));
      cc.addEventListener('click', function () { cPath.value = p; cBtn.click(); });
      certCard.body.appendChild(cc);
    });
    certCard.body.appendChild(certOut);
    leftCol.appendChild(certCard.card);

    var provCard = mkCard('描述文件解析 (.mobileprovision)', null);
    var pRow = el('div', 'xcp-row');
    var pPath = mkInput((opts && opts.provision_path) || '', '.mobileprovision 路径', 'xcp-input xcp-grow');
    var pBtn = mkBtn('解析 Profile', 'xcp-btn xcp-btn-sm xcp-btn-primary', async function () {
      if (!pPath.value.trim()) return;
      var r = await reqPost('/api/ext/sign/provision', { path: pPath.value.trim() });
      provOut.textContent = JSON.stringify(r, null, 2);
    });
    pRow.appendChild(pPath); pRow.appendChild(pBtn);
    provCard.body.appendChild(pRow);
    var provs = (listRes && Array.isArray(listRes.profiles)) ? listRes.profiles : [];
    provs.slice(0, 6).forEach(function (item) {
      var p = typeof item === 'string' ? item : (item.path || '');
      var pc = el('div', 'xcp-cert-card');
      pc.appendChild(el('div', 'xcp-mono', baseName(p)));
      pc.appendChild(el('div', 'xcp-muted', p));
      pc.addEventListener('click', function () { pPath.value = p; pBtn.click(); });
      provCard.body.appendChild(pc);
    });
    provCard.body.appendChild(provOut);
    leftCol.appendChild(provCard.card);

    var signCard = mkCard('Bundle / IPA 离线签名与验签 (rcodesign)', null);
    var tInp = mkInput((opts && opts.target_path) || '', '.app / .ipa / Mach-O 目标路径', 'xcp-input');
    var bRow = el('div', 'xcp-row');
    bRow.style.marginTop = '8px';
    bRow.appendChild(mkBtn('Ad-hoc 签名', 'xcp-btn xcp-btn-sm xcp-btn-primary', async function () {
      if (!tInp.value.trim()) return;
      var r = await reqPost('/api/ext/sign/bundle', { target: tInp.value.trim(), adhoc: true, bundle_id: guessBundleId() });
      signOut.textContent = JSON.stringify(r, null, 2);
      if (r && r.ok !== false) toast('Ad-hoc 签名完成');
    }));
    bRow.appendChild(mkBtn('使用 p12 签名', 'xcp-btn xcp-btn-sm', async function () {
      if (!tInp.value.trim() || !cPath.value.trim()) { toast('请填目标路径与 p12 路径', 'error'); return; }
      var r = await reqPost('/api/ext/sign/bundle', { target: tInp.value.trim(), adhoc: false, p12_path: cPath.value.trim(), p12_password: cPwd.value, mobileprovision: pPath.value.trim() });
      signOut.textContent = JSON.stringify(r, null, 2);
    }));
    bRow.appendChild(mkBtn('检查签名 (Inspect)', 'xcp-btn xcp-btn-sm', async function () {
      if (!tInp.value.trim()) return;
      var r = await reqPost('/api/ext/sign/inspect', { target: tInp.value.trim() });
      signOut.textContent = JSON.stringify(r, null, 2);
    }));
    signCard.body.appendChild(tInp);
    signCard.body.appendChild(bRow);
    signCard.body.appendChild(signOut);
    rightCol.appendChild(signCard.card);

    if (opts && opts.cert_path) cBtn.click();
    if (opts && opts.provision_path) pBtn.click();
    if (opts && opts.auto_adhoc && opts.target_path) {
      var rAuto = await reqPost('/api/ext/sign/bundle', { target: opts.target_path, adhoc: true, bundle_id: guessBundleId() });
      signOut.textContent = JSON.stringify(rAuto, null, 2);
    }
  }

  async function renderDevicesPanel(body, opts) {
    body.appendChild(el('div', 'xcp-empty', '正在扫描 Windows USB 直连 iOS 真机...'));
    var usbRes = await reqGet('/api/ext/usb/list', null, { silent: true, timeoutMs: 15000 }) || {};
    clearNode(body);

    var layout = el('div', 'xcp-dev-layout');
    var leftCol = el('div', 'xcp-col');
    var previewCol = el('div', 'xcp-dev-preview');
    layout.appendChild(leftCol);
    layout.appendChild(previewCol);
    body.appendChild(layout);

    var previewCard = mkCard('USB 真机截屏预览', null);
    var prevBox = el('div', 'xcp-sim-preview-empty', '点击左侧任意 USB 真机的「截屏」获取设备画面');
    previewCard.body.appendChild(prevBox);
    previewCol.appendChild(previewCard.card);

    function showPreview(imgPath, label) {
      clearNode(previewCard.body);
      var img = document.createElement('img');
      img.className = 'xcp-sim-preview-img';
      img.src = '/api/raw-file?path=' + encodeURIComponent(imgPath) + '&t=' + Date.now();
      img.alt = label || 'Device Screenshot';
      previewCard.body.appendChild(img);
      previewCard.body.appendChild(el('div', 'xcp-muted', label || imgPath));
    }

    var usbCard = mkCard('USB 真机 (Windows 自动检测)', mkBtn('刷新', 'xcp-btn xcp-btn-sm', function () { openPanel('devices'); }));
    var usbs = Array.isArray(usbRes.devices) ? usbRes.devices : [];
    if (!usbs.length) {
      usbCard.body.appendChild(el('div', 'xcp-empty', '当前未检测到 USB 连接的 iPhone / iPad（插入设备、解锁并信任此电脑后会自动出现在这里和 Run Destination 列表）。'));
    } else {
      var signStatuses = await Promise.all(usbs.map(function (u) {
        return reqPost('/api/ext/sign/ios/status', { udid: u.udid || '' }, { silent: true, timeoutMs: 12000 }).catch(function () { return null; });
      }));
      var utbl = el('table', 'xcp-table');
      utbl.innerHTML = '<thead><tr><th>设备名称</th><th>型号 / 系统</th><th>状态</th><th>签名</th><th>UDID</th><th>操作</th></tr></thead>';
      var utb = el('tbody');
      usbs.forEach(function (u, idx) {
        var udid = u.udid || u.UniqueDeviceID || '';
        var name = u.name || u.DeviceName || 'iOS Device';
        var model = u.model_label || u.product_type || (u.is_pad ? 'iPad' : 'iPhone');
        var osl = u.os_label || (u.product_version ? ('iOS ' + u.product_version) : '');
        var tr = el('tr');
        var tdN = el('td');
        tdN.appendChild(el('div', '', name));
        tdN.appendChild(badge(u.connection_type || 'USB', 'blue'));
        tr.appendChild(tdN);
        tr.appendChild(el('td', 'xcp-muted', model + (osl ? ' · ' + osl : '')));
        var ready = !!u.ready;
        var statusText = ready ? '已连接 · 就绪' : ((u.status === 'preparing') ? '准备中…' : ((u.status === 'needs_setup') ? '待准备' : '已连接'));
        var tdS = el('td');
        tdS.appendChild(badge(statusText, ready ? 'green' : 'blue'));
        tr.appendChild(tdS);
        var sr = signStatuses[idx] || {};
        var tdG = el('td');
        if (sr && sr.ok && sr.mode === 'plumesign') {
          tdG.appendChild(badge('免费 Apple ID · ' + (sr.team_id || '自动续签'), 'green'));
          tdG.title = '使用 plumesign (' + (sr.apple_id || '') + ') 自动注册 UDID 并续签 7 天开发签名';
        } else if (sr && sr.ok) {
          tdG.appendChild(badge('已配置 · ' + (sr.team_id || 'Team'), 'green'));
        } else {
          tdG.appendChild(badge('未配置', 'red'));
          tdG.title = (sr && (sr.error || sr.hint)) || '可登录免费 Apple ID (plumesign) 或配置 .p12 与 .mobileprovision';
        }
        tr.appendChild(tdG);
        tr.appendChild(el('td', 'xcp-udid-cell', udid));
        var tdA = el('td');
        var ar = el('div', 'xcp-row');
        var bSel = mkBtn('设为运行目标', 'xcp-btn xcp-btn-sm xcp-btn-primary', function () {
          if (window.XCDestPicker && window.XCDestPicker.selectDestination) {
            window.XCDestPicker.selectDestination(window.XCDestPicker.deviceEntry(u));
            toast('已选择真机：' + name);
          }
        });
        var bPrep = mkBtn('准备', 'xcp-btn xcp-btn-sm', async function () {
          toast('正在准备 ' + name + '（配对 / DDI / RSD 隧道）…');
          var r = await reqPost('/api/ext/usb/action', { action: 'prepare', udid: udid }, { timeoutMs: 60000 });
          if (r && r.ok) { toast(name + ' 已准备就绪'); openPanel('devices'); }
          else toast(name + ' 准备失败：' + ((r && (r.error || ((r.prepare || {}).hint))) || '未知错误'), 'error');
        });
        var bShot = mkBtn('截屏', 'xcp-btn xcp-btn-sm', async function () {
          toast('正在截取 ' + name + ' 屏幕...');
          var r = await reqPost('/api/ext/usb/action', { action: 'screenshot', udid: udid }, { timeoutMs: 30000 });
          var dr = (r && r.cli && r.cli.device_result) || {};
          var data = (dr && dr.data) || {};
          var sp = data.path || (r && r.path);
          if (sp) showPreview(sp, name + ' (' + udid.slice(0, 8) + ')');
          else toast('截屏失败: ' + ((r && (r.error || dr.error)) || '无返回路径'), 'error');
        });
        ar.appendChild(bSel);
        ar.appendChild(bPrep);
        ar.appendChild(bShot);
        tdA.appendChild(ar);
        tr.appendChild(tdA);
        utb.appendChild(tr);
      });
      utbl.appendChild(utb);
      usbCard.body.appendChild(utbl);
      var anyMissing = signStatuses.some(function (s) { return !(s && s.ok); });
      var hintRow = el('div', 'xcp-row');
      hintRow.style.marginTop = '8px';
      hintRow.appendChild(el('span', 'xcp-muted xcp-grow', anyMissing
        ? '真机安装需要签名：推荐点右侧「配置签名」用免费 Apple ID (plumesign · 0元) 登录一次即可一键自动签装与续签；或放入 .p12 + .mobileprovision。'
        : '签名已就绪：Run Destination 选此真机后点击 Run 即会自动签名、安装、启动并抓取日志/截屏。'));
      if (anyMissing) {
        hintRow.appendChild(mkBtn('配置免费 Apple ID 签名', 'xcp-btn xcp-btn-sm xcp-btn-primary', function () { openPanel('signing'); }));
      }
      usbCard.body.appendChild(hintRow);
    }
    leftCol.appendChild(usbCard.card);
  }

  async function renderCrashesPanel(body, opts) {
    body.appendChild(el('div', 'xcp-empty', '正在扫描本地崩溃报告 (.ips / .crash)...'));
    var listRes = await reqGet('/api/ext/crashes', { limit: 25, process: (opts && opts.process) || '' }, { silent: true, timeoutMs: 15000 });
    clearNode(body);

    var bar = el('div', 'xcp-toolbar');
    var pInp = mkInput((opts && opts.local_ips) || (opts && opts.remote_path) || '', '本地 .ips / .crash 文件路径', 'xcp-input xcp-grow');
    var symBtn = mkBtn('符号化', 'xcp-btn xcp-btn-sm xcp-btn-primary', function () {
      var v = pInp.value.trim();
      if (!v) return;
      var payload = { local_ips: v };
      if (opts && opts.symbol_paths) payload.symbol_paths = opts.symbol_paths;
      doSymbolicate(payload);
    });
    bar.appendChild(pInp);
    bar.appendChild(symBtn);
    body.appendChild(bar);

    var detailHost = el('div', 'xcp-col');
    body.appendChild(detailHost);

    async function doSymbolicate(payload) {
      clearNode(detailHost);
      detailHost.appendChild(el('div', 'xcp-empty', '正在符号化堆栈 (llvm-symbolizer)...'));
      var r = await reqPost('/api/ext/crashes/fetch', payload, { timeoutMs: 40000 });
      clearNode(detailHost);
      if (!r || r.ok === false) {
        detailHost.appendChild(el('div', 'xcp-err-box', '符号化失败: ' + ((r && r.error) || '未知错误')));
        return;
      }
      var symObj = (r.symbolicated && typeof r.symbolicated === 'object') ? r.symbolicated : {};
      var excObj = (r.exception && typeof r.exception === 'object') ? r.exception : (symObj.exception || {});
      var excTitle = r.exception_type || (excObj.type ? (excObj.type + (excObj.signal ? ' (' + excObj.signal + ')' : '')) : 'Crash Report');
      var procName = r.process_name || r.process || r.app_name || symObj.app_name || baseName(r.local_ips || '').split('-')[0] || 'Process';
      var symCnt = r.symbolicated_count != null ? r.symbolicated_count : (r.frames || []).filter(function (x) { return (x.file && x.line) || (x.symbol && String(x.symbol).indexOf('+0x') !== 0); }).length;
      var srcCnt = r.source_symbolicated_count != null ? r.source_symbolicated_count : (r.frames || []).filter(function (x) { return x.file && x.line; }).length;
      var exc = el('div', 'xcp-exc-card');
      exc.appendChild(el('div', 'xcp-exc-title', excTitle + '  (' + procName + ')'));
      exc.appendChild(el('div', 'xcp-muted', '报告: ' + (r.local_ips || r.path || '') + ' · 符号化帧: ' + symCnt + '/' + ((r.frames || []).length) + (srcCnt ? (' · 源码行还原: ' + srcCnt + ' 帧') : '')));
      detailHost.appendChild(exc);

      var frames = Array.isArray(r.frames) ? r.frames : [];
      if (frames.length) {
        var tbl = el('table', 'xcp-table');
        tbl.innerHTML = '<thead><tr><th>#</th><th>模块 / 镜像</th><th>符号 / 函数</th><th>源码位置</th><th>地址</th></tr></thead>';
        var tb = el('tbody');
        frames.slice(0, 40).forEach(function (fr, idx) {
          var tr = el('tr');
          tr.appendChild(el('td', 'xcp-mono', String(fr.index != null ? fr.index : idx)));
          tr.appendChild(el('td', 'xcp-muted', fr.image || fr.module || ''));
          tr.appendChild(el('td', 'xcp-mono', fr.symbol || fr.func || '<unknown>'));
          var sf = fr.local_file || fr.source_file || fr.file || '';
          var loc = sf ? (baseName(sf) + (fr.line ? (':' + fr.line) : '')) : '';
          var tdLoc = el('td', 'xcp-file-name', loc);
          if (sf) {
            tdLoc.title = sf + (fr.line ? (':' + fr.line) : '');
            tdLoc.addEventListener('click', function () { closePanel(); openTargetFile(sf, fr.line || 1, 1); });
          }
          tr.appendChild(tdLoc);
          tr.appendChild(el('td', 'xcp-mono', fr.address || fr.addr || ''));
          tb.appendChild(tr);
        });
        tbl.appendChild(tb);
        detailHost.appendChild(tbl);
      }
    }

    var listCard = mkCard('本地崩溃报告列表', null);
    var crashes = (listRes && Array.isArray(listRes.crashes)) ? listRes.crashes : [];
    if (!crashes.length) {
      listCard.body.appendChild(el('div', 'xcp-empty', '本地目录暂无匹配崩溃报告，可在上方输入 Windows 本地 .ips / .crash 路径进行符号化。'));
    } else {
      crashes.slice(0, 15).forEach(function (c) {
        var rp = typeof c === 'string' ? c : (c.local_ips || c.path || c.remote_path || '');
        var row = el('div', 'xcp-file-row');
        row.appendChild(el('span', 'xcp-file-name', baseName(rp)));
        row.appendChild(mkBtn('符号化', 'xcp-btn xcp-btn-sm xcp-btn-primary', function () { pInp.value = rp; doSymbolicate({ local_ips: rp }); }));
        listCard.body.appendChild(row);
      });
    }
    body.appendChild(listCard.card);

    if (opts && (opts.local_ips || opts.remote_path)) {
      var p0 = opts.local_ips ? { local_ips: opts.local_ips } : { remote_path: opts.remote_path };
      if (opts.symbol_paths) p0.symbol_paths = opts.symbol_paths;
      doSymbolicate(p0);
    }
  }

  async function renderGitPanel(body, opts) {
    body.appendChild(el('div', 'xcp-empty', '正在读取 Git 状态与分支...'));
    var both = await Promise.all([
      reqGet('/api/ext/git/status', null, { silent: true, timeoutMs: 12000 }),
      reqGet('/api/ext/git/branches', null, { silent: true, timeoutMs: 12000 })
    ]);
    var stRes = both[0] || {};
    var brRes = both[1] || {};
    clearNode(body);
    if (stRes.ok === false) {
      body.appendChild(el('div', 'xcp-err-box', 'Git 不可用: ' + (stRes.error || '当前目录非 Git 仓库')));
      return;
    }
    var changes = Array.isArray(stRes.changes) ? stRes.changes : [];
    var branches = Array.isArray(brRes.branches) ? brRes.branches : [];
    var curBranch = stRes.branch || brRes.current || 'main';

    var bar = el('div', 'xcp-toolbar');
    bar.appendChild(badge('Branch: ' + curBranch, 'blue'));
    var brSel = mkSelect(branches.map(function (b) { var n = typeof b === 'string' ? b : b.name; return { value: n, label: n }; }), curBranch, async function (v) {
      if (v === curBranch) return;
      var r = await reqPost('/api/ext/git/checkout', { branch: v, create: false });
      if (r && r.ok !== false) { toast('已切换分支: ' + v); openPanel('git'); }
    });
    var newBrInp = mkInput('', '新分支名，如 feat/parity-test', 'xcp-input');
    newBrInp.style.width = '190px';
    var newBrBtn = mkBtn('+ 新建并切换分支', 'xcp-btn xcp-btn-sm', async function () {
      var nb = newBrInp.value.trim();
      if (!nb) return;
      var r = await reqPost('/api/ext/git/checkout', { branch: nb, create: true });
      if (r && r.ok !== false) { toast('已创建并切换分支: ' + nb); openPanel('git'); }
    });
    bar.appendChild(brSel);
    bar.appendChild(newBrInp);
    bar.appendChild(newBrBtn);
    body.appendChild(bar);

    var layout = el('div', 'xcp-git-layout');
    var side = el('div', 'xcp-git-side');
    var diffWrap = el('div', 'xcp-git-diff-wrap');
    layout.appendChild(side);
    layout.appendChild(diffWrap);
    body.appendChild(layout);

    var changesList = el('div', 'xcp-git-changes');
    side.appendChild(el('div', 'xcp-lbl', '变更文件 (' + changes.length + ')'));
    side.appendChild(changesList);

    var commitMsg = el('textarea', 'xcp-textarea');
    commitMsg.placeholder = '输入 Commit 信息...';
    commitMsg.rows = 3;
    var commitBtn = mkBtn('提交已暂存更改 (Commit)', 'xcp-btn xcp-btn-sm xcp-btn-primary', async function () {
      var msg = commitMsg.value.trim();
      if (!msg) { toast('请填写 Commit 信息', 'error'); return; }
      var r = await reqPost('/api/ext/git/commit', { message: msg });
      if (r && r.ok !== false) { toast('Commit 成功: ' + (r.commit || r.hash || 'OK')); openPanel('git'); }
    });
    side.appendChild(commitMsg);
    side.appendChild(commitBtn);

    var commits = Array.isArray(stRes.recent_commits) ? stRes.recent_commits : [];
    if (commits.length) {
      var cCard = mkCard('最近提交历史 (Recent Commits)', null);
      cCard.card.style.marginTop = '10px';
      commits.forEach(function (cm) {
        var crow = el('div', 'xcp-file-row');
        crow.appendChild(badge(cm.hash || '', 'blue'));
        crow.appendChild(el('span', 'xcp-file-name', cm.message || ''));
        crow.appendChild(el('span', 'xcp-muted', cm.when || ''));
        cCard.body.appendChild(crow);
      });
      side.appendChild(cCard.card);
    }

    var diffHdr = el('div', 'xcp-row');
    var diffTitle = el('span', 'xcp-mono xcp-grow', '选择左侧文件查看并排 Diff');
    diffHdr.appendChild(diffTitle);
    diffWrap.appendChild(diffHdr);
    var diffHost = el('div', 'xcp-git-diff-host');
    diffWrap.appendChild(diffHost);

    async function showDiff(rel) {
      diffTitle.textContent = 'Diff: ' + rel;
      var dr = await reqGet('/api/ext/git/diff', { rel_path: rel }, { silent: true, timeoutMs: 12000 });
      var m = getMonaco();
      if (!m) return;
      if (S.git.diffEditor) { try { S.git.diffEditor.dispose(); } catch (e) { ignoreErr(e); } S.git.diffEditor = null; }
      (S.git.models || []).forEach(function (x) { try { x.dispose(); } catch (e) { ignoreErr(e); } });
      S.git.models = [];
      clearNode(diffHost);
      var origTxt = (dr && typeof dr.original === 'string') ? dr.original : '';
      var modTxt = (dr && typeof dr.modified === 'string') ? dr.modified : ((dr && dr.diff) || '');
      var lang = langForPath(rel);
      var om = m.editor.createModel(origTxt, lang);
      var mm = m.editor.createModel(modTxt, lang);
      S.git.models = [om, mm];
      S.git.diffEditor = m.editor.createDiffEditor(diffHost, {
        theme: document.body.classList.contains('light-theme') ? 'xcode-light' : 'xcode-dark',
        automaticLayout: true,
        readOnly: true,
        renderSideBySide: true,
        minimap: { enabled: false }
      });
      S.git.diffEditor.setModel({ original: om, modified: mm });
      var origLines = origTxt.split(/\r?\n/);
      var modLines = modTxt.split(/\r?\n/);
      var firstDiffLine = 1;
      for (var li = 0; li < Math.max(origLines.length, modLines.length); li++) {
        if ((origLines[li] || '') !== (modLines[li] || '')) {
          firstDiffLine = li + 1;
          break;
        }
      }
      var revealDiff = function () {
        try {
          if (S.git.diffEditor && typeof S.git.diffEditor.getModifiedEditor === 'function') {
            S.git.diffEditor.getModifiedEditor().revealLineInCenter(firstDiffLine);
            S.git.diffEditor.getOriginalEditor().revealLineInCenter(firstDiffLine);
          }
        } catch (e) { ignoreErr(e); }
      };
      if (typeof S.git.diffEditor.onDidUpdateDiff === 'function') {
        S.git.diffEditor.onDidUpdateDiff(revealDiff);
      }
      setTimeout(revealDiff, 180);
      setTimeout(revealDiff, 500);
    }

    if (!changes.length) {
      changesList.appendChild(el('div', 'xcp-empty', '工作区干净，暂无未提交改动。'));
    } else {
      changes.forEach(function (ch, idx) {
        var rel = ch.rel || ch.rel_path || ch.path || ch.file || '';
        var row = el('div', 'xcp-git-file' + (idx === 0 ? ' xcp-git-file-sel' : ''));
        row.appendChild(badge(ch.status || ch.xy || 'M', ch.staged ? 'green' : 'orange'));
        row.appendChild(el('span', 'xcp-file-name', rel));
        row.appendChild(mkBtn(ch.staged ? 'Unstage' : 'Stage', 'xcp-btn xcp-btn-sm', async function (ev) {
          ev.stopPropagation();
          var ep = ch.staged ? '/api/ext/git/unstage' : '/api/ext/git/stage';
          var r = await reqPost(ep, { paths: [rel] });
          if (r && r.ok !== false) openPanel('git', { select: rel });
        }));
        row.addEventListener('click', function () {
          changesList.querySelectorAll('.xcp-git-file').forEach(function (x) { x.classList.remove('xcp-git-file-sel'); });
          row.classList.add('xcp-git-file-sel');
          showDiff(rel);
        });
        changesList.appendChild(row);
      });
      var initRel = (opts && opts.select) || (changes[0].rel || changes[0].rel_path || changes[0].path || changes[0].file);
      if (initRel) showDiff(initRel);
    }
  }

  async function renderAnalyzePanel(body, opts) {
    var bar = el('div', 'xcp-toolbar');
    var checksInp = mkInput((opts && opts.checks) || 'clang-analyzer-*,bugprone-*', 'clang-tidy checks', 'xcp-input xcp-grow');
    var runBtn = mkBtn('运行 clang-tidy 静态分析', 'xcp-btn xcp-btn-sm xcp-btn-primary', function () { doRun(); });
    bar.appendChild(checksInp);
    bar.appendChild(runBtn);
    body.appendChild(bar);
    var outHost = el('div', 'xcp-col');
    body.appendChild(outHost);

    async function doRun() {
      clearNode(outHost);
      outHost.appendChild(el('div', 'xcp-empty', '正在运行 clang-tidy 静态分析...'));
      var r = await reqPost('/api/ext/analyze', {
        checks: checksInp.value.trim(),
        files: (opts && opts.files) || undefined,
        project_path: (opts && opts.project_path) || xcodeprojPath()
      }, { timeoutMs: 90000 });
      clearNode(outHost);
      if (!r || r.ok === false) {
        outHost.appendChild(el('div', 'xcp-err-box', '分析失败: ' + ((r && r.error) || '未知错误')));
        return;
      }
      var issues = Array.isArray(r.issues) ? r.issues : (Array.isArray(r.diagnostics) ? r.diagnostics : []);
      var sum = el('div', 'xcp-analyze-sum');
      sum.appendChild(badge('问题数: ' + issues.length, issues.length ? 'orange' : 'green'));
      if (r.elapsed_ms) sum.appendChild(badge(Math.round(r.elapsed_ms) + ' ms', 'blue'));
      outHost.appendChild(sum);
      if (!issues.length) {
        outHost.appendChild(el('div', 'xcp-ok-box', 'clang-tidy 未发现静态分析告警。'));
        return;
      }
      var card = mkCard('静态分析结果 (clang-tidy)', null);
      issues.forEach(function (it) {
        var row = el('div', 'xcp-diag-row');
        row.appendChild(badge(it.check || it.severity || 'warn', it.severity === 'error' ? 'red' : 'orange'));
        var info = el('div', 'xcp-grow');
        info.appendChild(el('div', 'xcp-mono', baseName(it.file || '') + ':' + (it.line || 0) + ':' + (it.column || it.col || 0)));
        info.appendChild(el('div', '', it.message || ''));
        row.appendChild(info);
        row.addEventListener('click', function () { if (it.file) { closePanel(); openTargetFile(it.file, it.line || 1, it.column || 1); } });
        card.body.appendChild(row);
      });
      outHost.appendChild(card.card);
    }
    if (!opts || opts.autoRun !== false) doRun();
  }

  async function renderAppIconPanel(body, opts) {
    var bar = el('div', 'xcp-toolbar');
    var srcInp = mkInput((opts && opts.source_png) || '', '源 PNG 路径（建议 1024x1024）', 'xcp-input xcp-grow');
    var genBtn = mkBtn('生成 18 槽位 AppIcon.appiconset', 'xcp-btn xcp-btn-sm xcp-btn-primary', function () { doGen(); });
    bar.appendChild(srcInp);
    bar.appendChild(genBtn);
    body.appendChild(bar);
    var outHost = el('div', 'xcp-col');
    body.appendChild(outHost);

    async function doGen() {
      var sp = srcInp.value.trim();
      if (!sp) { toast('请输入源 PNG 路径', 'error'); return; }
      clearNode(outHost);
      outHost.appendChild(el('div', 'xcp-empty', '正在生成 iOS/iPadOS/Marketing 全套 18 个槽位图标...'));
      var r = await reqPost('/api/ext/appicon', { source_png: sp, project_dir: (opts && opts.project_dir) || projectDir() }, { timeoutMs: 30000 });
      clearNode(outHost);
      if (!r || r.ok === false) {
        outHost.appendChild(el('div', 'xcp-err-box', '生成失败: ' + ((r && r.error) || '未知错误')));
        return;
      }
      var files = Array.isArray(r.images) ? r.images : (Array.isArray(r.files) ? r.files : (Array.isArray(r.generated) ? r.generated : []));
      var sum = el('div', 'xcp-analyze-sum');
      sum.appendChild(badge('已生成 ' + files.length + ' 个图标槽位', 'green'));
      var iconDir = r.appiconset || r.appiconset_dir || '';
      if (iconDir) sum.appendChild(badge(iconDir, 'blue'));
      outHost.appendChild(sum);
      var grid = el('div', 'xcp-icon-grid');
      files.forEach(function (f) {
        var fp = typeof f === 'string' ? f : (f.path || '');
        var nm = typeof f === 'string' ? baseName(f) : (f.filename || baseName(fp));
        var card = el('div', 'xcp-icon-card');
        var chk = el('div', 'xcp-checker');
        var img = document.createElement('img');
        img.src = (f && f.preview_url) ? (f.preview_url + '&t=' + Date.now()) : ('/api/raw-file?path=' + encodeURIComponent(fp) + '&t=' + Date.now());
        img.alt = nm;
        chk.appendChild(img);
        card.appendChild(chk);
        card.appendChild(el('div', 'xcp-icon-cap', (f.size || '') + (f.scale ? (' @' + f.scale) : '') + (f.px ? (' (' + f.px + 'px)') : '')));
        card.appendChild(el('div', 'xcp-icon-sub', nm));
        grid.appendChild(card);
      });
      outHost.appendChild(grid);
    }
    if (opts && opts.source_png && opts.autoRun !== false) doGen();
  }

  var PANEL_DEFS = {
    buildSettings: { title: 'Build Settings 配置编辑器', sub: '直接读取与写回 .xcodeproj project.pbxproj', render: renderBuildSettingsPanel },
    buildPhases: { title: 'Build Phases & 工程文件管理', sub: 'Compile Sources / Link / Resources / Run Script', render: renderBuildPhasesPanel },
    infoPlist: { title: 'Info.plist & Entitlements 编辑器', sub: '权限模板一键写入 + 实时写回 XML Plist', render: renderInfoPlistPanel },
    signing: { title: '免费 Apple ID (plumesign) / 离线证书 / 描述文件签名', sub: 'Windows 原生 plumesign + cryptography + rcodesign', render: renderSigningPanel },
    devices: { title: 'USB 真机设备管理 (Windows)', sub: 'Windows 本机 USB 直连 iPhone / iPad 与自动签名检测', render: renderDevicesPanel },
    crashes: { title: '崩溃日志本地符号化 (.ips / .crash)', sub: 'Windows llvm-symbolizer 原生 DWARF 栈帧还原', render: renderCrashesPanel },
    git: { title: 'Source Control (Git Diff / 分支 / 提交)', sub: 'Monaco Side-by-Side Diff Editor + 完整工作流', render: renderGitPanel },
    analyze: { title: 'Static Analyzer (clang-tidy)', sub: '基于真实 compile_commands.json 的离线静态分析', render: renderAnalyzePanel },
    appicon: { title: 'AppIcon Asset Catalog 生成器', sub: '一键生成 18 槽位 PNG + Xcode Contents.json', render: renderAppIconPanel },
    references: { title: 'Find References (符号引用)', sub: 'clangd 语义引用索引', render: renderReferencesPanel },
    diagnostics: { title: '实时语法诊断 (clangd Diagnostics)', sub: '编辑器内联红线与问题汇总', render: renderDiagnosticsPanel },
    renamePreview: { title: '跨文件重命名重构 (Rename Refactor)', sub: 'clangd WorkspaceEdit 语义精确替换预览', render: renderRenamePreviewPanel }
  };

  async function openPanel(name, opts) {
    closeMenus();
    var def = PANEL_DEFS[name];
    if (!def) { toast('未知面板: ' + name, 'error'); return false; }
    S.activePanel = name;
    var dr = createDrawer(def.title, def.sub);
    await def.render(dr.body, opts || {});
    return true;
  }

  // ======================= Toolbar, Jump Bar, Status Bar, Shortcuts & Boot =======================

  function toggleToolsMenu(anchor) {
    if (S.toolsMenuEl) { closeMenus(); return; }
    closeMenus();
    var menu = el('div', 'xcp-menu');
    var groups = [
      { title: '阶段 2 · 编辑器智能 (clangd)', items: [
        { label: 'Open Quickly (文件 / 符号)', hint: 'Ctrl+Shift+O', fn: function () { openQuickOpen('mixed', ''); } },
        { label: '双栏分屏 (Assistant Split)', hint: 'Ctrl+\\', fn: function () { openSplit(); } },
        { label: '切换头文件 / 实现 (.h ↔ .m)', hint: 'Alt+O', fn: toggleCompanionFile },
        { label: '格式化当前文档 (clang-format)', hint: 'Alt+Shift+F', fn: formatActiveDocument },
        { label: '查找符号引用 (Find References)', hint: 'Shift+F12', fn: findReferencesAtCursor },
        { label: '实时语法诊断列表', hint: '', fn: function () { openPanel('diagnostics'); } }
      ]},
      { title: '阶段 3 · 工程 / 签名 / 设备 / 崩溃', items: [
        { label: 'Build Settings 编辑器', hint: 'pbxproj', fn: function () { openPanel('buildSettings'); } },
        { label: 'Build Phases & 新建源码', hint: 'pbxproj', fn: function () { openPanel('buildPhases'); } },
        { label: 'Info.plist & 权限模板', hint: 'plist', fn: function () { openPanel('infoPlist'); } },
        { label: '离线证书与 Ad-hoc 签名', hint: 'rcodesign', fn: function () { openPanel('signing'); } },
        { label: 'USB 真机设备管理', hint: 'USB', fn: function () { openPanel('devices'); } },
        { label: '崩溃报告符号化 (.ips)', hint: 'symbolizer', fn: function () { openPanel('crashes'); } }
      ]},
      { title: '阶段 4 · Git / 分析 / 资源', items: [
        { label: 'Git Diff / 分支 / 提交', hint: 'Monaco Diff', fn: function () { openPanel('git'); } },
        { label: 'clang-tidy 静态分析', hint: 'Analyze', fn: function () { openPanel('analyze'); } },
        { label: 'AppIcon 全套生成 (18 槽位)', hint: 'xcassets', fn: function () { openPanel('appicon'); } }
      ]}
    ];
    groups.forEach(function (g, gi) {
      if (gi > 0) menu.appendChild(el('div', 'xcp-menu-sep'));
      menu.appendChild(el('div', 'xcp-menu-title', g.title));
      g.items.forEach(function (it) {
        var b = el('button', 'xcp-menu-item');
        b.appendChild(el('span', 'xcp-menu-label', it.label));
        if (it.hint) b.appendChild(el('span', 'xcp-menu-hint', it.hint));
        b.addEventListener('click', function () { closeMenus(); it.fn(); });
        menu.appendChild(b);
      });
    });
    document.body.appendChild(menu);
    var rect = anchor ? anchor.getBoundingClientRect() : { bottom: 48, right: window.innerWidth - 20 };
    menu.style.top = Math.min(window.innerHeight - 100, (rect.bottom || 48) + 6) + 'px';
    menu.style.left = Math.max(8, Math.min(window.innerWidth - 310, (rect.right || window.innerWidth - 20) - 290)) + 'px';
    S.toolsMenuEl = menu;
    S.menus.push(menu);
  }

  function mountChromeButtons() {
    var tbRight = document.querySelector('.xc-titlebar .tb-right');
    if (tbRight && !$id('xcp-tools-btn')) {
      var btn = el('button', 'capsule-btn xcp-tools-btn');
      btn.id = 'xcp-tools-btn';
      btn.innerHTML = SVG.tools + '<span>Pro 工具 ▾</span>';
      btn.title = '打开 XCodeCross IDE Pro 扩展工具箱';
      btn.addEventListener('click', function (e) { e.stopPropagation(); toggleToolsMenu(btn); });
      tbRight.insertBefore(btn, tbRight.firstChild);
    }

    var jumpActs = document.querySelector('.jump-bar .jump-actions');
    if (jumpActs && !$id('xcp-jump-split')) {
      var bComp = el('button', 'xcp-jump-btn');
      bComp.id = 'xcp-jump-comp';
      bComp.innerHTML = SVG.comp;
      bComp.title = '切换头文件/实现文件 (.h ↔ .m)';
      bComp.addEventListener('click', toggleCompanionFile);

      var bSplit = el('button', 'xcp-jump-btn');
      bSplit.id = 'xcp-jump-split';
      bSplit.innerHTML = SVG.split;
      bSplit.title = '切换双栏分屏 (Ctrl+\\)';
      bSplit.addEventListener('click', function () { if (S.split.pane) closeSplit(); else openSplit(); });

      var bFmt = el('button', 'xcp-jump-btn');
      bFmt.id = 'xcp-jump-fmt';
      bFmt.innerHTML = SVG.fmt;
      bFmt.title = 'clang-format 格式化 (Alt+Shift+F)';
      bFmt.addEventListener('click', formatActiveDocument);

      var bQo = el('button', 'xcp-jump-btn', '⌘O');
      bQo.id = 'xcp-jump-qo';
      bQo.title = 'Open Quickly (Ctrl+Shift+O)';
      bQo.addEventListener('click', function () { openQuickOpen('mixed', ''); });

      jumpActs.insertBefore(bQo, jumpActs.firstChild);
      jumpActs.insertBefore(bFmt, jumpActs.firstChild);
      jumpActs.insertBefore(bSplit, jumpActs.firstChild);
      jumpActs.insertBefore(bComp, jumpActs.firstChild);
    }

    var sbLeft = $id('sb-left');
    if (sbLeft && sbLeft.parentNode && !$id('xcp-sb-group')) {
      var grp = el('span', 'xcp-sb-group');
      grp.id = 'xcp-sb-group';
      var lspChip = el('button', 'xcp-sb-chip');
      lspChip.id = 'xcp-lsp-status';
      lspChip.innerHTML = '<span class="xcp-lsp-dot xcp-off"></span><span class="xcp-lsp-label">clangd: idle</span>';
      lspChip.title = '点击启动/重启 clangd LSP';
      lspChip.addEventListener('click', function () { ensureLspStarted(true); });

      var diagChip = el('button', 'xcp-sb-chip xcp-diag-badge');
      diagChip.id = 'xcp-diag-badge';
      diagChip.textContent = '0E 0W';
      diagChip.title = '查看 clangd 实时语法诊断';
      diagChip.addEventListener('click', function () { openPanel('diagnostics'); });

      grp.appendChild(lspChip);
      grp.appendChild(diagChip);
      sbLeft.parentNode.insertBefore(grp, sbLeft.nextSibling);
    }

    var dbgModeBtn = $id('btn-dbg-mode');
    if (dbgModeBtn && !dbgModeBtn.getAttribute('data-xcp-hooked')) {
      dbgModeBtn.setAttribute('data-xcp-hooked', '1');
      dbgModeBtn.addEventListener('click', function (e) {
        e.preventDefault();
        e.stopImmediatePropagation();
        openDebugModeMenu(dbgModeBtn);
      }, true);
    }

    var dbgStartBtn = $id('btn-dbg-start');
    if (dbgStartBtn && !dbgStartBtn.getAttribute('data-xcp-hooked')) {
      dbgStartBtn.setAttribute('data-xcp-hooked', '1');
      dbgStartBtn.addEventListener('click', function (e) {
        if (currentDbgMode() === 'usb-ios-live') {
          e.preventDefault();
          e.stopImmediatePropagation();
          startDebugSession();
        }
      }, true);
    }
  }

  function bindGlobalShortcuts() {
    document.addEventListener('click', function () { closeMenus(); });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') {
        if (S.qo.open) { closeQuickOpen(); return; }
        if (S.toolsMenuEl || S.dbgMenuEl) { closeMenus(); return; }
        if (S.activePanel) { closePanel(); return; }
      }
      if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === 'o') {
        e.preventDefault();
        openQuickOpen('mixed', '');
      } else if (e.altKey && e.shiftKey && e.key.toLowerCase() === 'f') {
        e.preventDefault();
        formatActiveDocument();
      } else if ((e.ctrlKey || e.metaKey) && e.key === '\\') {
        e.preventDefault();
        if (S.split.pane) closeSplit(); else openSplit();
      } else if (e.key === 'F12' && e.shiftKey) {
        e.preventDefault();
        findReferencesAtCursor();
      } else if (e.key === 'F12' && !e.shiftKey) {
        e.preventDefault();
        gotoDefinitionAtCursor();
      }
    });
  }

  function syncThemeClass() {
    var isLight = document.body.classList.contains('theme-light') || document.body.classList.contains('light-theme') || document.documentElement.getAttribute('data-theme') === 'light';
    document.body.classList.toggle('xcp-light', isLight);
  }

  function bindEditorDocSync() {
    var h = getHost();
    var ed = h && h.editor;
    if (!ed || ed._xcpDocHooked) return;
    ed._xcpDocHooked = true;
    var hookModel = function (model) {
      if (!model || model._xcpSubbed) return;
      model._xcpSubbed = true;
      var fp = pathForModel(model);
      if (fp && isSourcePath(fp)) lspSendOpen(fp, model.getValue());
      if (typeof model.onDidChangeContent === 'function') {
        model.onDidChangeContent(function () {
          var p = pathForModel(model);
          if (p && isSourcePath(p)) scheduleLspChange(p, model.getValue(), 250);
        });
      }
    };
    if (ed.getModel && ed.getModel()) hookModel(ed.getModel());
    if (typeof ed.onDidChangeModel === 'function') {
      ed.onDidChangeModel(function () {
        var m = ed.getModel();
        if (m) hookModel(m);
        refreshDebugDecorations();
      });
    }
  }

  window.XCIdeExt = {
    openPanel: openPanel,
    closePanel: closePanel,
    openSplit: openSplit,
    closeSplit: closeSplit,
    toggleCompanion: toggleCompanionFile,
    openQuickOpen: openQuickOpen,
    closeQuickOpen: closeQuickOpen,
    toggleToolsMenu: function () { toggleToolsMenu($id('xcp-tools-btn')); },
    formatDocument: formatActiveDocument,
    triggerCompletion: triggerCompletion,
    triggerHover: triggerHover,
    gotoDefinition: gotoDefinitionAtCursor,
    findReferences: findReferencesAtCursor,
    renameSymbol: renameSymbolAtCursor,
    showSignatureHelp: showSignatureHelpAtCursor,
    getCodeActions: getCodeActionsAtCursor,
    ensureLspStarted: ensureLspStarted,
    restartLsp: restartLsp,
    setDebugMode: setDebugMode,
    startDebug: startDebugSession,
    stopDebug: stopDebugSession,
    selectDebugTab: selectDebugTab,
    startDeviceLogs: startDeviceLogs,
    stopDeviceLogs: stopDeviceLogs,
    addWatch: addWatchExpr,
    removeWatch: removeWatchExpr,
    upsertBreakpoint: upsertBreakpointExt,
    openFile: openTargetFile,
    getState: function () {
      return {
        initialized: S.initialized,
        lspReady: S.lspReady,
        lspDiagCount: S.lspDiags.length,
        activePanel: S.activePanel,
        splitPath: S.split.path,
        dbgMode: S.dbgModeState,
        devLogRunning: S.devLogRunning,
        devLogCount: S.devLogs.length
      };
    }
  };

  function bootExt() {
    if (S.initialized) return;
    if (!window.__XCInternal || !window.monaco) {
      setTimeout(bootExt, 180);
      return;
    }
    S.host = window.__XCInternal;
    S.initialized = true;
    registerLspProviders();
    registerEditorOpenerBridge();
    mountChromeButtons();
    mountDebugSubtabs();
    bindGlobalShortcuts();
    bindEditorDocSync();
    ensureSse();
    syncThemeClass();
    setDebugMode('local-lldb', '');
    S.lightClassSync = setInterval(syncThemeClass, 1200);
    setTimeout(function () { ensureLspStarted(false); }, 700);
    setTimeout(function () { syncLspStatusFromServer(); }, 2500);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bootExt);
  } else {
    bootExt();
  }
})();
