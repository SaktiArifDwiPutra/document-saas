import { expect, test } from "@playwright/test";

test("landing page renders M10 Indonesian-first entry when unauthenticated", async ({ page }) => {
  await page.route("**/api/v1/auth/refresh", async (route) => {
    await route.fulfill({
      status: 401,
      contentType: "application/json",
      body: JSON.stringify({
        success: false,
        error: { code: "UNAUTHENTICATED", message: "Sesi belum aktif." },
      }),
    });
  });

  await page.goto("/");
  await expect(
    page.getByRole("heading", {
      name: "Penyusunan Dokumen Berbasis Sumber dengan Persetujuan Manusia",
    }),
  ).toBeVisible();
  await expect(page.getByRole("link", { name: "Masuk ke Ruang Kerja" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Daftar Akun Baru" })).toBeVisible();
});
