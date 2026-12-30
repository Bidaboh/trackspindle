/* Page orientation only. No action, form value or selected row is replayed. */
(() => {
  'use strict';
  const bar = document.getElementById('way');
  if (!bar) return;
  const main = bar.closest('main');
  const {scope, source, route, label, page} = bar.dataset;
  const related = bar.querySelector('.way-related .way-list');
  const native = main.querySelector('a[data-way-native]');
  const here = new URL(location.href);
  if (native) bar.classList.add('has-return');
  function syncRelated() {
    if (!related) return;
    // Preserve static links and their native disclosure. Reuse the exact
    // focused link if still authorized, otherwise return focus to Related.
    const fixed=new Set([...related.querySelectorAll('a:not([data-way-copy])')].map(a=>a.href));
    const pending=new Map();
    for (const source of main.querySelectorAll('a[data-way-related]')) {
      if (source.origin===location.origin && !fixed.has(source.href) && !pending.has(source.href))
        pending.set(source.href,source.dataset.wayRelated);
    }
    for (const copy of related.querySelectorAll('a[data-way-copy]')) {
      if (!pending.has(copy.href)) {
        if (document.activeElement===copy)
          related.closest('details').querySelector('summary').focus({preventScroll:true});
        copy.remove();
      } else {
        if (copy.textContent!==pending.get(copy.href)) copy.textContent=pending.get(copy.href);
        pending.delete(copy.href);
      }
    }
    for (const [href,text] of [...pending].reverse()) {
      const link=document.createElement('a');
      link.dataset.wayCopy='';
      link.href=href;
      link.textContent=text;
      related.prepend(link);
    }
  }
  syncRelated();
  document.addEventListener('htmx:afterSwap',syncRelated);
  if (!scope) return;

  // Only page routes, never logout, downloads, live fragments or action URLs.
  const uuid = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}';
  const routes = [
    '(?:workers|queue|catalog|reviews|artists|album-groups|albums|duplicates|publication|database|system|statistics|settings|about|accounts)',
    'queue/(?:ID|bulk-retry/(?:history|ID))',
    'metadata/requests(?:/ID|/new(?:/[a-z_-]+/ID)?)?',
    'metadata/facts/[a-z_-]+/(?:ID|[0-9]+)',
    'catalog/(?:ID|permanent(?:/changes/[0-9]+/matches)?)',
    'reviews/(?:ID(?:/manual)?|group/ID)',
    '(?:artists|album-groups)/ID(?:/merge)?',
    'albums/(?:local/new|ID(?:/tracklist|/sources|/artwork-review|/copy(?:/ID)?)?)',
    'tracks/ID/local-links', 'duplicates/ID', 'settings/naming/[a-z_-]+'
  ];
  const allowed = new RegExp('^/(?:(' + routes.join('|').replaceAll('ID', uuid) + ')/)?$');
  function internal(value) {
    if (typeof value !== 'string' || !/^\/(?!\/)/.test(value)) return null;
    try {
      const url = new URL(value, location.origin);
      if (url.origin === location.origin && allowed.test(url.pathname)) return url;
    } catch (_) {}
    return null;
  }

  // One per-tab handoff, consumed once. The browser entry holds only a random
  // key. A global destination starts a new journey. No shared last-page URL.
  const key = 'trackspindle.navigation.v1';
  const expiry = 30 * 60 * 1000;
  let trail = [], focus = '', pending = null;
  const id = history.state?.wayKey || Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
  try {
    const saved = JSON.parse(sessionStorage.getItem(key) || 'null');
    sessionStorage.removeItem(key);
    if (!bar.hasAttribute('data-expired') && saved?.scope === scope && Date.now() - saved.time < expiry && Array.isArray(saved.trail)) {
      const index = saved.trail.findIndex(step => step?.id === id);
      if (index >= 0) {
        trail = saved.trail.slice(0, index);
        focus = saved.trail[index].row;
      } else if (saved.to === here.pathname && Date.now() - saved.time < 60000 &&
                 performance.getEntriesByType('navigation')[0]?.type === 'navigate') {
        trail = saved.trail;
        focus = saved.focus;
      }
    }
    history.replaceState({...history.state, wayKey:id}, '');
  } catch (_) { trail = []; }
  trail = trail.filter(step => internal(step?.url) && typeof step.name === 'string');
  const state = here.searchParams.get('state');
  const parts = [label];
  const tabs = {tracks:'Tracks', identity:'Identity', recordings:'Recordings',
    publication:'Publication', artwork:'Artwork', jobs:'Jobs', outcomes:'Outcomes',
    history:'History', storage:'Storage', archives:'Archives', providers:'Providers'};
  const tab = here.searchParams.get('tab');
  if (Object.hasOwn(tabs, tab)) parts.push(tabs[tab]);
  if (/^(failed|blocked|pending|queued|running|review|approved|cancelled|succeeded)$/.test(state))
    parts.push(state[0].toUpperCase() + state.slice(1));
  if (route === 'reviews' && here.searchParams.get('group') === 'folder') parts.push('By folder');
  if (route === 'catalog' && here.searchParams.has('track')) parts.push('Track locations');
  if (here.searchParams.get('q')) parts.push('Filtered');
  if (Number(page) > 1) parts.push('Page ' + page);
  const name = parts.join(' · ');
  const local = internal(source);
  function current(row = '') {
    if (!local) return null;
    const url = new URL(local);
    if (/^#(?:file-|job-|setting-|album-|rd-)[\w-]+$/.test(location.hash))
      url.hash = location.hash;
    return {id, name, url:url.pathname + url.search + url.hash, row};
  }

  function remember(next, to = '', row = '') {
    try {
      sessionStorage.setItem(key, JSON.stringify({scope, time:Date.now(), trail:next, to, focus:row}));
    } catch (_) { /* Native page links still work with storage disabled. */ }
  }
  function checkpoint() {
    const thisPage = current();
    if (trail.length && thisPage) remember([...trail, thisPage]);
  }
  checkpoint();
  addEventListener('pageshow', event => {
    pending = null;
    if (event.persisted) {
      try {
        const saved = JSON.parse(sessionStorage.getItem(key) || 'null');
        if (saved?.scope === scope && Date.now() - saved.time < expiry)
          restoreRow(saved.trail.find(item => item.id === id)?.row);
      } catch (_) {}
      checkpoint();
    }
  });
  addEventListener('pagehide', () => {
    if (pending) remember(pending.trail, pending.to, pending.row);
    pending = null;
  });
  function setReturn(a, index, prefix) {
    const item = trail[index];
    const destination = internal(item.url);
    a.href = destination.href;
    a.textContent = prefix + item.name;
    a.dataset.wayIndex = String(index);
  }
  if (trail.length) {
    const area = bar.querySelector('[data-way-return]');
    const back = area.querySelector('a');
    bar.classList.add('has-return');
    area.hidden = false;
    setReturn(back, trail.length - 1, '← Back to ');
    // Prefer the server's validated listing URL, including signed cursor and
    // review focus fragment, when it points to the same parent listing.
    if (native && native.origin === location.origin && native.pathname === back.pathname &&
        native.search && !native.hasAttribute('data-way-detail')) back.href = native.href;
    if (native?.dataset.wayAnchor && native.pathname === back.pathname && !back.hash)
      back.hash = native.dataset.wayAnchor;
    if (native && native.pathname === back.pathname)
      native.hidden = true;
    if (trail.length > 1) {
      area.querySelector('details').hidden = false;
      trail.forEach((step, index) => {
        const a = document.createElement('a');
        setReturn(a, index, (index + 1) + '. ');
        area.querySelector('.way-list').append(a);
      });
    }
  }

  const rowSelector = '[data-way-row],[data-library-row],[data-job],[data-metadata-row],tbody[id^="case-"]';
  function rowKey(node) {
    if (!node) return '';
    const value = node.dataset.wayRow || node.dataset.libraryRow || node.dataset.job ||
      node.dataset.metadataRow || node.id;
    return /^[\w-]{1,96}$/.test(value || '') ? value : '';
  }
  function originRow(a) {
    const row = a.closest('tr');
    const extra = row?.matches('[data-library-context],[data-metadata-expanded],[data-queue-extra],.ri-extra');
    const owner = extra ? row.previousElementSibling?.closest(rowSelector) : a.closest(rowSelector);
    const key = rowKey(owner);
    if (!key) return '';
    // No URLs, names, edited values or button actions in the focus hint.
    return {key, extra:!!extra, link:[...owner.querySelectorAll('a[href]')].indexOf(a)};
  }
  function restoreRow(hint) {
    if (!hint) return;
    requestAnimationFrame(() => {
      if (document.querySelector('dialog[open]') ||
          document.activeElement?.matches('input,textarea,select,[contenteditable]')) return;
      const key = typeof hint === 'string' ? hint : hint.key;
      const row = [...main.querySelectorAll(rowSelector)].find(el => rowKey(el) === key && el.getClientRects().length);
      const access = window.TrackAccess;
      const note = bar.querySelector('[data-way-message]');
      if (!row) {
        note.hidden = false;
        note.textContent = 'The original record is no longer on this page. Showing the current results.';
        access?.heading();
        return;
      }
      note.hidden = true;
      row.scrollIntoView({block:'center', behavior:'instant'});
      if (access) {
        const disclosure = row.querySelector('[data-library-toggle],[data-queue-expand],[data-metadata-toggle],[data-more],[data-at-toggle],details[data-at-detail] > summary');
        const link = row.querySelectorAll('a[href]')[hint.link];
        access.focus(hint.extra ? disclosure : link) ||
          access.focus(access.first('a[href]:not([data-play])', row)) ||
          access.focus(disclosure) || access.focus(row);
      }
      row.classList.add('way-origin');
      setTimeout(() => row.classList.remove('way-origin'), 2600);
    });
  }
  restoreRow(focus);

  function prepare(url, anchor) {
    if (url.origin !== here.origin || !allowed.test(url.pathname)) return;
    const to = url.pathname;
    if (anchor?.hasAttribute('data-way-home')) {
      pending = {trail:[], to};
      return;
    }
    let index = anchor?.dataset.wayIndex;
    if (index === undefined) {
      // Following a native parent link (including an inbox shortcut) unwinds
      // the existing route instead of adding a loop to it.
      index = trail.map(step => {
        const previous = internal(step.url);
        return previous.pathname === to && (anchor === native || previous.search === url.search);
      }).lastIndexOf(true);
    }
    if (index >= 0 && trail[index]) {
      const target = route === 'review' && to === '/reviews/' && native?.hash.startsWith('#case-')
        && native.hash.slice(1) !== trail[index].row?.key
        ? native.hash.slice(1) : trail[index].row;
      pending = {trail:trail.slice(0, index), to, row:target};
    } else if ((to === here.pathname && !(route === 'catalog' &&
               url.searchParams.get('track') && url.searchParams.get('track') !== here.searchParams.get('track'))) ||
               anchor?.hasAttribute('data-review')) {
      pending = {trail, to};
    } else {
      const step = current(anchor ? originRow(anchor) : '');
      if (step) pending = {trail:[...trail, step], to};
    }
  }
  document.addEventListener('click', event => {
    pending = null;
    const a = event.target.closest('a[href]');
    if (!a || !main.contains(a) || event.defaultPrevented || event.button !== 0 ||
        event.ctrlKey || event.metaKey || event.shiftKey || event.altKey ||
        a.hasAttribute('download') || (a.target && a.target !== '_self')) return;
    if (a.pathname === here.pathname && a.search === here.search && a.hash) return;
    prepare(new URL(a.href), a);
  });
  document.addEventListener('submit', event => {
    pending = null;
    const form = event.target;
    if (!event.defaultPrevented && main.contains(form) && form.method === 'get' && !form.target)
      prepare(new URL(form.action), null);
  });
})();
