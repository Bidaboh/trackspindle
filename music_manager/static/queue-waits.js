// Use the server's remaining delay so a client clock offset cannot change eligibility.
(() => {
  const deadlines = new WeakMap(), notified = new WeakSet();
  let timer;
  function tick() {
    clearTimeout(timer);
    if (document.hidden) return;
    const nodes = document.querySelectorAll('[data-wait-seconds]');
    const now = performance.now();
    let next = Infinity, expired = false;
    for (const node of nodes) {
      if (!deadlines.has(node)) deadlines.set(node, now + Number(node.dataset.waitSeconds)*1000);
      const remaining = deadlines.get(node) - now;
      if (!Number.isFinite(remaining)) continue;
      const label = remaining > 0 ? Math.ceil(remaining/1000) + 's' : '0s (awaiting refresh)';
      if (node.textContent!==label) node.textContent=label;
      if (remaining > 0) next = Math.min(next, remaining);
      else if (!notified.has(node)) {
        notified.add(node);
        expired=true;
      }
    }
    // One signal for simultaneous deadlines. The view owns admission,
    // selection holds, rate limiting and any read already in flight.
    if (expired) document.dispatchEvent(new Event('trackspindle:delay-expired'));
    if (Number.isFinite(next)) timer=setTimeout(tick, Math.min(1000, Math.ceil(next)));
  }
  document.addEventListener('htmx:afterSwap', tick);
  document.addEventListener('visibilitychange', tick);
  window.addEventListener('pagehide', ()=>clearTimeout(timer));
  window.addEventListener('pageshow', event=>{if (event.persisted) tick();});
  tick();
})();
