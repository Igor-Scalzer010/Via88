import { test, expect } from "@playwright/test";
import { SessionSchema } from "../../src/lib/contracts.generated";
test("real FastAPI, DuckDB and LangGraph retain the exact follow-up cohort and pinned results", async ({
  page,
}) => {
  await page.goto("/");
  // The first real proxy request includes a cold Next.js route compilation.
  await expect(page.getByTestId("widget-metric").first()).toBeVisible({ timeout: 45000 });
  await expect(page.getByRole("group", { name: "Barras de resultados por UF" })).toBeVisible();
  await page.screenshot({ path: "../tmp/via-overview-desktop.png", fullPage: true });
  await page
    .getByLabel("Pergunte sobre os dados")
    .fill("Quais foram as cinco rodovias com mais acidentes nos últimos três anos?");
  await page.getByRole("button", { name: "Enviar pergunta", exact: true }).click();
  await expect(page.getByTestId("widget-bar_chart")).toHaveCount(1);
  const narrative = page.locator(".message-assistant").last();
  await expect(narrative.locator("p")).toHaveCount(2);
  await expect(narrative.locator("p").first()).toContainText("O ranking destaca");
  await expect(narrative.locator("p strong")).toHaveCount(1);
  await expect(narrative.locator("p").last()).toContainText("Consultei o período");
  const id = await page.evaluate(() => localStorage.getItem("via-session"));
  const before = SessionSchema.parse(await (await page.request.get(`/api/sessions/${id}`)).json());
  const ranking = before.latest_analysis?.datasets[0];
  expect(ranking?.query.group_by).toBe("road_uf");
  const keys = new Set(ranking?.rows.map((row) => String(row.key)));
  const pinnedWidget = before.dashboard.widgets.find((widget) => widget.type === "bar_chart");
  expect(pinnedWidget).toBeDefined();
  await page
    .getByTestId("widget-bar_chart")
    .getByRole("button", { name: /^Fixar resultado / })
    .click();
  await expect(
    page.getByTestId("widget-bar_chart").getByRole("button", { name: /^Desafixar / }),
  ).toBeVisible();
  const card = page.getByTestId("widget-bar_chart");
  await card.hover();
  const handle = await card.locator(".drag-handle").boundingBox();
  if (!handle) throw new Error("Drag handle unavailable");
  await page.mouse.move(handle.x + handle.width / 2, handle.y + handle.height / 2);
  await page.mouse.down();
  await page.mouse.move(handle.x + handle.width / 2 + 90, handle.y + handle.height / 2 + 70, {
    steps: 12,
  });
  await page.mouse.up();
  const readLayout = async () =>
    SessionSchema.parse(
      await (await page.request.get(`/api/sessions/${id}`)).json(),
    ).dashboard.layouts.lg?.find((item) => item.i === pinnedWidget?.id);
  await expect.poll(readLayout).toBeDefined();
  const moved = await readLayout();
  expect((moved?.x ?? 0) > 0 || (moved?.y ?? 0) > 0).toBe(true);
  const item = page.locator(".react-grid-item").filter({ has: card });
  const resize = await item.locator(".react-resizable-handle-se").boundingBox();
  if (!resize) throw new Error("Resize handle unavailable");
  await page.mouse.move(resize.x + resize.width / 2, resize.y + resize.height / 2);
  await page.mouse.down();
  await page.mouse.move(resize.x + resize.width / 2 + 85, resize.y + resize.height / 2 + 65, {
    steps: 12,
  });
  await page.mouse.up();
  await expect
    .poll(async () => {
      const value = await readLayout();
      return value?.w !== moved?.w || value?.h !== moved?.h;
    })
    .toBe(true);
  const resized = await readLayout();
  await page
    .getByLabel("Pergunte sobre os dados")
    .fill("Desses trechos, quais tiveram mais acidentes com vítimas graves?");
  await page.getByRole("button", { name: "Enviar pergunta", exact: true }).click();
  await expect(page.getByTestId("widget-bar_chart")).toHaveCount(2);
  const after = SessionSchema.parse(await (await page.request.get(`/api/sessions/${id}`)).json());
  const followup = after.latest_analysis?.datasets[0];
  expect(followup?.query.metric).toBe("accidents_with_severe");
  expect(followup?.query.cohort?.keys.slice().sort()).toEqual([...keys].sort());
  expect(followup?.rows.every((row) => keys.has(String(row.key)))).toBe(true);
  expect(after.dashboard.pinned_widget_ids).toContain(pinnedWidget?.id);
  expect(after.datasets.find((dataset) => dataset.id === pinnedWidget?.dataset_id)).toEqual(
    before.datasets.find((dataset) => dataset.id === pinnedWidget?.dataset_id),
  );
  await page.reload();
  await expect(page.getByTestId("widget-bar_chart")).toHaveCount(2);
  await expect(page.getByRole("button", { name: /^Desafixar / })).toHaveCount(1);
  expect(await readLayout()).toEqual(resized);
  await page
    .getByLabel("Pergunte sobre os dados")
    .fill("Adicione um mapa de calor por dia e hora e um gráfico de barras por UF, só para SP.");
  await page.getByRole("button", { name: "Enviar pergunta", exact: true }).click();
  await expect(page.getByText(/Adicionei 2 gráficos no painel/)).toBeVisible({ timeout: 20000 });
  await expect(page.getByTestId("widget-heatmap")).toHaveCount(1);
  await expect(page.getByTestId("widget-bar_chart")).toHaveCount(3);
  const withCharts = SessionSchema.parse(
    await (await page.request.get(`/api/sessions/${id}`)).json(),
  );
  expect(withCharts.dashboard.widgets.slice(0, -2)).toEqual(after.dashboard.widgets);
  expect(withCharts.dashboard.widgets.slice(-2).map(({ type }) => type)).toEqual([
    "heatmap",
    "bar_chart",
  ]);
  expect(withCharts.active_filters).toEqual(after.active_filters);
  await page.getByLabel("Pergunte sobre os dados").fill("Qual foi o ano com mais acidentes?");
  await page.getByRole("button", { name: "Enviar pergunta", exact: true }).click();
  const direct = page.locator(".message-assistant").last();
  await expect(direct).toContainText(/total observado, com .+ acidentes/);
  await expect(direct.locator("p")).toHaveCount(1);
  const afterAnswer = SessionSchema.parse(
    await (await page.request.get(`/api/sessions/${id}`)).json(),
  );
  expect(afterAnswer.latest_analysis?.dashboard_actions).toEqual([]);
  expect(afterAnswer.latest_analysis?.evidence).toHaveLength(1);
  expect(afterAnswer.dashboard).toEqual(withCharts.dashboard);
  expect(afterAnswer.active_filters).toEqual(withCharts.active_filters);
  await page.reload();
  await expect(direct).toContainText("total observado");
  await expect(page.getByTestId("widget-bar_chart")).toHaveCount(3);
  expect(await readLayout()).toEqual(resized);
  await page
    .getByTestId("widget-heatmap")
    .getByRole("button", { name: /^Ver fontes: / })
    .click();
  await expect(page.getByText("EVIDÊNCIA DA ANÁLISE")).toBeVisible();
  await page.getByRole("button", { name: "Fechar", exact: true }).click();
  await page.getByLabel("Pergunte sobre os dados").fill(
    "Monte um novo dashboard com os estados SP, ES e BA. " +
      "Use um gráfico para mostrar a evolução dos acidentes mensal por UF. " +
      "Um gráfico para mostrar por tipo de acidente e outro para mostrar o total de cada UF.",
  );
  await page.getByRole("button", { name: "Enviar pergunta", exact: true }).click();
  await expect(page.getByText(/Refiz o painel com 3 gráficos/)).toBeVisible({ timeout: 20000 });
  await expect(page.getByTestId("widget-heatmap")).toHaveCount(0);
  const rebuilt = SessionSchema.parse(await (await page.request.get(`/api/sessions/${id}`)).json());
  expect(rebuilt.dashboard.widgets[0]).toEqual(pinnedWidget);
  expect(rebuilt.dashboard.widgets.slice(1).map(({ type }) => type)).toEqual([
    "multi_line_chart",
    "donut_chart",
    "bar_chart",
  ]);
  expect(rebuilt.dashboard.pinned_widget_ids).toEqual([pinnedWidget?.id]);
  expect(rebuilt.active_filters).toEqual(withCharts.active_filters);
  await page.reload();
  await expect(page.getByTestId("widget-bar_chart")).toHaveCount(2);
  await expect(page.getByTestId("widget-multi_line_chart")).toHaveCount(1);
  await expect(page.getByTestId("widget-donut_chart")).toHaveCount(1);
  await expect(page.getByRole("button", { name: /^Desafixar / })).toHaveCount(1);
  expect(await readLayout()).toEqual(resized);
  await page.screenshot({ path: "../tmp/via-dashboard-desktop.png", fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole("button", { name: "Painel", exact: true }).click();
  await expect(page.getByTestId("widget-bar_chart").first()).toBeVisible();
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1),
  ).toBe(true);
  await page.screenshot({ path: "../tmp/via-dashboard-mobile.png", fullPage: true });
});

