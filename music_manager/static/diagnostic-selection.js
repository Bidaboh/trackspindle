(() => {
  const form = document.getElementById('diagnostic-selection');
  if (!form || !window.TrackTables) return;
  TrackTables.bounded({
    root: form.closest('#cases'), form,
    master: form.querySelector('[data-master] input'),
    items: [...form.querySelectorAll('[name="review"]')],
    actions: form.querySelector('[data-actions]'),
    clear: form.querySelector('[data-clear]'),
    counter: form.querySelector('[data-count]')
  });
})();
