"""
Sections 13-15 of the spec: Automatic Dashboard Generation, AI Data Analysis
& Insights (statistics, pattern/outlier/data-quality detection), and
recommendations. Pure-python/statistics only (no heavy ML deps needed for
this) so it runs instantly on whatever the last query returned.
"""
from __future__ import annotations

import math
from collections import Counter
from datetime import date, datetime

MAX_CATEGORIES = 8


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_date(v) -> bool:
    return isinstance(v, (date, datetime))


def classify_columns(columns: list[str], rows: list[dict]) -> dict:
    """Buckets each column as numeric / date / categorical based on the
    actual values returned (Section 4.3: understanding data types)."""
    kinds = {}
    for col in columns:
        values = [r[col] for r in rows if r.get(col) is not None]
        if not values:
            kinds[col] = "empty"
        elif all(_is_number(v) for v in values):
            kinds[col] = "numeric"
        elif all(_is_date(v) for v in values):
            kinds[col] = "date"
        else:
            kinds[col] = "categorical"
    return kinds


def compute_stats(columns: list[str], rows: list[dict]) -> dict:
    kinds = classify_columns(columns, rows)
    stats = {"row_count": len(rows), "columns": {}}

    for col in columns:
        kind = kinds[col]
        values = [r[col] for r in rows]
        non_null = [v for v in values if v is not None]
        missing = len(values) - len(non_null)
        entry = {"type": kind, "missing_count": missing}

        if kind == "numeric" and non_null:
            n = len(non_null)
            mean = sum(non_null) / n
            variance = sum((v - mean) ** 2 for v in non_null) / n if n > 1 else 0
            stdev = math.sqrt(variance)
            entry.update({
                "min": min(non_null),
                "max": max(non_null),
                "avg": round(mean, 2),
                "sum": round(sum(non_null), 2),
            })
            # Simple outlier flag: values more than 3 standard deviations from the mean.
            if stdev > 0:
                outliers = [v for v in non_null if abs(v - mean) > 3 * stdev]
                if outliers:
                    entry["outliers"] = outliers[:10]

        elif kind == "categorical" and non_null:
            counts = Counter(str(v) for v in non_null)
            entry["top_values"] = counts.most_common(MAX_CATEGORIES)
            entry["distinct_count"] = len(counts)

        stats["columns"][col] = entry

    # Duplicate row detection (data-quality check).
    seen = Counter(tuple(sorted(r.items())) for r in rows)
    duplicates = sum(c - 1 for c in seen.values() if c > 1)
    stats["duplicate_rows"] = duplicates

    return stats


def suggest_charts(columns: list[str], rows: list[dict]) -> list[dict]:
    """Returns Chart.js-ready configs. Picks chart types the same way a
    human analyst would: counts/categories -> bar or pie, a date column
    paired with a number -> line, a single numeric column -> histogram-ish
    bar of value ranges."""
    if not rows:
        return []
    kinds = classify_columns(columns, rows)
    numeric_cols = [c for c, k in kinds.items() if k == "numeric"]
    date_cols = [c for c, k in kinds.items() if k == "date"]
    cat_cols = [c for c, k in kinds.items() if k == "categorical"]

    charts = []

    # Category breakdown -> bar chart (and a pie if categories are few).
    for cat in cat_cols[:3]:
        counts = Counter(str(r[cat]) for r in rows if r.get(cat) is not None)
        top = counts.most_common(10)
        if not top:
            continue
        charts.append({
            "type": "bar",
            "title": f"Count by {cat}",
            "labels": [t[0] for t in top],
            "datasets": [{"label": "Count", "data": [t[1] for t in top]}],
        })
        if len(counts) <= MAX_CATEGORIES:
            charts.append({
                "type": "pie",
                "title": f"Share by {cat}",
                "labels": [t[0] for t in top],
                "datasets": [{"label": cat, "data": [t[1] for t in top]}],
            })

    # Category + numeric -> grouped bar (e.g. avg salary by department).
    if cat_cols and numeric_cols:
        cat, num = cat_cols[0], numeric_cols[0]
        totals: dict[str, list[float]] = {}
        for r in rows:
            key, val = r.get(cat), r.get(num)
            if key is None or val is None:
                continue
            totals.setdefault(str(key), []).append(val)
        if totals:
            labels = list(totals.keys())[:12]
            charts.append({
                "type": "bar",
                "title": f"Average {num} by {cat}",
                "labels": labels,
                "datasets": [{
                    "label": f"Avg {num}",
                    "data": [round(sum(totals[k]) / len(totals[k]), 2) for k in labels],
                }],
            })

    # Date + numeric -> line chart (trend).
    if date_cols and numeric_cols:
        d, num = date_cols[0], numeric_cols[0]
        pairs = sorted(
            ((r[d], r[num]) for r in rows if r.get(d) is not None and r.get(num) is not None),
            key=lambda p: p[0],
        )
        if pairs:
            charts.append({
                "type": "line",
                "title": f"{num} over {d}",
                "labels": [str(p[0]) for p in pairs],
                "datasets": [{"label": num, "data": [p[1] for p in pairs]}],
            })

    # Numeric column value distribution -> histogram-ish bar (always useful, even
    # alongside category breakdowns, so it's not gated on "no categories at all").
    for num in numeric_cols[:2]:
        vals = sorted(v for v in (r.get(num) for r in rows) if v is not None)
        if not vals:
            continue
        bucket_count = min(8, max(3, len(vals) // 5 or 1))
        lo, hi = vals[0], vals[-1]
        width = (hi - lo) / bucket_count if hi > lo else 1
        buckets = [0] * bucket_count
        for v in vals:
            idx = min(bucket_count - 1, int((v - lo) / width)) if width else 0
            buckets[idx] += 1
        labels = [f"{round(lo + i * width, 1)}-{round(lo + (i + 1) * width, 1)}" for i in range(bucket_count)]
        charts.append({
            "type": "bar",
            "title": f"Distribution of {num}",
            "labels": labels,
            "datasets": [{"label": num, "data": buckets}],
        })

    return charts[:10]


def kpi_cards(columns: list[str], rows: list[dict]) -> list[dict]:
    kinds = classify_columns(columns, rows)
    cards = [{"label": "Total Rows", "value": len(rows)}]
    for col, kind in kinds.items():
        if kind == "numeric":
            values = [r[col] for r in rows if r.get(col) is not None]
            if values:
                cards.append({"label": f"Avg {col}", "value": round(sum(values) / len(values), 2)})
                cards.append({"label": f"Max {col}", "value": max(values)})
    return cards[:8]