test("answers whether the saved monthly line sums the states in its scope", async ({ page }) => {
  await page.goto("/");
  const input = page.getByLabel("Pergunte sobre os dados");
  const send = page.getByRole("button", { name: "Enviar pergunta", exact: true });
  await page.getByRole("button", { name: "Nova investigação", exact: true }).click({
    timeout: 45000,
  });
  await expect(page.getByTestId("widget-metric").first()).toBeVisible({ timeout: 45000 });
  await input.fill(
    "Monte um novo dashboard com 2 gráficos para mostrar a evolução dos acidentes em ES, SP e BA",
  );
  await send.click();
  await expect(page.getByText(/Refiz o painel com 2 gráficos/)).toBeVisible({ timeout: 20000 });
  await expect(page.getByTestId("widget-line_chart")).toHaveCount(1);
  const id = await page.evaluate(() => localStorage.getItem("via-session"));
  const readSession = async () =>
    SessionSchema.parse(await (await page.request.get(`/api/sessions/${id}`)).json());
  const before = await readSession();
  await page.reload();
  await input.fill("Esse acidente por mês é a soma dos acidentes dos estados no recorte?");
  await send.click();
  const answer = page.locator(".message-assistant").last();
  await expect(answer).toContainText("Sim. Cada ponto do gráfico “Acidentes por mês” soma", {
    timeout: 20000,
  });
  await expect(answer).toContainText("UF ES, SP, BA");
  const after = await readSession();
  expect(after.latest_analysis?.dashboard_actions).toEqual([]);
  expect(after.latest_analysis?.evidence).toHaveLength(1);
  expect(after.dashboard).toEqual(before.dashboard);
});
