{% raw %}
/* ─────────────────────────────────────────────────────────────────────────
   AI Assistant visual engine (Apache ECharts).

   Shared by the chat answers and the dashboards, so a result looks and
   behaves the same everywhere. The page templates include this file inline,
   so it needs no static-file build step.

   window.Viz
     suggest(rows, questionText, hint) -> spec   first view for a result;
                                            hint = the AI's set_chart choice
     mount(el, rows, spec, opts)  -> handle toolbar + view; the user can
                                            change everything after that, and
                                            drill down in place (breadcrumb back)
       opts: onChange(spec), onPin(spec, button, meta), height, filename,
             meta: { resultId, question } of the answer,
             fetchDrill(picks, meta) -> Promise<{ rows, chart, text, meta }>
               for a level the rows cannot show (picks = [{ column, value, label }]),
             onUpdate(spec, button, meta) + updateLabel: a second action beside
               Pin (chat uses it to replace a dashboard widget's query)
   A spec is plain JSON (it is what a dashboard widget will save):
     { type, x, y: [metrics], series, sort, top, labels, short, stacked, zoom, grain,
       exclude: { column: [values hidden by the filter bar] },
       range: { from: 'YYYY-MM-DD', to: 'YYYY-MM-DD' } (custom dates, either may be empty) }
   Quarters and years are financial: Q1 = Apr-Jun, FY27 = Apr 2026 - Mar 2027.
     type: bar | hbar | line | area | pie | doughnut | funnel | heatmap | cards | table
   ───────────────────────────────────────────────────────────────────────── */
