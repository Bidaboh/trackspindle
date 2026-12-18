(() => {
  if (!window.HTMLDialogElement || !window.fetch) return;
  let pending = false;
  document.addEventListener('submit', async event => {
    const form = event.target;
    if (!form.matches('form[data-confirm]')) return;
    event.preventDefault();
    if (pending) return;
    pending = true;
    const trigger = event.submitter || document.activeElement;
    const data = new FormData(form);
    if (event.submitter?.name) data.append(event.submitter.name, event.submitter.value);
    try {
      const response = await fetch(form.action || location.href, {method:'POST', body:data, credentials:'same-origin'});
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      const panel = page.querySelector('#action-confirmation');
      if (!response.ok || !panel) throw Error('Could not prepare confirmation.');
      const dialog = document.createElement('dialog');
      dialog.className = 'action-dialog';
      dialog.setAttribute('aria-labelledby', 'confirmation-title');
      dialog.append(document.importNode(panel, true));
      dialog.querySelector('[data-dismiss-confirm]').addEventListener('click', e => {e.preventDefault();dialog.close();});
      dialog.addEventListener('close', () => {dialog.remove();pending=false;trigger?.focus();}, {once:true});
      document.body.append(dialog);
      dialog.showModal();
      dialog.querySelector('[data-dismiss-confirm]').focus();
    } catch (_) {
      pending=false;
      // A regular submission prepares the same server confirmation page.
      form.removeAttribute('data-confirm');
      form.requestSubmit(event.submitter || undefined);
      form.setAttribute('data-confirm','');
    }
  });
})();
