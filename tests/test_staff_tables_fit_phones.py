"""Staff tables scroll inside their own box on phones; the page itself never scrolls sideways.

Hidden (sr-only) labels are absolutely positioned. If the scrolling box isn't their
containing block they escape it, and the phone widens the whole page to reach them
(the Clients page grew from 390px to 570px)."""
from __future__ import annotations

import re
from pathlib import Path

from django.conf import settings

ROOT = Path(settings.BASE_DIR)


def test_the_table_box_contains_hidden_labels():
    built = (ROOT / "static" / "banda" / "staff.css").read_text(encoding="utf-8")
    rule = re.search(r"\.table-wrap\{([^}]*)\}", built)
    assert rule and "position:relative" in rule.group(1) and "overflow-x:auto" in rule.group(1)
    source = (ROOT / "tools" / "banda-css" / "input.css").read_text(encoding="utf-8")
    assert ".table-wrap { position: relative; overflow-x: auto; }" in source  # rebuilt from source
