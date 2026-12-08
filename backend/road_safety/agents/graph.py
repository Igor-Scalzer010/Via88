"""Deterministic evidence handling around an explicit, persisted analytical graph."""

import asyncio
import logging
from collections.abc import AsyncIterator
from itertools import batched
from typing import Literal, TypedDict
from uuid import uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from road_safety.agents.dashboard import (
    dashboard_datasets,
    dashboard_widget,
    describe_dashboard,
    has_donut_percentage,
)
from road_safety.agents.narrator import (
    InvalidNarration,
    Narrator,
    brief_answer,
    build_narration,
    insight_answer,
    resolve_narration,
)
from road_safety.agents.planner import AnalysisPlan, PlannedView, Planner
from road_safety.contracts import (
    AnalysisResponse,
    Catalog,
    ChartWidget,
    ChatRequest,
    Cohort,
    Dataset,
    Filters,
    MapWidget,
    MetricWidget,
    MultiChartWidget,
    RemoveAction,
    Session,
    StageEvent,
    UpsertAction,
    ViewType,
    Widget,
    check_view_query,
)
from road_safety.data.service import DataService
from road_safety.storage import (
    AnalysisContext,
    is_vehicle_breakdown,
    validate_dashboard,
    validate_widget,
)
from road_safety.tools.accidents import build_query_tool


class GraphState(TypedDict):
    request: dict[str, object]
    run_id: str
    deadline: float | None
    session: dict[str, object]
    prior_context: AnalysisContext
    next_context: AnalysisContext
    catalog: dict[str, object]
    filters: dict[str, object]
    plan: dict[str, object] | None
    datasets: list[dict[str, object]]
    response: dict[str, object] | None


type DashboardGraph = CompiledStateGraph[GraphState, None, GraphState, GraphState]
LOGGER = logging.getLogger(__name__)
DIMENSION_LABELS = {
    "road": "rodovia",
    "road_uf": "rodovia / UF",
    "segment_10km": "faixa de 10 km",
    "uf": "UF",
    "concession": "concessionária",
    "accident_type": "tipo de acidente",
    "direction": "sentido",
    "track_type": "tipo de pista",
    "month": "mês",
    "year": "ano",
    "weekday": "dia da semana",
    "hour": "hora",
    "vehicle_type": "veículo",
}


def emit(state: GraphState, stage: str, label: str) -> None:
    get_stream_writer()(StageEvent(run_id=state["run_id"], stage=stage, label=label).model_dump())


def has_values(dataset: Dataset) -> bool:
    query = dataset.query
    fields = (query.metric, *query.metrics) if query.operation == "multi_metric" else ("value",)
    return any(type(row.get(field)) in (int, float) for row in dataset.rows for field in fields)


def default_views(dataset: Dataset) -> list[ViewType]:
    query = dataset.query
    if query.operation == "cross_tab":
        if query.cross_by == "hour":
            return ["heatmap"]
        if query.cross_by == "accident_type":
            return ["stacked_bar_chart"]
        return ["multi_line_chart"]
    if query.operation == "multi_metric":
        if "known_victims" in query.metrics:
            return ["scatter_chart"]
        return ["grouped_bar_chart"]
    match query.operation:
        case "overview":
            return ["metric"]
        case "timeseries":
            return ["line_chart"]
        case "distribution":
            return ["bar_chart" if is_vehicle_breakdown(dataset) else "donut_chart"]
        case _:
            return ["bar_chart"] if is_vehicle_breakdown(dataset) else ["metric", "bar_chart"]


def widget_title(view: ViewType, dataset: Dataset) -> str:
    query = dataset.query
    dimension = DIMENSION_LABELS[query.group_by]
    if view in ("grouped_bar_chart", "scatter_chart"):
        labels = {column.key: column.label for column in dataset.columns}
        measures = [
            labels.get(metric, metric)
            for metric in (query.metric, *query.metrics)
            if metric != "known_victims"
        ]
        title = " e ".join(measures)
        return f"{title} por {dimension}"
    if view == "heatmap":
        return "Acidentes por dia da semana e hora"
    if view == "stacked_bar_chart":
        return f"Acidentes por tipo e {dimension}"
    if view == "multi_line_chart":
        return f"Evolução mensal de {dataset.title.lower()} por {dimension}"
    if query.operation == "overview":
        return dataset.title
    return f"{dataset.title} por {dimension}"


