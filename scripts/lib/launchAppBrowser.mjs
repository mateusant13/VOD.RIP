/**
 * INVISIBLE BROWSER FOR MEASUREMENT (owner order, 2026-11-08):
 *
 *   "agora tu vai parar de testar o vodrip NA MINHA CARA. tu vai testar ele EM
 *    BACKGROUND SEM EU VER."
 *
 * Every earlier gate drove the owner's own Chrome over CDP (`--cdp 9222`), so
 * every measurement opened a tab on his screen and stole his attention. This
 * launches a headless, muted Chrome of our own instead: nothing appears, nothing
 * takes focus, and the numbers are the same ones a person's click produces.
 *
 * `channel: 'chrome'` matters - bundled Chromium ships no H.264, so a headless
 * Chromium would report "no first frame" on every real preview and the whole
 * gate would be green-by-accident or red-by-codec, never true.
 *
 * Opt back into the visible window only with `--headed`, and only when there is
 * no other way to see a pixel.
 */
import { chromium } from 'playwright';

export async function launchAppBrowser({ headed = false, port = '5173' } = {}) {
  const browser = await chromium.launch({
    channel: 'chrome',
    headless: !headed,
    args: [
      '--autoplay-policy=no-user-gesture-required',
      '--mute-audio',
      '--disable-backgrounding-occluded-windows',
      '--disable-renderer-backgrounding',
      '--disable-features=CalculateNativeWinOcclusion',
    ],
  });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  await page.goto(`http://localhost:${port}/`, { waitUntil: 'commit', timeout: 40000 });
  return { browser, context, page };
}

/**
 * A fresh profile opens with a modal over the grid (measured 2026-11-08: the
 * `fixed inset-0 bg-black/70` dialog swallowed the CANAIS click for 25 s). A
 * person dismisses it without thinking; a script has to.
 */
export async function dismissOverlays(page) {
  for (let i = 0; i < 6; i++) {
    const overlay = page.locator('div.fixed.inset-0').first();
    if ((await overlay.count()) === 0) return true;
    const btn = overlay.locator('button').filter({ hasText: /fechar|ok|entendi|got it|continue|continuar|aceitar|permitir|close|×/i }).first();
    if ((await btn.count()) > 0) { await btn.click({ timeout: 3000 }).catch(() => {}); }
    else { await page.keyboard.press('Escape').catch(() => {}); }
    await page.waitForTimeout(300);
  }
  return (await page.locator('div.fixed.inset-0').count()) === 0;
}
