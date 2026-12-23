import {expect, test} from '@playwright/test';
import {startFixture, openStart, chooseWorkspace} from './session-start-fixture';
import {publishedFixture, openPublished, previewPublished} from './repository-start-fixture';
import {orchestrationFixture, openOrchestration, chooseTarget, fillOrchestration} from './orchestration-fixture';

for (const flow of ['session', 'repository', 'items']) test(`Grok survives ${flow} draft and accepted reload`, async ({page}) => {
  const state = flow === 'session' ? await startFixture(page, false)
    : flow === 'repository' ? await publishedFixture(page, false) : await orchestrationFixture(page, false);
  const form = flow === 'session' ? await openStart(page)
    : flow === 'repository' ? await openPublished(page) : await openOrchestration(page, flow);
  const agent = form.getByLabel('Agent', {exact:true});
  await expect(agent.locator('option[value=grok]')).toHaveText('Grok');
  await agent.selectOption('grok');
  await page.reload();
  await expect(agent).toHaveValue('grok');
  if (flow === 'session') await chooseWorkspace(page);
  else if (flow === 'repository') await previewPublished(page);
  else {
    await chooseTarget(form, flow);
    await fillOrchestration(form, flow);
  }
  await form.locator('button.primary').click();
  await expect.poll(() => state.posts[0]?.body.params.agent).toBe('grok');
  await expect(agent).toBeDisabled();
  await page.reload();
  await expect(agent).toHaveValue('grok');
  await expect(agent).toBeDisabled();
  expect(state.posts).toHaveLength(1);
});

test('Antigravity sessions allow relay and stay out of Claude failover', async ({page}) => {
  await orchestrationFixture(page, false, {agent:'agy'});
  for (const mode of ['relay', 'failover']) {
    const form = await openOrchestration(page, mode);
    await form.getByLabel('Host', {exact:true}).selectOption('demo');
    const target = form.getByLabel('Exact managed session', {exact:true});
    await expect(target).toBeEnabled();
    await expect(target.locator('option[value=managed-exact]')).toHaveCount(mode === 'relay' ? 1 : 0);
  }
});

test('an unfamiliar saved agent remains visible without selecting a different agent', async ({page}) => {
  await startFixture(page, false);
  const form = await openStart(page);
  await chooseWorkspace(page);
  await page.evaluate(() => {
    const [key, draft] = Object.entries(localStorage).find(([key]) => key.startsWith('batc.start.'))!;
    localStorage.setItem(key, JSON.stringify({...JSON.parse(draft), agent:'future'}));
  });
  await page.reload();
  await expect(form.getByLabel('Agent', {exact:true})).toHaveValue('future');
  await expect(form.getByRole('button', {name:'Start session', exact:true})).toBeDisabled();
});
