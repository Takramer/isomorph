// Checkout arithmetic in integer cents -- a faithful JS port of ref.py.
// All intermediate values stay far below 2^53, so Number arithmetic is exact.

export function divRound(n, d) {
  // n / d rounded to the nearest integer, ties to even. Requires d > 0.
  const r = ((n % d) + d) % d; // floor-mod, like Python's divmod
  let q = (n - r) / d;
  if (2 * r > d || (2 * r === d && Math.abs(q % 2) === 1)) q += 1;
  return q;
}

export function split(total, payers) {
  const extra = ((total % payers) + payers) % payers;
  const base = (total - extra) / payers;
  const shares = [];
  for (let i = 0; i < payers; i++) shares.push(i < extra ? base + 1 : base);
  return shares;
}

export function checkout(lines, taxBps, discountPct, payers) {
  if (!(taxBps >= 0 && taxBps <= 10000)) throw new RangeError("tax rate out of range");
  if (!(discountPct >= 0 && discountPct <= 100)) throw new RangeError("discount out of range");
  if (payers < 1) throw new RangeError("need at least one payer");
  let subtotal = 0;
  for (const [unitCents, qty] of lines) {
    if (qty < 0) throw new RangeError("negative quantity");
    subtotal += unitCents * qty;
  }
  const discount = divRound(subtotal * discountPct, 100);
  const taxable = subtotal - discount;
  const tax = divRound(taxable * taxBps, 10000);
  const total = taxable + tax;
  return { subtotal, discount, tax, total, shares: split(total, payers) };
}
