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
