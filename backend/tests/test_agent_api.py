"""Integration checks run the real graph, SQLite persistence and DuckDB fixture."""

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from road_safety.agents.dashboard import dashboard_datasets
from road_safety.agents.graph import make_widgets
from road_safety.agents.narrator import Narration, NarrationInput, brief_answer
from road_safety.agents.planner import AnalysisPlan, OutputTokenLimitError, PlannedView
from road_safety.api import create_app
from road_safety.config import Settings
from road_safety.contracts import (
    AnalysisResponse,
    Catalog,
    Dashboard,
    Dataset,
    Filters,
    MetricEvidence,
    QuerySpec,
    Scalar,
    Session,
)
from road_safety.data.demo import create_demo
from road_safety.data.service import DataService
from road_safety.storage import AnalysisContext, RequestConflict


class FixturePlanner:
    """A test dependency, never a production fallback for missing credentials."""

    def __init__(self) -> None:
        self.calls = 0
        self.delay = 0.0
        self.contexts: list[AnalysisContext] = []

    async def plan(
        self, question: str, prior_context: AnalysisContext, filters: Filters, catalog: Catalog
    ) -> AnalysisPlan:
        self.calls += 1
        self.contexts.append(prior_context)
        await asyncio.sleep(self.delay)
        if question == "ambiguous":
            return AnalysisPlan(
                status="clarification", clarification="Qual período deseja consultar?"
            )
        if question == "clear_filters":
            return AnalysisPlan(
                queries=[
                    QuerySpec(
                        operation="ranking",
                        group_by="road_uf",
                        metric="accidents",
                        filters=Filters.model_validate(prior_context["filters"]),
                        limit=5,
                    )
                ],
                use_previous_cohort=True,
                clear_filters=["severity", "roads", "km_min"],
                views=[PlannedView(query_index=0, type="bar_chart")],
            )
        if question == "duplicate":
            query = QuerySpec(operation="ranking", group_by="road_uf", filters=filters, limit=2)
            return AnalysisPlan(
                queries=[query, query.model_copy(deep=True)],
                views=[
                    PlannedView(query_index=0, type="bar_chart"),
                    PlannedView(query_index=1, type="metric"),
                ],
            )
        followup = question in ("followup", "earlier")
        spec = QuerySpec(
            operation="ranking",
            group_by="road_uf",
            metric="accidents_with_severe"
            if followup
            else "severe_injuries"
            if question == "unknown"
            else "accidents",
            filters=Filters() if followup else filters,
            limit=5 if followup else 2,
        )
        kind = "map_choropleth" if question == "invalid_map" else "bar_chart"
        return AnalysisPlan(
            queries=[spec],
            use_previous_cohort=followup,
            reference_analysis_id=(
                str(prior_context["analyses"][0]["analysis_id"]) if question == "earlier" else None
            ),
            views=[PlannedView(query_index=0, type=kind)],
        )


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    create_demo(tmp_path)
    return tmp_path


def settings_for(path: Path, timeout: float = 120) -> Settings:
    return Settings(
        _env_file=None,
        data_dir=path,
        openai_api_key="test-unused",
        openai_model="test-model",
        run_timeout_seconds=timeout,
    )


def events(response: object) -> list[tuple[str, dict[str, object]]]:
    # HTTP response text is deliberately parsed like the browser's SSE consumer.
    text = response.text
    result = []
    for block in text.strip().split("\n\n"):
        lines = block.splitlines()
        name = next(line[7:] for line in lines if line.startswith("event: "))
        payload = next(line[6:] for line in lines if line.startswith("data: "))
        result.append((name, json.loads(payload)))
    return result


def question(
    client: TestClient, session_id: str, text: str = "ranking", request_id: str = "request_1"
) -> list[tuple[str, dict[str, object]]]:
    response = client.post(
        "/api/chat", json={"session_id": session_id, "message": text, "request_id": request_id}
    )
    assert response.status_code == 200, response.text
    return events(response)


def test_overview_without_llm_and_dashboard_validation(data_dir: Path) -> None:
    settings = settings_for(data_dir).model_copy(update={"openai_api_key": "", "openai_model": ""})
    with TestClient(create_app(settings)) as client:
        assert not client.get("/api/health").json()["llm_configured"]
        session_id = client.post("/api/sessions").json()["id"]
        response = client.get(f"/api/sessions/{session_id}/overview")
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "complete"
        session = client.get(f"/api/sessions/{session_id}").json()
        dashboard = session["dashboard"]
        assert len(dashboard["widgets"]) == 8
        dashboard["widgets"][0]["field"] = "unknown_field"
        assert (
            client.patch(f"/api/sessions/{session_id}/dashboard", json=dashboard).status_code == 422
        )
        response_events = question(client, session_id)
        assert response_events[-1][0] == "error"
        assert response_events[-1][1]["code"] == "llm_not_configured"
        assert client.get(f"/api/sessions/{session_id}").json()["messages"] == []


