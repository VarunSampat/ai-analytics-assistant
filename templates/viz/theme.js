{% raw %}
/* Theme choice shared by every page: light, dark or follow the device.
   Runs in <head> so the right colours are on before the first paint.
   window.AIATheme: pref(), theme(), set(pref), cycle(), bindButton(el).
   Pages listen for the "aia-theme" event to redraw what they paint
   themselves (the charts). */
(function () {
    'use strict';
    var KEY = 'aia_theme';
    var mq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
    var ICON = { light: '☀️', dark: '🌙', system: '🖥️' };
    var NAME = { light: 'Light', dark: 'Dark', system: 'System' };

    function pref() {
        try { return localStorage.getItem(KEY) || 'system'; } catch (e) { return 'system'; }
    }
    function resolve(p) {
        return p === 'dark' || (p === 'system' && mq && mq.matches) ? 'dark' : 'light';
    }
    var fadeTimer = null;
    function apply(p, animate) {
        var root = document.documentElement;
        var theme = resolve(p);
        if (animate) {
            root.classList.add('theme-anim');
            clearTimeout(fadeTimer);
            fadeTimer = setTimeout(function () { root.classList.remove('theme-anim'); }, 450);
        }
        var changed = root.getAttribute('data-theme') !== theme;
        root.setAttribute('data-theme', theme);
        root.setAttribute('data-theme-pref', p);
        if (changed || animate) {
            try { window.dispatchEvent(new CustomEvent('aia-theme', { detail: { theme: theme, pref: p } })); } catch (e) { /* old browser */ }
        }
    }

    apply(pref(), false);
    // "System" follows the device live; other tabs follow a change made here.
    if (mq && mq.addEventListener) mq.addEventListener('change', function () { if (pref() === 'system') apply('system', true); });
    window.addEventListener('storage', function (e) { if (e.key === KEY) apply(pref(), true); });

    window.AIATheme = {
        pref: pref,
        theme: function () { return document.documentElement.getAttribute('data-theme'); },
        set: function (p) {
            try { localStorage.setItem(KEY, p); } catch (e) { /* private mode */ }
            apply(p, true);
        },
        cycle: function () {
            var order = ['light', 'dark', 'system'];
            var next = order[(order.indexOf(pref()) + 1) % order.length];
            this.set(next);
            return next;
        },
        // A header button: shows the current choice, cycles on click.
        bindButton: function (btn) {
            function draw() {
                var p = pref();
                btn.innerHTML = '<span class="theme-ico">' + ICON[p] + '</span><span class="hidden sm:inline"> ' + NAME[p] + '</span>';
                btn.title = 'Theme: ' + NAME[p] + ' (click to change)';
                btn.setAttribute('aria-label', btn.title);
            }
            btn.addEventListener('click', function () { window.AIATheme.cycle(); });
            window.addEventListener('aia-theme', draw);
            draw();
        },
    };
})();
{% endraw %}
