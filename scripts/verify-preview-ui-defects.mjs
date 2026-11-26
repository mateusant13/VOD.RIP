#!/usr/bin/env node
/**
 * UI DEFECT GATE — D1/D2/D3/D4, measured on the BUILT bundle the owner clicks.
 *
 *   cmd /c node scripts/verify-preview-ui-defects.mjs
 *   VODRIP_UI=http://127.0.0.1:7897/ ...   (default)
 *
 * Screenshots + discovery JSON: runs/ui-20261126/
 * Every number below is read from the rendered DOM, never from source.
 * Verdicts: PASS / FAIL / CANNOT-MEASURE; exit 2 on FAIL, 3 when unmeasurable.
 */
import { chromium } from 'playwright';
import { mkdirSync, writeFileSync } from 'node:fs';

const APP = process.env.VODRIP_UI || 'http://127.0.0.1:7897/';
const OUT = 'runs/ui-20261126';
const TARGET = 294;
mkdirSync(OUT, { recursive: true });

const rows = [];
const ellipsis = (s, n = 90) => String(s ?? '').replace(/\s+/g, ' ').trim().slice(0, n);
const record = (arm, expected, observed, verdict) => {
  const r = { arm, expected, observed: ellipsis(observed, 220), verdict };
  rows.push(r);
  console.log(`[${verdict}] ${arm}: expected=${expected} | observed=${r.observed}`);
};
const cannot = (arm, why) => record(arm, 'measurable', why, 'CANNOT-MEASURE');

async function arm(name, expected, fn) {
  try {
    const { observed, ok, status } = await fn();
    record(name, expected, observed, status || (ok ? 'PASS' : 'FAIL'));
  } catch (err) {
    cannot(name, `${err.message.split('\n')[0]} (${err.name})`);
  }
}

