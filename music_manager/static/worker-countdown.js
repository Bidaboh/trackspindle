// Countdown only to the next expected sample. Never invent a decision.
(() => {
  const root = document.querySelector('[data-live="worker-manager"]');
  if (!root) return;
  let deadline, previous;
  function update() {
    const node = root.querySelector('[data-worker-ms]');
    if (!node || document.hidden) return;
    if (node !== previous) {
      previous = node;
      deadline = performance.now() + Number(node.dataset.workerMs);
    }
    const seconds = Math.ceil((deadline-performance.now())/1000);
    const value = seconds > 0 ? seconds+' s' : 'Awaiting update';
    if (node.textContent !== value) node.textContent = value;
  }
  document.addEventListener('htmx:afterSwap',update);
  document.addEventListener('visibilitychange',update);
  window.setInterval(update, 1000);
  update();
})();
