import type { Page, Route } from '@playwright/test';
import { test, expect } from '../support/merged-fixtures';
import { json, startRun, view } from '../support/live-run';

// Story 3.8: an agent waiting on a question opens the drawer in its question
// framing, by itself or from its row's "? Question" button, and the answer
// resumes it; every row's Reasoning button opens the same drawer to show the
// agent's live reasoning. Backend calls are mocked with page.route(); live
// updates come from the fake stream in live-run.ts. No real Claude call, no
// Redis.

const row = (page: Page, id: string) => page.getByTestId(`run-agent-${id}`);
const drawer = (page: Page) => page.getByTestId('trouble-drawer');
const SKIP_NETWORK_MONITORING = { annotation: [{ type: 'skipNetworkMonitoring' }] };

const THOUGHT = 'Cookie or header is the developer\'s call; the code allows both.';
const QUESTION = 'Should refresh tokens go in an HttpOnly cookie or a header?';
const CONTEXT = 'Building login for the shop. A cookie is safer from scripts; a header is simpler for the mobile app.';

function asking(agentId = 'main', more: Record<string, unknown> = {}) {
  return view({ main: 'executing', [agentId]: 'waiting_input' }, 'executing', {
    [agentId]: {
      question: QUESTION,
      question_context: CONTEXT,
      thinking: THOUGHT,
      thinking_available: true,
      input_tokens: 1200,
      output_tokens: 34,
      tokens_estimated: true,
      ...more,
    },
  });
}

