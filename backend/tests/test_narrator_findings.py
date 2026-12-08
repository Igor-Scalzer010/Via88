from datetime import date

import pytest

from road_safety.agents.findings import dashboard_monthly_comparison
from road_safety.agents.narrator import (
    InvalidNarration,
    Narration,
    brief_answer,
    build_narration,
    resolve_narration,
)
from road_safety.contracts import Dataset, Evidence, MetricEvidence, QuerySpec, Scalar


def result(
    query: QuerySpec,
    rows: list[dict[str, Scalar]],
    *,
    row_count: int | None = None,
    total: int | None = None,
) -> Dataset:
    return Dataset(
        id="fixture",
        snapshot_id="fixture",
        title="Acidentes",
        columns=[],
        rows=rows,
        row_count=row_count if row_count is not None else len(rows),
        query=query,
        evidence=Evidence(
            snapshot_id="fixture",
            start_date=date(2024, 1, 1).isoformat(),
            end_date=date(2025, 1, 1).isoformat(),
            metric=query.metric,
            definition="Ocorrências",
            matched_rows=len(rows),
            resources_with_records=1,
            resources_total=2,
            coverage="partial",
        ),
        metric_evidence=[
            MetricEvidence(metric=metric, definition=metric, coverage="partial", total=total)
            for metric in (query.metric, *query.metrics)
        ],
    )


def monthly_rows() -> list[dict[str, Scalar]]:
    # Aggregates from the ANTT fixture recorte that prompted the change.
    series = {
        "MG": [1250, 1068, 1364, 977, 1108, 1017, 1189, 1045, 877, 1474, 1390, 1718],
        "RJ": [1355, 1061, 1141, 944, 1277, 1158, 1239, 1151, 1093, 1444, 1288, 1459],
        "PR": [645, 482, 592, 733, 741, 502, 726, 573, 686, 769, 739, 862],
    }
    return [
        {"key": uf, "label": uf, "series_key": key, "series_label": key, "value": value}
        for uf, values in series.items()
        for month, value in enumerate(values, 1)
        for key in [f"2024-{month:02}"]
    ]


def test_monthly_synthesis_and_fallback_explain_the_same_two_findings() -> None:
    dataset = result(
        QuerySpec(operation="cross_tab", group_by="uf", cross_by="month"), monthly_rows()
    )
    analysis = build_narration("Refaça a evolução mensal sem filtro de rodovia", [dataset])
    peak, totals = analysis.insights
    synthesis = Narration(text=f"{{{{{peak}}}}}.\n\n{{{{{totals}}}}}.")
    for answer in (brief_answer([dataset]), resolve_narration(synthesis, analysis)):
        first, second = answer.split("\n\n")
        assert "Dezembro de 2024 foi o pico observado" in first
        assert "Minas Gerais (1.718), Rio de Janeiro (1.459), Paraná (862)" in first
        assert "Rio de Janeiro (14.610), Minas Gerais (14.477), Paraná (8.050)" in second
    assert "cobertura parcial" in brief_answer([dataset])
    with pytest.raises(InvalidNarration, match="insufficient_findings"):
        resolve_narration(Narration(text=f"{{{{{peak}}}}}."), analysis)


def test_dashboard_compares_peaks_across_the_common_months_and_groups() -> None:
    spec = QuerySpec(operation="cross_tab", group_by="uf", cross_by="month")
    total = result(spec, monthly_rows())
    severe_rows: list[dict[str, Scalar]] = [
        {
            **row,
            "value": None
            if row["series_key"] == "2024-12" and row["key"] == "PR"
            else 10
            if row["series_key"] == "2024-01"
            else 1,
        }
        for row in total.rows
    ]
    severe = result(spec.model_copy(update={"metric": "accidents_with_severe"}), severe_rows)
    finding = dashboard_monthly_comparison([total, severe])
    assert finding is not None
    assert "pico geral foi em outubro de 2024" in finding.text
    assert "feridos graves foi em janeiro de 2024" in finding.text
    assert (
        dashboard_monthly_comparison(
            [
                total,
                severe.model_copy(update={"rows": [r for r in severe_rows if r["key"] != "PR"]}),
            ]
        )
        is None
    )


