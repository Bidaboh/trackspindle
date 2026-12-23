/* Native controls retain their tab order. Jump targets are resolved at use
 * time because filters, tables and the player can change without navigation. */
(() => {
  'use strict';
  const main = document.getElementById('main-content');
  if (!main) return;
  const visible = node => Boolean(node?.isConnected && !node.matches(':disabled') &&
    node.getClientRects().length && !node.closest('[inert],[hidden]'));
  function focus(node) {
    if (!visible(node)) return false;
    if (!node.matches('a[href],button,input,textarea,select,summary,audio[controls],[tabindex]'))
      node.tabIndex = -1;
    if (node.matches('audio[controls]') && node.tabIndex < 0) node.tabIndex = 0;
    node.classList.add('ak-target');
    node.focus({preventScroll:true});
    if (document.activeElement !== node) return false;
    node.scrollIntoView({block:'nearest',inline:'nearest',behavior:'instant'});
    return true;
  }
  function heading() {
    focus(main.querySelector('h1')) || focus(main);
  }
  function announce(message) {
    const output = document.getElementById('ak-status');
    if (output.textContent !== message) output.textContent = message;
  }
  const first = (selector, root = main) => [...root.querySelectorAll(selector)].find(visible);
  const jump = document.getElementById('ak-jumps');
  const destinations = [
    ['Filters', '.rm-filter-toggle,form[class*="filters"] :is(input:not([type=hidden]),select)'],
    ['Record navigator','[data-ak-navigator] summary'],
    ['Results', 'table[data-live-rows],.ri-list,.metadata-table,.library-table,.album-index-cards,.artist-table,.edition-table,.album-track-table,.at-results,#system-selection table,table:has([data-account])'],
    ['Selected actions','[data-at-actions]'],
    ['Pagination','.queue-pager,.queue-page-links,.at-pager,.job-detail-pager'],
    ['Audio player','#rm-play,#shared-player']
  ];
  const shortcuts = destinations.map(([name, selector]) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = 'Jump to ' + name.toLowerCase();
    const target = () => first(selector, document);
    button.onclick = () => focus(target()) || heading();
    jump.append(button);
    return [button, target];
  });
  function refresh() {
    for (const [button, target] of shortcuts) button.hidden = !target();
    jump.hidden = shortcuts.every(([button]) => button.hidden);
  }
  document.querySelector('.skip-link')?.addEventListener('focus', refresh);
  main.addEventListener('change',event => {
    if (event.target.matches('[data-queue-choice],[data-queue-check-all],[name="review"],[data-select-all] input'))
      queueMicrotask(refresh);
  });
  document.addEventListener('htmx:afterSwap',refresh);
  addEventListener('pageshow',refresh);
  window.TrackAccess = {visible, focus, heading, announce, first, refresh};
})();

