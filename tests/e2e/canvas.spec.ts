import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';
import { activeCall, json, mcpNode, startRun, toolCall, view } from '../support/live-run';
import { CARD_HEIGHT, CARD_WIDTH, edgeId, layoutAgents } from '../../frontend/components/canvas/layout';

// Story 3.3: the run as a map of its agents, live, next to the list.

const card = (page: Page, id: string) => page.getByTestId(`card-${id}`);
const node = (page: Page, id: string) => page.getByRole('button', { name: new RegExp(`^${id},`) });
const details = (page: Page) => page.getByRole('list', { name: 'Selected agent' });
// The run canvas only: an agent's details draw its own context graph too.
const canvas = (page: Page) => page.getByRole('group', { name: /^Canvas/ });
const typed = { main: { task_type: 'coordinate' }, 'api-worker': { task_type: 'build' } };

async function openCanvas(page: Page) {
  await page.getByRole('button', { name: 'canvas', exact: true }).click();
  await expect(card(page, 'main')).toBeVisible();
}

test.describe('Canvas layout', () => {
  type Agents = Parameters<typeof layoutAgents>[0];

  /** Every rule a layout must keep: no overlaps, dependencies above, and no
   * arrow running behind a card it doesn't belong to. */
  function check(agents: Agents, columns?: number) {
    const { cards, routes } = layoutAgents(agents, columns);
    const placed = [...cards];
    expect(placed.length).toBe(agents.length);
    for (const [i, [, a]] of placed.entries()) {
      for (const [, b] of placed.slice(i + 1)) {
        expect(Math.abs(a.x - b.x) >= CARD_WIDTH || Math.abs(a.y - b.y) >= CARD_HEIGHT).toBe(true);
      }
    }
    for (const { agent_id, depends_on } of agents) {
      for (const dep of depends_on) {
        expect(cards.get(agent_id)!.y).toBeGreaterThan(cards.get(dep)!.y);
        const points = routes.get(edgeId(dep, agent_id))!;
        // One pair of points for every row passed on the way.
        const rowsApart = (cards.get(agent_id)!.y - cards.get(dep)!.y) / (CARD_HEIGHT + 72);
        expect(points.length).toBe((rowsApart - 1) * 2);
        for (const { x, y } of points) {
          const behind = placed.filter(([, c]) => x > c.x && x < c.x + CARD_WIDTH && y >= c.y && y <= c.y + CARD_HEIGHT);
          expect(behind).toEqual([]);
        }
      }
    }
    return { cards, routes };
  }

  test('[P0] an arrow that skips a level goes around the card between', () => {
    const { routes } = check([
      { agent_id: 'a', depends_on: [] },
      { agent_id: 'b', depends_on: ['a'] },
      { agent_id: 'c', depends_on: ['b', 'a'] },
    ]);
    expect(routes.get('a->c')!.length).toBe(2);
  });

  test('[P0] large and tangled runs keep every rule, at any width', () => {
    const tangled = Array.from({ length: 20 }, (_, i) => ({
      agent_id: `a${i}`,
      depends_on: i < 3 ? [] : [...new Set([`a${Math.floor(i / 3)}`, `a${i % 3}`, `a${i - 1}`])].filter((d) => d !== `a${i}`),
    }));
    const wide = Array.from({ length: 20 }, (_, i) => ({ agent_id: `w${i}`, depends_on: i < 19 ? [] : ['w0', 'w7'] }));
    for (const agents of [tangled, wide]) for (const columns of [2, 4, 5]) check(agents, columns);
    // Five cards and the two lanes beside them, not twenty cards.
    expect(layoutAgents(wide, 5).width).toBeLessThan(7 * CARD_WIDTH);
  });

  test('[P1] one agent, independent agents, and damaged links', () => {
    expect(layoutAgents([{ agent_id: 'a', depends_on: [] }]).cards.size).toBe(1);
    const { cards, routes } = check(['a', 'b', 'c'].map((agent_id) => ({ agent_id, depends_on: [] })));
    expect(new Set([...cards.values()].map((p) => p.y)).size).toBe(1);
    expect(routes.size).toBe(0);
    const damaged = layoutAgents([
      { agent_id: 'a', depends_on: ['b', 'ghost'] },
      { agent_id: 'b', depends_on: ['a', 'b'] },
    ]);
    expect(damaged.cards.size).toBe(2);
  });
});

