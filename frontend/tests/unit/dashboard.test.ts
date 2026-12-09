import { describe, expect, it } from "vitest";
import { applyAnalysis, emptyDashboard } from "../../src/lib/dashboard";
import { result } from "../fixtures";
describe("evidence-backed atomic dashboard", () => {
  it("applies valid predefined widgets sharing an immutable dataset", () => {
    const applied = applyAnalysis(emptyDashboard(), [], result);
    expect(applied.dashboard.widgets).toHaveLength(2);
    expect(applied.datasets).toHaveLength(1);
  });
  it("replaces a group's chart in the same position and rejects a missing target", () => {
    const before = applyAnalysis(emptyDashboard(), [], result);
    const [metric, chart] = before.dashboard.widgets;
    const layout = { i: chart.id, x: 2, y: 4, w: 5, h: 3 };
    before.dashboard.layouts = { lg: [layout] };
    const replacement = { ...chart, type: "donut_chart" };
    const edit = {
      ...result,
      datasets: [],
      dashboard_actions: [{ action: "update", widget: replacement }],
    };
    const updated = applyAnalysis(before.dashboard, before.datasets, edit);
    expect(updated.dashboard.widgets).toEqual([metric, replacement]);
    expect(updated.dashboard.layouts.lg).toEqual([layout]);
    expect(() => applyAnalysis(emptyDashboard(), before.datasets, edit)).toThrow(
      "não está no painel",
    );
  });
  it("rejects a whole batch if one widget references a missing dataset", () => {
    const original = emptyDashboard();
    const invalid = {
      ...result,
      dashboard_actions: [
        ...result.dashboard_actions,
        {
          action: "add",
          widget: {
            id: "bad",
            type: "metric",
            title: "Inválido",
            dataset_id: "missing",
            field: "value",
            aggregation: "sum",
          },
        },
      ],
    };
    expect(() => applyAnalysis(original, [], invalid)).toThrow("verificável");
    expect(original.widgets).toEqual([]);
  });
  it("rejects arbitrary React and invalid columns", () => {
    expect(() =>
      applyAnalysis(emptyDashboard(), [], {
        ...result,
        dashboard_actions: [
          { action: "add", widget: { id: "unsafe", type: "react", code: "alert(1)" } },
        ],
      }),
    ).toThrow();
    const widget = { ...result.dashboard_actions[0] };
    if (widget.action !== "remove" && widget.widget.type === "metric")
      widget.widget = { ...widget.widget, field: "unavailable" };
    expect(() =>
      applyAnalysis(emptyDashboard(), [], { ...result, dashboard_actions: [widget] }),
    ).toThrow("campo");
  });
  it("rejects attempted changes to pinned snapshots atomically", () => {
    const first = applyAnalysis(emptyDashboard(), [], result);
    first.dashboard.pinned_widget_ids = ["metric_test"];
    expect(() =>
      applyAnalysis(first.dashboard, first.datasets, {
        ...result,
        analysis_id: "next",
        datasets: [],
        dashboard_actions: [{ action: "remove", widget_id: "metric_test" }],
      }),
    ).toThrow("fixado");
    expect(first.dashboard.widgets.some((widget) => widget.id === "metric_test")).toBe(true);
  });
  it("updates the data behind a pinned widget when filters are applied", () => {
    const before = applyAnalysis(emptyDashboard(), [], result);
    const [widget] = before.dashboard.widgets;
    const filtered = {
      ...result.datasets[0],
      id: "dataset_filtered",
      query: {
        ...result.datasets[0].query,
        filters: { ...result.datasets[0].query.filters, ufs: ["MG", "ES", "SP"] },
      },
    };
    before.dashboard.pinned_widget_ids = [widget.id];
    const refresh = {
      ...result,
      datasets: [filtered],
      dashboard_actions: [{ action: "update", widget: { ...widget, dataset_id: filtered.id } }],
    };
    expect(() => applyAnalysis(before.dashboard, before.datasets, refresh)).toThrow("fixado");
    const after = applyAnalysis(before.dashboard, before.datasets, refresh, {
      refreshDashboard: true,
    });
    expect(after.dashboard.pinned_widget_ids).toEqual([widget.id]);
    expect(after.dashboard.widgets).toEqual([
      { ...widget, dataset_id: filtered.id },
      before.dashboard.widgets[1],
    ]);
  });
  it("rejects mutation of an existing dataset id", () => {
    const first = applyAnalysis(emptyDashboard(), [], result);
    expect(() =>
      applyAnalysis(first.dashboard, first.datasets, {
        ...result,
        datasets: [{ ...result.datasets[0], rows: [] }],
      }),
    ).toThrow("imutável");
  });
  it("rejects numeric strings even when a column claims to be numeric", () => {
    expect(() =>
      applyAnalysis(emptyDashboard(), [], {
        ...result,
        datasets: [
          { ...result.datasets[0], rows: [{ key: "BR-101", label: "BR-101", value: "12" }] },
        ],
      }),
    ).toThrow("numérico");
  });
  it("rejects dashboard mutations in an insufficient-data response", () => {
    expect(() =>
      applyAnalysis(emptyDashboard(), [], { ...result, status: "insufficient_data" }),
    ).toThrow("não concluída");
  });
});
