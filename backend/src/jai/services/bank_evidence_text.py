"""Plain-text display for bank evidence read models."""

import re
from html import unescape

import nh3

_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def display_text(text: str | None) -> str | None:
    if text is None:
        return None
    if "<" in text:
        # The source parser already produced plain text. Protect literal
        # ampersands from the HTML parser before removing actual markup.
        text = unescape(nh3.clean(
            text.replace("&", "&amp;"), tags=set(), clean_content_tags={"script", "style"},
        ))
    return _CONTROLS.sub("", text).strip() or None