def test_followup_cohort_survives_restart_and_replay_is_idempotent(data_dir: Path) -> None:
    planner = FixturePlanner()
    with TestClient(create_app(settings_for(data_dir), planner)) as client:
        session_id = client.post("/api/sessions").json()["id"]
        first_events = question(client, session_id)
        assert first_events[0][0] == "run_started"
        assert "stage" in [kind for kind, _ in first_events]
        assert first_events[-1][0] == "completed"
        first = first_events[-1][1]
        assert first["status"] == "complete"
        assert len(first["datasets"][0]["rows"]) == 2
        repeated = question(client, session_id)
        assert repeated[-1][1] == first
        assert planner.calls == 1
        conflict = client.post(
            "/api/chat",
            json={"session_id": session_id, "message": "different", "request_id": "request_1"},
        )
        assert conflict.status_code == 409
    with TestClient(create_app(settings_for(data_dir), planner)) as client:
        second_events = question(client, session_id, "followup", "request_2")
        assert second_events[-1][0] == "completed", second_events
        second = second_events[-1][1]
        first_data, second_data = first["datasets"][0], second["datasets"][0]
        first_keys = {row["key"] for row in first_data["rows"]}
        assert set(second_data["query"]["cohort"]["keys"]) == first_keys
        assert {row["key"] for row in second_data["rows"]}.issubset(first_keys)
        assert second_data["query"]["filters"] == first_data["query"]["filters"]
        assert second_data["query"]["metric"] == "accidents_with_severe"
        assert len(client.get(f"/api/sessions/{session_id}").json()["messages"]) == 4
        assert [message["role"] for message in planner.contexts[-1]["messages"]] == [
            "user",
            "assistant",
        ]
        earlier = question(client, session_id, "earlier", "request_3")[-1][1]
        assert earlier["status"] == "complete"
        assert set(earlier["datasets"][0]["query"]["cohort"]["keys"]) == first_keys


def test_invalid_widgets_clarification_and_pin_preserve_dashboard(data_dir: Path) -> None:
    with TestClient(create_app(settings_for(data_dir), FixturePlanner())) as client:
        session_id = client.post("/api/sessions").json()["id"]
        question(client, session_id)
        dashboard = client.get(f"/api/sessions/{session_id}").json()["dashboard"]
        pinned_id = dashboard["widgets"][0]["id"]
        dashboard["pinned_widget_ids"] = [pinned_id]
        assert (
            client.patch(f"/api/sessions/{session_id}/dashboard", json=dashboard).status_code == 200
        )
        invalid = question(client, session_id, "invalid_map", "invalid")
        assert invalid[-1][0] == "error"
        assert client.get(f"/api/sessions/{session_id}").json()["dashboard"] == dashboard
        clarification = question(client, session_id, "ambiguous", "clarify")[-1][1]
        assert clarification["status"] == "clarification"
        assert clarification["dashboard_actions"] == []
        assert client.get(f"/api/sessions/{session_id}").json()["dashboard"] == dashboard
        second = question(client, session_id, "followup", "new")[-1][1]
        assert all(action.get("widget_id") != pinned_id for action in second["dashboard_actions"])
        final = client.get(f"/api/sessions/{session_id}").json()["dashboard"]
        assert (
            next(widget for widget in final["widgets"] if widget["id"] == pinned_id)
            == dashboard["widgets"][0]
        )


def test_timeout_does_not_commit_and_same_request_can_retry(data_dir: Path) -> None:
    planner = FixturePlanner()
    planner.delay = 0.3
    settings = settings_for(data_dir, timeout=0.05)
    with TestClient(create_app(settings, planner)) as client:
        session_id = client.post("/api/sessions").json()["id"]
        result = question(client, session_id)
        assert result[-1][0] == "error"
        assert result[-1][1]["code"] == "timeout"
        session = client.get(f"/api/sessions/{session_id}").json()
        assert session["messages"] == []
        assert session["dashboard"]["widgets"] == []
        planner.delay = 0
        settings.run_timeout_seconds = 120
        retry = question(client, session_id)
        assert retry[-1][0] == "completed", retry
        assert len(client.get(f"/api/sessions/{session_id}").json()["messages"]) == 2


@pytest.mark.parametrize(
    ("error", "code"),
    [(OutputTokenLimitError("truncated"), "output_token_limit"), (TimeoutError(), "timeout")],
)
def test_provider_failure_preserves_previous_analysis(
    data_dir: Path, error: Exception, code: str
) -> None:
    class FailingPlanner(FixturePlanner):
        async def plan(
            self, question: str, prior_context: AnalysisContext, filters: Filters, catalog: Catalog
        ) -> AnalysisPlan:
            if question == "fail":
                self.calls += 1
                raise error
            return await super().plan(question, prior_context, filters, catalog)

    planner = FailingPlanner()
    with TestClient(create_app(settings_for(data_dir), planner)) as client:
        session_id = client.post("/api/sessions").json()["id"]
        question(client, session_id)
        baseline = client.get(f"/api/sessions/{session_id}").json()
        failed = question(client, session_id, "fail", "failure")
        assert failed[-1][0] == "error"
        assert failed[-1][1]["code"] == code
        assert planner.calls == 2
        assert client.get(f"/api/sessions/{session_id}").json() == baseline
        if code == "output_token_limit":
            assert "Simplifique" in failed[-1][1]["message"]
        retry = question(client, session_id, "ranking", "manual-retry")
        assert retry[-1][0] == "completed"
        assert planner.calls == 3


