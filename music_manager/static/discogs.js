(() => {
  const form = document.getElementById('discogs-form');
  if (!form) return;
  const result = document.getElementById('discogs-result');
  const buttons = form.querySelectorAll('[type=submit]');
  let request, expiry, deadline = 0;
  function clear() {
    request?.abort();
    request = null;
    clearTimeout(expiry);
    deadline = 0;
    result.replaceChildren();
    form.elements.release.value = '';
    buttons.forEach(button => button.disabled = false);
  }
  async function load(action, page = 1) {
    const data = new FormData(form);
    data.set('action', action);
    data.set('page', page);
    const id = data.get('release');
    clear();
    if (action === 'compare') form.elements.release.value = id;
    const current = request = new AbortController();
    buttons.forEach(button => button.disabled = true);
    result.textContent = 'Looking up releases…';
    deadline = Date.now() + 3600000;
    expiry = setTimeout(clear, 3600000);
    try {
      const response = await fetch(form.action, {method:'POST', body:data, cache:'no-store',
        redirect:'error', signal:current.signal, credentials:'same-origin'});
      if (!response.ok || response.headers.get('X-Music-Comparison') !== 'discogs') throw new Error();
      const fragment = await response.text();
      if (request === current && Date.now() < deadline) result.innerHTML = fragment;
    } catch {
      if (request === current) result.textContent = 'Review unavailable. Reload to check the source and session.';
    } finally {
      if (request === current) buttons.forEach(button => button.disabled = false);
    }
  }
  form.addEventListener('input', event => {
    if (event.target.name === 'artist' || event.target.name === 'album') clear();
  });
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
