(() => {
  function reveal() {
    for (const button of document.querySelectorAll('[data-er-copy]')) button.hidden = false;
  }
  document.addEventListener('click', async event => {
    const button = event.target.closest('[data-er-copy]');
    if (!button) return;
    const text = button.previousElementSibling;
    const status = button.nextElementSibling;
    try {
      await navigator.clipboard.writeText(text.textContent);
      status.textContent = 'Summary copied.';
    } catch {
      if (!text.isConnected) return;
      const range = document.createRange();
      range.selectNodeContents(text);
      const selection = window.getSelection();
      if (selection) {
        selection.removeAllRanges();
        selection.addRange(range);
      }
      status.textContent = 'Use your browser’s Copy command on the summary above.';
    }
  });
  document.addEventListener('htmx:afterSwap', reveal);
  reveal();
})();
