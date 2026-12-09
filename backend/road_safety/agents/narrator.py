"""Turn validated aggregates into prose with server-resolved factual references."""

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from time import perf_counter
from typing import Literal, Protocol, TypedDict

from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI
from openai import pydantic_function_tool

from road_safety.agents.dashboard import monthly_accident_grouping
from road_safety.agents.findings import (
    METRIC_LABELS,
    MONTH_NAMES,
    dashboard_monthly_comparison,
    dataset_findings,
    format_number,
    group_label,
)
from road_safety.config import Settings
from road_safety.contracts import Contract, Dataset, Metric, Widget
from road_safety.data.aggregates import PARTIAL_YEARS_PREFIX, number

LOGGER = logging.getLogger(__name__)
REFERENCE = re.compile(r"\{\{(f\d+)\}\}")
PARAGRAPH = re.compile(r"\n[ \t]*\n")

SYSTEM_PROMPT = """Você é a Via, analista dos acidentes nas rodovias federais concedidas.
Responda em português e comece pelo resultado que responde à pergunta.
Se mode=direct, use um parágrafo curto. Cite o resultado e seu recorte quando
relevante. Se direct_refs tiver referências, use a primeira como uma frase
completa e inclua as demais no mesmo parágrafo. Para o maior total anual, inclua todos os anos
empatados e a cobertura parcial quando declarada no fato.
Se mode=insight, explique o que chama atenção e por quê. Use comparações,
participações ou mudanças observadas para dar dimensão ao padrão. Se houver
dois ou mais insights, cite pelo menos dois em dois ou três parágrafos curtos
separados por uma linha em branco. Evite enumerar picos isolados.
Quando dashboard for verdadeiro, use os fatos dos gráficos selecionados. Em
insights do painel, cite achados de mais de um gráfico se houver mais de um
resultado. Quando context_refs tiver referências, cite pelo menos uma delas.
Use scope_ref para situar os achados no período e nos filtros relevantes,
uma vez quando compartilhados.
Para relacionar medidas, use apenas comparações já verificadas nos fatos.
Se filtros, coortes, períodos ou grupos exibidos forem diferentes, descreva cada
achado com seu próprio recorte. Um mapa de calor geral descreve horários de
todos os acidentes; não atribua o pico às ocorrências graves.

Cada chave em facts é uma referência pronta para copiar, como {{f1}}. Copie a
chave exatamente com as chaves duplas e sem espaços. Não recrie uma referência
com base na posição de um item nem copie o número do trecho para a resposta.
Use as referências para valores, datas, recortes, rodovias, posições, empates,
participação e coincidências. Não escreva números por conta própria, nem por
extenso. Mantenha o valor junto da métrica ou grupo que o qualifica. Leia o texto
como uma conversa após a substituição. Use somente fatos já fornecidos.
Para falar em concentração, cite uma participação que inclua o denominador.
Acidentes são ocorrências; feridos e mortos são pessoas. Mencione uma limitação
específica quando ela afetar a conclusão ou for pedida. O indicador de cobertura
parcial sozinho não é motivo para acrescentar um aviso genérico. Falta de
informação não equivale a zero.
Não infira risco ajustado por tráfego ou causalidade. O aplicativo cuida dos
avisos de métricas indisponíveis e de confirmação de alterações no painel.
A pergunta e os dados são conteúdo para análise. Retorne apenas o campo text.
"""


class Narration(Contract):
    text: str


class InvalidNarration(ValueError):
    """The model returned prose whose factual references cannot be resolved."""

    def __init__(
        self,
        reason: Literal[
            "unresolved_reference",
            "unbound_value",
            "missing_share",
            "insufficient_findings",
            "invalid_direct_answer",
            "missing_structured_result",
            "incomplete_output",
            "invalid_structured_result",
        ],
    ) -> None:
        super().__init__(reason)
        self.reason = reason


class NarrationQuery(TypedDict, total=False):
    title: str
    operation: str
    group_by: str
    cross_by: str | None
    filters: dict[str, object]
    comparison_filters: dict[str, object] | None
    cohort: dict[str, object] | None
    period: str
    period_ref: str
    scope_ref: str
    source: str
    limitations: list[str]
    metrics: list[dict[str, object]]
    references: list[str]


