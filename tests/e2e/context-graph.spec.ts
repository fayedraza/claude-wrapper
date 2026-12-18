import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';
import { json, startRun, view, type Status } from '../support/live-run';
import {
  NODE_HEIGHT,
  NODE_WIDTH,
  layoutContextGraph,
  segmentId,
} from '../../frontend/components/context-graph/layout';

// Story 3.4b: each agent's context graph, drawn, with its numbered route and
// a plane on the node it works from. View graph opens it in a panel that
// closes back to the list. Same fake live stream as the other run specs.

const node = (id: string, topic: string, source: string, neighbors: string[] = []) => ({
  node_id: id,
  topic,
  source,
  source_ref: source === 'codebase_file' ? `src/${id}.py` : null,
  neighbors,
  required: true,
  status: null,
  telemetry: null,
  live_stream: null,
  checkpoint_ref: null,
});

const graphNodes = [
  node('n1', 'Routes', 'codebase_file', ['n2', 'docs']),
  node('n2', 'Models', 'claude_context', ['n1']),
  node('n3', 'GitHub issues', 'mcp', ['n2']),
  node('docs', 'Auth guide', 'local_docs', ['n1']),
  node('extra', 'Extra notes', 'claude_context'),
];

const entered = (...ids: string[]) => ids.map((node_id, i) => ({ node_id, at: `2026-12-15T10:00:0${i}Z` }));

function runWith(status: Status, ids: string[], current: string | null = ids.at(-1) ?? null, runStatus = 'executing', more = {}) {
  return view({ main: status }, runStatus, {
    main: { nodes: graphNodes, flight_path: ['n1', 'n2', 'n3'], entered_nodes: entered(...ids), current_node: current, ...more },
  });
}

const panel = (page: Page) => page.getByRole('dialog', { name: 'Context graph: main' });
const drawn = (page: Page, id: string) => panel(page).locator(`[data-testid="drawn-node"][data-drawn-id="${id}"]`);
const plane = (page: Page) => panel(page).getByTestId('context-plane');

async function openPanel(page: Page) {
  await page.getByRole('button', { name: 'View graph for main' }).click();
  await expect(panel(page)).toBeVisible();
  await expect(panel(page).getByTestId('context-graph')).toBeVisible();
}

/** Records every flight the plane starts, from now on. */
async function watchFlights(page: Page) {
  await page.evaluate(() => {
    const seen: string[] = [];
    (window as unknown as { flights: string[] }).flights = seen;
    new MutationObserver((records) => {
      for (const record of records) {
        for (const added of record.addedNodes) {
          if (added instanceof HTMLElement && added.dataset.testid === 'context-plane-flight') {
            seen.push(getComputedStyle(added).animationName);
          }
        }
      }
    }).observe(document.body, { childList: true, subtree: true });
  });
}
const flights = (page: Page) => page.evaluate(() => (window as unknown as { flights: string[] }).flights);

