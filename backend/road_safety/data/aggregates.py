"""Shape validated analytical aggregates without merging unknown and zero counts."""

from collections import Counter
from datetime import date, timedelta

from road_safety.contracts import Metric, QuerySpec, Scalar

type Row = dict[str, Scalar]
PARTIAL_YEARS_PREFIX = "Anos civis com cobertura parcial no recorte: "

WEEKDAYS = (
    "Segunda-feira",
    "Terça-feira",
    "Quarta-feira",
    "Quinta-feira",
    "Sexta-feira",
    "Sábado",
    "Domingo",
)

UNCLASSIFIED_TYPES = frozenset(
    {
        "não classificado",
        "não def",
        "não def.",
        "não definido",
        "não informado",
        "sem classificação",
    }
)


def number(value: Scalar) -> float | int | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def group_labels(spec: QuerySpec, rows: list[Row]) -> dict[str, str]:
    """Keep selected groups visible even when none of their records match."""
    groups = {str(row["key"]): str(row["label"]) for row in rows}
    selected = set(spec.filters.ufs if spec.group_by == "uf" else spec.filters.roads)
    if spec.cohort and spec.cohort.dimension == spec.group_by:
        cohort = set(spec.cohort.keys)
        selected = selected & cohort if selected else cohort
    for key in sorted(selected):
        groups.setdefault(key, key)
    return dict(sorted(groups.items()))


def ranked_union(rows: list[Row], metrics: list[Metric], spec: QuerySpec) -> list[Row]:
    """Include every group that ranks among the first N for at least one metric."""
    union: set[Scalar] = set()
    direction = 1 if spec.sort == "ascending" else -1
    for metric in metrics:
        known = [(value, row["key"]) for row in rows if (value := number(row[metric])) is not None]
        ranked = sorted(known, key=lambda item: (direction * item[0], str(item[1])))
        if not ranked:
            continue
        cutoff = ranked[min(spec.limit, len(ranked)) - 1][0]
        union.update(key for value, key in ranked if direction * value <= direction * cutoff)
    return [row for row in rows if row["key"] in union]


def month_keys(start_date: date, end_date: date) -> list[str]:
    start = start_date.year * 12 + start_date.month - 1
    last = end_date - timedelta(days=1)
    stop = last.year * 12 + last.month
    return [f"{index // 12:04}-{index % 12 + 1:02}" for index in range(start, stop)]


def _cell(key: str, label: str, series_key: str, series_label: str, value: Scalar) -> Row:
    return {
        "key": key,
        "label": label,
        "series_key": series_key,
        "series_label": series_label,
        "value": value,
    }


def heatmap(rows: list[Row]) -> list[Row]:
    values = {(row["key"], row["series_key"]): row["value"] for row in rows}
    return [
        _cell(str(day), label, f"{hour:02}", f"{hour:02}:00", values.get((str(day), f"{hour:02}")))
        for day, label in enumerate(WEEKDAYS, 1)
        for hour in range(24)
    ]


def stacked_counts(rows: list[Row], limit: int) -> list[Row]:
    """Rank known types across all groups, then collect the rest under Outros."""
    observed = [
        {**row, "series_key": None} if row["series_key"] in UNCLASSIFIED_TYPES else row
        for row in rows
    ]
    frequencies: Counter[str] = Counter()
    for row in observed:
        category = row["series_key"]
        if isinstance(category, str):
            frequencies[category] += int(number(row["value"]) or 0)
    leaders = sorted(frequencies, key=lambda key: (-frequencies[key], key))[:limit]
    category_labels = [
        (f"type:{key}", "Outros (na fonte)" if key == "outros" else key) for key in leaders
    ]
    if len(frequencies) > len(leaders):
        category_labels.append(("__other__", "Outros"))
    if any(row["series_key"] is None for row in observed):
        category_labels.append(("__unclassified__", "Não classificado"))

    group_names = {str(row["key"]): str(row["label"]) for row in rows}
    bucket_counts: Counter[tuple[str, str]] = Counter()
    for row in observed:
        category = row["series_key"]
        if category is None:
            key = "__unclassified__"
        elif category in leaders:
            key = f"type:{category}"
        else:
            key = "__other__"
        bucket_counts[str(row["key"]), key] += int(number(row["value"]) or 0)
    # Every group here has observed accidents. A missing category is a known zero in those records.
    return [
        _cell(group, group_label, category, category_label, bucket_counts[group, category])
        for group, group_label in sorted(group_names.items())
        for category, category_label in category_labels
    ]


def monthly_series(rows: list[Row], spec: QuerySpec, start_date: date, end_date: date) -> list[Row]:
    groups = group_labels(spec, rows)
    values = {(row["key"], row["series_key"]): row["value"] for row in rows}
    return [
        _cell(group, label, month, month, values.get((group, month)))
        for month in month_keys(start_date, end_date)
        for group, label in groups.items()
    ]