def test_empty_data_and_invalid_requests(tmp_path: Path) -> None:
    with TestClient(create_app(settings_for(tmp_path), FixturePlanner())) as client:
        assert client.get("/api/catalog").json()["available"] is False
        session_id = client.post("/api/sessions").json()["id"]
        response = client.get(f"/api/sessions/{session_id}/overview").json()
        assert response["status"] == "insufficient_data"
        assert not response["dashboard_actions"]
        assert client.get("/api/sessions/unknown").status_code == 404
        assert client.get("/api/datasets/unknown").status_code == 404
        assert client.post("/api/chat", json={"message": ""}).status_code == 422


def test_isolated_sessions(data_dir: Path) -> None:
    with TestClient(create_app(settings_for(data_dir), FixturePlanner())) as client:
        session_id = client.post("/api/sessions").json()["id"]
        other_id = client.post("/api/sessions").json()["id"]
        first = question(client, session_id)[-1][1]
        dataset = first["datasets"][0]
        assert client.get(f"/api/datasets/{dataset['id']}").status_code == 404
        other = question(client, other_id, "followup")[-1][1]
        assert other["status"] == "clarification"
        assert not client.get(f"/api/sessions/{other_id}").json()["dashboard"]["widgets"]


def test_unknown_metric_and_empty_period_preserve_previous_widgets(data_dir: Path) -> None:
    class UnknownCountsService(DataService):
        unknown = False

        def query(self, spec: QuerySpec, snapshot_id: str | None = None) -> Dataset:
            dataset = super().query(spec, snapshot_id)
            if self.unknown:
                return dataset.model_copy(
                    update={"rows": [{**row, "value": None} for row in dataset.rows]}
                )
            return dataset

    service = UnknownCountsService(data_dir)
    with TestClient(create_app(settings_for(data_dir), FixturePlanner(), service)) as client:
        session_id = client.post("/api/sessions").json()["id"]
        question(client, session_id)
        previous = client.get(f"/api/sessions/{session_id}").json()["dashboard"]
        previous_filters = client.get(f"/api/sessions/{session_id}").json()["active_filters"]
        service.unknown = True
        unknown = question(client, session_id, "unknown", "unknown")[-1][1]
        assert unknown["status"] == "insufficient_data"
        assert unknown["dashboard_actions"] == []
        assert client.get(f"/api/sessions/{session_id}").json()["dashboard"] == previous
        assert (
            client.get(f"/api/sessions/{session_id}").json()["active_filters"] == previous_filters
        )
        service.unknown = False
        empty = client.post(
            f"/api/sessions/{session_id}/overview",
            json={"start_date": "1900-01-01", "end_date": "1901-01-01"},
        ).json()
        assert empty["status"] == "insufficient_data"
        assert client.get(f"/api/sessions/{session_id}").json()["dashboard"] == previous
        assert (
            client.get(f"/api/sessions/{session_id}").json()["active_filters"] == previous_filters
        )


