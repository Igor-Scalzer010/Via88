"""Transactional local sessions, immutable query results and request deduplication."""

import json
import sqlite3
from pathlib import Path
from typing import TypedDict
from uuid import uuid4

from road_safety.contracts import (
    AnalysisResponse,
    ChatMessage,
    Cohort,
    Dashboard,
    Dataset,
    Filters,
    MetricWidget,
    MultiChartWidget,
    QuerySpec,
    Session,
    SessionSummary,
    Widget,
    check_view_query,
)


class AnalysisContext(TypedDict, total=False):
    snapshot_id: str
    filters: dict[str, object]
    cohort: dict[str, object] | None
    previous_queries: list[dict[str, object]]
    messages: list[dict[str, str]]
    dashboard_widgets: list[dict[str, object]]
    analyses: list[dict[str, object]]
    latest_widget_ids: list[str]


class RequestConflict(ValueError):
    """A request id was reused for different input."""


def parse_context(value: object) -> AnalysisContext:
    """Validate persisted JSON before treating it as conversational query context."""
    if not isinstance(value, dict):
        raise ValueError("Contexto de investigação inválido.")
    result: AnalysisContext = {}
    snapshot = value.get("snapshot_id")
    if isinstance(snapshot, str):
        result["snapshot_id"] = snapshot
    if "filters" in value:
        result["filters"] = Filters.model_validate(value["filters"]).model_dump(mode="json")
    if "cohort" in value:
        cohort = value["cohort"]
        result["cohort"] = Cohort.model_validate(cohort).model_dump(mode="json") if cohort else None
    queries = value.get("previous_queries", [])
    if not isinstance(queries, list):
        raise ValueError("Consultas anteriores inválidas.")
    result["previous_queries"] = [
        QuerySpec.model_validate(item).model_dump(mode="json") for item in queries
    ]
    history = value.get("analyses", [])
    if not isinstance(history, list) or any(not isinstance(item, dict) for item in history):
        raise ValueError("Histórico de análises inválido.")
    result["analyses"] = history[-12:]
    widget_ids = value.get("latest_widget_ids")
    if isinstance(widget_ids, list) and all(isinstance(item, str) for item in widget_ids):
        result["latest_widget_ids"] = widget_ids
    return result


def changed_widget_ids(response: AnalysisResponse) -> list[str]:
    return [action.widget.id for action in response.dashboard_actions if action.action != "remove"]


def is_vehicle_breakdown(dataset: Dataset) -> bool:
    """Vehicle groups can overlap within an accident and never form a partition."""
    return dataset.query.group_by == "vehicle_type" and dataset.query.operation != "overview"


def validate_widget(widget: Widget, dataset: Dataset) -> None:
    check_view_query(widget.type, dataset.query)
    if is_vehicle_breakdown(dataset) and widget.type in ("metric", "donut_chart"):
        raise ValueError(
            "Categorias de veículos podem compartilhar a mesma ocorrência. "
            "Use barras para representar esses grupos."
        )
    columns = {column.key: column for column in dataset.columns}
    numeric_fields: set[str]
    if isinstance(widget, MultiChartWidget):
        text_fields = {"key", "label"}
        if dataset.query.operation == "multi_metric":
            numeric_fields = {dataset.query.metric, *dataset.query.metrics}
        else:
            text_fields.update(("series_key", "series_label"))
            numeric_fields = {"value"}
        if any(
            field not in columns
            or columns[field].data_type != "string"
            or any(not isinstance(row.get(field), str) for row in dataset.rows)
            for field in text_fields
        ):
            raise ValueError("O gráfico exige chaves e rótulos válidos.")
        indexes = [(row["key"], row.get("series_key")) for row in dataset.rows]
        if len(indexes) != len(set(indexes)):
            raise ValueError("O gráfico contém grupos duplicados.")
        if set(widget.series_keys) - {row["key"] for row in dataset.rows}:
            raise ValueError("O gráfico referencia uma série desconhecida.")
        if widget.type == "heatmap" and set(indexes) != {
            (str(day), f"{hour:02}") for day in range(1, 8) for hour in range(24)
        }:
            raise ValueError("O mapa de calor exige todas as combinações de dia e hora.")
    elif isinstance(widget, MetricWidget):
        numeric_fields = {widget.field}
    else:
        if widget.x_field not in columns:
            raise ValueError("O widget referencia uma coluna desconhecida.")
        numeric_fields = {widget.y_field}
    if any(
        field not in columns
        or columns[field].data_type != "number"
        or any(
            field not in row or (row[field] is not None and type(row[field]) not in (int, float))
            for row in dataset.rows
        )
        for field in numeric_fields
    ):
        raise ValueError("A visualização exige uma coluna numérica válida.")


