(() => {
  const form=document.getElementById('review-inbox');
  if (!form) return;
  for (const button of form.querySelectorAll('[data-more]')) {
    const extra=document.getElementById(button.getAttribute('aria-controls'));
    const row=button.closest('tr');
    if (!extra || !row) continue;
    extra.hidden=true;
    button.hidden=false;
    row.addEventListener('click',event=>{
      if (!button.contains(event.target) && !TrackTables.rowClick(event)) return;
      extra.hidden=!extra.hidden;
      TrackTables.disclosure(button,!extra.hidden,row.querySelector('.ri-file').firstChild.textContent);
    });
  }
  const master=form.querySelector('[data-select-all] input');
  if (master) TrackTables.bounded({
    root:form.closest('.ri'),form,master,items:[...form.querySelectorAll('[name=review]')],
    actions:form.querySelector('[data-actions]'),clear:form.querySelector('[data-clear]'),
    counter:form.querySelector('[data-count]')
  });
  const preview=form.querySelector('[data-selected-preview]');
  if (preview) {
    const update=()=>{ preview.hidden=!form.querySelector('[data-identity]:checked'); };
    form.addEventListener('change',update);
    form.querySelector('[data-clear]').addEventListener('click',update);
    window.addEventListener('pageshow',update);
    update();
  }
})();