(function () {
    'use strict';

    // Ten clearly different hues, so neighbouring series never look alike.
    const PALETTE = ['#6d5cf0', '#0ea5e9', '#f59e0b', '#10b981', '#ef4444',
                     '#ec4899', '#14b8a6', '#f97316', '#64748b', '#a3a30b'];
    // RAG statuses always get their own colour, whichever chart they appear in.
    const STATUS = { GREEN: '#16a34a', AMBER: '#f59e0b', RED: '#dc2626',
                     OTHERS: '#94a3b8', NOT_SENT_YET: '#cbd5e1' };
    const GRAINS = ['day', 'week', 'month', 'quarter', 'year'];
    const TABLE_IMG_ROWS = 300;     // rows drawn into a table's PNG
    const TABLE_MAX_ROWS = 1000;    // rows drawn on screen; downloads have them all
    const STATUS_ORDER = ['GREEN', 'AMBER', 'RED', 'OTHERS', 'NOT_SENT_YET'];
    const TYPES = [
        ['bar', 'Bar'], ['hbar', 'Rows'], ['line', 'Line'], ['area', 'Area'],
        ['pie', 'Pie'], ['doughnut', 'Donut'], ['funnel', 'Funnel'],
        ['heatmap', 'Heatmap'], ['cards', 'Cards'], ['table', 'Table'],
    ];
    const CHART_TYPES = new Set(['bar', 'hbar', 'line', 'area', 'pie', 'doughnut', 'funnel', 'heatmap']);
    // Columns that are labels even when every value is a number.
    const LABELISH = /(^id$|_id$|mobile|phone|^year$|^month$|^day$|_code$|^code$|case_ref|pincode|^rank$)/i;
    const MONTHS = /^(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)/i;

    // ── theme ────────────────────────────────────────────────────────────
    // Chart colours come from the page's CSS tokens (theme.css), read when a
    // chart is drawn, so light and dark charts match the page around them.
    function TC() {
        const cs = getComputedStyle(document.documentElement);
        const v = (name, fallback) => (cs.getPropertyValue(name).trim() || fallback);
        const dark = document.documentElement.getAttribute('data-theme') === 'dark';
        return {
            dark,
            text: v('--text', '#1c2230'), dim: v('--text-dim', '#6b7280'), faint: v('--text-faint', '#a1a7b3'),
            border: v('--border', '#e3e6ec'), grid: v('--grid', '#eef0f4'), surface: v('--surface', '#ffffff'),
            accent: v('--accent', '#6d5cf0'),
            heat: dark ? ['#1f2233', '#3a3180', '#6d5cf0', '#c4bcff'] : ['#f1efff', '#a99ff7', '#6d5cf0', '#3b2db8'],
            tooltip: dark ? 'rgba(236,238,245,0.96)' : 'rgba(28,34,48,0.92)',
            tooltipText: dark ? '#151821' : '#ffffff',
        };
    }

    // ── value helpers ────────────────────────────────────────────────────
    const esc = (s) => String(s === null || s === undefined ? '' : s)
        .replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const blank = (v) => v === null || v === undefined || v === '' || v === '—' || v === 'None';
    const isNum = (v) => !blank(v) && Number.isFinite(Number(String(v).replace(/[₹$,\s%]/g, '')));
    const num = (v) => { const n = Number(String(v).replace(/[₹$,\s%]/g, '')); return Number.isFinite(n) ? n : 0; };
    const pretty = (c) => String(c).replace(/_/g, ' ');
    const labelOf = (v) => (blank(v) ? '(blank)' : String(v));

    function kindOf(col) {
        if (/pct|percent|%|rate$|conversion|share/i.test(col)) return 'pct';
        if (/amount|gmv|^ats$|_ats$|ticket|revenue|inr|rupee/i.test(col)) return 'inr';
        return 'num';
    }
    function indian(n) {
        const neg = n < 0; n = Math.abs(n);
        const s = Number.isInteger(n) ? String(n) : n.toFixed(2);
        let [i, d] = s.split('.');
        let last3 = i.slice(-3), rest = i.slice(0, -3);
        if (rest) last3 = ',' + last3;
        rest = rest.replace(/\B(?=(\d{2})+(?!\d))/g, ',');
        return (neg ? '-' : '') + rest + last3 + (d ? '.' + d : '');
    }
    function abbr(n) {
        const x = Math.abs(n), t = (v) => String(Math.round(v * 10) / 10);
        if (x >= 1e7) return t(n / 1e7) + 'Cr';
        if (x >= 1e5) return t(n / 1e5) + 'L';
        if (x >= 1e3) return t(n / 1e3) + 'K';
        return t(n);
    }
    // short=true: 12.4L style; short=false: full Indian grouping.
    function fmt(n, kind, short) {
        if (!Number.isFinite(n)) return '—';
        if (kind === 'pct') return (Math.round(n * 10) / 10) + '%';
        const body = short ? abbr(n) : indian(Math.round(n * 100) / 100);
        return kind === 'inr' ? '₹' + body : body;
    }

    function looksTemporal(values) {
        let hits = 0;
        for (const v of values) {
            const s = String(v);
            if (MONTHS.test(s) || /^\d{4}-(\d{2}|Q\d|Y)/.test(s) || /\b20\d{2}\b/.test(s)) hits++;
            else if (!isNaN(Date.parse(s)) && /[-/]/.test(s)) hits++;
        }
        return values.length > 0 && hits >= Math.ceil(values.length * 0.6);
    }
    // 2026-09-15T00:00:00Z -> 15 Sep 2026; with monthOnly, 2026-09-01 -> Sep 2026.
    function niceDate(v, monthOnly) {
        const s = String(v);
        const m = s.match(/^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?/);
        if (!m) return s;
        const mon = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][+m[2] - 1];
        if (!mon) return s;
        return monthOnly ? `${mon} ${m[1]}` : `${m[3]} ${mon} ${m[1]}`;
    }

    // ── reading a result ─────────────────────────────────────────────────
    function analyze(rows) {
        const cols = Object.keys(rows[0] || {});
        const numeric = cols.filter((c) => !LABELISH.test(c)
            && rows.every((r) => blank(r[c]) || isNum(r[c])) && rows.some((r) => isNum(r[c])));
        const labels = cols.filter((c) => !numeric.includes(c));
        const distinct = (c) => new Set(rows.map((r) => labelOf(r[c]))).size;
        const x = labels[0] || null;
        const temporal = x ? looksTemporal(rows.map((r) => r[x])) : false;
        // A second label column whose values repeat x becomes the series
        // (e.g. lender x status -> one stacked segment per status).
        let series = null;
        if (x && labels.length >= 2 && distinct(x) < rows.length && distinct(labels[1]) <= 12) series = labels[1];
        return { cols, numeric, labels, x, temporal, series, distinct };
    }

    function targetAchieved(rows, a) {
        const find = (re) => a.numeric.find((c) => re.test(c));
        const t = find(/target|goal/i);
        const v = find(/achiev|actual|done|count$|value$|gmv/i);
        return t && v && t !== v ? { target: t, achieved: v, label: a.labels[0] || null } : null;
    }

    // The AI's set_chart choice, kept only where it names real columns.
    function applyHint(rows, spec, hint) {
        if (!hint || typeof hint !== 'object') return spec;
        const a = analyze(rows);
        const out = { ...spec };
        if (TYPES.some(([t]) => t === hint.type)) out.type = hint.type;
        if (hint.x && a.cols.includes(hint.x)) out.x = hint.x;
        if (Array.isArray(hint.y)) {
            const ys = hint.y.filter((c) => a.numeric.includes(c));
            if (ys.length) out.y = ys;
        }
        if (hint.series && a.labels.includes(hint.series) && hint.series !== out.x) out.series = hint.series;
        if (['none', 'desc', 'asc', 'az'].includes(hint.sort)) out.sort = hint.sort;
        if (Number.isInteger(hint.top) && hint.top >= 0) out.top = hint.top;
        if (typeof hint.stacked === 'boolean') out.stacked = hint.stacked;
        if (typeof hint.labels === 'boolean') out.labels = hint.labels;
        // Saved by the user (dashboards), never sent by the AI.
        if (typeof hint.short === 'boolean') out.short = hint.short;
        if (typeof hint.zoom === 'boolean') out.zoom = hint.zoom;
        if (GRAINS.includes(hint.grain)) out.grain = hint.grain;
        if (hint.range && typeof hint.range === 'object') {
            const ok = (v) => (typeof v === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(v) ? v : '');
            if (ok(hint.range.from) || ok(hint.range.to)) out.range = { from: ok(hint.range.from), to: ok(hint.range.to) };
        }
        if (hint.exclude && typeof hint.exclude === 'object') {
            out.exclude = {};
            Object.entries(hint.exclude).forEach(([c, v]) => {
                if (a.cols.includes(c) && Array.isArray(v)) out.exclude[c] = v.map(String);
            });
        }
        return out;
    }

    function suggest(rows, text, hint) {
        if (!rows || !rows.length) return null;
        return applyHint(rows, guess(rows, text), hint);
    }

    function guess(rows, text) {
        const a = analyze(rows);
        const t = (text || '').toLowerCase();
        const spec = { type: 'table', x: a.x, y: a.numeric.slice(), series: a.series,
                       sort: 'none', top: 0, labels: false, short: true, stacked: !!a.series };
        if (!a.numeric.length) return spec;
        const small = rows.length <= 8 && a.cols.length <= 5;
        if (!a.x || rows.length === 1) return { ...spec, type: small ? 'cards' : 'table' };

        const asked = [['pie', 'pie'], ['donut', 'doughnut'], ['doughnut', 'doughnut'], ['funnel', 'funnel'],
            ['heat', 'heatmap'], ['area', 'area'], ['line', 'line'], ['horizontal', 'hbar'],
            ['stack', 'bar'], ['bar', 'bar'], ['table', 'table'], ['card', 'cards'], ['kpi', 'cards']]
            .find(([w]) => new RegExp('\\b' + w).test(t));
        if (asked) return { ...spec, type: asked[1], stacked: spec.stacked || asked[0] === 'stack' };

        if (targetAchieved(rows, a) && rows.length <= 8) return { ...spec, type: 'cards' };
        const nx = a.distinct(a.x);
        // Several text columns with no series to stack by is a listing, not a comparison.
        if (a.labels.length >= 2 && !a.series) return { ...spec, type: 'table' };
        if (rows.length > 400 || (!a.temporal && nx > 60)) return spec;

        // Values a few thousand times apart across rows (a count next to a GMV)
        // flatten each other on one axis; cards give each its own scale.
        if (!a.temporal && !a.series) {
            const vals = [];
            rows.forEach((r) => a.numeric.forEach((c) => { const v = Math.abs(num(r[c])); if (v > 0) vals.push(v); }));
            if (vals.length > 1 && Math.max(...vals) / Math.min(...vals) >= 1000) return { ...spec, type: small ? 'cards' : 'table' };
        }
        if (a.temporal) return { ...spec, type: a.numeric.length === 1 && !a.series ? 'area' : 'line' };
        if (/\b(share|split|mix|distribution|contribution|break ?up|proportion)\b/.test(t)
            && !a.series && a.numeric.length === 1 && nx <= 8) return { ...spec, type: 'doughnut' };
        const longLabels = rows.reduce((s, r) => s + labelOf(r[a.x]).length, 0) / rows.length > 14;
        return { ...spec, type: longLabels || nx > 12 ? 'hbar' : 'bar' };
    }

    // ── shaping the data for a spec ──────────────────────────────────────
    // Returns { xs, series: [{name, metric, values}] } with sort and top N applied.
    function shape(rows, spec) {
        const x = spec.x, ys = spec.y.length ? spec.y : [];
        const order = [], seen = new Map();
        const key = (r) => (x ? labelOf(r[x]) : 'Total');
        rows.forEach((r) => { const k = key(r); if (!seen.has(k)) { seen.set(k, order.length); order.push(k); } });

        let series;
        if (spec.series && ys.length) {
            const m = ys[0], names = [];
            const grid = new Map();
            rows.forEach((r) => {
                const s = labelOf(r[spec.series]);
                if (!grid.has(s)) { grid.set(s, new Array(order.length).fill(0)); names.push(s); }
                grid.get(s)[seen.get(key(r))] += num(r[m]);
            });
            // Statuses read best in their natural order: GREEN, AMBER, RED, OTHERS.
            const rank = (n) => { const k = STATUS_ORDER.indexOf(String(n).toUpperCase()); return k < 0 ? 99 : k; };
            if (names.some((n) => rank(n) < 99)) names.sort((p, q) => rank(p) - rank(q));
            series = names.map((n) => ({ name: n, metric: m, values: grid.get(n) }));
        } else {
            series = ys.map((m) => {
                const vals = new Array(order.length).fill(0);
                rows.forEach((r) => { vals[seen.get(key(r))] += num(r[m]); });
                return { name: pretty(m), metric: m, values: vals };
            });
        }

        let idx = order.map((_, i) => i);
        const total = (i) => series.reduce((s, ser) => s + ser.values[i], 0);
        if (spec.sort === 'desc') idx.sort((p, q) => total(q) - total(p));
        else if (spec.sort === 'asc') idx.sort((p, q) => total(p) - total(q));
        else if (spec.sort === 'az') idx.sort((p, q) => order[p].localeCompare(order[q], undefined, { numeric: true }));
        if (spec.top > 0) idx = idx.slice(0, spec.top);

        return {
            xs: idx.map((i) => order[i]),
            series: series.map((s) => ({ ...s, values: idx.map((i) => s.values[i]) })),
        };
    }

    // keys: every value of that column in the unfiltered result, so a lender
    // keeps its colour when a filter hides the others.
    const colorFor = (name, i, keys) => {
        const k = keys ? keys.indexOf(String(name)) : -1;
        return STATUS[String(name).toUpperCase()] || PALETTE[(k >= 0 ? k : i) % PALETTE.length];
    };
    const displayNames = (xs) => {
        if (!looksTemporal(xs)) return xs;
        const monthly = xs.every((x) => /^\d{4}-\d{2}-01/.test(String(x)));
        // Dates that are all quarter starts, three months apart, are quarters;
        // all 1 April, a year apart, are financial years.
        const quarterly = monthly && isQuarterStarts(xs);
        const fiscalYears = quarterly && isQuarterStarts(xs, 12) && xs.every((x) => String(x).slice(5, 7) === '04');
        return xs.map((x) => {
            const t = String(x);
            let m = t.match(/^(\d{4})-FQ(\d)$/);
            if (m) return `Q${m[2]} FY${fyShort(+m[1])}`;
            m = t.match(/^(\d{4})-FY$/);
            if (m) return `FY${fyShort(+m[1])}`;
            m = t.match(/^(\d{4})-Q(\d)$/);
            if (m) return `Q${m[2]} ${m[1]}`;
            m = t.match(/^(\d{4})-Y$/);
            if (m) return m[1];
            if (quarterly) { const d = parseDate(t); if (d) return displayNames([bucketKey(d, fiscalYears ? 'year' : 'quarter')])[0]; }
            m = t.match(/^(\d{4}-\d{2}-\d{2})W$/);
            if (m) return 'Wk ' + niceDate(m[1], false);
            return niceDate(t, monthly);
        });
    };

    // ── ECharts option builders ──────────────────────────────────────────
    function baseOption(kind, short) {
        const t = TC();
        return {
            color: PALETTE,
            backgroundColor: 'transparent',
            animationDuration: 550,
            animationEasing: 'cubicOut',
            animationDurationUpdate: 450,
            textStyle: { fontFamily: 'Inter, ui-sans-serif, system-ui, sans-serif', color: t.text },
            tooltip: {
                confine: true, backgroundColor: t.tooltip, borderWidth: 0,
                extraCssText: 'border-radius:10px;box-shadow:0 10px 30px -12px rgba(0,0,0,.45);',
                textStyle: { color: t.tooltipText, fontSize: 12 },
                valueFormatter: (v) => fmt(Number(v), kind, false),
            },
        };
    }

    function cartesian(d, spec) {
        const horizontal = spec.type === 'hbar';
        const isLine = spec.type === 'line' || spec.type === 'area';
        const kind = kindOf(d.series[0] ? d.series[0].metric : '');
        const xsShown = displayNames(d.xs);

        // Two metrics far apart in size each get their own axis.
        const maxes = d.series.map((s) => Math.max(0, ...s.values.map(Math.abs)));
        // (Horizontal bars have no second value axis; they get one chart per metric.)
        const dual = !horizontal && !spec.series && d.series.length === 2 && !spec.stacked
            && Math.max(...maxes) / (Math.min(...maxes) || 1) >= 25;

        const t = TC();
        const valAxis = (k, extra) => ({
            type: 'value',
            axisLabel: { formatter: (v) => fmt(v, k, true), color: t.dim, fontSize: 10 },
            splitLine: { lineStyle: { color: t.grid } },
            ...extra,
        });
        const catAxis = {
            type: 'category', data: xsShown,
            axisTick: { show: false }, axisLine: { lineStyle: { color: t.border } },
            axisLabel: { color: t.dim, fontSize: 10, hideOverlap: true,
                         width: horizontal ? 170 : 90, overflow: 'truncate',
                         // Lines start and end on the edges; keep those labels inside.
                         ...(isLine && !horizontal ? { alignMinLabel: 'left', alignMaxLabel: 'right' } : {}) },
        };
        const opt = baseOption(kind, spec.short);
        opt.grid = { left: 8, right: dual ? 8 : 16, top: d.series.length > 1 ? 40 : 16, bottom: 8, containLabel: true };
        opt.tooltip.trigger = 'axis';
        opt.tooltip.axisPointer = { type: isLine ? 'line' : 'shadow' };
        if (d.series.length > 1) opt.legend = { type: 'scroll', top: 0, icon: 'roundRect', itemWidth: 10, itemHeight: 10, textStyle: { fontSize: 11, color: TC().text }, pageTextStyle: { color: TC().dim }, pageIconColor: TC().accent, pageIconInactiveColor: TC().faint };

        // Zoom: on when the user asks for it, or automatically for long axes.
        // The mouse wheel only zooms when zoom is switched on, so scrolling the
        // page past a chart never gets hijacked.
        const many = d.xs.length > (horizontal ? 18 : 30);
        const zoom = !!spec.zoom || many;
        const slider = { type: 'slider', borderColor: 'transparent', fillerColor: 'rgba(109,92,240,0.16)',
                         backgroundColor: 'transparent', dataBackground: { lineStyle: { color: t.faint }, areaStyle: { color: t.grid } },
                         handleStyle: { color: t.accent, borderColor: t.accent }, moveHandleStyle: { color: t.accent },
                         textStyle: { color: t.dim }, moveHandleSize: 4, showDetail: false };
        const inside = { type: 'inside', zoomOnMouseWheel: !!spec.zoom, moveOnMouseWheel: !!spec.zoom };
        if (horizontal) {
            opt.yAxis = { ...catAxis, inverse: true };
            opt.xAxis = valAxis(kind);
            if (zoom) {
                opt.dataZoom = [{ ...inside, yAxisIndex: 0, ...(many && !spec.zoom ? { startValue: 0, endValue: 17 } : {}) },
                                { ...slider, yAxisIndex: 0, right: 2, width: 14, ...(many && !spec.zoom ? { startValue: 0, endValue: 17 } : {}) }];
                opt.grid.right = 26;
            }
        } else {
            opt.xAxis = { ...catAxis, boundaryGap: !isLine };
            opt.yAxis = dual
                ? [valAxis(kindOf(d.series[0].metric)), valAxis(kindOf(d.series[1].metric), { splitLine: { show: false } })]
                : valAxis(kind);
            if (zoom) {
                opt.dataZoom = [{ ...inside, xAxisIndex: 0 }, { ...slider, xAxisIndex: 0, height: 18, bottom: 4 }];
                opt.grid.bottom = 34;
            }
        }
        if (spec.zoom) {
            // Drag a box on the chart to zoom into it; the second icon undoes it.
            opt.toolbox = { right: 6, top: 0, itemSize: 13, iconStyle: { borderColor: t.dim },
                            emphasis: { iconStyle: { borderColor: t.accent, textFill: t.accent } },
                            feature: { dataZoom: { yAxisIndex: 'none', title: { zoom: 'Drag to zoom', back: 'Undo zoom' } },
                                       restore: { title: 'Reset' } } };
            opt.grid.top = Math.max(opt.grid.top, 30);
            if (opt.legend) Object.assign(opt.legend, { left: 8, right: 84 });
        }

        const single = d.series.length === 1;
        opt.series = d.series.map((s, i) => {
            const color = colorFor(s.name, i, spec._keys);
            const sk = kindOf(s.metric);
            const out = {
                name: s.name, type: isLine ? 'line' : 'bar', data: s.values,
                yAxisIndex: dual ? i : 0,
                // Stacked lines read as totals, which misleads; only bars and areas stack.
                stack: spec.stacked && d.series.length > 1 && spec.type !== 'line' ? 'total' : undefined,
                emphasis: { focus: 'series' },
                itemStyle: { color },
                label: {
                    show: !!spec.labels, fontSize: 10, color: t.text,
                    position: spec.stacked && d.series.length > 1 ? 'inside' : (horizontal ? 'right' : 'top'),
                    formatter: (p) => (p.value ? fmt(p.value, sk, true) : ''),
                },
            };
            if (isLine) {
                // Monotone smoothing never overshoots: a day with 0 does not dip below 0.
                Object.assign(out, { smooth: 0.3, smoothMonotone: 'x', symbol: 'circle', symbolSize: 6, showSymbol: d.xs.length <= 40,
                                     lineStyle: { width: 2.5 } });
                if (spec.type === 'area' || single) {
                    out.areaStyle = { opacity: spec.type === 'area' ? 1 : 0.6, color: {
                        type: 'linear', x: 0, y: 0, x2: 0, y2: 1,
                        colorStops: [{ offset: 0, color: color + '55' }, { offset: 1, color: color + '05' }] } };
                }
            } else {
                const r = spec.stacked && d.series.length > 1 ? 2 : 6;
                out.barMaxWidth = 42;
                out.animationDelay = (k) => k * 18;
                out.itemStyle.borderRadius = horizontal ? [0, r, r, 0] : [r, r, 0, 0];
                // One plain series of statuses: colour each bar by its status.
                if (single && d.xs.some((x) => STATUS[String(x).toUpperCase()])) {
                    out.itemStyle.color = (p) => colorFor(d.xs[p.dataIndex], 0);
                }
            }
            return out;
        });
        return opt;
    }

    function pieLike(d, spec) {
        const s = d.series[0] || { values: [], metric: '' };
        const kind = kindOf(s.metric);
        const names = displayNames(d.xs);
        let items = d.xs.map((raw, i) => ({ name: names[i], raw, value: s.values[i] }));
        if (spec._pieKeep) {
            const keep = new Set(spec._pieKeep);
            const rest = items.filter((it) => !keep.has(it.raw)).reduce((t, it) => t + it.value, 0);
            items = items.filter((it) => keep.has(it.raw)).concat(rest ? [{ name: 'Others', raw: 'Others', value: rest }] : []);
        } else if (spec.type !== 'funnel' && items.length > 9 && spec.top === 0) {
            items.sort((p, q) => q.value - p.value);
            const rest = items.slice(8).reduce((t, it) => t + it.value, 0);
            items = items.slice(0, 8).concat(rest ? [{ name: 'Others', value: rest }] : []);
        }
        const t = TC();
        items.forEach((it, i) => { it.itemStyle = { color: it.name === 'Others' ? t.faint : colorFor(it.raw, i, spec._keys) }; });
        const total = items.reduce((t, it) => t + it.value, 0);
        const opt = baseOption(kind, spec.short);
        opt.tooltip.trigger = 'item';
        opt.legend = { type: 'scroll', bottom: 0, icon: 'circle', itemWidth: 8, textStyle: { fontSize: 11, color: TC().text }, pageTextStyle: { color: TC().dim }, pageIconColor: TC().accent, pageIconInactiveColor: TC().faint };
        if (spec.type === 'funnel') {
            opt.series = [{ type: 'funnel', top: 10, bottom: 34, left: '8%', width: '84%', sort: 'none', gap: 2,
                label: { show: true, position: 'inside', color: '#fff', fontSize: 11,
                         formatter: (p) => `${p.name}\n${fmt(p.value, kind, spec.short)}` },
                itemStyle: { borderColor: t.surface, borderWidth: 1 }, data: items }];
            return opt;
        }
        const donut = spec.type === 'doughnut';
        opt.series = [{
            type: 'pie', radius: donut ? ['50%', '74%'] : ['0%', '74%'], center: ['50%', '46%'],
            avoidLabelOverlap: true, padAngle: donut ? 1.5 : 0,
            itemStyle: { borderColor: t.surface, borderWidth: 2, borderRadius: donut ? 6 : 2 },
            animationType: 'expansion', animationEasing: 'cubicOut',
            label: { show: true, fontSize: 11, formatter: (p) => `${p.name}\n${p.percent}%` + (spec.labels ? `\n${fmt(p.value, kind, true)}` : '') },
            labelLine: { length: 8, length2: 8 },
            data: items,
        }];
        if (donut) {
            opt.graphic = [{ type: 'text', left: 'center', top: '40%', style: {
                text: `${fmt(total, kind, true)}\nTotal`, align: 'center', fill: t.text,
                font: '600 18px Inter, ui-sans-serif, system-ui', lineHeight: 22 } }];
        }
        return opt;
    }

    function heatmap(d, spec) {
        const kind = kindOf(d.series[0] ? d.series[0].metric : '');
        const data = [];
        let max = 0;
        d.series.forEach((s, j) => s.values.forEach((v, i) => { data.push([i, j, v]); max = Math.max(max, v); }));
        const opt = baseOption(kind, spec.short);
        opt.tooltip.trigger = 'item';
        const hx = displayNames(d.xs);
        opt.tooltip.formatter = (p) => `${esc(hx[p.value[0]])} · ${esc(d.series[p.value[1]].name)}<br><b>${fmt(p.value[2], kind, false)}</b>`;
        opt.grid = { left: 8, right: 8, top: 8, bottom: 48, containLabel: true };
        const t = TC();
        opt.xAxis = { type: 'category', data: displayNames(d.xs), splitArea: { show: false }, axisLine: { lineStyle: { color: t.border } }, axisLabel: { fontSize: 10, color: t.dim, rotate: d.xs.length > 8 ? 35 : 0 } };
        opt.yAxis = { type: 'category', data: d.series.map((s) => s.name), splitArea: { show: false }, axisLine: { lineStyle: { color: t.border } }, axisLabel: { fontSize: 10, color: t.dim } };
        opt.visualMap = { min: 0, max: max || 1, calculable: true, orient: 'horizontal', left: 'center', bottom: 0,
                          itemHeight: 120, itemWidth: 10,
                          textStyle: { fontSize: 10, color: t.dim }, inRange: { color: t.heat } };
        opt.series = [{ type: 'heatmap', data, label: { show: true, fontSize: 10, formatter: (p) => (p.value[2] ? fmt(p.value[2], kind, true) : '') },
                        itemStyle: { borderColor: t.surface, borderWidth: 2, borderRadius: 4 } }];
        return opt;
    }

    // ── cards and table ──────────────────────────────────────────────────
    function cardsHtml(rows, spec) {
        const a = analyze(rows);
        const ta = targetAchieved(rows, a);
        const grid = (min, body) => `<div class="viz-cards" style="grid-template-columns:repeat(auto-fit,minmax(${min}px,1fr));">${body}</div>`;
        if (ta) {
            return grid(190, rows.map((r) => {
                const target = num(r[ta.target]), done = num(r[ta.achieved]);
                const pct = target ? (done / target) * 100 : 0;
                const good = done >= target;
                const tone = good ? '#059669' : pct >= 80 ? '#d97706' : '#e11d48';
                const label = ta.label ? r[ta.label] : 'Metric';
                const k = kindOf(String(label)) === 'inr' || /gmv|amount/i.test(label) ? 'inr' : 'num';
                return `<div class="viz-card">
                    <div class="viz-card-label">${esc(label)}</div>
                    <div class="viz-card-row">
                        <div><div class="viz-card-value">${fmt(done, k, spec.short)}</div>
                             <div class="viz-card-sub">of ${fmt(target, k, spec.short)} target</div></div>
                        <div class="viz-card-delta" style="color:${tone}">${good ? '▲' : '▼'} ${fmt(Math.abs(done - target), k, true)}<br><span>${pct.toFixed(1)}%</span></div>
                    </div>
                    <div class="viz-progress"><div style="width:${Math.min(100, Math.max(0, pct))}%;background:${tone}"></div></div>
                </div>`;
            }).join(''));
        }
        const ys = spec.y.length ? spec.y : a.numeric;
        if (a.x && rows.length > 1) {
            return grid(170, rows.map((r, i) => {
                const accent = colorFor(r[a.x], i);
                return `<div class="viz-card" style="border-top:3px solid ${accent}">
                    <div class="viz-card-label">${esc(labelOf(r[a.x]))}</div>
                    ${ys.map((c) => `<div class="viz-card-line"><span>${esc(pretty(c))}</span><b>${fmt(num(r[c]), kindOf(c), spec.short)}</b></div>`).join('')}
                </div>`;
            }).join(''));
        }
        const r = rows[0];
        return grid(160, ys.map((c, i) => `<div class="viz-card" style="border-top:3px solid ${PALETTE[i % PALETTE.length]}">
            <div class="viz-card-label">${esc(pretty(c))}</div>
            <div class="viz-card-value">${fmt(num(r[c]), kindOf(c), spec.short)}</div>
        </div>`).join(''));
    }

    // The table view. Dates read the way the charts show them (Nov 2026,
    // Q1 FY27); sorting still uses the raw value so periods stay in time order.
    // el._image holds what is on screen, for the PNG download.
    function renderTable(el, rows, spec) {
        const cols = Object.keys(rows[0]);
        const numeric = new Set(analyze(rows).numeric);
        const label = {};
        cols.filter((c) => !numeric.has(c)).forEach((c) => {
            const vs = [...new Set(rows.map((r) => labelOf(r[c])))];
            const names = displayNames(vs);
            label[c] = new Map(vs.map((v, k) => [v, names[k]]));
        });
        const cell = (c, v) => (blank(v) ? '—' : numeric.has(c) ? fmt(num(v), kindOf(c), false) : (label[c].get(labelOf(v)) ?? String(v)));
        let sortCol = null, dir = 1;
        const draw = () => {
            let data = rows;
            if (sortCol) {
                data = rows.slice().sort((p, q) => {
                    const a = p[sortCol], b = q[sortCol];
                    if (numeric.has(sortCol)) return (num(a) - num(b)) * dir;
                    return labelOf(a).localeCompare(labelOf(b), undefined, { numeric: true }) * dir;
                });
            }
            const head = cols.map((c) => `<th data-col="${esc(c)}" class="${numeric.has(c) ? 'num' : ''}">${esc(pretty(c))}${sortCol === c ? (dir > 0 ? ' ▲' : ' ▼') : ''}</th>`).join('');
            // A big result draws its first TABLE_MAX_ROWS rows (in the current
            // sort); CSV and Excel downloads still have every row.
            const total = data.length;
            data = data.slice(0, TABLE_MAX_ROWS);
            const body = data.map((r) => `<tr>${cols.map((c) => {
                const shown = cell(c, r[c]);
                return `<td class="${numeric.has(c) ? 'num' : ''}" title="${esc(shown)}">${esc(shown)}</td>`;
            }).join('')}</tr>`).join('');
            el._image = { head: cols.map(pretty), num: cols.map((c) => numeric.has(c)), rows: data.map((r) => cols.map((c) => cell(c, r[c]))) };
            el.innerHTML = `<div class="viz-table-wrap"><table class="viz-table"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`
                + (total > data.length ? `<div class="viz-table-more">Showing ${data.length.toLocaleString('en-IN')} of ${total.toLocaleString('en-IN')} rows. Sort by a column to bring other rows up, or download CSV / Excel for all of them.</div>` : '');
            el.querySelectorAll('th').forEach((th) => th.addEventListener('click', () => {
                const c = th.getAttribute('data-col');
                dir = sortCol === c ? -dir : (numeric.has(c) ? -1 : 1);
                sortCol = c;
                draw();
            }));
        };
        draw();
    }

    // ── which charts are valid for a result ──────────────────────────────
    // Rates, averages and shares cannot be summed into a pie or rolled up.
    const NON_ADDITIVE = /pct|percent|%|rate|ratio|avg|average|mean|^ats$|_ats$|conversion|share/i;

    function validTypes(rows, spec) {
        const a = analyze(rows);
        if (!a.numeric.length) return TYPES.filter(([t]) => t === 'table');
        const out = new Set(['table']);
        const picked = spec.y.filter((m) => a.numeric.includes(m));
        const ms = picked.length ? picked : a.numeric.slice(0, 1);
        if (rows.length <= 12 && !spec.series) out.add('cards');
        const x = spec.x && a.cols.includes(spec.x) ? spec.x : null;
        if (x) {
            const xVals = [...new Set(rows.map((r) => labelOf(r[x])))];
            const temporal = looksTemporal(xVals);
            const series = spec.series && a.cols.includes(spec.series) ? spec.series : null;
            const additive = ms.every((m) => !NON_ADDITIVE.test(m));
            const nonNeg = rows.every((r) => ms.every((m) => num(r[m]) >= 0));
            // Bars compare categories or periods; horizontal rows suit names, not dates.
            if (temporal || xVals.length <= 60) out.add('bar');
            if (!temporal && xVals.length >= 2) out.add('hbar');
            // Lines and areas need an ordered (time) axis.
            if (temporal && xVals.length >= 2) out.add('line');
            if (temporal && xVals.length >= 3) out.add('area');
            // Pies: parts of a whole. Additive, non-negative, 2 to 12 slices, never periods.
            const slice = series || x;
            const sliceVals = [...new Set(rows.map((r) => labelOf(r[slice])))];
            if (additive && nonNeg && sliceVals.length >= 2 && sliceVals.length <= 12 && !looksTemporal(sliceVals)) {
                out.add('pie'); out.add('doughnut');
            }
            // Funnel: 3 to 8 stages that only ever shrink.
            if (!series && !temporal && ms.length === 1 && additive && nonNeg && xVals.length >= 3 && xVals.length <= 8) {
                const vals = xVals.map((v) => rows.filter((r) => labelOf(r[x]) === v).reduce((t, r) => t + num(r[ms[0]]), 0));
                if (vals.every((v, k) => k === 0 || v <= vals[k - 1])) out.add('funnel');
            }
            // Heatmap: a two-way grid.
            if (series) {
                const sv = new Set(rows.map((r) => labelOf(r[series]))).size;
                if (xVals.length >= 2 && sv >= 2 && xVals.length <= 40 && sv <= 20) out.add('heatmap');
            }
        }
        return TYPES.filter(([t]) => out.has(t));
    }

    // ── time grain (day / week / month / quarter / year) ─────────────────
    const GRAIN_LABEL = { day: 'Day', week: 'Week', month: 'Month', quarter: 'Quarter', year: 'Year' };
    const GRAIN_ADJ = { day: 'daily', week: 'weekly', month: 'monthly', quarter: 'quarterly', year: 'yearly' };
    const pad2 = (n) => String(n).padStart(2, '0');

    function parseDate(v) {
        const m = String(v).match(/^(\d{4})-(\d{2})-(\d{2})/);
        return m ? new Date(Date.UTC(+m[1], +m[2] - 1, +m[3])) : null;
    }
    // The column holding real dates, if any: the one the time grain applies to.
    function dateColumn(rows, a) {
        return a.labels.find((c) => rows.some((r) => !blank(r[c]))
            && rows.every((r) => blank(r[c]) || parseDate(r[c]))) || null;
    }
    // The grain the result came back at, read from its dates.
    function detectGrain(rows, col) {
        const ds = [...new Set(rows.map((r) => parseDate(r[col])).filter(Boolean).map((d) => d.getTime()))]
            .sort((p, q) => p - q).map((t) => new Date(t));
        if (ds.length < 2) return ds.length && ds[0].getUTCDate() === 1 ? 'month' : 'day';
        const steps = (f) => ds.slice(1).every((d, k) => f(ds[k], d));
        const months = (p, q) => (q.getUTCFullYear() - p.getUTCFullYear()) * 12 + q.getUTCMonth() - p.getUTCMonth();
        if (ds.every((d) => d.getUTCDate() === 1)) {
            // Every 1 January, or every 1 April (financial years), is yearly data.
            if (ds.every((d) => d.getUTCMonth() === 0) || ds.every((d) => d.getUTCMonth() === 3)) return 'year';
            if (ds.every((d) => d.getUTCMonth() % 3 === 0) && steps((p, q) => months(p, q) % 3 === 0)) return 'quarter';
            return 'month';
        }
        if (ds.every((d) => d.getUTCDay() === 1) && steps((p, q) => (q - p) % (7 * 864e5) === 0)) return 'week';
        return 'day';
    }
    // Financial year: FY27 runs 1 Apr 2026 to 31 Mar 2027, and Q1 is Apr-Jun.
    // Keys sort in time order: 2026-FQ1 (Apr-Jun 2026) ... 2026-FQ4 (Jan-Mar 2027).
    const fyStart = (d) => (d.getUTCMonth() >= 3 ? d.getUTCFullYear() : d.getUTCFullYear() - 1);
    const fyShort = (start) => String((start + 1) % 100).padStart(2, '0');
    function isQuarterStarts(xs, step = 3) {
        const ds = [...new Set(xs.map((x) => parseDate(x)).filter(Boolean).map((d) => d.getTime()))].sort((p, q) => p - q);
        if (ds.length < 2) return false;
        const mi = (t) => { const d = new Date(t); return d.getUTCFullYear() * 12 + d.getUTCMonth(); };
        return ds.every((t) => new Date(t).getUTCMonth() % 3 === 0)
            && ds.slice(1).every((t, k) => (mi(t) - mi(ds[k])) % step === 0);
    }
    function bucketKey(d, grain) {
        const y = d.getUTCFullYear(), m = d.getUTCMonth() + 1;
        if (grain === 'year') return `${fyStart(d)}-FY`;
        if (grain === 'quarter') return `${fyStart(d)}-FQ${Math.floor(((m + 8) % 12) / 3) + 1}`;
        if (grain === 'month') return `${y}-${pad2(m)}-01`;
        if (grain === 'week') {
            const w = new Date(d.getTime() - ((d.getUTCDay() + 6) % 7) * 864e5);   // Monday
            return `${w.getUTCFullYear()}-${pad2(w.getUTCMonth() + 1)}-${pad2(w.getUTCDate())}W`;
        }
        return `${y}-${pad2(m)}-${pad2(d.getUTCDate())}`;
    }
    // Rolls rows up to a coarser grain: counts and amounts are added, rates and
    // averages are averaged. Other text columns (lender…) stay as they are.
    function regrain(rows, col, grain, a) {
        const others = a.labels.filter((c) => c !== col);
        const groups = new Map();
        rows.forEach((r) => {
            const d = parseDate(r[col]);
            const b = d ? bucketKey(d, grain) : labelOf(r[col]);
            const k = [b, ...others.map((c) => labelOf(r[c]))].join('\u0001');
            let g = groups.get(k);
            if (!g) {
                g = { row: { ...r, [col]: b }, n: 0 };
                a.numeric.forEach((m) => { g.row[m] = 0; });
                groups.set(k, g);
            }
            g.n += 1;
            a.numeric.forEach((m) => { g.row[m] += num(r[m]); });
        });
        return [...groups.values()].map((g) => {
            a.numeric.forEach((m) => { if (NON_ADDITIVE.test(m)) g.row[m] /= g.n; });
            return g.row;
        }).sort((p, q) => String(p[col]).localeCompare(String(q[col])));
    }

    // ── mount: toolbar + filters + view ──────────────────────────────────
    function chartHeight(spec, d) {
        if (spec.type === 'hbar') return Math.min(560, Math.max(240, d.xs.length * 30 + 60));
        if (spec.type === 'heatmap') return Math.max(260, d.series.length * 34 + 110);
        return spec.type === 'pie' || spec.type === 'doughnut' ? 300 : 320;
    }

    // Text columns worth filtering on: a handful to a few dozen distinct values.
    function filterColumns(rows, a) {
        return a.labels.filter((c) => { const n = a.distinct(c); return n >= 2 && n <= 60; });
    }

    // Custom dates: keeps rows whose date falls between from and to (inclusive).
    function applyRange(rows, col, range) {
        if (!col || !range || (!range.from && !range.to)) return rows;
        return rows.filter((r) => {
            const d = String(r[col] || '').slice(0, 10);
            return d && (!range.from || d >= range.from) && (!range.to || d <= range.to);
        });
    }
    function applyFilters(rows, exclude) {
        const active = Object.entries(exclude || {}).filter(([, v]) => Array.isArray(v) && v.length);
        if (!active.length) return rows;
        const sets = active.map(([c, v]) => [c, new Set(v)]);
        return rows.filter((r) => sets.every(([c, set]) => !set.has(labelOf(r[c]))));
    }

    // Puts every panel's categories in the first panel's order, so linked
    // charts line up (hovering one category highlights the same one in all).
    function reorderTo(d, order) {
        const idx = order.map((x) => d.xs.indexOf(x));
        return { xs: order.slice(), series: d.series.map((s) => ({ ...s, values: idx.map((k) => (k < 0 ? 0 : s.values[k])) })) };
    }

    let _group = 0;

    // One level of a chart: toolbar, filters and the view. mount() below stacks
    // these levels for drill-down.
    function mountLevel(el, rows, spec, opts) {
        opts = opts || {};
        spec = { ...(suggest(rows, '') || {}), ...(spec || {}) };
        spec.exclude = { ...(spec.exclude || {}) };
        const a = analyze(rows);
        const fcols = filterColumns(rows, a);
        const values = {};          // column -> distinct values in data order
        const display = {};         // column -> value -> readable label
        a.labels.forEach((c) => {
            values[c] = [...new Set(rows.map((r) => labelOf(r[c])))];
            const names = displayNames(values[c]);
            display[c] = new Map(values[c].map((v, k) => [v, names[k]]));
        });
        const shown = (c, v) => (display[c] && display[c].get(v)) || displayNames([v])[0];
        const dateCol = dateColumn(rows, a);
        const dataGrain = dateCol ? detectGrain(rows, dateCol) : null;
        const grainRank = (g) => GRAINS.indexOf(g);
        if (!dateCol || !GRAINS.includes(spec.grain) || grainRank(spec.grain) <= grainRank(dataGrain)) spec.grain = null;

        let chart = null;
        const charts = [];
        const group = 'viz' + (++_group);
        // The chart engine loads on first use (lazy.js): a chart waiting for it
        // draws when it arrives, unless a newer view or destroy() came first.
        let viewNo = 0, gone = false;

        el.classList.add('viz');
        el.innerHTML = `
            <div class="viz-bar">
                <div class="viz-types"></div>
                <div class="viz-actions">
                    <button type="button" data-act="zoom" title="Zoom: drag on the chart, use the slider, or scroll">🔍 Zoom</button>
                    <button type="button" data-act="menu" title="Customise">⚙︎ Customise</button>
                    <button type="button" data-act="png" title="Download as image">⤓ PNG</button>
                    ${opts.onPin ? '<button type="button" data-act="pin" class="viz-pin" title="Pin to a dashboard">📌 Pin</button>' : ''}
                    ${opts.onUpdate ? `<button type="button" data-act="update" class="viz-pin" title="Replace the widget's query with this answer">↻ ${esc(opts.updateLabel || 'Update widget')}</button>` : ''}
                </div>
            </div>
            <div class="viz-menu" hidden></div>
            <div class="viz-filters"></div>
            <div class="viz-drill" hidden></div>
            <div class="viz-note" data-note hidden></div>
            <div class="viz-body"></div>
            <div data-view="table" hidden></div>`;
        const typesEl = el.querySelector('.viz-types');
        const body = el.querySelector('.viz-body');
        // The table is always built (hidden unless picked), so the full data is
        // one click away; it follows the filters and grain like every other view.
        const tableEl = el.querySelector('[data-view="table"]');
        const menu = el.querySelector('.viz-menu');
        const filtersEl = el.querySelector('.viz-filters');
        const drill = el.querySelector('.viz-drill');
        const noteEl = el.querySelector('[data-note]');
        // Fixed-height mode (dashboard widgets): charts fill the card instead of
        // sizing to their data.
        const fixedH = opts.height || 0;

        const disposeCharts = () => {
            charts.splice(0).forEach((c) => c.dispose());
            chart = null;
            try { echarts.disconnect(group); } catch (e) { /* not connected */ }
        };
        const metrics = () => (spec.y.length ? spec.y : a.numeric.slice(0, 1));
        const snapshot = () => ({ ...spec, y: spec.y.slice(), exclude: { ...spec.exclude } });
        const emit = () => { if (opts.onChange) opts.onChange(snapshot()); };

        // Filters and custom dates first, then the chosen time grain.
        function prepared() {
            let r = applyRange(applyFilters(rows, spec.exclude), dateCol, spec.range);
            if (dateCol && spec.grain) r = regrain(r, dateCol, spec.grain, a);
            return r;
        }

        // ── drill-down ──
        function offerDrill(picks) {
            if (!opts.onDrill || !picks.length || picks.some((p) => p.value === undefined || p.value === 'Others')) return;
            drill.hidden = false;
            drill.classList.remove('anim-pop'); void drill.offsetWidth; drill.classList.add('anim-pop');
            const text = picks.map((p) => esc(p.label)).join(' · ');
            drill.innerHTML = `<button type="button" data-drill>🔍 Drill into <b>${text}</b></button>
                               <button type="button" data-drill-close title="Close">✕</button>`;
            drill.querySelector('[data-drill]').onclick = () => { drill.hidden = true; opts.onDrill(picks); };
            drill.querySelector('[data-drill-close]').onclick = () => { drill.hidden = true; };
        }
        const pick = (col, value) => ({ column: col, value, label: shown(col, value),
                                        grain: col === dateCol && spec.grain ? spec.grain : null });

        // ── chart type buttons: only the ones valid for this data ──
        function drawTypes(fRows) {
            const base = fRows.length ? fRows : rows;
            const valid = validTypes(base, spec);
            if (!valid.some(([t]) => t === spec.type)) {
                const want = (suggest(base, '') || {}).type;
                spec.type = valid.some(([t]) => t === want) ? want
                    : ['bar', 'line', 'hbar', 'cards', 'table'].find((t) => valid.some(([v]) => v === t));
            }
            typesEl.innerHTML = valid.map(([t, l]) =>
                `<button type="button" data-type="${t}" class="${t === spec.type ? 'on' : ''}">${l}</button>`).join('');
            typesEl.querySelectorAll('[data-type]').forEach((b) => b.addEventListener('click', () => {
                spec.type = b.getAttribute('data-type');
                update();
            }));
        }

        // ── filter bar: time grain, filters, drill picker ──
        function filterLabel(c) {
            const out = (spec.exclude[c] || []).filter((v) => values[c].includes(v)).length;
            const total = values[c].length;
            return { on: out > 0, html: `${esc(pretty(c))}: <b>${out ? `${total - out} of ${total}` : 'All'}</b> ▾` };
        }
        function anyFilter() { return rangeOn() || fcols.some((c) => (spec.exclude[c] || []).length); }

        // ── custom dates ──
        // Only filters the rows already in this result; the picker says what
        // dates the result covers.
        const dateBounds = (() => {
            if (!dateCol) return null;
            const ds = rows.map((r) => String(r[dateCol] || '').slice(0, 10)).filter((d) => /^\d{4}-\d{2}-\d{2}$/.test(d)).sort();
            return ds.length ? { min: ds[0], max: ds[ds.length - 1] } : null;
        })();
        const rangeOn = () => !!(spec.range && (spec.range.from || spec.range.to));
        const nice = (d) => niceDate(d, false);
        function rangeLabel() {
            if (!rangeOn()) return '📅 Dates: <b>All</b> ▾';
            const { from, to } = spec.range;
            return `📅 <b>${from && to ? `${nice(from)} – ${nice(to)}` : from ? `From ${nice(from)}` : `Up to ${nice(to)}`}</b> ▾`;
        }
        function presets() {
            const iso = (d) => d.toISOString().slice(0, 10);
            const now = new Date();
            const y = now.getFullYear(), m = now.getMonth();
            const day = (yy, mm, dd) => new Date(Date.UTC(yy, mm, dd));
            // Start of this financial quarter (Apr, Jul, Oct or Jan); month 12 of
            // last year is January of this one.
            const qs = day(m >= 3 ? y : y - 1, Math.floor(((m + 9) % 12) / 3) * 3 + 3, 1);
            const fy = m >= 3 ? y : y - 1;
            return [
                ['This month', iso(day(y, m, 1)), iso(day(y, m + 1, 0))],
                ['Last month', iso(day(y, m - 1, 1)), iso(day(y, m, 0))],
                ['Last 3 months', iso(day(y, m - 2, 1)), iso(day(y, m + 1, 0))],
                ['This quarter', iso(qs), iso(day(qs.getUTCFullYear(), qs.getUTCMonth() + 3, 0))],
                [`This FY (FY${fyShort(fy)})`, iso(day(fy, 3, 1)), iso(day(fy + 1, 3, 0))],
            ];
        }
        function toggleRange(host) {
            const wasOpen = !!host.querySelector('.viz-pop');
            closePops();
            if (wasOpen) return;
            const r = spec.range || {};
            const b = dateBounds || { min: '', max: '' };
            const pop = document.createElement('div');
            pop.className = 'viz-pop viz-range anim-pop';
            pop.innerHTML = `
                <div class="viz-range-presets">${presets().map(([l, f, t], k) =>
                    `<button type="button" data-preset="${k}">${esc(l)}</button>`).join('')}</div>
                <div class="viz-range-row">
                    <label>From<input type="date" data-from value="${esc(r.from || '')}" min="${b.min}" max="${b.max}"></label>
                    <label>To<input type="date" data-to value="${esc(r.to || '')}" min="${b.min}" max="${b.max}"></label>
                </div>
                ${dateBounds ? `<div class="viz-range-note">This result covers ${nice(b.min)} – ${nice(b.max)}. For other dates, ask in chat.</div>` : ''}
                <div class="viz-pop-foot"><button type="button" data-clear>Clear</button><button type="button" data-done>Apply</button></div>`;
            host.appendChild(pop);
            pop.addEventListener('click', (e) => e.stopPropagation());
            const fromEl = pop.querySelector('[data-from]'), toEl = pop.querySelector('[data-to]');
            const apply = (from, to) => {
                if (from && to && from > to) [from, to] = [to, from];
                spec.range = from || to ? { from: from || '', to: to || '' } : null;
                closePops();
                update();
            };
            pop.querySelectorAll('[data-preset]').forEach((btn) => btn.addEventListener('click', () => {
                const [, f, t] = presets()[+btn.getAttribute('data-preset')];
                apply(f, t);
            }));
            pop.querySelector('[data-clear]').onclick = () => apply('', '');
            pop.querySelector('[data-done]').onclick = () => apply(fromEl.value, toEl.value);
            fromEl.focus();
        }

        function drawFilters() {
            const drillCol = spec.x;
            const drillVals = drillCol ? [...new Set(prepared().map((r) => labelOf(r[drillCol])))] : [];
            const current = spec.grain || dataGrain;
            const grain = dateCol ? `
                <label class="viz-grain" title="Time grain">📅
                    <select data-grain>${GRAINS.map((g) => (grainRank(g) < grainRank(dataGrain) ? ''
                        : `<option value="${g}" ${current === g ? 'selected' : ''}>${GRAIN_LABEL[g]}</option>`)).join('')}</select></label>
                <div class="viz-filter"><button type="button" data-range class="${rangeOn() ? 'on' : ''}" title="Custom dates">${rangeLabel()}</button></div>` : '';
            filtersEl.innerHTML = `
                ${grain}
                ${fcols.length ? '<span class="viz-filter-label">Filter</span>' : ''}
                ${fcols.map((c) => {
                    const l = filterLabel(c);
                    return `<div class="viz-filter"><button type="button" data-filter="${esc(c)}" class="${l.on ? 'on' : ''}">${l.html}</button></div>`;
                }).join('')}
                <button type="button" class="viz-filter-reset" data-reset ${anyFilter() ? '' : 'hidden'}>Reset</button>
                ${opts.onDrill && drillCol && drillVals.length > 1 && CHART_TYPES.has(spec.type) ? `
                    <label class="viz-drill-pick">🔍 Drill into
                        <select data-drill-pick><option value="">choose ${esc(pretty(drillCol))}…</option>
                        ${drillVals.map((v) => `<option value="${esc(v)}">${esc(shown(drillCol, v))}</option>`).join('')}</select>
                    </label>` : ''}`;
            filtersEl.hidden = !filtersEl.innerHTML.trim();
            filtersEl.querySelectorAll('[data-filter]').forEach((b) => b.addEventListener('click', (e) => {
                e.stopPropagation();
                toggleFilter(b.parentElement, b.getAttribute('data-filter'));
            }));
            filtersEl.querySelector('[data-reset]').onclick = () => { spec.exclude = {}; spec.range = null; update(); };
            const dp = filtersEl.querySelector('[data-drill-pick]');
            if (dp) dp.onchange = () => { if (dp.value) opts.onDrill([pick(drillCol, dp.value)]); dp.value = ''; };
            const gs = filtersEl.querySelector('[data-grain]');
            if (gs) gs.onchange = () => {
                spec.grain = gs.value === dataGrain ? null : gs.value;
                update();
            };
            const rb = filtersEl.querySelector('[data-range]');
            if (rb) rb.addEventListener('click', (e) => { e.stopPropagation(); toggleRange(rb.parentElement); });
        }

        // A filter list stays open while values are ticked; each tick applies at
        // once. It closes on Done, Esc, a click outside, or its button again.
        let popDirty = false;
        function toggleFilter(host, col) {
            const wasOpen = !!host.querySelector('.viz-pop');
            closePops();
            if (wasOpen) return;
            const pop = document.createElement('div');
            pop.className = 'viz-pop anim-pop';
            pop.innerHTML = `
                <input type="search" placeholder="Type to search · Enter = only these" data-q autocomplete="off">
                <div class="viz-pop-acts"><button type="button" data-all>Select all</button><button type="button" data-none>Clear</button><button type="button" data-only-top>Top 5</button></div>
                <div class="viz-pop-list">${values[col].map((v) => `
                    <label data-v="${esc(shown(col, v).toLowerCase())}"><input type="checkbox" value="${esc(v)}" ${(spec.exclude[col] || []).includes(v) ? '' : 'checked'}> <span>${esc(shown(col, v))}</span></label>`).join('')}</div>
                <div class="viz-pop-foot"><span data-count></span><button type="button" data-done>Done</button></div>`;
            host.appendChild(pop);
            pop.addEventListener('click', (e) => e.stopPropagation());
            const boxes = () => [...pop.querySelectorAll('input[type=checkbox]')];
            const count = () => {
                const on = boxes().filter((c) => c.checked).length;
                pop.querySelector('[data-count]').textContent = `${on} of ${values[col].length} selected`;
            };
            const apply = () => {
                spec.exclude[col] = boxes().filter((c) => !c.checked).map((c) => c.value);
                popDirty = true;
                // Update this filter's button and the views; the list stays open.
                const btn = host.querySelector('[data-filter]');
                const l = filterLabel(col);
                btn.innerHTML = l.html;
                btn.classList.toggle('on', l.on);
                filtersEl.querySelector('[data-reset]').hidden = !anyFilter();
                count();
                refreshViews();
            };
            boxes().forEach((c) => c.addEventListener('change', apply));
            const setAll = (on) => { boxes().forEach((c) => { if (!c.closest('label').hidden) c.checked = on; }); apply(); };
            pop.querySelector('[data-all]').onclick = () => setAll(true);
            pop.querySelector('[data-none]').onclick = () => setAll(false);
            // Top 5 by the first metric, over the rows the other filters leave.
            pop.querySelector('[data-only-top]').onclick = () => {
                const m = metrics()[0], totals = new Map();
                applyFilters(rows, { ...spec.exclude, [col]: [] }).forEach((r) => {
                    const k = labelOf(r[col]); totals.set(k, (totals.get(k) || 0) + num(r[m]));
                });
                const keep = new Set([...totals.entries()].sort((p, q) => q[1] - p[1]).slice(0, 5).map(([k]) => k));
                boxes().forEach((c) => { c.checked = keep.has(c.value); });
                apply();
            };
            pop.querySelector('[data-done]').onclick = () => closePops();
            // Type to search: every word typed must appear, in any order.
            // Enter keeps only the matches ticked (and applies, as ticks do).
            const q = pop.querySelector('[data-q]');
            const labels = [...pop.querySelectorAll('label[data-v]')];
            q.focus();
            q.addEventListener('input', () => {
                const words = q.value.toLowerCase().split(/\s+/).filter(Boolean);
                labels.forEach((l) => { l.hidden = !words.every((w) => l.getAttribute('data-v').includes(w)); });
            });
            q.addEventListener('keydown', (e) => {
                if (e.key !== 'Enter') return;
                e.preventDefault();
                if (!q.value.trim() || !labels.some((l) => !l.hidden)) return;
                labels.forEach((l) => { l.querySelector('input').checked = !l.hidden; });
                apply();
            });
            count();
        }
        function closePops() {
            const had = el.querySelectorAll('.viz-pop');
            had.forEach((p) => p.remove());
            // Rebuild the bar once the list closes, so the drill picker matches.
            if (had.length && popDirty) { popDirty = false; drawFilters(); }
        }
        // Charts paint their own colours, so a theme switch redraws them.
        const onTheme = () => drawViews(prepared());
        window.addEventListener('aia-theme', onTheme);
        const onDocClick = () => closePops();
        const onKey = (e) => { if (e.key === 'Escape') closePops(); };
        document.addEventListener('click', onDocClick);
        document.addEventListener('keydown', onKey);

        // ── customise menu ──
        function drawMenu() {
            const isChart = CHART_TYPES.has(spec.type);
            const opt = (v, l, cur) => `<option value="${esc(v)}" ${cur === v ? 'selected' : ''}>${esc(l)}</option>`;
            const metricBoxes = a.numeric.length > 1 ? `
                <div class="viz-field"><label>Metrics</label><div class="viz-chips">${a.numeric.map((m) =>
                    `<label class="viz-chip"><input type="checkbox" data-metric="${esc(m)}" ${spec.y.includes(m) ? 'checked' : ''}> ${esc(pretty(m))}</label>`).join('')}</div></div>` : '';
            const grouping = isChart && a.labels.length >= 2 ? `
                <div class="viz-field"><label>Group by</label><select data-k="x">${a.labels.map((c) => opt(c, pretty(c), spec.x)).join('')}</select></div>
                <div class="viz-field"><label>Split by</label><select data-k="series">${opt('', 'Nothing', spec.series || '')}${a.labels.filter((c) => c !== spec.x).map((c) => opt(c, pretty(c), spec.series)).join('')}</select></div>` : '';
            menu.innerHTML = `
                ${grouping}
                <div class="viz-field"><label>Sort</label><select data-k="sort">
                    ${[['none', 'As returned'], ['desc', 'Highest first'], ['asc', 'Lowest first'], ['az', 'A → Z']].map(([v, l]) => opt(v, l, spec.sort)).join('')}</select></div>
                <div class="viz-field"><label>Show</label><select data-k="top">
                    ${[[0, 'All'], [5, 'Top 5'], [10, 'Top 10'], [20, 'Top 20']].map(([v, l]) =>
                        `<option value="${v}" ${spec.top === v ? 'selected' : ''}>${l}</option>`).join('')}</select></div>
                ${metricBoxes}
                <div class="viz-field viz-toggles">
                    <label class="viz-chip"><input type="checkbox" data-k="short" ${spec.short ? 'checked' : ''}> Short numbers (L / Cr)</label>
                    ${isChart ? `<label class="viz-chip"><input type="checkbox" data-k="labels" ${spec.labels ? 'checked' : ''}> Values on chart</label>` : ''}
                    ${isChart && (spec.series || spec.y.length > 1) ? `<label class="viz-chip"><input type="checkbox" data-k="stacked" ${spec.stacked ? 'checked' : ''}> Stacked</label>` : ''}
                </div>`;
            menu.querySelectorAll('select').forEach((sel) => sel.addEventListener('change', () => {
                const k = sel.getAttribute('data-k');
                if (k === 'top') spec.top = Number(sel.value);
                else if (k === 'series') spec.series = sel.value || null;
                else spec[k] = sel.value;
                if (k === 'x' && spec.series === spec.x) spec.series = null;
                update();
            }));
            menu.querySelectorAll('input[data-k]').forEach((c) => c.addEventListener('change', () => {
                spec[c.getAttribute('data-k')] = c.checked;
                update();
            }));
            menu.querySelectorAll('input[data-metric]').forEach((c) => c.addEventListener('change', () => {
                const chosen = [...menu.querySelectorAll('input[data-metric]:checked')].map((i) => i.getAttribute('data-metric'));
                if (!chosen.length) { c.checked = true; return; }   // keep at least one metric
                spec.y = a.numeric.filter((m) => chosen.includes(m));
                update();
            }));
        }

        // ── one chart ──
        function addChart(host, height, option, d, panelSpec) {
            host.innerHTML = `<div class="viz-canvas" style="height:${height}px"></div>`;
            const c = echarts.init(host.firstElementChild, null, { renderer: 'canvas' });
            c.setOption(option);
            charts.push(c);
            if (!opts.onDrill || !panelSpec.x || panelSpec.type === 'heatmap') return c;
            const pieLikeType = ['pie', 'doughnut', 'funnel'].includes(panelSpec.type);
            // A click on a bar, point or slice: that category (and its split, if any).
            c.on('click', (p) => {
                c.__picked = true;
                const v = pieLikeType ? (p.data && p.data.raw !== undefined ? p.data.raw : p.name) : d.xs[p.dataIndex];
                const picks = [pick(panelSpec.x, v)];
                if (panelSpec.series && !pieLikeType && p.seriesName) picks.push(pick(panelSpec.series, p.seriesName));
                offerDrill(picks);
            });
            // A click anywhere else in the plot (between line points, an axis
            // label): the nearest category.
            if (!pieLikeType) {
                c.getZr().on('click', (e) => {
                    if (c.__picked) { c.__picked = false; return; }
                    const pt = [e.offsetX, e.offsetY];
                    if (!c.containPixel({ gridIndex: 0 }, pt)) return;
                    const v = c.convertFromPixel({ gridIndex: 0 }, pt);
                    const k = Math.round(panelSpec.type === 'hbar' ? v[1] : v[0]);
                    if (k >= 0 && k < d.xs.length) offerDrill([pick(panelSpec.x, d.xs[k])]);
                });
            }
            return c;
        }

        // Linked pies: hovering a slice highlights the SAME name in the others.
        // (ECharts' own linking matches by screen position, which in two pies
        // of different proportions points at different lenders.)
        function linkPiesByName(list) {
            const indexOf = (c, name) => (c.getOption().series[0].data || []).findIndex((it) => it.name === name);
            list.forEach((c, i) => {
                c.on('mouseover', (p) => list.forEach((o, j) => {
                    if (j === i) return;
                    const k = indexOf(o, p.name);
                    o.dispatchAction({ type: 'downplay', seriesIndex: 0 });
                    if (k < 0) return;
                    o.dispatchAction({ type: 'highlight', seriesIndex: 0, dataIndex: k });
                    o.dispatchAction({ type: 'showTip', seriesIndex: 0, dataIndex: k });
                }));
                c.on('mouseout', () => list.forEach((o, j) => {
                    if (j === i) return;
                    o.dispatchAction({ type: 'downplay', seriesIndex: 0 });
                    o.dispatchAction({ type: 'hideTip' });
                }));
            });
        }

        function drawViews(fRows) {
            const ticket = ++viewNo;
            disposeCharts();
            // A short fade when the view changes (type, filter, grain).
            body.classList.remove('viz-enter'); void body.offsetWidth; body.classList.add('viz-enter');
            tableEl.classList.remove('viz-enter'); void tableEl.offsetWidth; tableEl.classList.add('viz-enter');
            drill.hidden = true;
            const cartesianType = ['bar', 'hbar', 'line', 'area'].includes(spec.type);
            const zoomBtn = el.querySelector('[data-act="zoom"]');
            zoomBtn.hidden = !cartesianType;
            zoomBtn.classList.toggle('on', !!spec.zoom);
            el.querySelector('[data-act="png"]').hidden = !(CHART_TYPES.has(spec.type) || spec.type === 'table');
            // Rolling a unique count up from months adds the months together.
            const rolled = dateCol && spec.grain;
            noteEl.hidden = !(rolled && metrics().some((m) => /count|unique|distinct|qec|cnt/i.test(m)));
            if (!noteEl.hidden) {
                noteEl.textContent = `${GRAIN_LABEL[spec.grain]} figures add up the ${GRAIN_ADJ[dataGrain]} rows, ` +
                    `so a unique count can include the same borrower once per ${dataGrain}.`;
            }
            renderTable(tableEl, fRows.length ? fRows : rows, spec);
            tableEl.hidden = spec.type !== 'table';
            body.hidden = spec.type === 'table';
            body.innerHTML = '';
            if (spec.type === 'table') return;
            if (!fRows.length) { body.innerHTML = '<div class="viz-empty">No rows match these filters.</div>'; return; }
            if (spec.type === 'cards') { body.innerHTML = cardsHtml(fRows, spec); return; }
            if (typeof echarts === 'undefined') {
                const failed = () => {
                    body.innerHTML = '<div class="viz-empty">Charts could not load (check the connection). Showing the table.</div>';
                    tableEl.hidden = false;
                };
                if (!window.AIALazy) { failed(); return; }
                body.innerHTML = '<div class="viz-empty">Loading chart…</div>';
                const still = () => ticket === viewNo && !gone;
                AIALazy.load('echarts').then(() => { if (still()) drawViews(prepared()); }, () => { if (still()) failed(); });
                return;
            }

            const pie = ['pie', 'doughnut', 'funnel'].includes(spec.type);
            const ms = metrics();
            // A pie shows one dimension: with a split column (month x lender), each
            // slice is a split value (lender share) summed over the axis.
            const panelSpec = (ys) => {
                const ps = { ...spec, y: ys };
                if (pie && spec.series) { ps.x = spec.series; ps.series = null; } else if (pie) ps.series = null;
                ps._keys = values[ps.series || ps.x] || null;
                return ps;
            };
            const build = (d, ps) => (['pie', 'doughnut', 'funnel'].includes(ps.type) ? pieLike(d, ps)
                : ps.type === 'heatmap' ? heatmap(d, ps) : cartesian(d, ps));

            // Panels: one chart per metric when the metrics cannot share one chart:
            //  - split by a column (each metric needs its own set of series),
            //  - pies (one metric per pie),
            //  - 3+ metrics of very different size,
            let panels = null;
            if (spec.type !== 'heatmap' && ms.length > 1 && (spec.series || pie)) panels = ms;
            //  - 2 metrics of very different size as horizontal bars (no second axis there).
            const minMetrics = spec.type === 'hbar' ? 2 : 3;
            if (!panels && !pie && spec.type !== 'heatmap' && !spec.series && ms.length >= minMetrics) {
                const d0 = shape(fRows, spec);
                const maxes = d0.series.map((x) => Math.max(0, ...x.values.map(Math.abs)));
                if (Math.max(...maxes) / (Math.min(...maxes.filter((m) => m > 0)) || 1) >= 25) panels = ms;
            }

            if (panels) {
                const specs = panels.map((m) => panelSpec([m]));
                const ds = specs.map((ps) => shape(fRows, ps));
                // Same categories in the same order in every panel.
                for (let k = 1; k < ds.length; k++) ds[k] = reorderTo(ds[k], ds[0].xs);
                if (pie && ds[0].xs.length > 9 && !spec.top) {
                    const first = ds[0].series[0].values;
                    const keep = ds[0].xs.map((x, k) => [x, first[k]]).sort((p, q) => q[1] - p[1]).slice(0, 8).map(([x]) => x);
                    specs.forEach((ps) => { ps._pieKeep = keep; });
                }
                const each = fixedH ? Math.max(pie ? 240 : 210, Math.floor(fixedH / panels.length) - 26)
                                    : (pie ? 280 : spec.type === 'hbar' ? null : 260);
                body.innerHTML = `<div class="viz-panels ${pie && !fixedH ? 'viz-panels-grid' : ''}">${panels.map((m) =>
                    `<div class="viz-mini"><div class="viz-mini-title">${esc(pretty(m))}</div><div></div></div>`).join('')}</div>`;
                body.querySelectorAll('.viz-mini').forEach((host, k) => {
                    addChart(host.lastElementChild, each || chartHeight(specs[k], ds[k]), build(ds[k], specs[k]), ds[k], specs[k]);
                });
                chart = charts[0];
                if (pie) linkPiesByName(charts);
                else {
                    // Bars and lines share one axis order, so position-based linking is right.
                    charts.forEach((c) => { c.group = group; });
                    try { echarts.connect(group); } catch (e) { /* ignore */ }
                }
                return;
            }
            const ps = panelSpec(ms);
            const d = shape(fRows, ps);
            chart = addChart(body, fixedH || chartHeight(ps, d), build(d, ps), d, ps);
        }

        // Views only: used while a filter list is open, so it is not rebuilt.
        function refreshViews() {
            const fRows = prepared();
            drawTypes(fRows);
            drawViews(fRows);
            if (!menu.hidden) drawMenu();
            emit();
        }

        function draw() {
            const fRows = prepared();
            drawTypes(fRows);
            popDirty = false;
            el.querySelectorAll('.viz-pop').forEach((p) => p.remove());
            drawFilters();
            drawViews(fRows);
        }

        function update() {
            draw();
            if (!menu.hidden) drawMenu();
            emit();
        }

        el.querySelector('[data-act="zoom"]').addEventListener('click', () => { spec.zoom = !spec.zoom; update(); });
        el.querySelector('[data-act="menu"]').addEventListener('click', () => {
            menu.hidden = !menu.hidden;
            if (!menu.hidden) drawMenu();
        });
        const pinBtn = el.querySelector('[data-act="pin"]');
        if (pinBtn) pinBtn.addEventListener('click', () => opts.onPin(snapshot(), pinBtn));
        const updateBtn = el.querySelector('[data-act="update"]');
        if (updateBtn) updateBtn.addEventListener('click', () => opts.onUpdate(snapshot(), updateBtn));

        // The table as an image: what the table view shows, in its current sort.
        // Long tables stop at TABLE_IMG_ROWS rows, with a note saying so.
        function tableImage() {
            const t = TC(), r = 2, data = tableEl._image;
            if (!data) return null;
            const MAX_COL = 260, PAD = 12, ROW = 30, HEAD = 34, FONT = 'Inter, system-ui, sans-serif';
            const rowsShown = data.rows.slice(0, TABLE_IMG_ROWS);
            const more = data.rows.length - rowsShown.length;
            const ctx = document.createElement('canvas').getContext('2d');
            const fit = (text, w) => {
                if (ctx.measureText(text).width <= w) return text;
                let s = text;
                while (s.length > 1 && ctx.measureText(s + '…').width > w) s = s.slice(0, -1);
                return s + '…';
            };
            ctx.font = `600 12px ${FONT}`;
            const widths = data.head.map((h) => ctx.measureText(h).width);
            ctx.font = `400 12px ${FONT}`;
            rowsShown.forEach((row) => row.forEach((v, k) => { widths[k] = Math.max(widths[k], ctx.measureText(v).width); }));
            const colW = widths.map((w) => Math.min(MAX_COL, Math.ceil(w)) + PAD * 2);
            const W = colW.reduce((a, b) => a + b, 0), H = HEAD + rowsShown.length * ROW + (more > 0 ? ROW : 0);
            const canvas = document.createElement('canvas');
            canvas.width = W * r; canvas.height = H * r;
            const c = canvas.getContext('2d');
            c.scale(r, r);
            c.fillStyle = t.surface; c.fillRect(0, 0, W, H);
            c.textBaseline = 'middle';
            const drawRow = (cells, y, h, head) => {
                let x = 0;
                cells.forEach((v, k) => {
                    c.font = `${head ? 600 : 400} 12px ${FONT}`;
                    c.fillStyle = head ? t.dim : t.text;
                    const text = fit(v, colW[k] - PAD * 2);
                    c.textAlign = data.num[k] ? 'right' : 'left';
                    c.fillText(text, data.num[k] ? x + colW[k] - PAD : x + PAD, y + h / 2);
                    x += colW[k];
                });
                c.fillStyle = t.border; c.fillRect(0, y + h - 1, W, 1);
            };
            drawRow(data.head, 0, HEAD, true);
            rowsShown.forEach((row, i) => {
                const y = HEAD + i * ROW;
                if (i % 2) { c.fillStyle = t.grid; c.fillRect(0, y, W, ROW); }
                drawRow(row, y, ROW, false);
            });
            if (more > 0) {
                c.font = `400 11px ${FONT}`; c.fillStyle = t.dim; c.textAlign = 'left';
                c.fillText(`…and ${more} more row${more === 1 ? '' : 's'} (download CSV or Excel for all of them)`, PAD, H - ROW / 2);
            }
            return canvas.toDataURL('image/png');
        }

        // One image for one chart or for all the panels, titles included.
        async function chartImage() {
            const t = TC();
            if (charts.length === 1) return chart.getDataURL({ pixelRatio: 2, backgroundColor: t.surface });
            const r = 2, box = body.getBoundingClientRect();
            const canvas = document.createElement('canvas');
            canvas.width = box.width * r; canvas.height = box.height * r;
            const ctx = canvas.getContext('2d');
            ctx.fillStyle = t.surface; ctx.fillRect(0, 0, canvas.width, canvas.height);
            ctx.fillStyle = t.dim; ctx.font = `600 ${11 * r}px Inter, system-ui, sans-serif`;
            body.querySelectorAll('.viz-mini-title').forEach((t) => {
                const b = t.getBoundingClientRect();
                ctx.fillText(t.textContent, (b.left - box.left) * r, (b.top - box.top + 11) * r);
            });
            for (const c of charts) {
                const b = c.getDom().getBoundingClientRect();
                const img = new Image();
                img.src = c.getDataURL({ pixelRatio: r, backgroundColor: t.surface });
                await img.decode();
                ctx.drawImage(img, (b.left - box.left) * r, (b.top - box.top) * r, b.width * r, b.height * r);
            }
            return canvas.toDataURL('image/png');
        }
        el.querySelector('[data-act="png"]').addEventListener('click', async () => {
            const url = spec.type === 'table' ? tableImage() : chart ? await chartImage() : null;
            if (!url) return;
            const link = document.createElement('a');
            link.href = url;
            link.download = (opts.filename || 'aia_chart') + '.png';
            link.click();
        });

        const ro = new ResizeObserver(() => charts.forEach((c) => c.resize()));
        ro.observe(el);
        draw();

        return {
            getSpec: snapshot,
            setSpec: (s2) => { Object.assign(spec, s2); update(); },
            setRows: (r) => { rows = r; draw(); },
            destroy: () => {
                gone = true;
                ro.disconnect(); disposeCharts();
                document.removeEventListener('click', onDocClick);
                document.removeEventListener('keydown', onKey);
                window.removeEventListener('aia-theme', onTheme);
                el.innerHTML = '';
            },
        };
    }

    // ── drill-down in place ──────────────────────────────────────────────
    // The next level from the rows already here, when there is one:
    //  - a period at a coarser grain (Q3 2026) opens into its months;
    //  - otherwise the first other text column that still varies (the lenders
    //    of Aug 2026).
    // The level keeps every row and narrows with the filter bar, so it can be
    // pinned as the same query plus that filter.
    function localDrill(rows, picks, spec) {
        const a = analyze(rows);
        const match = (r, p) => {
            if (p.grain) { const d = parseDate(r[p.column]); return !!d && bucketKey(d, p.grain) === p.value; }
            return labelOf(r[p.column]) === String(p.value);
        };
        const sub = applyRange(applyFilters(rows, spec.exclude), dateColumn(rows, a), spec.range)
            .filter((r) => picks.every((p) => match(r, p)));
        if (!sub.length) return null;
        const varies = (c) => new Set(sub.map((r) => labelOf(r[c]))).size >= 2;
        const used = new Set(picks.map((p) => p.column));
        const timePick = picks.find((p) => p.grain);
        let x = timePick && varies(timePick.column) ? timePick.column : null;
        if (!x) x = a.labels.find((c) => !used.has(c) && varies(c)) || null;
        if (!x) return null;
        const exclude = { ...(spec.exclude || {}) };
        picks.forEach((p) => {
            const keep = new Set(sub.map((r) => labelOf(r[p.column])));
            exclude[p.column] = [...new Set(rows.map((r) => labelOf(r[p.column])))].filter((v) => !keep.has(v));
        });
        const intoTime = timePick && x === timePick.column;
        const series = intoTime && spec.series && !used.has(spec.series) ? spec.series : null;
        return {
            spec: { ...spec, x, series, exclude, grain: intoTime ? null : spec.grain,
                    type: looksTemporal(sub.map((r) => labelOf(r[x]))) ? 'bar' : 'hbar',
                    sort: intoTime ? 'none' : 'desc', top: 0, stacked: !!series },
            caption: `${pretty(x)} breakdown`,
        };
    }

    // A chart with drill-down levels and a breadcrumb back.
    //   opts.meta        { resultId, question } of the root answer (pinning, drills)
    //   opts.fetchDrill  async (picks, meta) -> { rows, chart, text, meta }: a new
    //                    query for a level the rows here cannot show
    function mount(el, rows, spec, opts) {
        opts = opts || {};
        el.classList.add('viz-root');
        el.innerHTML = '<div class="viz-crumbs" hidden></div><div class="viz-level-host"></div>';
        const crumbs = el.firstElementChild;
        const host = el.lastElementChild;
        // level: { rows, spec, label, caption, meta, fixed: picks already applied }
        const levels = [{ rows, spec, label: 'All', caption: '', meta: opts.meta || null, fixed: [] }];
        let cur = 0, handle = null, busy = false, flashTimer = null;

        function save() {
            if (handle) { levels[cur].spec = handle.getSpec(); handle.destroy(); handle = null; }
        }
        function show(i) {
            const forward = i > cur;
            save();
            const moved = i !== cur;
            cur = i;
            const L = levels[i];
            const root = i === 0;
            handle = mountLevel(host, L.rows, L.spec, {
                height: opts.height,
                filename: opts.filename,
                onChange: root ? opts.onChange : null,
                onPin: opts.onPin && L.meta && L.meta.resultId ? (sp, btn) => opts.onPin(sp, btn, L.meta) : null,
                onUpdate: opts.onUpdate && L.meta && L.meta.resultId ? (sp, btn) => opts.onUpdate(sp, btn, L.meta) : null,
                updateLabel: opts.updateLabel,
                onDrill: (picks) => drillTo(picks),
            });
            drawCrumbs();
            // Drilling slides in from the right; going back slides in from the left.
            if (moved) {
                host.classList.remove('anim-fwd', 'anim-back'); void host.offsetWidth;
                host.classList.add(forward ? 'anim-fwd' : 'anim-back');
            }
        }
        function drawCrumbs() {
            crumbs.hidden = levels.length < 2;
            if (crumbs.hidden) { crumbs.innerHTML = ''; return; }
            const trail = levels.map((L, i) => (i === cur
                ? `<b>${esc(L.label)}</b>`
                : `<button type="button" data-lvl="${i}">${esc(L.label)}</button>`)).join('<span class="sep">›</span>');
            const cap = levels[cur].caption;
            crumbs.innerHTML = `
                <div class="viz-crumb-row">
                    <button type="button" class="viz-back" data-back ${cur === 0 ? 'disabled' : ''}>← Back</button>
                    <div class="viz-trail">${trail}</div>
                </div>
                ${cap ? `<div class="viz-caption">${esc(cap)}</div>` : ''}
                <div class="viz-flash" hidden></div>`;
            const back = crumbs.querySelector('[data-back]');
            back.onclick = () => { if (cur > 0) goTo(cur - 1); };
            crumbs.querySelectorAll('[data-lvl]').forEach((b) => { b.onclick = () => goTo(Number(b.getAttribute('data-lvl'))); });
        }
        // Going back drops the levels after the one chosen.
        function goTo(i) { save(); levels.splice(i + 1); show(i); }
        function push(level) { save(); levels.splice(cur + 1); levels.push(level); show(levels.length - 1); }

        function flash(msg) {
            if (crumbs.hidden) { crumbs.hidden = false; crumbs.innerHTML = '<div class="viz-flash"></div>'; }
            const f = crumbs.querySelector('.viz-flash');
            f.hidden = false;
            f.textContent = msg;
            clearTimeout(flashTimer);
            flashTimer = setTimeout(() => { f.hidden = true; if (levels.length < 2) drawCrumbs(); }, 5000);
        }
        function loading(on, label) {
            let o = host.querySelector('.viz-loading');
            if (!on) { if (o) o.remove(); return; }
            if (!o) { o = document.createElement('div'); o.className = 'viz-loading'; host.appendChild(o); }
            o.innerHTML = `<div><span class="viz-spin"></span>Drilling into <b>${esc(label)}</b>…</div>`;
        }

        async function drillTo(picks) {
            if (busy) return;
            const L = levels[cur];
            const label = picks.map((p) => p.label).join(' · ');
            const spec0 = handle ? handle.getSpec() : L.spec;
            const local = localDrill(L.rows, picks, spec0);
            if (local) {
                push({ rows: L.rows, spec: local.spec, label, caption: local.caption, meta: L.meta,
                       fixed: L.fixed.concat(picks) });
                return;
            }
            if (!opts.fetchDrill || !L.meta) { flash('There is no deeper level in this result.'); return; }
            busy = true;
            loading(true, label);
            try {
                const out = await opts.fetchDrill(L.fixed.concat(picks), L.meta);
                if (out && out.rows && out.rows.length) {
                    push({ rows: out.rows, spec: suggest(out.rows, '', out.chart), label, caption: out.text || '',
                           meta: out.meta || null, fixed: [] });
                } else {
                    flash((out && out.text) || 'Nothing more to show for that.');
                }
            } catch (e) {
                flash('Could not drill down: ' + (e.message || e));
            } finally {
                busy = false;
                loading(false);
            }
        }

        host.style.position = 'relative';
        show(0);
        return {
            getSpec: () => (cur === 0 && handle ? handle.getSpec() : levels[0].spec),
            destroy: () => { if (handle) handle.destroy(); handle = null; el.innerHTML = ''; },
        };
    }

    // ── styles (kept here so every page using the engine looks the same) ─
    const css = `
    .viz{margin-top:.75rem;min-width:0}
    .viz *,.viz *::before,.viz *::after{box-sizing:border-box}
    .viz-bar{display:flex;gap:.5rem;align-items:center;justify-content:space-between;flex-wrap:wrap;margin-bottom:.5rem}
    .viz-types{display:flex;gap:2px;padding:3px;border-radius:10px;background:var(--surface-2,#f5f6f8);border:1px solid var(--border,#e3e6ec);overflow-x:auto;max-width:100%;scrollbar-width:none}
    .viz-types::-webkit-scrollbar{display:none}
    .viz-types button{font-size:11px;font-weight:500;padding:4px 9px;border-radius:7px;color:var(--text-dim,#6b7280);white-space:nowrap;transition:background .15s,color .15s}
    .viz-types button:hover{color:var(--text,#1c2230)}
    .viz-types button.on{background:var(--seg-on,#fff);color:var(--accent,#6d5cf0);box-shadow:0 1px 2px rgba(16,24,40,.08)}
    .viz-actions{display:flex;gap:.35rem}
    .viz-actions button{font-size:11px;font-weight:500;padding:4px 10px;border-radius:8px;border:1px solid var(--border,#e3e6ec);color:var(--text-dim,#6b7280);background:var(--surface,#fff);white-space:nowrap}
    .viz-actions button:hover{color:var(--accent,#6d5cf0);border-color:var(--accent-line,var(--accent-line,#c9c2fb))}
    .viz-pin{color:var(--accent,#6d5cf0)!important;border-color:var(--accent-line,var(--accent-line,#c9c2fb))!important;background:var(--accent-softer,#f6f4ff)!important}
    .viz-pin.done{color:var(--ok-text,#059669)!important;border-color:var(--ok-line,#a7f3d0)!important;background:var(--ok-bg,#ecfdf5)!important}
    .viz-drill{display:flex;align-items:center;gap:.4rem;margin-bottom:.5rem}
    .viz-drill[hidden]{display:none}
    .viz-drill [data-drill]{font-size:12px;padding:5px 12px;border-radius:999px;background:var(--accent-strong,#6d5cf0);color:#fff;box-shadow:0 2px 6px rgba(109,92,240,.3)}
    .viz-drill [data-drill-close]{font-size:11px;color:var(--text-dim,#6b7280);padding:4px 6px}
    .viz-actions button.on{color:#fff;background:var(--accent-strong,#6d5cf0);border-color:var(--accent,#6d5cf0)}
    .viz-filters{display:flex;flex-wrap:wrap;align-items:center;gap:.35rem;margin-bottom:.5rem}
    .viz-filters[hidden]{display:none}
    .viz-filter-label{font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;color:var(--text-dim,#6b7280);margin-right:.15rem}
    .viz-filter{position:relative}
    .viz-filter>button{font-size:12px;padding:3px 10px;border-radius:999px;border:1px solid var(--border,#e3e6ec);background:var(--surface,#fff);color:var(--text,#1c2230);white-space:nowrap}
    .viz-filter>button b{font-weight:600;color:var(--text-dim,#6b7280)}
    .viz-filter>button.on{border-color:var(--accent-line,var(--accent-line,#c9c2fb));background:var(--accent-softer,#f6f4ff)}
    .viz-filter>button.on b{color:var(--accent,#6d5cf0)}
    .viz-table-more{font-size:11.5px;color:var(--text-dim,#6b7280);padding:8px 4px 0}
    .viz-range{width:290px}
    .viz-range-presets{display:flex;flex-wrap:wrap;gap:4px;margin-bottom:8px}
    .viz-range-presets button{font-size:11px;padding:3px 8px;border-radius:999px;border:1px solid var(--border,#e3e6ec);color:var(--text,#1c2230)}
    .viz-range-presets button:hover{border-color:var(--accent-line,#c9c2fb);background:var(--accent-softer,#f6f4ff);color:var(--accent,#6d5cf0)}
    .viz-range-row{display:flex;gap:6px}
    .viz-range-row label{flex:1;display:flex;flex-direction:column;gap:2px;font-size:11px;color:var(--text-dim,#6b7280)}
    .viz-range-row input{font-size:12px;padding:4px 6px;border:1px solid var(--border,#e3e6ec);border-radius:8px;background:var(--surface,#fff);color:var(--text,#1c2230);color-scheme:inherit}
    .viz-range-note{font-size:11px;color:var(--text-dim,#6b7280);margin-top:6px;line-height:1.35}
    .viz-filter-reset{font-size:11px;color:var(--accent,#6d5cf0);padding:2px 6px}
    .viz-drill-pick{margin-left:auto;display:inline-flex;align-items:center;gap:.35rem;font-size:12px;color:var(--text-dim,#6b7280)}
    .viz-drill-pick select{font-size:12px;padding:3px 8px;border:1px solid var(--accent-line,#c9c2fb);border-radius:999px;background:var(--accent-softer,#f6f4ff);color:var(--accent,#6d5cf0);max-width:180px}
    .viz-pop{position:absolute;left:0;top:100%;margin-top:4px;z-index:30;width:240px;max-width:80vw;background:var(--surface,#fff);border:1px solid var(--border,#e3e6ec);border-radius:12px;box-shadow:0 12px 30px -10px rgba(16,24,40,.25);padding:8px}
    .viz-pop input[type=search]{width:100%;font-size:12px;padding:5px 8px;border:1px solid var(--border,#e3e6ec);border-radius:8px;margin-bottom:6px}
    .viz-pop-acts{display:flex;gap:.25rem;margin-bottom:4px}
    .viz-pop-acts button{font-size:11px;padding:2px 8px;border-radius:6px;color:var(--accent,#6d5cf0);background:var(--accent-softer,#f6f4ff)}
    .viz-pop-list{max-height:240px;overflow:auto}
    .viz-pop-foot{display:flex;align-items:center;justify-content:space-between;gap:.5rem;border-top:1px solid var(--border,#e3e6ec);margin-top:6px;padding-top:6px;font-size:11px;color:var(--text-dim,#6b7280)}
    .viz-pop-foot button{font-size:12px;font-weight:600;padding:4px 14px;border-radius:8px;background:var(--accent-strong,#6d5cf0);color:#fff}
    .viz-grain{display:inline-flex;align-items:center;gap:.3rem;font-size:12px;margin-right:.35rem}
    .viz-grain select{width:auto;font-size:12px;padding:3px 8px;border:1px solid var(--border,#e3e6ec);border-radius:999px;background:var(--surface,#fff);color:var(--text,#1c2230)}
    .viz-empty{font-size:12px;color:var(--text-dim,#6b7280);padding:2.5rem 1rem;text-align:center;border:1px dashed var(--border,#e3e6ec);border-radius:14px}
    .viz-note[data-note]{font-size:11px;color:var(--warn-text,#92400e);background:var(--surface,#fff)beb;border:1px solid var(--warn-line,#fde68a);border-radius:8px;padding:5px 9px;margin-bottom:.5rem}
    .viz-note[hidden]{display:none}
    .viz-pop-list label{display:flex;align-items:center;gap:.45rem;font-size:12px;padding:4px 6px;border-radius:6px;cursor:pointer;color:var(--text,#1c2230)}
    .viz-pop-list label:hover{background:var(--accent-softer,#f6f4ff)}
    .viz-pop-list label[hidden]{display:none}
    .viz-pop-list input{accent-color:var(--accent,#6d5cf0)}
    .viz-panels-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:.6rem}
    .viz-crumbs{margin-top:.6rem;padding:.5rem .65rem;border:1px solid var(--accent-line,#e4e0fd);background:var(--accent-softer,#f8f7ff);border-radius:12px}
    .viz-crumbs[hidden]{display:none}
    .viz-crumb-row{display:flex;align-items:center;gap:.6rem;flex-wrap:wrap}
    .viz-back{font-size:12px;font-weight:600;padding:3px 10px;border-radius:8px;background:var(--surface,#fff);border:1px solid var(--accent-line,#c9c2fb);color:var(--accent,#6d5cf0)}
    .viz-back:disabled{opacity:.4}
    .viz-trail{display:flex;align-items:center;flex-wrap:wrap;gap:.3rem;font-size:12px;color:var(--text,#1c2230);min-width:0}
    .viz-trail button{color:var(--accent,#6d5cf0);text-decoration:underline;text-underline-offset:2px}
    .viz-trail .sep{color:var(--text-faint,#b6bac6)}
    .viz-caption{font-size:12px;color:var(--text-dim,#6b7280);margin-top:.35rem;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;white-space:pre-line}
    .viz-flash{font-size:12px;color:var(--warn-text,#92400e);margin-top:.35rem}
    .viz-flash[hidden]{display:none}
    .viz-loading{position:absolute;inset:0;z-index:20;display:flex;align-items:center;justify-content:center;background:var(--veil,rgba(255,255,255,.72));backdrop-filter:blur(1px);border-radius:14px;font-size:13px;color:var(--text,#1c2230)}
    .viz-spin{display:inline-block;width:14px;height:14px;margin-right:.5rem;vertical-align:-2px;border-radius:999px;border:2px solid var(--accent-line,#e4e0fd);border-top-color:var(--accent,#6d5cf0);animation:vizspin .8s linear infinite}
    @keyframes vizspin{to{transform:rotate(360deg)}}
    .viz-menu{display:flex;flex-wrap:wrap;gap:.75rem 1.25rem;padding:.75rem;margin-bottom:.5rem;border:1px solid var(--border,#e3e6ec);border-radius:12px;background:var(--surface-2,#f5f6f8)}
    .viz-menu[hidden]{display:none}
    .viz-field{display:flex;flex-direction:column;gap:.3rem;min-width:0}
    .viz-field>label{font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;color:var(--text-dim,#6b7280)}
    .viz-field select{font-size:12px;padding:4px 8px;border:1px solid var(--border,#e3e6ec);border-radius:8px;background:var(--surface,#fff)}
    .viz-toggles{flex-direction:row;flex-wrap:wrap;gap:.4rem;align-self:flex-end}
    .viz-chips{display:flex;flex-wrap:wrap;gap:.35rem}
    .viz-chip{display:inline-flex;align-items:center;gap:.35rem;font-size:12px;padding:3px 9px;border:1px solid var(--border,#e3e6ec);border-radius:999px;background:var(--surface,#fff);cursor:pointer;text-transform:none;letter-spacing:0;font-weight:400;color:var(--text,#1c2230)}
    .viz-chip input{accent-color:var(--accent,#6d5cf0)}
    .viz-canvas{width:100%;border:1px solid var(--border,#e3e6ec);border-radius:14px;background:var(--surface,#fff);padding:10px 6px 6px}
    .viz-mini{margin-bottom:.6rem}
    .viz-mini-title{font-size:11px;font-weight:600;color:var(--text-dim,#6b7280);margin:0 0 .25rem .25rem;text-transform:capitalize}
    .viz-note{font-size:11px;color:var(--text-dim,#6b7280);margin-bottom:.5rem}
    .viz-cards{display:grid;gap:.75rem}
    .viz-card{background:var(--surface,#fff);border:1px solid var(--border,#e3e6ec);border-radius:14px;padding:1rem;display:flex;flex-direction:column;gap:.45rem;box-shadow:0 1px 2px rgba(16,24,40,.04)}
    .viz-card-label{font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;color:var(--text-dim,#6b7280)}
    .viz-card-value{font-size:1.6rem;font-weight:700;line-height:1.1;color:var(--text,#1c2230);font-variant-numeric:tabular-nums}
    .viz-card-sub{font-size:11px;color:var(--text-dim,#6b7280);margin-top:.2rem}
    .viz-card-row{display:flex;align-items:flex-end;justify-content:space-between;gap:.5rem}
    .viz-card-delta{text-align:right;font-size:13px;font-weight:600}
    .viz-card-delta span{font-size:11px;font-weight:500}
    .viz-card-line{display:flex;justify-content:space-between;align-items:baseline;gap:.75rem;font-size:11px;color:var(--text-dim,#6b7280)}
    .viz-card-line b{font-size:1.05rem;color:var(--text,#1c2230);font-variant-numeric:tabular-nums}
    .viz-progress{height:6px;border-radius:999px;background:var(--surface-2,#f5f6f8);overflow:hidden}
    .viz-progress div{height:100%;border-radius:999px;transition:width .6s ease}
    .viz-table-wrap{max-width:100%;max-height:440px;overflow:auto;border:1px solid var(--border,#e3e6ec);border-radius:12px}
    .viz-table{min-width:100%;font-size:12px;border-collapse:separate;border-spacing:0}
    .viz-table th{position:sticky;top:0;background:var(--accent-soft,#f1efff);color:var(--text,#1c2230);font-size:10.5px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;text-align:left;padding:.6rem .8rem;border-bottom:1px solid var(--border,#e3e6ec);white-space:nowrap;cursor:pointer;user-select:none}
    .viz-table td{padding:.5rem .8rem;border-bottom:1px solid var(--border-soft,#f0f1f5);max-width:220px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--text,#1c2230)}
    .viz-table .num{text-align:right;font-variant-numeric:tabular-nums}
    .viz-table tbody tr:nth-child(even){background:var(--stripe,#fafaff)}
    .viz-table tbody tr:hover{background:var(--hover,#f1efff)}
    .viz-enter{animation:aia-fade .28s ease both}
    .viz-types button,.viz-actions button,.viz-filter>button,.viz-back,.viz-pop-acts button,.viz-pop-foot button,.viz-drill button{transition:background-color .18s ease,color .18s ease,border-color .18s ease,box-shadow .18s ease,transform .12s ease}
    .viz-actions button:active,.viz-filter>button:active,.viz-back:active,.viz-drill button:active,.viz-pop-foot button:active{transform:scale(.96)}
    .viz-actions button:hover,.viz-filter>button:hover{box-shadow:var(--shadow-sm)}
    .viz-card{transition:transform .18s ease,box-shadow .18s ease}
    .viz-card:hover{transform:translateY(-2px);box-shadow:var(--shadow-md)}
    .viz-progress div{transition:width .8s cubic-bezier(.2,.8,.2,1)}
    .viz-table tbody tr{transition:background-color .12s ease}
    @keyframes aia-fade{from{opacity:0}to{opacity:1}}
    @keyframes aia-pop{from{opacity:0;transform:translateY(6px) scale(.96)}to{opacity:1;transform:none}}
    @keyframes aia-fwd{from{opacity:0;transform:translateX(28px)}to{opacity:1;transform:none}}
    @keyframes aia-back{from{opacity:0;transform:translateX(-28px)}to{opacity:1;transform:none}}
    .viz .anim-pop,.viz-root .anim-pop{animation:aia-pop .22s cubic-bezier(.2,.8,.2,1) both}
    .viz-root .anim-fwd{animation:aia-fwd .32s cubic-bezier(.2,.8,.2,1) both}
    .viz-root .anim-back{animation:aia-back .32s cubic-bezier(.2,.8,.2,1) both}
    .viz-pop{transform-origin:top left}
    @media (prefers-reduced-motion: reduce){.viz *,.viz-root *{animation:none!important;transition:none!important}}`;
    const style = document.createElement('style');
    style.textContent = css;
    document.head.appendChild(style);

    window.Viz = { suggest, mount, analyze, fmt, kindOf, esc };
})();
{% endraw %}
