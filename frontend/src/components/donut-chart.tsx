import type { EChartsOption } from "echarts";
import { useMemo } from "react";
import type { Dataset } from "@/lib/contracts.generated";
import { number } from "@/lib/utils";
import EChart from "@/components/ui/echarts";

const percent = new Intl.NumberFormat("pt-BR", { style: "percent", maximumFractionDigits: 2 });

export function DonutChart({
  data,
  labelField,
  valueField,
  valueLabel,
  title,
  formatLabel,
  percentageTotal,
}: {
  data: Dataset["rows"];
  labelField: string;
  valueField: string;
  valueLabel: string;
  title: string;
  formatLabel?: (label: string) => string;
  percentageTotal?: number | null;
}) {
  const { slices, option, formatValue, displayLabel } = useMemo(() => {
    const slices = data.flatMap((row) => {
      const value = row[valueField];
      if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return [];
      const label = String(row[labelField] ?? "Sem classificação");
      return [{ id: `category:${row.key ?? label}`, name: formatLabel?.(label) ?? label, value }];
    });
    const visible = slices.reduce((sum, { value }) => sum + value, 0);
    const showPercent =
      typeof percentageTotal === "number" && 0 < visible && visible <= percentageTotal;
    if (showPercent && visible < percentageTotal) {
      // Account for categories omitted by the saved query's limit.
      slices.push({ id: "remaining", name: "Demais categorias", value: percentageTotal - visible });
    }
    const displayLabel = showPercent ? "Percentual do total no recorte" : valueLabel;
    const formatValue = (value: unknown) => {
      if (typeof value !== "number") return "—";
      return showPercent ? percent.format(value / percentageTotal) : number.format(value);
    };
    const option: EChartsOption | null =
      visible > 0
        ? {
            tooltip: {
              trigger: "item",
              confine: true,
              valueFormatter: formatValue,
            },
            series: [
              {
                name: displayLabel,
                type: "pie",
                radius: ["51%", "80%"],
                padAngle: 3,
                minShowLabelAngle: 16,
                label: {
                  show: showPercent,
                  position: "inside",
                  formatter: ({ value }) => formatValue(value),
                },
                labelLine: { show: false },
                data: slices,
              },
            ],
          }
        : null;
    return { slices, option, formatValue, displayLabel };
  }, [data, labelField, valueField, valueLabel, formatLabel, percentageTotal]);

  return (
    <EChart option={option}>
      {option ? (
        <dl aria-label={title} className="w-full text-xs">
          {slices.map(({ id, name, value }) => (
            <div key={id} className="flex justify-between gap-4 py-1">
              <dt>{name}</dt>
              <dd aria-label={displayLabel} className="tabular-nums">
                {formatValue(value)}
              </dd>
            </div>
          ))}
        </dl>
      ) : (
        <p className="grid h-full place-items-center text-xs muted">
          Nenhum valor positivo para exibir.
        </p>
      )}
    </EChart>
  );
}
