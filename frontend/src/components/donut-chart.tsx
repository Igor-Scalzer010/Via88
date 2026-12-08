import type { EChartsOption } from "echarts";
import { useMemo } from "react";
import type { Dataset } from "@/lib/contracts.generated";
import { number } from "@/lib/utils";
import EChart from "@/components/ui/echarts";

export function DonutChart({
  data,
  labelField,
  valueField,
  valueLabel,
  title,
  formatLabel,
}: {
  data: Dataset["rows"];
  labelField: string;
  valueField: string;
  valueLabel: string;
  title: string;
  formatLabel?: (label: string) => string;
}) {
  const { slices, option } = useMemo(() => {
    const slices = data.flatMap((row) => {
      const value = row[valueField];
      if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return [];
      const label = String(row[labelField] ?? "Sem classificação");
      return [{ id: String(row.key ?? label), name: formatLabel?.(label) ?? label, value }];
    });
    const option: EChartsOption | null = slices.some(({ value }) => value > 0)
      ? {
          tooltip: {
            trigger: "item",
            confine: true,
            valueFormatter: (value) => (typeof value === "number" ? number.format(value) : "—"),
          },
          series: [
            {
              name: valueLabel,
              type: "pie",
              radius: ["51%", "80%"],
              padAngle: 3,
              label: { show: false },
              labelLine: { show: false },
              data: slices,
            },
          ],
        }
      : null;
    return { slices, option };
  }, [data, labelField, valueField, valueLabel, formatLabel]);

  return (
    <EChart option={option}>
      {option ? (
        <dl aria-label={title} className="w-full text-xs">
          {slices.map(({ id, name, value }) => (
            <div key={id} className="flex justify-between gap-4 py-1">
              <dt>{name}</dt>
              <dd aria-label={valueLabel} className="tabular-nums">
                {number.format(value)}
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