def test_monthly_totals_use_the_same_months_without_converting_gaps_to_zero() -> None:
    rows = monthly_rows()
    rows[0]["value"] = None
    dataset = result(QuerySpec(operation="cross_tab", group_by="uf", cross_by="month"), rows)
    answer = brief_answer([dataset])
    assert "11 meses com observações em todos os grupos" in answer
    assert "Rio de Janeiro (13.255), Minas Gerais (13.227), Paraná (7.405)" in answer


def test_univariate_series_compares_calendar_neighbors_only() -> None:
    dataset = result(
        QuerySpec(operation="timeseries", group_by="month"),
        [
            {"key": key, "label": key, "value": value}
            for key, value in [("2024-01", 3), ("2024-11", 10), ("2024-12", 11)]
        ],
    )
    assert "de 10 acidentes em novembro de 2024 para 11" in brief_answer([dataset])


@pytest.mark.parametrize("operation", ["ranking", "distribution"])
def test_group_insights_keep_scope_and_exclude_overlapping_shares(operation: str) -> None:
    rows: list[dict[str, Scalar]] = [
        {"key": "a", "label": "a", "value": 10},
        {"key": "b", "label": "b", "value": 6},
    ]
    dataset = result(
        QuerySpec.model_validate({"operation": operation, "group_by": "vehicle_type"}),
        rows,
        row_count=7,
        total=12,
    )
    facts = " ".join(build_narration("", [dataset]).facts.values())
    assert "entre os grupos retornados" in facts
    assert "separados por 4 acidentes" in facts
    assert "%" not in facts


def test_comparison_does_not_attach_percentage_to_zero_or_unknown_baseline() -> None:
    dataset = result(
        QuerySpec(operation="comparison", group_by="uf"),
        [
            {"key": "MG", "value": 8, "previous_value": 0, "delta_pct": None},
            {"key": "RJ", "value": 3, "previous_value": 6, "delta_pct": -50},
            {"key": "PR", "value": 42, "previous_value": None, "delta_pct": None},
        ],
    )
    increase, decrease = brief_answer([dataset]).split("\n\n")
    assert "Minas Gerais" in increase and "%" not in increase and "de 0" in increase
    assert "Rio de Janeiro" in decrease and "-50%" in decrease


@pytest.mark.parametrize(
    ("group_by", "cross_by", "expected"),
    [
        ("weekday", "hour", "Segunda-feira, 18:00"),
        ("uf", "accident_type", "Rio de Janeiro: Colisão responde por 8 de 10 acidentes (80,00%)"),
    ],
)
def test_cross_tab_highlights_the_peak_or_composition(
    group_by: str, cross_by: str, expected: str
) -> None:
    query = QuerySpec.model_validate(
        {"operation": "cross_tab", "group_by": group_by, "cross_by": cross_by}
    )
    key, label, dimension = (
        ("1", "Segunda-feira", ("18:00", "19:00"))
        if cross_by == "hour"
        else ("RJ", "RJ", ("Colisão", "Outros"))
    )
    dataset = result(
        query,
        [
            {"key": key, "label": label, "series_key": name, "series_label": name, "value": value}
            for name, value in zip(dimension, (8, 2), strict=True)
        ],
    )
    assert expected in brief_answer([dataset])


def test_scatter_compares_paired_metrics_and_excludes_unknown_points() -> None:
    dataset = result(
        QuerySpec(operation="multi_metric", group_by="uf", metrics=["severe_injuries"]),
        [
            {"key": "MG", "accidents": 15, "severe_injuries": 2},
            {"key": "RJ", "accidents": 12, "severe_injuries": 4},
            {"key": "PR", "accidents": 32, "severe_injuries": None},
        ],
    )
    answer = brief_answer([dataset])
    assert "15 acidentes e 2 pessoas gravemente feridas" in answer
    assert "12 acidentes e 4 pessoas gravemente feridas" in answer
    assert "Paraná" not in answer


def test_single_metric_has_no_minimum_paragraph_count() -> None:
    dataset = result(QuerySpec(operation="overview"), [{"key": "total", "value": 3}])
    analysis = build_narration("Qual é o total?", [dataset])
    answer = resolve_narration(Narration(text="{{f2}}."), analysis)
    assert answer.startswith("O recorte registra 3 acidentes.")
    assert "\n\n" not in answer