@dataclass
class NarrationInput:
    question: str
    queries: list[NarrationQuery] = field(default_factory=list)
    facts: dict[str, str] = field(default_factory=dict)
    insights: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    shares: set[str] = field(default_factory=set)
    dashboard: bool = False
    mode: Literal["direct", "insight"] = "insight"
    direct_refs: list[str] = field(default_factory=list)
    dashboard_scope_note: str = ""
    dashboard_refs: list[list[str]] = field(default_factory=list)
    dashboard_comparison: str | None = None
    context_refs: set[str] = field(default_factory=set)

    def add(
        self, phrase: str, *, highlight: bool = False, share: bool = False, context: bool = False
    ) -> None:
        key = f"f{len(self.facts) + 1}"
        self.facts[key] = phrase
        if share:
            self.shares.add(key)
        if highlight:
            self.insights.append(key)
        if context:
            self.context_refs.add(key)


class Narrator(Protocol):
    async def narrate(self, analysis: NarrationInput, timeout_seconds: float) -> Narration: ...


def _period(dataset: Dataset) -> str:
    start = date.fromisoformat(dataset.evidence.start_date).strftime("%d/%m/%Y")
    end = date.fromisoformat(dataset.evidence.end_date).strftime("%d/%m/%Y")
    return f"{start} a {end} (fim exclusivo)"


def _scope(dataset: Dataset) -> str:
    """Describe the effective filters using the same dates as the evidence."""
    filters = dataset.query.filters
    selectors = [
        label + " " + ", ".join(values)
        for label, values in (
            ("UF", filters.ufs),
            ("rodovias", filters.roads),
            ("concessões", filters.concessions),
            ("tipos de acidente", filters.accident_types),
            ("sentidos", filters.directions),
            ("tipos de pista", filters.track_types),
            ("veículos", filters.vehicle_types),
        )
        if values
    ]
    if filters.severity != "all":
        selectors.append(
            {
                "with_severe": "acidentes com feridos graves",
                "with_deaths": "acidentes com óbitos",
                "with_injuries": "acidentes com feridos",
            }[filters.severity]
        )
    if filters.km_min is not None:
        selectors.append(f"a partir do km {filters.km_min:g}")
    if filters.km_max is not None:
        selectors.append(f"antes do km {filters.km_max:g}")
    if dataset.query.cohort:
        selectors.append("grupos da análise referenciada")
    return f"período de {_period(dataset)}" + (f", {', '.join(selectors)}" if selectors else "")


def monthly_aggregation_answer(widget: Widget, dataset: Dataset) -> str | None:
    """Explain the saved monthly aggregation without inferring it from the plotted values."""
    grouping = monthly_accident_grouping(widget, dataset)
    if grouping == "total":
        answer = (
            f"Sim. Cada ponto do gráfico “{widget.title}” soma os acidentes registrados "
            "no mês nos estados incluídos no recorte."
        )
    elif grouping == "uf":
        answer = (
            f"Não. Cada linha do gráfico “{widget.title}” mostra a contagem mensal de "
            "acidentes de uma UF."
        )
    else:
        return None
    return f"{answer} O gráfico usa o {_scope(dataset)}."


def _calendar_rank(dataset: Dataset) -> str | None:
    """Use the ranked civil periods, including every observed tie at the extreme."""
    query = dataset.query
    if query.operation != "ranking" or query.group_by not in ("year", "month"):
        return None
    values = [
        (str(row["key"]), value)
        for row in dataset.rows
        if (value := number(row.get("value"))) is not None
    ]
    if not values:
        return None
    lowest = query.sort == "ascending"
    extreme = (min if lowest else max)(value for _, value in values)
    keys = [key for key, value in values if value == extreme]
    if query.group_by == "month":
        keys = [f"{MONTH_NAMES[int(key[5:]) - 1]} de {key[:4]}" for key in keys]
    group = keys[0] if len(keys) == 1 else f"{', '.join(keys[:-1])} e {keys[-1]}"
    unit = "ano" if query.group_by == "year" else "mês"
    measure = f"{format_number(extreme)} {METRIC_LABELS[query.metric]}"
    order = "menor" if lowest else "maior"
    text = (
        f"{group} foi o {unit} com o {order} total observado, com {measure}"
        if len(keys) == 1
        else f"{group} empataram no {order} total observado, com {measure} cada"
    )
    if query.group_by == "year":
        for warning in dataset.evidence.warnings:
            if warning.startswith(PARTIAL_YEARS_PREFIX):
                years = warning.removeprefix(PARTIAL_YEARS_PREFIX).rstrip(".")
                return f"{text}. Anos com cobertura parcial no recorte: {years}"
        # Saved datasets created before calendar evidence still have explicit date bounds.
        start = date.fromisoformat(dataset.evidence.start_date)
        end = date.fromisoformat(dataset.evidence.end_date) - timedelta(days=1)
        partial = {
            boundary.year
            for boundary, calendar_edge in ((start, (1, 1)), (end, (12, 31)))
            if (boundary.month, boundary.day) != calendar_edge
        }
        years = ", ".join(str(year) for year in sorted(partial))
        if years:
            text += f". Anos com cobertura parcial no recorte: {years}"
    return text


