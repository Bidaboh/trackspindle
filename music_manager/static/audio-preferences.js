// Device-local listening preference shared by all native audio previews.
// Audio sources, playback position and play/pause state are never changed here.
(() => {
    "use strict";
    const key = "music-manager.audio-preferences.v1";
    const defaults = { volume: 1, muted: false };
    const selector = "audio[controls]";
    const initialized = new WeakSet();

    function readPreference() {
        try {
            const value = JSON.parse(localStorage.getItem(key));
            if (value && typeof value.volume === "number" &&
                Number.isFinite(value.volume) && value.volume >= 0 &&
                value.volume <= 1 && typeof value.muted === "boolean") {
                return { volume: value.volume, muted: value.muted };
            }
        } catch {
            // Storage can be unavailable or contain outdated/invalid data.
        }
        return null;
    }

    let preference = readPreference() || defaults;

    function apply(player) {
        initialized.add(player);
        if (player.volume !== preference.volume) player.volume = preference.volume;
        if (player.muted !== preference.muted) player.muted = preference.muted;
    }

    function syncPlayers(onlyNew = false) {
        document.querySelectorAll(selector).forEach(player => {
            if (!onlyNew || !initialized.has(player)) apply(player);
        });
    }

    // volumechange does not bubble; listen in the capture phase.
    document.addEventListener("volumechange", event => {
        const player = event.target;
        if (!(player instanceof HTMLAudioElement) || !player.matches(selector)) return;
        if (!initialized.has(player)) {
            apply(player);
            return;
        }
        const next = { volume: player.volume, muted: player.muted };
        // Programmatic synchronization also emits volumechange.
        if (next.volume === preference.volume && next.muted === preference.muted) return;
        preference = next;
        try {
            localStorage.setItem(key, JSON.stringify(preference));
        } catch {
            // Synchronize the current page even if persistence is blocked.
        }
        syncPlayers();
    }, true);

    window.addEventListener("storage", event => {
        if (event.key === key || event.key === null) {
            preference = readPreference() || defaults;
            syncPlayers();
        }
    });
    window.addEventListener("pageshow", () => {
        // Also restore when navigating back to a cached page.
        preference = readPreference() || preference;
        syncPlayers();
    });
    document.addEventListener("htmx:load", () => syncPlayers(true));
    syncPlayers();
})();
