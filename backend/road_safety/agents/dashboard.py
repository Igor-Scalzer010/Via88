"""Select the session results actually represented by the current dashboard."""

from collections import defaultdict

from road_safety.contracts import (
    ChartWidget,
    Dataset,
    MultiChartWidget,
    Session,
    UpsertAction,
    Widget,
)


def latest_changed_widgets(session: Session) -> set[str]:
    if session.latest_analysis is None:
        return set()
    return {
        action.widget.id
        for action in session.latest_analysis.dashboard_actions
        if isinstance(action, UpsertAction)
    }


def describe_dashboard(session: Session) -> list[dict[str, object]]:
    datasets = {dataset.id: dataset for dataset in session.datasets}
    recent = latest_changed_widgets(session)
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
    session: Session, widget_ids: list[str], *, donut_only: bool = False
) -> Widget | None:
    """Resolve an explicit ID or an unambiguous reference to the current panel."""
    widgets = session.dashboard.widgets
    if widget_ids:
        return next((widget for widget in widgets if widget.id == widget_ids[0]), None)
    candidates = [widget for widget in widgets if not donut_only or widget.type == "donut_chart"]
    if len(candidates) == 1:
        return candidates[0]
    recent = latest_changed_widgets(session)
    if len(recent) == 1:
        return next((widget for widget in candidates if widget.id in recent), None)
    return None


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
            if not isinstance(widget, MultiChartWidget) or not widget.series_keys:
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