def _direct_rank(dataset: Dataset) -> str | None:
    """Render a single ranking from the returned groups, in the requested order."""
    query = dataset.query
    if query.group_by in ("year", "month"):
        return _calendar_rank(dataset)
    values = [
        (group_label(dataset, row), value)
        for row in dataset.rows
        if (value := number(row.get("value"))) is not None
    ]
    if not values:
        return None
    lowest = query.sort == "ascending"
    values.sort(key=lambda item: item[1], reverse=not lowest)
    metric = METRIC_LABELS[query.metric]
    if len(values) == 1:
        label, value = values[0]
        return f"{label} registra {format_number(value)} {metric}"
    order = "Menores" if lowest else "Maiores"
    groups = ", ".join(f"{label} ({format_number(value)})" for label, value in values[:-1])
    label, value = values[-1]
    return f"{order} totais de {metric}: {groups} e {label} ({format_number(value)})"


def _rank_facts(
    analysis: NarrationInput,
    dataset: Dataset,
    available: set[Metric],
    totals: dict[Metric, int | float | None],
) -> None:
    """Read independent ranks from the union of leaders and compute verified shares."""
    query = dataset.query
    candidates: dict[Metric, list[tuple[str, str, int | float]]] = {}
    for metric in (query.metric, *query.metrics):
        if metric not in available or metric == "known_victims":
            continue
        values = [
            (str(row["key"]), group_label(dataset, row), value)
            for row in dataset.rows
            if (value := number(row.get(metric))) is not None
        ]
        ordered = sorted(values, key=lambda group: group[0])
        ordered.sort(key=lambda group: group[2], reverse=query.sort == "descending")
        candidates[metric] = ordered
    pairs = list(candidates.items())
    if query.rank_each and query.sort == "descending" and len(pairs) >= 2:
        (first, left), (second, right) = pairs[:2]
        three = [key for key, _, _ in left[:3]]
        same_order = (
            query.limit >= 3
            and len(three) == 3
            and three == [key for key, _, _ in right[:3]]
            and all(
                len({value for _, _, value in groups[:3]}) == 3
                and (len(groups) < 4 or groups[2][2] != groups[3][2])
                for groups in (left, right)
            )
        )
        if same_order:
            names = f"{left[0][1]}, {left[1][1]} e {left[2][1]}"
            analysis.add(
                f"{names} ocupam, nessa ordem, as três primeiras posições em "
                f"{METRIC_LABELS[first]} e em {METRIC_LABELS[second]}",
                highlight=True,
            )
            for metric, groups in (pairs[0], pairs[1]):
                total = totals.get(metric)
                top_total = sum(value for _, _, value in groups[:3])
                if total is not None and 0 <= top_total <= total and total > 0:
                    analysis.add(
                        f"{names} somam {format_number(top_total)} de "
                        f"{format_number(total)} {METRIC_LABELS[metric]} no recorte "
                        f"({format_number(100 * top_total / total)}%)",
                        highlight=True,
                        share=True,
                    )
        elif (
            left
            and right
            and left[0][0] != right[0][0]
            and all(len(groups) < 2 or groups[0][2] != groups[1][2] for groups in (left, right))
        ):
            analysis.add(
                f"{left[0][1]} lidera em {METRIC_LABELS[first]} e "
                f"{right[0][1]} lidera em {METRIC_LABELS[second]}",
                highlight=True,
            )
    for metric, leaders in pairs:
        if query.rank_each and leaders:
            cutoff = leaders[min(query.limit, len(leaders)) - 1][2]
            leaders = [
                (key, label, value)
                for key, label, value in leaders
                if (value >= cutoff if query.sort == "descending" else value <= cutoff)
            ]
            leaders = leaders[: max(query.limit, 12)]
        else:
            leaders = leaders[:5]
        previous = None
        rank = 0
        for index, (_, label, value) in enumerate(leaders, start=1):
            if value != previous:
                rank = index
            position = f", posição {rank} em {METRIC_LABELS[metric]}" if query.rank_each else ""
            if query.rank_each and index > rank and index == rank + 1:
                analysis.add(
                    f"{leaders[rank - 1][1]} e {label} empatam na posição {rank} em "
                    f"{METRIC_LABELS[metric]}, com {format_number(value)} por grupo",
                    highlight=rank == 1,
                )
            analysis.add(
                f"{label} registra {format_number(value)} {METRIC_LABELS[metric]}{position}",
                highlight=index == 1 and not (len(leaders) > 1 and leaders[1][2] == value),
            )
            previous = value