def make_widgets(datasets: list[Dataset], views: list[PlannedView] | None = None) -> list[Widget]:
    """Translate planned visuals and split time series into readable panels."""
    if not views:
        views = [
            PlannedView(query_index=index, type=kind)
            for index, dataset in enumerate(datasets)
            for kind in default_views(dataset)
        ]
    widgets: list[Widget] = []
    for view in views:
        if view.query_index >= len(datasets):
            raise ValueError("Visualização referencia uma consulta inexistente.")
        dataset = datasets[view.query_index]
        query = dataset.query
        widget_type = view.type
        check_view_query(widget_type, query)
        if not has_values(dataset):
            continue
        if widget_type == "scatter_chart" and not any(
            type(row.get(query.metric)) in (int, float)
            and type(row.get(query.metrics[0])) in (int, float)
            for row in dataset.rows
        ):
            continue
        if widget_type == "donut_chart" and is_vehicle_breakdown(dataset):
            widget_type = "bar_chart"
        title = widget_title(widget_type, dataset)
        description = (
            f"{dataset.evidence.definition} Período "
            f"[{dataset.evidence.start_date}, {dataset.evidence.end_date})."
        )
        if is_vehicle_breakdown(dataset):
            description += (
                " Categorias de veículos podem compartilhar a mesma ocorrência; "
                "não representam partes de um total."
            )
        common = {
            "id": f"w_{uuid4().hex}",
            "title": title,
            "dataset_id": dataset.id,
            "description": description,
        }
        match widget_type:
            case "metric":
                if is_vehicle_breakdown(dataset):
                    raise ValueError(
                        "Categorias de veículos se sobrepõem; não podem ser somadas em um card."
                    )
                if query.operation != "overview":
                    common["title"] = (
                        f"{dataset.title} — soma dos {len(dataset.rows)} grupos exibidos"
                    )
                widgets.append(MetricWidget(type="metric", **common))
            case "map_choropleth":
                widgets.append(MapWidget(type="map_choropleth", **common))
            case "multi_line_chart":
                keys = list(dict.fromkeys(str(row["key"]) for row in dataset.rows))
                groups = list(batched(keys, 8))
                for index, group in enumerate(groups, start=1):
                    widgets.append(
                        MultiChartWidget(
                            type=widget_type,
                            series_keys=list(group),
                            id=f"w_{uuid4().hex}",
                            title=title if len(groups) == 1 else f"{title} ({index}/{len(groups)})",
                            dataset_id=dataset.id,
                            description=description,
                        )
                    )
            case "heatmap" | "grouped_bar_chart" | "stacked_bar_chart" | "scatter_chart":
                widgets.append(MultiChartWidget(type=widget_type, **common))
            case _:
                widgets.append(ChartWidget(type=widget_type, **common))
    return widgets


def replacement_actions(
    session: Session, widgets: list[Widget]
) -> list[RemoveAction | UpsertAction]:
    pinned = set(session.dashboard.pinned_widget_ids)
    return [
        RemoveAction(action="remove", widget_id=widget.id)
        for widget in session.dashboard.widgets
        if widget.id not in pinned
    ] + [UpsertAction(action="add", widget=widget) for widget in widgets]