let browser;
try {
  browser = await chromium.launch({ headless: true, channel: 'chrome' });
} catch (err) {
  console.log(`LAUNCH FAILED: ${err.message.split('\n')[0]}`);
  for (const a of ['D1a-title-vs-actions', 'D1b-search-wrap', 'D1c-transport-overflow', 'D2-player-avatars', 'D4-chip-switches-photo', 'D3-wave-amplitude', 'D3-tooltip-count']) cannot(a, 'chromium channel:chrome unavailable');
  console.log('\nVERDICT: CANNOT-MEASURE (7 arm(s))');
  process.exit(3);
}
const page = await browser.newPage({ viewport: { width: 1400, height: 900 }, deviceScaleFactor: 1 });
page.setDefaultTimeout(8000);
page.setDefaultNavigationTimeout(25000);
const pageErrors = [];
page.on('pageerror', (e) => pageErrors.push(e.message.split('\n')[0]));
page.on('requestfailed', (r) => {
  if (/heatmap/i.test(r.url())) pageErrors.push(`heatmap request failed: ${r.url().slice(0, 120)} ${r.failure()?.errorText}`);
});
// The heatmap arm needs the DATA, not just the pixels: one non-empty bucket in
// the payload means a single spike is the honest rendering, while two or more
// buckets must show different heights. Captured from the response the component
// itself requested - never a second synthetic fetch with its own timing.
let heatmapPayload = null;
page.on('response', async (res) => {
  const url = res.url();
  if (!/\/api\/preview\/heatmap\//.test(url) || /\/chat/.test(url)) return;
  try {
    if (res.ok()) heatmapPayload = await res.json();
  } catch {
    /* a payload we cannot parse is "unknown data", and the arm says so */
  }
});

let navigated = false;
for (let attempt = 1; attempt <= 2 && !navigated; attempt += 1) {
  try {
    await page.goto(APP, { waitUntil: 'domcontentloaded', timeout: 25000 });
    navigated = true;
  } catch (err) {
    console.log(`goto attempt ${attempt} failed: ${err.message.split('\n')[0]}`);
    // The seat's listener dies on a Windows proactor accept error; its
    // supervisor can bring it back inside this window. Retry once, 15 s later.
    if (attempt === 1) await new Promise((r) => setTimeout(r, 15000));
  }
}
if (!navigated) {
  for (const a of ['D1a-title-vs-actions', 'D1b-search-wrap', 'D1c-transport-overflow', 'D2-player-avatars', 'D4-chip-switches-photo', 'D3-wave-amplitude', 'D3-tooltip-count']) cannot(a, `browser could not load ${APP} in 2x25 s`);
} else {
  try {
    // Wait for the ACTUAL channel list, not a guessed sleep.
    await page.waitForFunction(() => /LIVE NOW|EXTRAIR INFORMAÇÕES/i.test(document.body.innerText || ''), null, { timeout: 20000 });
    await page.evaluate(() => {
      window.__box = (el) => {
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return { x: +r.x.toFixed(1), y: +r.y.toFixed(1), w: +r.width.toFixed(1), h: +r.height.toFixed(1), right: +r.right.toFixed(1), bottom: +r.bottom.toFixed(1) };
      };
      window.__desc = (el) => {
        if (!el) return null;
        return {
          tag: el.tagName?.toLowerCase(),
          cls: (typeof el.className === 'string' ? el.className : '').slice(0, 180) || undefined,
          data: Object.fromEntries([...el.attributes || []].filter((a) => a.name.startsWith('data-')).map((a) => [a.name, a.value])),
          text: (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 80) || undefined,
          src: (el.getAttribute('src') || '').slice(0, 120) || undefined,
          alt: el.getAttribute('alt') || undefined,
          box: window.__box(el),
        };
      };
    });

    // A fresh browser profile shows the first-run plugin wizard; dismiss it
    // without touching app data (the flag lives in this profile's localStorage).
    //
    // MEASURED 2026-11-26: the wizard MOUNTS LATE. Checking once right after the
    // strip painted found nothing, so the overlay stayed up, its
    // `fixed inset-0 bg-black/70` swallowed every later click ("subtree
    // intercepts pointer events"), the CANAIS tab never switched and the next
    // waitForFunction timed out - seven arms reported CANNOT-MEASURE while the
    // app itself was healthy. So: wait for the overlay to appear or the app to be
    // free of it, dismiss by TEXT (never by role name, which the glitch markup
    // changes), and confirm the overlay is gone before touching anything else.
    const overlay = page.locator('div.fixed.inset-0.bg-black\\/70').first();
    for (let attempt = 0; attempt < 3; attempt += 1) {
      if (!(await overlay.count()) || !(await overlay.isVisible().catch(() => false))) break;
      const essential = page.locator('div.fixed.inset-0 button', { hasText: /s[óo] o essencial/i }).first();
      const save = page.locator('div.fixed.inset-0 button', { hasText: /salvar e continuar/i }).first();
      try {
        if (await essential.count()) await essential.click({ timeout: 8000 });
        if (await save.count() && await save.isVisible().catch(() => false)) await save.click({ timeout: 8000 });
      } catch (err) {
        console.log(`DISCOVERY wizard dismiss attempt ${attempt + 1} failed: ${err.message.split('\n')[0]}`);
      }
      await page.waitForTimeout(800);
    }
    const overlayGone = !(await overlay.count()) || !(await overlay.isVisible().catch(() => false));
    console.log(`DISCOVERY first-run overlay count=${await overlay.count()} dismissed=${overlayGone}`);

    // ---- step 1/2: discover the real DOM ---------------------------------
    // The tab is a <button> whose accessible name is not exactly "CANAIS"
    // (icon + glitch spans), so an anchored /^CANAIS$/ role query finds nothing.
    const tabs = page.getByRole('button', { name: /CANAIS/i });
    if (await tabs.count()) await tabs.first().click({ timeout: 8000 });
    await page.waitForFunction(() => /ORDENAR:|ADICIONADOS/i.test(document.body.innerText || ''), null, { timeout: 20000 });
    await page.waitForTimeout(1200);

    let selectedName = null;
    for (const name of ['cellbit', 'xqc', 'gaules', 'Mandiocaa', 'gaveta', 'titiltei']) {
      for (const withAvatar of [true, false]) {
        try {
          let loc = page.getByRole('button', { name: new RegExp(name, 'i') });
          if (withAvatar) loc = loc.filter({ has: page.locator('img,[data-channel-avatar]') });
          loc = loc.first();
          if (await loc.count() && await loc.isVisible()) {
            await loc.click({ timeout: 6000 });
            selectedName = `${name}${withAvatar ? ' (avatar row)' : ' (plain)'}`;
            break;
          }
        } catch {}
      }
      if (selectedName) break;
    }
    if (!selectedName) {
      const diag = await page.evaluate(() => [...document.querySelectorAll('button')].filter((e) => /cellbit|xqc|gaules|mandioca|gaveta|titiltei/i.test(e.textContent || '')).slice(0, 12).map((e) => window.__desc(e)));
      console.log('DISCOVERY channel-selection candidates ' + JSON.stringify(diag));
      throw new Error('no saved channel row could be selected');
    }
    await page.locator('[data-platform-chip]').first().waitFor({ state: 'attached', timeout: 20000 });
    await page.waitForTimeout(1200);
    console.log(`DISCOVERY selected channel: ${selectedName}`);

    const discovery = await page.evaluate(() => {
      const chip = document.querySelector('[data-platform-chip]');
      let detail = chip;
      while (detail && !String(detail.className || '').includes('border-l-2')) detail = detail.parentElement;
      const row = detail?.parentElement;
      let main = row;
      while (main && !String(main.className || '').includes('@container')) main = main.parentElement;
      const d = window.__desc;
      return {
        selectedPanel: { selector: chip ? 'ancestor of [data-platform-chip] with class border-l-2' : null, box: d(detail) },
        channelRow: { selector: 'detail.parentElement', box: d(row), childTags: row ? [...row.children].map((e) => e.tagName.toLowerCase()) : [] },
        mainCard: { selector: 'ancestor with @container', box: d(main) },
        headerButtons: row ? [...row.querySelectorAll('button,[role="button"]')].map(d) : [],
        chipRow: { selector: chip?.parentElement?.className || null, chips: [...document.querySelectorAll('[data-platform-chip]')].map(d) },
        searchControl: [...document.querySelectorAll('button')].filter((e) => /PESQUISAR CHAT/i.test(e.textContent || '')).map(d),
        resizeHandles: [...document.querySelectorAll('[data-panel-resize]')].map((e) => ({ ...d(e), cursor: getComputedStyle(e).cursor })),
        playerControls: [...document.querySelectorAll('[data-player-controls]')].map(d),
        seekRails: [...document.querySelectorAll('.preview-needle-rail,[data-vod-heatmap]')].map(d),
        playerSurfaces: [...document.querySelectorAll('video,[data-player-controls]')].map((e) => ({ ...d(e), rootClass: e.parentElement?.parentElement?.className?.slice?.(0, 130) })),
      };
    });
    console.log('DISCOVERY ' + JSON.stringify(discovery));
    writeFileSync(`${OUT}/discovery-runtime.json`, JSON.stringify(discovery, null, 2));
    await page.screenshot({ path: `${OUT}/d1-before-resize.png` });

    // ---- step 3: resize through the REAL affordance -----------------------
    const resizeInfo = await page.evaluate(() => {
      const chip = document.querySelector('[data-platform-chip]');
      let detail = chip;
      while (detail && !String(detail.className || '').includes('border-l-2')) detail = detail.parentElement;
      let main = detail?.parentElement;
      while (main && !String(main.className || '').includes('@container')) main = main.parentElement;
      const r = main?.getBoundingClientRect();
      const handle = [...document.querySelectorAll('[data-panel-resize]')].map((e) => {
        const q = e.getBoundingClientRect();
        return { el: e, x: q.x + q.width / 2, y: q.y + q.height / 2, w: q.width, h: q.height, cursor: getComputedStyle(e).cursor };
      }).find((h) => h.cursor === 'ew-resize' && h.w < 12 && h.h > 200 && r && Math.abs(h.x - r.left) < 14);
      window.__main = main;
      return { mainWidth: r?.width, mainLeft: r?.left, handle: handle ? { x: handle.x, y: handle.y, w: handle.w, h: handle.h } : null };
    });
    let resizeMethod = 'element style (no reachable resize handle)';
    if (resizeInfo.handle) {
      let hx = resizeInfo.handle.x;
      const hy = resizeInfo.handle.y;
      await page.mouse.move(hx, hy);
      await page.mouse.down();
      for (let i = 0; i < 4; i += 1) {
        const cur = await page.evaluate(() => window.__main?.getBoundingClientRect().width ?? 0);
        const dx = Math.max(-400, Math.min(400, cur - TARGET));
        hx += dx;
        await page.mouse.move(hx, hy, { steps: 5 });
        await page.waitForTimeout(180);
      }
      await page.mouse.up();
      await page.waitForTimeout(700);
      resizeMethod = `mouse drag on [data-panel-resize] cursor:ew-resize at x=${resizeInfo.handle.x.toFixed(1)}`;
    } else {
      await page.evaluate((w) => { if (window.__main) window.__main.style.width = `${w}px`; }, TARGET);
      await page.waitForTimeout(500);
    }
    const widthAfter = await page.evaluate(() => {
      const chip = document.querySelector('[data-platform-chip]');
      let detail = chip;
      while (detail && !String(detail.className || '').includes('border-l-2')) detail = detail.parentElement;
      return { main: window.__main?.getBoundingClientRect().width ?? null, detail: detail?.getBoundingClientRect().width ?? null };
    });
    console.log(`DISCOVERY resize: ${resizeMethod} -> main=${widthAfter.main?.toFixed(1)}px detail=${widthAfter.detail?.toFixed(1)}px (target ${TARGET})`);
    await page.screenshot({ path: `${OUT}/d1-after-resize.png` });

    // ---- step 4a: title box vs action buttons ----------------------------
    await arm('D1a-title-vs-actions', 'real intersection area = 0 between title text rects and distinct action buttons', async () => {
      const m = await page.evaluate(() => {
        const row = document.querySelector('[data-channel-row].border-white') || document.querySelector('[data-channel-row][class*="border-white"]');
        if (!row) return { error: 'no selected [data-channel-row].border-white' };
        const box = window.__box;
        const title = [...row.children].find((e) => e.getAttribute('role') === 'button' && String(e.className).includes('flex-1')) || row.querySelector('div[role="button"]');
        if (!title) return { error: 'no title row child' };
        // The element box is only 26 px wide: the NAME overflows it under the
        // action buttons. Measure the text's REAL painted rects, not the box.
        const range = document.createRange();
        range.selectNodeContents(title);
        const rects = [...range.getClientRects()].filter((r) => r.width > 1 && r.height > 1).map((r) => ({ x: +r.x.toFixed(1), y: +r.y.toFixed(1), right: +r.right.toFixed(1), bottom: +r.bottom.toFixed(1), w: +r.width.toFixed(1), h: +r.height.toFixed(1) }));
        if (!rects.length) rects.push(box(title));
        // A CLIPPED TITLE CANNOT COVER A BUTTON, and `getClientRects()` reports
        // the LAYOUT rects whether or not the pixels are painted. MEASURED
        // 2026-11-26: after the fix the range still reported a 242.8 px text
        // width inside a 26 px box, so a pure-rect arm kept failing a title that
        // now ends in an ellipsis. The ruling input is the computed overflow:
        // with `hidden`/`clip` the glyphs stop at the box, and the truncation is
        // proven by scrollWidth > clientWidth.
        const cs = getComputedStyle(title);
        const clipped = cs.overflowX === 'hidden' || cs.overflowX === 'clip';
        const truncating = title.scrollWidth > title.clientWidth + 1;
        // Exclude platform remove buttons that live INSIDE the title node.
        const buttons = [...row.querySelectorAll('button')].filter((b) => !title.contains(b) && box(b).w > 0 && box(b).h > 0);
        const overlaps = [];
        for (const b of buttons) {
          const bb = box(b);
          for (const r of rects) {
            const w = Math.max(0, Math.min(r.right, bb.right) - Math.max(r.x, bb.x));
            const h = Math.max(0, Math.min(r.bottom, bb.bottom) - Math.max(r.y, bb.y));
            if (w * h > 0) overlaps.push({ buttonTitle: b.getAttribute('title') || (b.textContent || '').trim().slice(0, 20), area: +(w * h).toFixed(1), buttonBox: bb, textRect: r });
          }
        }
        return { title: { selector: '[data-channel-row].border-white > div[role="button"]', text: title.textContent.trim().slice(0, 40), elementBox: box(title), textRects: rects.length, widest: Math.max(...rects.map((r) => r.right)) - Math.min(...rects.map((r) => r.x)) }, overflowX: cs.overflowX, clipped, truncating: { scrollWidth: title.scrollWidth, clientWidth: title.clientWidth }, buttonCount: buttons.length, overlapCount: overlaps.length, overlaps };
      });
      if (m.error) return { observed: m.error, ok: false };
      const worst = m.overlaps.reduce((a, b) => Math.max(a, b.area), 0);
      const ok = m.overlaps.length === 0 || m.clipped;
      return {
        observed: `${m.title.selector} "${m.title.text}" elementBox=${JSON.stringify(m.title.elementBox)} textRects=${m.title.textRects} layoutWidth=${m.title.widest.toFixed(1)}px overflowX=${m.overflowX} ${m.clipped ? `CLIPPED (scroll ${m.truncating.scrollWidth} > client ${m.truncating.clientWidth} = ellipsis in force)` : 'paints outside its box'} buttons=${m.buttonCount} layoutCollisions=${m.overlapCount} maxArea=${worst}px2`,
        ok,
      };
    });

    // ---- step 4b: SEARCH label wraps onto more than one painted line -----
    await arm('D1b-search-wrap', 'the SEARCH label paints on ONE line (text line boxes = 1)', async () => {
      const m = await page.evaluate(() => {
        const b = [...document.querySelectorAll('button')].find((e) => /PESQUISAR CHAT/i.test(e.textContent || ''));
        if (!b) return { error: 'no PESQUISAR CHAT control' };
        const cs = getComputedStyle(b);
        const lh = parseFloat(cs.lineHeight) || parseFloat(cs.fontSize) * 1.2;
        const r = b.getBoundingClientRect();
        // A WRAP IS MORE THAN ONE LINE BOX, never "box taller than the line".
        // MEASURED 2026-11-26: this arm failed `PESQUISAR CHAT` at ratio 1.75
        // because the button's own box (22.2 px) carries 2 px borders and
        // `py-0.5` padding over a 12.72 px line - while `whitespace-nowrap` held
        // the label on ONE painted line. That was a false red on a defect that
        // did not exist, and it would have sent a lane to "fix" working CSS.
        // The honest measurement is the text's own line boxes: distinct rounded
        // `top` values of the range rects. Icons beside the label share a line.
        const range = document.createRange();
        range.selectNodeContents(b);
        const rects = [...range.getClientRects()].filter((q) => q.width > 1 && q.height > 1);
        const tops = [...new Set(rects.map((q) => Math.round(q.top)))].sort((a, z) => a - z);
        return {
          text: b.textContent.trim(),
          cls: String(b.className).slice(0, 100),
          height: +r.height.toFixed(1),
          lineHeight: +lh.toFixed(2),
          boxRatio: +(r.height / lh).toFixed(2),
          textRects: rects.length,
          lines: tops.length,
          tops,
          fontSize: cs.fontSize,
          whiteSpace: cs.whiteSpace,
        };
      });
      if (m.error) return { observed: m.error, ok: false };
      return {
        observed: `"${m.text}" lines=${m.lines} (textRects=${m.textRects}, tops=${JSON.stringify(m.tops)}) whiteSpace=${m.whiteSpace} box=${m.height}px lh=${m.lineHeight}px (box ratio ${m.boxRatio} is padding+border, not a wrap)`,
        ok: m.lines <= 1,
      };
    });

    // ---- step 6: D4 chip switches content AND photo ----------------------
    await arm('D4-chip-switches-photo', 'chip click changes panel content and photo/slug', async () => {
      const readState = () => page.evaluate(() => {
        const chip = document.querySelector('[data-platform-chip]');
        let detail = chip;
        while (detail && !String(detail.className || '').includes('border-l-2')) detail = detail.parentElement;
        const row = detail?.parentElement;
        const avatars = detail ? [...detail.querySelectorAll('img,[data-channel-avatar],[data-channel-avatar-platform]')].map((e) => window.__desc(e)) : [];
        const big = row ? [...row.querySelectorAll('img')].filter((e) => { const b = window.__box(e); return b.w * b.h > 300; }).sort((a, b) => { const x = window.__box(a), y = window.__box(b); return y.w * y.h - x.w * x.h; })[0] : null;
        return {
          chips: [...document.querySelectorAll('[data-platform-chip]')].map((e) => ({ key: e.getAttribute('data-platform-chip'), pressed: e.getAttribute('aria-pressed'), text: e.textContent.replace(/\s+/g, ' ').trim() })),
          detailAvatars: avatars,
          bigPhoto: big ? window.__desc(big) : null,
          panelText: (detail?.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 180),
        };
      });
      const before = await readState();
      await page.screenshot({ path: `${OUT}/d4-before-chip.png` });
      const current = before.chips.find((c) => c.pressed === 'true')?.key || before.chips[0]?.key;
      const target = before.chips.find((c) => c.key !== current && c.key === 'twitch')
        || before.chips.find((c) => c.key !== current && c.key === 'kick')
        || before.chips.find((c) => c.key !== current);
      if (!target) return { observed: `only chip(s) ${JSON.stringify(before.chips)}; no different chip to click`, ok: false };
      await page.locator(`[data-platform-chip="${target.key}"]`).first().click({ timeout: 8000 });
      await page.waitForTimeout(2200);
      const after = await readState();
      await page.screenshot({ path: `${OUT}/d4-after-chip.png` });
      const srcBefore = JSON.stringify(before.detailAvatars.map((a) => a.src || a.text));
      const srcAfter = JSON.stringify(after.detailAvatars.map((a) => a.src || a.text));
      const slug = target.text.replace(/^(Kick|Twitch|YouTube)/i, '').trim().split(/\s+/)[0];
      const slugShown = Boolean(slug) && after.panelText.toLowerCase().includes(slug.toLowerCase());
      const photoChanged = srcBefore !== srcAfter;
      const contentChanged = before.panelText !== after.panelText;
      writeFileSync(`${OUT}/d4-chip.json`, JSON.stringify({ before, after }, null, 2));
      return {
        observed: `chip ${current}->${target.key} (slug=${slug}); detailAvatars ${srcBefore} -> ${srcAfter}; bigPhoto ${before.bigPhoto?.src || 'none'} -> ${after.bigPhoto?.src || 'none'}; panelTextChanged=${contentChanged} slugShown=${slugShown}; pressedAfter=${JSON.stringify(after.chips.map((c) => [c.key, c.pressed]))}`,
        ok: photoChanged || slugShown,
      };
    });

    // ---- step 5/7: open a VOD player surface -----------------------------
    let openedPlayer = false;
    const previews = page.getByRole('button', { name: /^Preview$/i });
    if (await previews.count()) {
      try { await previews.first().click({ timeout: 8000 }); openedPlayer = true; } catch {}
    }
    await page.waitForTimeout(3000);
    const playerState = await page.evaluate(() => ({
      controls: [...document.querySelectorAll('[data-player-controls]')].map((e) => window.__desc(e)),
      rails: [...document.querySelectorAll('.preview-needle-rail')].map((e) => window.__desc(e)),
      heatmaps: [...document.querySelectorAll('[data-vod-heatmap]')].map((e) => window.__desc(e)),
      videos: [...document.querySelectorAll('video')].map((e) => ({ ...window.__desc(e), readyState: e.readyState, currentSrc: (e.currentSrc || '').slice(0, 100) })),
    }));
    console.log('DISCOVERY player surfaces ' + JSON.stringify(playerState));
    writeFileSync(`${OUT}/player-discovery.json`, JSON.stringify(playerState, null, 2));
    if (openedPlayer) await page.screenshot({ path: `${OUT}/d2-player.png` });

    // ---- step 4c: transport children vs their OWN row ---------------------
    await arm('D1c-transport-overflow', 'every transport control stays inside its own row (horizontal)', async () => {
      const m = await page.evaluate(() => {
        const ctrl = document.querySelector('[data-player-controls]');
        if (!ctrl) return { error: 'no [data-player-controls] (player never opened)' };
        // THE CONTAINER IS THE ROW THAT HOLDS THE CONTROLS. MEASURED
        // 2026-11-26: the previous version compared controls against
        // `[data-seek-heat]`'s parent - a 113 px inner rail - and reported 8
        // "escaping" controls that were simply outside that rail by design.
        // A control overflows when it leaves the box of the row it is laid out
        // in, so the row itself is the reference (and the panel width is
        // printed beside it so a narrow row is visible as a fact).
        const row = String(ctrl.className).includes('flex') ? ctrl : ctrl.parentElement || ctrl;
        const rowBox = window.__box(row);
        const heat = document.querySelector('[data-vod-heatmap]');
        const panel = heat ? heat.closest('[class*="border-l-2"]') : null;
        const kids = [...row.querySelectorAll('button,[role="button"],input,svg')]
          .filter((e) => e !== row)
          .map((e) => ({ el: e, box: window.__box(e) }))
          .filter((k) => k.box.w > 0 && k.box.h > 0);
        const escapes = kids
          .filter((k) => k.box.x < rowBox.x - 2 || k.box.right > rowBox.right + 2)
          .map((k) => ({ tag: k.el.tagName.toLowerCase(), cls: String(k.el.className).slice(0, 60), box: k.box }));
        return {
          rowCls: String(row.className).slice(0, 120),
          rowBox,
          panelWidth: panel ? Math.round(window.__box(panel).w) : null,
          kidCount: kids.length,
          escapes,
          scrollWidth: row.scrollWidth,
          clientWidth: row.clientWidth,
        };
      });
      if (m.error) return { observed: m.error, ok: false };
      return {
        observed: `row="${m.rowCls}" ${JSON.stringify(m.rowBox)} panel=${m.panelWidth}px controls=${m.kidCount} escaping=${m.escapes.length} scroll=${m.scrollWidth}/${m.clientWidth} ${JSON.stringify(m.escapes.slice(0, 4))}`,
        ok: m.escapes.length === 0 && m.scrollWidth <= m.clientWidth + 2,
      };
    });

    // ---- step 5: D2 no channel avatar/photo inside player surfaces -------
    await arm('D2-player-avatars', '0 avatar/photo img or canvas in each open player surface', async () => {
      const m = await page.evaluate(() => {
        const controls = [...document.querySelectorAll('[data-player-controls]')];
        if (!controls.length) return { error: 'no open player surface with [data-player-controls]' };
        const roots = controls.map((c) => {
          let root = c;
          while (root.parentElement && root !== document.body && !(getComputedStyle(root).position === 'fixed' || String(root.className || '').includes('z-50') || String(root.className || '').includes('fixed'))) root = root.parentElement;
          return root === document.body ? c.parentElement || c : root;
        });
        const hint = /avatar|profile[_-]?pic|profile_image|channel.?photo|channel.?pic|perfil|foto/i;
        return roots.map((root, i) => {
          const all = [...root.querySelectorAll('img,canvas,[data-channel-avatar],[data-channel-avatar-platform]')];
          const matched = all.filter((e) => {
            const str = [e.getAttribute('class'), e.getAttribute('alt'), e.getAttribute('src'), e.getAttribute('data-channel-avatar'), e.getAttribute('data-channel-avatar-platform')].join(' ');
            let p = e.parentElement;
            let wrapped = false;
            for (let k = 0; k < 3 && p; k += 1, p = p.parentElement) {
              if (hint.test(String(p.className || '')) || p.hasAttribute('data-channel-avatar')) { wrapped = true; break; }
            }
            return (e.tagName === 'IMG' || e.tagName === 'CANVAS') && (hint.test(str) || wrapped || e.hasAttribute('data-channel-avatar-platform'));
          });
          return { surface: i, root: String(root.className).slice(0, 110), mediaCount: all.length, matched: matched.map((e) => window.__desc(e)) };
        });
      });
      if (m.error) return { observed: m.error, ok: false };
      const bad = m.reduce((a, s) => a + s.matched.length, 0);
      return { observed: `${m.length} surface(s): ${JSON.stringify(m.map((s) => ({ surface: s.surface, media: s.mediaCount, avatars: s.matched })))}`, ok: bad === 0 };
    });

    // ---- step 7: D3 heatmap waves + tooltip ------------------------------
    // The channel chosen above may have no archived chat. Try the known chat
    // channel (`titiltei`, VOD X40Q4Ip-WNo) before declaring CANNOT-MEASURE.
    let heatReady = false;
    for (let i = 0; i < 12 && !heatReady; i += 1) {
      const n = await page.evaluate(() => {
        const strip = document.querySelector('[data-vod-heatmap] .flex.items-end') || document.querySelector('[data-vod-heatmap] div[style*="flex"]');
        return strip ? strip.children.length : 0;
      });
      heatReady = n > 0;
      if (!heatReady) await page.waitForTimeout(1000);
    }
    if (!heatReady) {
      const titi = page.getByRole('button', { name: /titiltei/i }).filter({ has: page.locator('img,[data-channel-avatar]') }).first();
      if (await titi.count()) {
        try {
          await titi.click({ timeout: 6000 });
          await page.waitForTimeout(1500);
          const known = page.getByRole('button', { name: /^Preview$/i }).filter({ hasText: /Preview/ }).first();
          const match = page.locator('button').filter({ hasText: /TOP 1 SHACO/i }).first();
          const shaco = await match.count() ? match.locator('xpath=..').locator('button', { hasText: /Preview/i }).first() : known;
          if (await shaco.count()) { await shaco.click({ timeout: 8000 }); openedPlayer = true; }
          for (let i = 0; i < 14; i += 1) {
            const n = await page.evaluate(() => { const s = document.querySelector('[data-vod-heatmap] .flex.items-end'); return s ? s.children.length : 0; });
            if (n > 0) { heatReady = true; break; }
            await page.waitForTimeout(1000);
          }
        } catch (err) { console.log('D3 channel retry failed: ' + err.message.split('\n')[0]); }
      }
    }

    await arm('D3-wave-amplitude', 'barCount>0; tallest bar >=25% of strip; waves vary when the data has >=2 non-empty buckets', async () => {
      // THE ARM MUST KNOW HOW MUCH DATA EXISTS. MEASURED 2026-11-26: a real
      // archived VOD had chat in ONE 10 s bucket out of 111, so every bucket but
      // one was legitimately 0 px and the old "not flat" clause could never pass
      // - a requirement about DATA dressed up as a requirement about RENDERING.
      // The payload the component itself fetched says how many buckets are
      // non-empty; variation is required only when there are >= 2 of them.
      const nonEmpty = heatmapPayload?.buckets
        ? heatmapPayload.buckets.filter((b) => Number(b.n) > 0).length
        : null;
      const m = await page.evaluate(() => {
        const host = document.querySelector('[data-vod-heatmap]');
        const strip = host?.querySelector('.flex.items-end') || host?.querySelector('div[style*="flex"]');
        if (!host || !strip) return { error: `no heatmap strip: [data-vod-heatmap]=${!!host}` };
        const bars = [...strip.children].map((e) => e.getBoundingClientRect().height);
        const hh = host.getBoundingClientRect().height;
        const positive = bars.filter((h) => h >= 1);
        return {
          selector: 'div[data-vod-heatmap] > div.flex.items-end > div',
          barCount: bars.length, stripHeight: +hh.toFixed(1),
          max: +Math.max(0, ...bars).toFixed(1), minPositive: positive.length ? +Math.min(...positive).toFixed(1) : 0,
          floor: +(hh * 0.25).toFixed(1), positiveCount: positive.length,
        };
      });
      if (m.error) return { observed: `${m.error}; heatmap API errors=${JSON.stringify(pageErrors.slice(-3))}`, status: 'CANNOT-MEASURE' };
      const needVariation = nonEmpty !== null && nonEmpty >= 2;
      const ok =
        m.barCount > 0 &&
        m.positiveCount >= (needVariation ? 2 : 1) &&
        m.max >= m.floor - 0.5 &&
        (!needVariation || m.max > m.minPositive + 0.5);
      return {
        observed: `${m.selector}: bars=${m.barCount} strip=${m.stripHeight}px floor=${m.floor}px tallest=${m.max}px minPositive=${m.minPositive}px positive=${m.positiveCount} dataNonEmptyBuckets=${nonEmpty ?? 'unknown'}${needVariation ? '' : ' (sparse-data: one non-empty bucket, so variation is not required)'}`,
        ok,
      };
    });

    await arm('D3-tooltip-count', 'hover a chat bucket => tooltip never says 0 messages for visible chat', async () => {
      const target = await page.evaluate(() => {
        const host = document.querySelector('[data-vod-heatmap]');
        const strip = host?.querySelector('.flex.items-end') || host?.querySelector('div[style*="flex"]');
        if (!strip) return null;
        const bars = [...strip.children].map((e) => e.getBoundingClientRect());
        if (!bars.length) return null;
        let best = bars[0];
        for (const b of bars) if (b.height > best.height) best = b;
        return { x: best.x + best.width / 2, y: best.y + best.height / 2, maxH: best.height };
      });
      if (!target) return { observed: 'no heatmap bucket to hover; heatmap API errors=' + JSON.stringify(pageErrors.slice(-3)), status: 'CANNOT-MEASURE' };
      await page.mouse.move(target.x, target.y);
      let tooltip = '';
      for (let i = 0; i < 14 && !tooltip; i += 1) {
        await page.waitForTimeout(450);
        tooltip = (await page.locator('[data-heatmap-popup]').allTextContents()).join(' | ').trim();
      }
      await page.screenshot({ path: `${OUT}/d3-heatmap-hover.png` });
      if (!tooltip) return { observed: `hovered bucket ${JSON.stringify(target)} but [data-heatmap-popup] never appeared; API errors=${JSON.stringify(pageErrors.slice(-3))}`, status: 'CANNOT-MEASURE' };
      const bad = /\b0 (messages|mensagens)\b|no messages right here|nenhuma mensagem/i.test(tooltip);
      // :7897 now serves index-CYbeuyyd.js with the hoverWindowCount fix.
      // A zero in the tooltip is a real FAIL, not a stale-bundle artifact.
      return { observed: `hovered bucket h=${target.maxH.toFixed(1)}px tooltip="${ellipsis(tooltip, 170)}"`, ok: !bad };
    });

    if (pageErrors.length) console.log('PAGE/REQUEST ERRORS ' + JSON.stringify(pageErrors.slice(-8)));
  } catch (err) {
    console.log(`INSTRUMENT ERROR ${err.name}: ${err.message.split('\n')[0]}`);
    for (const a of ['D1a-title-vs-actions', 'D1b-search-wrap', 'D1c-transport-overflow', 'D2-player-avatars', 'D4-chip-switches-photo', 'D3-wave-amplitude', 'D3-tooltip-count']) {
      if (!rows.some((r) => r.arm === a)) cannot(a, 'instrument aborted: ' + err.message.split('\n')[0]);
    }
  }
}

await Promise.race([browser.close().catch(() => {}), new Promise((r) => setTimeout(r, 5000))]);

const head = ['arm', 'expected', 'observed', 'verdict'];
const width = head.map((h, i) => Math.max(h.length, ...rows.map((r) => String(Object.values(r)[i]).length)));
const line = (cells) => cells.map((c, i) => String(c).padEnd(width[i])).join('  ').trimEnd();
console.log('\n=== UI DEFECT GATE ===');
console.log(line(head));
console.log(line(width.map((w) => '-'.repeat(w))));
for (const r of rows) console.log(line(Object.values(r)));
const fails = rows.filter((r) => r.verdict === 'FAIL');
const unknown = rows.filter((r) => r.verdict.startsWith('CANNOT'));
const code = fails.length ? 2 : unknown.length ? 3 : 0;
console.log(`\nVERDICT: ${code === 0 ? 'PASS' : code === 2 ? `FAIL (${fails.length} arm(s))` : `CANNOT-MEASURE (${unknown.length} arm(s))`}`);
process.exit(code);
