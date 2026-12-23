(() => {
  const role = document.getElementById('new-role');
  if (role) {
    const help = document.getElementById('role-help');
    function describeRole() {
      const admin = role.value === '1';
      help.textContent = admin ?
        'This administrator will be able to manage files, processing, backups and viewer accounts.' :
        'Viewers can browse the library, queue and reviews without changing catalog data or processing.';
      help.classList.toggle('alert', admin);
      help.classList.toggle('alert-warning', admin);
    }
    role.addEventListener('change', describeRole);
    window.addEventListener('pageshow', describeRole);
    describeRole();
  }

  // Keep the server-rendered disclosure usable on its own without scripting.
  document.querySelectorAll('tr[data-account]').forEach((row, index) => {
    const details = row.querySelector('details');
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.dataset.atToggle='';
    toggle.className = 'dashboard-button dashboard-button-small';
    const panel = document.createElement('tr');
    panel.className = 'account-expanded';
    panel.id = 'account-panel-' + index;
    const cell = panel.insertCell();
    cell.colSpan = 4;
    cell.append(details.querySelector('.account-info'));
    toggle.setAttribute('aria-controls', panel.id);
    function expand(open) {
      panel.hidden = !open;
      row.classList.toggle('account-selected', open);
      TrackTables.disclosure(toggle,open,row.querySelector('th').textContent);
    }
    expand(details.open);
    details.replaceWith(toggle);
    row.after(panel);
    toggle.addEventListener('click', () => expand(panel.hidden));
    row.addEventListener('click', event => {
      if (!TrackTables.rowClick(event)) return;
      expand(panel.hidden);
    });
  });
})();
