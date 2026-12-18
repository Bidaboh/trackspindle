// Use the server's remaining delay so a client clock offset cannot change eligibility.
(() => {
  const starts = new WeakMap();
  let timer;
  function tick() {
    const nodes = document.querySelectorAll('[data-wait-seconds]');
    const now = performance.now();
    let active = false;
    for (const node of nodes) {
      if (!starts.has(node)) starts.set(node, now);
      const left = Number(node.dataset.waitSeconds) - Math.floor((now - starts.get(node)) / 1000);
      node.textContent = left > 0 ? left + 's' : '0s (awaiting refresh)';
      if (left > 0) active = true;
    }
    clearTimeout(timer);
    if (active && !document.hidden) timer = setTimeout(tick, 1000);
  }
  document.addEventListener('htmx:afterSwap', tick);
  document.addEventListener('visibilitychange', tick);
  tick();
})();
