(() => {
  const byId = id => document.getElementById(id);
  const root = byId('manual-desk');
  const form = byId('identity-form');
  const dialog = byId('mi-dialog');
  const session = window.TrackSession;
  if (!dialog.showModal || !window.fetch || !session?.read || session.ended) return;
  const input = name => form.elements.namedItem(name);
  const value = name => input(name).value.trim();
  const picked = kind => byId('mi-picked-' + kind);
  const positions = byId('mi-positions');
  const status = byId('mi-position-status');
  const results = byId('mi-results');
  const query = byId('mi-query');
  const labels = {draft:'Choose a local draft', album:'Create a new group', recording:'Create a new recording'};
  let kind, timer, lookupSerial = 0, rangeSerial = 0;
  root.classList.add('mi-ready');

  function invalidate() {
    const signed = byId('mi-signed');
    if (!signed) return;
    signed.hidden = true;
    signed.querySelectorAll('[form]').forEach(el => el.disabled = true);
    byId('mi-invalid').hidden = false;
  }

  function show(id, visible) {
    const box = byId(id);
    box.hidden = !visible;
    for (const el of box.querySelectorAll('input,select')) el.disabled = !visible;
  }

  function summarize() {
    const mode = value('target_mode');
    show('mi-existing', mode === 'existing');
    show('mi-new', mode === 'new');
    show('mi-recording-fields', !value('recording'));
    for (const key of Object.keys(labels)) {
      if (!value(key) || picked(key).dataset.id !== value(key)) {
        picked(key).textContent = value(key) ? 'Check ID at preview · ' + value(key) : labels[key];
        picked(key).dataset.id = '';
      }
    }
    byId('mi-edition').textContent = mode === 'existing' ? picked('draft').textContent :
      mode === 'new' ? [value('name'), value('credit'), value('date')].filter(Boolean).join(' · ') || 'New draft' : 'Choose a destination';
    byId('mi-track').textContent = value('title') || 'Enter a title';
    byId('mi-credit').textContent = value('artist') || 'Unknown';
    byId('mi-place').textContent = 'Disc ' + (value('disc') || '—') + ' · Track ' + (value('position') || '—');
    byId('mi-sound').textContent = value('recording') ? 'Reuse · ' + picked('recording').textContent :
      'Create · ' + (value('recording_title') || value('title') || 'Untitled') + ' · ' + (value('performer') || 'Unknown artist');
  }

  async function fragment(params, selector) {
    const url = new URL(root.dataset.review, location.origin);
    url.search = new URLSearchParams(params);
    const response = await session.read(url);
    if (!response.ok) throw Error();
    const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
    const part = doc.querySelector(selector);
    if (!part) throw Error();
    return document.importNode(part, true);
  }

  function occupancy() {
    const conflict = positions.querySelector('[data-occupied]');
    status.textContent = conflict ? 'Position already listed · ' + conflict.dataset.occupied + '. Compare the track or change the number.' : '';
    status.classList.toggle('text-warning-emphasis', Boolean(conflict));
  }

  function range(start = '', delay = 0) {
    clearTimeout(timer);
    const serial = ++rangeSerial;
    const current = () => serial === rangeSerial && !session.ended && root.isConnected &&
      positions.isConnected && status.isConnected && form.isConnected;
    status.textContent = '';
    if (value('target_mode') !== 'existing' || !value('draft')) {
      positions.textContent = value('target_mode') === 'new' ?
        'This new draft starts with your proposed position. Add the remaining tracks separately.' :
        'Choose an existing draft to inspect its positions.';
      return;
    }
    positions.textContent = 'Checking positions…';
    timer = setTimeout(async () => {
      if (!current()) return;
      try {
        const part = await fragment({desk:'positions', draft:value('draft'), disc:value('disc'),
          position:value('position'), start, inbox:root.dataset.inbox}, '[data-mi-range]');
        if (!current()) return;
        positions.replaceChildren(part);
        occupancy();
        if (start) byId('mi-disc').focus({preventScroll:true});
      } catch {
        if (current()) positions.textContent = 'Positions unavailable. Reopen the review to check current source and catalog state.';
      }
    }, delay);
  }

  async function find(params) {
    const serial = ++lookupSerial;
    const current = () => serial === lookupSerial && !session.ended && root.isConnected &&
      results.isConnected && dialog.isConnected && dialog.open;
    results.textContent = 'Searching the catalog…';
    try {
      const part = await fragment(params, '[data-mi-results]');
      if (!current()) return;
      results.replaceChildren(part);
      dialog.scrollTop = 0;
    } catch {
      if (current()) results.textContent = 'Search unavailable. Check the review status and try again.';
    }
  }

  function search() { find({desk:kind, q:query.value.trim()}); }
  byId('mi-search').addEventListener('submit', event => { event.preventDefault(); search(); });
  function choose(key, button) {
    if (key === 'draft') input('target_mode').value = 'existing';
    const id = button?.dataset.id || '';
    input(key).value = id;
    picked(key).dataset.id = id;
    picked(key).textContent = id ? button.dataset.title + ' · ' + button.dataset.detail : labels[key];
    if (dialog.open) dialog.close();
    invalidate();
    summarize();
    if (key === 'draft') range();
    if (button?.closest('#mi-signed')) byId('mi-preview').focus();
  }
  root.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button) return;
    const data = button.dataset;
    if (data.find) {
      kind = data.find;
      byId('mi-search-title').textContent = {album:'Find an album group',draft:'Find a local draft',recording:'Find a recording'}[kind];
      query.value = kind === 'recording' ? value('recording_title') || value('title') : kind === 'album' ? value('name') : '';
      dialog.showModal();
      query.focus();
      search();
    } else if (data.page) {
      find(new URLSearchParams(data.page));
    } else if (data.pick) {
      choose(data.pick, button);
    } else if (data.clear) {
      choose(data.clear);
    } else if (data.start) {
      range(data.start);
    } else if (data.position || data.disc) {
      const field = input(data.position ? 'position' : 'disc');
      field.value = data.position || data.disc;
      invalidate();
      summarize();
      range();
      field.focus();
    }
  });
  form.addEventListener('input', event => {
    invalidate();
    summarize();
    if (['target_mode','draft','disc','position'].includes(event.target.name)) range('', 250);
  });
  form.addEventListener('submit', event => {
    if (event.submitter?.name === 'approve' && byId('mi-signed')?.hidden) event.preventDefault();
  });
  summarize();
  occupancy();
  if (value('target_mode') !== 'existing') range();
  byId('mi-errors')?.focus();
})();
