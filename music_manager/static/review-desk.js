(() => {
  const desk = document.querySelector('#review-desk');
  if (!desk) return;
  const all = selector => [...desk.querySelectorAll(selector)];
  const panes = all('[data-pane]');
  const hits = all('[data-acoustic-row]');
  const summaries = all('[data-summary-for]');
  const inspector = desk.querySelector('[data-inspector]');
  const options = all('[data-inspect]').map(button => ({
    button, row: button.closest('.rd-option'),
    panel: document.getElementById(button.getAttribute('aria-controls'))
  }));
  const modeKey = 'trackspindle.review.layout';
  function preference(key, fallback) {
    try { return sessionStorage.getItem(key) ?? fallback; } catch { return fallback; }
  }
  function remember(key, value) {
    try { sessionStorage.setItem(key, value); } catch {}
  }
  const mobile = matchMedia('(max-width:899px)');
  const mobileKey = modeKey + '.mobile';
  let phoneMode;
  try { phoneMode = localStorage.getItem(mobileKey); } catch {}
  // Honor a pre-existing session choice on first mobile use.
  if (!['desk','guided'].includes(phoneMode)) phoneMode = preference(modeKey, 'guided');
  let desktopMode = preference(modeKey, 'desk');
  const selectedMode = () => mobile.matches ? phoneMode : desktopMode;
  let guided = selectedMode() === 'guided';
  const params = new URLSearchParams(location.search);
  let step = params.has('pick') || params.has('inspect') || params.has('page') || params.has('lookup') || location.hash === '#placements'
    ? 'decision' : 'source';
  let active = options[0];

  function emphasize(button, current) {
    button.setAttribute('aria-pressed', String(current));
    button.classList.toggle('dashboard-button-primary', current);
  }

  function focusRegion(node) {
    node.focus({preventScroll: true});
    node.scrollIntoView({block: node.offsetHeight > window.innerHeight * 0.8 ? 'start' : 'nearest'});
  }

  function placePanel() {
    if (!active) return;
    const parent = guided ? active.row : inspector;
    if (active.panel.parentElement !== parent) parent.append(active.panel);
  }

  function inspect(item, focus = true) {
    if (active && active !== item) {
      const confirm = active.panel.querySelector('.rd-confirm');
      if (confirm) {
        confirm.open = false;
        confirm.querySelector('[name="confirmed"]').checked = false;
      }
      active.panel.hidden = true;
      active.row.append(active.panel);
    }
    active = item;
    for (const summary of summaries) {
      summary.hidden = summary.dataset.summaryFor !== item.panel.id;
      if (!summary.hidden) {
        for (const hit of hits) {
          const viewing = hit.dataset.acousticRow === summary.dataset.recording;
          hit.classList.toggle('rd-hit-selected', viewing);
          hit.querySelector('[data-current-hit]').hidden = !viewing;
        }
        const selectedHit = hits.find(hit => hit.dataset.acousticRow === summary.dataset.recording);
        if (hits.length) {
          const body = hits[0].parentNode;
          for (const hit of hits) {
            if (hit !== selectedHit) body.append(hit);
          }
        }
      }
    }
    placePanel();
    for (const option of options) {
      const selected = option === active;
      option.panel.hidden = !selected;
      option.row.classList.toggle('rd-active', selected);
      option.button.textContent = selected ? 'Viewing' : 'Inspect';
      emphasize(option.button, selected);
    }
    if (focus) {
      step = 'decision';
      active.row.querySelector('.rd-row').scrollIntoView({block:'nearest'});
      focusRegion(active.panel);
    }
  }

  for (const option of options) {
    option.button.hidden = false;
    option.button.addEventListener('click', () => inspect(option));
  }

  // A file comparison and an A/B comparison have different initial views.
  // Only the field visibility setting is shared, never candidate state.
  for (const scope of ['file', 'pair']) {
    const key = 'trackspindle.review.fields.' + scope;
    const tables = all('[data-fields="' + scope + '"]').map(button => {
      const table = button.closest('.rd-comparison, .rd-pair').querySelector(
        scope === 'file' ? 'table.rd-fields' : 'table');
      return {
        button, matches: table.querySelectorAll('tbody [data-match]'),
        complete: table.querySelector('[data-complete]'),
        hasDifferencesOrGaps: !!table.querySelector('tbody tr:not([data-match]):not([data-complete])')
      };
    }).filter(table => table.matches.length);
    function display(expanded) {
      for (const {button, matches, complete, hasDifferencesOrGaps} of tables) {
        matches.forEach(row => { row.hidden = !expanded; });
        if (complete) complete.hidden = expanded || hasDifferencesOrGaps;
        button.hidden = false;
        button.setAttribute('aria-expanded', String(expanded));
        button.textContent = expanded ? 'Show differences and gaps' : 'Show all fields';
      }
    }
    display(preference(key, scope === 'pair' ? 'all' : 'changes') === 'all');
    for (const {button} of tables) {
      button.addEventListener('click', () => {
        const expanded = button.getAttribute('aria-expanded') !== 'true';
        display(expanded);
        remember(key, expanded ? 'all' : 'changes');
      });
    }
  }

  // Only enhance explicitly labelled UUIDs. Never copy a whole evidence panel.
  for (const code of all('[data-copy-id]')) {
    const id = code.textContent.trim();
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id)) continue;
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'dashboard-button dashboard-button-small ms-1';
    button.textContent = 'Copy';
    button.setAttribute('aria-label', 'Copy ' + code.dataset.copyId + ' UUID');
    const status = document.createElement('small');
    status.className = 'd-block';
    status.setAttribute('role', 'status');
    code.after(button, status);
    let timeout;
    button.addEventListener('click', async () => {
      clearTimeout(timeout);
      status.textContent = '';
      try {
        await navigator.clipboard.writeText(id);
        status.textContent = 'Copied ' + code.dataset.copyId + ' UUID.';
        timeout = setTimeout(() => { status.textContent = ''; }, 3000);
      } catch {
        // Plain HTTP on a LAN or browser permissions can block clipboard writes.
        if (!code.getClientRects().length) return;
        const range = document.createRange();
        range.selectNodeContents(code);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        status.textContent = 'Use Ctrl+C, ⌘C or the Copy menu to copy the selected UUID.';
      }
    });
  }

  function render() {
    desk.classList.toggle('rd-guided', guided);
    desk.classList.toggle('rd-desk', !guided);
    for (const node of all('[data-guided-only]')) node.hidden = !guided;
    for (const button of all('[data-mode]')) emphasize(button, button.dataset.mode === (guided ? 'guided' : 'desk'));
    for (const button of all('nav [data-go]')) emphasize(button, button.dataset.go === step);
    for (const pane of panes) {
      pane.hidden = guided && pane.dataset.pane !== step;
      if (pane.hidden) pane.querySelectorAll('audio').forEach(audio => audio.pause());
    }
    placePanel();
  }

  function navigate(to, target) {
    const pane = panes.find(node => node.dataset.pane === to);
    if (!pane) return;
    step = to;
    render();
    if (target instanceof HTMLDetailsElement) {
      target.open = true;
      focusRegion(target.querySelector('summary'));
    } else {
      if (to === 'search' && !pane.querySelector('details[open]')) {
        pane.querySelector('[data-default-search]').open = true;
      }
      focusRegion(target || pane);
    }
  }

  mobile.addEventListener('change', () => {
    const pane = document.activeElement?.closest('[data-pane]');
    if (pane && desk.contains(pane)) step = pane.dataset.pane;
    else if (!guided) {
      const visible = panes.find(node => {
        const box = node.getBoundingClientRect();
        return box.top <= innerHeight / 2 && box.bottom > innerHeight / 2;
      });
      if (visible) step = visible.dataset.pane;
    }
    guided = selectedMode() === 'guided';
    render();
  });
  desk.querySelector('[data-modes]').hidden = false;
  for (const button of all('[data-mode]')) {
    button.addEventListener('click', () => {
      guided = button.dataset.mode === 'guided';
      if (mobile.matches) {
        phoneMode = button.dataset.mode;
        try { localStorage.setItem(mobileKey, phoneMode); } catch {}
      } else {
        desktopMode = button.dataset.mode;
        remember(modeKey, desktopMode);
      }
      render();
    });
  }
  for (const button of all('[data-go]')) {
    button.addEventListener('click', event => {
      event.preventDefault();
      navigate(button.dataset.go, button.hash ? document.getElementById(button.hash.slice(1)) : null);
    });
  }
  const keysOff = desk.querySelector('[data-disable-keys]');
  const keysKey = 'trackspindle.review.shortcuts';
  const keyStatus = desk.querySelector('[data-key-status]');
  let statusTimer;
  function navigationNotice(message) {
    clearTimeout(statusTimer);
    keyStatus.textContent = message;
    keyStatus.scrollIntoView({block: 'nearest'});
    statusTimer = setTimeout(() => { keyStatus.textContent = ''; }, 5000);
  }
  keysOff.checked = preference(keysKey, 'on') === 'off';
  window.addEventListener('pageshow', event => {
    if (event.persisted) keysOff.checked = preference(keysKey, keysOff.checked ? 'off' : 'on') === 'off';
  });
  keysOff.addEventListener('change', () => remember(keysKey, keysOff.checked ? 'off' : 'on'));
  desk.querySelector('[data-shortcuts]').hidden = false;

  function hasEdits() {
    return all('form input:not([type="hidden"]), form textarea, form select').some(input => {
      if (input.type === 'checkbox' || input.type === 'radio') return input.checked !== input.defaultChecked;
      if (input instanceof HTMLSelectElement) {
        const initial = [...input.options].findIndex(option => option.defaultSelected);
        return input.selectedIndex !== Math.max(0, initial);
      }
      return input.value !== input.defaultValue;
    });
  }

  document.addEventListener('keydown', event => {
    if (keysOff.checked || event.defaultPrevented || event.repeat || event.isComposing ||
        !event.altKey || !event.shiftKey || event.ctrlKey || event.metaKey ||
        event.getModifierState('AltGraph') || document.querySelector('dialog[open]')) return;
    const target = event.target;
    if (target !== document.body && !desk.contains(target)) return;
    if (target.isContentEditable || target.closest(
      'form, input, select, textarea, audio, video, [role="textbox"], [role="slider"], .rd-confirm'
    )) return;

    const pane = {Digit1: 'source', Digit2: 'decision', Digit3: 'search'}[event.code];
    if (pane && panes.some(node => node.dataset.pane === pane)) {
      event.preventDefault();
      navigate(pane);
      return;
    }
    if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
      const next = options[options.indexOf(active) + (event.key === 'ArrowUp' ? -1 : 1)];
      event.preventDefault();
      if (!next) return;
      if (desk.querySelector('.rd-confirm[open], .rd-confirm input:checked')) {
        navigationNotice('Clear and close the placement confirmation before changing candidates with the keyboard.');
        return;
      }
      step = 'decision';
      render();
      inspect(next);
      return;
    }
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    const direction = event.key === 'ArrowLeft' ? 'previous' : 'next';
    const link = desk.querySelector('a[data-review="' + direction + '"]');
    event.preventDefault();
    if (!link) return;
    if (hasEdits() || desk.querySelector('.rd-confirm[open]')) {
      navigationNotice('This review has edits or an open confirmation. Use the review links if you want to leave.');
      return;
    }
    link.click();
  });

  function editionLink(hash) {
    if (!hash.startsWith('#mb-')) return false;
    const item = options.find(option => option.row.id === hash.slice(1));
    if (!item) return false;
    step = 'decision';
    render();
    inspect(item);
    return true;
  }
  // Discogs comparison fragments arrive after initial rendering.
  desk.addEventListener('click', event => {
    const link = event.target.closest('a[href^="#mb-"]');
    if (link && editionLink(link.hash)) event.preventDefault();
  });
  if (active) inspect(active, false);
  render();
  if (!editionLink(location.hash) && ['#search-placement', '#rd-release', '#rd-local', '#rd-recording', '#discogs'].includes(location.hash)) {
    navigate('search', document.getElementById(location.hash.slice(1)));
  }
})();
