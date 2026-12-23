(() => {
  const panel = document.querySelector('[data-signin]');
  if (!panel) return;
  panel.querySelectorAll('[data-reveal]').forEach(button => {
    const input = document.getElementById(button.dataset.reveal);
    if (!input) return;
    button.hidden = false;
    button.setAttribute('aria-controls', input.id);
    const label = input.labels?.[0]?.textContent || 'password';
    const update = () => {
      button.textContent = input.type === 'password' ? 'Show' : 'Hide';
      button.setAttribute('aria-label', button.textContent + ' ' + label);
    };
    button.addEventListener('click', () => {
      input.type = input.type === 'password' ? 'text' : 'password';
      update();
    });
    window.addEventListener('pagehide', () => { input.type = 'password'; update(); });
    update();
  });
  const use = panel.querySelector('[data-zone]');
  if (use && window.Intl) {
    const name = Intl.DateTimeFormat().resolvedOptions().timeZone;
    const field = panel.querySelector('[name=TIMEZONE]');
    if (name && Array.from(field.list.options).some(item => item.value === name)) {
      use.textContent = 'Use browser timezone · ' + name;
      use.hidden = false;
      use.addEventListener('click', () => { field.value = name; field.focus(); });
    }
  }
  const problem = panel.querySelector('[aria-invalid=true], [role=alert], .errorlist');
  if (problem) {
    if (!problem.matches('input')) problem.tabIndex = -1;
    problem.focus();
  }
})();
