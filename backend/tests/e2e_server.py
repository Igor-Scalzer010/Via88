"""Real HTTP acceptance server with a deterministic planner and synthetic data.

This module is test-only: production configuration never enables a fake LLM.
Run from the repository root with the project's virtual environment.
"""

import tempfile
from pathlib import Path

import uvicorn

from road_safety.agents.narrator import Narration, NarrationInput
from road_safety.agents.planner import AnalysisPlan, PlannedView
from road_safety.api import create_app
from road_safety.config import Settings
from road_safety.contracts import Catalog, Filters, QuerySpec
from road_safety.data.demo import create_demo
from road_safety.storage import AnalysisContext


class AcceptancePlanner:
    """Make a stable ranking and a follow-up over its exact saved cohort."""

    async def plan(
        self,
        question: str,
        prior_context: AnalysisContext,
        filters: Filters,
        catalog: Catalog,
    ) -> AnalysisPlan:
        if "qual foi o ano" in question.casefold():
            return AnalysisPlan(
                queries=[QuerySpec(operation="ranking", group_by="year")],
            )
        if question.startswith("Monte um novo dashboard com 2 gráficos"):
            scope = Filters(ufs=["ES", "SP", "BA"])
            return AnalysisPlan(
                dashboard_mode="replace",
                queries=[
                    QuerySpec(
                        operation="cross_tab", group_by="uf", cross_by="month", filters=scope
                    ),
                    QuerySpec(operation="timeseries", group_by="month", filters=scope),
                ],
                views=[
                    PlannedView(query_index=0, type="multi_line_chart"),
                    PlannedView(query_index=1, type="line_chart"),
                ],
            )
        if question.startswith("Monte um novo dashboard"):
            # Reproduce the model proposing an append for the explicit replacement.
            scope = Filters(ufs=["SP", "ES", "BA"])
            return AnalysisPlan(
                dashboard_mode="append",
                expected_chart_count=3,
                queries=[
                    QuerySpec(
                        operation="cross_tab", group_by="uf", cross_by="month", filters=scope
                    ),
                    QuerySpec(operation="distribution", group_by="accident_type", filters=scope),
                    QuerySpec(operation="ranking", group_by="uf", filters=scope),
                ],
                views=[
                    PlannedView(query_index=0, type="multi_line_chart"),
                    PlannedView(query_index=1, type="donut_chart"),
                    PlannedView(query_index=2, type="bar_chart"),
                ],
            )
        if "adicione" in question.casefold():
            return AnalysisPlan(
                dashboard_mode="append",
                expected_chart_count=2,
                queries=[
                    QuerySpec(operation="cross_tab", group_by="weekday", cross_by="hour"),
                    QuerySpec(operation="ranking", group_by="uf", filters=Filters(ufs=["SP"])),
                ],
                views=[
                    PlannedView(query_index=0, type="heatmap"),
                    PlannedView(query_index=1, type="bar_chart"),
                ],
            )
        follow_up = "desses" in question.casefold()
        return AnalysisPlan(
            dashboard_mode="replace",
            answer_mode="insight",
            queries=[
                QuerySpec(
                    operation="ranking",
                    group_by="road_uf",
                    metric="accidents_with_severe" if follow_up else "accidents",
                    filters=filters,
                    limit=5,
                )
            ],
            use_previous_cohort=follow_up,
            views=[PlannedView(query_index=0, type="bar_chart")],
        )


class AcceptanceNarrator:
    """Exercise factual substitution and paragraph rendering without external requests."""

    async def narrate(self, analysis: NarrationInput, timeout_seconds: float) -> Narration:
        if analysis.mode == "direct":
            result, scope = analysis.direct_refs
            return Narration(text=f"{{{{{result}}}}}. Recorte consultado: {{{{{scope}}}}}.")
        first, *rest = analysis.insights
        extra = f" {{{{{rest[0]}}}}}." if rest else ""
        return Narration(
            text=f"O ranking destaca **{{{{{first}}}}}**.\n\nConsultei o {{{{f1}}}}.{extra}"
        )


if __name__ == "__main__":
    project_root = Path(__file__).resolve().parents[2]
    scratch = project_root / "tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="e2e-", dir=scratch) as directory:
        data_dir = Path(directory)
        create_demo(data_dir)
        settings = Settings(
            data_dir=data_dir,
            openai_api_key="test-no-network",
            openai_model="acceptance-fake",
        )
        uvicorn.run(
            create_app(
                settings=settings, planner=AcceptancePlanner(), narrator=AcceptanceNarrator()
            ),
            host="127.0.0.1",
            port=8011,
        )