test.describe('Questions: answer or stop', () => {
  test('[P0] the drawer opens by itself with the question, figures, reasoning, Send and Stop', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'), { clockTime: '2026-12-15T10:02:05Z' });
    await expect(drawer(page)).toHaveCount(0);

    await live.send(asking());
    const dialog = page.getByRole('dialog', { name: 'main' });
    await expect(dialog).toBeVisible();
    await expect(dialog).toHaveAttribute('data-framing', 'question');
    await expect(dialog.getByText('waiting on your input')).toBeVisible();
    await expect(dialog.getByTestId('question-card')).toContainText('Blocked until you answer');
    await expect(dialog.getByTestId('question-text')).toHaveText(QUESTION);
    await expect(dialog.getByTestId('question-context')).toContainText(CONTEXT);
    await expect(dialog.getByTestId('trouble-stats')).toContainText('at least 1,234');
    await expect(dialog.getByTestId('trouble-stats')).toContainText('2m 5s');
    await expect(dialog.getByTestId('trouble-reasoning')).toContainText(THOUGHT);
    await expect(dialog.getByText('Not ready to answer? You can stop the agent instead.')).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Send' })).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Stop main' })).toBeVisible();
    // No cancel in this framing.
    await expect(dialog.getByRole('button', { name: 'Cancel this agent' })).toHaveCount(0);
    await expect(dialog.getByLabel('Your answer')).toBeFocused();
  });

  test('[P0] closing leaves it waiting, with a ring, the question and a Question button', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await live.send(asking());
    await expect(drawer(page)).toBeVisible();

    await page.keyboard.press('Escape');
    await expect(drawer(page)).toHaveCount(0);
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'waiting_input');
    await expect(row(page, 'main').getByText('waiting on your input', { exact: true })).toBeVisible();
    await expect(row(page, 'main').getByTestId('agent-summary')).toHaveText(`Blocked on a decision: ${QUESTION}`);

    // A later update doesn't open it again by itself.
    await live.send(asking('main', { output_tokens: 40 }));
    await expect(drawer(page)).toHaveCount(0);

    const question = page.getByRole('button', { name: 'Answer the question from main' });
    await question.focus();
    await page.keyboard.press('Enter');
    await expect(drawer(page)).toBeVisible();
    // Focus stays inside: Tab from the last control goes back to the first.
    await drawer(page).getByRole('button', { name: 'Stop main' }).focus();
    await page.keyboard.press('Tab');
    await expect(drawer(page).getByRole('button', { name: 'Close' })).toBeFocused();
    await drawer(page).getByRole('button', { name: 'Close' }).click();
    await expect(drawer(page)).toHaveCount(0);
    await expect(question).toBeFocused();
  });

  test('[P0] Cmd/Ctrl+Enter in the answer field sends it', async ({ page }) => {
    await startRun(page, view({ main: 'executing' }, 'executing')).then((live) => live.send(asking()));
    const bodies: unknown[] = [];
    await page.route('**/api/runs/run-1/agents/main/answer', (route: Route) => {
      bodies.push(route.request().postDataJSON());
      return route.fulfill(json({}));
    });
    const field = drawer(page).getByLabel('Your answer');
    await field.fill('HttpOnly cookie');
    await field.press('Control+Enter');
    await expect(drawer(page)).toHaveCount(0);
    expect(bodies).toEqual([{ answer: 'HttpOnly cookie' }]);
  });

  test('[P0] one press of Send works while the answer field still has focus', async ({ page }) => {
    await startRun(page, view({ main: 'executing' }, 'executing')).then((live) => live.send(asking()));
    const bodies: unknown[] = [];
    await page.route('**/api/runs/run-1/agents/main/answer', (route: Route) => {
      bodies.push(route.request().postDataJSON());
      return route.fulfill(json({}));
    });
    const field = drawer(page).getByLabel('Your answer');
    await field.click();
    await page.keyboard.type('Use a cookie');
    await expect(field).toBeFocused();
    const send = drawer(page).getByRole('button', { name: 'Send' });
    const box = await send.boundingBox();
    await page.mouse.move(box!.x + box!.width / 2, box!.y + box!.height / 2);
    await page.mouse.down();
    // Pressing Send leaves focus in the field, so nothing moves under the press.
    await expect(field).toBeFocused();
    await page.mouse.up();
    await expect(drawer(page)).toHaveCount(0);
    expect(bodies).toEqual([{ answer: 'Use a cookie' }]);
  });

  test('[P1] Send uses the text in the field even if the last edit has not reached the page yet', async ({ page }) => {
    await startRun(page, view({ main: 'executing' }, 'executing')).then((live) => live.send(asking()));
    const bodies: unknown[] = [];
    await page.route('**/api/runs/run-1/agents/main/answer', (route: Route) => {
      bodies.push(route.request().postDataJSON());
      return route.fulfill(json({}));
    });
    const field = drawer(page).getByLabel('Your answer');
    await field.fill('cookie');
    // As a system text correction can: change the field without an input event.
    await field.evaluate((el: HTMLTextAreaElement) => { el.value = 'HttpOnly cookie'; });
    await drawer(page).getByRole('button', { name: 'Send' }).click();
    await expect(drawer(page)).toHaveCount(0);
    expect(bodies).toEqual([{ answer: 'HttpOnly cookie' }]);
  });

  test('[P0] an answer is sent and the drawer goes as it resumes', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    const bodies: unknown[] = [];
    await page.route('**/api/runs/run-1/agents/main/answer', (route: Route) => {
      bodies.push(route.request().postDataJSON());
      return route.fulfill(json({}));
    });
    await live.send(asking());

    await drawer(page).getByLabel('Your answer').fill('HttpOnly cookie');
    await drawer(page).getByRole('button', { name: 'Send' }).click();
    await expect(drawer(page)).toHaveCount(0);
    expect(bodies).toEqual([{ answer: 'HttpOnly cookie' }]);

    await live.send(view({ main: 'executing' }, 'executing'));
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');
    await expect(page.getByRole('button', { name: 'Answer the question from main' })).toHaveCount(0);
  });

  test('[P0] an empty answer is not sent', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    const posts: string[] = [];
    await page.route('**/api/runs/run-1/agents/main/answer', (route: Route) => {
      posts.push(route.request().url());
      return route.fulfill(json({}));
    });
    await live.send(asking());

    await drawer(page).getByLabel('Your answer').fill('   ');
    await drawer(page).getByRole('button', { name: 'Send' }).click();
    await expect(drawer(page).getByRole('alert')).toHaveText('Write an answer first.');
    await expect(drawer(page).getByLabel('Your answer')).toBeFocused();
    expect(posts).toEqual([]);
  });

  test('[P0] Stop stops it, only while it is still waiting', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    const posts: string[] = [];
    await page.route('**/api/runs/run-1/agents/main/stop-waiting', (route: Route) => {
      posts.push(new URL(route.request().url()).pathname);
      return route.fulfill(json({}));
    });
    await live.send(asking());

    await drawer(page).getByRole('button', { name: 'Stop main' }).click();
    await expect(drawer(page)).toHaveCount(0);
    expect(posts).toEqual(['/api/runs/run-1/agents/main/stop-waiting']);
    await live.send(
      view({ main: 'cancelled', 'api-worker': 'cancelled' }, 'executing', {
        main: { error: 'Stopped by you' },
        'api-worker': { error: 'Not run because you stopped main.' },
      }),
    );
    await expect(row(page, 'main').getByTestId('agent-summary')).toHaveText('Stopped by you');
  });

  test('[P0] an answer that loses to a stop shows why and leaves the drawer usable', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await page.route('**/api/runs/run-1/agents/main/answer', (route: Route) =>
      route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({
          error_code: 'runs.not_waiting_input',
          message: "This agent isn't waiting for an answer any more.",
          node_id: null,
        }),
      }),
    );
    await live.send(asking());

    await drawer(page).getByLabel('Your answer').fill('cookie');
    await drawer(page).getByRole('button', { name: 'Send' }).click();
    await expect(drawer(page).getByRole('alert')).toHaveText("Not sent. This agent isn't waiting for an answer any more.");
    await expect(drawer(page).getByLabel('Your answer')).toHaveValue('cookie');
    await expect(drawer(page).getByRole('button', { name: 'Send' })).toBeVisible();
  });

  test('[P0] a Stop that loses to an answer from elsewhere shows why and stops nothing', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    const plainStops: string[] = [];
    await page.route('**/api/runs/run-1/agents/main/stop', (route: Route) => {
      plainStops.push(route.request().url());
      return route.fulfill(json({}));
    });
    await page.route('**/api/runs/run-1/agents/main/stop-waiting', (route: Route) =>
      route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({
          error_code: 'runs.not_waiting_input',
          message: "This agent isn't waiting for an answer any more.",
          node_id: null,
        }),
      }),
    );
    await live.send(asking());

    await drawer(page).getByRole('button', { name: 'Stop main' }).click();
    await expect(drawer(page).getByRole('alert')).toHaveText("Not stopped. This agent isn't waiting for an answer any more.");
    await expect(drawer(page)).toBeVisible();
    expect(plainStops).toEqual([]);
  });

  test('[P1] a reply that arrives after it asked again is ignored', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    await page.route('**/api/runs/run-1/agents/main/answer', async (route: Route) => {
      await held;
      await route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({ error_code: 'runs.not_waiting_input', message: 'Too late.', node_id: null }),
      });
    });
    await live.send(asking());
    await drawer(page).getByLabel('Your answer').fill('cookie');
    await drawer(page).getByRole('button', { name: 'Send' }).click();
    await expect(drawer(page).getByRole('button', { name: 'Sending…' })).toBeVisible();

    await live.send(asking('main', { question: 'Which expiry?' }));
    await expect(drawer(page).getByTestId('question-text')).toHaveText('Which expiry?');
    const answered = page.waitForResponse('**/api/runs/run-1/agents/main/answer');
    release();
    await answered;
    // A later update renders after the old reply was handled.
    await live.send(asking('main', { question: 'Which expiry?', output_tokens: 99 }));
    await expect(drawer(page).getByTestId('trouble-stats')).toContainText('1,299');
    // The old request's 409 didn't land on the new question.
    await expect(drawer(page).getByRole('alert')).toHaveCount(0);
    await expect(drawer(page).getByRole('button', { name: 'Send' })).toBeVisible();
  });

  test('[P1] a 422 shows a plain message', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await page.route('**/api/runs/run-1/agents/main/answer', (route: Route) =>
      route.fulfill({
        status: 422,
        contentType: 'application/json',
        body: JSON.stringify({ detail: [{ loc: ['body', 'answer'], msg: 'Value error', type: 'value_error' }] }),
      }),
    );
    await live.send(asking());
    await drawer(page).getByLabel('Your answer').fill('cookie');
    await drawer(page).getByRole('button', { name: 'Send' }).click();
    await expect(drawer(page).getByRole('alert')).toHaveText(
      'Not sent. The answer must have text and be at most 10,000 characters.',
    );
    await expect(drawer(page).getByLabel('Your answer')).toHaveAttribute('maxlength', '10000');
  });

  test('[P1] asking again before an update in between still opens the drawer', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await live.send(asking());
    await page.keyboard.press('Escape');
    await expect(drawer(page)).toHaveCount(0);

    // Answered elsewhere and asked again, with no executing update seen.
    await live.send(asking('main', { question: 'Which expiry?' }));
    await expect(drawer(page)).toBeVisible();
    await expect(drawer(page).getByTestId('question-text')).toHaveText('Which expiry?');
  });

  test('[P1] another agent asking while a drawer is open is announced as a question', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing', 'docs-worker': 'executing' }, 'executing'));
    await live.send(asking());
    await expect(page.getByRole('dialog', { name: 'main' })).toBeVisible();

    await live.send(
      view({ main: 'waiting_input', 'docs-worker': 'waiting_input' }, 'executing', {
        main: { question: QUESTION },
        'docs-worker': { question: 'Which docs format?' },
      }),
    );
    await expect(drawer(page).getByText('docs-worker has a question for you.')).toBeAttached();
  });

  test('[P1] an answer typed and sent is cleared', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await page.route('**/api/runs/run-1/agents/main/answer', (route: Route) => route.fulfill(json({})));
    await live.send(asking());
    await drawer(page).getByLabel('Your answer').fill('cookie');
    await drawer(page).getByRole('button', { name: 'Send' }).click();
    await expect(drawer(page)).toHaveCount(0);

    await live.send(view({ main: 'executing' }, 'executing'));
    await live.send(asking('main', { question: 'Which expiry?' }));
    await expect(drawer(page).getByLabel('Your answer')).toHaveValue('');
  });

  test('[P1] asking again resets the drawer to the new question', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await page.route('**/api/runs/run-1/agents/main/answer', (route: Route) =>
      route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ error_code: 'runs.store_unavailable', message: 'Redis is not reachable.', node_id: null }),
      }),
    );
    await live.send(asking());
    await drawer(page).getByLabel('Your answer').fill('cookie');
    await drawer(page).getByRole('button', { name: 'Send' }).click();
    await expect(drawer(page).getByRole('alert')).toHaveText('Not sent. Redis is not reachable.');

    await live.send(asking('main', { question: 'Which expiry?' }));
    await expect(drawer(page).getByTestId('question-text')).toHaveText('Which expiry?');
    await expect(drawer(page).getByRole('alert')).toHaveCount(0);
  });

  test('[P1] the framing follows the status live', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await live.send(asking());
    await expect(drawer(page)).toHaveAttribute('data-framing', 'question');

    // Answered elsewhere: it shows the reasoning, with no actions.
    await live.send(view({ main: 'executing' }, 'executing', { main: { thinking: 'Now writing the cookie code.' } }));
    await expect(drawer(page)).toHaveAttribute('data-framing', 'reasoning');
    await expect(drawer(page).getByTestId('trouble-reasoning')).toContainText('Now writing the cookie code.');
    await expect(drawer(page).getByRole('button', { name: 'Send' })).toHaveCount(0);
    await expect(drawer(page).getByRole('button', { name: 'Close' })).toBeFocused();

    // Then in trouble: the trouble framing.
    await live.send(view({ main: 'trouble' }, 'executing', { main: { trouble_reason: 'the cookie library is missing' } }));
    await expect(drawer(page)).toHaveAttribute('data-framing', 'trouble');
    await expect(drawer(page).getByTestId('trouble-reason')).toHaveText('the cookie library is missing');
    // Focus stays where it was, inside the drawer.
    await expect(drawer(page).getByRole('button', { name: 'Close' })).toBeFocused();
  });

  test('[P1] with another panel open it doesn\'t open by itself', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing', 'docs-worker': 'executing' }, 'executing'));
    await page.getByRole('button', { name: 'View graph for main' }).click();
    await expect(page.getByRole('dialog', { name: 'Context graph: main' })).toBeVisible();

    await live.send(asking('docs-worker'));
    await expect(drawer(page)).toHaveCount(0);
    await page.keyboard.press('Escape');
    await expect(drawer(page)).toHaveCount(0);
    await expect(row(page, 'docs-worker').getByTestId('agent-summary')).toHaveText(`Blocked on a decision: ${QUESTION}`);
    await page.getByRole('button', { name: 'Answer the question from docs-worker' }).click();
    await expect(page.getByRole('dialog', { name: 'docs-worker' })).toHaveAttribute('data-framing', 'question');
  });

  test('[P1] with no context written, the drawer says so and points to the reasoning', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'), { clockTime: '2026-12-15T10:02:05Z' });
    await live.send(asking('main', { question_context: null }));
    const dialog = page.getByRole('dialog', { name: 'main' });
    await expect(dialog.getByTestId('question-context')).toContainText("The agent didn't write any context before asking.");
  });
});

