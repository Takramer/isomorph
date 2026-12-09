// Linear-interpolated percentile -- a faithful JS port of ref.py.

export function percentile(xs, p) {
  if (xs.length === 0) throw new RangeError("percentile of empty data");
  if (!(p >= 0 && p <= 100)) throw new RangeError("p out of range");
  if (xs.some((x) => Number.isNaN(x))) throw new RangeError("NaN in data");
  const s = [...xs].sort((a, b) => a - b);
  const k = ((s.length - 1) * p) / 100;
  const f = Math.floor(k);
  const c = Math.min(f + 1, s.length - 1);
  return s[f] + (s[c] - s[f]) * (k - f);
}