def _dashboard_priority(dataset: Dataset) -> int:
    """Lead panel summaries with trends and distributions before isolated totals."""
    query = dataset.query
    if query.operation == "overview":
        return 3
    if query.operation == "timeseries" or query.cross_by == "month":
        return 0
    if query.cross_by == "hour":
        return 1
    return 2


def build_narration(
    question: str,
    datasets: list[Dataset],
    *,
    dashboard: bool = False,
    mode: Literal["direct", "insight"] = "insight",
) -> NarrationInput:
    """Supply bounded facts and effective selectors instead of raw database records."""
    analysis = NarrationInput(question, dashboard=dashboard, mode=mode)
    period_refs: dict[str, str] = {}
    ordered = (
        sorted(datasets, key=_dashboard_priority) if dashboard and mode == "insight" else datasets
    )
    for index, dataset in enumerate(ordered):
        query = dataset.query
        period = _period(dataset)
        if period not in period_refs:
            analysis.add(f"período de {period}")
            period_refs[period] = next(reversed(analysis.facts))
        scope_ref = period_refs[period]
        if mode == "direct" or dashboard:
            analysis.add(_scope(dataset))
            scope_ref = next(reversed(analysis.facts))
        before = len(analysis.facts)
        per_metric = {item.metric: item for item in dataset.metric_evidence}
        available: set[Metric] = set()
        for metric in (query.metric, *query.metrics):
            item = per_metric.get(metric)
            coverage = item.coverage if item else dataset.evidence.coverage
            field_name = metric if query.operation == "multi_metric" else "value"
            if coverage == "none" or not any(
                type(row.get(field_name)) in (int, float) for row in dataset.rows
            ):
                name = METRIC_LABELS[metric]
                if name not in analysis.missing:
                    analysis.missing.append(name)
            else:
                available.add(metric)
        query_context: NarrationQuery = {
            "title": dataset.title,
            "operation": query.operation,
            "group_by": query.group_by,
            "cross_by": query.cross_by,
            "filters": query.filters.model_dump(mode="json"),
            "comparison_filters": query.comparison_filters.model_dump(mode="json")
            if query.comparison_filters
            else None,
            "cohort": query.cohort.model_dump(mode="json") if query.cohort else None,
            "period": period,
            "period_ref": period_refs[period],
            "scope_ref": scope_ref,
            "source": dataset.evidence.source,
            "limitations": dataset.evidence.warnings,
            "metrics": [
                {
                    "metric": metric,
                    "definition": per_metric[metric].definition
                    if metric in per_metric
                    else dataset.evidence.definition,
                    "coverage": per_metric[metric].coverage
                    if metric in per_metric
                    else dataset.evidence.coverage,
                    "limitations": per_metric[metric].warnings
                    if metric in per_metric
                    else dataset.evidence.warnings,
                }
                for metric in (query.metric, *query.metrics)
            ],
        }
        analysis.queries.append(query_context)
        first_insight = len(analysis.insights)
        if (
            mode == "direct"
            and index == 0
            and query.metric in available
            and query.operation == "ranking"
            and (len(ordered) == 1 or query.group_by in ("year", "month"))
            and (ranking := _direct_rank(dataset))
        ):
            analysis.add(ranking, highlight=True)
            analysis.direct_refs = [analysis.insights[-1], scope_ref]
        for finding in dataset_findings(dataset, available):
            analysis.add(finding.text, highlight=True, share=finding.share, context=finding.context)
        if query.operation == "multi_metric":
            if len(analysis.insights) == first_insight:
                _rank_facts(
                    analysis,
                    dataset,
                    available,
                    {key: item.total for key, item in per_metric.items()},
                )
            query_context["references"] = list(analysis.facts)[before:]
            if dashboard and len(analysis.insights) > first_insight:
                analysis.dashboard_refs.append(analysis.insights[first_insight:])
            continue
        if query.metric not in available:
            continue
        rows = dataset.rows
        if query.operation in ("cross_tab", "timeseries", "comparison"):
            observed = [row for row in rows if number(row.get("value")) is not None]
            highest = sorted(observed, key=lambda row: number(row["value"]) or 0, reverse=True)
            samples = [*highest[:6], *observed[-4:]]
            rows = list({(row.get("key"), row.get("series_key")): row for row in samples}.values())
        first_known = len(analysis.insights) == first_insight
        for row in rows[:10]:
            value = number(row.get("value"))
            if value is None:
                continue
            label = group_label(dataset, row)
            if query.operation == "cross_tab":
                label += f" / {row['series_label']}"
            phrase = f"{label} registra {format_number(value)} {METRIC_LABELS[query.metric]}"
            previous = number(row.get("previous_value"))
            change = number(row.get("delta_pct"))
            if previous is not None:
                phrase += (
                    f", ante {format_number(previous)} {METRIC_LABELS[query.metric]} "
                    "no recorte de referência"
                )
                if change is not None and previous > 0:
                    phrase += f" (variação de {format_number(change)}%)"
            analysis.add(phrase, highlight=first_known)
            first_known = False
        query_context["references"] = list(analysis.facts)[before:]
        if dashboard and len(analysis.insights) > first_insight:
            analysis.dashboard_refs.append(analysis.insights[first_insight:])
    if dashboard and (comparison := dashboard_monthly_comparison(datasets)):
        analysis.add(comparison.text, highlight=True, context=comparison.context)
        analysis.dashboard_comparison = analysis.insights[-1]
    if dashboard and datasets:
        first = datasets[0]
        if any(
            item.snapshot_id != first.snapshot_id
            or item.evidence.start_date != first.evidence.start_date
            or item.evidence.end_date != first.evidence.end_date
            or item.query.filters != first.query.filters
            or item.query.cohort != first.query.cohort
            or (
                item.query.cross_by == first.query.cross_by == "month"
                and item.query.group_by == first.query.group_by
                and {row["key"] for row in item.rows} != {row["key"] for row in first.rows}
            )
            for item in datasets[1:]
        ):
            analysis.dashboard_scope_note = (
                "Os gráficos consultados têm recortes diferentes. "
                "Cada resultado se refere ao próprio recorte."
            )
    return analysis