def test_post_lock_replay_conflict_ends_with_a_structured_error(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = create_app(settings_for(data_dir), FixturePlanner())
    with TestClient(application) as client:
        session_id = client.post("/api/sessions").json()["id"]
        question(client, session_id)
        baseline = client.get(f"/api/sessions/{session_id}").json()
        question(client, session_id, "ambiguous", "clarification")
        assert (
            client.get(f"/api/sessions/{session_id}").json()["active_filters"]
            == baseline["active_filters"]
        )
        original_replay = application.state.storage.replay
        calls = 0

        def replay(sid: str, request_id: str, digest: str) -> AnalysisResponse | None:
            nonlocal calls
            if request_id == "race":
                calls += 1
                if calls == 2:
                    raise RequestConflict("simulated concurrent request id conflict")
            return original_replay(sid, request_id, digest)

        monkeypatch.setattr(application.state.storage, "replay", replay)
        result = question(client, session_id, "ranking", "race")
        assert result[-1][0] == "error"
        assert result[-1][1]["code"] == "request_conflict"
        assert (
            client.get(f"/api/sessions/{session_id}").json()["dashboard"] == baseline["dashboard"]
        )


def test_explicit_filter_clears_preserve_exact_cohort_and_unmentioned_filters(
    data_dir: Path,
) -> None:
    service = DataService(data_dir)
    default_filters = service.default_filters()
    top = service.query(QuerySpec(operation="ranking", filters=default_filters, limit=1))
    road, uf = str(top.rows[0]["key"]).split("/")
    restricted = default_filters.model_copy(
        update={
            "roads": [road],
            "ufs": [uf],
            "severity": "with_severe",
            "km_min": 0.0,
            "km_max": 1000.0,
        }
    )
    with TestClient(create_app(settings_for(data_dir), FixturePlanner())) as client:
        session_id = client.post("/api/sessions").json()["id"]
        first_events = events(
            client.post(
                "/api/chat",
                json={
                    "session_id": session_id,
                    "request_id": "restricted",
                    "message": "ranking",
                    "filters": restricted.model_dump(mode="json"),
                },
            )
        )
        first = first_events[-1][1]
        assert first["status"] == "complete"
        second = question(client, session_id, "clear_filters", "cleared")[-1][1]
        assert second["status"] == "complete"
        first_data, second_data = first["datasets"][0], second["datasets"][0]
        assert set(second_data["query"]["cohort"]["keys"]) == {
            row["key"] for row in first_data["rows"]
        }
        filters = second_data["query"]["filters"]
        assert filters["severity"] == "all"
        assert filters["roads"] == []
        assert filters["km_min"] is None
        for unchanged in ("start_date", "end_date", "ufs", "km_max"):
            assert filters[unchanged] == first_data["query"]["filters"][unchanged]
        assert sum(row["value"] for row in second_data["rows"]) > sum(
            row["value"] for row in first_data["rows"]
        )
        assert client.get(f"/api/sessions/{session_id}").json()["active_filters"] == filters
    with pytest.raises(ValidationError):
        AnalysisPlan.model_validate({"clear_filters": ["start_date"]})
    assert AnalysisPlan(
        status="clarification", clear_filters=["km_max", "vehicle_types"]
    ).clear_filters == [
        "km_max",
        "vehicle_types",
    ]


def test_equivalent_queries_share_one_dataset_without_losing_view_indices(data_dir: Path) -> None:
    with TestClient(create_app(settings_for(data_dir), FixturePlanner())) as client:
        session_id = client.post("/api/sessions").json()["id"]
        response = question(client, session_id, "duplicate")[-1][1]
        assert response["status"] == "complete"
        assert len(response["datasets"]) == len(response["evidence"]) == 1
        widgets = [action["widget"] for action in response["dashboard_actions"]]
        assert [widget["type"] for widget in widgets] == ["bar_chart", "metric"]
        assert all(widget["dataset_id"] == response["datasets"][0]["id"] for widget in widgets)
        restored = client.get(f"/api/sessions/{session_id}").json()
        assert restored["datasets"] == response["datasets"]
        assert restored["dashboard"]["widgets"] == widgets
        assert restored["latest_analysis"] == response


def test_conflicting_payloads_with_the_same_dataset_id_do_not_commit(data_dir: Path) -> None:
    class ConflictingService(DataService):
        calls = 0

        def query(self, spec: QuerySpec, snapshot_id: str | None = None) -> Dataset:
            dataset = super().query(spec, snapshot_id)
            self.calls += 1
            return (
                dataset.model_copy(update={"title": "conflicting title"})
                if self.calls == 2
                else dataset
            )

    with TestClient(
        create_app(settings_for(data_dir), FixturePlanner(), ConflictingService(data_dir))
    ) as client:
        session_id = client.post("/api/sessions").json()["id"]
        response_events = question(client, session_id, "duplicate")
        assert response_events[-1][0] == "error"
        assert response_events[-1][1]["code"] == "invalid_analysis"
        restored = client.get(f"/api/sessions/{session_id}").json()
        assert restored["messages"] == restored["datasets"] == []
        assert restored["dashboard"]["widgets"] == []


@pytest.mark.parametrize("explicit_donut", [False, True])
def test_vehicle_distribution_uses_bars_and_rejects_partition_or_total_widgets(
    data_dir: Path,
    explicit_donut: bool,
) -> None:
    class VehiclePlanner:
        async def plan(
            self, question: str, prior_context: AnalysisContext, filters: Filters, catalog: Catalog
        ) -> AnalysisPlan:
            return AnalysisPlan(
                queries=[
                    QuerySpec(
                        operation="distribution", group_by="vehicle_type", filters=filters, limit=10
                    )
                ],
                views=(
                    [
                        PlannedView(query_index=0, type="donut_chart"),
                    ]
                    if explicit_donut
                    else []
                ),
            )

    service = DataService(data_dir)
    expected = service.query(
        QuerySpec(
            operation="distribution",
            group_by="vehicle_type",
            filters=service.default_filters(),
            limit=10,
        )
    )
    with TestClient(create_app(settings_for(data_dir), VehiclePlanner())) as client:
        session_id = client.post("/api/sessions").json()["id"]
        response = question(client, session_id)[-1][1]
        assert response["status"] == "complete"
        assert response["datasets"][0]["rows"] == expected.rows
        dashboard = client.get(f"/api/sessions/{session_id}").json()["dashboard"]
        assert [widget["type"] for widget in dashboard["widgets"]] == ["bar_chart"]
        assert "não representam partes de um total" in dashboard["widgets"][0]["description"]
        donut_dashboard = {
            **dashboard,
            "widgets": [
                {**dashboard["widgets"][0], "type": "donut_chart"},
            ],
        }
        invalid_donut = client.patch(f"/api/sessions/{session_id}/dashboard", json=donut_dashboard)
        assert invalid_donut.status_code == 422
        assert "Categorias de veículos" in invalid_donut.json()["detail"]
        original = dashboard["widgets"][0]
        metric_dashboard = {
            **dashboard,
            "widgets": [
                {
                    "id": original["id"],
                    "title": "Total inválido",
                    "type": "metric",
                    "dataset_id": original["dataset_id"],
                    "field": "value",
                    "aggregation": "sum",
                },
            ],
        }
        invalid_metric = client.patch(
            f"/api/sessions/{session_id}/dashboard", json=metric_dashboard
        )
        assert invalid_metric.status_code == 422
        assert "Categorias de veículos" in invalid_metric.json()["detail"]
        assert client.get(f"/api/sessions/{session_id}").json()["dashboard"] == dashboard
    with pytest.raises(ValueError, match="Categorias de veículos"):
        make_widgets([expected], [PlannedView(query_index=0, type="metric")])


@pytest.mark.parametrize(
    ("counts", "pattern", "expected", "absent"),
    [
        ((60, 45, 40, 18), "três primeiras posições", "49,95%", None),
        ((40, 60, 45, 18), "lidera em", "Rio de Janeiro lidera em pessoas", None),
        ((60, 60, 45, 18), "empatam", "posição 1 em pessoas gravemente feridas", "nessa ordem"),
        ((None, None, None, None), "registra", "não tem valores suficientes", "três primeiras"),
    ],
)
def test_narrator_uses_validated_rankings_even_when_one_metric_is_missing(
    data_dir: Path,
    counts: tuple[int | None, ...],
    pattern: str,
    expected: str,
    absent: str | None,
) -> None:
    class RankingPlanner(FixturePlanner):
        async def plan(
            self, question: str, prior_context: AnalysisContext, filters: Filters, catalog: Catalog
        ) -> AnalysisPlan:
            return AnalysisPlan(
                queries=[
                    QuerySpec(
                        operation="multi_metric",
                        group_by="uf",
                        metrics=["severe_injuries"],
                        rank_each=True,
                    )
                ],
                views=[PlannedView(query_index=0, type="grouped_bar_chart")],
            )

    class RankingService(DataService):
        def query(self, spec: QuerySpec, snapshot_id: str | None = None) -> Dataset:
            result = super().query(spec, snapshot_id)
            rows: list[dict[str, Scalar]] = [
                {"key": key, "label": label, "accidents": accidents, "severe_injuries": severe}
                for key, label, accidents, severe in zip(
                    ("MG", "RJ", "PR", "SC"),
                    ("MG", "RJ", "PR", "SC"),
                    (17647, 13711, 13681, 11500),
                    counts,
                    strict=True,
                )
            ]
            return result.model_copy(
                update={
                    "rows": rows,
                    "row_count": len(rows),
                    "metric_evidence": [
                        MetricEvidence(
                            metric="accidents",
                            definition="Ocorrências registradas",
                            coverage="partial",
                            total=90168,
                        ),
                        MetricEvidence(
                            metric="severe_injuries",
                            definition="Pessoas gravemente feridas",
                            coverage="none"
                            if all(count is None for count in counts)
                            else "partial",
                            total=None if counts[0] is None else 270,
                        ),
                    ],
                }
            )

    class UseFacts:
        calls = 0

        async def narrate(self, analysis: NarrationInput, timeout_seconds: float) -> Narration:
            self.calls += 1
            facts = analysis.facts
            key = next(key for key, value in facts.items() if pattern in value)
            keys = [key]
            if "três" in pattern:
                keys.append(next(key for key, value in facts.items() if "de 90.168" in value))
            for insight in analysis.insights:
                if len(set(keys).intersection(analysis.insights)) >= 2:
                    break
                if insight not in keys:
                    keys.append(insight)
            return Narration(text=".\n\n".join("{{" + key + "}}" for key in keys) + ".")

    narrator = UseFacts()
    app = create_app(
        settings_for(data_dir), RankingPlanner(), RankingService(data_dir), narrator=narrator
    )
    with TestClient(app) as client:
        session_id = client.post("/api/sessions").json()["id"]
        last = question(client, session_id, "Quais estados lideram em acidentes e feridos graves?")[
            -1
        ]
        assert last[0] == "completed", last
        result = AnalysisResponse.model_validate(last[1])
        assert expected in result.answer, result.answer
        if absent:
            assert absent not in result.answer
        assert narrator.calls == 1
        assert result.dashboard_actions[0].action == "add"
        assert result.dashboard_actions[0].widget.type == "grouped_bar_chart"
        assert (
            client.get(f"/api/sessions/{session_id}").json()["messages"][-1]["content"]
            == result.answer
        )


@pytest.mark.parametrize("failure", ["timeout", "unknown_reference", "unbound_number"])
def test_narrator_failure_keeps_valid_dashboard_and_persists_brief_answer(
    data_dir: Path, failure: str
) -> None:
    class BadNarrator:
        calls = 0
        budget = 0.0

        async def narrate(self, analysis: NarrationInput, timeout_seconds: float) -> Narration:
            self.calls += 1
            self.budget = timeout_seconds
            if failure == "timeout":
                await asyncio.sleep(12)
            if failure == "unbound_number":
                return Narration(text="999 acidentes em {{f2}}.")
            return Narration(text="O resultado foi {{f9999}}.")

    narrator = BadNarrator()
    with TestClient(
        create_app(settings_for(data_dir, 2), FixturePlanner(), narrator=narrator)
    ) as client:
        session_id = client.post("/api/sessions").json()["id"]
        stream = question(client, session_id)
        assert any(name == "stage" and data["stage"] == "narrate" for name, data in stream)
        name, response = stream[-1]
        assert name == "completed", stream
        result = AnalysisResponse.model_validate(response)
        assert result.status == "complete"
        assert result.answer == brief_answer(result.datasets)
        assert result.dashboard_actions
        assert narrator.calls == 1
        assert 0 < narrator.budget < 2
        stored = client.get(f"/api/sessions/{session_id}").json()
        assert stored["messages"][-1]["content"] == result.answer
        assert stored["latest_analysis"]["answer"] == result.answer


def test_recorte_resolves_active_filters_and_the_referenced_period(data_dir: Path) -> None:
    class PeriodPlanner:
        async def plan(
            self, question: str, prior_context: AnalysisContext, filters: Filters, catalog: Catalog
        ) -> AnalysisPlan:
            resume = question in ("retomar", "novo período")
            explicit = question == "novo período"
            return AnalysisPlan(
                reference_analysis_id=str(prior_context["analyses"][0]["analysis_id"])
                if resume
                else None,
                inherit_previous_period=not explicit,
                queries=[
                    QuerySpec(
                        operation="overview",
                        filters=Filters.model_validate(
                            {"start_date": "2025-01-01", "end_date": "2026-01-01"}
                        )
                        if explicit
                        else Filters(),
                    )
                ],
            )

    class PeriodNarrator:
        async def narrate(self, analysis: NarrationInput, timeout_seconds: float) -> Narration:
            assert analysis.queries[0]["period_ref"] == "f1"
            return Narration(text="Consultei o {{f1}}.\n\n{{f2}}.")

    with TestClient(
        create_app(settings_for(data_dir), PeriodPlanner(), narrator=PeriodNarrator())
    ) as client:
        session_id = client.post("/api/sessions").json()["id"]
        first = events(
            client.post(
                "/api/chat",
                json={
                    "session_id": session_id,
                    "request_id": "original",
                    "message": "total",
                    "filters": {
                        "start_date": "2024-01-01",
                        "end_date": "2025-01-01",
                        "ufs": ["MG"],
                    },
                },
            )
        )
        assert first[-1][0] == "completed", first
        assert "01/01/2024 a 01/01/2025" in first[-1][1]["answer"]
        assert first[-1][1]["datasets"][0]["query"]["filters"]["ufs"] == ["MG"]
        explicit = question(client, session_id, "novo período", "explicit")[-1][1]
        assert "01/01/2025 a 01/01/2026" in explicit["answer"]
        resumed = question(client, session_id, "retomar", "resume")[-1][1]
        assert "01/01/2024 a 01/01/2025" in resumed["answer"]


def test_monthly_views_split_selected_groups_into_charts_of_eight(data_dir: Path) -> None:
    states = ["MG", "RJ", "PR", "SC", "SP", "ES", "MT", "MS", "GO"]
    dataset = DataService(data_dir).query(
        QuerySpec(
            operation="cross_tab", group_by="uf", cross_by="month", filters=Filters(ufs=states)
        )
    )
    chart_widgets = make_widgets([dataset])
    widgets = [widget.model_dump() for widget in chart_widgets]
    assert [widget["type"] for widget in widgets] == ["multi_line_chart", "multi_line_chart"]
    assert [len(widget["series_keys"]) for widget in widgets] == [8, 1]
    assert {group for widget in widgets for group in widget["series_keys"]} == set(states)
    session = Session(
        id="test", title="test", datasets=[dataset], dashboard=Dashboard(widgets=chart_widgets)
    )
    assert dashboard_datasets(session, []) == [dataset]
    selected = dashboard_datasets(session, [chart_widgets[1].id])
    assert {row["key"] for row in selected[0].rows} == set(widgets[1]["series_keys"])
    assert {row["key"] for row in session.datasets[0].rows} == set(states)


def test_inspects_saved_panel_and_preserves_session(data_dir: Path) -> None:
    class PanelPlanner:
        async def plan(
            self, question: str, prior_context: AnalysisContext, filters: Filters, catalog: Catalog
        ) -> AnalysisPlan:
            match question:
                case "criar gráficos":
                    return AnalysisPlan(
                        queries=[
                            QuerySpec(operation="cross_tab", group_by="uf", cross_by="month"),
                            QuerySpec(operation="cross_tab", group_by="weekday", cross_by="hour"),
                            QuerySpec(
                                operation="cross_tab",
                                group_by="uf",
                                cross_by="month",
                                metric="accidents_with_severe",
                            ),
                        ],
                    )
                case "só o mapa de calor":
                    (widget,) = [
                        w for w in prior_context["dashboard_widgets"] if w["type"] == "heatmap"
                    ]
                    assert "rows" not in widget
                    return AnalysisPlan(
                        status="inspect_dashboard", dashboard_widget_ids=[str(widget["id"])]
                    )
                case "gráfico removido":
                    return AnalysisPlan(
                        status="inspect_dashboard", dashboard_widget_ids=["removed"]
                    )
                case _:
                    return AnalysisPlan(status="inspect_dashboard")

    class CountingService(DataService):
        calls = 0

        def query(self, spec: QuerySpec, snapshot_id: str | None = None) -> Dataset:
            self.calls += 1
            return super().query(spec, snapshot_id)

    class PanelNarrator:
        calls: list[int] = []

        async def narrate(self, analysis: NarrationInput, timeout_seconds: float) -> Narration:
            if not analysis.dashboard:
                raise TimeoutError
            self.calls.append(len(analysis.queries))
            if len(analysis.queries) == 3:
                raise TimeoutError  # Exercise the dashboard fallback across all three sources.
            first, second = analysis.insights[:2]
            return Narration(text=f"{{{{{first}}}}}.\n\n{{{{{second}}}}}.")

    service = CountingService(data_dir)
    narrator = PanelNarrator()
    with TestClient(
        create_app(settings_for(data_dir), PanelPlanner(), service, narrator=narrator)
    ) as client:
        session_id = client.post("/api/sessions").json()["id"]
        url = f"/api/sessions/{session_id}"
        initial = question(client, session_id, "O que mostra o painel?", "empty")[-1][1]
        assert initial["status"] == "insufficient_data" and "painel está vazio" in initial["answer"]
        assert narrator.calls == []
        response = question(client, session_id, "criar gráficos", "build")[-1][1]
        assert response["status"] == "complete"
        before = client.get(url).json()
        call_count = service.calls

        stream = question(client, session_id, "O que mostram esses três gráficos?", "charts")
        assert any(event == "stage" and payload["stage"] == "narrate" for event, payload in stream)
        after = AnalysisResponse.model_validate(stream[-1][1])
        assert after.status == "complete"
        assert after.datasets == after.dashboard_actions == []
        assert len(after.evidence) == 3
        assert len(after.answer.split("\n\n")) == 3
        assert "acidentes com feridos graves" in after.answer
        assert service.calls == call_count

        focused = question(client, session_id, "só o mapa de calor", "heatmap")[-1][1]
        assert len(focused["evidence"]) == 1 and focused["status"] == "complete"
        assert narrator.calls == [3, 1]
        assert service.calls == call_count
        stored = client.get(url).json()
        assert stored["dashboard"] == before["dashboard"]
        assert stored["active_filters"] == before["active_filters"]
        assert stored["datasets"] == before["datasets"]
        assert stored["messages"][-1]["content"] == focused["answer"]
        assert (
            question(client, session_id, "gráfico removido", "removed")[-1][1]["status"]
            == "clarification"
        )


def test_updates_only_the_donut_display_in_place(data_dir: Path) -> None:
    class DonutPlanner:
        async def plan(
            self, question: str, prior_context: AnalysisContext, filters: Filters, catalog: Catalog
        ) -> AnalysisPlan:
            if question == "criar painel":
                return AnalysisPlan(
                    queries=[QuerySpec(operation="ranking", group_by="uf")],
                    views=[
                        PlannedView(query_index=0, type="bar_chart"),
                        PlannedView(query_index=0, type="donut_chart"),
                    ],
                )
            if question == "adicionar rosca por tipo":
                return AnalysisPlan(
                    queries=[
                        QuerySpec(operation="distribution", group_by="accident_type", limit=1)
                    ],
                    views=[PlannedView(query_index=0, type="donut_chart")],
                    append_chart=True,
                )
            return AnalysisPlan(
                status="update_widget",
                donut_display="absolute" if question == "voltar às contagens" else "percent",
                dashboard_widget_ids=["removed"] if question == "gráfico removido" else [],
            )

    with TestClient(create_app(settings_for(data_dir), DonutPlanner())) as client:
        session_id = client.post("/api/sessions").json()["id"]
        url = f"/api/sessions/{session_id}"
        question(client, session_id, "criar painel", "create")
        question(client, session_id, "adicionar rosca por tipo", "append")
        before = client.get(url).json()
        dashboard = before["dashboard"]
        bar, earlier_donut, donut = dashboard["widgets"]
        dashboard["layouts"] = {"lg": [{"i": donut["id"], "x": 6, "y": 2, "w": 6, "h": 4}]}
        assert client.patch(f"{url}/dashboard", json=dashboard).status_code == 200

        stream = question(client, session_id, "atualize essa rosca para percentuais", "percent")
        assert not any(
            kind == "stage" and payload["stage"] in ("query", "narrate") for kind, payload in stream
        )
        response = stream[-1][1]
        updated = {**donut, "show_percentage": True}
        assert response["status"] == "complete"
        assert response["datasets"] == []
        assert response["dashboard_actions"] == [{"action": "update", "widget": updated}]
        saved = client.get(url).json()
        assert saved["dashboard"] == {**dashboard, "widgets": [bar, earlier_donut, updated]}
        assert saved["datasets"] == before["datasets"]
        assert saved["active_filters"] == before["active_filters"]

        original = question(client, session_id, "voltar às contagens", "absolute")[-1][1]
        assert original["dashboard_actions"] == [{"action": "update", "widget": donut}]
        stale = question(client, session_id, "gráfico removido", "missing")[-1][1]
        assert stale["status"] == "clarification" and stale["dashboard_actions"] == []
        assert client.get(url).json()["dashboard"] == dashboard


def test_replaces_or_requeries_a_chart_without_rebuilding_the_panel(data_dir: Path) -> None:
    class EditPlanner:
        async def plan(
            self, question: str, prior_context: AnalysisContext, filters: Filters, catalog: Catalog
        ) -> AnalysisPlan:
            if question in ("criar barras", "adicionar linha"):
                append = question == "adicionar linha"
                return AnalysisPlan(
                    queries=[
                        QuerySpec(
                            operation="timeseries" if append else "ranking",
                            group_by="month" if append else "uf",
                            filters=Filters(ufs=["SP" if append else "ES"]),
                        )
                    ],
                    views=[
                        PlannedView(query_index=0, type="line_chart" if append else "bar_chart")
                    ],
                    append_chart=append,
                )
            chart = next(w for w in prior_context["dashboard_widgets"] if w["type"] != "line_chart")
            target = [str(chart["id"])]
            if question == "trocar por mapa":
                return AnalysisPlan(
                    status="update_widget",
                    dashboard_widget_ids=target,
                    views=[PlannedView(query_index=0, type="map_choropleth")],
                )
            return AnalysisPlan(
                status="update_widget",
                dashboard_widget_ids=target,
                queries=[
                    QuerySpec(
                        operation="cross_tab",
                        group_by="weekday",
                        cross_by="hour",
                        filters=Filters(ufs=["SP"]) if question == "usar SP no mapa" else Filters(),
                    )
                ]
                if question != "tentar troca incompatível"
                else [],
                views=[PlannedView(query_index=0, type="heatmap")]
                if question != "usar SP no mapa"
                else [],
            )

    with TestClient(create_app(settings_for(data_dir), EditPlanner())) as client:
        session_id = client.post("/api/sessions").json()["id"]
        url = f"/api/sessions/{session_id}"
        question(client, session_id, "criar barras", "bar")
        question(client, session_id, "adicionar linha", "line")
        before = client.get(url).json()
        dashboard = before["dashboard"]
        bars, line = dashboard["widgets"]
        dashboard["layouts"] = {"lg": [{"i": bars["id"], "x": 2, "y": 4, "w": 5, "h": 3}]}
        assert client.patch(f"{url}/dashboard", json=dashboard).status_code == 200

        incompatible = question(client, session_id, "tentar troca incompatível", "invalid")[-1][1]
        assert incompatible["status"] == "clarification" and incompatible["dashboard_actions"] == []
        assert client.get(url).json()["dashboard"] == dashboard

        map_response = question(client, session_id, "trocar por mapa", "map")[-1][1]
        assert map_response["datasets"] == []
        (action,) = map_response["dashboard_actions"]
        assert action["action"] == "update" and action["widget"]["type"] == "map_choropleth"
        assert action["widget"]["id"] == bars["id"]
        assert action["widget"]["dataset_id"] == bars["dataset_id"]

        heatmap = question(client, session_id, "trocar por mapa de calor", "heatmap")[-1][1]
        (action,) = heatmap["dashboard_actions"]
        assert action["action"] == "update" and action["widget"]["type"] == "heatmap"
        assert action["widget"]["id"] == bars["id"]
        assert heatmap["datasets"][0]["query"]["filters"]["ufs"] == ["ES"]
        assert before["active_filters"]["ufs"] == ["SP"]
        after = client.get(url).json()
        assert after["active_filters"] == before["active_filters"]
        assert after["dashboard"]["widgets"] == [action["widget"], line]
        assert after["dashboard"]["layouts"] == dashboard["layouts"]

        adjusted = question(client, session_id, "usar SP no mapa", "scope")[-1][1]
        (action,) = adjusted["dashboard_actions"]
        assert action["action"] == "update" and action["widget"]["type"] == "heatmap"
        assert action["widget"]["id"] == bars["id"]
        assert adjusted["datasets"][0]["query"]["filters"]["ufs"] == ["SP"]
