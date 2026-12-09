"""Deterministic evidence handling around an explicit, persisted analytical graph."""

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from itertools import batched
from typing import Literal, TypedDict
from uuid import uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from road_safety.agents.dashboard import (
    DASHBOARD_INSPECTION_CLARIFICATION,
    dashboard_datasets,
    dashboard_inspection_question,
    dashboard_widget,
    describe_dashboard,
    has_donut_percentage,
    monthly_total_targets,
    selected_dashboard_titles,
    widget_description,
)
from road_safety.agents.narrator import (
    InvalidNarration,
    Narrator,
    brief_answer,
    build_narration,
    local_answer,
    monthly_aggregation_answer,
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
    narration_question: str
    response: dict[str, object] | None


type DashboardGraph = CompiledStateGraph[GraphState, None, GraphState, GraphState]
LOGGER = logging.getLogger(__name__)
NEW_DASHBOARD = re.compile(
    r"(?:por favor,?\s+)?(?:(?:pode|poderia|quero que você)\s+)?"
    r"(?:monte|montar|crie|criar|gere|gerar|faça|fazer)\s+"
    r"(?:um\s+)?(?:novo\s+(?:painel|dashboard)|(?:painel|dashboard)\s+novo)\b",
    re.IGNORECASE,
)
KEEP_DASHBOARD = re.compile(
    r"\b(?:sem\s+(?:apagar|remover|limpar|excluir)|mantendo|preservando|mantenha|preserve)\s+"
    r"(?:todos os\s+|os\s+|o\s+)?(?:gráficos|painel|dashboard)\s+"
    r"(?:atual|atuais|existentes?|anteriores?)\b",
    re.IGNORECASE,
)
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


VIEW_LABELS: dict[ViewType, str] = {
    "metric": "card de métrica",
    "bar_chart": "gráfico de barras",
    "line_chart": "gráfico de linhas",
    "area_chart": "gráfico de área",
    "donut_chart": "gráfico de rosca",
    "map_choropleth": "mapa por UF",
    "heatmap": "mapa de calor",
    "grouped_bar_chart": "gráfico de barras agrupadas",
    "stacked_bar_chart": "gráfico de barras empilhadas",
    "scatter_chart": "gráfico de dispersão",
    "multi_line_chart": "gráfico de múltiplas linhas",
}


class InvalidChartBatch(ValueError):
    def __init__(self, message: str, *, missing_data: bool = False) -> None:
        super().__init__(message)
        self.status: Literal["clarification", "insufficient_data"] = (
            "insufficient_data" if missing_data else "clarification"
        )


def emit(state: GraphState, stage: str, label: str) -> None:
    get_stream_writer()(StageEvent(run_id=state["run_id"], stage=stage, label=label).model_dump())


def has_values(dataset: Dataset) -> bool:
    query = dataset.query
    fields: tuple[str, ...]
    if query.operation == "multi_metric":
        unavailable = {item.metric for item in dataset.metric_evidence if item.coverage == "none"}
        fields = tuple(
            metric for metric in (query.metric, *query.metrics) if metric not in unavailable
        )
    else:
        fields = ("value",) if dataset.evidence.coverage != "none" else ()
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
        description = widget_description(dataset)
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
                            series_assignment=list(group) if len(groups) > 1 else None,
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


def prepare_chart_batch(plan: AnalysisPlan, datasets: list[Dataset]) -> list[Widget]:
    """Build and validate each requested chart before returning any of the widgets."""
    chart_count = sum(view.type != "metric" for view in plan.views)
    if plan.expected_chart_count is not None and plan.expected_chart_count != chart_count:
        raise InvalidChartBatch(
            f"O pedido indica {plan.expected_chart_count} gráficos, mas o plano descreve "
            f"{chart_count}. Pode confirmar a lista completa?"
        )
    widgets: list[Widget] = []
    for position, view in enumerate(plan.views, start=1):
        name = f"Visualização {position} ({VIEW_LABELS[view.type]})"
        if view.query_index >= len(plan.queries):
            raise InvalidChartBatch(f"{name} precisa de uma consulta. Pode especificar o recorte?")
        if view.query_index >= len(datasets):
            raise InvalidChartBatch(f"{name} está sem dados no recorte.", missing_data=True)
        dataset = datasets[view.query_index]
        try:
            if view.type == "donut_chart" and is_vehicle_breakdown(dataset):
                raise ValueError("As categorias de veículos se sobrepõem. Use barras.")
            created = make_widgets(datasets, [view])
            for widget in created:
                validate_widget(widget, dataset)
        except ValueError as error:
            raise InvalidChartBatch(
                f"{name} não pode ser exibida nesse recorte. {error} "
                "Você pode ajustar o recorte ou o tipo de gráfico."
            ) from error
        if not created:
            raise InvalidChartBatch(
                f"{name} está sem valores suficientes no recorte. "
                "Você pode ampliar o período ou mudar os filtros.",
                missing_data=True,
            )
        if plan.expected_chart_count is not None and len(created) != 1:
            raise InvalidChartBatch(
                f"{name} precisaria ser dividida em {len(created)} gráficos. "
                "Selecione até oito estados ou rodovias para exibi-la em um único gráfico."
            )
        widgets.extend(created)
        if len(widgets) > 16:
            raise InvalidChartBatch(
                f"{name} ultrapassa o limite de 16 visualizações por pedido. "
                "Reduza a quantidade de gráficos ou de séries."
            )
    return widgets


def chart_confirmation(
    widgets: list[Widget], operation: Literal["append", "replace", "update"]
) -> str:
    names = [f"{VIEW_LABELS[widget.type]} ({widget.title})" for widget in widgets]
    description = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} e {names[-1]}"
    chart_count = sum(widget.type != "metric" for widget in widgets)
    card_count = len(widgets) - chart_count
    counts = []
    if chart_count:
        counts.append(f"{chart_count} " + ("gráfico" if chart_count == 1 else "gráficos"))
    if card_count:
        counts.append(f"{card_count} " + ("card" if card_count == 1 else "cards"))
    count = " e ".join(counts)
    summary = {
        "append": f"Adicionei {count} no painel",
        "replace": f"Refiz o painel com {count}",
        "update": f"Atualizei {count} no painel",
    }
    return f"{summary[operation]}: {description}."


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
    if plan.queries or plan.update_view:
        view = plan.update_view or target.type
        if view == "donut_chart" and is_vehicle_breakdown(dataset):
            raise ValueError("Categorias de veículos se sobrepõem. Use um gráfico de barras.")
        widgets = make_widgets([dataset], [PlannedView(query_index=0, type=view)])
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
        if (targets := monthly_total_targets(request.message, session)) is not None:
            plan = (
                AnalysisPlan(
                    status="inspect_dashboard",
                    dashboard_widget_ids=targets,
                    dashboard_detail="monthly_uf_aggregation",
                    answer_mode="direct",
                )
                if len(targets) == 1
                else AnalysisPlan(
                    status="clarification",
                    clarification="Qual gráfico mensal do painel você quer verificar?",
                )
            )
            return {"plan": plan.model_dump(mode="json")}
        original_question = dashboard_inspection_question(session)
        if original_question is not None:
            targets = selected_dashboard_titles(request.message, session)
            if targets is not None:
                plan = (
                    AnalysisPlan(status="inspect_dashboard", dashboard_widget_ids=targets)
                    if targets
                    else AnalysisPlan(
                        status="clarification",
                        clarification=(
                            f"{DASHBOARD_INSPECTION_CLARIFICATION} "
                            "A referência corresponde a mais de um gráfico. "
                            "Indique o título completo ou a posição no painel."
                        ),
                    )
                )
                return {
                    "plan": plan.model_dump(mode="json"),
                    "narration_question": original_question,
                }
        planning_context: AnalysisContext = {
            **state["prior_context"],
            "messages": [
                {"role": message.role, "content": message.content[:3000]}
                for message in session.messages[-12:]
            ],
            "dashboard_widgets": describe_dashboard(
                session, state["prior_context"].get("latest_widget_ids")
            ),
        }
        plan = await planner.plan(
            request.message,
            planning_context,
            Filters.model_validate(state["filters"]),
            Catalog.model_validate(state["catalog"]),
        )
        plan = AnalysisPlan.model_validate(plan)
        # An explicit request for a new dashboard takes precedence over an append plan.
        if (
            plan.dashboard_mode == "append"
            and NEW_DASHBOARD.match(request.message.lstrip())
            and not KEEP_DASHBOARD.search(request.message)
        ):
            plan = plan.model_copy(update={"dashboard_mode": "replace"})
        return {"plan": plan.model_dump(mode="json")}

    def validate_plan(state: GraphState) -> dict[str, object]:
        emit(state, "validate", "Validando o plano de análise")
        plan = AnalysisPlan.model_validate(state["plan"])
        if plan.status == "inspect_dashboard":
            session = Session.model_validate(state["session"])
            current_ids = {widget.id for widget in session.dashboard.widgets}
            if set(plan.dashboard_widget_ids) - current_ids or (
                plan.dashboard_detail and len(plan.dashboard_widget_ids) != 1
            ):
                plan = AnalysisPlan(
                    status="clarification",
                    clarification=DASHBOARD_INSPECTION_CLARIFICATION,
                )
            return {"plan": plan.model_dump(mode="json")}
        editing = plan.status == "update_widget"
        base = Filters.model_validate(state["filters"])
        if editing:
            session = Session.model_validate(state["session"])
            widget = dashboard_widget(
                session,
                plan.dashboard_widget_ids,
                latest_widget_ids=state["prior_context"].get("latest_widget_ids"),
                donut_only=bool(plan.donut_display and not plan.update_view),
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
        inherited = previous if continuation else base
        defaults = Filters().model_dump(mode="json")
        query_clears = {item.query_index: item.fields for item in plan.query_filter_clears}
        for index, query in enumerate(plan.queries):
            chosen = query.filters.model_dump(mode="json")
            merged = inherited.model_dump(mode="json")
            if continuation and not plan.inherit_previous_period:
                merged["start_date"] = base.start_date
                merged["end_date"] = base.end_date
            merged.update(
                {field: value for field, value in chosen.items() if value != defaults[field]}
            )
            for field in (*plan.clear_filters, *query_clears.get(index, [])):
                merged[field] = defaults[field]
            query.filters = Filters.model_validate(merged)
            if plan.use_previous_cohort:
                query.cohort = Cohort.model_validate(prior["cohort"])
            if query.operation == "ranking" and query.group_by in ("year", "month"):
                # A direct temporal extreme must include all groups tied at the selected value.
                if index == 0 and plan.response_mode() == "direct":
                    query.limit = 100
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
        emit(state, "analyze", "Conferindo as evidências")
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
                    answer = chart_confirmation([updated], "update")
                    if plan.donut_display is not None:
                        display = (
                            "percentuais"
                            if plan.donut_display == "percent"
                            else "valores absolutos"
                        )
                        answer = (
                            f"Atualizei 1 gráfico de rosca ({updated.title}) para exibir {display}."
                        )
        elif inspecting:
            answer = ""
            if plan.dashboard_detail == "monthly_uf_aggregation" and datasets:
                target = next(
                    widget
                    for widget in session.dashboard.widgets
                    if widget.id == plan.dashboard_widget_ids[0]
                )
                if explanation := monthly_aggregation_answer(target, datasets[0]):
                    answer = explanation
                else:
                    status = "clarification"
                    answer = "Qual gráfico de acidentes por mês você quer verificar?"
            elif not any(has_values(dataset) for dataset in datasets):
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
        else:
            answer = ""
            if plan.dashboard_mode != "none":
                emit(state, "visualize", "Preparando gráficos")
                try:
                    widgets = prepare_chart_batch(plan, query_datasets)
                except InvalidChartBatch as error:
                    status, answer = error.status, str(error)
                else:
                    actions = (
                        [UpsertAction(action="add", widget=widget) for widget in widgets]
                        if plan.dashboard_mode == "append"
                        else replacement_actions(session, widgets)
                    )
                    answer = chart_confirmation(widgets, plan.dashboard_mode)
            elif not any(has_values(dataset) for dataset in datasets):
                status = "insufficient_data"
                answer = brief_answer(datasets)
        if status == "complete" and plan.status == "query":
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
            if (
                inspecting
                or (editing and (not plan.queries or not actions))
                or (plan.dashboard_mode != "none" and not actions)
            )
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
        mode = plan.response_mode()
        if (
            response.status == "complete"
            and mode != "confirmation"
            and not (plan.status == "inspect_dashboard" and response.answer)
        ):
            inspecting = plan.status == "inspect_dashboard"
            editing = plan.status == "update_widget"
            if inspecting:
                datasets = [Dataset.model_validate(value) for value in state["datasets"]]
            elif editing and not plan.queries:
                session = Session.model_validate(state["session"])
                datasets = dashboard_datasets(session, plan.dashboard_widget_ids)
            else:
                datasets = response.datasets
                if plan.dashboard_mode != "none" and mode == "direct":
                    datasets = datasets[:1]
            analysis = build_narration(
                state["narration_question"], datasets, dashboard=inspecting, mode=mode
            )
            confirmation = response.answer
            response.answer = local_answer(analysis)
            # Keep analytical synthesis for requests that also change the dashboard.
            use_local_ranking = (
                plan.status == "query"
                and plan.dashboard_mode == "none"
                and len(analysis.queries) == 1
                and bool(analysis.direct_refs)
            )
            deadline = state["deadline"]
            # Leave a little time to finalize the graph and deliver the validated charts.
            timeout = (
                10.0
                if deadline is None
                else min(10.0, deadline - asyncio.get_running_loop().time() - 0.2)
            )
            if narrator and timeout > 0 and not use_local_ranking:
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
            elif not use_local_ranking:
                LOGGER.info(
                    "Narrator fallback run_id=%s reason=%s",
                    state["run_id"],
                    "no_time_remaining" if narrator else "unavailable",
                )
            if confirmation:
                response.answer += f" {confirmation}"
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
        "narration_question": request.message,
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
