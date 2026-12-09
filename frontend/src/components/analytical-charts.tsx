import type {
  BarSeriesOption,
  EChartsOption,
  ScatterSeriesOption,
  TooltipComponentOption,
} from "echarts";
import { useMemo } from "react";
import EChart from "@/components/ui/echarts";
import type { Dataset } from "@/lib/contracts.generated";
import type { AnalyticalWidget } from "@/lib/dashboard";
import { formatMonth, number } from "@/lib/utils";

export { isAnalyticalChart } from "@/lib/dashboard";

const days = new Map([
  ["1", "Segunda"],
  ["2", "Terça"],
  ["3", "Quarta"],
  ["4", "Quinta"],
  ["5", "Sexta"],
  ["6", "Sábado"],
  ["7", "Domingo"],
]);
const hours = new Map(
  Array.from({ length: 24 }, (_, index) => {
    const hour = String(index).padStart(2, "0");
    return [hour, hour + "h"];
  }),
);

function numeric(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function formatValue(value: unknown): string {
  const count = numeric(value);
  return count === null ? "Sem informação" : number.format(count);
}

function labels(
  rows: Dataset["rows"],
  key: "key" | "series_key",
  label: "label" | "series_label",
): Map<string, string> {
  return new Map(rows.map((row) => [String(row[key]), String(row[label])]));
}

function metricLabels(dataset: Dataset): Map<string, string> {
  return new Map(dataset.columns.map(({ key, label }) => [key, label]));
}

function crossValues(rows: Dataset["rows"]) {
  const byGroup = new Map<string, Map<string, number | null>>();
  for (const row of rows) {
    const key = String(row.key);
    const values = byGroup.get(key) ?? new Map<string, number | null>();
    values.set(String(row.series_key), numeric(row.value));
    byGroup.set(key, values);
  }
  return byGroup;
}

function tooltipContent(title: string, rows: [string, string][]): HTMLElement {
  // Assign labels as text because category names come from the data source.
  const content = document.createElement("div");
  const heading = document.createElement("strong");
  heading.textContent = title;
  content.append(heading);
  for (const [label, value] of rows) {
    const line = document.createElement("div");
    line.textContent = label + " · " + value;
    content.append(line);
  }
  return content;
}

function axisTooltip(
  axis: Map<string, string>,
  series: Map<string, string>,
): TooltipComponentOption {
  return {
    trigger: "axis",
    confine: true,
    formatter: (params) => {
      const points = Array.isArray(params) ? params : [params];
      const first = points[0];
      if (!first) return "";
      return tooltipContent(
        axis.get(first.name) ?? first.name,
        points.map((point) => {
          const id = point.seriesName ?? "";
          return [series.get(id) ?? id, formatValue(point.value)];
        }),
      );
    },
  };
}

function barOption(
  groups: Map<string, string>,
  seriesLabels: Map<string, string>,
  series: BarSeriesOption[],
): EChartsOption {
  return {
    grid: {
      left: 12,
      right: groups.size > 8 ? 42 : 20,
      top: 10,
      bottom: 42,
      outerBoundsMode: "auto",
    },
    xAxis: { type: "value", min: 0 },
    yAxis: {
      type: "category",
      data: [...groups.keys()],
      inverse: true,
      axisLabel: { formatter: (key) => groups.get(key) ?? key, width: 82, overflow: "truncate" },
    },
    ...(groups.size > 8 && {
      dataZoom: { type: "slider", yAxisIndex: 0, startValue: 0, endValue: 7, width: 12, right: 4 },
    }),
    tooltip: axisTooltip(groups, seriesLabels),
    legend: { type: "scroll", bottom: 0, formatter: (key) => seriesLabels.get(key) ?? key },
    series,
  };
}

function groupedBars(dataset: Dataset): EChartsOption {
  const fields = [dataset.query.metric, ...dataset.query.metrics];
  const groups = labels(dataset.rows, "key", "label");
  return barOption(
    groups,
    metricLabels(dataset),
    fields.map((field) => ({
      type: "bar",
      name: field,
      barMaxWidth: 21,
      data: dataset.rows.map((row) => ({ name: String(row.key), value: numeric(row[field]) })),
    })),
  );
}

function stackedBars(dataset: Dataset): EChartsOption {
  const groups = labels(dataset.rows, "key", "label");
  const categories = labels(dataset.rows, "series_key", "series_label");
  const byGroup = crossValues(dataset.rows);
  return barOption(
    groups,
    categories,
    [...categories.keys()].map((key) => ({
      type: "bar",
      name: key,
      stack: "accidents",
      barMaxWidth: 25,
      data: [...groups.keys()].map((name) => ({
        name,
        value: byGroup.get(name)?.get(key) ?? null,
      })),
    })),
  );
}

function heatmap(dataset: Dataset): EChartsOption {
  const values = crossValues(dataset.rows);
  // ECharts skips null heatmap cells. An out-of-range coordinate preserves their location.
  const noObservation = -1;
  const data = [...days.keys()].flatMap((day) =>
    [...hours.keys()].map((hour) => [hour, day, values.get(day)?.get(hour) ?? noObservation]),
  );
  const maximum = Math.max(1, ...dataset.rows.map((row) => numeric(row.value) ?? 0));
  return {
    aria: {
      enabled: true,
      label: {
        description:
          "Acidentes por dia da semana e hora. Células cinza indicam horários sem registros.",
      },
    },
    grid: { left: 72, right: 10, top: 8, bottom: 55 },
    xAxis: {
      type: "category",
      data: [...hours.keys()],
      axisLabel: { formatter: (hour) => hours.get(hour) ?? hour },
    },
    yAxis: {
      type: "category",
      data: [...days.keys()],
      inverse: true,
      axisLabel: { formatter: (day) => days.get(day) ?? day },
    },
    visualMap: {
      type: "continuous",
      min: 0,
      max: maximum,
      dimension: 2,
      orient: "horizontal",
      left: "center",
      bottom: 0,
      itemWidth: 8,
      itemHeight: 92,
      calculable: false,
      unboundedRange: false,
      inRange: { color: ["var(--chart-4)", "var(--chart-1)"] },
      outOfRange: { color: "var(--border)" },
      textStyle: { color: "var(--muted)" },
    },
    tooltip: {
      trigger: "item",
      confine: true,
      formatter: (point) => {
        if (Array.isArray(point) || !Array.isArray(point.value)) return "";
        const [hour, day] = point.value.map(String);
        const value = values.get(day)?.get(hour);
        return tooltipContent((days.get(day) ?? day) + " · " + (hours.get(hour) ?? hour), [
          ["Acidentes", value == null ? "Sem registros" : number.format(value)],
        ]);
      },
    },
    series: [
      {
        name: "Acidentes",
        type: "heatmap",
        data,
        itemStyle: { borderColor: "var(--card)", borderWidth: 1 },
      },
    ],
  };
}

function scatter(dataset: Dataset): EChartsOption {
  const [severity, bubble] = dataset.query.metrics;
  const groups = labels(dataset.rows, "key", "label");
  const metrics = metricLabels(dataset);
  const xLabel = metrics.get("accidents") ?? "Acidentes";
  const yLabel = metrics.get(severity) ?? "Vítimas";
  const points = dataset.rows.flatMap((row) => {
    const x = numeric(row.accidents);
    const y = numeric(row[severity]);
    return x === null || y === null
      ? []
      : [{ key: String(row.key), x, y, size: bubble ? numeric(row[bubble]) : null }];
  });
  const largest = Math.max(1, ...points.map(({ size }) => size ?? 0));
  const data: ScatterSeriesOption["data"] = points.map(({ key, x, y, size }) => ({
    name: key,
    value: [x, y, size],
    symbol:
      !bubble || (size !== null && size > 0) ? "circle" : size === 0 ? "emptyCircle" : "diamond",
    // Diameter follows the square root so the positive values are proportional by area.
    symbolSize: !bubble || size === null || size === 0 ? 8 : 42 * Math.sqrt(size / largest),
  }));
  return {
    grid: { left: 12, right: 28, top: 36, bottom: 34, outerBoundsMode: "auto" },
    xAxis: { type: "value", min: 0, name: xLabel, nameLocation: "middle", nameGap: 24 },
    yAxis: { type: "value", min: 0, name: yLabel, nameLocation: "end" },
    tooltip: {
      trigger: "item",
      confine: true,
      formatter: (point) => {
        if (Array.isArray(point) || !Array.isArray(point.value)) return "";
        const [x, y, size] = point.value;
        const measures: [string, string][] = [
          [xLabel, formatValue(x)],
          [yLabel, formatValue(y)],
        ];
        if (bubble)
          measures.push([metrics.get(bubble) ?? "Total conhecido de vítimas", formatValue(size)]);
        return tooltipContent(groups.get(point.name) ?? point.name, measures);
      },
    },
    series: [
      {
        name: dataset.title,
        type: "scatter",
        data,
        itemStyle: { opacity: 0.78 },
        emphasis: { scale: false },
        clip: false,
      },
    ],
  };
}

function multipleLines(dataset: Dataset, seriesKeys: string[]): EChartsOption {
  const groups = labels(dataset.rows, "key", "label");
  const byGroup = crossValues(dataset.rows);
  const months = [...new Set(dataset.rows.map((row) => String(row.series_key)))].sort();
  const monthLabels = new Map(months.map((key) => [key, formatMonth(key)]));
  return {
    grid: { left: 12, right: 18, top: 10, bottom: 40, outerBoundsMode: "auto" },
    xAxis: { type: "category", data: months, axisLabel: { formatter: formatMonth } },
    yAxis: { type: "value", min: 0 },
    legend: { type: "scroll", bottom: 0, formatter: (key) => groups.get(key) ?? key },
    tooltip: axisTooltip(monthLabels, groups),
    series: seriesKeys.map((key) => ({
      name: key,
      type: "line",
      connectNulls: false,
      symbol: "circle",
      symbolSize: 4,
      data: months.map((month) => ({ name: month, value: byGroup.get(key)?.get(month) ?? null })),
    })),
  };
}

export function analyticalChartOption(widget: AnalyticalWidget, dataset: Dataset): EChartsOption {
  switch (widget.type) {
    case "grouped_bar_chart":
      return groupedBars(dataset);
    case "stacked_bar_chart":
      return stackedBars(dataset);
    case "heatmap":
      return heatmap(dataset);
    case "scatter_chart":
      return scatter(dataset);
    case "multi_line_chart":
      return multipleLines(dataset, widget.series_keys);
  }
}

export function AnalyticalChart({
  widget,
  dataset,
  onSelect,
}: {
  widget: AnalyticalWidget;
  dataset: Dataset;
  onSelect?: (dimension: "road" | "uf", key: string) => void;
}) {
  const option = useMemo(() => analyticalChartOption(widget, dataset), [widget, dataset]);
  const { group_by, metrics } = dataset.query;
  const hiddenGroups =
    widget.type === "scatter_chart"
      ? dataset.rows.filter(
          (row) => numeric(row.accidents) === null || numeric(row[metrics[0]]) === null,
        ).length
      : 0;
  const hasBubble = widget.type === "scatter_chart" && metrics.includes("known_victims");
  if (widget.type === "scatter_chart" && hiddenGroups === dataset.rows.length)
    return (
      <p className="grid h-full place-items-center text-xs muted">
        Nenhum grupo tem valores conhecidos nos dois eixos.
      </p>
    );
  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="min-h-0 flex-1">
        <EChart
          option={option}
          onChartClick={({ name, seriesName }) => {
            const key = widget.type === "multi_line_chart" ? seriesName : name;
            if (key && (group_by === "road" || group_by === "uf")) onSelect?.(group_by, key);
          }}
        />
      </div>
      {widget.type === "heatmap" && (
        <p className="mt-1 flex items-center justify-center gap-1 text-xs muted">
          <span className="size-2 bg-[var(--border)]" aria-hidden="true" /> Sem registros
        </p>
      )}
      {(hiddenGroups > 0 || hasBubble) && (
        <p className="mt-1 text-center text-xs muted">
          {hasBubble &&
            "Área das bolhas pelo total conhecido de vítimas. Círculo vazado para zero e losango para total desconhecido."}
          {hiddenGroups > 0 &&
            (hasBubble ? " " : "") +
              number.format(hiddenGroups) +
              (hiddenGroups === 1
                ? " grupo sem valor em um dos eixos."
                : " grupos sem valor em pelo menos um eixo.")}
        </p>
      )}
    </div>
  );
}
