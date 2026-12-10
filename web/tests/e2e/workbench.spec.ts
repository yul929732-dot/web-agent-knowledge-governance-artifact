import { expect, test } from "@playwright/test";

test.beforeEach(async ({ page }) => {
  // 默认语言是英文；这条用例覆盖中文工作台，先固定回中文。
  await page.addInitScript(() => {
    window.localStorage.setItem("wkg.lang", "zh");
  });
});

test("the default workbench renders a trace", async ({ page }) => {
  // 明确模拟后端离线，避免测试依赖本机配置或真实模型凭据。
  await page.route("**/api/v1/**", (route) =>
    route.fulfill({ status: 503, json: { detail: "offline fixture" } }),
  );
  await page.goto("/");
  await expect(page.getByText("示例数据", { exact: true })).toBeVisible();
  await expect(page.getByRole("tree")).toBeVisible();
  await expect(page.getByRole("treeitem").first()).toBeVisible();
});