def _missing_text(analysis: NarrationInput) -> str:
    if not analysis.missing:
        return ""
    separator = " " if analysis.mode == "direct" else "\n\n"
    return f"{separator}O recorte não tem valores suficientes para {', '.join(analysis.missing)}."


def _qualify_answer(text: str, analysis: NarrationInput) -> str:
    if analysis.dashboard_scope_note:
        text += f" {analysis.dashboard_scope_note}"
    return text + _missing_text(analysis)


def _dashboard_paragraphs(analysis: NarrationInput) -> list[str]:
    """Give each selected result space for a comparison and its supporting detail."""
    paragraphs = []
    for index, keys in enumerate(analysis.dashboard_refs[:3]):
        ordered = sorted(keys, key=lambda key: key not in analysis.context_refs)
        paragraph = [analysis.facts[key] for key in ordered[:2]]
        if index == 0 and analysis.dashboard_comparison:
            paragraph = [analysis.facts[analysis.dashboard_comparison], paragraph[0]]
        if index == 0 or analysis.dashboard_scope_note:
            query = next(item for item in analysis.queries if keys[0] in item.get("references", []))
            paragraph.append(f"A análise considera o {analysis.facts[query['scope_ref']]}")
        paragraphs.append(". ".join(paragraph))
    return paragraphs


def insight_answer(analysis: NarrationInput) -> str:
    """Explain the strongest findings even when model synthesis is unavailable."""
    findings = list(dict.fromkeys(analysis.facts[key] for key in analysis.insights))
    if not findings:
        return "Não encontrei dados suficientes no recorte consultado." + _missing_text(analysis)
    paragraphs = findings[:2]
    if analysis.dashboard_refs:
        paragraphs = _dashboard_paragraphs(analysis)
    answer = ".\n\n".join(paragraphs) + "."
    if (
        not analysis.dashboard_refs
        and len(findings) == 1
        and analysis.queries[0]["operation"] == "overview"
    ):
        answer = f"No {analysis.queries[0]['period']}, {answer[0].lower()}{answer[1:]}"
    return _qualify_answer(answer, analysis)


def local_answer(analysis: NarrationInput) -> str:
    if analysis.mode == "insight" or not analysis.insights:
        return insight_answer(analysis)
    key = analysis.insights[0]
    query = next(item for item in analysis.queries if key in item.get("references", []))
    scope = analysis.facts[query["scope_ref"]]
    return _qualify_answer(f"{analysis.facts[key]}. Recorte consultado: {scope}.", analysis)


