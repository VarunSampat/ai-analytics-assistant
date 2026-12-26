"""Every fixed dashboard's page script starts without an error (a definition
that uses a name before it is declared blanks the page). Needs Node; skipped
where it is not installed."""
import shutil
import subprocess
from pathlib import Path

import pytest

from app import explore
from app import lenders  # noqa: F401  (registers the Lenders tabs)
from app import weekly_review  # noqa: F401  (registers the Weekly Review tabs)
from app import gtm  # noqa: F401  (registers the GTM Summary tabs)
from pagejs import explore_script

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
STUB = r"""
const src = require('fs').readFileSync(process.argv[2], 'utf8');
const el = () => ({ innerHTML: '', textContent: '', classList: { add() {}, remove() {}, toggle() {} }, addEventListener() {},
                    querySelector: () => null, querySelectorAll: () => [], dataset: {}, style: {} });
global.document = { getElementById: el, body: { dataset: { slug: process.argv[3] }, classList: { toggle() {} } },
                    addEventListener() {}, querySelector: () => null, querySelectorAll: () => [] };
global.window = { addEventListener() {} }; global.location = { hash: '', href: '' };
global.history = { replaceState() {} }; global.AIAAuth = { get: () => null, api: async () => ({}) };
global.AIATheme = { bindButton() {} }; global.setInterval = () => 0;
new Function(src)();
"""


# Every page; a snapshot that only feeds other tabs ("data", e.g. GTM Summary's) has none.
PAGES = sorted(s for s in explore.DASHBOARDS if not any(d.get("data") == s for d in explore.DASHBOARDS.values()))


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("slug", PAGES)
def test_page_script_starts(slug, tmp_path):
    (tmp_path / "page.js").write_text(explore_script(), encoding="utf-8")
    (tmp_path / "stub.js").write_text(STUB, encoding="utf-8")
    r = subprocess.run([NODE, str(tmp_path / "stub.js"), str(tmp_path / "page.js"), slug], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-800:]
