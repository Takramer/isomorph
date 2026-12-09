"""URL slug generator -- the reference implementation.

slugify(title, max_len): ASCII-fold (NFKD, drop combining marks), lowercase,
collapse every run of other characters to "-", trim dashes, then truncate
to max_len without leaving a trailing dash. Titles longer than MAX_TITLE
characters (code points) are rejected.
"""

import re
import unicodedata

MAX_TITLE = 20
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def slugify(title, max_len):
    if len(title) > MAX_TITLE:
        raise ValueError("title too long")
    if max_len < 1:
        raise ValueError("max_len must be >= 1")
    text = unicodedata.normalize("NFKD", title)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = _NON_ALNUM.sub("-", text.lower()).strip("-")
    if len(text) > max_len:
        text = text[:max_len].rstrip("-")
    return text
