"""Semantic Versioning 2.0.0 precedence -- the reference implementation.

compare(a, b) -> -1 | 0 | 1.  Raises ValueError on an invalid version.
Build metadata ("+...") is accepted and ignored for precedence (spec item 10).
"""

import re

_IDENT = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_VERSION = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-(" + _IDENT + r"(?:\." + _IDENT + r")*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_NUMERIC = re.compile(r"[0-9]+")


def parse(text):
    m = _VERSION.fullmatch(text)
    if m is None:
        raise ValueError("invalid version: %r" % (text,))
    pre = m.group(4).split(".") if m.group(4) is not None else []
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))), pre


def _cmp(x, y):
    return (x > y) - (x < y)


def _cmp_ident(x, y):
    xn = _NUMERIC.fullmatch(x) is not None
    yn = _NUMERIC.fullmatch(y) is not None
    if xn and yn:
        return _cmp(int(x), int(y))
    if xn != yn:
        return -1 if xn else 1  # numeric identifiers sort before alphanumeric ones
    return _cmp(x, y)  # ASCII order


def compare(a, b):
    core_a, pre_a = parse(a)
    core_b, pre_b = parse(b)
    for x, y in zip(core_a, core_b):
        if x != y:
            return _cmp(x, y)
    if not pre_a or not pre_b:
        # a release has higher precedence than any of its pre-releases
        return _cmp(len(pre_b), len(pre_a))
    for x, y in zip(pre_a, pre_b):
        c = _cmp_ident(x, y)
        if c:
            return c
    return _cmp(len(pre_a), len(pre_b))
