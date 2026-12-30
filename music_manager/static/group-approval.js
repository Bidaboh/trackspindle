(() => {
  const desk = document.getElementById('release-desk');
  if (!desk) return;
  const session = window.TrackSession;
  const form = desk.querySelector('#ga-choices');
  const files = [...form.querySelectorAll('[data-file]')];
  const folder = desk.querySelector('#ga-folder');
  const checks = [...desk.querySelectorAll('input[form="ga-folder"][name="files"]')];
  const pendingFolder = () => checks.some(box => box.checked);
  const guardFolder = event => {
    if (!session?.ended && pendingFolder()) {
      event.preventDefault();
      event.returnValue = true;
    }
  };
  if (folder) {
    const all = folder.querySelector('[data-folder-all]');
    const selected = folder.querySelector('[data-folder-selected]');
    folder.querySelector('[data-folder-page]').hidden = !checks.length;
    function sync() {
      const count = checks.filter(box => box.checked).length;
      all.checked = count > 0 && count === checks.length;
      all.indeterminate = count > 0 && count < checks.length;
      selected.textContent = 'Add selected to Group Approval (' + count + ')';
      selected.disabled = !count;
    }
    all.addEventListener('change', () => {
      for (const box of checks) box.checked = all.checked;
      sync();
    });
    for (const box of checks) box.addEventListener('change', sync);
    window.addEventListener('pageshow', sync);
    window.addEventListener('beforeunload', guardFolder);
    folder.addEventListener('submit', event => {
      if (!event.defaultPrevented) window.removeEventListener('beforeunload', guardFolder);
    });
    sync();
  }
  if (!files.length) return;
  const filter = desk.querySelector('#ga-filter');
  const buttons = [...desk.querySelectorAll('[data-position]')];
  const submit = form.querySelector('[type=submit]');
  const leave = event => {
    if (session?.ended) return;
    event.preventDefault();
    event.returnValue = true;
  };

  const suggested = form.querySelector('[data-suggested-all]');
  const strong = form.querySelector('[data-strong-all]');
  const note = form.querySelector('[data-choice-note]');
  const slots = [...desk.querySelectorAll('[data-expected]')];
  const coverage = desk.querySelector('[data-coverage-count]');
  function activatePicker(file) {
    const picker = file.querySelector('[data-track]');
    if (!picker) return;
    file.querySelector('[data-assign]').hidden = false;
    picker.addEventListener('change', () => {
      const input = [...file.querySelectorAll('input[type=radio]')].find(r => r.value === picker.value);
      if (input && !input.disabled) input.checked = true;
    });
  }
  files.forEach(activatePicker);

  // Replacing one bounded page must preserve this file's selection as well
  // as every other row. The signed page token remains the original one.
  form.addEventListener('click', async event => {
    const link = event.target.closest('[data-option-page]');
    if (!link || !session?.read || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const panel = link.closest('[data-options]');
    if (panel.hasAttribute('aria-busy')) return;
    const file = panel.closest('[data-file]');
    const current = () => !session.ended && form.isConnected && form.contains(file) &&
      file.contains(panel) && panel.contains(link);
    panel.setAttribute('aria-busy', 'true');
    try {
      const response = await session.read(link.href, {
        headers: {'X-Group-Options': '1'}
      });
      if (!response.ok) throw new Error();
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (!current()) return;
      const next = doc.querySelector('[data-options]');
      if (!next || next.dataset.options !== panel.dataset.options ||
          next.dataset.revision !== panel.dataset.revision ||
          next.dataset.selectable !== panel.dataset.selectable) throw new Error();
      const choice = panel.querySelector('[data-slot]:checked');
      if (choice) {
        const matching = [...next.querySelectorAll('[data-slot]')].find(r => r.value === choice.value);
        if (matching) {
          matching.checked = true;
        } else {
          const retained = choice.closest('.ga-option').cloneNode(true);
          next.querySelector('fieldset').append(retained);
          retained.querySelector('[data-slot]').checked = true;
          const picker = next.querySelector('[data-track]');
          const saved = panel.querySelector('[data-track] option:checked');
          if (picker && saved) picker.append(saved.cloneNode(true));
        }
      }
      panel.replaceWith(next);
      activatePicker(file);
      update();
      next.focus();
    } catch {
      if (!current()) return;
      const warning = document.createElement('p');
      warning.setAttribute('role', 'alert');
      warning.textContent = 'Unable to load current evidence. Reload Group Approval before choosing this file.';
      panel.querySelector('nav')?.replaceWith(warning);
    } finally {
      if (panel.isConnected && !session.ended) panel.removeAttribute('aria-busy');
    }
  });

  function update() {
    const selected = [...form.querySelectorAll('[data-slot]:checked')];
    const counts = new Map();
    for (const input of selected) {
      const key = input.dataset.slot;
      counts.set(key, (counts.get(key) || 0) + 1);
    }
    const shared = [...counts.values()].filter(n => n > 1).length;
    const warnings = selected.filter(input => input.dataset.conflict === '1').length;
    if (coverage) {
      const assigned = new Set(selected.filter(r => !r.hasAttribute('data-unlisted')).map(r => r.dataset.slot));
      for (const slot of slots) {
        const key = slot.dataset.expected;
        const used = assigned.has(key);
        const duplicate = counts.get(key) > 1;
        slot.className = 'badge text-bg-' + (duplicate ? 'warning' : used ? 'success' : 'secondary');
        slot.textContent = key + (duplicate ? ' · Shared' : used ? ' · Assigned' : ' · Missing');
      }
      coverage.textContent = assigned.size + ' of ' + slots.length + ' assigned · ' +
        (slots.length - assigned.size) + ' missing · ' + shared + ' shared';
    }
    let visible = 0, hidden = 0;
    for (const file of files) {
      const choice = file.querySelector('[data-slot]:checked');
      const key = choice?.dataset.slot;
      const matches = filter.value === 'all' || (filter.value === 'selected'
        ? Boolean(choice) : file.dataset.tags.split(' ').includes(filter.value));
      file.hidden = !matches;
      for (const radio of file.querySelectorAll('[data-slot]')) {
        radio.disabled = !choice && selected.length >= 25;
      }
      const picker = file.querySelector('[data-track]');
      if (picker) {
        picker.value = choice?.value || '';
        picker.disabled = !choice && selected.length >= 25;
      }
      if (!file.hidden) visible++;
      else if (choice) hidden++;
      if (file.hidden) file.querySelector('audio')?.pause();
      file.classList.toggle('ga-picked', Boolean(choice));
      file.querySelector('[data-choice]').textContent = choice
        ? 'Disc ' + key.replace('-', ' · Track ') + (counts.get(key) > 1 ? ' · Shared choice' : '')
        : 'Pending';
    }
    for (const button of buttons) {
      button.classList.toggle('ga-assigned', counts.has(button.dataset.position));
    }
    desk.querySelector('[data-visible]').textContent = visible + ' of ' + files.length + ' files shown';
    desk.querySelector('[data-total]').textContent = selected.length;
    if (!submit) return;
    const remaining = files.filter(file => !file.hidden && !file.querySelector('[data-slot]:checked') &&
      file.querySelector('[data-suggested]')).length;
    suggested.hidden = false;
    suggested.disabled = !remaining || selected.length >= 25;
    suggested.textContent = 'Select all suggested tracks (' + remaining + ')';
    form.querySelector('[data-count]').textContent = selected.length + ' of 25 selected' +
      (hidden ? ' · ' + hidden + ' hidden by filters' : '');
    form.querySelector('[data-warnings]').textContent = [
      warnings && warnings + ' with evidence to check',
      shared && shared + ' shared position' + (shared === 1 ? '' : 's'),
      selected.length >= 25 && 'Clear a choice to select another file'
    ].filter(Boolean).join(' · ');
    submit.disabled = !selected.length || selected.length > 25;
    window.removeEventListener('beforeunload', leave);
    if (selected.length) window.addEventListener('beforeunload', leave);
  }

  suggested?.addEventListener('click', () => {
    const available = 25 - form.querySelectorAll('[data-slot]:checked').length;
    const pending = files.filter(file => !file.hidden && !file.querySelector('[data-slot]:checked'))
      .map(file => file.querySelector('[data-suggested]')).filter(Boolean);
    const additions = pending.slice(0, available);
    for (const radio of additions) radio.checked = true;
    update();
    note.textContent = additions.length + ' suggestions selected. Existing assignments preserved.' +
      (pending.length > available ? ' ' + (pending.length - available) + ' left due to the 25-file limit.' : '') +
      ' Review conflicts and shared positions before approving.';
  });
  if (strong) {
    strong.hidden = false;
    strong.addEventListener('click', () => {
      const choices = [...form.querySelectorAll('[data-slot]:checked')];
      const taken = new Set(choices.map(r => r.dataset.slot));
      const possible = files.filter(file => !file.querySelector('[data-slot]:checked'))
        .map(file => file.querySelector('[data-strong]')).filter(Boolean);
      const counts = new Map();
      for (const input of form.querySelectorAll('[data-suggested]')) {
        counts.set(input.dataset.slot, (counts.get(input.dataset.slot) || 0) + 1);
      }
      let added = 0;
      for (const input of possible) {
        const key = input.dataset.slot;
        if (input.closest('[data-file]').hidden || taken.has(key) || counts.get(key) > 1 ||
            choices.length + added >= 25) continue;
        input.checked = true;
        added++;
      }
      update();
      note.textContent = added + ' selected. ' + (possible.length - added) +
        ' skipped due to filters, duplicate positions or the 25-file limit. Existing choices were preserved.';
    });
  }
  desk.querySelector('[data-tools]').hidden = false;
  desk.querySelector('[data-show]').addEventListener('click', () => {
    filter.value = 'all';
    update();
  });
  filter.addEventListener('change', update);
  form.addEventListener('change', () => { if (note) note.textContent = ''; update(); });
  form.addEventListener('reset', () => { if (note) note.textContent = ''; setTimeout(update, 0); });
  document.addEventListener('submit', event => {
    if (event.defaultPrevented) return;
    if (event.target === form || event.target.closest('#action-confirmation')) {
      window.removeEventListener('beforeunload', leave);
    }
  });
  window.addEventListener('pageshow', update);
  update();
})();