(() => {
  'use strict';
  const access = window.TrackAccess;
  const main = document.getElementById('main-content');
  const chooser = main.querySelector('[data-ak-navigator]');
  if (!access) return;
  const select = chooser?.querySelector('select');
  const fields = [...main.querySelectorAll('[data-ak-pref]')];
  const prefs = {};
  const root = document.documentElement;
  function read(name) {
    try { return localStorage.getItem('trackspindle.access.' + name) === 'on'; }
    catch { return false; }
  }
  const selector = 'tr[data-queue-row],tr[data-library-row],tr[data-metadata-row],tbody[id^="case-"],[data-way-row]';
  function key(row) {
    return row.dataset.job || row.dataset.libraryRow || row.dataset.metadataRow || row.dataset.wayRow || row.id;
  }
  function name(row) {
    const title = row.querySelector('.queue-source a,.ri-file,.library-path a,.album-track-name strong,.edition-name,.artist-main-link,.artist-name strong,tr[data-account] th,[data-at-name],a.fw-semibold,.album-tile h2,.album-tile h3');
    const text = title?.firstChild?.textContent || row.querySelector('a[href]')?.textContent || '';
    return text.trim().split(/[\\/]/).pop().replace(/\s+/g,' ').slice(0,120);
  }
  function records() {
    return [...main.querySelectorAll(selector)].filter(access.visible);
  }
  function rebuild() {
    if (!prefs.rows || !chooser.open || (select === document.activeElement && select.options.length)) return;
    const previous = select.value;
    const rows = records();
    select.replaceChildren(...rows.map((row,i) => new Option((i+1) + ' · ' + (name(row) || 'Record'),key(row))));
    if (previous) select.value = previous;
    if (!rows.length) select.add(new Option('No visible records',''));
  }
  function go() {
    const row = records().find(row => key(row) === select.value);
    if (!row) {
      access.announce('Choose a current record. Results may have changed.');
      return;
    }
    row.scrollIntoView({block:'center', behavior:'instant'});
    access.focus(access.first('a[href]:not([data-play]),[data-library-toggle],[data-queue-expand],[data-more],[data-metadata-toggle],[data-at-toggle],details[data-at-detail] > summary',row)) ||
      access.focus(row);
  }
  function apply() {
    root.dataset.akFocus = prefs.focus ? 'strong' : 'standard';
    const reduced = prefs.reduce ? 'reduce' : 'system';
    if (root.dataset.akMotion !== reduced) {
      root.dataset.akMotion = reduced;
      document.dispatchEvent(new Event('trackspindle:motion'));
    }
    const guidance = document.getElementById('ak-guidance');
    if (guidance) guidance.hidden = !prefs.guidance;
    if (!chooser) return;
    for (const field of fields) field.checked = prefs[field.dataset.akPref];
    chooser.hidden = !prefs.rows || !main.querySelector(selector);
    if (!chooser.hidden) rebuild();
    access.refresh();
  }
  function load() {
    for (const name of ['rows','focus','guidance','reduce']) prefs[name] = read(name);
    apply();
  }
  load();
  addEventListener('storage', event => {
    if (event.key === null || event.key.startsWith('trackspindle.access.')) load();
  });
  if (!chooser) return;
  const preferences = document.getElementById('accessibility');
  if (preferences) preferences.hidden = false;
  const reviewKeys = document.getElementById('ak-review-keys');
  if (reviewKeys) {
    const key = 'trackspindle.review.shortcuts';
    reviewKeys.checked = true;
    try { reviewKeys.checked = sessionStorage.getItem(key) !== 'off'; } catch {}
    reviewKeys.onchange = () => {
      try { sessionStorage.setItem(key, reviewKeys.checked ? 'on' : 'off'); }
      catch {
        reviewKeys.checked = !reviewKeys.checked;
        access.announce('Tab storage unavailable. Change shortcuts on Review Audio instead.');
      }
    };
  }
  main.addEventListener('toggle',event=>{
    if (event.target.matches('.ri-group')) rebuild();
  },true);
  chooser.addEventListener('toggle',rebuild);
  chooser.querySelector('summary').addEventListener('click', () => {
    if (!chooser.open) requestAnimationFrame(rebuild);
  });
  chooser.querySelector('button').onclick = go;
  select.onkeydown = event => {
    if (event.key === 'Enter' && !event.isComposing && !event.repeat && !event.altKey &&
        !event.ctrlKey && !event.metaKey && !event.shiftKey) {
      event.preventDefault();
      go();
    }
  };
  chooser.addEventListener('keydown', event => {
    if (event.key === 'Escape' && chooser.open && !event.defaultPrevented) {
      event.preventDefault();
      chooser.open = false;
      access.focus(chooser.querySelector('summary'));
    }
  });
  for (const field of fields) field.onchange = () => {
    const name = field.dataset.akPref;
    prefs[name] = field.checked;
    try { localStorage.setItem('trackspindle.access.' + name,field.checked ? 'on' : 'off'); }
    catch { access.announce('Browser storage unavailable. Preference applies on this page only.'); }
    apply();
  };
  document.addEventListener('htmx:afterSwap', () => {
    chooser.hidden = !prefs.rows || !main.querySelector(selector);
    if (!chooser.hidden) rebuild();
  });
  document.addEventListener('trackspindle:system-refresh',apply);
  document.getElementById('layout-select')?.addEventListener('change',apply);
  addEventListener('resize', () => { if (chooser.open) rebuild(); });
  addEventListener('pageshow', event => {
    if (!event.persisted) return;
    load();
    if (reviewKeys) {
      try { reviewKeys.checked = sessionStorage.getItem('trackspindle.review.shortcuts') !== 'off'; } catch {}
    }
  });
})();

// Escape only closes the disclosure containing focus. Leave editing, native
// controls, dialogs and the page's own keyboard handlers alone.
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing ||
      event.target.closest('input,textarea,select,audio,video,[contenteditable],dialog,details')) return;
  const panel = event.target.closest('[data-library-context],[data-metadata-expanded],[data-queue-extra],.ri-extra');
  const toggle = panel?.previousElementSibling?.querySelector('[data-library-toggle],[data-metadata-toggle],[data-queue-expand],[data-more]');
  if (!toggle || toggle.getAttribute('aria-expanded') !== 'true') return;
  event.preventDefault();
  toggle.click();
  window.TrackAccess?.focus(toggle);
});

(() => {
  const dialog = document.getElementById('ak-help');
  const open = document.getElementById('ak-help-open');
  if (!dialog?.showModal || !open) return;
  open.hidden = false;
  open.onclick = () => {
    const state = document.getElementById('ak-key-state');
    const disabled = document.querySelector('[data-disable-keys]');
    if (state) state.textContent = disabled?.checked ?
      'Shortcuts are off for this tab. Change this in Review Audio or Browser preferences.' :
      'Shortcuts are on. You can disable them for this tab in Review Audio or Browser preferences.';
    dialog.querySelector('[data-ak-row-help]').hidden = !document.querySelector(
      '[data-queue-row],[data-metadata-row],[data-library-row],[data-way-row],tbody[id^="case-"]');
    dialog.showModal();
  };
  dialog.addEventListener('close', () => TrackAccess.focus(open));
})();

(() => {
  // Let native constraint validation supply its own localized explanation.
  // Reveal a folded container before the browser attempts to focus a field.
  function reveal(node) {
    for (let parent = node.parentElement; parent; parent = parent.parentElement) {
      if (parent.matches('details')) parent.open = true;
    }
  }
  document.addEventListener('invalid', event => {
    if (event.target.matches('input,textarea,select')) reveal(event.target);
  }, true);
  document.addEventListener('DOMContentLoaded', () => {
    const main = document.getElementById('main-content');
    if (!main || !window.TrackAccess || document.activeElement !== document.body ||
        main.querySelector('[data-signin],#settings') || document.querySelector('dialog[open]')) return;
    const error = main.querySelector('form [aria-invalid="true"],form .errorlist,form [role="alert"].alert-danger');
    if (!error) return;
    reveal(error);
    TrackAccess.focus(error);
  });
})();
