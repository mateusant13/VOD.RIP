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
  // 127.0.0.1, not `localhost`: the API binds IPv4 only, and Chrome resolves
  // `localhost` to ::1 first — measured 2026-11-10, the built UI at :7897
  // answered 200 on 127.0.0.1 and the gate died with ERR_CONNECTION_REFUSED.
  await page.goto(`http://127.0.0.1:${port}/`, { waitUntil: 'commit', timeout: 40000 });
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
    /* THE FIRST-RUN MODAL IS NOT ON THE BUTTON LIST, AND IT BLOCKS EVERY ARM.
     *
     * MEASURED 2026-11-09 (warm-instant gate, exit 3 "instrument fault"): a fresh
     * profile renders the onboarding dialog (`fixed inset-0 ... bg-black/70`) whose
     * buttons are "Só o essencial" / "Tudo" / "Salvar e continuar" - none of which
     * matched this list, so the dialog stayed and `<div class="flex flex-col gap-2">
     * ... intercepts pointer events` blocked the CANAIS click for the full 30 s.
     * The gate could not measure a single arm, which reads exactly like a RED.
     * Match the modal's own words, and fall back to ANY button inside it before
     * giving up on Escape (a dialog with no labelled close still has a primary).
     */
    const btn = overlay.locator('button').filter({
      hasText: /fechar|ok|entendi|got it|continue|continuar|aceitar|permitir|close|salvar|save|começar|comecar|iniciar|start|tudo|essencial|×/i,
    }).first();
    if ((await btn.count()) > 0) { await btn.click({ timeout: 3000 }).catch(() => {}); }
    else {
      const anyBtn = overlay.locator('button').first();
      if ((await anyBtn.count()) > 0) { await anyBtn.click({ timeout: 3000 }).catch(() => {}); }
      else { await page.keyboard.press('Escape').catch(() => {}); }
    }
    await page.waitForTimeout(300);
  }
  return (await page.locator('div.fixed.inset-0').count()) === 0;
}
