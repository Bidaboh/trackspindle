(() => {
  const form = document.getElementById('discogs-form');
  if (!form) return;
  const result = document.getElementById('discogs-result');
  const buttons = form.querySelectorAll('[type=submit]');
  const queryFields = ['mode', 'artist', 'album', 'track_artist', 'track', 'barcode'];
  const fields = [...queryFields, 'first', 'second', 'release'];
  let request, expiry, deadline = 0;
  function invalidate() {
    request?.abort();
    request = null;
    result.replaceChildren();
    buttons.forEach(button => button.disabled = false);
  }
  function clear() {
    invalidate();
    clearTimeout(expiry);
    deadline = 0;
    form.elements.release.value = '';
  }
  async function load(action, page = 1) {
    if (action === 'compare') invalidate();
    else clear();
    const data = new FormData(form);
    data.set('action', action);
    data.set('page', page);
    const current = request = new AbortController();
    function stillCurrent() {
      if (request !== current || current.signal.aborted || window.TrackSession.ended ||
          !form.isConnected || !result.isConnected) return false;
      if (Date.now() >= deadline) {
        clear();
        return false;
      }
      if (fields.some(key => form.elements.namedItem(key).value !== data.get(key))) {
        invalidate();
        return false;
      }
      return true;
    }
    buttons.forEach(button => button.disabled = true);
    result.textContent = 'Looking up releases…';
    clearTimeout(expiry);
    deadline = Date.now() + 3600000;
    expiry = setTimeout(clear, 3600000);
    try {
      const response = await window.TrackSession.preview(form.action, {body:data, signal:current.signal});
      if (!response.ok || response.headers.get('X-Music-Comparison') !== 'discogs') throw new Error();
      const fragment = await response.text();
      if (stillCurrent()) result.innerHTML = fragment;
    } catch {
      if (stillCurrent()) result.textContent = 'Review unavailable. Reload to check the source and session.';
    } finally {
      if (stillCurrent()) buttons.forEach(button => button.disabled = false);
    }
  }
  function changed(event) {
    if (queryFields.includes(event.target.name)) clear();
    else if (fields.includes(event.target.name)) invalidate();
  }
  form.addEventListener('input', changed);
  form.addEventListener('change', changed);
  form.addEventListener('reset', clear);
  form.addEventListener('submit', event => {
    event.preventDefault();
    load(event.submitter?.value || 'search');
  });
  result.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (button?.dataset.release) {
      form.elements.release.value = button.dataset.release;
      load('compare');
    } else if (button?.dataset.page) load('search', button.dataset.page);
  });
  document.getElementById('discogs-clear').addEventListener('click', clear);
  window.addEventListener('pagehide', clear);
  document.addEventListener('visibilitychange', () => {
    if (deadline && Date.now() >= deadline) clear();
  });
  clear();
})();
