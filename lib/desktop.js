// What a browser gives a page for free and an embedded window doesn't: back, reload, find,
// zoom, and a way to ask "is anything unsaved?". desktop.py runs this on every page load, so no
// template knows the window exists and an ordinary browser never receives it.
(function () {
  if (window.jobsearchDesktop) return;
  const mac = /Mac/.test(navigator.platform);

  // ── zoom ──────────────────────────────────────────────────────────────────────────────
  const ZOOM_KEY = 'desktopZoom';
  let level = parseFloat(localStorage.getItem(ZOOM_KEY)) || 1;
  const applyZoom = () => { document.documentElement.style.zoom = level === 1 ? '' : level; };
  applyZoom();
  function zoom(step) {
    level = step === 0 ? 1 : Math.min(2, Math.max(0.5, Math.round((level + step * 0.1) * 10) / 10));
    localStorage.setItem(ZOOM_KEY, level);
    applyZoom();
  }

  // ── find ──────────────────────────────────────────────────────────────────────────────
  // Not window.find(): that moves the selection (and focus) out of the box being typed in, and
  // can match the box's own text. This walks the visible text and paints matches with the
  // Highlight API, which changes no markup, so it can't disturb the page's own scripts.
  let bar, box, count, ranges = [], at = -1;
  const canPaint = typeof Highlight === 'function' && window.CSS && CSS.highlights;

  function buildBar() {
    const style = document.createElement('style');
    style.textContent = '::highlight(desk-find){background:#ffe066;color:#000}'
      + '::highlight(desk-find-now){background:#ff922b;color:#000}'
      + '@media print{#desk-find{display:none!important}}';
    document.head.appendChild(style);
    bar = document.createElement('div');
    bar.id = 'desk-find';
    bar.className = 'd-none bg-body border rounded shadow p-2 d-flex align-items-center gap-2';
    // Above Bootstrap's modals and offcanvas (1055), or it would open behind the preview.
    bar.style.cssText = 'position:fixed;top:.75rem;right:1.25rem;z-index:2000';
    bar.innerHTML = '<input type="text" class="form-control form-control-sm" style="width:16rem"'
      + ' placeholder="Find on this page" aria-label="Find on this page">'
      + '<span class="small text-body-secondary text-nowrap" aria-live="polite"></span>'
      + '<button type="button" class="btn-close" aria-label="Close find"></button>';
    document.body.appendChild(bar);
    box = bar.querySelector('input');
    count = bar.querySelector('span');
    box.addEventListener('input', () => search(true));
    box.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); step(e.shiftKey ? -1 : 1); }
    });
    // Bootstrap's focus trap would pull focus back into an open modal or preview.
    bar.addEventListener('focusin', (e) => e.stopPropagation());
    bar.querySelector('button').addEventListener('click', closeFind);
  }

  function search(fromTop) {
    ranges = [];
    const want = box.value.toLowerCase();
    if (want) {
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      for (let n = walker.nextNode(); n; n = walker.nextNode()) {
        const text = n.data.toLowerCase();
        let i = text.indexOf(want);
        if (i < 0 || bar.contains(n)) continue;
        const el = n.parentElement;
        // Hidden tabs, closed panels, <script>: matches nobody could be scrolled to.
        if (!el || !el.getClientRects().length
            || getComputedStyle(el).visibility === 'hidden') continue;
        for (; i >= 0; i = text.indexOf(want, i + want.length)) {
          const r = document.createRange();
          r.setStart(n, i); r.setEnd(n, i + want.length);
          ranges.push(r);
        }
      }
    }
    if (fromTop) at = ranges.length ? 0 : -1;
    paint();
  }

  function paint() {
    count.textContent = !box.value ? '' : ranges.length ? `${at + 1} of ${ranges.length}` : 'No matches';
    if (canPaint) {
      CSS.highlights.set('desk-find', new Highlight(...ranges));
      CSS.highlights.set('desk-find-now', new Highlight(...(ranges[at] ? [ranges[at]] : [])));
      CSS.highlights.get('desk-find-now').priority = 1;
    }
    if (ranges[at]) ranges[at].startContainer.parentElement.scrollIntoView({block: 'center'});
  }

  function step(by) {
    const was = at;
    search(false);                        // the page may have re-rendered since (a preview)
    if (!ranges.length) { at = -1; paint(); return; }
    at = (was + by + ranges.length) % ranges.length;
    paint();
  }

  function openFind() {
    if (!bar) buildBar();
    bar.classList.remove('d-none');
    box.focus(); box.select();
    if (box.value) search(true);
  }
  function closeFind() {
    if (!bar) return;
    bar.classList.add('d-none');
    if (canPaint) { CSS.highlights.delete('desk-find'); CSS.highlights.delete('desk-find-now'); }
  }

  // ── unsaved changes ───────────────────────────────────────────────────────────────────
  // Asks the PAGE, by firing the event a browser fires on leaving and seeing whether anything
  // objected, so the page's own check is the only definition of "unsaved". Null means clean;
  // otherwise the names of the settings tabs holding changes, if the page has tabs.
  function unsaved() {
    const e = new Event('beforeunload', {cancelable: true});
    window.dispatchEvent(e);
    if (!e.defaultPrevented) return null;
    return [...document.querySelectorAll('[data-unsaved]')].map((b) => b.dataset.unsaved);
  }

  window.jobsearchDesktop = {
    back: () => history.back(), forward: () => history.forward(),
    reload: () => location.reload(), find: openFind, zoom, unsaved,
  };

  // Capture, so Escape closes the find bar before an open modal or preview takes it.
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && bar && !bar.classList.contains('d-none')) {
      closeFind(); e.preventDefault(); e.stopPropagation(); return;
    }
    const main = mac ? (e.metaKey && !e.ctrlKey) : (e.ctrlKey && !e.metaKey);
    const api = window.jobsearchDesktop;
    let act = null;
    if (main && !e.altKey) {
      act = {f: api.find, r: api.reload, '=': () => zoom(1), '+': () => zoom(1),
             '-': () => zoom(-1), '0': () => zoom(0),
             ...(mac ? {'[': api.back, ']': api.forward} : {})}[e.key.toLowerCase()];
    } else if (!mac && e.altKey && !e.ctrlKey && !e.metaKey) {
      act = {ArrowLeft: api.back, ArrowRight: api.forward}[e.key];
    }
    if (act) { e.preventDefault(); e.stopPropagation(); act(); }
  }, true);
})();
