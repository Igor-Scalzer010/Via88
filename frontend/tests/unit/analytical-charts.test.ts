import type { EChartsOption } from "echarts";
import { describe, expect, it } from "vitest";
import { analyticalChartOption } from "../../src/components/analytical-charts";
import type { Dataset } from "../../src/lib/contracts.generated";
import { validateWidget, type AnalyticalWidget } from "../../src/lib/dashboard";
import { dataset } from "../fixtures";

const widget = (type: AnalyticalWidget["type"], series_keys: string[] = []): AnalyticalWidget => ({
  id: "chart",
  title: "Resultados",
  type,
  series_keys,
  series_assignment: null,
  dataset_id: dataset.id,
  description: "",
});

const categoryColumns = dataset.columns.filter((column) => column.data_type === "string");
const numberColumn = (key: string, label: string): Dataset["columns"][number] => ({
  key,
  label,
  data_type: "number",
  format: "number",
});

function compatibleOption(chart: AnalyticalWidget, result: Dataset): EChartsOption {
  validateWidget(chart, result);
  return analyticalChartOption(chart, result);
}

const multiMetric: Dataset = {
  ...dataset,
  columns: [
    ...categoryColumns,
    numberColumn("accidents", "Acidentes"),
    numberColumn("severe_injuries", "Feridos graves"),
  ],
  query: {
    ...dataset.query,
    operation: "multi_metric",
    group_by: "uf",
    metrics: ["severe_injuries"],
  },
  rows: [
    { key: "MG", label: "Minas Gerais", accidents: 91, severe_injuries: 0 },
    { key: "PR", label: "Paraná", accidents: 15, severe_injuries: 8 },
    { key: "RJ", label: "Rio de Janeiro", accidents: 17, severe_injuries: null },
  ],
};

function crossTab(
  group_by: Dataset["query"]["group_by"],
  cross_by: Dataset["query"]["cross_by"],
  rows: Dataset["rows"],
): Dataset {
  return {
    ...dataset,
    columns: [
      ...dataset.columns,
      { key: "series_key", label: "Chave da série", data_type: "string", format: "text" },
      { key: "series_label", label: "Série", data_type: "string", format: "text" },
    ],
    query: { ...dataset.query, operation: "cross_tab", group_by, cross_by },
    rows,
    row_count: rows.length,
  };
}

function crossRow(
  key: string,
  series_key: string,
  value: number | null,
  series_label = series_key,
) {
  return { key, label: key, series_key, series_label, value };
}

function series(option: EChartsOption) {
  return Array.isArray(option.series) ? option.series : [option.series];
}

