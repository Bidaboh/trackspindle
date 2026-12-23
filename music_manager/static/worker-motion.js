/* Independent, silent browser-side activity animation. Saved job progress is
 * still server-owned. HTMX may replace a row at any poll; new decorations
 * join the same monotonic animation phase, not a new checkpoint clock. */
(() => {
  'use strict';
  const key = 'music-manager-worker-motion';
  const valid = new Set(['system', 'on', 'off']);
  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
  const supported = typeof Element.prototype.animate === 'function';
  let preference = 'on';
  let explicitChoice = false;
  let animationFailed = false;
  try {
    const saved = window.localStorage.getItem(key);
    if (valid.has(saved)) { preference = saved; explicitChoice = true; }
  } catch (_) {
    // Browser storage is optional; in-memory preference still works.
  }
  const active = new Map();
  const selector = '.worker-progress.is-playing';
  const pausedByPreference = () => document.documentElement.dataset.akMotion === 'reduce';
  const effective = () => !pausedByPreference() && supported && !animationFailed && ((preference === 'on' && (explicitChoice || !reduced.matches)) || (preference === 'system' && !reduced.matches));

  function phaseFor(id) {
    let hash = 0;
    for (const char of id || '') hash = (Math.imul(hash, 31) + char.charCodeAt(0)) >>> 0;
    return hash % 2400;
  }

  function animateAt(node, frames, duration, offset, easing = 'linear') {
    if (!node) return null;
    // Web Animations run on the browser's animation timeline even if no job
    // progress changed and no network request arrives. Recreated nodes
    // immediately resume at the phase of the same page clock.
    const animation = node.animate(frames, { duration, iterations: Infinity, easing });
    try { animation.currentTime = (performance.now() + offset) % duration; }
    catch (error) { animation.cancel(); throw error; }
    return animation;
  }

  function start(widget) {
    const phase = phaseFor(widget.dataset.workerJob);
    const animations = [];
    const add = (...args) => {
      const animation = animateAt(...args);
      if (animation) animations.push(animation);
    };
    try {
      add(widget.querySelector('.worker-cd'), [
        { transform: 'rotate(0deg)' }, { transform: 'rotate(360deg)' }
      ], 1450, phase);
      widget.querySelectorAll('.worker-note-mover').forEach((note, index) => {
        add(note, [
          { transform: 'translateX(-1.7rem)', opacity: 0 },
          { opacity: 1, offset: 0.08 },
          { opacity: 1, offset: 0.9 },
          { transform: 'translateX(100%)', opacity: 0 }
        ], 2800, phase + index * 1400);
      });
      widget.querySelectorAll('.worker-equalizer i').forEach((bar, index) => {
        add(bar, [
          { transform: 'scaleY(.26)' },
          { transform: 'scaleY(1)', offset: .45 },
          { transform: 'scaleY(.42)', offset: .72 },
          { transform: 'scaleY(.26)' }
        ], 820, phase + index * 175, 'ease-in-out');
      });
    } catch (error) {
      for (const animation of animations) animation.cancel();
      animationFailed = true;
      console.warn('Worker animation could not start', error);
      return;
    }
    active.set(widget, animations);
  }

  function stop(widget, animations) {
    for (const animation of animations) animation.cancel();
    active.delete(widget);
  }

  function updateControls() {
    const enabled = effective();
    let message = enabled ? (active.size ? 'Animated continuously · '+active.size+' active indicators' : 'Enabled for running jobs') : 'Animation off';
    if (pausedByPreference()) message = 'Motion reduced by Accessibility preferences';
    else if (!supported || animationFailed) message = 'Animation unavailable in this browser';
    else if (!enabled && (preference === 'system' || !explicitChoice) && reduced.matches) message = 'Reduced motion requested by your system';
    document.querySelectorAll('[data-worker-motion-control]').forEach(control => {
      control.hidden = false;
      const select = control.querySelector('[data-worker-motion-preference]');
      if (select && select.value !== preference) select.value = preference;
      const status = control.querySelector('[data-worker-motion-status]');
      if (status && status.textContent !== message) status.textContent = message;
    });
  }

  const fills = new Map();
  function updateFills() {
    const seen = new Set();
    document.documentElement.dataset.workerMotion=effective()?'on':'off';
    for (const widget of document.querySelectorAll('[data-worker-job]')) {
      const fill=widget.querySelector('.worker-fill'), progress=widget.querySelector('progress');
      if (!fill || !progress) continue;
      const key=widget.dataset.workerJob, value=progress.value;
      seen.add(key);
      const previous=fills.get(key);
      if (effective() && previous && previous.node!==fill && previous.value!==value) {
        fill.style.transition='none';fill.style.width=previous.value+'%';
        // Establish the old displayed width before animating to the new checkpoint.
        void fill.offsetWidth;fill.style.transition='';
      }
      fill.style.width=value+'%';
      fills.set(key,{node:fill,value});
    }
    for (const key of fills.keys()) if (!seen.has(key)) fills.delete(key);
  }
  function sync() {
    updateFills();
    const enabled = effective() && !document.hidden;
    for (const [widget, animations] of active) {
      if (!enabled || !widget.isConnected || !widget.matches(selector)) stop(widget, animations);
    }
    if (enabled) {
      for (const widget of document.querySelectorAll(selector)) {
        if (animationFailed) break;
        if (!active.has(widget)) start(widget);
      }
      if (animationFailed) {
        for (const [widget, animations] of active) stop(widget, animations);
      }
    }
    updateControls();
  }

  document.addEventListener('change', event => {
    const field = event.target;
    if (!field.matches('[data-worker-motion-preference]') || !valid.has(field.value)) return;
    preference = field.value;
    explicitChoice = true;
    animationFailed = false;
    try { window.localStorage.setItem(key, preference); } catch (_) {}
    sync();
  });
  window.addEventListener('storage', event => {
    if (event.key !== key && event.key !== null) return;
    explicitChoice = valid.has(event.newValue);
    preference = explicitChoice ? event.newValue : 'on';
    sync();
  });
  if (typeof reduced.addEventListener === 'function') reduced.addEventListener('change', sync);
  else reduced.addListener(sync);
  document.addEventListener('trackspindle:motion', sync);
  document.addEventListener('visibilitychange', sync);
  // Poll swaps replace the enclosing queue/worker/status/child-job panels.
  // Do not bind a second timer to those fragments or wait for a new percent.
  document.addEventListener('htmx:afterSwap', sync);
  document.addEventListener('htmx:load', sync);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', sync, { once: true });
  else sync();
})();
