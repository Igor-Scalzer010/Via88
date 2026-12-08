import { render, screen, fireEvent } from "@testing-library/react";
import type { ReactNode } from "react";
import { expect, it, vi } from "vitest";
import { WidgetCard } from "../../src/components/widget";
import { dataset, result } from "../fixtures";

vi.mock("../../src/components/ui/echarts", () => ({
  default: ({ children }: { children: ReactNode }) => children,
}));

it("localizes saved widget dates and omits date and status captions", () => {
  const action = result.dashboard_actions[0];
  if (action.action === "remove") throw new Error("fixture");
  const partial = { ...dataset, evidence: { ...dataset.evidence, coverage: "partial" as const } };
  const props = {
    dataset: partial,
    pinned: true,
    locked: true,
    onPin: vi.fn(),
    onRemove: vi.fn(),
    onFilter: vi.fn(),
  };
  const description = "Contagem de acidentes. Período [2023-01-01, 2026-01-01).";
  const localized = "Contagem de acidentes. Período de 01/01/2023 a 01/01/2026.";
  const { rerender } = render(<WidgetCard {...props} widget={{ ...action.widget, description }} />);
  expect(screen.getByText(localized)).toBeInTheDocument();
  expect(screen.queryByText("Cobertura parcial")).not.toBeInTheDocument();
  expect(screen.queryByText("Dados ANTT")).not.toBeInTheDocument();
  expect(screen.queryByText(/fixado/i)).not.toBeInTheDocument();
  const chart = result.dashboard_actions[1];
  if (chart.action === "remove") throw new Error("fixture");
  rerender(<WidgetCard {...props} widget={{ ...chart.widget, description }} />);
  expect(screen.getByText(localized)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Exibir tabela" })).not.toBeInTheDocument();
  expect(screen.queryByText("Cobertura parcial")).not.toBeInTheDocument();
  expect(screen.queryByText("01/01/2023 — 01/01/2026")).not.toBeInTheDocument();
  expect(screen.queryByText(/fim exclusivo|fixado/i)).not.toBeInTheDocument();
  const pinButton = screen.getByRole("button", { name: /^Desafixar / });
  expect(pinButton).toHaveAttribute("aria-pressed", "true");
});
it("renders metrics from query results and exposes source evidence", () => {
  const action = result.dashboard_actions[0];
  if (action.action === "remove") throw new Error("fixture");
  const pin = vi.fn();
  render(
    <WidgetCard
      widget={action.widget}
      dataset={{
        ...dataset,
        metric_evidence: [
          {
            metric: "accidents",
            definition: "Contagem de acidentes",
            coverage: "observed",
            total: 20,
            warnings: [],
          },
          {
            metric: "severe_injuries",
            definition: "Pessoas gravemente feridas",
            coverage: "none",
            total: null,
            warnings: ["Contagem de feridos graves indisponível."],
          },
        ],
      }}
      pinned={false}
      locked={true}
      onPin={pin}
      onRemove={vi.fn()}
      onFilter={vi.fn()}
    />,
  );
  expect(screen.getByText("20")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Fixar resultado Total de acidentes" }));
  expect(pin).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole("button", { name: "Ver fontes: Total de acidentes" }));
  expect(screen.getByText("01/01/2023 a 01/01/2026")).toBeInTheDocument();
  expect(screen.getByText("snapshot_test")).toBeInTheDocument();
  expect(screen.getByText("Pessoas gravemente feridas")).toBeInTheDocument();
  expect(screen.getByText("Indisponível")).toBeInTheDocument();
  expect(screen.getByText("Contagem de feridos graves indisponível.")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: /ANTT/ })).toHaveAttribute(
    "href",
    "https://dados.antt.gov.br/dataset/acidentes-rodovias",
  );
});
it("distinguishes unknown metric values from an observed zero", () => {
  const action = result.dashboard_actions[0];
  if (action.action === "remove") throw new Error("fixture");
  const { rerender } = render(
    <WidgetCard
      widget={action.widget}
      dataset={{ ...dataset, rows: [{ key: "total", label: "Total", value: null }] }}
      pinned={false}
      locked={true}
      onPin={vi.fn()}
      onRemove={vi.fn()}
      onFilter={vi.fn()}
    />,
  );
  expect(screen.getByText("Sem informação")).toBeInTheDocument();
  rerender(
    <WidgetCard
      widget={action.widget}
      dataset={{ ...dataset, rows: [{ key: "total", label: "Total", value: 0 }] }}
      pinned={false}
      locked={true}
      onPin={vi.fn()}
      onRemove={vi.fn()}
      onFilter={vi.fn()}
    />,
  );
  expect(screen.getByText("0")).toBeInTheDocument();
});

it("shows the saved scope percentages even when the donut's query omits categories", () => {
  render(
    <WidgetCard
      widget={{
        id: "donut",
        type: "donut_chart",
        title: "Acidentes por tipo",
        dataset_id: dataset.id,
        description: "",
        x_field: "label",
        y_field: "value",
        sort: null,
        show_percentage: true,
      }}
      dataset={{
        ...dataset,
        query: { ...dataset.query, group_by: "accident_type" },
        rows: [
          { key: "rear", label: "Colisão traseira", value: 830 },
          { key: "side", label: "Colisão lateral", value: 460 },
        ],
        metric_evidence: [
          {
            metric: "accidents",
            definition: "Contagem de acidentes",
            coverage: "observed",
            total: 3559,
            warnings: [],
          },
        ],
      }}
      pinned={false}
      locked={true}
      onPin={vi.fn()}
      onRemove={vi.fn()}
      onFilter={vi.fn()}
    />,
  );
  expect(screen.getByText("23,32%")).toBeInTheDocument();
  expect(screen.getByText("12,92%")).toBeInTheDocument();
  expect(screen.getByText("Demais categorias")).toBeInTheDocument();
  expect(screen.getByText("63,75%")).toBeInTheDocument();
  expect(screen.queryByText("830")).not.toBeInTheDocument();
});