test.describe('Context graph layout', () => {
  function expectNoOverlaps(positions: Map<string, { x: number; y: number }>) {
    const placed = [...positions.values()];
    for (const [i, a] of placed.entries()) {
      for (const b of placed.slice(i + 1)) {
        expect(Math.abs(a.x - b.x) >= NODE_WIDTH || Math.abs(a.y - b.y) >= NODE_HEIGHT).toBe(true);
      }
    }
  }

  test('[P0] route in order, off-route nodes beside their neighbour, nothing overlapping', () => {
    const layout = layoutContextGraph(graphNodes, ['n1', 'n2', 'n3'], 5);
    const at = (id: string) => layout.positions.get(id)!;
    expect(at('n1').y).toBe(at('n2').y);
    expect(at('n1').x).toBeLessThan(at('n2').x);
    expect(at('n2').x).toBeLessThan(at('n3').x);
    // Under its neighbour on the route; the loose one at the end.
    expect(at('docs').x).toBe(at('n1').x);
    expect(at('docs').y).toBeGreaterThan(at('n1').y);
    expect(at('extra').y).toBeGreaterThan(at('docs').y);
    expectNoOverlaps(layout.positions);
    // Each neighbour pair once, minus the ones the route draws.
    expect(layout.links.map((pair) => [...pair].sort().join('-')).sort()).toEqual(['docs-n1']);
    expect([...layout.segments.keys()]).toEqual([segmentId('n1', 'n2'), segmentId('n2', 'n3')]);
  });

  test('[P0] twenty nodes, several off the route, at any width', () => {
    const many = Array.from({ length: 20 }, (_, i) => ({
      node_id: `c${i}`,
      neighbors: i >= 8 ? [`c${i % 3}`, `c${i - 1}`] : i > 0 ? [`c${i - 1}`] : [],
    }));
    const route = Array.from({ length: 8 }, (_, i) => `c${i}`);
    for (const columns of [1, 2, 3, 4, 5]) {
      const layout = layoutContextGraph([...many, { node_id: 'alone', neighbors: [] }], route, columns);
      expect(layout.positions.size).toBe(21);
      expectNoOverlaps(layout.positions);
      // No route line runs through a node.
      for (const points of layout.segments.values()) {
        for (const { x, y } of points.slice(1, -1)) {
          const behind = [...layout.positions.values()].filter(
            (p) => x > p.x && x < p.x + NODE_WIDTH && y > p.y && y < p.y + NODE_HEIGHT,
          );
          expect(behind).toEqual([]);
        }
      }
    }
  });

  test('[P1] no route, damaged links and repeats', () => {
    const layout = layoutContextGraph(
      [
        { node_id: 'a', neighbors: ['a', 'ghost', 'b'] },
        { node_id: 'b', neighbors: ['a'] },
      ],
      ['ghost', 'a', 'a'],
    );
    expect(layout.route).toEqual(['a']);
    expect(layout.positions.size).toBe(2);
    expect(layout.links).toEqual([['a', 'b']]);
    expect(layoutContextGraph([], []).positions.size).toBe(0);
  });
});

