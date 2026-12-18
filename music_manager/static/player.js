(() => {
  const dock = document.getElementById('player-dock'), player = document.getElementById('shared-player');
  if (!dock || !player) return;
  const status = document.getElementById('player-status');
  let original = '';
  function load(url, message) {
    player.src = url;
    status.textContent = message;
    player.play().catch(() => {status.textContent = 'Press Play, or try the compatible excerpt if the original cannot play.';});
  }
  document.addEventListener('click', e => {
    const link = e.target.closest('a[data-play]');
    if (!link || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    e.preventDefault(); original = link.href;
    document.getElementById('player-title').textContent = link.dataset.title;
    dock.hidden = false;
    load(original, 'Original audio · checked on request');
  });
  document.getElementById('player-compatible').addEventListener('click', () => {
    if (original) {const url = new URL(original);url.searchParams.set('compatible','1');load(url.href,'First 90 seconds · compatible MP3 preview');}
  });
  document.getElementById('player-close').addEventListener('click', () => {
    player.pause();player.removeAttribute('src');player.load();dock.hidden = true;original = '';
  });
  player.addEventListener('error', () => {if (original) status.textContent = 'Audio unavailable or unsupported. Try a compatible excerpt or reconcile the source.';});
  // Existing review and duplicate inspection players share this one-active rule.
  document.addEventListener('play', e => {
    if (e.target instanceof HTMLMediaElement) document.querySelectorAll('audio').forEach(a => {if (a !== e.target) a.pause();});
  }, true);
})();