test.describe('Run canvas', () => {
  test('[P0] shows agents, types and arrows, and follows the run live', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing', typed));
    await openCanvas(page);

    await expect(card(page, 'main')).toHaveAttribute('data-status', 'executing');
    await expect(card(page, 'main').getByText('coordinate')).toBeVisible();
    await expect(node(page, 'api-worker')).toHaveAccessibleName('api-worker, build, planned, after main');
    // One dependency in this run, so one arrow.
    await expect(canvas(page).locator('.react-flow__edge')).toHaveCount(1);
    await expect(canvas(page).locator('.react-flow__edge.animated')).toHaveCount(0);

    await log.step('A change reaches the cards and the arrow, and nothing moves');
    const before = await card(page, 'api-worker').boundingBox();
    const { opens } = await live.state();
    await live.send(view({ main: 'completed', 'api-worker': 'executing' }, 'executing', typed));
    await expect(card(page, 'main')).toHaveAttribute('data-status', 'completed');
    await expect(card(page, 'main').getByText('Tokens 1.5k · estimated 500')).toBeVisible();
    await expect(canvas(page).locator('.react-flow__edge.animated')).toHaveCount(1);
    expect(await card(page, 'api-worker').boundingBox()).toEqual(before);

    await log.step('Switching back keeps the run and its connection');
    await page.getByRole('button', { name: 'list', exact: true }).click();
    await expect(page.getByTestId('run-agent-api-worker')).toHaveAttribute('data-status', 'executing');
    await expect(canvas(page)).toHaveCount(0);
    expect((await live.state()).opens).toBe(opens);
  });

  test('[P0] a card names the MCP servers its agent uses, and the one it is calling', async ({ page }) => {
    // Story 4.1c: one truncated line, labelled existing in text.
    const servers = { nodes: [mcpNode('github'), mcpNode('db')] };
    const live = await startRun(page, view({ main: 'executing' }, 'executing', { ...typed, main: { ...typed.main, ...servers } }));
    await openCanvas(page);
    const mcp = card(page, 'main').getByTestId('card-mcp');
    await expect(mcp).toHaveText('MCP: github (existing), db (existing)');
    await expect(mcp).toHaveAttribute('title', 'MCP: github (existing), db (existing)');
    // Read with the card, after React Flow's keyboard help.
    await expect(node(page, 'main')).toHaveAccessibleDescription(/MCP: github \(existing\), db \(existing\)$/);
    // A plain agent has no MCP line.
    await expect(card(page, 'api-worker').getByTestId('card-mcp')).toHaveCount(0);
    const before = await card(page, 'main').boundingBox();

    await log.step('While a call runs, the card says so; its size stays');
    await live.send(
      view({ main: 'executing' }, 'executing', {
        ...typed,
        main: { ...typed.main, ...servers, active_tool_calls: [activeCall('github', 'search_issues', '2026-12-21T10:00:00Z')] },
      }),
    );
    await expect(mcp).toHaveText('MCP: github (existing), db (existing) · calling github › search_issues');
    // The description stays the server list only.
    await expect(node(page, 'main')).toHaveAccessibleDescription(/MCP: github \(existing\), db \(existing\)$/);
    expect(await card(page, 'main').boundingBox()).toEqual(before);

    await log.step('A server that failed to start is left out; a finished run keeps the line');
    await live.send(
      view({ main: 'completed' }, 'executing', {
        ...typed,
        main: {
          ...typed.main,
          ...servers,
          tool_calls: [toolCall('github', 'search_issues', 'ok')],
          server_problems: ["Couldn't start db: its command wasn't found"],
          unavailable_servers: [{ server: 'db', scope: 'user', reason_kind: 'failed_to_start' }],
          active_tool_calls: [activeCall('github', 'slow', '2026-12-21T10:00:00Z')],
        },
      }),
    );
    await expect(mcp).toHaveText('MCP: github (existing)');
    // The card keeps its size; the run's server list above the canvas may change height.
    const after = await card(page, 'main').boundingBox();
    expect({ width: after?.width, height: after?.height }).toEqual({ width: before?.width, height: before?.height });
  });

  test('[P1] a server a call could not use is left off the card, whatever the reason', async ({ page }) => {
    // `git` shares a start with `github`; only the one named is left off.
    const servers = { nodes: [mcpNode('git'), mcpNode('github')] };
    const live = await startRun(page, view({ main: 'executing' }, 'executing', { main: servers }));
    await openCanvas(page);
    const mcp = card(page, 'main').getByTestId('card-mcp');
    await expect(mcp).toHaveText('MCP: git (existing), github (existing)');
    for (const reason_kind of ['failed_to_start', 'not_configured', 'moved_scope', 'stopped']) {
      await live.send(
        view({ main: 'executing' }, 'executing', {
          main: { ...servers, unavailable_servers: [{ server: 'git', scope: 'user', reason_kind }] },
        }),
      );
      await expect(mcp).toHaveText('MCP: github (existing)');
      await live.send(view({ main: 'executing' }, 'executing', { main: servers }));
      await expect(mcp).toHaveText('MCP: git (existing), github (existing)');
    }
  });

  test('[P1] a card with tokens, cancelled tokens and an MCP line keeps its size and its status', async ({ page }) => {
    await startRun(
      page,
      view({ main: 'completed' }, 'executing', {
        main: { nodes: [mcpNode('github')], cancelled_input_tokens: 500, cancelled_output_tokens: 20 },
      }),
    );
    await openCanvas(page);
    const main = card(page, 'main');
    await expect(main.getByText(/cancelled$/).first()).toBeVisible();
    await expect(main.getByTestId('card-mcp')).toHaveText('MCP: github (existing)');
    // Its own size, before the canvas zoom.
    expect(await main.evaluate((el) => [(el as HTMLElement).offsetWidth, (el as HTMLElement).offsetHeight])).toEqual([
      CARD_WIDTH,
      CARD_HEIGHT,
    ]);
    // The status chip still sits inside the card.
    const box = (await main.boundingBox())!;
    const chip = (await main.getByText('completed', { exact: true }).boundingBox())!;
    expect(chip.y + chip.height).toBeLessThanOrEqual(box.y + box.height);
    expect(chip.y).toBeGreaterThanOrEqual(box.y);
  });

  test('[P0] an agent can be selected, read and stopped by keyboard', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing', typed));
    const stops: string[] = [];
    await page.route('**/stop', (route: Route) => {
      stops.push(new URL(route.request().url()).pathname);
      return route.fulfill(json({}));
    });
    await openCanvas(page);
    await expect(page.getByText('Select an agent to see its task, files and result.')).toBeVisible();

    await node(page, 'main').focus();
    await page.keyboard.press('Enter');
    await expect(node(page, 'main')).toHaveAttribute('aria-pressed', 'true');
    await expect(details(page).getByText('Task: main work')).toBeVisible();
    await expect(details(page).getByTestId('context-node').getByText('backend/auth.py')).toBeVisible();

    await details(page).getByRole('button', { name: 'Stop main' }).focus();
    await page.keyboard.press('Enter');
    await live.send(view({ main: 'cancelled', 'api-worker': 'cancelled' }, 'executing', { main: { error: 'Stopped by you' } }));
    await expect(details(page).getByText('Stopped by you')).toBeVisible();
    await expect(details(page).getByText('main', { exact: true })).toBeFocused();
    expect(stops).toEqual(['/api/runs/run-1/agents/main/stop']);

    await log.step('Selecting another agent replaces the details');
    await node(page, 'api-worker').focus();
    await page.keyboard.press('Space');
    await expect(details(page).getByText('Uses results from: main')).toBeVisible();
    await expect(details(page).getByRole('listitem')).toHaveCount(1);
  });

  test('[P0] Back to list leaves the canvas', async ({ page }) => {
    await startRun(page, view({ main: 'completed', 'api-worker': 'executing' }, 'executing'));
    await openCanvas(page);

    await page.getByRole('button', { name: 'Back to list' }).click();

    await expect(page).toHaveURL(/\?run=run-1$/);
    await expect(canvas(page)).toHaveCount(0);
    await expect(page.getByTestId('run-agent-api-worker')).toBeVisible();
    await expect(page.getByRole('button', { name: 'list', exact: true })).toBeFocused();
  });

  test('[P0] the canvas survives a refresh, and an unknown view is the list', async ({ page }) => {
    const run = view({ main: 'completed', 'api-worker': 'completed', 'docs-worker': 'completed' }, 'completed');
    await page.route('**/api/runs/run-1/events', (route: Route) =>
      route.fulfill({ status: 200, contentType: 'text/event-stream', body: `event: run\ndata: ${JSON.stringify(run)}\n\n` }),
    );
    await page.goto('/?run=run-1&view=canvas');
    await expect(card(page, 'docs-worker')).toBeVisible();
    await page.reload();
    await expect(card(page, 'docs-worker')).toBeVisible();

    await page.goto('/?run=run-1&view=odd');
    await expect(page.getByTestId('run-agent-docs-worker')).toBeVisible();
    await expect(canvas(page)).toHaveCount(0);
  });

  test('[P1] a dropped connection keeps the canvas and says so', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await openCanvas(page);

    await live.drop();

    await expect(page.getByText('Live updates dropped. Reconnecting…')).toBeVisible();
    await expect(card(page, 'main')).toHaveAttribute('data-status', 'executing');
  });

  /** A finished run of `count` agents; `links` are [from, to]. */
  async function openRun(page: Page, count: number, links: [number, number][] = []) {
    const run = {
      run_id: 'big', plan_id: 'p', intent: 'x', model: 'm', model_source: null, status: 'completed',
      created_at: '2026-12-15T10:00:00Z', finished_at: '2026-12-15T10:05:00Z',
      agents: Array.from({ length: count }, (_, i) => ({
        agent_id: `agent-${i}`, responsibility: 'r', task_type: 'build', nodes: [], status: 'completed', result: 'x', error: null,
        depends_on: links.filter(([, to]) => to === i).map(([from]) => `agent-${from}`),
        input_tokens: 1, output_tokens: 1, started_at: null, finished_at: null,
      })),
    };
    await page.route('**/api/runs/big/events', (route: Route) =>
      route.fulfill({ status: 200, contentType: 'text/event-stream', body: `event: run\ndata: ${JSON.stringify(run)}\n\n` }),
    );
    await page.goto('/?run=big&view=canvas');
    await expect(card(page, 'agent-0')).toBeVisible();
    await page.getByRole('group', { name: /^Canvas/ }).scrollIntoViewIfNeeded();
  }

  async function expectAllVisible(page: Page, count: number) {
    for (let i = 0; i < count; i++) await expect(card(page, `agent-${i}`)).toBeInViewport({ ratio: 0.95 });
  }

  test('[P0] a big run fits on screen, and again after the window changes', async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await openRun(page, 20);
    await expect(canvas(page).locator('.react-flow__edge')).toHaveCount(0);
    await expectAllVisible(page, 20);
    expect((await card(page, 'agent-0').boundingBox())!.width).toBeGreaterThan(120);

    await page.setViewportSize({ width: 375, height: 720 });
    await page.getByRole('group', { name: /^Canvas/ }).scrollIntoViewIfNeeded();
    await expectAllVisible(page, 20);
  });

  test('[P1] a single agent is a single card', async ({ page }) => {
    await openRun(page, 1);
    await expectAllVisible(page, 1);
    await expect(canvas(page).locator('.react-flow__node')).toHaveCount(1);
  });

  test('[P1] Space still scrolls the page', async ({ page }) => {
    await page.setViewportSize({ width: 1000, height: 500 });
    await openRun(page, 3);
    await page.evaluate(() => { window.scrollTo(0, 0); (document.activeElement as HTMLElement | null)?.blur(); });
    await page.keyboard.press('Space');
    await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(50);
  });

  test('[P1] cards describe only what can be done with them', async ({ page }) => {
    await openRun(page, 2, [[0, 1]]);
    await expect(node(page, 'agent-1')).toHaveAccessibleDescription(
      "Press Enter or Space to show this agent's details, and Escape to clear them.",
    );
    await node(page, 'agent-1').focus();
    await page.keyboard.press('Enter');
    await expect(details(page)).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(details(page)).toHaveCount(0);
  });

  test.describe('on a touch screen', () => {
    test.use({ hasTouch: true, isMobile: true, viewport: { width: 375, height: 700 } });

    test('[P1] a one-finger swipe scrolls the page, not the canvas', async ({ page }) => {
      await openRun(page, 6);
      const canvas = page.getByRole('group', { name: /^Canvas/ });
      // Canvas at the top of the window, so the whole swipe stays inside it.
      await canvas.evaluate((element) => element.scrollIntoView({ block: 'start' }));
      const view = canvas.locator('.react-flow__viewport');
      const before = await view.getAttribute('style');
      const box = (await canvas.boundingBox())!;
      // Downwards: there is always page above the canvas to come back to.
      const from = { x: box.x + box.width / 2, y: box.y + 60 };
      expect(await page.evaluate(({ x, y }) => document.elementFromPoint(x, y)?.closest('.react-flow') !== null, from)).toBe(true);
      const start = await page.evaluate(() => window.scrollY);
      expect(start).toBeGreaterThan(250);

      const client = await page.context().newCDPSession(page);
      // Touch events one by one: Chromium's ready-made swipe does nothing on Linux.
      const touch = (type: 'touchStart' | 'touchMove' | 'touchEnd', y?: number) =>
        client.send('Input.dispatchTouchEvent', { type, touchPoints: y === undefined ? [] : [{ x: from.x, y }] });
      await touch('touchStart', from.y);
      for (let moved = 10; moved <= 200; moved += 10) await touch('touchMove', from.y + moved);
      await touch('touchEnd');

      await expect.poll(() => page.evaluate(() => window.scrollY)).toBeLessThan(start - 100);
      expect(await view.getAttribute('style')).toBe(before);
    });
  });

  test('[P1] works on a phone-sized window', async ({ page }) => {
    await startRun(page, view({ main: 'executing' }, 'executing'));
    await page.setViewportSize({ width: 375, height: 720 });
    await openCanvas(page);

    await page.getByRole('group', { name: /^Canvas/ }).scrollIntoViewIfNeeded();
    for (const id of ['main', 'api-worker', 'docs-worker']) await expect(card(page, id)).toBeInViewport({ ratio: 0.9 });
    await node(page, 'main').click();
    await expect(details(page).getByText('Task: main work')).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
  });

  test('[P1] the arrow stands still when reduced motion is preferred', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await startRun(page, view({ main: 'completed', 'api-worker': 'executing' }, 'executing'));
    await openCanvas(page);

    const path = canvas(page).locator('.react-flow__edge.animated path').first();
    await expect(path).toHaveCSS('animation-name', 'none');
  });

  test('[P0] the plan shows types and links before anything runs', async ({ page }) => {
    const planned = (node_id: string, task_type: string, depends_on: string[]) => ({
      node_id, task_type, depends_on, parent_id: node_id === 'main' ? null : 'main', responsibility: `${node_id} work`,
      nodes: [], flight_path: [], estimated_tokens: 1, estimated_duration_seconds: 1, estimated_cost_usd: 0.01,
    });
    await page.route('**/api/meta-planner/decompose', (route: Route) =>
      route.fulfill(json({
        plan_id: 'p', intent: 'x', aggregate_estimated_tokens: 1, aggregate_estimated_duration_seconds: 1, aggregate_estimated_cost_usd: 0.01,
        agents: [planned('main', 'coordinate', []), planned('checker', 'test', ['main'])],
      })),
    );
    await page.goto('/');
    await page.getByLabel('Describe the task you want to get done').fill('x');
    await page.getByRole('button', { name: 'Decompose task' }).click();

    await expect(page.getByText('coordinate', { exact: true })).toBeVisible();
    await expect(page.getByText('test', { exact: true })).toBeVisible();
    await expect(page.getByText('Uses results from main')).toBeVisible();
  });
});
