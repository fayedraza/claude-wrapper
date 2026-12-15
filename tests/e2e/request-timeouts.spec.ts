import type { Request, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';

// Epic 2 follow-ups (spec-epic-2-followups-pre-epic-3.md), the frontend rows
// of the I/O matrix: a hung backend times out, a resubmitted decompose
// supersedes the first, and closing Settings mid-propose drops the late
// result. Every LLM-backed call is intercepted with page.route() -- no real
// Claude call is made -- and held open by not fulfilling it until the test
// says so. Aborted/never-answered requests are the point here, so network
// error monitoring is skipped.

const SKIP_NETWORK_MONITORING = { annotation: [{ type: 'skipNetworkMonitoring' }] };

function fakeBlueprint(intent: string, responsibility: string) {
  return {
    intent,
    agents: [
      {
        node_id: 'main-orchestrator',
        parent_id: null,
        responsibility,
        depends_on: [],
        nodes: [],
        flight_path: [],
        estimated_tokens: 0,
        estimated_duration_seconds: 0,
        estimated_cost_usd: 0,
      },
    ],
    aggregate_estimated_tokens: 0,
    aggregate_estimated_duration_seconds: 0,
    aggregate_estimated_cost_usd: 0,
  };
}

/** Fulfil a held route; the browser may already have aborted it, which is fine. */
async function fulfilLate(route: Route, body: unknown) {
  await route
    .fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) })
    .catch(() => {});
}

