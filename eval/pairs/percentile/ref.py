"""Linear-interpolated percentile (NumPy's default "linear" method) -- reference.

percentile(xs, p) with 0 <= p <= 100. Empty data, p out of range (or NaN)
and NaN in the data are errors. The input list is never modified.
"""

import math


def percentile(xs, p):
    if not xs:
        raise ValueError("percentile of empty data")
    if not (p >= 0 and p <= 100):
        raise ValueError("p out of range")
    if any(math.isnan(x) for x in xs):
        raise ValueError("NaN in data")
    s = sorted(xs)
    k = (len(s) - 1) * p / 100
    f = math.floor(k)
    c = min(f + 1, len(s) - 1)
    return s[f] + (s[c] - s[f]) * (k - f)
