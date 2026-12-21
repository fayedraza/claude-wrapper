import { test as base, type Page } from '@playwright/test';

/**
 * Story 1.5a: the app reads the current project before it shows the task
 * box or enables the header buttons. `page.goto` and `page.reload` wait
 * until that has settled (loaded or failed), so a spec acts on the real
 * page rather than racing the loading state.
 */
export async function waitForAppReady(page: Page): Promise<void> {
  await page.locator('[data-project-state]:not([data-project-state="loading"])').waitFor();
}

export const test = base.extend({
  page: async ({ page }, use) => {
    const goto = page.goto.bind(page);
    const reload = page.reload.bind(page);
    page.goto = async (...args: Parameters<Page['goto']>) => {
      const response = await goto(...args);
      await waitForAppReady(page);
      return response;
    };
    page.reload = async (...args: Parameters<Page['reload']>) => {
      const response = await reload(...args);
      await waitForAppReady(page);
      return response;
    };
    await use(page);
  },
});
