"use client";
import dynamic from "next/dynamic";
import { useCallback, useMemo } from "react";
import {
  BarChart,
  Bar,
  LineChart,
  Line,
  AreaChart,
  Area,
  CartesianGrid,
  XAxis,
  YAxis,
  Tooltip,
  ResponsiveContainer,
} from "recharts";
import { ExternalLink, GripVertical, Info, Pin, Trash2 } from "lucide-react";
import type { Dataset, Widget } from "@/lib/contracts.generated";
import { formatDate, formatMonth, number } from "@/lib/utils";
import { AnalyticalChart, isAnalyticalChart } from "./analytical-charts";
import { DonutChart } from "./donut-chart";
import { Button } from "./ui/button";
import { Dialog, DialogContent, DialogTrigger } from "./ui/dialog";
const GeoMap = dynamic(() => import("./geo-map"), {
  ssr: false,
  loading: () => <div className="chart-skeleton" />,
});

function formatWidgetText(text: string): string {
  return text
    .replace(
      /\bPeríodo \[(\d{4}-\d{2}-\d{2}), (\d{4}-\d{2}-\d{2})\)/g,
      (_, start: string, end: string) =>
        `Período de ${formatDate(start)} a ${formatDate(end)} (fim exclusivo)`,
    )
    .replace(/\b\d{4}-\d{2}-\d{2}\b/g, (date) => formatDate(date));
}

const coverageLabels = {
  observed: "Observada",
  partial: "Parcial",
  none: "Indisponível",
};

