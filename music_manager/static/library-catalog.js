/* Accessible, keyed row disclosures; links and form controls retain native behavior. */
(() => {
  const buttons = new Map();
  for (const button of document.querySelectorAll('[data-library-toggle]')) {
    const key = button.dataset.libraryToggle;
    const context = document.getElementById(button.getAttribute('aria-controls'));
    if (!context) continue;
    buttons.set(key, [button, context]);
    context.hidden = !context.hasAttribute('data-initial-open');
    button.hidden = false;
    TrackTables.disclosure(button,!context.hidden,button.dataset.atSubject);
  }
  // Keep the ordinary results link usable without JS or after a failed request.
  async function loadOutcomes(link) {
    const target = link.parentElement;
    const session = window.TrackSession;
    if (target.hasAttribute('aria-busy') || !window.fetch || !session?.read || session.ended) return;
    const current = () => !session.ended && target.isConnected && link.parentElement === target;
    target.setAttribute('aria-busy', 'true');
    link.textContent = 'Loading recorded outcomes…';
    try {
      const response = await session.read(link.href);
      if (!response.ok || response.redirected) throw Error();
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (!current()) return;
      const results = page.getElementById(target.id)?.querySelector('[data-profile-results]');
      if (!results) throw Error();
      const focused=target.contains(document.activeElement);
      target.replaceChildren(document.importNode(results,true));
      if (focused) window.TrackAccess?.focus(target);
    } catch {
      if (current()) link.textContent = 'Could not load outcomes. Open results page';
    } finally {
      if (target.isConnected && !session.ended) target.removeAttribute('aria-busy');
    }
  }
  function toggle(key) {
    const pair = buttons.get(key);
    if (!pair) return;
    const [button, context] = pair;
    context.hidden = !context.hidden;
    TrackTables.disclosure(button,!context.hidden,button.dataset.atSubject);
    const link = context.querySelector('[data-profile-load]');
    if (!context.hidden && link) loadOutcomes(link);
  }
  // An automatic operation-status swap must not remove a focused control.
  document.addEventListener('htmx:beforeRequest', event => {
    if (event.detail.elt?.id === 'library-operations' && document.hidden) event.preventDefault();
  });
  document.addEventListener('htmx:beforeSwap', event => {
    if (event.detail.target?.id === 'library-operations' &&
        event.detail.target.contains(document.activeElement)) event.detail.shouldSwap = false;
  });
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-library-toggle]');
    if (button) { toggle(button.dataset.libraryToggle); return; }
    if (!TrackTables.rowClick(event)) return;
    const row = event.target.closest('[data-library-row]');
    if (row) toggle(row.dataset.libraryRow);
  });
})();

// Only request covers near the viewport, including after a table/card layout change.
(() => {
  const links = document.querySelectorAll('[data-edition-cover]');
  if (!links.length) return;
  const waiting = new Set();
  const retries = new Map();
  let active = 0;
  const observer = window.IntersectionObserver && new IntersectionObserver(entries => {
    for (const {target, isIntersecting} of entries) {
      if (isIntersecting && retries.has(target)) waiting.add(target);
      else waiting.delete(target);
    }
    drain();
  }, {rootMargin: '320px 0px'});

  function drain() {
    if (document.hidden || window.TrackSession?.ended) return;
    while (active < 2 && waiting.size) {
      const link = Array.from(waiting).find(item => item.getClientRects().length);
      if (!link) break;
      waiting.delete(link);
      const attempt = retries.get(link);
      retries.delete(link);
      observer?.unobserve(link);
      active++;
      const image = new Image();
      image.alt = link.getAttribute('aria-label');
      image.decoding = 'async';
      if (link.classList.contains('edition-thumb')) image.className = 'edition-thumb rounded';
      function finish(ok) {
        image.onload = image.onerror = null;
        active--;
        if (link.isConnected && !window.TrackSession?.ended) {
          if (ok) link.replaceChildren(image);
          else if (attempt < 2) {
            // Respect the server's three-second busy delay without blocking other covers.
            const delay = 3000 * (attempt + 1) + Math.random() * 500;
            setTimeout(() => schedule(link, attempt + 1), delay);
          } else {
            link.title = 'Cover unavailable. Open edition';
            link.setAttribute('aria-label', image.alt + ' unavailable. Open edition');
            link.textContent = '♫';
          }
        }
        drain();
      }
      image.onload = () => finish(true);
      image.onerror = () => finish(false);
      image.src = link.dataset.editionCover;
    }
  }

  function schedule(link, attempt) {
    if (!link.isConnected || window.TrackSession?.ended) return;
    retries.set(link, attempt);
    if (observer) observer.observe(link);
    else {
      waiting.add(link);
      drain();
    }
  }
  for (const link of links) schedule(link, 0);
  document.addEventListener('visibilitychange', drain);
  if (!observer) window.addEventListener('resize', drain);
})();
