(() => {
  const desk = document.querySelector('#edition-workspace');
  if (!desk) return;
  const editor = desk.querySelector('#le-editor');
  const field = name => editor.elements.namedItem(name);
  const id = field('album') || field('recording');
  const selected = desk.querySelector('[data-selection]');
  const modal = desk.querySelector('.le-picker');
  const content = modal.querySelector('[data-content]');
  const list = desk.querySelector('#le-full-list');
  const unfinished = desk.querySelector('[data-unfinished-track]');
  let edited = false;
  const leave = e => { if (!window.TrackSession?.ended) { e.preventDefault(); e.returnValue = true; } };
  function dirty() {
    edited = true;
    window.addEventListener('beforeunload', leave);
    if (unfinished) unfinished.hidden = false;
    // This input belongs to a separate form. Invalidate any in-flight
    // full-list preview as soon as an additional track is started.
    if (list?.hasAttribute('data-confirm-pending')) list.dispatchEvent(new Event('input', {bubbles:true}));
  }
  function clean() {
    edited = false;
    window.removeEventListener('beforeunload', leave);
    if (unfinished) unfinished.hidden = true;
  }
  const changed = () => editor.dispatchEvent(new Event('input', {bubbles:true}));
  function refresh() {
    if (field('name')) {
      desk.querySelector('[data-summary]').textContent = field('name').value || 'Untitled draft';
      desk.querySelector('[data-credit]').textContent =
        (field('credit').value || 'Artist pending') + ' · ' + (field('date').value || 'Undated');
    }
    if (field('recording')) {
      const reuse = Boolean(id.value.trim());
      desk.querySelector('[data-recording-fields]').hidden = reuse;
      desk.querySelector('[data-reuse]').hidden = !reuse;
      field('recording_title').disabled = reuse;
      field('performer').disabled = reuse;
      field('performer_identity').disabled = reuse;
    }
  }
  if (id) {
    const clear = editor.querySelector('[data-new]');
    clear.hidden = false;
    clear.onclick = () => {
      id.value = '';
      selected.textContent = clear.textContent;
      changed();
    };
    id.oninput = () => {
      selected.textContent = id.value.trim() ? 'Check this ID in the preview.' : clear.textContent;
    };
    if (id.value && !selected.dataset.known) selected.textContent = 'Check this ID in the preview.';
  }
  refresh();
  editor.addEventListener('input', () => {refresh();dirty();});
  editor.addEventListener('change', () => {refresh();dirty();});
  editor.addEventListener('invalid', e => {
    const parent = e.target.closest('details');
    if (parent) parent.open = true;
  }, true);
  if (editor.hasAttribute('data-returned-edit') || (list && id.value)) dirty();
  if (list) {
    // Also catch autofill or a restored page where the browser populated
    // fields without dispatching an input event.
    function guard(event) {
      if (!edited && ![...editor.querySelectorAll('input:not([type=hidden])')].some(
            input => input.value !== input.defaultValue)) return;
      event.preventDefault();
      dirty();
      unfinished.focus();
    }
    list.addEventListener('submit', guard);
    document.addEventListener('trackspindle:approval', event => {
      if (event.detail.source === list) guard(event);
    });
    unfinished.querySelector('[data-finish-track]').onclick = () => field('title').focus();
    unfinished.querySelector('[data-discard-track]').onclick = () => {
      // Reset even when the server returned bound values following a
      // validation error. Keep the page revision and CSRF token intact.
      for (const input of editor.querySelectorAll('input:not([type=hidden])')) {
        input.defaultValue = input.value = input.name === 'disc' ? '1' : '';
        input.removeAttribute('aria-invalid');
      }
      editor.querySelectorAll('.errorlist, [role=alert]').forEach(node => node.remove());
      selected.textContent = 'New recording';
      changed();
      clean();
      const review = list.querySelector('button');
      (review.disabled ? field('title') : review).focus();
    };
  }
  document.addEventListener('trackspindle:approved', event => {
    if (event.detail.source === editor) clean();
  });
  // Native full-page review fallback posts the editor itself. A dialog
  // preview has already prevented that navigation at document level.
  window.addEventListener('submit', event => {
    if (!event.defaultPrevented && event.target === editor) clean();
  });
  if (!window.fetch || !modal.showModal) return;
  let sequence = 0;
  async function load(url, map = false) {
    const serial = ++sequence;
    const target = map ? desk.querySelector('[data-map]') : content;
    const current = () => serial === sequence && !window.TrackSession.ended &&
      desk.isConnected && desk.contains(target) && (map || modal.open);
    if (!map) {
      if (!modal.open) modal.showModal();
      content.textContent = 'Searching…';
    }
    try {
      const response = await window.TrackSession.read(url, {headers:{'X-Edition':'1'}, credentials:'same-origin',
        cache:'no-store', redirect:'error'});
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      const result = doc.querySelector(map ? '[data-map]' : '[data-results]');
      if (!current()) return;
      if (!response.ok || !result) throw Error();
      const fragment = document.importNode(result, true);
      if (map) {
        target.replaceWith(fragment);
        fragment.querySelector('input')?.focus({preventScroll:true});
      } else {
        content.replaceChildren(fragment);
        modal.scrollTop = 0;
        content.querySelector('input[type=search]')?.focus();
      }
    } catch {
      if (!current()) return;
      const message = 'Unable to refresh. Check your session or try again. Your edits are still here.';
      if (map) window.alert(message);
      else content.textContent = message;
    }
  }
  modal.querySelector('[data-close]').onclick = () => modal.close();
  modal.addEventListener('close', () => {sequence++;});
  desk.addEventListener('click', e => {
    const a = e.target.closest('a');
    if (!a || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    if (a.hasAttribute('data-find') || a.closest('[data-results] .queue-pager')) {
      e.preventDefault();
      load(a.href);
    } else if (a.hasAttribute('data-window')) {
      e.preventDefault();
      load(a.href.split('#')[0] + '&map=1', true);
    } else if (a.dataset.track) {
      e.preventDefault();
      field('disc').value = a.dataset.disc;
      field('position').value = a.dataset.track;
      changed();
      field('title').focus();
    } else if (id && a.dataset.pick === id.name) {
      e.preventDefault();
      id.value = a.dataset.key;
      selected.textContent = a.dataset.name + ' · ' + a.dataset.artist;
      if (id.name === 'album') {
        if (!field('name').value) field('name').value = a.dataset.name;
        if (!field('credit').value && a.dataset.artist !== 'Unknown artist') field('credit').value = a.dataset.artist;
      } else if (!field('title').value) field('title').value = a.dataset.name;
      changed();
      modal.close();
    }
  });
  desk.addEventListener('submit', e => {
    const map = e.target.hasAttribute('data-window');
    if (!map && !e.target.closest('[data-results]')) return;
    e.preventDefault();
    const params = new URLSearchParams(new FormData(e.target));
    if (map) params.set('map', '1');
    load('?' + params, map);
  });
})();
