(() => {
  const root = document.querySelector('[data-naming]');
  if (!root) return;
  const find = selector => root.querySelector(selector);
  const sample = find('#dn-sample');
  const profile = find('#dn-profile');
  const editor = find('#dn-editor');
  const progress = find('[data-progress]');
  const showExamples = () => {
    root.querySelectorAll('[data-example]').forEach(row => {
      row.hidden = sample.value !== 'all' && sample.value !== row.dataset.example;
    });
  };
  root.querySelectorAll('[data-enhance]').forEach(box => { box.hidden = false; });
  sample.addEventListener('change', showExamples);
  showExamples();
  if (!editor) return;

  const preset = find('#preset');
  const folder = find('#folder');
  const file = find('#filename');
  const levels = find('[data-levels]');
  const add = find('[data-add]');
  const discard = find('[data-discard]');
  const starter = find('#starter');
  const modeButtons = editor.querySelectorAll('[data-mode]');
  const modes = {text: find('[data-text]'), levels: find('[data-builder]')};
  const session = window.TrackSession;
  const canReview = window.HTMLDialogElement && window.fetch && window.AbortController && session?.preview;
  const attached = () => !session?.ended && root.isConnected && root.contains(editor) &&
    root.contains(profile) && root.contains(progress);
  const custom = () => preset.value === 'custom';
  let mode = 'text', selected = 0, dirty = false, timer, controller, dialog;
  let revision = 0;
  const snapshot = () => JSON.stringify([preset.value, folder.value, file.value, profile.value]);

  function sync() {
    const values = folder.value.split('/');
    find('[data-custom]').hidden = !custom();
    find('[data-legacy]').hidden = custom();
    dirty = preset.value !== editor.dataset.current ||
      (custom() && (folder.value !== editor.dataset.folder || file.value !== editor.dataset.filename));
    find('[data-dirty]').hidden = !dirty;
    discard.hidden = !dirty;
    const checks = ['album_artist','album','disc','track'].map((key, i) =>
      ((i < 2 ? folder : file).value.includes('{' + key + '}') ? '✓ ' : 'Missing ') + '{' + key + '}');
    find('[data-checks]').textContent = values.length + ' / 5 levels · ' + checks.join(' · ') + ' · Automatic extension';
    const prefix = find('[data-prefix]');
    if (prefix) prefix.textContent = profile.value;
    root.querySelectorAll('.dn-roles a').forEach(link => {
      const url = new URL(link.href);
      url.searchParams.set('profile', profile.value);
      link.href = url.href;
    });
  }

  function invalidate() {
    revision++;
    clearTimeout(timer);
    controller?.abort();
    if (dialog?.open) dialog.close();
  }
  document.addEventListener('trackspindle:push', () => {
    if (session?.ended) invalidate();
  });
  window.addEventListener('pagehide', invalidate);

  function changed() {
    invalidate();
    sync();
    const paths = find('[data-paths]');
    paths.hidden = true;
    if (!canReview) {
      progress.textContent = 'Use Review layout to see the updated paths.';
      return;
    }
    progress.textContent = 'Updating examples…';
    timer = setTimeout(() => request('illustrate'), 320);
  }

  function showReview(panel, trigger, draft) {
    const box = document.createElement('dialog');
    dialog = box;
    box.className = 'dn-dialog';
    box.setAttribute('aria-labelledby', 'dn-review-title');
    const dismiss = document.createElement('button');
    dismiss.className = 'dashboard-button dn-dismiss';
    dismiss.type = 'button';
    dismiss.textContent = 'Back to editor';
    dismiss.addEventListener('click', () => box.close());
    panel.prepend(dismiss);
    box.append(panel);
    const back = box.querySelector('[data-back]');
    back.addEventListener('click', event => { event.preventDefault(); box.close(); });
    box.addEventListener('close', () => {
      box.remove();
      if (dialog === box) dialog = null;
      if (attached() && trigger?.isConnected) trigger.focus();
    }, {once: true});
    box.querySelector('form').addEventListener('submit', event => {
      if (!attached() || dialog !== box || event.submitter?.value !== 'save' || snapshot() !== draft) {
        event.preventDefault();
        box.close();
        if (attached()) progress.textContent = 'Return to the editor and review the current draft.';
        return;
      }
      dirty = false;
    });
    document.body.append(box);
    box.showModal();
    box.querySelector('h1').tabIndex = -1;
    box.querySelector('h1').focus();
  }

  async function request(action, trigger) {
    if (!attached()) return;
    const preview = action === 'illustrate';
    const draft = snapshot(), generation = revision;
    const old = find('[data-paths]');
    const data = new FormData(editor);
    data.set('action', action);
    controller?.abort();
    const pending = controller = new AbortController();
    const current = () => controller === pending && !pending.signal.aborted && attached() &&
      generation === revision && draft === snapshot() && old?.isConnected &&
      old === find('[data-paths]') && (!trigger || trigger.form === editor);
    if (!preview) progress.textContent = 'Preparing the exact layout for review…';
    try {
      const response = await session.preview(editor.getAttribute('action'), {body: data, signal: pending.signal});
      const html = await response.text();
      if (!current()) return;
      if (!response.ok || response.redirected) throw Error();
      const doc = new DOMParser().parseFromString(html, 'text/html');
      const panel = doc.querySelector('[data-naming-review]');
      progress.textContent = '';
      if (!preview && panel) {
        showReview(document.importNode(panel, true), trigger, draft);
        // A review can interrupt a scheduled draft refresh.
        if (find('[data-paths]').hidden) request('illustrate');
        return;
      }
      const result = doc.querySelector('[data-paths]');
      if (!result) throw Error();
      const expanded = old.querySelector('[data-compare]')?.open;
      const updated = document.importNode(result, true);
      old.querySelectorAll('[data-example] .dn-tree[open]').forEach(tree => {
        const index = tree.closest('[data-example]').dataset.example;
        const next = updated.querySelector('[data-example="' + index + '"] .dn-tree');
        if (next) next.open = true;
      });
      old.replaceWith(updated);
      if (expanded) updated.querySelector('[data-compare]').open = true;
      showExamples();
      if (!preview) {
        const message = updated.querySelector('[role=alert]');
        if (message) { message.tabIndex = -1; message.focus(); }
      }
    } catch (error) {
      if (!current() || error.name === 'AbortError') return;
      progress.textContent = 'Could not retrieve the preview. Check your connection and sign-in, then review again.';
      if (!preview && trigger) {
        // A regular POST only prepares the signed review page. It cannot save.
        editor.removeEventListener('submit', review);
        dirty = false;
        editor.requestSubmit(trigger);
      }
    }
  }

  function review(event) {
    event.preventDefault();
    invalidate();
    const trigger = event.submitter || editor.querySelector('[value="preview"]');
    request(trigger.value, trigger);
  }

  function renderLevels(focusIndex) {
    const parts = folder.value.split('/');
    if (parts.length > 5) {
      setMode('text');
      folder.focus();
      progress.textContent = 'Reduce the template to five levels before using the builder.';
      return;
    }
    selected = Math.max(0, Math.min(selected, parts.length - 1));
    levels.replaceChildren();
    parts.forEach((value, index) => {
      const row = document.createElement('div');
      row.className = 'dn-level';
      const input = document.createElement('input');
      input.className = 'form-control';
      input.setAttribute('aria-label', 'Folder level ' + (index + 1));
      input.value = value;
      input.spellcheck = false;
      input.addEventListener('focus', () => {
        selected = index;
        for (const item of levels.children) item.classList.toggle('is-active', item === row);
      });
      input.addEventListener('input', () => {
        const next = Array.from(levels.querySelectorAll('input'), el => el.value);
        folder.value = next.join('/');
        if (input.value.includes('/')) renderLevels(index + input.value.split('/').length - 1);
        changed();
      });
      row.classList.toggle('is-active', index === selected);
      row.append(input);
      for (const [step, label, symbol] of [[-1,'Move up','↑'],[1,'Move down','↓'],[0,'Remove','×']]) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'dashboard-button';
        button.title = label;
        button.setAttribute('aria-label', label + ' folder level ' + (index + 1));
        button.textContent = symbol;
        button.disabled = step ? index + step < 0 || index + step >= parts.length : parts.length === 1;
        button.addEventListener('click', () => {
          const next = folder.value.split('/');
          const dest = index + step;
          if (step) [next[index], next[dest]] = [next[dest], next[index]];
          else next.splice(index, 1);
          folder.value = next.join('/');
          renderLevels(Math.min(dest, next.length - 1));
          changed();
        });
        row.append(button);
      }
      levels.append(row);
    });
    add.disabled = parts.length >= 5;
    if (focusIndex !== undefined) levels.querySelectorAll('input')[focusIndex]?.focus();
  }

  function setMode(value) {
    mode = value;
    for (const [key, panel] of Object.entries(modes)) panel.hidden = key !== value;
    modeButtons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.mode === value)));
    if (mode === 'levels') renderLevels();
  }
  modeButtons.forEach(button => button.addEventListener('click', () => setMode(button.dataset.mode)));
  add.addEventListener('click', () => {
    const count = folder.value.split('/').length;
    if (count >= 5) return;
    folder.value += '/';
    renderLevels(count);
    changed();
  });
  editor.querySelectorAll('[data-insert]').forEach(button => button.addEventListener('click', () => {
    const input = button.dataset.insert === 'filename' ? file :
      mode === 'levels' ? levels.querySelectorAll('input')[selected] : folder;
    input.setRangeText('{' + button.dataset.key + '}', input.selectionStart, input.selectionEnd, 'end');
    input.focus();
    input.dispatchEvent(new Event('input'));
  }));
  function fill(nextFolder, nextFile) {
    folder.value = nextFolder;
    file.value = nextFile;
    selected = 0;
    if (mode === 'levels') renderLevels();
    changed();
  }
  find('[data-use]').addEventListener('click', () => {
    const option = starter.selectedOptions[0].dataset;
    fill(option.folder, option.filename);
  });
  discard.addEventListener('click', () => {
    preset.value = editor.dataset.current;
    fill(editor.dataset.folder || starter.options[0].dataset.folder,
         editor.dataset.filename || starter.options[0].dataset.filename);
    preset.focus();
  });
  for (const input of [folder, file]) input.addEventListener('input', changed);
  preset.addEventListener('change', changed);
  profile.addEventListener('change', changed);
  if (canReview) editor.addEventListener('submit', review);
  else editor.addEventListener('submit', () => { dirty = false; });
  window.addEventListener('beforeunload', event => {
    if (dirty && attached()) { event.preventDefault(); event.returnValue = true; }
  });
  window.addEventListener('pageshow', event => {
    if (!attached()) return;
    if (event.persisted || [preset, profile].some(select =>
        select.selectedIndex !== Array.from(select.options).findIndex(o => o.defaultSelected)) ||
        folder.value !== folder.defaultValue || file.value !== file.defaultValue) {
      setMode(mode);
      changed();
    }
  });
  sync();
})();
