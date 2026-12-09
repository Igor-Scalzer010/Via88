"""Compute comparisons and patterns across the validated rows of a result."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from road_safety.contracts import Dataset, Metric
from road_safety.data.aggregates import Row, month_keys, number
from road_safety.data.geography import STATES

METRIC_LABELS: dict[Metric, str] = {
    "accidents": "acidentes",
    "accidents_with_severe": "acidentes com feridos graves",
    "severe_injuries": "pessoas gravemente feridas",
    "deaths": "pessoas mortas",
    "injuries": "pessoas feridas",
    "known_victims": "vítimas com contagem conhecida",
}
STATE_NAMES = {code: name for code, name in STATES.values()}
MONTH_NAMES = (
    "janeiro",
    "fevereiro",
    "março",
    "abril",
    "maio",
    "junho",
    "julho",
    "agosto",
    "setembro",
    "outubro",
    "novembro",
    "dezembro",
)
type Value = int | float
type LabeledValue = tuple[str, Value]


@dataclass(frozen=True)
class Finding:
    text: str
    share: bool = False
    context: bool = False


def format_number(value: Value) -> str:
    if isinstance(value, int):
        return f"{value:,}".replace(",", ".")
    return f"{value:,.2f}".translate(str.maketrans(",.", ".,"))


def group_label(dataset: Dataset, row: Row) -> str:
    label = str(row.get("label") or "O recorte")
    if dataset.query.operation == "overview":
        return "O recorte"
    if dataset.query.group_by == "uf":
        return STATE_NAMES.get(str(row.get("key")), label)
    return label


def _list_values(values: list[LabeledValue]) -> str:
    return ", ".join(f"{label} ({format_number(value)})" for label, value in values)


def _month_label(key: str) -> str:
    year, month = key.split("-")
    return f"{MONTH_NAMES[int(month) - 1]} de {year}"


def dashboard_monthly_comparison(datasets: list[Dataset]) -> Finding | None:
    """Compare peaks across measures only when the displayed scope and groups agree."""
    monthly = [dataset for dataset in datasets if dataset.query.cross_by == "month"]
    for total in monthly:
        if total.query.metric != "accidents":
            continue
        for severe in monthly:
            if (
                severe.query.metric != "accidents_with_severe"
                or total.snapshot_id != severe.snapshot_id
                or total.query.filters != severe.query.filters
                or total.query.cohort != severe.query.cohort
                or total.query.group_by != severe.query.group_by
                or total.evidence.start_date != severe.evidence.start_date
                or total.evidence.end_date != severe.evidence.end_date
            ):
                continue
            if comparison := _monthly_peaks(total, severe):
                return comparison
    return None


def _monthly_totals(dataset: Dataset) -> tuple[set[str], dict[str, Value]]:
    groups = {str(row["key"]) for row in dataset.rows}
    values: dict[str, list[Value]] = defaultdict(list)
    for row in dataset.rows:
        if (value := number(row.get("value"))) is not None:
            values[str(row["series_key"])].append(value)
    return groups, {
        month: sum(counts) for month, counts in values.items() if len(counts) == len(groups)
    }


def _monthly_peaks(total: Dataset, severe: Dataset) -> Finding | None:
    total_groups, total_months = _monthly_totals(total)
    severe_groups, severe_months = _monthly_totals(severe)
    common = sorted(total_months.keys() & severe_months.keys())
    if total_groups != severe_groups or len(common) < 2:
        return None
    total_peak = max(total_months[month] for month in common)
    severe_peak = max(severe_months[month] for month in common)
    total_top = [month for month in common if total_months[month] == total_peak]
    severe_top = [month for month in common if severe_months[month] == severe_peak]
    if len(total_top) != 1 or len(severe_top) != 1:
        return None
    total_month, severe_month = _month_label(total_top[0]), _month_label(severe_top[0])
    scope = "Na soma dos grupos exibidos, nos meses com dados para as duas medidas"
    if total_month == severe_month:
        return Finding(
            f"{scope}, os dois picos coincidiram em {total_month}, com "
            f"{format_number(total_peak)} acidentes e {format_number(severe_peak)} "
            "acidentes com feridos graves",
            context=True,
        )
    return Finding(
        f"{scope}, o pico geral foi em {total_month}, com {format_number(total_peak)} "
        f"acidentes. Já o pico de acidentes com feridos graves foi em {severe_month}, "
        f"com {format_number(severe_peak)} ocorrências",
        context=True,
    )


def _share(label: str, value: Value, total: Value | None, metric: str) -> Finding | None:
    if total is None or total <= 0 or not 0 <= value <= total:
        return None
    return Finding(
        f"{label} responde por {format_number(value)} de {format_number(total)} "
        f"{metric} ({format_number(100 * value / total)}%)",
        share=True,
        context=True,
    )


def _monthly_findings(dataset: Dataset) -> list[Finding]:
    """Compare only numeric cells, using the same observed months for accumulated totals."""
    crossed = dataset.query.operation == "cross_tab"
    start_date = date.fromisoformat(dataset.evidence.start_date)
    end_date = date.fromisoformat(dataset.evidence.end_date)
    period = month_keys(start_date, end_date)
    series: dict[str, dict[str, Value]] = defaultdict(dict)
    names: dict[str, str] = {}
    for row in dataset.rows:
        group = str(row["key"]) if crossed else "total"
        names[group] = group_label(dataset, row) if crossed else "Recorte"
        month = str(row["series_key"] if crossed else row["key"])
        if (value := number(row["value"])) is not None:
            series[group][month] = value
    metric = METRIC_LABELS[dataset.query.metric]
    points = [
        (month, group, value) for group, cells in series.items() for month, value in cells.items()
    ]
    if not points:
        return []
    peak_month, _, peak = max(points, key=lambda item: item[2])
    peaks = [(names[group], value) for month, group, value in points if month == peak_month]
    shared_peak = (
        crossed
        and 1 < len(names) <= 5
        and all(
            peak_month in series[group]
            and sum(value >= series[group][peak_month] for value in series[group].values()) == 1
            for group in names
        )
    )
    findings: list[Finding] = []
    if shared_peak:
        peaks.sort(key=lambda item: item[1], reverse=True)
        findings.append(
            Finding(
                f"{_month_label(peak_month).capitalize()} foi o pico observado de {metric} "
                f"em cada grupo comparado: {_list_values(peaks)}",
                context=True,
            )
        )
    else:
        highest = [
            (f"{names[group]} em {_month_label(month)}" if crossed else _month_label(month), value)
            for month, group, value in points
            if value == peak
        ]
        scope = "nas séries retornadas" if dataset.row_count > len(dataset.rows) else "no recorte"
        label = "Maiores valores observados" if len(highest) > 1 else "Maior valor observado"
        findings.append(Finding(f"{label} de {metric} {scope}: {_list_values(highest[:3])}"))

    common = [month for month in period if all(month in series[group] for group in names)]
    if len(names) > 1 and len(common) > 1:
        totals = sorted(
            ((names[group], sum(series[group][month] for month in common)) for group in names),
            key=lambda item: item[1],
            reverse=True,
        )
        scope = (
            "do recorte"
            if common == period
            else (f"dos {len(common)} meses com observações em todos os grupos")
        )
        summary = (
            f"No acumulado {scope}, os maiores valores de {metric} "
            f"foram registrados por {_list_values(totals[:5])}"
        )
        leader, count = totals[0]
        total = sum(value for _, value in totals)
        share = dataset.query.group_by == "uf" and 0 < count <= total and count > totals[1][1]
        if share:
            summary += (
                f". {leader} representa {format_number(100 * count / total)}% "
                f"dos {format_number(total)} {metric} nas UFs exibidas"
            )
        findings.append(Finding(summary, share=share, context=True))
        return findings

    # Adjacent returned rows can straddle a missing month. Compare calendar neighbors only.
    full_months = period[int(start_date.day != 1) : len(period) - int(end_date.day != 1)]
    changes = [
        (group, start, end, cells[start], cells[end])
        for group, cells in series.items()
        for start, end in zip(full_months, full_months[1:], strict=False)
        if start in cells and end in cells and cells[start] != cells[end]
    ]
    if changes:
        group, start, end, previous, current = max(changes, key=lambda item: abs(item[4] - item[3]))
        series_scope = f" em {names[group]}" if crossed else ""
        findings.append(
            Finding(
                f"A maior mudança entre meses consecutivos observados{series_scope} "
                f"foi de {format_number(previous)} {metric} em {_month_label(start)} para "
                f"{format_number(current)} em {_month_label(end)}",
                context=True,
            )
        )
    return findings


def _comparison_findings(dataset: Dataset, metric: str) -> list[Finding]:
    comparable = [
        (group_label(dataset, row), current, previous, number(row.get("delta_pct")))
        for row in dataset.rows
        if (current := number(row.get("value"))) is not None
        and (previous := number(row.get("previous_value"))) is not None
    ]
    if not comparable:
        return []
    findings: list[Finding] = []
    for current_greater, direction in ((True, "aumento"), (False, "queda")):
        changes = [
            item
            for item in comparable
            if item[1] != item[2] and (item[1] > item[2]) == current_greater
        ]
        if not changes:
            continue
        label, current, previous, relative = max(changes, key=lambda item: abs(item[1] - item[2]))
        percentage = (
            f" ({format_number(relative)}%)" if relative is not None and previous > 0 else ""
        )
        findings.append(
            Finding(
                f"{label} teve o maior {direction} em {metric} "
                "entre os grupos comparáveis retornados: "
                f"de {format_number(previous)} no período de referência para "
                f"{format_number(current)} no período atual{percentage}",
                context=True,
            )
        )
    if not findings:
        findings.append(
            Finding(
                f"As contagens de {metric} ficaram iguais nos dois períodos "
                "entre os grupos comparáveis retornados",
                context=True,
            )
        )
    return findings


def _group_findings(
    values: list[LabeledValue],
    metric: str,
    total: Value | None,
    *,
    lowest: bool = False,
) -> list[Finding]:
    ordered = sorted(values, key=lambda item: item[1], reverse=not lowest)
    leader, value = ordered[0]
    extreme = "Menor" if lowest else "Maior"
    tied = [(label, other) for label, other in ordered if other == value]
    if len(tied) > 1:
        return [
            Finding(
                f"{extreme} valor compartilhado de {metric} entre os grupos retornados: "
                f"{_list_values(tied[:3])}"
            )
        ]
    findings = [
        Finding(
            f"{extreme} valor de {metric} entre os grupos retornados: {leader} "
            f"({format_number(value)})"
        )
    ]
    if len(ordered) > 1:
        other, next_value = ordered[1]
        findings.append(
            Finding(
                f"{leader} e {other} estão separados por "
                f"{format_number(abs(value - next_value))} {metric} "
                f"({format_number(value)} ante {format_number(next_value)}, respectivamente)",
                context=True,
            )
        )
    if share := _share(leader, value, total, metric):
        findings.append(share)
    return findings


def _weekday_hour_findings(dataset: Dataset, metric: str) -> list[Finding]:
    """Distinguish the busiest day in the observed totals from the busiest hourly cell."""
    daily: dict[str, Value] = defaultdict(int)
    cells: list[LabeledValue] = []
    for row in dataset.rows:
        if (value := number(row.get("value"))) is not None:
            day = str(row["label"])
            daily[day] += value
            cells.append((f"{day}, {row['series_label']}", value))
    if not cells:
        return []

    peak = max(value for _, value in cells)
    leaders = [label for label, value in cells if value == peak]
    peak_count = f"{format_number(peak)} {metric}"
    hourly = Finding(
        f"A maior contagem em uma única faixa foi de {peak_count} ({leaders[0]})"
        if len(leaders) == 1
        else f"As faixas no topo empataram em {peak_count}: {', '.join(leaders[:3])}"
    )
    ranked = sorted(daily.items(), key=lambda item: item[1], reverse=True)
    if len(ranked) < 2 or peak <= 0:
        return [hourly]
    (day, count), (next_day, next_count) = ranked[:2]
    if count == next_count:
        tied = [(label, value) for label, value in ranked if value == count]
        daily_summary = (
            f"Maiores totais por dia da semana empatados de {metric} com horário conhecido: "
            f"{_list_values(tied[:3])}"
        )
    else:
        daily_summary = (
            f"Somando os horários com registros, {day.lower()} teve o maior total de {metric} "
            f"({format_number(count)}), à frente de {next_day.lower()} "
            f"({format_number(next_count)})"
        )
    return [Finding(daily_summary, context=True), hourly]


def dataset_findings(dataset: Dataset, available: set[Metric]) -> list[Finding]:
    """Derive the most relevant comparisons from the query shape and effective scope."""
    query = dataset.query
    if query.metric not in available or query.operation == "overview":
        return []
    metric = METRIC_LABELS[query.metric]
    if query.cross_by == "month" or (query.operation == "timeseries" and query.group_by == "month"):
        return _monthly_findings(dataset)
    if query.operation == "comparison":
        return _comparison_findings(dataset, metric)
    if query.cross_by == "hour":
        return _weekday_hour_findings(dataset, metric)
    if query.operation == "multi_metric":
        if query.rank_each or query.metrics[0] not in available:
            return []
        other_metric = query.metrics[0]
        pairs = [
            (group_label(dataset, row), primary_value, secondary_value)
            for row in dataset.rows
            if (primary_value := number(row.get(query.metric))) is not None
            and (secondary_value := number(row.get(other_metric))) is not None
        ]
        if len(pairs) < 2:
            return []
        first = max(pairs, key=lambda item: item[1])
        second = max(pairs, key=lambda item: item[2])
        findings = [
            Finding(
                f"Entre os grupos retornados, {label} está entre os maiores valores "
                f"de {ranked_metric}: "
                f"{format_number(x)} {metric} e {format_number(y)} {METRIC_LABELS[other_metric]}"
            )
            for (label, x, y), ranked_metric in (
                ((first, metric),)
                if first == second
                else ((first, metric), (second, METRIC_LABELS[other_metric]))
            )
        ]
        if first == second:
            other = max((item for item in pairs if item != first), key=lambda item: item[1])
            label, x, y = other
            findings.append(
                Finding(
                    f"Para comparação, {label} registra {format_number(x)} {metric} "
                    f"e {format_number(y)} {METRIC_LABELS[other_metric]}"
                )
            )
        return findings
    if query.cross_by == "accident_type":
        groups: dict[str, list[LabeledValue]] = defaultdict(list)
        names: dict[str, str] = {}
        for row in dataset.rows:
            group = str(row["key"])
            names[group] = group_label(dataset, row)
            if (value := number(row.get("value"))) is not None:
                groups[group].append((str(row["series_label"]), value))
        ranked = sorted(
            groups, key=lambda key: sum(value for _, value in groups[key]), reverse=True
        )
        findings = []
        for key in ranked[:3]:
            group_total = sum(value for _, value in groups[key])
            peak = max(value for _, value in groups[key])
            leaders = [(label, value) for label, value in groups[key] if value == peak]
            if len(leaders) == 1 and (
                share := _share(f"{names[key]}: {leaders[0][0]}", peak, group_total, metric)
            ):
                findings.append(share)
            else:
                findings.append(
                    Finding(
                        f"Categorias mais frequentes em {names[key]}: {_list_values(leaders[:3])}"
                    )
                )
        return findings

    values = [
        (
            group_label(dataset, row),
            value,
        )
        for row in dataset.rows
        if (value := number(row.get("value"))) is not None
    ]
    if not values:
        return []
    total = (
        next((item.total for item in dataset.metric_evidence if item.metric == query.metric), None)
        if query.operation in ("ranking", "distribution") and query.group_by != "vehicle_type"
        else None
    )
    return _group_findings(
        values,
        metric,
        total,
        lowest=query.sort == "ascending" and query.operation in ("ranking", "distribution"),
    )
