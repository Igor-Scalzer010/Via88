"""Select the session results actually represented by the current dashboard."""

import re
import unicodedata
from collections import defaultdict
from typing import Literal

from road_safety.contracts import (
    ChartWidget,
    Dataset,
    MetricWidget,
    MultiChartWidget,
    Session,
    UpsertAction,
    Widget,
)
from road_safety.storage import is_vehicle_breakdown

DASHBOARD_INSPECTION_CLARIFICATION = "Quais gráficos do painel atual você quer analisar?"
LEGACY_SPLIT_TITLE = re.compile(r" \(([1-9][0-9]{0,2})/(?:[2-9]|[1-9][0-9]{1,2})\)$")
TITLE_LIST_SEPARATOR = re.compile(r"""(?:[\s,;.!?'“”"]|\be\b)*""")
MONTHLY_TOTAL_TITLE = re.compile(r"\bacidentes?\s+por\s+m[eê]s\b")
UF_SUM = re.compile(r"\b(?:é\s+(?:(?:a|uma)\s+)?soma|corresponde\s+à\s+soma|soma\s+os)\b")
STATES = re.compile(r"\b(?:estados?|ufs?)\b")
UNNAMED_CHART = re.compile(
    r"\b(?:esse|este|essa|esta|o|a)\s+(?:gráfico|linha|série)\s+(?:é|soma|corresponde)\b"
)


def widget_description(dataset: Dataset) -> str:
    description = (
        f"{dataset.evidence.definition} Período "
        f"[{dataset.evidence.start_date}, {dataset.evidence.end_date})."
    )
    if is_vehicle_breakdown(dataset):
        description += (
            " Categorias de veículos podem compartilhar a mesma ocorrência; "
            "não representam partes de um total."
        )
    return description


def refresh_dashboard_actions(
    session: Session, refreshed: dict[str, Dataset]
) -> list[UpsertAction]:
    """Bind existing chart positions to the refreshed data, including split series."""
    previous = {dataset.id: dataset for dataset in session.datasets}
    groups: dict[str, list[str]] = {}
    actions: list[UpsertAction] = []
    for widget in session.dashboard.widgets:
        original = previous[widget.dataset_id]
        dataset = refreshed[widget.dataset_id]
        changes: dict[str, object] = {"dataset_id": dataset.id}
        if widget.description in ("", widget_description(original)):
            changes["description"] = widget_description(dataset)
        if isinstance(widget, MetricWidget) and dataset.query.operation != "overview":
            previous_title = f"{original.title} — soma dos {len(original.rows)} grupos exibidos"
            if widget.title == previous_title:
                changes["title"] = f"{dataset.title} — soma dos {len(dataset.rows)} grupos exibidos"
        if isinstance(widget, MultiChartWidget) and widget.type == "multi_line_chart":
            if dataset.id not in groups:
                groups[dataset.id] = list(dict.fromkeys(str(row["key"]) for row in dataset.rows))
            available = groups[dataset.id]
            assignment = widget.series_assignment
            # Legacy split charts kept their part number even when a filter hid all series.
            if assignment is None and (legacy_part := LEGACY_SPLIT_TITLE.search(widget.title)):
                start = (int(legacy_part[1]) - 1) * 8
                assignment = widget.series_keys or available[start : start + 8]
            changes["series_assignment"] = assignment or None
            changes["series_keys"] = (
                available[:8]
                if assignment is None
                else [key for key in assignment if key in available]
            )
        actions.append(UpsertAction(action="update", widget=widget.model_copy(update=changes)))
    return actions


def monthly_accident_grouping(widget: Widget, dataset: Dataset) -> Literal["total", "uf"] | None:
    query = dataset.query
    if query.metric != "accidents":
        return None
    if (
        widget.type in ("line_chart", "area_chart", "bar_chart")
        and query.operation == "timeseries"
        and query.group_by == "month"
    ):
        return "total"
    if (
        widget.type == "multi_line_chart"
        and query.operation == "cross_tab"
        and query.group_by == "uf"
        and query.cross_by == "month"
    ):
        return "uf"
    return None


def monthly_total_targets(question: str, session: Session) -> list[str] | None:
    """Resolve explicit questions about summing states before asking for a new query."""
    wording = question.casefold()
    if not (UF_SUM.search(wording) and STATES.search(wording)):
        return None

    names_monthly_total = MONTHLY_TOTAL_TITLE.search(wording)
    datasets = {dataset.id: dataset for dataset in session.datasets}
    named = []
    candidates = []
    for widget in session.dashboard.widgets:
        dataset = datasets.get(widget.dataset_id)
        if dataset is None or (grouping := monthly_accident_grouping(widget, dataset)) is None:
            continue
        if widget.title.casefold() in wording:
            named.append(widget.id)
        if grouping == "total" or not names_monthly_total:
            candidates.append(widget.id)
    if named:
        return named
    if names_monthly_total:
        return candidates
    if candidates and UNNAMED_CHART.search(wording):
        return candidates if len(session.dashboard.widgets) == 1 else []
    return None


def dashboard_inspection_question(session: Session) -> str | None:
    """Recover the original question when the last turn requested chart titles."""
    question = None
    for end in range(len(session.messages), 1, -2):
        user, assistant = session.messages[end - 2 : end]
        if (
            user.role != "user"
            or assistant.role != "assistant"
            or not assistant.content.startswith(DASHBOARD_INSPECTION_CLARIFICATION)
        ):
            break
        question = user.content
    return question


