(() => {
  const root = document.getElementById('recording-links');
  if (!root) return;
  const diff = root.querySelector('[data-diff]');
  if (diff) {
    diff.hidden = false;
    diff.addEventListener('click', () => {
      const only = diff.getAttribute('aria-pressed') !== 'true';
      diff.setAttribute('aria-pressed', String(only));
      diff.textContent = only ? 'Show all fields' : 'Differences only';
      root.querySelectorAll('[data-same]').forEach(row => {row.hidden = only;});
      root.querySelector('[data-equal]').hidden = Boolean(root.querySelector('tbody tr:not([hidden])'));
    });
  }
  for (const link of root.querySelectorAll('#directory .queue-pager a')) link.hash = 'directory';
  for (const id of root.querySelectorAll('code[data-copy]')) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'dashboard-button dashboard-button-small rl-copy';
    button.textContent = 'Copy ID';
    button.onclick = async () => {
      try {
        await navigator.clipboard.writeText(id.textContent.trim());
        button.textContent = 'Copied';
      } catch {
        const range = document.createRange();
        range.selectNodeContents(id);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        button.textContent = 'Selected · copy manually';
      }
    };
    id.after(button);
  }
})();
