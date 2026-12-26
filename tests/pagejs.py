"""The fixed-dashboard page script as the Node tests run it: the shared words
(templates/viz/words.js, which the page loads before its own script) and then
the page's own script from templates/explore.html."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def explore_script() -> str:
    page = (ROOT / "templates" / "explore.html").read_text(encoding="utf-8")
    words = (ROOT / "templates" / "viz" / "words.js").read_text(encoding="utf-8")
    words = words.replace("{% raw %}", "").replace("{% endraw %}", "")
    code = re.search(r"\{% raw %\}(.*?)\{% endraw %\}", page, re.S).group(1)
    return words + "\nconst AIAWords = window.AIAWords;\n" + code
