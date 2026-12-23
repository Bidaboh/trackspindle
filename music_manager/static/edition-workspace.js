(() => {
  const desk = document.querySelector('#edition-workspace');
  if (!desk) return;
  const editor = desk.querySelector('#le-editor');
  const field = name => editor.elements.namedItem(name);
  const id = field('album') || field('recording');
  const selected = desk.querySelector('[data-selection]');
  const modal = desk.querySelector('.le-picker');
  const content = modal.querySelector('[data-content]');
  const leave = e => { e.preventDefault(); e.returnValue = true; };
  const dirty = () => window.addEventListener('beforeunload', leave);
  const clean = () => window.removeEventListener('beforeunload', leave);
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
    }
  }
  if (id) {
    const clear = editor.querySelector('[data-new]');
    clear.hidden = false;
    clear.onclick = () => {
      id.value = '';
      selected.textContent = clear.textContent;
      refresh();
      dirty();
    };
    id.oninput = () => {
      selected.textContent = id.value.trim() ? 'Check this ID in the preview.' : clear.textContent;
    };
    if (id.value && !selected.dataset.known) selected.textContent = 'Check this ID in the preview.';
  }
  refresh();
  editor.addEventListener('input', () => {refresh();dirty();});
  editor.addEventListener('invalid', e => {
    const parent = e.target.closest('details');
    if (parent) parent.open = true;
  }, true);
  document.addEventListener('submit', e => {
    if (!e.defaultPrevented && (e.target === editor || e.target.closest('#action-confirmation'))) clean();
  });
  if (!window.fetch || !modal.showModal) return;
  let sequence = 0;
  async function load(url, map = false) {
    const serial = ++sequence;
    if (!map) {
      if (!modal.open) modal.showModal();
      content.textContent = 'Searching…';
    }
    try {
      const response = await fetch(url, {headers:{'X-Edition':'1'}, credentials:'same-origin'});
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      const result = doc.querySelector(map ? '[data-map]' : '[data-results]');
      if (serial !== sequence) return;
      if (!response.ok || !result) throw Error();
      const fragment = document.importNode(result, true);
      if (map) {
        desk.querySelector('[data-map]').replaceWith(fragment);
        fragment.querySelector('input')?.focus({preventScroll:true});
      } else {
        content.replaceChildren(fragment);
        modal.scrollTop = 0;
        content.querySelector('input[type=search]')?.focus();
      }
    } catch {
      if (serial !== sequence) return;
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
      dirty();
      field('title').focus();
    } else if (id && a.dataset.pick === id.name) {
      e.preventDefault();
      id.value = a.dataset.key;
      selected.textContent = a.dataset.name + ' · ' + a.dataset.artist;
      if (id.name === 'album') {
        if (!field('name').value) field('name').value = a.dataset.name;
        if (!field('credit').value && a.dataset.artist !== 'Unknown artist') field('credit').value = a.dataset.artist;
      } else if (!field('title').value) field('title').value = a.dataset.name;
      refresh();
      dirty();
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
