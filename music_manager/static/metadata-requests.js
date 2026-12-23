(() => {
  const center = document.querySelector('[data-metadata-center]');
  if (center) {
    // Row expansion is local, keyed by request identity. Live responses can
    // replace a page while retaining disclosure state for its visible rows.
    const expanded = new Set();
    function applyExpansion() {
      const visible = new Set();
      center.querySelectorAll('[data-metadata-row]').forEach(row => {
        const key = row.dataset.metadataRow;
        visible.add(key);
        const button = row.querySelector('[data-metadata-toggle]');
        if (!button) return;
        const panel = document.getElementById(button.getAttribute('aria-controls'));
        if (!panel) return;
        const open = expanded.has(key);
        panel.hidden = !open;
        button.hidden = false;
        TrackTables.disclosure(button,open,row.querySelector('a.fw-semibold')?.textContent);
      });
      for (const key of expanded) if (!visible.has(key)) expanded.delete(key);
    }
    center.addEventListener('click', event => {
      const row = event.target.closest('[data-metadata-row]');
      if (!row) return;
      const toggle = event.target.closest('[data-metadata-toggle]');
      if (!toggle && !TrackTables.rowClick(event)) return;
      const key = row.dataset.metadataRow;
      expanded.has(key) ? expanded.delete(key) : expanded.add(key);
      applyExpansion();
    });
    document.addEventListener('htmx:afterSwap', applyExpansion);
    applyExpansion();
  }
  const form = document.querySelector('[data-metadata-create]');
  if (!form) return;
  const application = form.querySelector('[data-metadata-application]');
  const title = form.querySelector('[data-metadata-mode-summary]');
  const effect = form.querySelector('[data-metadata-effect]');
  const labels = {'enrich': 'Enrich catalog only', 'apply': 'Apply existing catalog metadata',
                  'enrich_apply': 'Enrich, then apply'};
  function update() {
    let mode = form.querySelector('input[name="mode"]:checked:not(:disabled)');
    if (!mode) {
      mode = form.querySelector('input[name="mode"][value="enrich"]');
      if (mode && !mode.disabled) mode.checked = true;
    }
    if (!mode) return;
    const applies = mode.value !== 'enrich';
    if (application) {
      application.hidden = !applies;
      application.disabled = !applies;
    }
    title.textContent = labels[mode.value];
    const share = form.querySelector('input[name="refresh_share"]');
    const restart = form.querySelector('input[name="restart_failed"]');
    effect.textContent = applies ? 'Eligible manager-installed copies only' +
      (share?.checked ? ' · Existing share refresh requested' : '') +
      (restart?.checked ? ' · Safe restart requested' : '') : 'Catalog only · No media writes';
  }
  form.addEventListener('change', update);
  update();
})();