def edited_widget(target: Widget, dataset: Dataset, plan: AnalysisPlan) -> Widget:
    """Build exactly one new presentation for the existing dashboard position."""
    updated = target
    if plan.queries or plan.views:
        views = plan.views or [PlannedView(query_index=0, type=target.type)]
        if views[0].type == "donut_chart" and is_vehicle_breakdown(dataset):
            raise ValueError("Categorias de veículos se sobrepõem. Use um gráfico de barras.")
        widgets = make_widgets([dataset], views)
        if len(widgets) != 1:
            raise ValueError("O recorte precisa caber em um único gráfico para fazer essa troca.")
        updated = widgets[0].model_copy(update={"id": target.id})

    if isinstance(updated, ChartWidget) and updated.type == "donut_chart":
        already_percent = isinstance(target, ChartWidget) and target.show_percentage
        show_percentage = (
            already_percent if plan.donut_display is None else plan.donut_display == "percent"
        )
        if show_percentage and not has_donut_percentage(updated, dataset):
            raise ValueError("O gráfico não tem um total verificável para exibir percentuais.")
        updated = updated.model_copy(update={"show_percentage": show_percentage})
    elif plan.donut_display is not None:
        raise ValueError("Selecione um gráfico de rosca para alterar esse formato de exibição.")

    validate_widget(updated, dataset)
    return updated