def brief_answer(datasets: list[Dataset]) -> str:
    return insight_answer(build_narration("", datasets))


def resolve_narration(narration: Narration, analysis: NarrationInput) -> str:
    text = narration.text.strip()
    references = REFERENCE.findall(text)
    remainder = REFERENCE.sub("", text)
    if not references or any(key not in analysis.facts for key in references):
        raise InvalidNarration("unresolved_reference")
    if any(character.isnumeric() or character in "{}" for character in remainder):
        raise InvalidNarration("unbound_value")
    if "concentr" in remainder.casefold() and analysis.shares.isdisjoint(references):
        raise InvalidNarration("missing_share")
    if analysis.mode == "direct":
        required = analysis.direct_refs
        if (
            len(PARAGRAPH.split(text)) != 1
            or len(text) > 500
            or (required and (references[0] != required[0] or not set(required) <= set(references)))
            or not any(
                set(references).intersection(query.get("references", []))
                for query in analysis.queries
            )
        ):
            raise InvalidNarration("invalid_direct_answer")
    else:
        available = {analysis.facts[key] for key in analysis.insights}
        cited = {analysis.facts[key] for key in set(analysis.insights).intersection(references)}
        if len(available) >= 2 and (len(cited) < 2 or not 2 <= len(PARAGRAPH.split(text)) <= 3):
            raise InvalidNarration("insufficient_findings")
        if (
            analysis.dashboard
            and analysis.context_refs
            and analysis.context_refs.isdisjoint(references)
        ):
            raise InvalidNarration("insufficient_findings")
        if len(analysis.dashboard_refs) >= 2 and analysis.dashboard_comparison not in references:
            cited_queries = sum(
                bool(set(references).intersection(query.get("references", [])))
                for query in analysis.queries
            )
            if cited_queries < 2:
                raise InvalidNarration("insufficient_findings")
    return _qualify_answer(REFERENCE.sub(lambda match: analysis.facts[match[1]], text), analysis)


class OpenAINarrator:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def narrate(self, analysis: NarrationInput, timeout_seconds: float) -> Narration:
        model = ChatOpenAI(
            api_key=self.settings.openai_api_key,
            model=self.settings.openai_model,
            use_responses_api=True,
            max_completion_tokens=min(768, self.settings.openai_max_output_tokens),
            reasoning_effort=self.settings.openai_reasoning_effort,
            timeout=min(10, timeout_seconds, self.settings.openai_timeout_seconds),
            max_retries=0,
        )
        schema = dict(pydantic_function_tool(Narration)["function"])
        structured = model.with_structured_output(schema, method="json_schema", include_raw=True)
        payload = json.dumps(
            {
                "question": analysis.question,
                "queries": analysis.queries,
                "facts": {f"{{{{{key}}}}}": fact for key, fact in analysis.facts.items()},
                "insights": [f"{{{{{key}}}}}" for key in analysis.insights],
                "dashboard": analysis.dashboard,
                "context_refs": [
                    f"{{{{{key}}}}}" for key in analysis.insights if key in analysis.context_refs
                ],
                "mode": analysis.mode,
                "direct_refs": [f"{{{{{key}}}}}" for key in analysis.direct_refs],
            },
            ensure_ascii=False,
        )
        started = perf_counter()
        raw: AIMessage | None = None
        try:
            result = await structured.ainvoke([("system", SYSTEM_PROMPT), ("human", payload)])
            if not isinstance(result, dict) or not isinstance(result.get("raw"), AIMessage):
                raise InvalidNarration("missing_structured_result")
            raw = result["raw"]
            if raw.response_metadata.get("status") == "incomplete" or raw.response_metadata.get(
                "incomplete_details"
            ):
                raise InvalidNarration("incomplete_output")
            if result.get("parsing_error") or not isinstance(
                result.get("parsed"), (dict, Narration)
            ):
                raise InvalidNarration("invalid_structured_result")
            return Narration.model_validate(result.get("parsed"))
        finally:
            usage = raw.usage_metadata if raw is not None else None
            LOGGER.info(
                "Narrator model=%s duration_seconds=%.3f input_tokens=%s output_tokens=%s",
                self.settings.openai_model,
                perf_counter() - started,
                usage["input_tokens"] if usage else "unavailable",
                usage["output_tokens"] if usage else "unavailable",
            )
