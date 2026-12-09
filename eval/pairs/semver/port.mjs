// Semantic Versioning 2.0.0 precedence -- a faithful JS port of ref.py.

const IDENT = "(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)";
const VERSION = new RegExp(
  "^(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)" +
    "(?:-(" + IDENT + "(?:\\." + IDENT + ")*))?" +
    "(?:\\+[0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*)?$",
);
const NUMERIC = /^[0-9]+$/;

export function parse(text) {
  const m = VERSION.exec(text);
  if (m === null) throw new RangeError(`invalid version: ${JSON.stringify(text)}`);
  const pre = m[4] !== undefined ? m[4].split(".") : [];
  return [[Number(m[1]), Number(m[2]), Number(m[3])], pre];
}

const cmp = (x, y) => (x > y ? 1 : x < y ? -1 : 0);

function cmpIdent(x, y) {
  const xn = NUMERIC.test(x);
  const yn = NUMERIC.test(y);
  if (xn && yn) return cmp(Number(x), Number(y));
  if (xn !== yn) return xn ? -1 : 1; // numeric identifiers sort before alphanumeric ones
  return cmp(x, y); // ASCII order
}

export function compare(a, b) {
  const [coreA, preA] = parse(a);
  const [coreB, preB] = parse(b);
  for (let i = 0; i < 3; i++) {
    if (coreA[i] !== coreB[i]) return cmp(coreA[i], coreB[i]);
  }
  if (preA.length === 0 || preB.length === 0) {
    // a release has higher precedence than any of its pre-releases
    return cmp(preB.length, preA.length);
  }
  const n = Math.min(preA.length, preB.length);
  for (let i = 0; i < n; i++) {
    const c = cmpIdent(preA[i], preB[i]);
    if (c !== 0) return c;
  }
  return cmp(preA.length, preB.length);
}