def build_graph(
    planner: Planner,
    service: DataService,
    checkpointer: BaseCheckpointSaver[str],
    narrator: Narrator | None = None,
) -> DashboardGraph:
    """Compile the persisted workflow; only validated plans can reach data tools."""

    async def interpret(state: GraphState) -> dict[str, object]:
        emit(state, "interpret", "Interpretando a pergunta")
        request = ChatRequest.model_validate(state["request"])
        session = Session.model_validate(state["session"])
        planning_context: AnalysisContext = {
            **state["prior_context"],
            "messages": [
                {"role": message.role, "content": message.content[:3000]}
                for message in session.messages[-12:]
            ],
            "dashboard_widgets": describe_dashboard(session),
        }
        plan = await planner.plan(
            request.message,
            planning_context,
            Filters.model_validate(state["filters"]),
            Catalog.model_validate(state["catalog"]),
        )
        return {"plan": AnalysisPlan.model_validate(plan).model_dump(mode="json")}

    def validate_plan(state: GraphState) -> dict[str, object]:
        emit(state, "validate", "Validando o plano de análise")
        plan = AnalysisPlan.model_validate(state["plan"])
        if plan.status == "inspect_dashboard":
            session = Session.model_validate(state["session"])
            current_ids = {widget.id for widget in session.dashboard.widgets}
            if set(plan.dashboard_widget_ids) - current_ids:
                plan = AnalysisPlan(
                    status="clarification",
                    clarification="Quais gráficos do painel atual você quer analisar?",
                )
            return {"plan": plan.model_dump(mode="json")}
        editing = plan.status == "update_widget"
        base = Filters.model_validate(state["filters"])
        if editing:
            session = Session.model_validate(state["session"])
            widget = dashboard_widget(
                session,
                plan.dashboard_widget_ids,
                donut_only=bool(plan.donut_display and not plan.views),
            )
            if widget is None or widget.id in session.dashboard.pinned_widget_ids:
                clarification = (
                    "Qual gráfico do painel você quer atualizar?"
                    if widget is None
                    else "Desafixe o gráfico para poder atualizá-lo."
                )
                return {
                    "plan": AnalysisPlan(
                        status="clarification", clarification=clarification
                    ).model_dump(mode="json")
                }
            plan.dashboard_widget_ids = [widget.id]
            query = next(item.query for item in session.datasets if item.id == widget.dataset_id)
            base = query.filters
            if isinstance(widget, MultiChartWidget) and widget.series_keys:
                field = "ufs" if query.group_by == "uf" else "roads"
                base = base.model_copy(update={field: widget.series_keys})
        prior: dict[str, object] = dict(state["prior_context"])
        if plan.reference_analysis_id:
            prior = next(
                (
                    item
                    for item in state["prior_context"].get("analyses", [])
                    if item.get("analysis_id") == plan.reference_analysis_id
                ),
                {},
            )
        if (plan.reference_analysis_id and not prior) or (
            plan.use_previous_cohort and not prior.get("cohort")
        ):
            plan = AnalysisPlan(
                status="clarification",
                clarification="Qual análise ou grupo anterior você quer retomar?",
            )
        continuation = plan.use_previous_cohort or plan.reference_analysis_id is not None
        previous = Filters.model_validate(prior.get("filters", {}))
        defaults = Filters().model_dump(mode="json")
        for query in plan.queries:
            chosen = query.filters.model_dump(mode="json")
            merged = (previous if continuation else base).model_dump(mode="json")
            merged.update(
                {field: value for field, value in chosen.items() if value != defaults[field]}
            )
            if (continuation or editing) and plan.inherit_previous_period:
                inherited = previous if continuation else base
                merged["start_date"] = inherited.start_date
                merged["end_date"] = inherited.end_date
            for field in plan.clear_filters:
                merged[field] = defaults[field]
            query.filters = Filters.model_validate(merged)
            if plan.use_previous_cohort:
                query.cohort = Cohort.model_validate(prior["cohort"])
        return {"plan": plan.model_dump(mode="json")}

    async def execute(state: GraphState) -> dict[str, object]:
        plan = AnalysisPlan.model_validate(state["plan"])
        if plan.status == "inspect_dashboard":
            emit(state, "query", "Recuperando os dados dos gráficos do painel")
            session = Session.model_validate(state["session"])
            results = dashboard_datasets(session, plan.dashboard_widget_ids)
            return {"datasets": [dataset.model_dump(mode="json") for dataset in results]}

        emit(state, "query", "Consultando os dados da ANTT")
        catalog = Catalog.model_validate(state["catalog"])
        if not catalog.snapshot_id:
            return {"datasets": []}
        query_tool = build_query_tool(service, catalog.snapshot_id)
        datasets: list[dict[str, object]] = []
        for query in plan.queries:
            result = await asyncio.to_thread(query_tool.invoke, {"spec": query})
            dataset = Dataset.model_validate(result)
            datasets.append(dataset.model_dump(mode="json"))
        return {"datasets": datasets}

    def prepare(state: GraphState) -> dict[str, object]:
        emit(state, "analyze", "Conferindo evidências e preparando visualizações")
        request = ChatRequest.model_validate(state["request"])
        plan = AnalysisPlan.model_validate(state["plan"])
        session = Session.model_validate(state["session"])
        query_datasets = [Dataset.model_validate(value) for value in state["datasets"]]
        # Views address original query positions; wire results are unique immutable datasets.
        by_id: dict[str, Dataset] = {}
        for dataset in query_datasets:
            existing = by_id.get(dataset.id)
            if existing is not None and existing.model_dump() != dataset.model_dump():
                raise ValueError("Consultas produziram o mesmo ID com datasets divergentes.")
            by_id.setdefault(dataset.id, dataset)
        datasets = list(by_id.values())
        catalog = Catalog.model_validate(state["catalog"])
        context = state["prior_context"].copy()
        status: Literal["complete", "clarification", "insufficient_data"] = "complete"
        actions: list[RemoveAction | UpsertAction] = []
        inspecting = plan.status == "inspect_dashboard"
        editing = plan.status == "update_widget"
        if editing:
            target = next(
                widget
                for widget in session.dashboard.widgets
                if widget.id == plan.dashboard_widget_ids[0]
            )
            if not plan.queries:
                datasets = [item for item in session.datasets if item.id == target.dataset_id]
            if not any(has_values(dataset) for dataset in datasets):
                status = "insufficient_data"
                answer = "O recorte não tem valores suficientes para atualizar esse gráfico."
            else:
                try:
                    updated = edited_widget(target, datasets[0], plan)
                except ValueError as error:
                    status = "clarification"
                    answer = str(error)
                else:
                    actions = [UpsertAction(action="update", widget=updated)]
                    answer = "Atualizei o gráfico no painel."
                    if plan.donut_display is not None:
                        answer = (
                            "Atualizei a rosca para exibir percentuais sobre o total do recorte."
                            if plan.donut_display == "percent"
                            else "Atualizei a rosca para exibir os valores absolutos."
                        )
        elif inspecting:
            answer = ""
            if not any(has_values(dataset) for dataset in datasets):
                status = "insufficient_data"
                answer = (
                    "Os gráficos selecionados não têm valores suficientes para análise."
                    if datasets
                    else "O painel está vazio. Adicione um gráfico para que eu possa analisá-lo."
                )
        elif plan.status in ("clarification", "insufficient_data"):
            status = plan.status
            answer = (
                plan.clarification
                or "Não há evidências suficientes para responder a essa pergunta com esta base."
            )
        elif not any(has_values(dataset) for dataset in datasets):
            status = "insufficient_data"
            answer = brief_answer(datasets)
        else:
            emit(state, "visualize", "Preparando gráficos")
            widgets = make_widgets(query_datasets, plan.views)
            if plan.append_chart and len(widgets) != 1:
                response = AnalysisResponse(
                    session_id=request.session_id,
                    request_id=request.request_id,
                    run_id=state["run_id"],
                    analysis_id=f"analysis_{uuid4().hex}",
                    snapshot_id=catalog.snapshot_id,
                    status="clarification" if widgets else "insufficient_data",
                    answer="Selecione até oito estados ou rodovias para adicionar um único gráfico."
                    if widgets
                    else "O recorte não tem valores suficientes para adicionar esse gráfico.",
                    datasets=datasets,
                    evidence=[dataset.evidence for dataset in datasets],
                )
                return {"response": response.model_dump(mode="json"), "next_context": context}
            if plan.append_chart:
                actions = [UpsertAction(action="add", widget=widgets[0])]
                dashboard = session.dashboard.model_copy(
                    update={"widgets": [*session.dashboard.widgets, *widgets]}
                )
                answer = "Adicionei o gráfico ao painel."
            else:
                actions = replacement_actions(session, widgets) if widgets else []
                pinned = set(session.dashboard.pinned_widget_ids)
                dashboard = session.dashboard.model_copy(
                    update={
                        "widgets": [
                            widget for widget in session.dashboard.widgets if widget.id in pinned
                        ]
                        + widgets,
                        "layouts": {},
                    }
                )
                answer = ""
            validate_dashboard(dashboard, session.datasets + datasets)
            # The client uses the primary result's effective filters after a successful run.
            datasets.sort(key=has_values, reverse=True)
            primary = datasets[0]
            keys = list(
                dict.fromkeys(str(row["key"]) for row in primary.rows if row.get("key") is not None)
            )
            cohort = primary.query.cohort
            if 1 <= len(keys) <= 100 and primary.query.operation in (
                "ranking",
                "distribution",
                "multi_metric",
            ):
                cohort = Cohort(dimension=primary.query.group_by, keys=keys)
            context.update(
                {
                    "snapshot_id": primary.snapshot_id,
                    "filters": primary.query.filters.model_dump(mode="json"),
                    "cohort": cohort.model_dump(mode="json") if cohort else None,
                    "previous_queries": [
                        dataset.query.model_dump(mode="json") for dataset in datasets
                    ],
                }
            )
        response = AnalysisResponse(
            session_id=request.session_id,
            request_id=request.request_id,
            run_id=state["run_id"],
            analysis_id=f"analysis_{uuid4().hex}",
            snapshot_id=catalog.snapshot_id,
            status=status,
            answer=answer,
            datasets=[]
            if inspecting or (editing and (not plan.queries or not actions))
            else datasets,
            dashboard_actions=actions,
            evidence=[dataset.evidence for dataset in datasets],
            suggestions=[
                "Mostre a evolução mensal desses resultados",
                "Compare acidentes e vítimas graves",
            ],
        )
        if status == "complete" and plan.status == "query":
            context["analyses"] = (
                context.get("analyses", [])
                + [
                    {
                        "analysis_id": response.analysis_id,
                        "question": request.message,
                        "filters": context.get("filters", {}),
                        "cohort": context.get("cohort"),
                        "queries": context.get("previous_queries", []),
                    }
                ]
            )[-12:]
        return {"response": response.model_dump(mode="json"), "next_context": context}

    async def narrate(state: GraphState) -> dict[str, object]:
        response = AnalysisResponse.model_validate(state["response"])
        plan = AnalysisPlan.model_validate(state["plan"])
        if (
            response.status == "complete"
            and plan.status in ("query", "inspect_dashboard")
            and not plan.append_chart
        ):
            request = ChatRequest.model_validate(state["request"])
            inspecting = plan.status == "inspect_dashboard"
            datasets = (
                [Dataset.model_validate(value) for value in state["datasets"]]
                if inspecting
                else response.datasets
            )
            analysis = build_narration(request.message, datasets, dashboard=inspecting)
            response.answer = insight_answer(analysis)
            deadline = state["deadline"]
            # Leave a little time to finalize the graph and deliver the validated charts.
            timeout = (
                10.0
                if deadline is None
                else min(10.0, deadline - asyncio.get_running_loop().time() - 0.2)
            )
            if narrator and timeout > 0:
                emit(state, "narrate", "Sintetizando os resultados")
                try:
                    async with asyncio.timeout(timeout):
                        synthesis = await narrator.narrate(analysis, timeout)
                    response.answer = resolve_narration(synthesis, analysis)
                except InvalidNarration as error:
                    LOGGER.info(
                        "Narrator fallback run_id=%s reason=%s", state["run_id"], error.reason
                    )
                except Exception as error:
                    LOGGER.info(
                        "Narrator fallback run_id=%s reason=%s",
                        state["run_id"],
                        type(error).__name__,
                    )
            else:
                LOGGER.info(
                    "Narrator fallback run_id=%s reason=%s",
                    state["run_id"],
                    "no_time_remaining" if narrator else "unavailable",
                )
        return {"response": response.model_dump(mode="json"), "next_context": state["next_context"]}

    builder = StateGraph(GraphState)
    builder.add_node("interpret", interpret)
    builder.add_node("validate_plan", validate_plan)
    builder.add_node("execute_tools", execute)
    builder.add_node("prepare", prepare)
    builder.add_node("narrate", narrate)
    builder.add_edge(START, "interpret")
    builder.add_edge("interpret", "validate_plan")
    builder.add_conditional_edges(
        "validate_plan",
        lambda state: (
            "query"
            if (plan := AnalysisPlan.model_validate(state["plan"])).status
            in ("query", "inspect_dashboard")
            or (plan.status == "update_widget" and plan.queries)
            else "prepare"
        ),
        {"query": "execute_tools", "prepare": "prepare"},
    )
    builder.add_edge("execute_tools", "prepare")
    builder.add_edge("prepare", "narrate")
    builder.add_edge("narrate", END)
    return builder.compile(checkpointer=checkpointer)


async def stream_analysis(
    graph: DashboardGraph,
    request: ChatRequest,
    session: Session,
    context: AnalysisContext,
    catalog: Catalog,
    filters: Filters,
    run_id: str,
    deadline: float | None = None,
) -> AsyncIterator[tuple[str, dict[str, object]]]:
    """Reset transient fields on every turn; only the last successful context survives."""
    initial: GraphState = {
        "request": request.model_dump(mode="json"),
        "run_id": run_id,
        "deadline": deadline,
        "session": session.model_dump(mode="json"),
        "prior_context": context,
        "next_context": context,
        "catalog": catalog.model_dump(mode="json"),
        "filters": filters.model_dump(mode="json"),
        "plan": None,
        "datasets": [],
        "response": None,
    }
    async for part in graph.astream(
        initial,
        config={"configurable": {"thread_id": request.session_id}},
        stream_mode=["updates", "custom"],
        version="v2",
    ):
        if part["type"] == "custom":
            yield "stage", part["data"]
        elif part["type"] == "updates" and "narrate" in part["data"]:
            yield "result", part["data"]["narrate"]
