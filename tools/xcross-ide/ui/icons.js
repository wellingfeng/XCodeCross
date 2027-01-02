/**
 * XCodeCross IDE — Apple SF Symbols-inspired Crisp Vector SVG Icon Library
 * Zero emoji fallbacks. Pixel-aligned 16x16 viewBox, 1.45px rounded stroke.
 */
(function (global) {
  function svg(inner, size = 15, cls = '', viewBox = '0 0 16 16') {
    const c = cls ? ` class="xc-svg ${cls}"` : ' class="xc-svg"';
    return `<svg${c} width="${size}" height="${size}" viewBox="${viewBox}" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">${inner}</svg>`;
  }

  const ICONS = {
    // Window / Layout Controls
    sidebarLeft: (s = 15) => svg(
      '<rect x="1.75" y="2.5" width="12.5" height="11" rx="2.2" stroke="currentColor" stroke-width="1.35"/>' +
      '<line x1="5.75" y1="2.75" x2="5.75" y2="13.25" stroke="currentColor" stroke-width="1.3"/>' +
      '<line x1="3.4" y1="5.4" x2="4.4" y2="5.4" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>' +
      '<line x1="3.4" y1="7.4" x2="4.4" y2="7.4" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>', s
    ),
    sidebarRight: (s = 15) => svg(
      '<rect x="1.75" y="2.5" width="12.5" height="11" rx="2.2" stroke="currentColor" stroke-width="1.35"/>' +
      '<line x1="10.25" y1="2.75" x2="10.25" y2="13.25" stroke="currentColor" stroke-width="1.3"/>' +
      '<line x1="11.6" y1="5.4" x2="12.6" y2="5.4" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>' +
      '<line x1="11.6" y1="7.4" x2="12.6" y2="7.4" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>', s
    ),
    panelBottom: (s = 15) => svg(
      '<rect x="1.75" y="2.5" width="12.5" height="11" rx="2.2" stroke="currentColor" stroke-width="1.35"/>' +
      '<line x1="2" y1="9.75" x2="14" y2="9.75" stroke="currentColor" stroke-width="1.3"/>', s
    ),

    // Build / Run / Stop / Clean
    play: (s = 14) => svg(
      '<path d="M4.3 3.25C4.3 2.68 4.92 2.33 5.41 2.62L12.65 7.37C13.11 7.66 13.11 8.34 12.65 8.63L5.41 13.38C4.92 13.67 4.3 13.32 4.3 12.75V3.25Z" fill="currentColor"/>', s
    ),
    stop: (s = 13) => svg(
      '<rect x="3.2" y="3.2" width="9.6" height="9.6" rx="2" fill="currentColor"/>', s
    ),
    hammer: (s = 14) => svg(
      '<path d="M9.3 2.5L13.5 6.7L11.6 8.6L9.7 6.7L4.2 12.2C3.7 12.7 2.9 12.7 2.4 12.2C1.9 11.7 1.9 10.9 2.4 10.4L7.9 4.9L6.5 3.5C7.3 2.4 8.5 2.1 9.3 2.5Z" fill="currentColor" fill-opacity="0.16" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/>', s
    ),
    clean: (s = 14) => svg(
      '<path d="M9.8 2.6L13.4 6.2L7.4 12.2H3.6L2.3 10.9L9.8 2.6Z" fill="currentColor" fill-opacity="0.14" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/>' +
      '<path d="M6.8 6L10 9.2M7.2 13.4H13.6" stroke="currentColor" stroke-width="1.35" stroke-linecap="round"/>', s
    ),

    // Xcode Blueprint App Icon (authentic blue icon)
    blueprint: (s = 16) => svg(
      '<rect x="1.5" y="1.5" width="13" height="13" rx="3.2" fill="url(#xcBpGrad)"/>' +
      '<path d="M4.2 11.8L8 4.2L11.8 11.8" stroke="#FFFFFF" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/>' +
      '<path d="M5.4 9.5H10.6" stroke="#FFFFFF" stroke-width="1.2" stroke-linecap="round"/>' +
      '<defs><linearGradient id="xcBpGrad" x1="2" y1="1.5" x2="14" y2="14.5" gradientUnits="userSpaceOnUse"><stop stop-color="#3AA0FF"/><stop offset="1" stop-color="#0A66E6"/></linearGradient></defs>', s
    ),

    // Toolbar Utility Icons
    folderOpen: (s = 15) => svg(
      '<path d="M2 4.3C2 3.47 2.67 2.8 3.5 2.8H6.1L7.5 4.3H12.5C13.33 4.3 14 4.97 14 5.8V11.7C14 12.53 13.33 13.2 12.5 13.2H3.5C2.67 13.2 2 12.53 2 11.7V4.3Z" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/>', s
    ),
    macDisplay: (s = 15) => svg(
      '<rect x="1.8" y="2.6" width="12.4" height="8.4" rx="1.6" stroke="currentColor" stroke-width="1.35"/>' +
      '<path d="M6.2 11V13.4M9.8 11V13.4M4.8 13.4H11.2" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/>', s
    ),
    iphone: (s = 14) => svg(
      '<rect x="4.3" y="1.8" width="7.4" height="12.4" rx="1.8" stroke="currentColor" stroke-width="1.3"/>' +
      '<line x1="6.8" y1="3.4" x2="9.2" y2="3.4" stroke="currentColor" stroke-width="1.15" stroke-linecap="round"/>' +
      '<line x1="6.7" y1="12.4" x2="9.3" y2="12.4" stroke="currentColor" stroke-width="1.15" stroke-linecap="round"/>', s
    ),
    ipad: (s = 14) => svg(
      '<rect x="2.9" y="1.9" width="10.2" height="12.2" rx="1.6" stroke="currentColor" stroke-width="1.3"/>' +
      '<line x1="7" y1="12.7" x2="9" y2="12.7" stroke="currentColor" stroke-width="1.15" stroke-linecap="round"/>', s
    ),
    macLaptop: (s = 14) => svg(
      '<rect x="2.6" y="3.2" width="10.8" height="7.4" rx="1.3" stroke="currentColor" stroke-width="1.3"/>' +
      '<path d="M1.4 12.2H14.6" stroke="currentColor" stroke-width="1.35" stroke-linecap="round"/>', s
    ),
    themeHalf: (s = 15) => svg(
      '<circle cx="8" cy="8" r="5.6" stroke="currentColor" stroke-width="1.35"/>' +
      '<path d="M8 2.4A5.6 5.6 0 0 1 8 13.6V2.4Z" fill="currentColor"/>', s
    ),

    // Navigator 8 Tabs (exact Xcode 26.6 SF Symbols)
    navProject: (s = 15) => svg(
      '<path d="M2 4.5C2 3.7 2.65 3.05 3.45 3.05H6.15L7.45 4.45H12.55C13.35 4.45 14 5.1 14 5.9V11.6C14 12.4 13.35 13.05 12.55 13.05H3.45C2.65 13.05 2 12.4 2 11.6V4.5Z" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/>', s
    ),
    navGit: (s = 15) => svg(
      '<circle cx="5" cy="3.6" r="1.55" stroke="currentColor" stroke-width="1.3"/>' +
      '<circle cx="5" cy="12.4" r="1.55" stroke="currentColor" stroke-width="1.3"/>' +
      '<circle cx="11.2" cy="5.6" r="1.55" stroke="currentColor" stroke-width="1.3"/>' +
      '<path d="M5 5.2V10.8M11.2 7.2V8.2C11.2 9.4 10.2 10.3 9 10.3H5" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/>', s
    ),
    navFind: (s = 15) => svg(
      '<circle cx="7.1" cy="7.1" r="4.4" stroke="currentColor" stroke-width="1.4"/>' +
      '<path d="M10.4 10.4L13.6 13.6" stroke="currentColor" stroke-width="1.45" stroke-linecap="round"/>', s
    ),
    navIssues: (s = 15) => svg(
      '<path d="M7.15 2.75C7.53 2.08 8.47 2.08 8.85 2.75L13.7 11.45C14.08 12.12 13.6 12.95 12.85 12.95H3.15C2.4 12.95 1.92 12.12 2.3 11.45L7.15 2.75Z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/>' +
      '<path d="M8 6.1V8.9" stroke="currentColor" stroke-width="1.35" stroke-linecap="round"/>' +
      '<circle cx="8" cy="10.9" r="0.75" fill="currentColor"/>', s
    ),
    navDebug: (s = 15) => svg(
      '<path d="M8 2.4L13.4 5.3L8 8.2L2.6 5.3L8 2.4Z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/>' +
      '<path d="M2.6 8.2L8 11.1L13.4 8.2" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/>' +
      '<path d="M2.6 10.9L8 13.8L13.4 10.9" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/>', s
    ),
    navBreakpoints: (s = 15) => svg(
      '<path d="M2.8 4.4C2.8 3.9 3.2 3.5 3.7 3.5H9.9L13.4 8L9.9 12.5H3.7C3.2 12.5 2.8 12.1 2.8 11.6V4.4Z" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/>', s
    ),
    navReports: (s = 15) => svg(
      '<rect x="2.6" y="2.2" width="10.8" height="11.6" rx="2" stroke="currentColor" stroke-width="1.3"/>' +
      '<path d="M5.2 5.6H10.8M5.2 8.2H10.8M5.2 10.8H8.6" stroke="currentColor" stroke-width="1.25" stroke-linecap="round"/>', s
    ),
    navProfiler: (s = 15) => svg(
      '<path d="M2.7 11.2A5.8 5.8 0 1 1 13.3 11.2" stroke="currentColor" stroke-width="1.35" stroke-linecap="round"/>' +
      '<path d="M8 9.4L10.9 5.9" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>' +
      '<circle cx="8" cy="9.6" r="1.2" fill="currentColor"/>', s
    ),

    // Inspector Tabs
    inspFile: (s = 15) => svg(
      '<path d="M4 2.2H9.3L12.4 5.3V12.8C12.4 13.35 11.95 13.8 11.4 13.8H4C3.45 13.8 3 13.35 3 12.8V3.2C3 2.65 3.45 2.2 4 2.2Z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/>' +
      '<path d="M9.1 2.3V5.5H12.3" stroke="currentColor" stroke-width="1.25" stroke-linejoin="round"/>', s
    ),
    inspSymbols: (s = 15) => svg(
      '<path d="M8 2.1L13.1 5V11L8 13.9L2.9 11V5L8 2.1Z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/>' +
      '<path d="M8 8V13.8M8 8L13 5.1M8 8L3 5.1" stroke="currentColor" stroke-width="1.2"/>', s
    ),
    inspToolchain: (s = 15) => svg(
      '<path d="M2.5 4.8H13.5M2.5 8H13.5M2.5 11.2H13.5" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/>' +
      '<circle cx="5.5" cy="4.8" r="1.5" fill="var(--bg-sidebar-solid)" stroke="currentColor" stroke-width="1.3"/>' +
      '<circle cx="10.5" cy="8" r="1.5" fill="var(--bg-sidebar-solid)" stroke="currentColor" stroke-width="1.3"/>' +
      '<circle cx="6.8" cy="11.2" r="1.5" fill="var(--bg-sidebar-solid)" stroke="currentColor" stroke-width="1.3"/>', s
    ),

    // Jump Bar & Editor Actions
    chevronLeft: (s = 13) => svg('<path d="M10 3.5L5.5 8L10 12.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>', s),
    chevronRight: (s = 13) => svg('<path d="M6 3.5L10.5 8L6 12.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>', s),
    chevronDown: (s = 12) => svg('<path d="M3.8 6L8 10.2L12.2 6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>', s),
    grid2x2: (s = 13) => svg(
      '<rect x="2.2" y="2.2" width="4.6" height="4.6" rx="1" stroke="currentColor" stroke-width="1.25"/>' +
      '<rect x="9.2" y="2.2" width="4.6" height="4.6" rx="1" stroke="currentColor" stroke-width="1.25"/>' +
      '<rect x="2.2" y="9.2" width="4.6" height="4.6" rx="1" stroke="currentColor" stroke-width="1.25"/>' +
      '<rect x="9.2" y="9.2" width="4.6" height="4.6" rx="1" stroke="currentColor" stroke-width="1.25"/>', s
    ),
    save: (s = 14) => svg(
      '<path d="M3 2.8C3 2.35 3.35 2 3.8 2H10.6L13.5 4.9V12.7C13.5 13.15 13.15 13.5 12.7 13.5H3.8C3.35 13.5 3 13.15 3 12.7V2.8Z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/>' +
      '<path d="M5.4 2.2V5.6H10.2V2.2" stroke="currentColor" stroke-width="1.2"/>' +
      '<rect x="5.2" y="8.6" width="5.6" height="4.8" rx="0.7" stroke="currentColor" stroke-width="1.2"/>', s
    ),
    minimap: (s = 14) => svg(
      '<rect x="2" y="2.5" width="12" height="11" rx="1.8" stroke="currentColor" stroke-width="1.3"/>' +
      '<path d="M9.8 2.8V13.2" stroke="currentColor" stroke-width="1.2"/>' +
      '<path d="M11.2 5H12.5M11.2 7H12.5M11.2 9H12.2" stroke="currentColor" stroke-width="1.15" stroke-linecap="round"/>', s
    ),
    tableView: (s = 14) => svg(
      '<rect x="2" y="2.6" width="12" height="10.8" rx="1.8" stroke="currentColor" stroke-width="1.3"/>' +
      '<path d="M2.2 6H13.8M2.2 9.6H13.8M6.6 6V13.2" stroke="currentColor" stroke-width="1.2"/>', s
    ),

    // Debug Controls (Authentic Xcode Debug Bar)
    debugRun: (s = 14) => svg(
      '<circle cx="8" cy="8.7" r="3.4" stroke="currentColor" stroke-width="1.3"/>' +
      '<path d="M6.3 5.5C6.3 4.3 7.1 3.4 8 3.4C8.9 3.4 9.7 4.3 9.7 5.5" stroke="currentColor" stroke-width="1.25"/>' +
      '<path d="M2.6 6.8L4.7 7.6M2.4 9.5H4.5M3.1 12.1L5.1 10.9M13.4 6.8L11.3 7.6M13.6 9.5H11.5M12.9 12.1L10.9 10.9" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>', s
    ),
    dbgContinue: (s = 14) => svg(
      '<line x1="3.4" y1="3.2" x2="3.4" y2="12.8" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>' +
      '<path d="M6 3.5L13 8L6 12.5V3.5Z" fill="currentColor"/>', s
    ),
    dbgPause: (s = 14) => svg(
      '<rect x="3.8" y="3" width="2.8" height="10" rx="0.9" fill="currentColor"/>' +
      '<rect x="9.4" y="3" width="2.8" height="10" rx="0.9" fill="currentColor"/>', s
    ),
    dbgStepOver: (s = 15) => svg(
      '<path d="M3 10.2C3 6.8 5.4 4.2 8.2 4.2C10.5 4.2 12.1 5.6 12.6 7.8" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>' +
      '<path d="M10.4 6.7L12.7 8.3L14 5.9" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/>' +
      '<circle cx="8" cy="11.6" r="1.5" fill="currentColor"/>', s
    ),
    dbgStepInto: (s = 15) => svg(
      '<path d="M8 2.6V9.2" stroke="currentColor" stroke-width="1.45" stroke-linecap="round"/>' +
      '<path d="M5.4 6.8L8 9.5L10.6 6.8" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/>' +
      '<circle cx="8" cy="12.5" r="1.5" fill="currentColor"/>', s
    ),
    dbgStepOut: (s = 15) => svg(
      '<path d="M8 9.5V2.9" stroke="currentColor" stroke-width="1.45" stroke-linecap="round"/>' +
      '<path d="M5.4 5.5L8 2.8L10.6 5.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/>' +
      '<circle cx="8" cy="12.5" r="1.5" fill="currentColor"/>', s
    ),
    trash: (s = 13) => svg(
      '<path d="M3 4.4H13M5.8 4.4V3.1C5.8 2.7 6.1 2.4 6.5 2.4H9.5C9.9 2.4 10.2 2.7 10.2 3.1V4.4M4.3 4.4L4.9 12.6C4.95 13.15 5.4 13.6 5.95 13.6H10.05C10.6 13.6 11.05 13.15 11.1 12.6L11.7 4.4" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/>', s
    ),
    plus: (s = 14) => svg(
      '<path d="M8 3.2V12.8M3.2 8H12.8" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>', s
    ),
    close: (s = 12) => svg(
      '<path d="M4 4L12 12M12 4L4 12" stroke="currentColor" stroke-width="1.55" stroke-linecap="round"/>', s
    ),
    refresh: (s = 13) => svg(
      '<path d="M13 8A5 5 0 1 1 11.4 4.3" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>' +
      '<path d="M11.6 2.3V4.8H9.1" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/>', s
    ),
    copy: (s = 13) => svg(
      '<rect x="5.4" y="5.4" width="8" height="8" rx="1.5" stroke="currentColor" stroke-width="1.3"/>' +
      '<path d="M10.4 5.4V3.6C10.4 2.95 9.85 2.4 9.2 2.4H3.6C2.95 2.4 2.4 2.95 2.4 3.6V9.2C2.4 9.85 2.95 10.4 3.6 10.4H5.4" stroke="currentColor" stroke-width="1.3"/>', s
    ),
    check: (s = 13) => svg(
      '<path d="M3.2 8.3L6.5 11.6L13 4.8" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>', s
    ),
    errCircle: (s = 12) => svg(
      '<circle cx="8" cy="8" r="6" fill="currentColor" fill-opacity="0.2" stroke="currentColor" stroke-width="1.3"/>' +
      '<path d="M5.8 5.8L10.2 10.2M10.2 5.8L5.8 10.2" stroke="currentColor" stroke-width="1.35" stroke-linecap="round"/>', s
    ),
    warnTri: (s = 12) => svg(
      '<path d="M7.3 2.8C7.6 2.25 8.4 2.25 8.7 2.8L13.6 11.7C13.9 12.25 13.5 12.9 12.9 12.9H3.1C2.5 12.9 2.1 12.25 2.4 11.7L7.3 2.8Z" fill="currentColor" fill-opacity="0.2" stroke="currentColor" stroke-width="1.25" stroke-linejoin="round"/>' +
      '<path d="M8 6.1V8.8" stroke="currentColor" stroke-width="1.35" stroke-linecap="round"/>' +
      '<circle cx="8" cy="10.8" r="0.7" fill="currentColor"/>', s
    ),

    // Tree File & Folder Icons (1:1 Xcode 26.6)
    treeFolderGroup: (s = 15) => svg(
      '<path d="M1.8 4.6C1.8 3.85 2.4 3.25 3.15 3.25H6.05L7.35 4.55H12.85C13.6 4.55 14.2 5.15 14.2 5.9V11.65C14.2 12.4 13.6 13 12.85 13H3.15C2.4 13 1.8 12.4 1.8 11.65V4.6Z" fill="currentColor" fill-opacity="0.24" stroke="currentColor" stroke-width="1.25" stroke-linejoin="round"/>', s
    ),
    treeFolderBlue: (s = 15) => svg(
      '<path d="M1.8 4.6C1.8 3.85 2.4 3.25 3.15 3.25H6.05L7.35 4.55H12.85C13.6 4.55 14.2 5.15 14.2 5.9V11.65C14.2 12.4 13.6 13 12.85 13H3.15C2.4 13 1.8 12.4 1.8 11.65V4.6Z" fill="currentColor" fill-opacity="0.88" stroke="currentColor" stroke-width="1" stroke-linejoin="round"/>', s
    ),
    treeBook: (s = 15) => svg(
      '<path d="M2.2 3.8C4.4 3.5 6.4 3.9 8 5C9.6 3.9 11.6 3.5 13.8 3.8V12.2C11.6 11.9 9.6 12.3 8 13.4C6.4 12.3 4.4 11.9 2.2 12.2V3.8Z" stroke="currentColor" stroke-width="1.25" stroke-linejoin="round"/>' +
      '<path d="M8 5V13.2" stroke="currentColor" stroke-width="1.2"/>', s
    ),
    treeAssets: (s = 15) => svg(
      '<rect x="2" y="2.8" width="12" height="10.4" rx="2" fill="currentColor" fill-opacity="0.18" stroke="currentColor" stroke-width="1.25"/>' +
      '<circle cx="5.5" cy="6.1" r="1.15" fill="currentColor"/>' +
      '<path d="M2.5 11.4L5.9 8.2L8.4 10.5L10.6 8.6L13.5 11.4" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"/>', s
    ),
    treeGears: (s = 15) => svg(
      '<circle cx="6.1" cy="6.4" r="2.2" stroke="currentColor" stroke-width="1.25"/>' +
      '<circle cx="10.5" cy="10.3" r="1.8" stroke="currentColor" stroke-width="1.2"/>' +
      '<path d="M6.1 3.1V4M6.1 8.8V9.7M2.8 6.4H3.7M8.5 6.4H9.4M10.5 7.6V8.3M10.5 12.3V13M7.8 10.3H8.5M12.5 10.3H13.2" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>', s
    ),
    treeStoryboard: (s = 15) => svg(
      '<rect x="2" y="3" width="5.2" height="10" rx="1.2" stroke="currentColor" stroke-width="1.25"/>' +
      '<rect x="8.8" y="3" width="5.2" height="10" rx="1.2" stroke="currentColor" stroke-width="1.25"/>' +
      '<path d="M7.2 8H8.8" stroke="currentColor" stroke-width="1.25"/>', s
    ),
    treePlist: (s = 15) => svg(
      '<rect x="2.6" y="2.2" width="10.8" height="11.6" rx="1.8" stroke="currentColor" stroke-width="1.25"/>' +
      '<path d="M5.1 5.5H10.9M5.1 8H10.9M5.1 10.5H8.8" stroke="currentColor" stroke-width="1.25" stroke-linecap="round"/>', s
    ),
    treeFramework: (s = 15) => svg(
      '<path d="M2.6 5.2H13.4V12.2C13.4 12.75 12.95 13.2 12.4 13.2H3.6C3.05 13.2 2.6 12.75 2.6 12.2V5.2Z" stroke="currentColor" stroke-width="1.25" stroke-linejoin="round"/>' +
      '<path d="M5.6 5.2V3.8C5.6 3.25 6.05 2.8 6.6 2.8H9.4C9.95 2.8 10.4 3.25 10.4 3.8V5.2" stroke="currentColor" stroke-width="1.25"/>' +
      '<path d="M2.6 8.3H13.4" stroke="currentColor" stroke-width="1.15"/>', s
    ),
    treeProduct: (s = 15) => svg(
      '<path d="M8 2L13.2 4.9V11.1L8 14L2.8 11.1V4.9L8 2Z" fill="currentColor" fill-opacity="0.16" stroke="currentColor" stroke-width="1.25" stroke-linejoin="round"/>' +
      '<path d="M8 8V13.8M8 8L13 5.1M8 8L3 5.1" stroke="currentColor" stroke-width="1.15"/>', s
    ),
    treeDoc: (s = 15) => svg(
      '<path d="M4 2.2H9.3L12.4 5.3V12.8C12.4 13.35 11.95 13.8 11.4 13.8H4C3.45 13.8 3 13.35 3 12.8V3.2C3 2.65 3.45 2.2 4 2.2Z" stroke="currentColor" stroke-width="1.25" stroke-linejoin="round"/>' +
      '<path d="M9.1 2.3V5.5H12.3" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/>', s
    ),
  };

  function renderFileIcon(badge, size = 15) {
    switch (badge) {
      case 'xcodeproj':
      case 'xcworkspace':
        return `<span class="file-glyph g-xcodeproj">${ICONS.blueprint(size)}</span>`;
      case 'objc':
        return `<span class="file-glyph letter-glyph g-objc">m</span>`;
      case 'objcpp':
        return `<span class="file-glyph letter-glyph g-objcpp" style="font-size:10.5px">mm</span>`;
      case 'header':
        return `<span class="file-glyph letter-glyph g-header">h</span>`;
      case 'metal':
        return `<span class="file-glyph letter-glyph g-metal">M</span>`;
      case 'swift':
        return `<span class="file-glyph letter-glyph g-swift">S</span>`;
      case 'cpp':
        return `<span class="file-glyph letter-glyph g-cpp">c</span>`;
      case 'group':
        return `<span class="file-glyph g-group">${ICONS.treeFolderGroup(size)}</span>`;
      case 'folder_ref':
        return `<span class="file-glyph g-folder_ref">${ICONS.treeFolderBlue(size)}</span>`;
      case 'xcassets':
      case 'image':
        return `<span class="file-glyph g-xcassets">${ICONS.treeAssets(size)}</span>`;
      case 'storyboard':
        return `<span class="file-glyph g-storyboard">${ICONS.treeStoryboard(size)}</span>`;
      case 'plist':
        return `<span class="file-glyph g-plist">${ICONS.treePlist(size)}</span>`;
      case 'xcconfig':
        return `<span class="file-glyph g-xcconfig">${ICONS.treeGears(size)}</span>`;
      case 'doc':
        return `<span class="file-glyph g-doc">${ICONS.treeBook(size)}</span>`;
      case 'framework':
        return `<span class="file-glyph g-framework">${ICONS.treeFramework(size)}</span>`;
      case 'product':
        return `<span class="file-glyph g-product">${ICONS.treeProduct(size)}</span>`;
      case 'mesh':
        return `<span class="file-glyph g-mesh">${ICONS.inspSymbols(size)}</span>`;
      case 'profiler':
        return `<span class="file-glyph g-profiler">${ICONS.navProfiler(size)}</span>`;
      default:
        return `<span class="file-glyph g-file">${ICONS.treeDoc(size)}</span>`;
    }
  }

  global.XC_ICONS = ICONS;
  global.renderFileIcon = renderFileIcon;
})(window);