def _normalize_title(text: str) -> str:
    letters = unicodedata.normalize("NFKD", text.casefold())
    without_accents = "".join(letter for letter in letters if not unicodedata.combining(letter))
    return " ".join(without_accents.split())


def selected_dashboard_titles(reply: str, session: Session) -> list[str] | None:
    """Match saved titles or their prefixes; an empty result signals ambiguity."""
    by_title: dict[str, list[str]] = defaultdict(list)
    for widget in session.dashboard.widgets:
        if title := _normalize_title(widget.title):
            by_title[title].append(widget.id)
    if not by_title:
        return None

    # Prefer a full title when a longer title starts with the same words.
    by_prefix: dict[str, list[str]] = defaultdict(list)
    for title, ids in by_title.items():
        words = title.split()
        for end in range(3, len(words)):
            prefix = " ".join(words[:end])
            if prefix not in by_title:
                by_prefix[prefix].extend(ids)
    matches = by_title | by_prefix
    alternatives = "|".join(re.escape(title) for title in sorted(matches, key=len, reverse=True))
    parts = re.split(rf"(?<!\w)({alternatives})(?!\w)", _normalize_title(reply))
    titles = parts[1::2]
    if not titles or not all(TITLE_LIST_SEPARATOR.fullmatch(part) for part in parts[::2]):
        return None
    if any(len(matches[title]) != 1 for title in titles):
        return []
    return list(dict.fromkeys(matches[title][0] for title in titles))


def describe_dashboard(
    session: Session, latest_widget_ids: list[str] | None = None
) -> list[dict[str, object]]:
    datasets = {dataset.id: dataset for dataset in session.datasets}
    recent = set(latest_widget_ids or [])
    return [
        {
            "id": widget.id,
            "title": widget.title,
            "type": widget.type,
            "is_latest_change": widget.id in recent,
            "operation": dataset.query.operation,
            "metric": dataset.query.metric,
            "other_metrics": dataset.query.metrics,
            "rank_each": dataset.query.rank_each,
            "group_by": dataset.query.group_by,
            "cross_by": dataset.query.cross_by,
            "cohort": dataset.query.cohort.model_dump(mode="json")
            if dataset.query.cohort
            else None,
            "limit": dataset.query.limit,
            "sort": dataset.query.sort,
            "filters": dataset.query.filters.model_dump(mode="json"),
            "comparison_filters": (
                dataset.query.comparison_filters.model_dump(mode="json")
                if dataset.query.comparison_filters
                else None
            ),
            "series": widget.series_keys if isinstance(widget, MultiChartWidget) else [],
        }
        for widget in session.dashboard.widgets
        if (dataset := datasets.get(widget.dataset_id)) is not None
    ]


def dashboard_widget(
    session: Session,
    widget_ids: list[str],
    *,
    latest_widget_ids: list[str] | None = None,
    donut_only: bool = False,
) -> Widget | None:
    """Resolve an explicit ID or an unambiguous reference to the current panel."""
    widgets = session.dashboard.widgets
    if widget_ids:
        return next((widget for widget in widgets if widget.id == widget_ids[0]), None)
    candidates = [widget for widget in widgets if not donut_only or widget.type == "donut_chart"]
    if len(candidates) == 1:
        return candidates[0]
    recent = [widget for widget in candidates if widget.id in (latest_widget_ids or [])]
    return recent[0] if len(recent) == 1 else None


def has_donut_percentage(widget: ChartWidget, dataset: Dataset) -> bool:
    """Require disjoint category counts and a verified total for the query's full scope."""
    if (
        dataset.query.operation not in ("ranking", "distribution")
        or dataset.query.group_by == "vehicle_type"
        or widget.y_field != "value"
    ):
        return False
    total = next(
        (item.total for item in dataset.metric_evidence if item.metric == dataset.query.metric),
        None,
    )
    counts = [row[widget.y_field] for row in dataset.rows]
    visible = sum(value for value in counts if isinstance(value, (int, float)) and value >= 0)
    return total is not None and 0 < visible <= total


def dashboard_datasets(session: Session, widget_ids: list[str]) -> list[Dataset]:
    """Use visible series only and preserve the original immutable results."""
    selected = set(widget_ids)
    by_dataset: dict[str, list[Widget]] = defaultdict(list)
    for widget in session.dashboard.widgets:
        if not selected or widget.id in selected:
            by_dataset[widget.dataset_id].append(widget)
    by_id = {dataset.id: dataset for dataset in session.datasets}
    results = []
    for dataset_id, widgets in by_dataset.items():
        dataset = by_id[dataset_id]
        series: set[str] = set()
        for widget in widgets:
            if not isinstance(widget, MultiChartWidget) or widget.type != "multi_line_chart":
                break
            series.update(widget.series_keys)
        else:
            rows = [row for row in dataset.rows if row.get("key") in series]
            if len(rows) < len(dataset.rows):
                note = "A análise usa apenas as séries dos gráficos selecionados no painel."
                evidence = dataset.evidence.model_copy(
                    update={"warnings": [*dataset.evidence.warnings, note]}
                )
                dataset = dataset.model_copy(
                    update={"rows": rows, "row_count": len(rows), "evidence": evidence}
                )
        results.append(dataset)
    return results
