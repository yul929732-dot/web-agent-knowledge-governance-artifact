import { expect, test } from "@playwright/test";

test("defaults to English and toggles back to Chinese", async ({ page }) => {
  // 明确模拟后端离线，避免测试依赖本机配置或真实模型凭据。
  await page.route("**/api/v1/**", (route) =>
    route.fulfill({ status: 503, json: { detail: "offline fixture" } }),
  );
  await page.goto("/");

  // 英文是默认语言：示例数据标记、四问标签都是英文。
  const top = page.locator("header").first();
  await expect(top.getByText("sample data", { exact: true })).toBeVisible();
  await expect(
    page.getByRole("button", { name: "EN", exact: true }),
  ).toHaveAttribute("aria-pressed", "true");
  await expect(
    page.getByText("Conformance", { exact: true }).first(),
  ).toBeVisible();
  await expect(
    page.getByText("Causal effect", { exact: true }).first(),
  ).toBeVisible();

  // 切回中文：入口恢复，中文文案不变，标题与持久化跟着变。
  await page.getByRole("button", { name: "中", exact: true }).click();
  await expect(top.getByText("示例数据", { exact: true })).toBeVisible();
  await expect(
    page.getByText("因果效应", { exact: true }).first(),
  ).toBeVisible();
  await expect(page).toHaveTitle("WKG 本地研究 Console");

  await page.reload();
  await expect(top.getByText("示例数据", { exact: true })).toBeVisible();
  await expect(page).toHaveTitle("WKG 本地研究 Console");
});
