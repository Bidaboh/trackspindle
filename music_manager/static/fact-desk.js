(() => {
  const root = document.querySelector('[data-facts]');
  if (!root) return;
  const search = root.querySelector('[data-search]');
  const input = search.querySelector('input');
  const filter = search.querySelector('select');
  const groups = root.querySelectorAll('[data-group]');
  const list = root.querySelector('.cme-fields');
  const current = list.querySelector('[aria-current]');
  const stateKey = 'catalogFields';
  const saved = history.state?.[stateKey];
  if (saved) {
    input.value = saved.text;
    filter.value = saved.flag;
  }
  function display() {
    const text = input.value.trim().toLowerCase();
    let total = 0;
    groups.forEach(group => {
      const category = group.querySelector('h3').textContent;
      let hits = 0;
      group.querySelectorAll('a').forEach(link => {
        const flags = link.dataset.flags.split('|');
        const match = filter.value === 'restricted'
          ? flags.includes('Withheld') || flags.includes('Unreviewed')
          : !filter.value || flags.includes(filter.value);
        link.hidden = !match || !(category + ' ' + link.querySelector('strong').textContent).toLowerCase().includes(text);
        if (!link.hidden) hits++;
      });
      group.hidden = !hits;
      total += hits;
    });
    search.querySelector('[data-results]').textContent = total ? total + ' matching fields' : 'No matching fields. Clear the search or change the filter.';
  }
  function remember() {
    display();
    history.replaceState({...history.state, [stateKey]: {text: input.value, flag: filter.value}}, '');
  }
  search.hidden = false;
  display();
  input.addEventListener('input', remember);
  filter.addEventListener('change', remember);
  if (current) list.scrollTop = Math.max(0, current.getBoundingClientRect().top - list.getBoundingClientRect().top - 60);
  root.querySelectorAll('[data-open]').forEach(link => link.addEventListener('click', () => {
    document.getElementById(link.dataset.open).open = true;
  }));
  root.querySelectorAll('[data-add]').forEach(button => {
    button.hidden = false;
    button.addEventListener('click', () => {
      const row = button.parentElement.querySelector('[data-blank]').cloneNode(true);
      row.removeAttribute('data-blank');
      row.querySelectorAll('input,textarea').forEach(control => {control.value = '';});
      button.before(row);
      row.dispatchEvent(new Event('input', {bubbles:true}));
      row.querySelector('input,textarea').focus();
    });
  });
  const editor = root.querySelector('[data-editor]');
  if (!editor) return;
  const mode = editor.querySelector('[name=credit_mode],[name=lyric_mode]');
  if (mode) {
    const showMode = () => {
      const json = mode.value === 'json';
      editor.querySelector('[data-json]').open = json;
      editor.querySelectorAll('[data-rows],fieldset').forEach(row => {
        row.hidden = json;
        row.querySelectorAll('input,textarea').forEach(control => {control.disabled = json;});
      });
      editor.querySelector('[data-json] textarea').disabled = !json;
    };
    showMode();
    mode.addEventListener('change', showMode);
  }
  let dirty = false;
  editor.addEventListener('input', () => {dirty = true;});
  editor.addEventListener('change', () => {dirty = true;});
  window.addEventListener('beforeunload', event => {
    if (dirty && !window.TrackSession?.ended) {
      event.preventDefault();
      event.returnValue = true;
    }
  });
  document.addEventListener('trackspindle:approved', event => {
    if (event.detail.source === editor) dirty = false;
  });
})();
