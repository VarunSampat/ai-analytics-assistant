{% raw %}
/* Sign-in shared by the chat and the dashboards. The login token is kept in
   localStorage so both pages (and new tabs) stay signed in for a week.
   window.AIAAuth
     get() / save(user) / clear()
     api(path, {method, body}) -> parsed JSON; throws Error (with .status)
     onSignedOut: set by a page to react when the token is rejected (401). */
(function () {
    'use strict';
    const KEY = 'aia_auth';

    function get() {
        try { return JSON.parse(localStorage.getItem(KEY) || 'null'); } catch (e) { return null; }
    }
    function save(user) {
        try { localStorage.setItem(KEY, JSON.stringify(user)); } catch (e) { /* private mode */ }
    }
    function clear() {
        try { localStorage.removeItem(KEY); } catch (e) { /* ignore */ }
    }

    async function api(path, opts) {
        opts = opts || {};
        const user = get();
        const headers = { 'Content-Type': 'application/json' };
        if (user && user.token) headers.Authorization = 'Bearer ' + user.token;
        const res = await fetch(path, {
            method: opts.method || 'GET',
            headers,
            body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
        });
        let data = null;
        try { data = await res.json(); } catch (e) { /* empty body */ }
        if (res.status === 401) {
            clear();
            if (window.AIAAuth.onSignedOut) window.AIAAuth.onSignedOut();
        }
        if (!res.ok) {
            const err = new Error((data && data.detail) || `Request failed (${res.status})`);
            err.status = res.status;
            throw err;
        }
        return data;
    }

    window.AIAAuth = { get, save, clear, api, onSignedOut: null };
})();
{% endraw %}