test.describe('Request timeouts and cancellation', () => {
  test(
    '[P0] a decompose call that never responds times out and leaves loading',
    SKIP_NETWORK_MONITORING,
    async ({ page }) => {
      // Installed before navigation so apiFetch's setTimeout runs on the fake clock.
      await page.clock.install();
      const held: Route[] = [];
      await page.route('**/api/meta-planner/decompose', (route) => {
        held.push(route); // never fulfilled -- a hung backend
      });

      await page.goto('/');
      await page.getByLabel('Describe the task you want to get done').fill('add OAuth2 login');
      await page.getByRole('button', { name: 'Decompose task' }).click();
      await expect(page.getByRole('button', { name: 'Decomposing…' })).toBeVisible();
      await expect.poll(() => held.length).toBe(1);

      await log.step('Advance past the 300 s LLM timeout');
      await page.clock.runFor(300_000);

      await expect(page.getByText('The request timed out after 300 s', { exact: false })).toBeVisible();
      await expect(page.getByRole('button', { name: 'Decompose task' })).toBeVisible();
    },
  );

  test(
    '[P0] resubmitting while loading aborts the first decompose; only the second result shows',
    SKIP_NETWORK_MONITORING,
    async ({ page }) => {
      const held: Route[] = [];
      await page.route('**/api/meta-planner/decompose', async (route) => {
        const { intent } = route.request().postDataJSON() as { intent: string };
        if (intent === 'first intent') {
          held.push(route); // answered only after the second submit has landed
          return;
        }
        await fulfilLate(route, fakeBlueprint(intent, 'SECOND RESULT responsibility'));
      });

      await page.goto('/');
      const textarea = page.getByLabel('Describe the task you want to get done');
      await textarea.fill('first intent');
      await page.getByRole('button', { name: 'Decompose task' }).click();
      await expect.poll(() => held.length).toBe(1);

      await log.step('Resubmit a different intent while the first is pending');
      const firstAborted = page.waitForEvent(
        'requestfailed',
        (req: Request) =>
          req.url().includes('/api/meta-planner/decompose') && req.postData()?.includes('first intent') === true,
      );
      await textarea.fill('second intent');
      await page.getByRole('button', { name: 'Decomposing…' }).click();
      // The browser reports the first request as aborted -- its late
      // response can no longer reach the page.
      await firstAborted;
      await expect(page.getByText('SECOND RESULT responsibility')).toBeVisible();

      await log.step('Let the first (aborted) request answer late');
      await fulfilLate(held[0], fakeBlueprint('first intent', 'FIRST RESULT responsibility'));

      await expect(page.getByText('FIRST RESULT responsibility')).toHaveCount(0);
      await expect(page.getByText('SECOND RESULT responsibility')).toBeVisible();
    },
  );

  test('[P0] closing Settings mid-propose drops the late result', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const held: Route[] = [];
    await page.route('**/api/settings/propose', (route) => {
      held.push(route);
    });

    await page.goto('/');
    await page.getByRole('button', { name: 'Settings' }).click();
    await page.getByPlaceholder(/always use pytest/i).fill('always use pytest for tests');
    await page.getByRole('button', { name: 'Submit request' }).click();
    await expect.poll(() => held.length).toBe(1);

    await log.step('Close the drawer, then let the propose response arrive');
    const proposeAborted = page.waitForEvent('requestfailed', (req: Request) =>
      req.url().includes('/api/settings/propose'),
    );
    await page.getByRole('dialog').getByRole('button', { name: 'Close settings' }).click();
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await proposeAborted;
    await fulfilLate(held[0], {
      user_summary: 'STALE SUMMARY should never appear',
      updates: [
        {
          target_category: 'rule',
          file_path: '.claude/rules/stale-e2e-rule.md',
          content: 'stale',
          action: 'create',
        },
      ],
    });

    await log.step('Reopen: no stale summary or cards');
    await page.getByRole('button', { name: 'Settings' }).click();
    await expect(page.getByRole('button', { name: 'Submit request' })).toBeVisible();
    await expect(page.getByText('STALE SUMMARY should never appear')).toHaveCount(0);
    await expect(page.getByText('.claude/rules/stale-e2e-rule.md')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Approve & Apply' })).toHaveCount(0);
  });

  test('[P0] Escape-closing Settings mid-propose drops the late result', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const held: Route[] = [];
    await page.route('**/api/settings/propose', (route) => {
      held.push(route);
    });

    await page.goto('/');
    await page.getByRole('button', { name: 'Settings' }).click();
    await page.getByPlaceholder(/always use pytest/i).fill('always use pytest for tests');
    await page.getByRole('button', { name: 'Submit request' }).click();
    await expect.poll(() => held.length).toBe(1);

    await log.step('Escape-close, then let the propose response arrive');
    const proposeAborted = page.waitForEvent('requestfailed', (req: Request) =>
      req.url().includes('/api/settings/propose'),
    );
    await page.keyboard.press('Escape');
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await proposeAborted;
    await fulfilLate(held[0], {
      user_summary: 'STALE ESCAPE SUMMARY should never appear',
      updates: [
        { target_category: 'rule', file_path: '.claude/rules/stale-escape.md', content: 'stale', action: 'create' },
      ],
    });

    await log.step('Reopen: no stale summary or cards, not stuck loading');
    await page.getByRole('button', { name: 'Settings' }).click();
    await expect(page.getByRole('button', { name: 'Submit request' })).toBeVisible();
    await expect(page.getByText('STALE ESCAPE SUMMARY should never appear')).toHaveCount(0);
    await expect(page.getByText('.claude/rules/stale-escape.md')).toHaveCount(0);
  });

  test(
    '[P0] a Settings propose that never responds times out after 300 s and leaves loading',
    SKIP_NETWORK_MONITORING,
    async ({ page }) => {
      await page.clock.install();
      const held: Route[] = [];
      await page.route('**/api/settings/propose', (route) => {
        held.push(route); // never fulfilled
      });

      await page.goto('/');
      await page.getByRole('button', { name: 'Settings' }).click();
      await page.getByPlaceholder(/always use pytest/i).fill('always use pytest for tests');
      await page.getByRole('button', { name: 'Submit request' }).click();
      await expect(page.getByRole('button', { name: 'Thinking…' })).toBeVisible();
      await expect.poll(() => held.length).toBe(1);

      await page.clock.runFor(300_000);

      // Propose writes nothing, so it gets the plain "try again" wording.
      await expect(page.getByText('The request timed out after 300 s. The backend may be unavailable')).toBeVisible();
      await expect(page.getByRole('button', { name: 'Submit request' })).toBeVisible();
    },
  );

  test(
    '[P1] a 15 s read (list permission grants) that never responds times out',
    SKIP_NETWORK_MONITORING,
    async ({ page }) => {
      await page.clock.install();
      const held: Route[] = [];
      await page.route('**/api/permission-grants', (route) => {
        held.push(route); // never fulfilled
      });

      await page.goto('/');
      await page.getByRole('button', { name: 'Permissions' }).click();
      await expect.poll(() => held.length).toBe(1);

      await page.clock.runFor(15_000);

      await expect(page.getByText('The request timed out after 15 s', { exact: false })).toBeVisible();
    },
  );

  test(
    '[P1] a write (add grant) that times out warns it may have applied and refetches the list',
    SKIP_NETWORK_MONITORING,
    async ({ page }) => {
      await page.clock.install();
      const heldPosts: Route[] = [];
      await page.route('**/api/permission-grants', async (route) => {
        if (route.request().method() === 'POST') {
          heldPosts.push(route); // never fulfilled
          return;
        }
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ grants: [] }) });
      });

      await page.goto('/');
      await page.getByRole('button', { name: 'Permissions' }).click();
      await page.getByPlaceholder('e.g. src/config/secrets.json').fill('src/timeout-e2e.json');
      await page.getByRole('button', { name: 'Add grant' }).click();
      await expect.poll(() => heldPosts.length).toBe(1);

      const refetch = page.waitForRequest(
        (req) => req.url().includes('/api/permission-grants') && req.method() === 'GET',
      );
      await page.clock.runFor(15_000);

      await expect(page.getByText('The change may still have been applied', { exact: false })).toBeVisible();
      await refetch;
    },
  );

  test(
    '[P1] resubmitting the SAME intent while loading neither aborts nor starts a second decompose',
    SKIP_NETWORK_MONITORING,
    async ({ page }) => {
      const held: Route[] = [];
      await page.route('**/api/meta-planner/decompose', (route) => {
        held.push(route);
      });
      const failed: string[] = [];
      page.on('requestfailed', (req) => {
        if (req.url().includes('/api/meta-planner/decompose')) failed.push(req.url());
      });

      await page.goto('/');
      await page.getByLabel('Describe the task you want to get done').fill('same intent');
      await page.getByRole('button', { name: 'Decompose task' }).click();
      await expect.poll(() => held.length).toBe(1);

      await log.step('Click again with the unchanged intent');
      await page.getByRole('button', { name: 'Decomposing…' }).click();
      await page.getByRole('button', { name: 'Decomposing…' }).click();

      await log.step('The original request still completes and renders');
      await fulfilLate(held[0], fakeBlueprint('same intent', 'ONLY RESULT responsibility'));
      await expect(page.getByText('ONLY RESULT responsibility')).toBeVisible();
      expect(held).toHaveLength(1);
      expect(failed).toEqual([]);
    },
  );

  // Not covered: a body that stalls after the headers arrive. page.route()
  // can only fulfil a whole response at once (headers and body together),
  // so it can't produce a partial, stalled body.
});
