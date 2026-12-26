{% raw %}
/* The words the pages use for the three kinds of dashboard (flag
   PINBOARD_NAMES). The app is mostly used by sales people, so the names say
   only what they need to know:
     Dashboards   built in, numbers checked: badge "✓ Verified"
     Pinboards    answers pinned from chat: Team pinboards (everyone) and
                  My pinboards (this login)
     My view      your own layout of a verified table, same numbers
   Each entry is [today's words, the new words]; a function takes the
   values the sentence needs (already escaped by the caller where they go
   into HTML). A page calls AIAWords.use(flags) once its flags are in;
   before that, and while the flag is off, the old words show.
     window.AIAWords
       use(flags) -> true when the new words are on; relabels [data-w] (inner
                     HTML), [data-wt] (title) and [data-wp] (placeholder)
       w(key, ...values) -> the words for key */
(function () {
    'use strict';
    const s = (n) => (n === 1 ? '' : 's');
    const W = {
        // header links to the pinned-answer page
        'nav.pinboards': ['▦<span class="hidden sm:inline"> Dashboards</span>', '📌<span class="hidden sm:inline"> Pinboards</span>'],
        'nav.pinboardsHome': ['▦<span class="hidden sm:inline"> Saved dashboards</span>', '📌<span class="hidden sm:inline"> Pinboards</span>'],

        // a built-in dashboard
        'badge.verified': ['⭐ Fixed dashboard', '✓ Verified'],
        'badge.verifiedTitle': ['', 'Numbers checked against QuickSight and the agreed business rules'],
        'home.fixedGroup': ['Standard dashboards', 'Dashboards'],
        'home.savedGroup': ['Saved dashboards', 'Pinboards & my views'],

        // your own layout of a verified table (app/copies.py)
        'view.barTitle': [(name) => `✎ My copy: ${name}`, (name) => `✎ My view: ${name}`],
        'view.barNote': [(base) => `Your own view of ${base}, with the same data. The standard table is unchanged.`,
                         (base) => `Your own layout of ${base}, same numbers. The verified table is unchanged.`],
        'view.delete': ['Delete copy', 'Delete view'],
        'view.standard': ['Standard table', 'Verified table'],
        'view.deleteConfirm': [(name) => `Delete your copy “${name}”? The standard table is not affected.`,
                               (name) => `Delete your view “${name}”? The verified table is not affected.`],
        'view.editTitle': ['Choose, order and rename the columns, then save your own copy. The standard table stays as it is.',
                           'Choose, order and rename the columns, then save your own view. The verified table stays as it is.'],
        'view.editorNote': ['Saved as your own copy, with the same data and numbers. The standard table stays as it is for everyone.',
                            'Saved as your own view, with the same numbers. The verified table stays as it is for everyone.'],
        'view.nameLabel': ['Name of your copy', 'Name of your view'],
        'view.defaultName': [(base) => `${base} (my copy)`, (base) => `${base} (my view)`],
        'view.saveNew': ['Save as new copy', 'Save as new view'],
        'view.saveMine': ['Save as my copy', 'Save as my view'],
        'view.needName': ['Give your copy a name.', 'Give your view a name.'],
        'view.saved': [(name, home) => `Saved as your copy “${name}”.${home ? ' It is on Home under Saved dashboards.' : ''}`,
                       (name, home) => `Saved as your view “${name}”.${home ? ' It is on Home under Pinboards & my views.' : ''}`],
        'view.savedAgain': ['Your copy is saved', 'Your view is saved'],
        'view.saveFailed': ['Your copy could not be saved.', 'Your view could not be saved.'],
        'view.deleteFailed': ['The copy could not be deleted.', 'The view could not be deleted.'],
        'view.openFailed': ['That copy could not be opened, so this is the standard table.', 'That view could not be opened, so this is the verified table.'],
        'view.docTitle': [(name) => `${name} · My copy · AI Assistant`, (name) => `${name} · My view · AI Assistant`],

        // the pinboards page (templates/dashboard.html)
        'pb.title': ['My Dashboards', 'Pinboards · AI Assistant'],
        'pb.crumb': ['/ Dashboards', '/ Pinboards'],
        'pb.docTitle': [(name) => `${name} · Dashboards`, (name) => `${name} · Pinboards`],
        'pb.tabTeam': ['⭐ Default', '👥 Team pinboards'],
        'pb.tabTeamTitle': ['Dashboards made for everyone', 'Pinboards the whole team sees'],
        'pb.tabMine': ['👤 My dashboards', '👤 My pinboards'],
        'pb.tabMineTitle': ['Dashboards you made', 'Pinboards you made'],
        'pb.new': ['＋ New dashboard', '＋ New pinboard'],
        'pb.newTeam': ['＋ New default dashboard', '＋ New team pinboard'],
        'pb.rename': ['Rename dashboard', 'Rename pinboard'],
        'pb.copyMine': ['Copy to My dashboards', 'Copy to My pinboards'],
        'pb.duplicate': ['Duplicate dashboard', 'Duplicate pinboard'],
        'pb.publish': ['Move to Default dashboards', 'Share with the team'],
        'pb.unpublish': ['Move to My dashboards', 'Move to My pinboards'],
        'pb.delete': ['Delete dashboard', 'Delete pinboard'],
        'pb.fixedChip': ['· fixed', '· ✓ Verified'],
        'pb.emptyFixed': ['Open a fixed dashboard above', 'Open a verified dashboard above'],
        'pb.emptyFixedAdmin': ['Pinned default dashboards will also appear here. Create one with “New dashboard”, or move one of yours here from its ⋯ menu.',
                               'Team pinboards will also appear here. Create one with “New team pinboard”, or share one of yours from its ⋯ menu.'],
        'pb.emptyFixedUser': ['Pinned dashboards made for the whole team will also appear here.', 'Pinboards the whole team sees will also appear here.'],
        'pb.emptyNone': ['No default dashboards yet', 'No team pinboards yet'],
        'pb.emptyNoneAdmin': ['Default dashboards are shown to everyone. Create one with “New dashboard”, or move one of yours here from its ⋯ menu.',
                              'Team pinboards are shown to everyone. Create one with “New team pinboard”, or share one of yours from its ⋯ menu.'],
        'pb.emptyNoneUser': ['Dashboards made for the whole team will appear here. Meanwhile, build your own under My dashboards.',
                             'Pinboards the whole team sees will appear here. Meanwhile, make your own under My pinboards.'],
        'pb.emptyMine': ['No dashboards yet', 'No pinboards yet'],
        'pb.emptyMineText': ['Ask a question in chat and press 📌 Pin on the answer, or create an empty dashboard with “New dashboard”.',
                             'Ask a question in chat and press 📌 Pin on the answer, or start an empty pinboard with “New pinboard”.'],
        'pb.loadFailed': ['Could not load this dashboard', 'Could not load this pinboard'],
        'pb.count': [(n) => `${n} widget${s(n)}`, (n) => `${n} pinned answer${s(n)}`],
        'pb.badgeEdit': ['⭐ Default · everyone sees this', '👥 Team pinboard · everyone sees this'],
        'pb.badgeView': ['⭐ Default · view only', '👥 Team pinboard · view only'],
        'pb.promptNew': ['Name the new dashboard', 'Name the new pinboard'],
        'pb.defaultName': ['My dashboard', 'My pinboard'],
        'pb.createdTeam': ['Default dashboard created. Everyone will see it; pin answers from chat to fill it.',
                           'Team pinboard created. Everyone will see it; pin answers from chat to fill it.'],
        'pb.created': ['Dashboard created. Pin answers from chat to fill it.', 'Pinboard created. Pin answers from chat to fill it.'],
        'pb.deleteConfirm': [(name, n, team) => `Delete “${name}” and its ${n} widget(s)?${team ? ' It is a default dashboard, so it goes for everyone.' : ''} This cannot be undone.`,
                             (name, n, team) => `Delete “${name}” and its ${n} pinned answer${s(n)}?${team ? ' It is a team pinboard, so it goes for everyone.' : ''} This cannot be undone.`],
        'pb.deleted': ['Dashboard deleted', 'Pinboard deleted'],
        'pb.copied': ['Copied to My dashboards. This copy is yours to change.', 'Copied to My pinboards. This copy is yours to change.'],
        'pb.publishConfirm': [(name) => `Make “${name}” a default dashboard? Every login will see it.`, (name) => `Share “${name}” with the team? Every login will see it.`],
        'pb.published': ['Moved to Default dashboards. Everyone can see it now.', 'Shared with the team. Everyone can see it now.'],
        'pb.unpublished': ['Moved to My dashboards. Only you can see it now.', 'Moved to My pinboards. Only you can see it now.'],
        'pb.emptyBoard': ['This dashboard is empty', 'This pinboard is empty'],
        'pb.emptyBoardView': ['Nothing has been added to this default dashboard yet.', 'Nothing has been pinned to this team pinboard yet.'],
        'pb.removeWidget': ['Remove widget', 'Remove from pinboard'],
        'pb.removeConfirm': [(title) => `Remove “${title}” from this dashboard?`, (title) => `Remove “${title}” from this pinboard?`],
        'pb.askAgainTitle': ['Answers in chat can then update this widget', 'Answers in chat can then update this pinned answer'],
        'pb.unavailable': ['Dashboards are unavailable', 'Pinboards are unavailable'],
        'pb.savedUnavailable': [(err) => `Saved dashboards are unavailable (${err}). The fixed dashboards still work.`,
                                (err) => `Pinboards are unavailable (${err}). The verified dashboards still work.`],

        // pinning from chat (templates/chat.html)
        'pin.title': ['Pin to a dashboard', 'Pin to a pinboard'],
        'pin.note': ["The widget re-runs this question's query whenever the dashboard refreshes.",
                     'It updates itself with the latest numbers every time the pinboard is opened.'],
        'pin.nameLabel': ['Widget name', 'Name'],
        'pin.boardLabel': ['Dashboard', 'Pinboard'],
        'pin.mine': ['👤 My dashboards', '👤 My pinboards'],
        'pin.team': ['⭐ Default (everyone)', '👥 Team pinboards (everyone)'],
        'pin.count': [(n) => `${n} widget${s(n)}`, (n) => `${n} pinned answer${s(n)}`],
        'pin.noneTeam': ['No default dashboards yet. Name one below; everyone will see it.', 'No team pinboards yet. Name one below; everyone will see it.'],
        'pin.noneMine': ['No dashboards yet. Name one below.', 'No pinboards yet. Name one below.'],
        'pin.orNew': [(team) => `…or name a new ${team ? 'default ' : ''}dashboard`, (team) => `…or name a new ${team ? 'team ' : ''}pinboard`],
        'pin.nameNew': [(team) => `Name the new ${team ? 'default ' : ''}dashboard`, (team) => `Name the new ${team ? 'team ' : ''}pinboard`],
        'pin.defaultName': ['My dashboard', 'My pinboard'],
        'pin.needTitle': ['Give the widget a name.', 'Give it a name.'],
        'pin.needBoard': ['Pick a dashboard or name a new one.', 'Pick a pinboard or name a new one.'],
        'pin.editing': [(title, board) => `✏️ Editing <b>${title}</b> on ${board}. Press ↻ Update on an answer to replace it.`,
                        (title, board) => `✏️ Changing <b>${title}</b> on the pinboard ${board}. Press ↻ Update on an answer to replace it.`],
        'pin.stopEditing': ['Stop editing this widget', 'Stop changing this pinned answer'],
        'chat.welcome': ['Ask anything about disbursals, QEC, lenders, hospitals or targets. Answers come with charts you can switch, filter, drill into and pin to a dashboard.',
                         'Ask anything about disbursals, QEC, lenders, hospitals or targets. Answers come with charts you can switch, filter, drill into and pin to a pinboard.'],
    };
    let on = false;
    function w(key, ...values) {
        const pair = W[key];
        if (!pair) return key;
        const v = pair[on ? 1 : 0];
        return typeof v === 'function' ? v(...values) : v;
    }
    function relabel(root) {
        root = root || document;
        root.querySelectorAll('[data-w]').forEach((el) => { el.innerHTML = w(el.getAttribute('data-w')); });
        root.querySelectorAll('[data-wt]').forEach((el) => { el.title = w(el.getAttribute('data-wt')); });
        root.querySelectorAll('[data-wp]').forEach((el) => { el.placeholder = w(el.getAttribute('data-wp')); });
    }
    window.AIAWords = {
        use(flags) { on = !!(flags && flags.PINBOARD_NAMES); relabel(); return on; },
        w,
        relabel,
        get on() { return on; },
        keys: () => Object.keys(W),
    };
})();
{% endraw %}
