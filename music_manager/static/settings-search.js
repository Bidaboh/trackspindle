(() => {
  const label = document.getElementById('settings-search');
  const field = label.querySelector('input');
  const sections = [...document.querySelectorAll('.settings-section')];
  const normalize = text => text.toLowerCase().replace(/[_-]/g, ' ');
  function filter() {
    const terms = normalize(field.value).trim().split(/\s+/);
    let matches = 0;
    for (const section of sections) {
      const category = section.querySelector('h2').textContent;
      let shown = 0;
      for (const row of section.querySelectorAll('.setting-row,.output-setting')) {
        const text = normalize(category + ' ' + row.textContent);
        row.hidden = !terms.every(term => text.includes(term));
        if (!row.hidden) shown++;
      }
      section.hidden = !shown;
      matches += shown;
    }
    document.getElementById('settings-result').textContent = field.value.trim() ?
      (matches ? matches + ' matching settings or output profiles' : 'No matches. Try fewer words.') : '';
  }
  label.hidden = false;
  field.addEventListener('input', filter);
  document.querySelector('.settings-links').addEventListener('click', event => {
    if (event.target.closest('a')) { field.value = ''; filter(); }
  });
  const target = document.getElementById(location.hash.slice(1));
  if (target?.matches('.output-setting')) target.open = true;
  filter();
})();
