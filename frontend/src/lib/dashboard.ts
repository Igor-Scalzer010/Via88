import {
  DashboardSchema,
  ResponseSchema,
  type Dashboard,
  type Dataset,
  type Response,
  type Widget,
  type Filters,
} from "./contracts.generated";
export const emptyFilters = (): Filters => ({
  start_date: null,
  end_date: null,
  roads: [],
  ufs: [],
  concessions: [],
  accident_types: [],
  directions: [],
  track_types: [],
  vehicle_types: [],
  severity: "all",
  km_min: null,
  km_max: null,
});
export const emptyDashboard = (): Dashboard => ({
  widgets: [],
  layouts: {},
  pinned_widget_ids: [],
});

export type AnalyticalWidget = Extract<Widget, { series_keys: string[] }>;

export function isAnalyticalChart(widget: Widget): widget is AnalyticalWidget {
  return "series_keys" in widget;
}

function validateFields(
  widget: Widget,
  dataset: Dataset,
  fields: string[],
  numeric: string[],
): void {
  const columns = new Map(dataset.columns.map((column) => [column.key, column.data_type]));
  if ([...fields, ...numeric].some((field) => !columns.has(field)))
    throw new Error(`O widget ${widget.title} referencia um campo indisponível.`);
  if (
    numeric.some(
      (field) =>
        columns.get(field) !== "number" ||
        dataset.rows.some((row) => {
          const value = row[field];
          return value !== null && (typeof value !== "number" || !Number.isFinite(value));
        }),
    )
  )
    throw new Error("A visualização exige um campo numérico válido.");
}

function validateAnalyticalWidget(widget: AnalyticalWidget, dataset: Dataset): void {
  const { operation, group_by, cross_by, metric, metrics, rank_each } = dataset.query;
  const geographic = group_by === "uf" || group_by === "road";
  const allMetrics = [metric, ...metrics];
  const [severity, bubbleSize] = metrics;
  const crossTab = operation === "cross_tab";
  const validCrossTab = crossTab && metrics.length === 0 && !rank_each;
  const validMultiMetric = operation === "multi_metric" && cross_by === null && geographic;

  const compatible = {
    grouped_bar_chart:
      validMultiMetric &&
      allMetrics.length >= 2 &&
      new Set(allMetrics).size === allMetrics.length &&
      !allMetrics.includes("known_victims"),
    scatter_chart:
      validMultiMetric &&
      !rank_each &&
      metric === "accidents" &&
      (severity === "severe_injuries" || severity === "injuries" || severity === "deaths") &&
      (metrics.length === 1 || (metrics.length === 2 && bubbleSize === "known_victims")),
    heatmap:
      validCrossTab && group_by === "weekday" && cross_by === "hour" && metric === "accidents",
    stacked_bar_chart:
      validCrossTab && geographic && cross_by === "accident_type" && metric === "accidents",
    multi_line_chart: validCrossTab && geographic && cross_by === "month",
  };
  if (!compatible[widget.type])
    throw new Error("O tipo de consulta é incompatível com a visualização.");

  const keys = crossTab ? ["key", "series_key"] : ["key"];
  const labels = crossTab ? ["label", "series_label"] : ["label"];
  const textFields = [...keys, ...labels];
  validateFields(widget, dataset, textFields, crossTab ? ["value"] : allMetrics);
  if (
    dataset.columns.some(({ key, data_type }) => textFields.includes(key) && data_type !== "string")
  )
    throw new Error("A visualização exige chaves e rótulos de categoria válidos.");
  const rows = new Set(
    dataset.rows.map((row) => {
      if (
        keys.some((field) => typeof row[field] !== "string" || !row[field]) ||
        labels.some((field) => typeof row[field] !== "string")
      )
        throw new Error("A visualização exige chaves e rótulos de categoria válidos.");
      return JSON.stringify(keys.map((field) => row[field]));
    }),
  );
  if (rows.size !== dataset.rows.length)
    throw new Error("A visualização possui categorias duplicadas.");

  if (
    widget.type === "heatmap" &&
    (rows.size !== 168 ||
      dataset.rows.some(
        (row) =>
          !/^[1-7]$/.test(String(row.key)) ||
          !/^(?:[01][0-9]|2[0-3])$/.test(String(row.series_key)),
      ))
  )
    throw new Error("O mapa de calor exige os sete dias e as 24 horas.");

  if (widget.type === "multi_line_chart") {
    const groups = new Set(dataset.rows.map((row) => row.key));
    if (
      widget.series_keys.length > 8 ||
      new Set(widget.series_keys).size !== widget.series_keys.length ||
      widget.series_keys.some((group) => !groups.has(group)) ||
      dataset.rows.some((row) => !/^\d{4}-(?:0[1-9]|1[0-2])$/.test(String(row.series_key)))
    )
      throw new Error("O gráfico de linhas exige até oito séries válidas no mesmo período.");
  } else if (widget.series_keys.length) {
    throw new Error("A seleção de séries se aplica ao gráfico de linhas.");
  }
}

