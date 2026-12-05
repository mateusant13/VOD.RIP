// IG FollowGuard, in-page dashboard on instagram.com.
// Shows ONLY on the logged-in user's OWN profile (resolved at runtime from the
// session, never hardcoded), anchored next to the header settings gear.
// The floating button opens the FollowGuard panel (extension iframe inside a
// shadow root, full isolation from the page).
'use strict';

(() => {
  if (window.__igfContent) return; // SPA: never duplicate on re-injection
  window.__igfContent = true;

  let own = null;        // { username, uid } resolved from the SW (session)
  let host = null;       // injected host element (FAB + panel shadow)
  let panel = null;
  let lastPath = null;
  let syncBanner = null;
  let fabLabel = null;    // visible text on the profile button
  let liveChip = null; // live processed/total counts on the profile button
  let lastGearRect = null; // gear viewport rect at last successful mount

  const showSyncBanner = () => {
    if (!syncBanner) {
      syncBanner = document.createElement('div');
      syncBanner.id = 'igf-sync-banner';
      syncBanner.setAttribute('role', 'status');
      syncBanner.style.cssText =
        'position:fixed;top:0;left:0;right:0;z-index:2147483646;padding:10px 14px;' +
        'background:linear-gradient(90deg,#78350f,#92400e);color:#fef3c7;' +
        'font:600 12px/1.45 system-ui,sans-serif;text-align:center;' +
        'box-shadow:0 2px 12px rgba(0,0,0,.45);pointer-events:none;';
      syncBanner.innerHTML =
        '<strong style="color:#fde68a">Não feche esta aba do Instagram</strong>, ' +
        'o FollowGuard está sincronizando. Pode ficar em segundo plano.';
      (document.body || document.documentElement).appendChild(syncBanner);
    }
    syncBanner.style.display = 'block';
  };

  const hideSyncBanner = () => {
    if (syncBanner) syncBanner.style.display = 'none';
  };

  const isOwnProfilePath = (pathname) => {
    if (!own || !own.username) return false;
    const p = pathname.replace(/\/+$/, '').toLowerCase();
    return p === '/' + String(own.username).toLowerCase();
  };

  // Instagram's own-profile header always offers "Editar perfil"/"Edit profile".
  // The structural XPath can drift between layouts; this text is the second
  // signal that the page belongs to the logged-in user.
  const hasOwnProfileText = () => {
    const t = document.body ? (document.body.innerText || '') : '';
    return /Editar perfil|Edit profile/i.test(t);
  };
  const setBadge = (count, synced) => {
    const label = synced ? 'Resincronizar' : 'Sincronizar';
    if (fabLabel) fabLabel.textContent = label;
    if (!host || !host.shadowRoot) return;
    const fab = host.shadowRoot.querySelector('button');
    if (fab) {
      // '–' = never synced: never claim "0 não seguem de volta" without data.
      fab.title = count === '–'
        ? `${label}, ver quem não te segue de volta`
        : `${label}, ${count} não seguem de volta`;
      fab.setAttribute('aria-label', fab.title);
    }
  };

  const fmtNum = (n) => (typeof n === 'number' && Number.isFinite(n) ? n.toLocaleString('pt-BR') : '–');
  const applyLiveProgress = (st) => {
    const p = st && st.status === 'syncing' ? st.syncProgress : null;
    if (!p || !host || !host.shadowRoot) {
      if (liveChip) liveChip.style.display = 'none';
      return;
    }
    if (!liveChip) {
      liveChip = document.createElement('div');
      liveChip.id = 'igf-live-progress';
      liveChip.setAttribute('role', 'status');
      liveChip.style.cssText =
        'all:initial;display:block;margin-top:5px;padding:4px 8px;border-radius:8px;' +
        'background:rgba(18,19,22,.88);color:#fef3c7;font:500 11px/1.35 system-ui,sans-serif;' +
        'white-space:nowrap;box-shadow:0 2px 10px rgba(0,0,0,.4);';
      host.shadowRoot.appendChild(liveChip);
    }
    const g = Number(p.followingFetched ?? 0);
    const f = Number(p.followersFetched ?? 0);
    const exp = p.expected || {};
    const counter = (n, total) =>
      `${fmtNum(n)}${total != null && Number.isFinite(Number(total)) ? ` de ${fmtNum(Number(total))}` : ''}`;
    const phase = p.phase === 'followers' ? 'seguidores'
      : p.phase === 'following' ? 'seguindo'
      : p.phase === 'comparando' ? 'comparando' : 'preparando';
    liveChip.textContent =
      `${phase}: seguindo ${counter(g, exp.following)} · seguidores ${counter(f, exp.followers)}` +
      (p.segmentPause && p.resumeAt
        ? `, pausa ${Math.max(0, Math.ceil((p.resumeAt - Date.now()) / 1000))}s`
        : '');
    liveChip.style.display = 'block';
  };

  const refreshBadge = async () => {
    if (!host) return;
    try {
      const o = await chrome.storage.local.get('igf.state');
      const st = o['igf.state'] || {};
      const attempted = !!(st.lastSyncAt || st.lastAttemptAt);
      const hasData = !!st.lastSyncAt && typeof st.notFollowingBackCount === 'number';
      setBadge(hasData ? st.notFollowingBackCount : '–', attempted);
      applyLiveProgress(st);
    } catch { /* badge is best-effort */ }
  };

  const resolveOwn = async () => {
    try {
      const r = await chrome.runtime.sendMessage({ type: 'igf-get-own' });
      if (r && r.ok && r.username) return { username: r.username, uid: r.uid || null };
    } catch { /* SW unreachable (e.g. mid-reload); retried on the timer */ }
    return null;
  };

  // Own-profile header settings gear, user-provided structural hint: the div
  // that holds the "opções" gear next to "Editar perfil".
  const GEAR_XPATH =
    '/html/body/div[1]/div/div/div[2]/div/div/div[1]/div[2]/div[2]/section/main/div/div/header/div/section[2]/div[1]/div[1]/div[2]';

  // Strict own-profile anchor: this XPath is the logged-in profile's header
  // action row ("Editar perfil"/"Opções"). It identifies an own profile before
  // the SW has resolved the username. The label fallback below only anchors a
  // page already known to be ours: a generic "More options" on another
  // profile must never create the FAB.
  const findStrictOwnGear = () => {
    try {
      const node = document.evaluate(GEAR_XPATH, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
      if (node && node.getBoundingClientRect) {
        const r = node.getBoundingClientRect();
        if (r.width || r.height) return node;
      }
    } catch { /* layout changed, fall through */ }
    return null;
  };

  const findGearDiv = () => {
    const strict = findStrictOwnGear();
    if (strict) return strict;
    // Fallback: the gear by its label. Exact PT-BR labels first, then any
    // button-like element whose aria-label reads as an options/settings entry
    // (localized variants: "opções", "Configurações", "Settings", ...).
    const candidates = Array.from(document.querySelectorAll(
      '[aria-label="opções"], [aria-label="Opções"], [aria-label="Configurações"], [role=button][aria-label]',
    ));
    const labels = candidates.map((n) => String(n.getAttribute('aria-label') || ''));
    const gear = candidates.find((_, i) => /^opções$/i.test(labels[i]))
      || candidates.find((_, i) => /opç|option|settings|config/i.test(labels[i]));
    if (gear) {
      const r = gear.getBoundingClientRect();
      if (r.width || r.height) return gear;
    }
    return null;
  };

  // Anchor the FAB to the right of the settings gear when that header exists.
  const mountHostNearGear = () => {
    if (!host) return false;
    const gearDiv = findGearDiv();
    if (!gearDiv || !gearDiv.parentElement) {
      // The identity can be certain while IG's header markup is still absent
      // (layout drift/slow paint). Keep the action reachable instead of
      // dropping it: fixed FAB fallback until the real gear anchor appears.
      if (document.body && host.parentElement !== document.body) document.body.appendChild(host);
      host.style.cssText =
        'all:initial;display:inline-flex;align-items:center;position:fixed;' +
        'right:18px;bottom:18px;z-index:2147483646;flex:none;';
      lastGearRect = null;
      return true;
    }
    const parent = gearDiv.parentElement;
    if (host.parentElement !== parent) {
      parent.insertBefore(host, gearDiv.nextSibling);
    }
    host.style.cssText =
      'all:initial;display:inline-flex;align-items:center;vertical-align:middle;' +
      'margin-left:12px;position:relative;z-index:2;flex:none;';
    lastGearRect = gearDiv.getBoundingClientRect();
    return true;
  };

  const positionPanelNearFab = (fab) => {
    if (!panel || !fab) return;
    const r = fab.getBoundingClientRect();
    const w = Math.min(372, Math.max(280, innerWidth - 16));
    const h = Math.min(560, Math.max(320, innerHeight - r.bottom - 20));
    panel.style.width = w + 'px';
    panel.style.height = h + 'px';
    panel.style.top = Math.min(r.bottom + 12, innerHeight - h - 8) + 'px';
    panel.style.right = Math.max(8, innerWidth - r.right) + 'px';
    panel.style.left = 'auto';
  };

  const buildFab = () => {
    host = document.createElement('div');
    host.id = 'igf-root';
    host.style.cssText = 'all:initial;display:inline-flex;align-items:center;margin-left:12px;position:relative;z-index:2;';
    const shadow = host.attachShadow({ mode: 'open' });

    const fab = document.createElement('button');
    fab.type = 'button';
    fab.title = 'Sincronizar, ver quem não te segue de volta';
    fab.setAttribute('aria-label', fab.title);
    fab.style.cssText =
      'all:initial;display:inline-flex;align-items:center;gap:6px;height:40px;' +
      'padding:0 12px 0 2px;border:0;border-radius:999px;' +
      'cursor:pointer;background:linear-gradient(135deg,#feda75,#d62976,#962fbf,#4f5bd5);' +
      'box-shadow:0 3px 12px rgba(0,0,0,.45);';

    const icon = document.createElement('img');
    icon.src = chrome.runtime.getURL('images/icon128.png');
    icon.alt = '';
    icon.style.cssText = 'all:initial;display:block;width:36px;height:36px;border-radius:50%;flex:none;';
    fab.appendChild(icon);
    fabLabel = document.createElement('span');
    fabLabel.textContent = 'Sincronizar';
    fabLabel.style.cssText =
      'all:initial;display:block;color:#fff;font:600 12px/1.2 system-ui,sans-serif;white-space:nowrap;';
    fab.appendChild(fabLabel);

    const togglePanel = () => {
      if (!panel) {
        panel = document.createElement('iframe');
        panel.src = chrome.runtime.getURL('panel.html');
        panel.title = 'IG FollowGuard';
        panel.style.cssText =
          'all:initial;position:fixed;border:1px solid #2c2f35;' +
          'border-radius:12px;background:#121316;box-shadow:0 10px 40px rgba(0,0,0,.55);' +
          'z-index:2147483647;';
        document.body.appendChild(panel);
        positionPanelNearFab(fab);
      } else {
        const opening = panel.style.display === 'none';
        panel.style.display = opening ? 'block' : 'none';
        if (opening) positionPanelNearFab(fab);
      }
    };
    fab.addEventListener('click', togglePanel);

    shadow.appendChild(fab);
    refreshBadge();
    // Mount in the profile header (scrolls with the page, not viewport-sticky).
    let tries = 0;
    const tryAnchor = () => {
      if (mountHostNearGear() || ++tries > 20) return;
      setTimeout(tryAnchor, 250);
    };
    tryAnchor();
  };

  const removeFab = () => {
    if (host) {
      host.remove();
      host = null;
      fabLabel = null;
      liveChip = null;
    }
    if (panel) {
      panel.remove();
      panel = null;
    }
  };

  // True when the anchor gear vanished or its viewport rect moved >2px since
  // the last mount (scroll/resize/SPA re-layout). Cheap: one XPath probe.
  const gearRectMoved = () => {
    const gear = findGearDiv();
    if (!gear) return false; // gear gone entirely, leave the FAB where it is
    const r = gear.getBoundingClientRect();
    if (!lastGearRect) {
      // Current anchor is the fixed fallback; the real gear is back, so move
      // the FAB into the header rather than leaving it floating forever.
      lastGearRect = r;
      return true;
    }
    const moved =
      Math.abs(r.left - lastGearRect.left) > 2 || Math.abs(r.top - lastGearRect.top) > 2;
    lastGearRect = r;
    return moved;
  };

  const tick = () => {
    const p = location.pathname;
    // The page itself proves ownership via its header gear, even on a fresh
    // profile with no sync yet. Identity-only gating made the FAB impossible
    // to reach before the first sync that sets ownUsername.
    if (isOwnProfilePath(p) || findStrictOwnGear() || hasOwnProfileText()) {
      if (!host) {
        buildFab();
      } else if (p !== lastPath || gearRectMoved()) {
        mountHostNearGear(); // SPA nav or layout shift: re-anchor next to the gear
      }
    } else if (host) {
      removeFab();
    }
    lastPath = p;
  };

  const adoptOwn = (r) => {
    if (r) {
      own = r;
      tick();
    }
  };

  const extOrigin = `chrome-extension://${chrome.runtime.id}`;
  window.addEventListener('message', (ev) => {
    if (ev.origin !== extOrigin) return;
    if (!ev.data || !host || !panel) return;
    if (ev.data.type === 'igf-close-panel' && panel) panel.style.display = 'none';
    // 'igf-panel-ready' needs no handling: the FAB title stays clean (the old
    // " · painel OK" suffix was pure screen-reader noise).
  });

  // Re-anchor on viewport resize, the profile header reflows with the width.
  window.addEventListener('resize', () => {
    if (host) mountHostNearGear();
  });

  chrome.runtime.onMessage.addListener((msg) => {
    if (!msg || msg.igf !== 'sync-hint') return;
    if (msg.active) showSyncBanner();
    else hideSyncBanner();
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== 'local') return;
    if (changes['igf.state']) {
      refreshBadge();
      if (!own) resolveOwn().then(adoptOwn);
    }
  });

  (async () => {
    own = await resolveOwn();
    tick();
    setInterval(tick, 750); // SPA navigation watcher (no reloads on IG)
    // Identity resolution retry: capped backoff (5s → 60s) AND a hard retry
    // cap. After the V3 fix get-own answers from storage only, so an
    // unresolved identity means the user has not synced yet, asking forever
    // on every IG tab is pointless message spam. storage.onChanged re-arms
    // resolution.
    let ownRetryMs = 5000;
    let ownRetries = 0;
    const scheduleOwnRetry = () => {
      if (own) return;
      setTimeout(async () => {
        if (own) return;
        let r = null;
        try { r = await resolveOwn(); } catch { r = null; }
        if (r) {
          ownRetryMs = 5000;
          adoptOwn(r);
          return;
        }
        ownRetries += 1;
        if (ownRetries > 8) return;
        ownRetryMs = Math.min(ownRetryMs * 2, 60000);
        scheduleOwnRetry();
      }, ownRetryMs);
    };
    scheduleOwnRetry();
    setInterval(refreshBadge, 30000);
  })();
})();
