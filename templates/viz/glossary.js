{% raw %}
/* Plain-English help for the lending jargon on every page: table headers and
   short labels that use a term (QEC, DO, TvA, MTD...) get a hover tooltip, and
   a "Glossary" button lists every term. Purely presentational; it reads the
   page's text and never changes a number. */
(function () {
    if (window.AIAGlossary) return;
    const TERMS = [
        ['QEC', 'Quick eligibility check: a borrower’s first eligibility check of the month, i.e. a qualified lead.'],
        ['DO', 'Delivery order: a disbursal, the loan paid out to the hospital.'],
        ['IDO', 'Interim delivery order (Express Discharge): the first payout at discharge.'],
        ['FDO', 'Final delivery order (Express Discharge): the final payout.'],
        ['TvA', 'Target vs achievement: what was achieved as a % of the target. Red below 80%.'],
        ['MTD', 'Month to date: from the 1st of the month to today.'],
        ['LMTD', 'Last month to date: the same days of last month, for comparison.'],
        ['YTD', 'Year to date (financial year from April).'],
        ['FTD', 'For the day: today only.'],
        ['DRR', 'Daily run rate: the pace per working day needed to reach the month’s target.'],
        ['RAG', 'Red / Amber / Green: the lender’s response to an application (approved, needs a bank statement, declined).'],
        ['ATS', 'Average ticket size: disbursed amount ÷ number of disbursals.'],
        ['GTM', 'Go-to-market: the sales performance summary by region, city, hospital and salesperson.'],
        ['BD', 'Business development executive: the salesperson who looks after a hospital.'],
        ['GMV', 'Gross merchandise value: the total amount disbursed.'],
        ['Tgt', 'Target for the period. MTD targets are pro-rated by working days.'],
        ['Unique', 'Counted once per borrower (by mobile number).'],
        ['Unq', 'Counted once per borrower (by mobile number).'],
        ['Settled', 'Settlement: the lender has paid out and closed the case with the hospital.'],
        ['VAS', 'Value-added service: an add-on (e.g. health cover) sold with the loan.'],
        ['PF', 'Patient finance: the medical loan, the main product.'],
        ['IDL', 'Express Discharge: a loan that pays the hospital bill at discharge.'],
        ['NACH', 'Auto-debit mandate set up for the EMIs.'],
        ['KYC', 'Know your customer: identity verification.'],
        ['RoI', 'Rest of India: cities outside the North and South regions.'],
        ['MoM', 'Month on month.'],
        ['KRA', 'Key result areas: the targets a role is measured on.'],
    ];
    const SUFFIX = { T: 'T = target', A: 'A = achieved', P: 'P = projected to month end' };
    const byWord = new Map(TERMS.map(([k, v]) => [k.toUpperCase(), v]));
    const WORD = /[A-Za-z%]+/g;

    function explain(text) {
        const words = (text.match(WORD) || []);
        const notes = [];
        for (const w of words) {
            const n = byWord.get(w.replace(/%$/, '').toUpperCase());
            if (n && !notes.includes(n)) notes.push(n);
        }
        const last = words[words.length - 1];
        if (words.length > 1 && SUFFIX[last]) notes.push(SUFFIX[last]);
        return notes.join('\n');
    }

    function tag(el) {
        if (el.dataset.gl === '1') return;
        el.dataset.gl = '1';
        const text = (el.textContent || '').trim();
        if (!text || text.length > 48) return;
        const note = explain(text);
        if (!note) return;
        const own = el.title || '';
        // Keep a heading's own explanation; add ours where it only says how to sort.
        if (own && !/^click to sort/i.test(own)) return;
        el.title = own ? `${note}\n${own}` : note;
        el.classList.add('gl-term');
    }

    function scan() {
        document.querySelectorAll('th, .tile-label, .kpi-label').forEach(tag);
    }
    let timer = null;
    const later = () => { clearTimeout(timer); timer = setTimeout(scan, 300); };

    function popover() {
        let pop = document.getElementById('gl-pop');
        if (pop) { pop.remove(); return; }
        pop = document.createElement('div');
        pop.id = 'gl-pop';
        pop.setAttribute('role', 'dialog');
        pop.setAttribute('aria-label', 'Glossary');
        pop.innerHTML = '<div class="gl-head"><strong>Glossary</strong><button type="button" aria-label="Close">✕</button></div>' +
            '<p class="gl-sub">The lending terms used across the app. Hover a column heading to see these in place.</p>' +
            '<dl>' + TERMS.filter(([k], i, a) => a.findIndex(x => x[1] === TERMS[i][1]) === i)
                .map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('') + '</dl>';
        pop.querySelector('button').addEventListener('click', () => pop.remove());
        document.body.appendChild(pop);
    }

    function start() {
        if (/[?&]embed=1(&|$)/.test(location.search)) return;   // the chat panel inside a page: the page has its own
        const css = document.createElement('style');
        css.textContent = `
          .gl-term { text-decoration: underline dotted; text-underline-offset: 3px; cursor: help; }
          #gl-btn { position: fixed; left: 18px; bottom: 18px; z-index: 45; font-size: 12.5px; font-weight: 500;
                    padding: 7px 12px; border-radius: 999px; border: 1px solid var(--border, #e5e7eb);
                    background: var(--surface, #fff); color: var(--text-dim, #475569); box-shadow: var(--shadow, 0 4px 14px rgba(0,0,0,.08)); }
          #gl-btn:hover { color: var(--accent, #6d5cf0); border-color: var(--accent-line, #c4b5fd); }
          #gl-pop { position: fixed; left: 18px; bottom: 62px; z-index: 46; width: min(420px, calc(100vw - 36px)); max-height: 70vh;
                    overflow-y: auto; padding: 16px 18px; border-radius: 14px; border: 1px solid var(--border, #e5e7eb);
                    background: var(--surface, #fff); color: var(--text, #0f172a); box-shadow: var(--shadow-lg, 0 18px 40px rgba(0,0,0,.18)); font-size: 13px; }
          #gl-pop .gl-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; font-size: 14px; }
          #gl-pop .gl-head button { color: var(--text-dim, #64748b); padding: 2px 6px; border-radius: 6px; }
          #gl-pop .gl-sub { color: var(--text-dim, #64748b); font-size: 12px; margin: 0 0 10px; }
          #gl-pop dl { display: grid; grid-template-columns: max-content 1fr; gap: 6px 12px; margin: 0; }
          #gl-pop dt { font-weight: 600; color: var(--accent, #6d5cf0); }
          #gl-pop dd { margin: 0; color: var(--text, #0f172a); line-height: 1.4; }
          @media (max-width: 640px) { #gl-btn { bottom: 84px; } #gl-pop { bottom: 128px; } }`;
        document.head.appendChild(css);
        const btn = document.createElement('button');
        btn.id = 'gl-btn';
        btn.type = 'button';
        btn.textContent = '? Glossary';
        btn.addEventListener('click', popover);
        document.body.appendChild(btn);
        if (document.getElementById('send-btn')) {              // the chat page: keep clear of the input bar
            btn.style.bottom = '100px';
            css.textContent += ' #gl-pop { bottom: 144px !important; }';
        }
        document.addEventListener('keydown', e => { if (e.key === 'Escape') document.getElementById('gl-pop')?.remove(); });
        scan();
        new MutationObserver(later).observe(document.body, { childList: true, subtree: true });
    }
    window.AIAGlossary = { explain, open: popover };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
    else start();
})();
{% endraw %}