test.describe('Reasoning: watch any agent', () => {
  test('[P0] Reasoning shows an executing agent\'s live reasoning and figures, and changes nothing', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing', { main: { thinking: 'Reading auth.py first.' } }));
    const posts: string[] = [];
    page.on('request', (request) => {
      if (request.method() === 'POST') posts.push(request.url());
    });

    const button = page.getByRole('button', { name: 'Reasoning of main' });
    await button.click();
    const dialog = page.getByRole('dialog', { name: 'main' });
    await expect(dialog).toHaveAttribute('data-framing', 'reasoning');
    await expect(dialog.getByText('executing', { exact: true })).toBeVisible();
    await expect(dialog.getByTestId('trouble-reasoning')).toContainText('Reading auth.py first.');
    await expect(dialog.getByTestId('trouble-stats')).toContainText('Tokens used');
    await expect(dialog.getByRole('textbox')).toHaveCount(0);
    await expect(dialog.getByRole('button')).toHaveCount(1); // Close only

    // It updates live.
    await live.send(view({ main: 'executing' }, 'executing', { main: { thinking: 'Now the session code.' } }));
    await expect(dialog.getByTestId('trouble-reasoning')).toContainText('Now the session code.');

    await page.keyboard.press('Escape');
    await expect(drawer(page)).toHaveCount(0);
    await expect(button).toBeFocused();
    expect(posts).toEqual([]);
  });

  test('[P1] an agent that hasn\'t started has no reasoning yet', async ({ page }) => {
    await startRun(page, view({ main: 'executing' }, 'executing'));
    await page.getByRole('button', { name: 'Reasoning of api-worker' }).click();
    await expect(drawer(page).getByTestId('trouble-reasoning')).toContainText('No reasoning yet.');
  });

  test('[P1] a model without visible reasoning says so', async ({ page }) => {
    await startRun(page, view({ main: 'executing' }, 'executing', { main: { thinking: null, thinking_available: false } }));
    await page.getByRole('button', { name: 'Reasoning of main' }).click();
    await expect(drawer(page).getByTestId('trouble-reasoning')).toContainText("Reasoning isn't available for this model.");
  });

  test('[P1] every row has Reasoning, whatever its status', async ({ page }) => {
    await startRun(page, view({ main: 'completed', 'api-worker': 'executing' }, 'executing'));
    for (const id of ['main', 'api-worker', 'docs-worker']) {
      await expect(page.getByRole('button', { name: `Reasoning of ${id}` })).toBeVisible();
    }
  });
});
