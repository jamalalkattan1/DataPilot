"""Decimal-based financial primitives. Pure functions over already-fetched rows; nothing here guesses a rate, a sign
convention or a currency. Anything that cannot be determined raises FinancialError so the caller can ask the user."""
from __future__ import annotations

from collections import defaultdict
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, InvalidOperation

MINOR_UNITS = {"JPY": 0, "KRW": 0, "BHD": 3, "JOD": 3, "KWD": 3, "OMR": 3, "TND": 3}
DEFAULT_MINOR = 2


class FinancialError(ValueError):
    pass


def D(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        raise FinancialError("binary floats are refused for money; pass Decimal, int or str")
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as exc:
        raise FinancialError(f"not a decimal amount: {value!r}") from exc


def minor_units(currency: str) -> int:
    return MINOR_UNITS.get(currency.upper(), DEFAULT_MINOR)


def quantize(amount, currency: str, mode: str = "bankers") -> Decimal:
    q = Decimal(1).scaleb(-minor_units(currency))
    return D(amount).quantize(q, rounding=ROUND_HALF_EVEN if mode == "bankers" else ROUND_HALF_UP)


def sum_by_currency(rows, amount_key="amount", currency_key="currency") -> dict:
    """Totals per currency; currencies are never combined."""
    totals: dict = defaultdict(lambda: Decimal(0))
    for r in rows:
        cur = r.get(currency_key)
        if not cur:
            raise FinancialError("row without a currency cannot be totalled")
        totals[str(cur).upper()] += D(r[amount_key])
    return dict(totals)


def convert(amount, src: str, dst: str, rates: dict, mode: str = "bankers") -> Decimal:
    """rates maps (src, dst) -> Decimal rate supplied by the caller (with its own as-of date). No inverse or triangulation is
    invented: a missing pair raises."""
    if src.upper() == dst.upper():
        return quantize(amount, dst, mode)
    key = (src.upper(), dst.upper())
    if key not in rates:
        raise FinancialError(f"no explicit FX rate for {key[0]}->{key[1]}")
    return quantize(D(amount) * D(rates[key]), dst, mode)


def signed_amount(row, amount_key="amount", dc_key="dc", debit_values=("D",), credit_values=("C",), debit_positive=True) -> Decimal:
    flag = row.get(dc_key)
    amt = D(row[amount_key])
    if flag in debit_values:
        return amt if debit_positive else -amt
    if flag in credit_values:
        return -amt if debit_positive else amt
    raise FinancialError(f"debit/credit flag {flag!r} is not one of the declared values")


def split_by_status(rows, status_key="status", settled=("SETTLED", "POSTED", "COMPLETED"), pending=("PENDING", "AUTHORISED", "AUTHORIZED"),
                    reversed_=("REVERSED", "CANCELLED", "VOID")):
    out = {"settled": [], "pending": [], "reversed": [], "unknown": []}
    for r in rows:
        s = str(r.get(status_key, "")).upper()
        out["settled" if s in settled else "pending" if s in pending else "reversed" if s in reversed_ else "unknown"].append(r)
    return out


def net_reversals(rows, id_key="id", reverses_key="reverses_id", amount_key="amount"):
    """Pairs each reversal with its original; returns (net_total, unmatched_reversal_ids). A reversal must carry the original's
    amount with the opposite effect, otherwise it is reported as unmatched and excluded from the total (never silently subtracted)."""
    by_id = {r[id_key]: r for r in rows}
    total, unmatched, cancelled = Decimal(0), [], set()
    for r in rows:
        tgt = r.get(reverses_key)
        if tgt is None:
            continue
        orig = by_id.get(tgt)
        if orig is None or D(orig[amount_key]) != D(r[amount_key]):
            unmatched.append(r[id_key])
        else:
            cancelled.update({tgt, r[id_key]})
    for r in rows:
        if r[id_key] not in cancelled and r.get(reverses_key) is None:
            total += D(r[amount_key])
    return total, unmatched


def find_duplicates(rows, keys=("account", "amount", "value_date", "reference")):
    seen: dict = defaultdict(list)
    for i, r in enumerate(rows):
        seen[tuple(str(r.get(k)) for k in keys)].append(i)
    return {k: v for k, v in seen.items() if len(v) > 1}


def reconcile(detail_rows, control_total, currency, amount_key="amount", tolerance=Decimal(0)) -> dict:
    total = quantize(sum((D(r[amount_key]) for r in detail_rows), Decimal(0)), currency)
    diff = total - quantize(control_total, currency)
    return {"detail_total": total, "control_total": quantize(control_total, currency), "difference": diff, "reconciled": abs(diff) <= tolerance}