test.describe('Drawn context graph', () => {
  test('[P0] the plane flies to each node reported, without the view jumping', async ({ page }) => {
    const live = await startRun(page, runWith('executing', []));
    await openPanel(page);

    await log.step('Nothing reported: the route, numbered, and no plane');
    await expect(drawn(page, 'n2').getByText('Route stop 2', { exact: false })).toBeAttached();
    await expect(drawn(page, 'docs').getByText(/Route stop/)).toHaveCount(0);
    await expect(drawn(page, 'n1')).toContainText('Codebase file');
    await expect(drawn(page, 'n3')).toContainText('MCP server');
    await expect(drawn(page, 'docs')).toContainText('Local docs');
    await expect(drawn(page, 'n2')).toContainText('Claude context');
    await expect(drawn(page, 'n1')).toContainText('Not reached yet');
    await expect(plane(page)).toHaveCount(0);
    await expect(panel(page).locator('.react-flow__edge-route.is-upcoming')).toHaveCount(2);
    await expect(panel(page).locator('.react-flow__edge-link')).toHaveCount(1);

    await log.step('First node: the plane is placed there');
    await live.send(runWith('executing', ['n1']));
    await expect(drawn(page, 'n1').getByTestId('context-plane')).toBeVisible();
    await expect(drawn(page, 'n1')).toContainText('Working from this now');

    await log.step('Next node: it flies there, the segment behind it solid');
    const viewport = panel(page).locator('.react-flow__viewport');
    const before = await viewport.getAttribute('style');
    const n3Box = await drawn(page, 'n3').boundingBox();
    await watchFlights(page);
    const sent = Date.now();
    await live.send(runWith('executing', ['n1', 'n2']));
    await expect(drawn(page, 'n2').getByTestId('context-plane')).toBeVisible({ timeout: 1000 });
    expect(Date.now() - sent).toBeLessThan(1500);
    expect(await flights(page)).toEqual(['context-plane-fly']);
    await expect(plane(page)).toHaveCount(1);
    await expect(drawn(page, 'n1')).toContainText('Passed');
    await expect(panel(page).locator('.react-flow__edge-route.is-passed')).toHaveCount(1);
    await expect(panel(page).locator('.react-flow__edge-route.is-upcoming')).toHaveCount(1);
    expect(await viewport.getAttribute('style')).toBe(before);
    expect(await drawn(page, 'n3').boundingBox()).toEqual(n3Box);

    await log.step('Completed: landed on the last node, route solid');
    await live.send(runWith('completed', ['n1', 'n2', 'n3'], null, 'completed'), { end: true });
    await expect(drawn(page, 'n3').getByTestId('context-plane')).toHaveAttribute('data-plane', 'landed');
    await expect(drawn(page, 'n3')).toContainText('Landed here');
    await expect(panel(page).locator('.react-flow__node[data-id="n3"]')).toHaveAttribute('aria-label', /Passed, Landed here$/);
    await expect(panel(page).locator('.react-flow__edge-route.is-passed')).toHaveCount(2);
    await expect(drawn(page, 'docs')).toContainText('Not reported');
  });

  test('[P0] off the plan or out of order: the plane flies there and the node says so', async ({ page }) => {
    const live = await startRun(page, runWith('executing', ['n1']));
    await openPanel(page);
    await live.send(runWith('executing', ['n1', 'extra']));

    await expect(drawn(page, 'extra').getByTestId('context-plane')).toBeVisible();
    await expect(drawn(page, 'extra')).toContainText('Entered off the planned path');
    await expect(panel(page).locator('.react-flow__edge-detour')).toHaveCount(1);
    await expect(panel(page).locator('.react-flow__edge-route.is-passed')).toHaveCount(0);

    await live.send(runWith('executing', ['n1', 'extra', 'n3']));
    await expect(drawn(page, 'n3').getByTestId('context-plane')).toBeVisible();
    await expect(drawn(page, 'n3').getByTestId('drawn-node-off-plan')).toHaveCount(0);
    // Skipped n2: planned, but not next on the plan.
    await expect(drawn(page, 'n3')).toContainText('Entered out of the planned order');
    await expect(panel(page).locator('.react-flow__node[data-id="n3"]')).toHaveAttribute(
      'aria-label',
      'Route stop 3, GitHub issues, MCP server, Working from this now, Entered out of the planned order',
    );
    await expect(drawn(page, 'n1').getByTestId('drawn-node-out-of-order')).toHaveCount(0);
    await expect(panel(page).locator('.react-flow__edge-detour')).toHaveCount(2);
  });

  for (const status of ['cancelled', 'failed'] as const) {
    test(`[P0] ${status}: the plane stays where it stopped`, async ({ page }) => {
      await startRun(page, runWith(status, ['n1', 'n2'], 'n2', status), { end: true });
      await openPanel(page);

      await expect(drawn(page, 'n2').getByTestId('context-plane')).toHaveAttribute('data-plane', 'here');
      await expect(drawn(page, 'n2')).toContainText('Stopped here');
      await expect(plane(page)).toHaveCount(1);
    });
  }

  test('[P0] no plane without a record: never reported, never started, before flight paths', async ({ page }) => {
    const live = await startRun(page, runWith('completed', [], null, 'completed'));
    await openPanel(page);
    await expect(drawn(page, 'n1')).toBeVisible();
    await expect(plane(page)).toHaveCount(0);
    await expect(panel(page).getByText('Route stop 1', { exact: false })).toBeAttached();

    await live.send(runWith('cancelled', [], null, 'cancelled', { started_at: null }));
    await expect(drawn(page, 'n1')).not.toContainText('Not reported');
    await expect(plane(page)).toHaveCount(0);

    // A run from before Story 3.4: no path, no record.
    await live.send(view({ main: 'completed' }, 'completed'));
    await expect(panel(page).locator('[data-testid="drawn-node"][data-drawn-id="code"]')).toContainText('Auth module');
    await expect(plane(page)).toHaveCount(0);
    await expect(panel(page).getByText(/Route stop/)).toHaveCount(0);
  });

  test('[P1] an agent with no context nodes says so', async ({ page }) => {
    await startRun(page, runWith('executing', []));
    await page.getByRole('button', { name: 'View graph for docs-worker' }).click();
    const dialog = page.getByRole('dialog', { name: 'Context graph: docs-worker' });
    await expect(dialog.getByText('No context nodes for this agent.')).toBeVisible();
    await expect(dialog.getByTestId('context-graph')).toHaveCount(0);
  });

  test('[P0] the run details draw the graph above the list', async ({ page }) => {
    await startRun(page, runWith('executing', ['n1']));
    await page.getByRole('button', { name: 'Show details of main' }).click();
    const row = page.getByTestId('run-agent-main');
    await expect(row.getByTestId('context-graph')).toBeVisible();
    await expect(row.getByTestId('context-graph').getByTestId('context-plane')).toBeVisible();
    await expect(row.getByTestId('context-node')).toHaveCount(5);
    // Drawn nodes never pose as list cards.
    await expect(row.getByTestId('context-graph').locator('[data-node-id]')).toHaveCount(0);
  });

  test('[P0] the plan screen draws each graph and its route, with no plane', async ({ page }) => {
    const planned = (node_id: string, parent_id: string | null, nodes: unknown[], flight_path: string[]) => ({
      node_id, parent_id, depends_on: [], responsibility: `${node_id} work`, nodes, flight_path,
      estimated_tokens: 1, estimated_duration_seconds: 1, estimated_cost_usd: 0.01,
    });
    await page.route('**/api/meta-planner/decompose', (route: Route) =>
      route.fulfill(json({
        plan_id: 'p', intent: 'x', aggregate_estimated_tokens: 1, aggregate_estimated_duration_seconds: 1, aggregate_estimated_cost_usd: 0.01,
        agents: [planned('main', null, graphNodes, ['n1', 'n2', 'n3']), planned('worker', 'main', [], [])],
      })),
    );
    await page.goto('/');
    await page.getByLabel('Describe the task you want to get done').fill('x');
    await page.getByRole('button', { name: 'Decompose task' }).click();
    await page.getByText('main work').click();

    const graph = page.getByTestId('context-graph');
    await expect(graph).toBeVisible();
    await expect(graph.locator('[data-testid="drawn-node"]')).toHaveCount(5);
    await expect(graph.locator('.react-flow__edge-route.is-planned')).toHaveCount(2);
    await expect(graph.getByTestId('context-plane')).toHaveCount(0);
    await expect(page.getByTestId('context-node')).toHaveCount(5);

    // The graph's own buttons don't fold the card.
    await graph.getByRole('button', { name: /zoom in/i }).focus();
    await page.keyboard.press('Enter');
    await expect(graph).toBeVisible();
  });
});

