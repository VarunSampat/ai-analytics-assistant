"""Write app/dashboard_columns.json: every fixed dashboard's table columns (id,
label, kind), taken from the page script itself (templates/explore.html).

The chat's dashboard editor (app/dash_editor.py) reads it to know which
columns a dashboard has and what they are called. Columns live in the page's
JavaScript, so this runs the page script in Node with a tiny stand-in
snapshot and asks each definition for its columns. Columns that depend on the
data (one per month or day, Express Discharge's stages) come out as they would
for that stand-in; the page checks every edit again against its real columns.

Run after changing a dashboard's columns (tests/test_dash_edits.py fails until
the file matches the page):

    python scripts/dashboard_columns.py
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "app" / "dashboard_columns.json"

_HOOK = ("globalThis.__DEFS = DEFS; globalThis.__setD = (x) => { D = x; start0 = parse(x.start); "
         "hospCity = (x.hospitals || []).map((h) => h[1]); };\n")
_ANCHOR = "        const DEF = DEFS[SLUG];"

_RUNNER = r"""
const src = require('fs').readFileSync(process.argv[2], 'utf8');
const el = () => ({ innerHTML: '', textContent: '', classList: { add() {}, remove() {}, toggle() {} }, addEventListener() {},
                    querySelector: () => null, querySelectorAll: () => [], dataset: {}, style: {} });
global.document = { getElementById: el, body: { dataset: { slug: 'city-performance' }, classList: { toggle() {} } },
                    addEventListener() {}, querySelector: () => null, querySelectorAll: () => [] };
global.window = { addEventListener() {} }; global.location = { hash: '', href: '' };
global.history = { replaceState() {} }; global.AIAAuth = { get: () => null, api: async () => ({}) };
global.AIATheme = { bindButton() {} }; global.setInterval = () => 0;
new Function(src)();
__setD({ start: '2025-04-01', today: '2026-01-15', cities: ['CITY'], hospitals: [['HOSPITAL', 0]], bds: ['BD'],
  lenders: ['FNDA', 'FNDD', 'FNDC', 'FNDB'], months: ['2026-01'], regions: ['North'], statuses: ['GREEN', 'AMBER', 'RED', 'OTHERS'],
  leads: [], departments: [], cats: [], types: [], cgroups: ['CITY'], city_cgroup: [0], city_region: [0], bdcs: [[0, 0]],
  views: [], stages: [], ratios: {},
  qec: { d: [], h: [], b: [], k: [] }, do: { d: [], s: [], h: [], b: [], l: [], a: [], k: [] },
  targets: { m: [], h: [], b: [], q: [], c: [], g: [] }, calendar: {} });
const plain = (s) => String(s ?? '').replace(/<[^>]+>/g, '').replace(/\s+/g, ' ').trim();
const out = {};
for (const slug of Object.keys(__DEFS).sort()) {
  let cols = [];
  try { cols = __DEFS[slug].columns() || []; } catch (e) { cols = []; }
  out[slug] = cols.map((c) => {
    const o = { id: c.id, label: plain(c.label || c.csv), kind: c.kind || 'n' };
    if (c.csv && plain(c.csv) !== o.label) o.csv = plain(c.csv);
    if (c.csvOnly) o.csv_only = true;
    return o;
  });
}
process.stdout.write(JSON.stringify(out));
"""


def page_script() -> str:
    """The dashboards' page script as the Node tests run it (tests/pagejs.py)."""
    page = (ROOT / "templates" / "explore.html").read_text(encoding="utf-8")
    words = (ROOT / "templates" / "viz" / "words.js").read_text(encoding="utf-8")
    words = words.replace("{% raw %}", "").replace("{% endraw %}", "")
    code = re.search(r"\{% raw %\}(.*?)\{% endraw %\}", page, re.S).group(1)
    if _ANCHOR not in code:
        raise RuntimeError("templates/explore.html changed: cannot find where DEF is picked")
    code = code.replace(_ANCHOR, _HOOK + _ANCHOR, 1)
    return words + "\nconst AIAWords = window.AIAWords;\n" + code


def columns_by_dashboard() -> dict:
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("Node is needed to read the dashboards' columns")
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "page.js").write_text(page_script(), encoding="utf-8")
        (Path(tmp) / "run.js").write_text(_RUNNER, encoding="utf-8")
        r = subprocess.run([node, str(Path(tmp) / "run.js"), str(Path(tmp) / "page.js")],
                           capture_output=True, text=True, timeout=120, encoding="utf-8")
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-800:])
    return json.loads(r.stdout)


def render(cols: dict) -> str:
    return json.dumps(cols, indent=1, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    OUT.write_text(render(columns_by_dashboard()), encoding="utf-8", newline="\n")
    print(f"wrote {OUT.relative_to(ROOT)}")
    sys.exit(0)
