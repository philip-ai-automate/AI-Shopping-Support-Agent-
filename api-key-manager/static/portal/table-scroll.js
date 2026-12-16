/* table-scroll.js (26 Nov 2026): a sideways slider for wide tables.
 *
 * A table that is wider than its box scrolls sideways, but the box's own
 * scroll bar sits under the last row, often thousands of pixels down, so
 * columns past the right edge look cut off and people have to scroll down,
 * slide, then scroll back up. This adds a slider with ◀ ▶ that sits at the
 * bottom of the SCREEN whenever any part of a wide table is in view, and
 * settles under the table once its last row is on screen.
 *
 * Which tables: any .table-wrap, and any box with overflow-x auto/scroll
 * that holds a table (e.g. All Contacts). It only shows when the columns
 * don't fit, and re-checks when the window or the table changes size (a
 * column added, shown or hidden, rows loaded). The slider is drawn by the
 * page, not the browser, so it shows on Macs and in browsers that hide scroll
 * bars. It is pinned with position:fixed rather than sticky, so cards with
 * overflow:hidden around the table can't stop it following the screen.
 * Tables inside a scrolling panel (a drawer or a pop-up) keep their own bar.
 *
 * Opt out: data-no-scrollbar on the scrolling box.
 */
(function () {
  if (window.__tableScroll) return;
  window.__tableScroll = true;

  var css = document.createElement('style');
  css.textContent =
    '.tsx-bar{display:flex;align-items:center;gap:8px;padding:6px 10px;box-sizing:border-box;' +
    'background:var(--card,#fff);border-top:1px solid var(--line,#e5e7eb)}' +
    '.tsx-bar.tsx-fixed{position:fixed;bottom:0;z-index:40;box-shadow:0 -4px 14px rgba(3,12,24,.10);' +
    'border:1px solid var(--line,#e5e7eb);border-bottom:0;border-radius:12px 12px 0 0}' +
    '.tsx-bar[hidden],.tsx-gap[hidden]{display:none}' +
    '.tsx-track{position:relative;flex:1;min-width:0;height:12px;border-radius:99px;background:rgba(3,12,24,.07);' +
    'cursor:pointer;touch-action:none}' +
    '.tsx-thumb{position:absolute;top:0;bottom:0;left:0;min-width:36px;border-radius:99px;background:#94a3b8;cursor:grab}' +
    '.tsx-thumb:hover,.tsx-track.drag .tsx-thumb{background:#64748b}' +
    '.tsx-track.drag .tsx-thumb{cursor:grabbing}' +
    '.tsx-thumb:focus-visible{outline:2px solid #2563eb;outline-offset:2px}' +
    '.tsx-btn{flex:0 0 auto;width:28px;height:24px;border:1px solid var(--line,#e5e7eb);border-radius:7px;' +
    'background:var(--card,#fff);color:var(--ink,#0B1D40);font-size:11px;line-height:1;cursor:pointer;padding:0}' +
    '.tsx-btn:disabled{opacity:.35;cursor:default}' +
    '.tsx-btn:not(:disabled):hover{background:#f1f5f9}' +
    '.tsx-hint{flex:0 0 auto;font-size:11px;color:var(--muted,#64748b);white-space:nowrap}' +
    '@media(max-width:640px){.tsx-hint{display:none}}' +
    '.tsx-on{scrollbar-width:none}' +
    '.tsx-on::-webkit-scrollbar{display:none}';
  document.head.appendChild(css);

  var all = [], n = 0;

  // Inside a drawer / pop-up / scrolling panel: leave the browser's own bar.
  function inScrollPanel(el) {
    for (var p = el.parentElement; p && p !== document.body && p !== document.documentElement; p = p.parentElement) {
      var cs = getComputedStyle(p);
      if (cs.position === 'fixed' || /(auto|scroll)/.test(cs.overflowY)) return true;
    }
    return false;
  }

  function setup(wrap) {
    if (wrap.__tsx) return;
    wrap.__tsx = true;
    if (wrap.hasAttribute('data-no-scrollbar') || inScrollPanel(wrap)) return;
    if (!wrap.id) wrap.id = 'tsx-table-' + (++n);

    var gap = document.createElement('div');       // keeps the page height steady while the bar is pinned
    gap.className = 'tsx-gap';
    gap.hidden = true;
    var bar = document.createElement('div');
    bar.className = 'tsx-bar';
    bar.hidden = true;
    bar.innerHTML =
      '<button type="button" class="tsx-btn" aria-label="Scroll the table left">◀</button>' +
      '<div class="tsx-track"><div class="tsx-thumb" tabindex="0" role="scrollbar" aria-orientation="horizontal"' +
      ' aria-controls="' + wrap.id + '" aria-label="Scroll the table sideways" aria-valuemin="0" aria-valuemax="100"></div></div>' +
      '<button type="button" class="tsx-btn" aria-label="Scroll the table right">▶</button>' +
      '<span class="tsx-hint"></span>';
    wrap.parentNode.insertBefore(gap, wrap.nextSibling);
    wrap.parentNode.insertBefore(bar, gap);

    var left = bar.children[0], track = bar.children[1], thumb = track.firstChild,
        right = bar.children[2], hint = bar.children[3];
    var over = false;

    function max() { return Math.max(0, wrap.scrollWidth - wrap.clientWidth); }
    function sizes() {
      var tw = track.clientWidth;
      var th = Math.min(tw, Math.max(36, Math.round(tw * wrap.clientWidth / Math.max(1, wrap.scrollWidth))));
      return { th: th, room: Math.max(0, tw - th) };
    }
    function paint() {
      if (!over) return;
      var s = sizes(), m = max();
      var x = m ? Math.round(wrap.scrollLeft / m * s.room) : 0;
      thumb.style.width = s.th + 'px';
      thumb.style.transform = 'translateX(' + x + 'px)';
      var pct = String(m ? Math.round(wrap.scrollLeft / m * 100) : 0);
      if (thumb.getAttribute('aria-valuenow') !== pct) thumb.setAttribute('aria-valuenow', pct);
      var l = wrap.scrollLeft <= 1, r = wrap.scrollLeft >= m - 1;
      if (left.disabled !== l) left.disabled = l;
      if (right.disabled !== r) right.disabled = r;
      var text = r ? 'End of table' : 'More columns →';
      if (hint.textContent !== text) hint.textContent = text;
    }
    // Pin the bar to the bottom of the screen while the table is in view but
    // its last row isn't; otherwise it sits right under the table.
    function place() {
      if (!over) return;
      var r = wrap.getBoundingClientRect(), vh = window.innerHeight || document.documentElement.clientHeight;
      var barH = bar.offsetHeight || 36;
      var pin = r.top < vh - barH - 40 && r.bottom > vh;
      if (pin) {
        if (!bar.classList.contains('tsx-fixed')) {
          gap.style.height = barH + 'px';
          gap.hidden = false;
          bar.classList.add('tsx-fixed');
        }
        var lft = Math.max(0, r.left), rgt = Math.min(document.documentElement.clientWidth, r.right);
        bar.style.left = lft + 'px';
        bar.style.width = Math.max(120, rgt - lft) + 'px';
      } else if (bar.classList.contains('tsx-fixed')) {
        bar.classList.remove('tsx-fixed');
        bar.style.left = bar.style.width = '';
        gap.hidden = true;
      }
      paint();
    }
    function update() {
      var o = max() > 2 && wrap.offsetParent !== null;
      if (o !== over) {
        over = o;
        bar.hidden = !o;
        wrap.classList.toggle('tsx-on', o);
        if (!o) { bar.classList.remove('tsx-fixed'); gap.hidden = true; }
      }
      place();
    }

    wrap.addEventListener('scroll', paint, { passive: true });

    function step(dir) {
      wrap.scrollBy({ left: dir * Math.max(200, wrap.clientWidth * 0.7), behavior: 'smooth' });
    }
    left.addEventListener('click', function () { step(-1); });
    right.addEventListener('click', function () { step(1); });

    // Drag the handle; press the track to jump there.
    var drag = null;
    function toScroll(px) {
      var s = sizes();
      wrap.scrollLeft = s.room ? Math.max(0, Math.min(1, px / s.room)) * max() : 0;
    }
    track.addEventListener('pointerdown', function (e) {
      if (e.button !== 0) return;
      e.preventDefault();
      var s = sizes(), rect = track.getBoundingClientRect();
      var thumbX = s.room && max() ? wrap.scrollLeft / max() * s.room : 0;
      var grab = e.target === thumb ? (e.clientX - rect.left - thumbX) : s.th / 2;
      if (e.target !== thumb) toScroll(e.clientX - rect.left - grab);
      drag = { rect: rect, grab: grab };
      track.classList.add('drag');
      try { track.setPointerCapture(e.pointerId); } catch (err) {}
      thumb.focus({ preventScroll: true });
    });
    track.addEventListener('pointermove', function (e) {
      if (drag) toScroll(e.clientX - drag.rect.left - drag.grab);
    });
    function end() { drag = null; track.classList.remove('drag'); }
    track.addEventListener('pointerup', end);
    track.addEventListener('pointercancel', end);

    thumb.addEventListener('keydown', function (e) {
      var k = e.key;
      if (k === 'ArrowRight' || k === 'ArrowLeft') wrap.scrollLeft += (k === 'ArrowRight' ? 1 : -1) * 80;
      else if (k === 'PageDown' || k === 'PageUp') step(k === 'PageDown' ? 1 : -1);
      else if (k === 'Home') wrap.scrollLeft = 0;
      else if (k === 'End') wrap.scrollLeft = max();
      else return;
      e.preventDefault();
    });

    if (window.ResizeObserver) {
      var ro = new ResizeObserver(later);
      ro.observe(wrap);
      if (wrap.firstElementChild) ro.observe(wrap.firstElementChild);
    }
    wrap.__tsxUpdate = update;
    all.push(wrap);
    update();
  }

  var queued = false;
  function later() {
    if (queued) return;
    queued = true;
    requestAnimationFrame(function () {
      queued = false;
      all = all.filter(function (w) { return document.body.contains(w); });
      all.forEach(function (w) { w.__tsxUpdate(); });
    });
  }

  function scan() {
    document.querySelectorAll('.table-wrap').forEach(setup);
    document.querySelectorAll('table').forEach(function (t) {
      // The nearest box (up to 3 levels up) that scrolls the table sideways.
      for (var p = t.parentElement, i = 0; p && i < 3 && p !== document.body; p = p.parentElement, i++) {
        if (p.__tsx) return;
        if (/(auto|scroll)/.test(getComputedStyle(p).overflowX)) { setup(p); return; }
      }
    });
  }
  function start() {
    scan();
    window.addEventListener('scroll', later, { passive: true });
    window.addEventListener('resize', later);
    // Tables or columns added later (a column added, rows loaded, a tab opened).
    var pending = false;
    new MutationObserver(function (list) {
      if (pending) return;
      for (var i = 0; i < list.length; i++) {
        var t = list[i].target;
        if (t.closest && !t.closest('.tsx-bar')) {
          pending = true;
          requestAnimationFrame(function () { pending = false; scan(); later(); });
          return;
        }
      }
    }).observe(document.body, { childList: true, subtree: true });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