test.describe('View graph panel', () => {
  test('[P0] opens on that agent; Close and Escape return to its button in the list', async ({ page }) => {
    await startRun(page, runWith('executing', ['n1']));
    const button = page.getByRole('button', { name: 'View graph for main' });

    await button.click();
    await expect(panel(page)).toBeVisible();
    await expect(panel(page).getByRole('button', { name: 'Close', exact: true })).toBeFocused();
    await expect(page).toHaveURL(/\?run=run-1$/);
    await expect(page.getByRole('group', { name: /^Canvas/ })).toHaveCount(0);

    await panel(page).getByRole('button', { name: 'Close', exact: true }).click();
    await expect(panel(page)).toHaveCount(0);
    await expect(button).toBeFocused();
    await expect(page.getByRole('button', { name: 'list', exact: true })).toHaveAttribute('aria-pressed', 'true');

    await page.keyboard.press('Enter');
    await expect(panel(page)).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(panel(page)).toHaveCount(0);
    await expect(button).toBeFocused();
  });

  test('[P0] a click beside the panel closes it, focus back on its button', async ({ page }) => {
    await startRun(page, runWith('executing', ['n1']));
    await openPanel(page);
    await page.mouse.click(20, 400);
    await expect(panel(page)).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'View graph for main' })).toBeFocused();
  });

  test('[P0] the page behind is inert and still while the panel is open', async ({ page }) => {
    await startRun(page, runWith('executing', ['n1']));
    await openPanel(page);
    const button = page.getByRole('button', { name: 'View graph for main' });
    expect(await button.evaluate((el) => el.closest('[inert]') !== null)).toBe(true);
    expect(await page.evaluate(() => getComputedStyle(document.documentElement).overflow)).toBe('hidden');

    await page.keyboard.press('Escape');
    expect(await button.evaluate((el) => el.closest('[inert]') !== null)).toBe(false);
    expect(await page.evaluate(() => getComputedStyle(document.documentElement).overflow)).not.toBe('hidden');
  });

  test('[P0] closes for good when its agent leaves the run', async ({ page }) => {
    const live = await startRun(page, runWith('executing', ['n1']));
    await openPanel(page);
    const without = runWith('executing', ['n1']);
    without.agents = without.agents.filter((agent) => agent.agent_id !== 'main');
    await live.send(without);

    await expect(panel(page)).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'list', exact: true })).toBeFocused();
    // Back again, it stays closed until asked for.
    await live.send(runWith('executing', ['n1', 'n2']));
    await expect(page.getByTestId('run-agent-main')).toBeVisible();
    await expect(panel(page)).toHaveCount(0);
  });

  test('[P1] keeps focus inside while open', async ({ page }) => {
    await startRun(page, runWith('executing', ['n1']));
    await openPanel(page);
    for (let i = 0; i < 8; i++) {
      await page.keyboard.press('Tab');
      expect(await panel(page).evaluate((el) => el.contains(document.activeElement))).toBe(true);
    }
  });

  test('[P1] reduced motion: no flight, the plane is placed directly', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    const live = await startRun(page, runWith('executing', ['n1']));
    await openPanel(page);
    await watchFlights(page);

    await live.send(runWith('executing', ['n1', 'n2']));
    await expect(drawn(page, 'n2').getByTestId('context-plane')).toBeVisible();
    expect(await flights(page)).toEqual([]);
    const dot = drawn(page, 'n2').locator('.rounded-full[aria-hidden="true"]');
    expect(await dot.evaluate((el) => getComputedStyle(el).animationName)).toBe('none');
  });

  test('[P1] usable on a phone-sized window', async ({ page }) => {
    await startRun(page, runWith('executing', ['n1']));
    await page.setViewportSize({ width: 375, height: 720 });
    await openPanel(page);

    await expect(panel(page).getByRole('button', { name: 'Close', exact: true })).toBeInViewport();
    await expect(drawn(page, 'n1')).toBeInViewport();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
    await panel(page).getByRole('button', { name: 'Close', exact: true }).click();
    await expect(panel(page)).toHaveCount(0);
  });
});