def validate_dashboard(dashboard: Dashboard, datasets: list[Dataset]) -> None:
    """Check references and renderer capabilities before any dashboard mutation."""
    by_id = {dataset.id: dataset for dataset in datasets}
    ids = [widget.id for widget in dashboard.widgets]
    if len(ids) != len(set(ids)):
        raise ValueError("IDs de widgets devem ser únicos.")
    if not set(dashboard.pinned_widget_ids).issubset(ids):
        raise ValueError("Um widget fixado não existe no painel.")
    for widget in dashboard.widgets:
        dataset = by_id.get(widget.dataset_id)
        if dataset is None:
            raise ValueError("O widget referencia um dataset desconhecido.")
        validate_widget(widget, dataset)
    for layout in dashboard.layouts.values():
        if len({item.i for item in layout}) != len(layout):
            raise ValueError("IDs de layout duplicados.")
        if any(item.i not in ids or item.x + item.w > 12 for item in layout):
            raise ValueError("Layout inválido para este painel.")


class Storage:
    """Use short SQLite transactions; never keep a connection across model calls."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self._connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL, context TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS datasets (
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS responses (
                    session_id TEXT NOT NULL, request_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (session_id, request_id)
                );
            """)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def create_session(self) -> Session:
        session = Session(id=uuid4().hex, title="Nova investigação")
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO sessions VALUES (?, ?, ?)",
                (session.id, session.model_dump_json(), "{}"),
            )
        return session

    def list_sessions(self) -> list[SessionSummary]:
        with self._connect() as connection:
            rows = connection.execute("SELECT payload FROM sessions ORDER BY rowid DESC").fetchall()
        return [
            SessionSummary(id=session.id, title=session.title)
            for (payload,) in rows
            if (session := Session.model_validate_json(payload))
        ]

    def get_session(self, session_id: str) -> Session:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM sessions WHERE id=?", (session_id,)
            ).fetchone()
        if row is None:
            raise KeyError(session_id)
        return Session.model_validate_json(row[0])

    def context(self, session_id: str) -> AnalysisContext:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT context FROM sessions WHERE id=?", (session_id,)
            ).fetchone()
            if row is None:
                raise KeyError(session_id)
            context = parse_context(json.loads(row[0]))
            if "latest_widget_ids" not in context:
                # Older sessions may have chat responses after the last chart change.
                row = connection.execute(
                    """
                    SELECT payload FROM responses
                    WHERE session_id=? AND EXISTS (
                        SELECT 1 FROM json_each(payload, '$.dashboard_actions')
                        WHERE json_extract(value, '$.action') IN ('add', 'update')
                    )
                    ORDER BY rowid DESC LIMIT 1
                    """,
                    (session_id,),
                ).fetchone()
                context["latest_widget_ids"] = (
                    changed_widget_ids(AnalysisResponse.model_validate_json(row[0])) if row else []
                )
        return context

    def replay(self, session_id: str, request_id: str, fingerprint: str) -> AnalysisResponse | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT fingerprint,payload FROM responses WHERE session_id=? AND request_id=?",
                (session_id, request_id),
            ).fetchone()
        if row is None:
            return None
        if row[0] != fingerprint:
            raise RequestConflict("request_id já utilizado com outra pergunta ou filtros.")
        return AnalysisResponse.model_validate_json(row[1])

    def patch_dashboard(self, session_id: str, dashboard: Dashboard) -> Dashboard:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT payload FROM sessions WHERE id=?", (session_id,)
            ).fetchone()
            if row is None:
                raise KeyError(session_id)
            session = Session.model_validate_json(row[0])
            validate_dashboard(dashboard, session.datasets)
            session.dashboard = dashboard
            connection.execute(
                "UPDATE sessions SET payload=? WHERE id=?", (session.model_dump_json(), session_id)
            )
        return dashboard

    def commit(
        self,
        response: AnalysisResponse,
        context: AnalysisContext,
        fingerprint: str,
        question: str | None = None,
        *,
        refresh_dashboard: bool = False,
    ) -> AnalysisResponse:
        """Atomically save a response and apply its dashboard actions."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT fingerprint,payload FROM responses WHERE session_id=? AND request_id=?",
                (response.session_id, response.request_id),
            ).fetchone()
            if previous:
                if previous[0] != fingerprint:
                    raise RequestConflict("request_id já utilizado com outro conteúdo.")
                return AnalysisResponse.model_validate_json(previous[1])
            row = connection.execute(
                "SELECT payload FROM sessions WHERE id=?", (response.session_id,)
            ).fetchone()
            if row is None:
                raise KeyError(response.session_id)
            session = Session.model_validate_json(row[0])
            datasets = {dataset.id: dataset for dataset in session.datasets}
            for dataset in response.datasets:
                previous_dataset = connection.execute(
                    "SELECT payload FROM datasets WHERE id=?", (dataset.id,)
                ).fetchone()
                payload = dataset.model_dump_json()
                if previous_dataset and previous_dataset[0] != payload:
                    raise ValueError("Um dataset imutável não pode ser sobrescrito.")
                connection.execute(
                    "INSERT OR IGNORE INTO datasets VALUES (?,?,?)",
                    (dataset.id, response.session_id, payload),
                )
                datasets[dataset.id] = dataset
            widgets = {widget.id: widget for widget in session.dashboard.widgets}
            pinned = set(session.dashboard.pinned_widget_ids)
            for action in response.dashboard_actions:
                target_id = action.widget_id if action.action == "remove" else action.widget.id
                if target_id in pinned and not (refresh_dashboard and action.action == "update"):
                    raise ValueError("O agente não pode alterar widgets fixados.")
                if action.action == "update" and target_id not in widgets:
                    raise ValueError("O gráfico a ser atualizado não está no painel.")
                if action.action == "remove":
                    widgets.pop(target_id, None)
                else:
                    widgets[target_id] = action.widget
            dashboard = session.dashboard.model_copy(update={"widgets": list(widgets.values())})
            dashboard.layouts = {
                key: [item for item in items if item.i in widgets]
                for key, items in dashboard.layouts.items()
            }
            session.datasets = list(datasets.values())
            validate_dashboard(dashboard, session.datasets)
            session.dashboard = dashboard
            session.latest_analysis = response
            if not refresh_dashboard and (changed := changed_widget_ids(response)):
                context["latest_widget_ids"] = changed
            if question is None and response.status == "complete" and context.get("filters"):
                session.active_filters = Filters.model_validate(context["filters"])
            if question is not None:
                session.messages.extend(
                    [
                        ChatMessage(
                            id=f"{response.analysis_id}_user", role="user", content=question
                        ),
                        ChatMessage(
                            id=f"{response.analysis_id}_assistant",
                            role="assistant",
                            content=response.answer,
                            analysis_id=response.analysis_id,
                        ),
                    ]
                )
                if len(session.messages) == 2:
                    session.title = question[:80]
            connection.execute(
                "UPDATE sessions SET payload=?,context=? WHERE id=?",
                (session.model_dump_json(), json.dumps(context), session.id),
            )
            connection.execute(
                "INSERT INTO responses VALUES (?,?,?,?)",
                (session.id, response.request_id, fingerprint, response.model_dump_json()),
            )
        return response