export function validateWidget(widget: Widget, dataset: Dataset): void {
  if (isAnalyticalChart(widget)) {
    validateAnalyticalWidget(widget, dataset);
    return;
  }
  if (dataset.query.operation === "multi_metric" || dataset.query.operation === "cross_tab")
    throw new Error("O tipo de consulta é incompatível com a visualização.");
  if (
    dataset.query.group_by === "vehicle_type" &&
    dataset.query.operation !== "overview" &&
    (widget.type === "metric" || widget.type === "donut_chart")
  )
    throw new Error("As categorias de veículos podem compartilhar a mesma ocorrência.");
  if (widget.type === "metric") validateFields(widget, dataset, [], [widget.field]);
  else validateFields(widget, dataset, [widget.x_field], [widget.y_field]);
  if ("show_percentage" in widget && widget.show_percentage && widget.type !== "donut_chart")
    throw new Error("A exibição em percentual exige um gráfico de rosca.");
  if (
    widget.type === "map_choropleth" &&
    (dataset.query.group_by !== "uf" || dataset.query.operation === "overview")
  )
    throw new Error("O mapa exige uma consulta agrupada por UF.");
}
export function validateDashboard(dashboard: Dashboard, datasets: Dataset[]): void {
  const ids = new Set(dashboard.widgets.map((widget) => widget.id));
  if (
    ids.size !== dashboard.widgets.length ||
    new Set(datasets.map((dataset) => dataset.id)).size !== datasets.length
  )
    throw new Error("Identificadores duplicados no painel.");
  if (
    dashboard.pinned_widget_ids.some((id) => !ids.has(id)) ||
    new Set(dashboard.pinned_widget_ids).size !== dashboard.pinned_widget_ids.length
  )
    throw new Error("Resultado fixado inexistente ou duplicado.");
  for (const items of Object.values(dashboard.layouts)) {
    if (
      new Set(items.map((item) => item.i)).size !== items.length ||
      items.some((item) => !ids.has(item.i) || item.x + item.w > 12)
    )
      throw new Error("O layout contém uma posição inválida.");
  }
  for (const widget of dashboard.widgets) {
    const dataset = datasets.find((item) => item.id === widget.dataset_id);
    if (!dataset) throw new Error("Resultado do painel indisponível.");
    validateWidget(widget, dataset);
  }
}
/** Validate the entire batch before committing it; never leave a half-applied analysis. */
export function applyAnalysis(
  dashboard: Dashboard,
  datasets: Dataset[],
  input: unknown,
  { refreshDashboard = false }: { refreshDashboard?: boolean } = {},
): { dashboard: Dashboard; datasets: Dataset[]; response: Response } {
  const response = ResponseSchema.parse(input);
  if (response.status !== "complete" && response.dashboard_actions.length)
    throw new Error("Uma análise não concluída não pode alterar o painel.");
  if (new Set(response.datasets.map((dataset) => dataset.id)).size !== response.datasets.length)
    throw new Error("Identificadores de resultados duplicados.");
  const byId = new Map(datasets.map((dataset) => [dataset.id, dataset]));
  for (const dataset of response.datasets) {
    const existing = byId.get(dataset.id);
    if (existing && JSON.stringify(existing) !== JSON.stringify(dataset))
      throw new Error("Um resultado imutável foi alterado pelo servidor.");
    byId.set(dataset.id, dataset);
  }
  const widgets = new Map(dashboard.widgets.map((widget) => [widget.id, widget]));
  const pinned = new Set(dashboard.pinned_widget_ids);
  const changed = new Set<string>();
  for (const action of response.dashboard_actions) {
    const id = action.action === "remove" ? action.widget_id : action.widget.id;
    if (changed.has(id))
      throw new Error("Uma análise contém ações conflitantes para a mesma visualização.");
    changed.add(id);
    if (pinned.has(id) && !(refreshDashboard && action.action === "update"))
      throw new Error("Uma análise não pode alterar um resultado fixado.");
    if (action.action === "update" && !widgets.has(id))
      throw new Error("O gráfico a ser atualizado não está no painel.");
    if (action.action === "remove") widgets.delete(id);
    else {
      const dataset = byId.get(action.widget.dataset_id);
      if (!dataset) throw new Error("A visualização não contém um resultado verificável.");
      validateWidget(action.widget, dataset);
      widgets.set(id, action.widget);
    }
  }
  const ids = new Set(widgets.keys());
  const layouts = Object.fromEntries(
    Object.entries(dashboard.layouts).map(([key, items]) => [
      key,
      items.filter((item) => ids.has(item.i)),
    ]),
  );
  const next = DashboardSchema.parse({ ...dashboard, widgets: [...widgets.values()], layouts });
  validateDashboard(next, [...byId.values()]);
  return { response, datasets: [...byId.values()], dashboard: next };
}
