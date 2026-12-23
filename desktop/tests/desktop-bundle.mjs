import {readFile} from 'node:fs/promises';

// Connector Desktop runs its own bundle, which no central stamped. A page that stands in
// for the desktop must receive that unstamped app.js, not the one a central serves:
// a stamped bundle always uses the browser transport.
const placeholder = '__BATC_FRONTEND_DIGEST_PLACEHOLDER______________________________';

export async function useDesktopBundle(page) {
  const body = await readFile(new URL('../../src/bat_agent_connector/dashboard/app.js', import.meta.url), 'utf8');
  if (body.split(placeholder).length !== 2)
    throw Error('The packaged app.js must contain the frontend identity placeholder exactly once');
  await page.route('**/dashboard/app.js', route => route.fulfill({status: 200,
    contentType: 'text/javascript; charset=utf-8', body}));
}