describe("analytical chart fixtures", () => {
  it("uses the ranking union by group key and leaves an unknown indicator blank", () => {
    const option = compatibleOption(widget("grouped_bar_chart"), multiMetric);
    expect(option.yAxis).toMatchObject({ data: ["MG", "PR", "RJ"] });
    expect(series(option)).toMatchObject([
      { type: "bar", name: "accidents", data: [{ value: 91 }, { value: 15 }, { value: 17 }] },
      { type: "bar", name: "severe_injuries", data: [{ value: 0 }, { value: 8 }, { value: null }] },
    ]);
  });

  it("keeps the 168 heatmap cells and separates unobserved periods from zero", () => {
    const rows = Array.from({ length: 168 }, (_, index) =>
      crossRow(
        String(Math.floor(index / 24) + 1),
        String(index % 24).padStart(2, "0"),
        index === 0 ? 0 : index === 1 ? 9 : null,
      ),
    );
    const chart = widget("heatmap");
    const result = crossTab("weekday", "hour", rows);
    const option = compatibleOption(chart, result);
    const [heatmap] = series(option);
    if (heatmap?.type !== "heatmap") throw new Error("Fixture requires a heatmap.");
    expect(heatmap.data).toHaveLength(168);
    expect(heatmap.data?.slice(0, 3)).toEqual([
      ["00", "1", 0],
      ["01", "1", 9],
      ["02", "1", -1],
    ]);
    expect(option.visualMap).toMatchObject({ min: 0, outOfRange: { color: "var(--border)" } });
    expect(() => validateWidget(chart, { ...result, rows: rows.slice(1) })).toThrow("24 horas");
  });

  it("stacks count by state and accident type, keeping other and unclassified distinct", () => {
    const result = crossTab("uf", "accident_type", [
      crossRow("MG", "type:Colisão", 16, "Colisão"),
      crossRow("PR", "__other__", 7, "Outros"),
      crossRow("MG", "__unclassified__", 3, "Não classificado"),
      crossRow("PR", "type:Colisão", 0, "Colisão"),
    ]);
    const option = compatibleOption(widget("stacked_bar_chart"), result);
    const [collision, other, unclassified] = series(option);
    expect(collision).toMatchObject({ stack: "accidents", data: [{ value: 16 }, { value: 0 }] });
    expect(other).toMatchObject({ name: "__other__", data: [{ value: null }, { value: 7 }] });
    expect(unclassified).toMatchObject({
      name: "__unclassified__",
      data: [{ value: 3 }, { value: null }],
    });
  });

  it("uses observed pairs for scatter and makes the positive bubble areas proportional", () => {
    const result: Dataset = {
      ...multiMetric,
      query: { ...multiMetric.query, metrics: ["severe_injuries", "known_victims"] },
      columns: [
        ...multiMetric.columns,
        numberColumn("known_victims", "Total conhecido de vítimas"),
      ],
      rows: [
        { ...multiMetric.rows[0], known_victims: 4 },
        { ...multiMetric.rows[1], known_victims: 16 },
        { ...multiMetric.rows[2], known_victims: 50 },
        { key: "SP", label: "São Paulo", accidents: 12, severe_injuries: 0, known_victims: 0 },
        {
          key: "ES",
          label: "Espírito Santo",
          accidents: 8,
          severe_injuries: 2,
          known_victims: null,
        },
      ],
    };
    const option = compatibleOption(widget("scatter_chart"), result);
    expect(option.xAxis).toMatchObject({ name: "Acidentes" });
    expect(option.yAxis).toMatchObject({ name: "Feridos graves" });
    expect(series(option)).toMatchObject([
      {
        type: "scatter",
        data: [
          { name: "MG", value: [91, 0, 4], symbolSize: 21 },
          { name: "PR", value: [15, 8, 16], symbolSize: 42 },
          { name: "SP", value: [12, 0, 0], symbol: "emptyCircle" },
          { name: "ES", value: [8, 2, null], symbol: "diamond" },
        ],
      },
    ]);
  });

  it("shows the selected series through the same months without bridging a missing month", () => {
    const result = crossTab("road", "month", [
      crossRow("BR-101", "2025-03", 6),
      crossRow("BR-101", "2025-01", 2),
      crossRow("BR-116", "2025-02", 0),
    ]);
    const option = compatibleOption(widget("multi_line_chart", ["BR-101"]), result);
    expect(option.xAxis).toMatchObject({ data: ["2025-01", "2025-02", "2025-03"] });
    expect(series(option)).toMatchObject([
      { name: "BR-101", connectNulls: false, data: [{ value: 2 }, { value: null }, { value: 6 }] },
    ]);
    expect(() => validateWidget(widget("multi_line_chart", ["BR-999"]), result)).toThrow("séries");
    expect(() => validateWidget(widget("multi_line_chart", ["BR-101", "BR-101"]), result)).toThrow(
      "séries",
    );
  });

  it("rejects incompatible queries and mismatched value fields", () => {
    expect(() => validateWidget(widget("scatter_chart"), dataset)).toThrow("incompatível");
    expect(() => validateWidget(widget("stacked_bar_chart"), crossTab("uf", "month", []))).toThrow(
      "incompatível",
    );
    expect(() =>
      validateWidget(widget("grouped_bar_chart"), {
        ...multiMetric,
        rows: [{ ...multiMetric.rows[0], severe_injuries: "0" }],
      }),
    ).toThrow("numérico");
  });
});