export function Sources({ dataset }: { dataset: Dataset }) {
  const evidence = dataset.evidence;
  const metricWarnings = new Set(dataset.metric_evidence.flatMap((metric) => metric.warnings));
  return (
    <div className="sources">
      <span className="eyebrow">EVIDÊNCIA DA ANÁLISE</span>
      <h3>{formatWidgetText(dataset.title)}</h3>
      <dl>
        <div>
          <dt>Fonte</dt>
          <dd>
            <a href={evidence.source_url} target="_blank" rel="noreferrer">
              {evidence.source} <ExternalLink size={12} />
            </a>
          </dd>
        </div>
        <div>
          <dt>Período consultado</dt>
          <dd>
            {formatDate(evidence.start_date)} a {formatDate(evidence.end_date)} (fim exclusivo)
          </dd>
        </div>
        {dataset.metric_evidence.length === 0 && (
          <div>
            <dt>Definição</dt>
            <dd>{formatWidgetText(evidence.definition)}</dd>
          </div>
        )}
        <div>
          <dt>Registros encontrados</dt>
          <dd>{number.format(evidence.matched_rows)}</dd>
        </div>
        <div>
          <dt>Recursos com registros</dt>
          <dd>
            {evidence.resources_with_records} de {evidence.resources_total}
          </dd>
        </div>
        <div>
          <dt>Versão da base</dt>
          <dd className="mono">{evidence.snapshot_id}</dd>
        </div>
      </dl>
      {dataset.metric_evidence.map((metric) => (
        <section key={metric.metric}>
          <h4>
            {dataset.columns.find((column) => column.key === metric.metric)?.label ?? dataset.title}
          </h4>
          <dl>
            <div>
              <dt>Definição</dt>
              <dd>{formatWidgetText(metric.definition)}</dd>
            </div>
            <div>
              <dt>Cobertura</dt>
              <dd>{coverageLabels[metric.coverage]}</dd>
            </div>
            <div>
              <dt>Total conhecido no recorte</dt>
              <dd>{metric.total === null ? "Sem informação" : number.format(metric.total)}</dd>
            </div>
          </dl>
          {metric.warnings.map((warning) => (
            <p className="notice" key={warning}>
              {formatWidgetText(warning)}
            </p>
          ))}
        </section>
      ))}
      <h4>Recorte aplicado</h4>
      <pre>{JSON.stringify(dataset.query, null, 2)}</pre>
      {evidence.warnings
        .filter((warning) => !metricWarnings.has(warning))
        .map((warning) => (
          <p className="notice" key={warning}>
            {formatWidgetText(warning)}
          </p>
        ))}
      <p className="muted">
        O conjunto abrange rodovias federais concedidas acompanhadas pela ANTT. Contagens não
        representam taxas de risco sem dados de exposição ao tráfego.
      </p>
    </div>
  );
}
export function WidgetCard({
  widget,
  dataset,
  pinned,
  locked,
  onPin,
  onRemove,
  onFilter,
}: {
  widget: Widget;
  dataset: Dataset;
  pinned: boolean;
  locked: boolean;
  onPin: () => void;
  onRemove: () => void;
  onFilter: (dimension: string, key: string) => void;
}) {
  const selectUF = useCallback((uf: string) => onFilter("uf", uf), [onFilter]);
  const metric = widget.type === "metric";
  const title = formatWidgetText(widget.title);
  const description = formatWidgetText(widget.description || dataset.evidence.definition);
  const synthetic = /sint[eé]tic/i.test(dataset.evidence.source);
  const formatCategory = dataset.query.group_by === "month" ? formatMonth : undefined;
  const seriesField = "y_field" in widget ? widget.y_field : "value";
  const seriesLabel =
    dataset.columns.find((column) => column.key === seriesField)?.label ?? dataset.title;
  const values = metric
    ? dataset.rows
        .map((row) => row[widget.field])
        .filter((value): value is number => typeof value === "number")
    : [];
  const value = metric
    ? widget.aggregation === "count"
      ? dataset.row_count
      : values.length
        ? values.reduce((total, current) => total + current, 0) /
          (widget.aggregation === "avg" ? values.length : 1)
        : null
    : null;
  const data = useMemo(() => {
    if (!("sort" in widget) || !widget.sort) return dataset.rows;
    return [...dataset.rows].sort(
      (a, b) =>
        (Number(a[widget.y_field]) - Number(b[widget.y_field])) *
        (widget.sort === "descending" ? -1 : 1),
    );
  }, [dataset.rows, widget]);
  const tooltip = {
    contentStyle: {
      borderRadius: 12,
      background: "var(--card)",
      border: "1px solid var(--border)",
      fontSize: 12,
    },
    formatter: (value: unknown) => number.format(Number(value)),
    labelFormatter: formatCategory,
  };
  return (
    <article
      className={`widget-card ${metric ? "metric-card" : ""} ${pinned ? "is-pinned" : ""}`}
      data-testid={`widget-${widget.type}`}
    >
      <header className="widget-header">
        <div className="widget-title">
          {!locked && <GripVertical size={15} className="drag-handle" aria-hidden="true" />}
          <h2>{title}</h2>
        </div>
        <div className="widget-actions">
          <Dialog>
            <DialogTrigger asChild>
              <Button variant="ghost" size="icon" aria-label={`Ver fontes: ${title}`}>
                <Info size={14} />
              </Button>
            </DialogTrigger>
            <DialogContent title="Fontes e metodologia">
              <Sources dataset={dataset} />
            </DialogContent>
          </Dialog>
          <Button
            variant="ghost"
            size="icon"
            aria-label={pinned ? `Desafixar ${title}` : `Fixar resultado ${title}`}
            onClick={onPin}
            aria-pressed={pinned}
          >
            <Pin size={14} className={pinned ? "pinned-icon" : ""} />
          </Button>
          <Button variant="ghost" size="icon" onClick={onRemove} aria-label={`Remover ${title}`}>
            <Trash2 size={14} />
          </Button>
        </div>
      </header>
      {metric ? (
        <div className="metric-body">
          <strong>{value === null ? "Sem informação" : number.format(value)}</strong>
          <p>{description}</p>
          {(synthetic || pinned) && (
            <span className="metric-footer">
              {synthetic && "Demonstração"}
              {synthetic && pinned && " · "}
              {pinned && "Fixado"}
            </span>
          )}
        </div>
      ) : (
        <>
          <p className="widget-description">{description}</p>
          <div className="widget-visual">
            {isAnalyticalChart(widget) ? (
              <AnalyticalChart widget={widget} dataset={dataset} onSelect={onFilter} />
            ) : widget.type === "map_choropleth" ? (
              <GeoMap
                dataset={dataset}
                xField={widget.x_field}
                yField={widget.y_field}
                onSelect={selectUF}
              />
            ) : widget.type === "donut_chart" ? (
              <DonutChart
                data={data}
                labelField={widget.x_field}
                valueField={widget.y_field}
                valueLabel={seriesLabel}
                title={title}
                formatLabel={formatCategory}
              />
            ) : widget.type === "bar_chart" ? (
              <ResponsiveContainer width="100%" height="100%">
                <BarChart
                  data={data}
                  layout="vertical"
                  margin={{ left: 0, right: 30, bottom: 0, top: 4 }}
                >
                  <CartesianGrid stroke="var(--border)" strokeDasharray="3 5" horizontal={false} />
                  <XAxis
                    type="number"
                    tickFormatter={(value: number) => number.format(value)}
                    axisLine={false}
                    tickLine={false}
                    tick={{ fill: "var(--muted)", fontSize: 11 }}
                  />
                  <YAxis
                    type="category"
                    dataKey={widget.x_field}
                    width={105}
                    tickFormatter={formatCategory}
                    axisLine={false}
                    tickLine={false}
                    tick={{ fill: "var(--muted)", fontSize: 11 }}
                  />
                  <Tooltip {...tooltip} cursor={{ fill: "var(--chart-hover)" }} />
                  <Bar
                    dataKey={widget.y_field}
                    name={seriesLabel}
                    fill="var(--chart-1)"
                    radius={[0, 5, 5, 0]}
                    maxBarSize={27}
                    onClick={(_, index) => {
                      const row = data[index];
                      if (row)
                        onFilter(dataset.query.group_by, String(row.key ?? row[widget.x_field]));
                    }}
                  />
                </BarChart>
              </ResponsiveContainer>
            ) : (
              <ResponsiveContainer width="100%" height="100%">
                {widget.type === "area_chart" ? (
                  <AreaChart data={data} margin={{ left: 0, right: 18, top: 12, bottom: 0 }}>
                    <defs>
                      <linearGradient id={`fill-${widget.id}`} x1="0" y1="0" x2="0" y2="1">
                        <stop offset="0%" stopColor="var(--chart-1)" stopOpacity={0.24} />
                        <stop offset="100%" stopColor="var(--chart-1)" stopOpacity={0.01} />
                      </linearGradient>
                    </defs>
                    <CartesianGrid stroke="var(--border)" strokeDasharray="3 5" vertical={false} />
                    <XAxis
                      dataKey={widget.x_field}
                      minTickGap={30}
                      tickFormatter={formatCategory}
                      axisLine={false}
                      tickLine={false}
                      tick={{ fill: "var(--muted)", fontSize: 11 }}
                    />
                    <YAxis
                      width={48}
                      axisLine={false}
                      tickLine={false}
                      tick={{ fill: "var(--muted)", fontSize: 11 }}
                    />
                    <Tooltip {...tooltip} />
                    <Area
                      type="monotone"
                      dataKey={widget.y_field}
                      name={seriesLabel}
                      stroke="var(--chart-1)"
                      strokeWidth={2.5}
                      fill={`url(#fill-${widget.id})`}
                    />
                  </AreaChart>
                ) : (
                  <LineChart data={data} margin={{ left: 0, right: 18, top: 12, bottom: 0 }}>
                    <CartesianGrid stroke="var(--border)" strokeDasharray="3 5" vertical={false} />
                    <XAxis
                      dataKey={widget.x_field}
                      minTickGap={30}
                      tickFormatter={formatCategory}
                      axisLine={false}
                      tickLine={false}
                      tick={{ fill: "var(--muted)", fontSize: 11 }}
                    />
                    <YAxis
                      width={48}
                      axisLine={false}
                      tickLine={false}
                      tick={{ fill: "var(--muted)", fontSize: 11 }}
                    />
                    <Tooltip {...tooltip} />
                    <Line
                      type="monotone"
                      dataKey={widget.y_field}
                      name={seriesLabel}
                      stroke="var(--chart-1)"
                      strokeWidth={2.5}
                      dot={false}
                      activeDot={{ r: 5 }}
                    />
                  </LineChart>
                )}
              </ResponsiveContainer>
            )}
          </div>
          <footer className="widget-footer">
            <span>
              {formatDate(dataset.evidence.start_date)} — {formatDate(dataset.evidence.end_date)}*
            </span>
            <span>{pinned ? "Fixado · " : ""}* fim exclusivo</span>
          </footer>
        </>
      )}
    </article>
  );
}
