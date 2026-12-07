"""Pages fit every screen: nothing pushes a phone page sideways, and text never gets squeezed.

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


def test_staff_form_fields_never_push_the_page_wider():
    built = (ROOT / "static" / "banda" / "staff.css").read_text(encoding="utf-8")
    assert ".staff :is(input,select,textarea){max-width:100%}" in built  # long dropdown options (the queue's groups)


def test_text_beside_a_button_keeps_a_readable_width_on_small_phones():
    # Without a base width the text shrank to ~74px (one word per line) beside its button on 320px phones;
    # now the button moves below it instead.
    base = (ROOT / "templates" / "banda" / "app" / "base.html").read_text(encoding="utf-8")
    assert '<p class="min-w-0" style="flex:1 1 15rem"><span class="font-semibold">We\'ve updated our Terms' in base
    task = (ROOT / "templates" / "banda" / "app" / "task_detail.html").read_text(encoding="utf-8")
    assert '<div class="min-w-0" style="flex:1 1 15rem">' in task


def test_pages_leave_room_for_the_floating_help_button_on_phones():
    css = (ROOT / "static" / "banda" / "counsel.css").read_text(encoding="utf-8")
    assert "@media (max-width:1023.98px){body:has(.bc-help) main{padding-bottom:88px}}" in css
