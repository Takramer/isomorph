"""Checkout arithmetic in integer cents -- the reference implementation.

checkout(lines, tax_bps, discount_pct, payers) prices a cart of
(unit_cents, qty) lines (negative unit prices are credits/refunds), applies
a percentage discount and a tax rate in basis points, rounding each step to
the cent with banker's rounding (ties to even), then splits the total evenly
across payers with the leftover cents going to the first payers.
"""


def div_round(n, d):
    """n / d rounded to the nearest integer, ties to even. Requires d > 0."""
    q, r = divmod(n, d)  # floor division: 0 <= r < d
    if 2 * r > d or (2 * r == d and q % 2 == 1):
        q += 1
    return q


def split(total, payers):
    base, extra = divmod(total, payers)
    return [base + 1 if i < extra else base for i in range(payers)]


def checkout(lines, tax_bps, discount_pct, payers):
    if not 0 <= tax_bps <= 10000:
        raise ValueError("tax rate out of range")
    if not 0 <= discount_pct <= 100:
        raise ValueError("discount out of range")
    if payers < 1:
        raise ValueError("need at least one payer")
    subtotal = 0
    for unit_cents, qty in lines:
        if qty < 0:
            raise ValueError("negative quantity")
        subtotal += unit_cents * qty
    discount = div_round(subtotal * discount_pct, 100)
    taxable = subtotal - discount
    tax = div_round(taxable * tax_bps, 10000)
    total = taxable + tax
    return {"subtotal": subtotal, "discount": discount, "tax": tax, "total": total,
            "shares": split(total, payers)}
