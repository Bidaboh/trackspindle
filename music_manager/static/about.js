(() => {
  const copy = document.getElementById('copy-version');
  if (copy) {
    copy.hidden = false;
    copy.addEventListener('click', async () => {
      const version = document.getElementById('source-version');
      const status = document.getElementById('copy-result');
      try {
        await navigator.clipboard.writeText(version.textContent);
        status.textContent = 'Source version copied.';
      } catch {
        const range = document.createRange();
        range.selectNodeContents(version);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        status.textContent = 'Version selected. Use Copy on your device.';
      }
    });
  }

  const query = document.getElementById('credit-query');
  const groups = document.querySelectorAll('#software-credits [data-components]');
  function filter() {
    const terms = query.value.toLowerCase().trim().split(/\s+/);
    let matches = 0;
    for (const group of groups) {
      const category = group.querySelector('h3').textContent;
      let count = 0;
      for (const link of group.querySelectorAll('a')) {
        const text = (category + ' ' + link.textContent).toLowerCase();
        link.hidden = !terms.every(term => text.includes(term));
        if (!link.hidden) count++;
      }
      group.hidden = count === 0;
      matches += count;
    }
    document.getElementById('credit-count').textContent = matches ?
      matches + (matches === 1 ? ' component' : ' components') : 'No matches. Clear the search to see all credits.';
  }
  document.getElementById('credit-filter').hidden = false;
  query.addEventListener('input', filter);
  filter();
})();