test.describe('Context graph on a touch screen', () => {
  test.use({ hasTouch: true, isMobile: true, viewport: { width: 375, height: 700 } });

  /** A one-finger swipe down, `from` the given point. */
  async function swipe(page: Page, from: { x: number; y: number }) {
    const client = await page.context().newCDPSession(page);
    // Touch events one by one: Chromium's ready-made swipe does nothing on Linux.
    const touch = (type: 'touchStart' | 'touchMove' | 'touchEnd', y?: number) =>
      client.send('Input.dispatchTouchEvent', { type, touchPoints: y === undefined ? [] : [{ x: from.x, y }] });
    await touch('touchStart', from.y);
    for (let moved = 10; moved <= 150; moved += 10) await touch('touchMove', from.y + moved);
    await touch('touchEnd');
  }

  test('[P1] inline, a one-finger swipe scrolls the page, not the graph', async ({ page }) => {
    await startRun(page, runWith('executing', ['n1']));
    await page.getByRole('button', { name: 'Show details of main' }).click();
    const graph = page.getByTestId('run-agent-main').getByTestId('context-graph');
    await expect(graph.getByTestId('context-plane')).toBeVisible();
    await graph.evaluate((element) => element.scrollIntoView({ block: 'start' }));
    const viewport = graph.locator('.react-flow__viewport');
    const before = await viewport.getAttribute('style');
    const box = (await graph.boundingBox())!;
    const start = await page.evaluate(() => window.scrollY);
    expect(start).toBeGreaterThan(200);

    await swipe(page, { x: box.x + box.width / 2, y: box.y + 30 });

    await expect.poll(() => page.evaluate(() => window.scrollY)).toBeLessThan(start - 60);
    expect(await viewport.getAttribute('style')).toBe(before);
  });

  test('[P1] in the panel, a one-finger swipe moves the graph', async ({ page }) => {
    await startRun(page, runWith('executing', ['n1']));
    await openPanel(page);
    const graph = panel(page).getByTestId('context-graph');
    await expect(graph.getByTestId('context-plane')).toBeVisible();
    const viewport = graph.locator('.react-flow__viewport');
    const before = await viewport.getAttribute('style');
    const box = (await graph.boundingBox())!;

    await swipe(page, { x: box.x + box.width / 2, y: box.y + 30 });

    await expect.poll(() => viewport.getAttribute('style')).not.toBe(before);
  });
});
