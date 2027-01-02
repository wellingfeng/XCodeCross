/* XCodeCross — Shared macOS control behaviors (non-destructive progressive layer) */
(function () {
  'use strict';
  if (window.__XCMacControlsReady) return;
  window.__XCMacControlsReady = true;

  // Brief emphasis on scrollbars during active scrolling (macOS overlay feedback).
  const scrollTimers = new WeakMap();
  document.addEventListener('scroll', (ev) => {
    const t = ev.target && ev.target.nodeType === 1 ? ev.target : document.documentElement;
    if (!t || !t.classList) return;
    t.classList.add('xc-scrolling');
    if (scrollTimers.has(t)) clearTimeout(scrollTimers.get(t));
    scrollTimers.set(t, setTimeout(() => {
      t.classList.remove('xc-scrolling');
      scrollTimers.delete(t);
    }, 700));
  }, true);

  // Dismiss topmost input sheet on Escape without also closing the underlying drawer/overlay.
  window.addEventListener('keydown', (ev) => {
    if (ev.key !== 'Escape') return;
    const m = document.getElementById('input-modal');
    if (m && m.classList.contains('open')) {
      ev.preventDefault();
      ev.stopImmediatePropagation();
      const btn = document.getElementById('btn-input-cancel');
      if (btn) btn.click();
      else m.classList.remove('open');
    }
  }, true);

  // Vertical mouse wheel scrolls an overflowing compact sub-tab strip horizontally (macOS tab strip feel).
  document.addEventListener('wheel', (ev) => {
    if (!ev.target || !ev.target.closest) return;
    const bar = ev.target.closest('.xcp-subbar-tight');
    if (!bar || bar.scrollWidth <= bar.clientWidth) return;
    if (Math.abs(ev.deltaY) <= Math.abs(ev.deltaX)) return;
    const before = bar.scrollLeft;
    bar.scrollLeft += ev.deltaY;
    if (bar.scrollLeft !== before) ev.preventDefault();
  }, { capture: true, passive: false });
})();
