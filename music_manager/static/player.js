(() => {
  const dock = document.getElementById('player-dock'), player = document.getElementById('shared-player');
  if (!dock || !player) return;
  const status = document.getElementById('player-status');
  let original = '', opener = null;
  function goToPlayer() {
    const access = window.TrackAccess;
    if (access) access.focus(play) || access.focus(player) || access.focus(expand);
  }
  const play = document.getElementById('rm-play');
  const expand = document.getElementById('rm-expand');
  function expanded(value) {
    dock.classList.toggle('rm-expanded', value);
    expand.textContent = value ? 'Collapse' : 'Expand';
    expand.setAttribute('aria-expanded', String(value));
  }
  expand.onclick = () => expanded(!dock.classList.contains('rm-expanded'));
  function sync() { play.textContent = player.paused ? 'Play' : 'Pause'; }
  for (const type of ['play','pause','ended','emptied']) player.addEventListener(type, sync);
  play.onclick = () => {
    if (!player.paused) player.pause();
    else player.play().catch(() => expanded(true));
  };
  function load(url, message) {
    player.src = url;
    status.textContent = message;
    player.play().catch(error => {
      if (player.src !== url || !original || error.name === 'AbortError' || player.error) return;
      status.textContent = 'Playback did not start. Press Play to try again.';
    });
  }
  document.addEventListener('click', e => {
    const link = e.target.closest('a[data-play]');
    if (!link || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    e.preventDefault(); original = link.href;
    opener = link;
    document.getElementById('player-title').textContent = link.dataset.title;
    dock.hidden = false;
    load(original, 'Original audio · checked on request');
    window.TrackAccess?.refresh();
    if (e.detail === 0) goToPlayer();
  });
  document.getElementById('player-compatible').addEventListener('click', () => {
    if (original) {const url = new URL(original);url.searchParams.set('compatible','1');load(url.href,'First 90 seconds · compatible MP3 preview');}
  });
  document.getElementById('player-close').addEventListener('click', () => {
    player.pause();player.removeAttribute('src');player.load();dock.hidden = true;expanded(false);original = '';
    const access = window.TrackAccess;
    if (access) {
      access.refresh();
      const replacement = !opener?.isConnected && [...document.querySelectorAll('a[data-play]')]
        .find(link => link.href === opener?.href && access.visible(link));
      access.focus(opener) || access.focus(replacement || null) || access.heading();
    }
    opener = null;
  });
  player.addEventListener('error', () => {
    if (!original || dock.hidden) return;
    expanded(true);
    status.textContent = player.src === original ?
      'Could not play the original. Try the compatible excerpt or reopen the current source.' :
      'The excerpt could not play. Check the current source and sign-in before trying again.';
  });
  const note = document.querySelector('[data-er-preview]');
  if (note) for (const audio of document.querySelectorAll('audio.review-audio')) {
    audio.addEventListener('error', () => {
      note.textContent = audio.id === 'inspection-source' ?
        'Preview unavailable. Try the compatible excerpt or check Reviews for a source scan. This does not establish audio damage.' :
        'The compatible excerpt is unavailable. Check the current review and source before trying again.';
    });
    audio.addEventListener('playing', () => { note.textContent = ''; });
  }
  // Existing review and duplicate inspection players share this one-active rule.
  document.addEventListener('play', e => {
    if (e.target instanceof HTMLMediaElement) document.querySelectorAll('audio').forEach(a => {if (a !== e.target) a.pause();});
  }, true);
})();
