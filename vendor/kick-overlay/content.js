// Kick Overlay — content script.
//
// Runs on https://www.twitch.tv/* AND https://www.youtube.com/*,
// https://m.youtube.com/*, https://youtu.be/* (see manifest). On a Twitch
// channel page it overlays the streamer's Kick or YouTube stream onto the
// Twitch player. On a YouTube page (watch / channel) it resolves the page's
// channel, finds the INVERSE mapping (a mapping whose yt/ytId matches) and
// mounts the Kick player over the YT player. kick.com itself is never
// modified by this content script.
//
// While enabled and the streamer is live on Kick or YouTube too, overlays the
// streamer's REAL Kick or YouTube stream over the Twitch player. The native
// Twitch player is paused and muted while either overlay player is active.
//
// Sources: Kick = the SAME engine kick.com uses (Amazon IVS web player,
// amazon-ivs-player) playing the same playback_url the VOD.RIP downloader
// (full HD, all IVS renditions). The IVS player runs in an extension
// page iframe (player.html) so the wasm worker is same-origin and the
// playback_url fetch rides on host_permissions. YouTube = the extension's
// OWN HLS player (player.html?m=hls) fed by a background-minted stream: the
// official live_stream embed cannot initialize on bot-gated/cookieless
// sessions (the server bakes "Erro 153" into the page), so the yt frame
// speaks the same __koKick protocol as IVS. Return-to-live is the #ko-golive
// pill (seekToLive over the bridge) — the frame has no native chip to lean
// on. The channel handle is resolved to its UC... id by the
// service worker.
//
// ONE player rendering at all times (user mandate 2026-08-13): the hidden
// players are PAUSED (not just covered) — kick frame, yt iframe, and the
// native Twitch player all pause while another layer is shown; switching
// resumes instantly (buffers are kept; kick/yt seek back to the live edge
// on return). Both overlay players offer seek-back within their live
// window: kick seeks its full DVR broadcast, the YT HLS layer rews into
// the ~20s live buffer. Arrow-left/right and the seekbar drive the same
// clamped seek path.
//
// Manual player switches NEVER wait on the Twitch player state: clicking
// KICK/YOUTUBE/TWITCH always takes effect immediately (the Twitch-live
// gate was removed 2026-08-13 — it was destroying the kick player on
// Twitch ad transitions and making the switch appear broken).
'use strict';

const KEY = 'ko.v2';
const POLL_MS = 20000;   // live-status re-check while enabled
const RECT_MS = 400;     // geometry + pause/mute enforcement tick
const YT_EMBED_GRACE = 8000; // yt embed must init (onReady) within this or fall back to kick
const SPA_MS = 900;      // Twitch SPA pathname poll (no reload on channel nav)
const HIDE_TICKS = 3;    // consecutive ticks without a Twitch player before hiding
const MAX_RECONNECT = 3; // kick fatal retries (fresh playback_url each time)
const ARROW_SEEK_SEC = 5; // per-press arrow-left/right step inside the live window

// YouTube page hosts (inverse-mapping mode) vs Twitch (forward mapping).
const YT_HOSTS = new Set(['www.youtube.com', 'm.youtube.com', 'youtube.com', 'youtu.be']);
const onYtHost = () => YT_HOSTS.has(location.hostname);
// YT watch-page channel anchor: the meta tag is the stable one; ytInitialData
// header metadata is the best-effort fallback (YT DOM churns — never throw).
function ytPageChannelId() {
  try {
    const meta = document.querySelector('meta[itemprop="channelId"]');
    const id = meta && meta.getAttribute && meta.getAttribute('content');
    if (id && /^UC[0-9A-Za-z_-]{22}$/.test(id)) return id;
    const pr = window.ytInitialData && window.ytInitialData.playerResponse &&
      window.ytInitialData.playerResponse.videoDetails;
    if (pr && pr.channelId && /^UC[0-9A-Za-z_-]{22}$/.test(pr.channelId)) return pr.channelId;
    const md = window.ytplayer && window.ytplayer.config && window.ytplayer.config.data &&
      window.ytplayer.config.data.channelId;
    if (md && /^UC[0-9A-Za-z_-]{22}$/.test(md)) return md;
  } catch {
    /* best-effort */
  }
  return null;
}
// Channel handle/name identities the page advertises (watch pages carry the
// owner in the metadata microformat: <link itemprop="url" href="&/@handle">
// and <meta itemprop="name">; /@handle pages carry it in the pathname).
function ytPageHandle() {
  try {
    const mh = location.pathname.match(/^\/@([A-Za-z0-9._-]{3,40})(?:\/|$)/);
    if (mh) return mh[1].toLowerCase();
    const lk = document.querySelector('link[itemprop="url"]');
    const href = lk && lk.getAttribute && lk.getAttribute('href');
    const lm = href && href.match(/\/@([A-Za-z0-9._-]{3,40})(?:\/|$)/);
    if (lm) return lm[1].toLowerCase();
  } catch {
    /* best-effort */
  }
  return null;
}
function ytPageName() {
  try {
    const nm = document.querySelector('meta[itemprop="name"]');
    const v = nm && nm.getAttribute && nm.getAttribute('content');
    if (v && String(v).trim()) return String(v).trim().toLowerCase();
  } catch {
    /* best-effort */
  }
  return null;
}
// The watch/youtu.be video id the page is about (videoId fallback tier).
function ytPageVideoId() {
  try {
    if (location.hostname === 'youtu.be') {
      const m = location.pathname.match(/^\/([A-Za-z0-9_-]{6,20})(?:\/|$)/);
      if (m) return m[1];
    }
    if (location.pathname === '/watch') {
      const v = new URLSearchParams(location.search).get('v');
      if (v && /^[A-Za-z0-9_-]{6,20}$/.test(v)) return v;
    }
  } catch {
    /* best-effort */
  }
  return null;
}
// A mapping may point at a live VIDEO (watch/youtu.be/live URL) instead of a
// channel. Such a value must mint exactly that video, not resolve the channel
// and pick whatever is live there at the moment.
function ytDirectVideoId(value) {
  const v = String(value || '').trim();
  if (!v) return null;
  if (v.toLowerCase().startsWith('video:')) {
    const id = v.slice(6).trim();
    return /^[0-9A-Za-z_-]{11}$/.test(id) ? id : null;
  }
  const m = v.match(
    /(?:youtube\.com\/(?:watch\?(?:[^#]*&)?v=|live\/|embed\/|shorts\/)|youtu\.be\/)([0-9A-Za-z_-]{11})(?:[?&#/]|$)/i,
  );
  return m ? m[1] : null;
}
// Identity of the page for the mapping table. Twitch: the channel slug.
// YouTube: the channel's UC id (watch/channel pages bake the meta tag into
// the HTML), else the /@handle, else the video id (youtu.be / watch).
function ytPageIdentity() {
  const cid = ytPageChannelId();
  if (cid) return 'host:yt:' + cid;
  const m = location.pathname.match(/^\/channel\/(UC[0-9A-Za-z_-]{22})(?:\/|$)/);
  if (m) return 'host:yt:' + m[1];
  const h = ytPageHandle();
  if (h) return 'host:yt:@' + h;
  const v = ytPageVideoId();
  if (v) return 'host:yt:' + v.toLowerCase();
  return null; // home / search / other non-channel pages: no overlay identity
}
// Inverse mapping on YT pages: the stored table maps twitchSlug -> {kick,
// yt, ytId}. The YT page searches the VALUES, not the keys. Priority
// (contract): ytId > yt-name > same-handle > videoId.
function resolveYtPageKick() {
  const cid = ytPageChannelId();
  const handle = ytPageHandle();
  const name = ytPageName();
  const names = new Set();
  if (cid) names.add(cid.toLowerCase());
  if (handle) names.add(handle);
  if (name) names.add(name);
  // Normalize a stored yt value ('@x', 'x', 'https://www.youtube.com/@x')
  // to its comparable last-segment form.
  const norm = (yt) => {
    let s = String(yt || '').trim().toLowerCase();
    if (!s) return null;
    const u = s.match(/youtube\.com\/(@?[A-Za-z0-9._-]{2,40})/);
    if (u) s = u[1];
    if (s.startsWith('http')) return null;
    return s.replace(/^@/, '');
  };
  const slugs = Object.keys(KO.mappings);
  for (const slug of slugs) {
    const m = KO.mappings[slug];
    if (!m || typeof m !== 'object') continue;
    if (cid && m.ytId && String(m.ytId).toLowerCase() === cid.toLowerCase()) return { slug, m, via: 'ytId' };
  }
  // A mapping may store a live VIDEO url. Match it before the name tiers so a
  // video-specific mapping wins over a channel/handle guess.
  const vid = ytPageVideoId();
  if (vid) {
    for (const slug of slugs) {
      const m = KO.mappings[slug];
      if (!m || typeof m !== 'object' || !m.yt) continue;
      if (ytDirectVideoId(m.yt) === vid) return { slug, m, via: 'video' };
    }
  }
  for (const slug of slugs) {
    const m = KO.mappings[slug];
    if (!m || typeof m !== 'object' || !m.yt) continue;
    const n = norm(m.yt);
    if (n && names.has(n)) return { slug, m, via: 'yt' };
  }
  // Same-handle: the mapping whose kick slug matches the page handle (kick
  // and YT handles collide most of the time).
  if (handle) {
    for (const slug of slugs) {
      const m = KO.mappings[slug];
      if (!m) continue;
      const kick = (typeof m === 'string' ? m : m.kick) || '';
      if (kick && kick.toLowerCase() === handle) return { slug, m: typeof m === 'string' ? { kick: m } : m, via: 'handle' };
    }
    // No stored mapping at all — same-handle doctrine (mirrors the Twitch
    // path's `m.kick || slug`): the kick channel named like the page.
    return { slug: 'host:yt:@' + handle, m: { kick: handle }, via: 'handle' };
  }
  // A YouTube VIDEO id and a UC channel id are not kick handles, and the tier
  // that derived one from the other invented a channel that cannot exist: every
  // such page then probed https://kick.com/api/v{1,2}/channels/<guessed> from
  // the youtube.com origin, which the browser blocks ("Unsafe attempt to load
  // URL ... from frame with URL https://www.youtube.com/watch?...", measured in
  // the owner console 2026-11-07, two blocked requests per video). No match,
  // no overlay -- the doctrine three lines above already says never guess
  // another streamer's stream onto a page.
  return null;
}
// Diagnostics stay inside the extension's service-worker console. Only the
// event name is logged there; payloads are intentionally not forwarded.
function diag(ev, data) {
  try {
    chrome.runtime.sendMessage({ __koDiag: { ev, data: data || {} } }, () => void chrome.runtime.lastError);
  } catch {
    /* beacon must never break the overlay */
  }
}

// Fire-and-forget async entry points (probe/apply/reconnect/init) must
// never reject into the console or the chrome://extensions error badge.
// Any failure becomes a diag event instead.
function fire(fn) {
  try {
    const p = fn();
    if (p && typeof p.catch === 'function') {
      p.catch((e) => diag('guard', { err: String((e && e.message) || e).slice(0, 120) }));
    }
  } catch (e) {
    diag('guard', { err: String((e && e.message) || e).slice(0, 120) });
  }
}

// Twitch routes that look like /<slug> but are not channels.
const NOT_CHANNEL = new Set([
  'directory', 'downloads', 'friends', 'gift', 'jobs', 'login', 'notifications',
  'p', 'prime', 'settings', 'subscriptions', 'turbo', 'events', 'search',
  'wallet', 'moderation', 'popout', 'videos', 'clips', 'team', 'tags',
  // Single-segment pages that are NOT a channel root either: they have no
  // channel player (and no channel of that name — Twitch reserves the path).
  'clip', 'following', 'inventory', 'drops', 'squad', 'store', 'activate',
]);

// Build marker for the diag stream — lets us tell which code a tab runs
// (content scripts of pre-reload tabs survive extension reloads).
const KO_VER = '0.8.55';
// ONE canonical yt state object: every reset site (boot, teardown, the
// frame-death watchdog) must agree, or a drained/live flag survives a rebuild.
function freshYtState() {
  return { ready: false, playing: false, muted: true, live: false, ended: false, dur: 0, ct: 0, lat: 0, error: 0 };
}

const KO = {
  playerPreference: 'kick',
  enabled: false,
  adblock: true,  // Twitch SSAI token/playlist adblock (default on)
  player: 'kick', // 'kick' | 'youtube' | 'twitch' — switching never rebuilds players
  mappings: {},   // twitchSlug -> kickSlug (string) | {kick, yt, ytId}
  host: null,     // 'twitch' | 'yt' — set by apply()/probe(); drives rect + anchor paths
  ytPageTarget: null, // resolveYtPageKick() result on YT pages: {slug, m, via}
  ytPageId: null,  // currentSlug() of the YT page whose mapping is bound
  ytBoundMappings: null, // the KO.mappings object identity that produced that binding
  slug: null,
  kickSlug: null,
  ytRaw: '',
  ytId: null,
  activeUrl: null, // kick playback_url currently loaded in the frame
  wrap: null,      // overlay container — persists across switches
  kickFrame: null, // <iframe src=player.html> (IVS engine, same as kick.com)
  kickWin: null,   // kickFrame.contentWindow (set on first ready message)
  kickReady: false,
  kickState: null, // last {state, paused, muted, volume, pos, lat, q, qcount} from the frame
  lastKickSt: 0,   // epoch ms of the last st message (frame-death watchdog)
  lastYtSt: 0,     // epoch ms of the last yt st message (yt frame-death watchdog)
  pendingUrl: null,// playback_url queued until the frame reports ready
  kickVol: 1,
  kickMuted: true, // user's kick mute choice (persisted; hidden-mute is separate); first-run default MUTED
  kickUrlT: 0,      // epoch ms of the current playback_url load (dead-url watchdog)
  kickProbeAt: 0,   // epoch ms the 20s probe loop last CONFIRMED the kick source live
  ytProbeAt: 0,     // epoch ms the probe loop last confirmed the yt source alive/minting
  ytNoEvidence: 0,  // consecutive probe cycles that learned nothing (no live, no failure, no fresh embed)
  kickEverPlayed: false, // current url reached Playing at least once (re-buffers ≠ dead url)
  kickDvrUrl: null, // replay source (sources.dvr) from the playback bootstrap
  kickOnDvr: false, // frame is playing the DVR url (replay mode)
  kickDur: 0,       // broadcast duration (IVS getDuration) — seek-bar range
  kickStreamStart: null, // v1/video created_at (ISO-Z, absolute) — bar max base
  kickDvrFetchedAt: 0, // when kickStreamStart was captured (elapsed grows)
  kickStreamId: null, // live stream id (v2 livestream.id) — DVR entry match
  twDeleted: false, // user deleted the Twitch player (popup) — restored on reload
  lastRect: null,   // last Twitch player rect (keeps the overlay pinned when deleted)
  dvrFetchedFor: null, // playback_url the DVR source was fetched for (once per url)
  ytVol: 1,         // user's YouTube volume in the player bridge's 0..1 range
  ytMuted: false,   // user's YouTube mute choice (persisted)
  ytState: freshYtState(),
  ytHlsUrl: null,   // last minted HLS manifest url (refreshed under the background cache TTL)
  ytHlsAt: 0,       // epoch ms of the successful mint
  ytHlsFailed: false, // last mint (or a fatal frame error) failed - fall back to kick
  ytHlsFailedAt: 0,   // epoch ms of the failure (retry backoff)
  ytKickFallbackAt: 0, // epoch ms of the last yt->kick fallback probe (5s throttle)
  ytLoadedUrl: null, // url currently handed to the yt frame (re-load on change)
  ytUnlock: false,
  twLive: false,       // sticky: Twitch channel confirmed live on this page
  twWasPlaying: false, // Twitch was playing when we paused it → resume on switch back
  twPaused: new Set(), // the elements THIS extension paused (resume only these)
  seeking: false,
  reconnectCount: 0,
  stableSince: null, // epoch ms of the current uninterrupted Playing run (budget reset)
  pollTimer: null,
  rectTimer: null,
  spaTimer: null,
  hideTicks: 0,
  stallTicks: 0,
  lastTickT: 0,
  frameSeq: 0, // iframe-creation counter — identity proof for the status hook
  lastPath: location.pathname + '@' + location.hostname,
};

// ---- storage ----------------------------------------------------------------

// Audio intent is TAB-LOCAL and lives in ko-audio.js (persisted in that tab's
// sessionStorage). It is deliberately absent from the shared `ko.v2` record: a
// single shared row made one tab's mute reach every other tab through
// storage.onChanged, which is the owner's report of 2026-11-08 ("mutar uma aba
// e todas mutarem. e vice versa"). KO.kickMuted/kickVol/ytMuted/ytVol are only
// the UI mirror of the arbiter's intent, refreshed by mirrorAudio().
function mirrorAudio() {
  const audio = window.KOAudio;
  if (!audio) return;
  const k = audio.intent('kick');
  const y = audio.intent('yt');
  if (KO.audioNative === 'page') {
    const p = audio.intent('page');
    KO.pageMuted = p.muted;
    KO.pageVol = p.volume;
  }
  KO.kickMuted = k.muted;
  KO.kickVol = k.volume;
  KO.ytMuted = y.muted;
  KO.ytVol = y.volume;
  updateKickVolUI();
}

function loadState() {
  return new Promise((res) => {
    chrome.storage.local.get(KEY, (o) => {
      void chrome.runtime.lastError;
      const s = (o && o[KEY]) || {};
      KO.enabled = s.enabled === undefined ? true : !!s.enabled;
      KO.adblock = s.adblock === undefined ? true : !!s.adblock;
      KO.player = s.player === 'twitch' ? 'twitch' : s.player === 'youtube' ? 'youtube' : 'kick';
      // Fresh profile (nothing stored yet): never emit audio until the user
      // chooses. The tab's own persisted choice is restored by ko-audio.js, so
      // nothing here may clobber it.
      // (A fresh profile used to seed KO.kickMuted = true here. That is a mute the
  // user never chose, and the arbiter owns the intent now, so the seed is gone:
  // every surface starts audible and a swap inherits.)
      KO.playerPreference = KO.player;
      KO.mappings = s.mappings && typeof s.mappings === 'object' ? s.mappings : {};
      res();
    });
  });
}

function saveState(persistPlayer = false) {
  return new Promise((res) => {
    if (persistPlayer) KO.playerPreference = KO.player;
    // playerAt is the popup's retry-intent marker; when the overlay has seen
    // one it must carry it through its own writes unchanged — echoes that
    // erase it would make a later same-value re-pick indistinguishable from a
    // no-op (0.8.6 pain-4). Omit it entirely until the first popup pick.
    const rec = {
      enabled: KO.enabled,
      adblock: KO.adblock !== false,
      mappings: KO.mappings,
      // The YouTube fallback changes KO.player for this session only.
      player: KO.playerPreference,
      // NO audio here: the mute/volume intent is per tab (ko-audio.js) and a
      // shared row is exactly what made one tab mute every other one.
    };
    if (typeof KO.playerAt === 'number') rec.playerAt = KO.playerAt;
    chrome.storage.local.set({ [KEY]: rec }, () => {
      void chrome.runtime.lastError;
      res();
    });
  });
}

chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== 'local' || !changes[KEY]) return;
  const s = changes[KEY].newValue || {};
  const prev = changes[KEY].oldValue || {};
  const pChanged =
    !!s.enabled !== !!prev.enabled ||
    (s.player || 'kick') !== (prev.player || 'kick') ||
    JSON.stringify(s.mappings || {}) !== JSON.stringify(prev.mappings || {});
  KO.enabled = !!s.enabled;
  KO.adblock = s.adblock === undefined ? true : !!s.adblock;
  if (typeof s.playerAt === 'number') KO.playerAt = s.playerAt; // popup intent marker (echoes preserve it)
  const nextPlayer = s.player === 'twitch' ? 'twitch' : s.player === 'youtube' ? 'youtube' : 'kick';
  // A volume/mapping write during the session-only fallback carries the
  // preferred player back to storage; do not let that self-write undo the
  // active fallback. A different incoming player is a real popup switch.
  // A manual youtube switch is an explicit retry request: clear stale mint
  // evidence so the next probe re-mints instead of honouring the 30s backoff
  // with a dead flag (0.8.3 symptom 2 — a flip back to youtube silently
  // handed back to kick while ytHlsFailed stayed true from an old failure).
  // Gated on a GENUINE switch (the stored player actually changing): the
  // persisted field is the preference, and the yt->kick fallback is in-memory
  // only, so a volume/mute/mapping echo from a popup or second tab also
  // arrives with player === 'youtube' — wiping the evidence on every such
  // write, defeating the backoff once per write and re-paying a mint on a
  // dead url.
  if (nextPlayer === 'youtube' && (prev.player || 'kick') !== 'youtube') {
    KO.ytHlsFailed = false;
    KO.ytHlsFailedAt = 0;
  }
  // Re-picking youtube (same stored value) while a session-only yt->kick
  // fallback is live is ALSO a retry request — the pain-4 hole: storage
  // keeps player:'youtube' (the fallback never persists), so a popup re-pick
  // arrives as a same-value write that neither the gate above (player
  // unchanged) nor `:366` (preference unchanged) acts on, and KO.player sits
  // on 'kick'. The retry is separated from a volume/mute/mapping/saveState
  // echo by the popup's explicit intent marker: popup.js stamps `playerAt =
  // Date.now()` on EVERY player change, and nothing else (the overlay's own
  // saveState, a second tab's volume/mapping write) ever stamps it. So
  // `s.playerAt !== prev.playerAt` means the user actually re-picked the
  // player — fire immediately, no 30s backoff wait, and it covers BOTH
  // fallback triggers (ytHlsFailed OR an embed-stall that handed KO.player
  // to kick with ytHlsFailed still false). Firing apply() re-probes this
  // active layer, so KO.player must be pushed back to 'youtube' or probe()
  // keeps dispatching to probeKickLayer.
  else if (
    nextPlayer === 'youtube' && KO.player === 'kick' &&
    typeof s.playerAt === 'number' && s.playerAt !== prev.playerAt
  ) {
    KO.ytHlsFailed = false;
    KO.ytHlsFailedAt = 0;
    KO.player = 'youtube';
    fire(apply);
  }
  if (KO.player === KO.playerPreference || nextPlayer !== KO.playerPreference) KO.player = nextPlayer;
  KO.playerPreference = nextPlayer;
  KO.mappings = s.mappings && typeof s.mappings === 'object' ? s.mappings : {};
  // probe() only re-reads the mapping when the channel identity changes, so a
  // popup edit for the CURRENT Twitch channel used to be ignored until reload
  // (the pChanged apply() re-probed with the old KO.ytRaw). Mirror the row
  // into the live state now; probe() then sees the new value immediately.
  if (!onYtHost() && KO.slug) {
    const m = KO.mappings[KO.slug];
    if (m && typeof m === 'object') {
      KO.kickSlug = m.kick || KO.slug;
      KO.ytRaw = m.yt || '';
      KO.ytId = m.ytId || null;
    } else if (typeof m === 'string') {
      KO.kickSlug = m;
      KO.ytRaw = '';
      KO.ytId = null;
    } else {
      KO.kickSlug = KO.slug; // same-handle fallback
      KO.ytRaw = '';
      KO.ytId = null;
    }
  }
  if (pChanged) fire(apply); // hot toggle / remap / player switch — no page reload
});

// ---- helpers ----------------------------------------------------------------

function currentSlug() {
  if (onYtHost()) return ytPageIdentity();
  const seg = location.pathname.split('/').filter(Boolean);
  if (!seg.length) return null;
  const s = decodeURIComponent(seg[0]).toLowerCase();
  if (!/^[a-z0-9_]{2,25}$/.test(s) || NOT_CHANNEL.has(s)) return null;
  return s;
}

// Is this route one whose PLAYER the overlay is allowed to mirror?
// The overlay is a position:fixed layer that copies a player's viewport rect,
// so it only makes sense where the page actually shows that player:
//   Twitch  -> the channel root only (/<slug>). /<slug>/clips, /<slug>/videos,
//              /<slug>/about, /clip/<id>, /directory/... are different layouts.
//   YouTube -> the watch/live pages (and youtu.be). /@handle, /channel/...,
//              /feed, /results, /shorts have no player slot to mirror.
// Both hosts KEEP a stale player element in the DOM when you SPA away from a
// player route (Twitch's .persistent-player keeps its old rect), so without
// this gate the overlay followed that ghost and stayed pinned over the new
// layout — the "/<channel>/clips breaks the page" bug (owner report
// 2026-10-26). The route is the only reliable signal: the ghost element
// still reports width/height and a plausible card ancestor.
function overlayTargetRoute() {
  if (onYtHost()) {
    const p = location.pathname;
    if (location.hostname === 'youtu.be') return /^\/[A-Za-z0-9_-]{6,20}(?:\/|$)/.test(p);
    if (p === '/watch') {
      try {
        return !!new URLSearchParams(location.search).get('v');
      } catch {
        return false;
      }
    }
    return /^\/live\/[A-Za-z0-9_-]{6,20}(?:\/|$)/.test(p);
  }
  // Twitch: exactly one path segment, and it must be a channel slug.
  const segs = location.pathname.split('/').filter(Boolean);
  if (segs.length !== 1) return false;
  const s = decodeURIComponent(segs[0]).toLowerCase();
  return /^[a-z0-9_]{2,25}$/.test(s) && !NOT_CHANNEL.has(s);
}

// Largest visible page <video> that is not ours — the active Twitch player.
// Ranking (0.8.39): the channel player is a <video> inside a player CARD
// (.video-ref / .video-player / .persistent-player) inside the page's MAIN
// layout; Twitch portals the clip viewer modal and the sidebar hover preview
// into a body-level root. Without the ranking the rect loop jumped the overlay
// onto a clip modal opened from the channel page, and onto hover previews.
// Every tier falls back to the next so an unexpected layout still resolves.
function twitchVideo() {
  const visible = [...document.querySelectorAll('video')].filter((v) => v.getClientRects().length);
  const largest = (list) => {
    let best = null;
    let bestArea = 0;
    for (const v of list) {
      const r = v.getBoundingClientRect();
      const a = r.width * r.height;
      if (a > bestArea) {
        bestArea = a;
        best = v;
      }
    }
    return best;
  };
  const inCard = (v) => {
    for (let e = v, i = 0; e && i < 6; e = e.parentElement, i++) {
      const cls = (e.className || '').toString();
      if (cls.includes('video-ref') || cls.includes('video-player') || cls.includes('persistent-player')) return true;
    }
    return false;
  };
  const main = document.querySelector('main.twilight-main, main');
  const canTestMain = !!(main && typeof main.contains === 'function');
  const cards = visible.filter(inCard);
  const cardsInMain = canTestMain ? cards.filter((v) => main.contains(v)) : [];
  return largest(cardsInMain) || largest(cards) || largest(visible);
}

function twitchIsLive(v) {
  return !!(v && !v.paused && v.readyState >= 2 && v.currentTime > 0);
}

// Sticky "Twitch is live" — survives OUR pause (overlay shown pauses the
// native player; a paused live must not be treated as offline). Used for
// badges/status only — it no longer gates any player switch.
function updateTwLiveSticky(v) {
  if (twitchIsLive(v)) {
    KO.twLive = true;
  } else if (!v || v.readyState < 1) {
    if (!v) KO.twLive = false;
  }
  // else: video exists but paused by us → keep sticky value
}

// Kick stream source — THE full-HD playback_url (same endpoint the VOD.RIP
// downloader uses; all IVS renditions incl. 1080p+; v2 exposes it TOP-LEVEL).
// Live iff the `livestream` object exists: kick's v2 channel endpoint ALSO
// returns a stale top-level playback_url for OFFLINE channels (proven with
// nyro — livestream:null + playback_url present → the url does not stream),
// which used to put a dead black player over Twitch.
// A kick channel handle: 3-25 chars, letters/digits/underscore/hyphen. Anything
// else is not a channel, so probing kick.com for it only burns a blocked
// cross-origin request.
const KICK_SLUG_RE = /^[a-z0-9][a-z0-9_-]{2,24}$/i;
function plausibleKickSlug(slug) {
  const s = String(slug || '').trim();
  return KICK_SLUG_RE.test(s) && !/^uc[0-9a-z_-]{22}$/i.test(s);
}

async function kickPlaybackUrl(slug) {
  if (!plausibleKickSlug(slug)) return { live: false };
  const enc = encodeURIComponent(slug);
  const probes = [
    `https://kick.com/api/v2/channels/${enc}`,
    `https://kick.com/api/v1/channels/${enc}`,
  ];
  for (const url of probes) {
    try {
      const r = await fetch(url, { credentials: 'omit' });
      if (!r.ok) continue;
      const d = await r.json();
      const ls = d && d.livestream;
      if (ls) {
        if (ls.playback_url) return { live: true, url: ls.playback_url, streamId: ls.id || null };
        if (d && d.playback_url) return { live: true, url: d.playback_url, streamId: ls.id || null };
      }
      return { live: false }; // livestream null (or url-less) → channel offline
    } catch {
      // transient — try next endpoint / next poll tick
    }
  }
  return { live: false };
}

// Badge texts are clipped by Chrome at 4 chars — every badge is one of the
// normalized <=4-char tokens below, with the PHASE carried by the color:
//   KICK green = Playing | KICK amber = connecting (url/ready pending)
//   KICK gray  = failed/offline | YT red = live | YT amber = minting/loading
//   YT gray    = failed | TW/OFF gray | '' clear.
function setBadge(text, color) {
  try {
    chrome.action.setBadgeBackgroundColor({ color: color || [0, 0, 0, 0] });
    chrome.action.setBadgeText({ text: text || '' });
  } catch {
    /* badge is cosmetic */
  }
}

// ---- YouTube bridge ---------------------------------------------------------

// YouTube layer — the extension's OWN HLS player (player.html?m=hls). The
// live_stream embed cannot initialize on bot-gated/cookieless sessions: the
// server bakes an error config ("Erro 153") into the page and the player
// never issues an innertube request, so no pot in the URL can fix it. The
// background mints the stream via an anonymous MWEB player API call (the
// yt-dlp recipe) and the HLS frame speaks the same __koKick protocol as IVS.
const PLAYER_ORIGIN = new URL(chrome.runtime.getURL('player.html')).origin;

function ytSend(o) {
  const f = document.getElementById('ko-yt');
  const token = f && f.dataset.koToken;
  if (!f || !f.contentWindow || !token) return;
  // Before the frame's navigation commits its contentWindow still belongs to
  // the youtube.com origin, so a post with the extension as targetOrigin is
  // rejected and the command is dropped (owner console 2026-11-07). Queue
  // until the frame reports in.
  if (f.dataset.koReady !== '1') {
    if (!KO.ytQueue) KO.ytQueue = [];
    if (KO.ytQueue.length < 32) KO.ytQueue.push(o);
    return;
  }
  try {
    f.contentWindow.postMessage({ __koKick: { ...o, _koToken: token } }, PLAYER_ORIGIN);
  } catch {
    /* frame gone */
  }
}

function ytReady() {
  const f = document.getElementById('ko-yt');
  if (f) f.dataset.koReady = '1';
  const q = KO.ytQueue || [];
  KO.ytQueue = [];
  for (const msg of q) ytSend(msg);
}

function ytCmd(cmd, arg) {
  switch (cmd) {
    case 'play': return ytSend({ t: 'play' });
    case 'pause': return ytSend({ t: 'pause' });
    case 'mute': return ytSend({ t: 'mute', m: arg === undefined ? true : !!arg });
    case 'unmute': return ytSend({ t: 'mute', m: false });
    case 'setVolume': return ytSend({ t: 'volume', v: arg });
    case 'seekToLive': return ytSend({ t: 'seekToLive' });
    case 'seek': return ytSend({ t: 'seek', s: arg });
  }
}

function resolveYtChannel(raw) {
  return new Promise((res) => {
    try {
      chrome.runtime.sendMessage({ type: 'ko-resolve-yt', value: raw }, (r) => {
        diag('yt_resolve', { raw, id: (r && r.id) ? r.id.slice(0, 10) : null, err: (r && r.error) || null });
        res((r && r.id) || null);
      });
    } catch {
      res(null);
    }
  });
}

async function ensureYtId() {
  if (KO.ytId) return true;
  if (!KO.ytRaw) return false;
  KO.ytId = await resolveYtChannel(KO.ytRaw);
  // Persist only onto a REAL table row. On a YT page with no stored mapping
  // KO.slug is a synthetic 'host:yt:…' key — writing it would poison the
  // owner's table (and the popup would show a ghost channel).
  if (KO.ytId) {
    const m = KO.mappings[KO.slug];
    if (m && typeof m === 'object' && Object.prototype.hasOwnProperty.call(KO.mappings, KO.slug)) {
      m.ytId = KO.ytId;
      saveState();
    }
  }
  return !!KO.ytId;
}

// Mint the live HLS manifest through the background (MWEB player API call —
// Chrome transport, anonymous). The background caches the URL per video id
// for 5 min; content refreshes under that TTL so a re-mint re-resolves the
// live video id (stream restarts) without hammering innertube, and failures
// retry after a short backoff. The old one-shot flags stuck forever — a
// single failed mint ("sts not found", SW cold start, transient network)
// killed the yt layer for the whole page session (observed in the diag log:
// yt_hls err -> yt_fallback, then never retried).
const YT_HLS_TTL_MS = 4 * 60 * 1000; // refresh before the background's 5-min cache expires
const YT_HLS_RETRY_MS = 30 * 1000;   // hard-fail backoff (transient bot-gate/network)
async function ensureYtHls() {
  const now = Date.now();
  if (KO.ytHlsUrl && now - (KO.ytHlsAt || 0) < YT_HLS_TTL_MS) return; // fresh mint
  if (KO.ytHlsFailed && now - (KO.ytHlsFailedAt || 0) < YT_HLS_RETRY_MS) return; // backoff
  const direct = ytDirectVideoId(KO.ytRaw);
  // A video-specific mapping must win over the resolved channel: the user
  // pointed at a live and the channel may have another one running. If that
  // video is over/restarted, fall back to the channel's current live.
  const refs = [];
  // The background accepts the \"video:<id>\" escape hatch for a bare id; a raw
  // 11-char string would otherwise be normalized as a channel handle.
  if (direct) refs.push('video:' + direct);
  if (KO.ytId && KO.ytId !== direct) refs.push(KO.ytId);
  if (!direct && KO.ytRaw && KO.ytRaw !== KO.ytId) refs.push(KO.ytRaw);
  const mint = (channelRef) =>
    new Promise((res) => {
      try {
        chrome.runtime.sendMessage({ type: 'ko-yt-play', channelRef }, (rr) => res(rr || {}));
      } catch {
        res({});
      }
    });
  try {
    let r = {};
    for (const ref of refs) {
      r = await mint(ref);
      if (r && r.url) break;
    }
    if (r && r.url) {
      KO.ytHlsUrl = r.url;
      KO.ytHlsAt = now;
      KO.ytHlsFailed = false;
      diag('yt_hls', { url: r.url.slice(0, 60), direct: !!direct });
    } else {
      KO.ytHlsFailed = true;
      KO.ytHlsFailedAt = now;
      diag('yt_hls', { err: (r && r.error) || 'no-url' });
    }
  } catch (e) {
    KO.ytHlsFailed = true;
    KO.ytHlsFailedAt = now;
    diag('yt_hls', { err: String(e).slice(0, 120) });
  }
}

function ensureYtIframe() {
  if (document.getElementById('ko-yt')) return;
  if (!KO.wrap) mount();
  if (!KO.ytHlsUrl) return;
  const iframe = document.createElement('iframe');
  iframe.id = 'ko-yt';
  const token = crypto.randomUUID();
  iframe.dataset.koToken = token;
  iframe.src = chrome.runtime.getURL(`player.html?m=hls&token=${encodeURIComponent(token)}`);
  iframe.setAttribute('allow', 'autoplay; fullscreen; encrypted-media');
  // No `allowFullscreen`: with `allow` present the property is redundant and
  // Chrome logs "Allow attribute will take precedence over 'allowfullscreen'"
  // on every frame (owner console 2026-11-07).
  KO.ytQueue = [];
  iframe.addEventListener('load', () => { ytReady(); });
  KO.wrap.appendChild(iframe);
  // Pain 2 (0.8.6): focus is deferred to the frame's 'load' — immediately
  // after appendChild the contentWindow is still the pre-navigation context,
  // so an eager focus() is inert AND on the frame-death rebuild path it would
  // steal window focus to the extension frame mid-sentence. Focus only when
  // the yt layer is actually shown (visible + selected).
  iframe.addEventListener('load', () => {
    // Pain 2 (0.8.6): focus deferred past 'load' and layer-gated — an
    // immediate focus() is inert (pre-navigation window) and a rebuild
    // stealing keystrokes mid-edit is worse than no focus. Only focus a
    // freshly-built frame when the yt layer is shown and the user is not
    // editing (mirror of the kick leg).
    if (typeof KO.frameSeq === 'number' && KO.ytFocusSeq === KO.frameSeq) return;
    KO.ytFocusSeq = KO.frameSeq;
    try {
      const ae = document.activeElement;
      const editing = ae && (ae.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(ae.tagName));
      if (KO.wrap && KO.wrap.style.display !== 'none' && KO.player === 'youtube' && !editing) {
        iframe.contentWindow && iframe.contentWindow.focus();
      }
    } catch { /* not ready */ }
  });
  KO.frameSeq++;
  KO.pendingYtUrl = KO.ytHlsUrl;
  KO.ytEmbedAt = Date.now();
  // ytId is only known once the handle resolved — never assume it.
  diag('yt_embed', { id: (KO.ytId || '').slice(0, 8), hls: !!KO.ytHlsUrl });
}

function enableYtUnlock() {
  if (KO.ytUnlock) return;
  KO.ytUnlock = true;
  const unlock = () => {
    KO.ytUnlock = false;
    KO._ytUnlockDoc = null;
    document.removeEventListener('pointerdown', unlock, true);
    if (KO.player !== 'youtube' || !KO.wrap || KO.wrap.style.display === 'none') return;
    if (window.KOAudio) window.KOAudio.setPolicy('yt', false); // gesture: retry audible
    ytCmd('play');
  };
  // teardown() unbinds a never-fired arm (same contract as teardownHotBar).
  KO._ytUnlockDoc = unlock;
  document.addEventListener('pointerdown', unlock, true);
}

let lastYtProbe = 0;
let ytFirstInfo = false;
window.addEventListener('message', (ev) => {
  const d = ev.data;
  if (!d || !d.__koKick || ev.origin !== PLAYER_ORIGIN) return;
  const f = document.getElementById('ko-yt');
  if (!f || ev.source !== f.contentWindow || d.__koKick._koToken !== f.dataset.koToken) return; // the yt (hls) frame only
  const m = d.__koKick;
  // A token-valid message proves the frame has navigated; flush what was held.
  if (f.dataset.koReady !== '1') ytReady();
  if (m.t === 'levels') {
    KO.ytState.qualities = Array.isArray(m.levels) ? m.levels : [];
    renderQualityMenu();
    return;
  }
  if (m.t === 'ready') {
    KO.ytWin = ev.source;
    KO.ytState.ready = true;
    if (!ytFirstInfo) {
      ytFirstInfo = true;
      diag('yt_ready', {});
    }
    // A fresh frame knows nothing: drop the command cache so the arbiter
    // re-asserts the user's state instead of trusting the frame that died.
    if (window.KOAudio) {
      window.KOAudio.forget('yt');
      window.KOAudio.apply();
    }
    ytSend({ t: 'getLevels' }); // vertical menu = the frame's REAL levels
    if (KO.pendingYtUrl) {
      ytSend({ t: 'load', url: KO.pendingYtUrl });
      KO.ytLoadedUrl = KO.pendingYtUrl;
      KO.pendingYtUrl = null;
      if (KO.player !== 'youtube') {
        ytSend({ t: 'mute', m: true });
        ytSend({ t: 'pause' });
      }
    }
    return;
  }
  if (m.t === 'st' && m.st) {
    KO.lastYtSt = Date.now(); // yt frame-death watchdog clock
    const st = m.st;
    const prevLive = KO.ytState.live;
    // hls.js state mapping — a paused-but-loaded video is still live. An
    // ENDED element is not: it drains and then reports 'Paused' forever from
    // the bridge's 1s timer, which is exactly how a dead youtube layer kept
    // pinning a black wrap (owner symptom 1). The bridge names that state
    // 'Ended' (0.8.5); it must answer "not live" here and at the keep-up gate.
    KO.ytState.playing = st.state === 'Playing';
    KO.ytState.ended = st.state === 'Ended';
    KO.ytState.muted = !!st.muted;
    KO.ytState.live = st.state === 'Playing' || st.state === 'Buffering' || st.state === 'Paused';
    KO.ytState.dur = st.dur || 0;
    KO.ytState.ct = st.pos || 0;
    KO.ytState.lat = st.lat || 0; // gap to the live edge (absolute seconds)
    KO.ytState.vq = (st.q && st.q.name) || '';
    KO.ytState.qualities = Array.isArray(st.qualities) ? st.qualities : [];
    // A fatal hls error is followed by the bridge's one automatic reload.
    // If the layer is demonstrably playing again, that error is stale — do
    // not let it trigger a kick fallback / gray badge for the rest of the
    // stream (observed on a transient live manifest reload).
    if (KO.ytHlsFailed && KO.ytState.live && KO.ytState.playing) {
      KO.ytHlsFailed = false;
      KO.ytHlsFailedAt = 0;
    }
    updatePlayUI();
    updateKickVolUI();
    renderQualityMenu();
    updateKickBar();
    // The frame's own slider is a user gesture; a value it reports that we did
    // not command becomes the user's intent. Never the reverse: what we sent is
    // already in the arbiter and comes back as an echo.
    if (typeof st.volume === 'number' && st.volume >= 0 && !st.muted) {
      const audio = window.KOAudio;
      const want = audio ? audio.wanted('yt') : null;
      if (audio && want && Math.abs(want.volume - st.volume) > 0.02) {
        audio.setIntent('yt', { volume: st.volume }, { persist: true });
      }
    }
    if (KO.player === 'youtube') throttledYtProbe();
    if (prevLive && !KO.ytState.live && KO.player === 'youtube') throttledYtProbe();
    if (KO.player === 'youtube' && KO.ytState.live && KO.ytState.muted) {
      // The frame is muted although the user wants sound: the browser refused
      // audible autoplay. That is POLICY (never read back as intent) and the
      // first gesture clears it.
      if (window.KOAudio && !window.KOAudio.wanted('yt').muted) window.KOAudio.setPolicy('yt', true);
      enableYtUnlock();
    }
    return;
  }
  // 0.8.6 pain 2: the yt frame relays overlay keys (f / arrows) when focus
  // sits inside it — route to the same seek/fullscreen dispatch as a page
  // keypress (the host's document capture never sees iframe-focused keys).
  if (m.t === 'key') {
    if (KO.player === 'youtube') dispatchOverlayKey(m.k);
    return;
  }
  if (m.t === 'ev' && m.e === 'error') {
    console.log('[ko] yt (hls) error', m.d || '');
    diag('yt_hls_err', { msg: String(m.d || '').slice(0, 140) });
    // The frame already did its one reload per url (player-bridge) — a
    // second fatal error means the URL is dead. Mark the layer failed so
    // the next probe falls back to kick (never leave the native Twitch
    // player with ads visible) and re-mints after the backoff.
    // A proven-dead url must not ANSWER the liveness question either: the
    // frame keeps posting 'st' after the error, so without this the sticky
    // flag re-anchored ytProbeAt on every message and the keep-up gate could
    // never fall through to the failure clock-zero below.
    KO.ytHlsFailed = true;
    KO.ytHlsFailedAt = Date.now();
    KO.ytState.live = false;
    throttledYtProbe();
  }
});

function throttledYtProbe() {
  const now = Date.now();
  if (now - lastYtProbe < 1000) return;
  lastYtProbe = now;
  fire(probe);
}

// ---- Kick frame bridge (IVS — the engine kick.com uses) ---------------------

function kickSend(o) {
  const f = KO.kickFrame;
  const token = f && f.dataset.koToken;
  if (!KO.kickWin || !token) {
    // 0.8.41 diag: a command that never leaves the page cannot teach the frame
    // its parent origin. Recorded, not changed.
    const dd = KO.kickDiag || (KO.kickDiag = newKickDiag());
    dd.blockedSend = (dd.blockedSend || 0) + 1;
    return;
  }
  try {
    KO.kickWin.postMessage({ __koKick: { ...o, _koToken: token } }, PLAYER_ORIGIN);
    const ds = KO.kickDiag || (KO.kickDiag = newKickDiag());
    ds.sent++;
    ds.sentByType[o.t] = (ds.sentByType[o.t] || 0) + 1;
    if (!ds.firstSentAt) ds.firstSentAt = { ms: Math.round(performance.now()), t: o.t, kind: o.e || null };
  } catch {
    /* frame gone */
  }
}

function kickFrame() {
  if (KO.kickFrame && KO.kickFrame.isConnected) return KO.kickFrame;
  if (!KO.wrap) mount();
  const fr = document.createElement('iframe');
  const token = crypto.randomUUID();
  fr.id = 'ko-ivs';
  fr.dataset.koToken = token;
  fr.src = chrome.runtime.getURL(`player.html?token=${encodeURIComponent(token)}`);
  fr.setAttribute('allow', 'autoplay; fullscreen');
  KO.kickFrame = fr;
  KO.kickWin = null;
  KO.kickReady = false;
  KO.kickState = null;
  fr.addEventListener('load', () => {
    KO.kickWin = fr.contentWindow;
    // Pain 2 (0.8.6): focus deferred past 'load' and layer-gated — an eager
    // focus right after appendChild is inert (pre-navigation window) and on
    // the frame-death rebuild path would steal keystrokes from the user
    // typing in Twitch chat or a page input. Focus only when the kick layer
    // is shown, the user is not mid-edit, and only for a freshly-build frame.
    if (typeof KO.frameSeq === 'number' && KO.kickFocusSeq === KO.frameSeq) return;
    KO.kickFocusSeq = KO.frameSeq;
    try {
      const ae = document.activeElement;
      const editing = ae && (ae.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(ae.tagName));
      if (KO.wrap && KO.wrap.style.display !== 'none' && KO.player === 'kick' && !editing) {
        fr.contentWindow && fr.contentWindow.focus();
      }
    } catch { /* not ready */ }
  });
  KO.wrap.appendChild(fr); // same parent as #ko-yt — detached frame never renders
  KO.frameSeq++;
  return fr;
}

// 0.8.41 diag (KO-20261026-02). The black box on a YouTube watch page with
// player=kick was measured as "no ready reached the content script, st did".
// Nothing said WHERE a message was lost, so these counters record every
// __koKick message that reaches the page, every guard that drops it, and every
// command the page sends into the frame (the frame learns the parent origin
// from the first valid command). Counters only; no behaviour change. Read with
// `eval "KO.kickDiag"` in the content-script world.
function newKickDiag() {
  return {
    startedAt: Date.now(),
    accepted: 0,
    byType: {},
    firstAt: {},
    drops: {},
    firstDrop: null,
    sent: 0,
    sentByType: {},
    firstSentAt: null,
    readyFrame: null,
  };
}
function kickDiagSeen(m) {
  const d = KO.kickDiag || (KO.kickDiag = newKickDiag());
  d.accepted++;
  const t = String(m.t || '(none)') + (m.e ? ':' + m.e : '');
  d.byType[t] = (d.byType[t] || 0) + 1;
  if (d.firstAt[t] === undefined) d.firstAt[t] = Math.round(performance.now());
  if (t === 'ready') {
    d.readyFrame = {
      ms: Math.round(performance.now()),
      token: String(m._koToken || '').slice(0, 8),
      frameToken: String((KO.kickFrame && KO.kickFrame.dataset && KO.kickFrame.dataset.koToken) || '').slice(0, 8),
      frameSeq: KO.frameSeq,
      hadPendingUrl: !!KO.pendingUrl,
      kickReadyBefore: !!KO.kickReady,
    };
  }
}
function kickDiagDrop(reason, m) {
  const d = KO.kickDiag || (KO.kickDiag = newKickDiag());
  d.drops[reason] = (d.drops[reason] || 0) + 1;
  if (!d.firstDrop) {
    d.firstDrop = {
      reason,
      type: String((m && m.t) || '(none)'),
      ms: Math.round(performance.now()),
      hasFrame: !!KO.kickFrame,
      frameSeq: KO.frameSeq,
    };
  }
}

window.addEventListener('message', (ev) => {
  const d = ev.data;
  if (!d || !d.__koKick || ev.origin !== PLAYER_ORIGIN) {
    if (d && d.__koKick) kickDiagDrop('origin', d.__koKick);
    return;
  }
  const ytf = document.getElementById('ko-yt');
  if (ytf && ev.source === ytf.contentWindow) {
    kickDiagDrop('yt-frame', d.__koKick);
    return; // the yt (hls) frame — handled by the yt listener
  }
  if (!KO.kickFrame || ev.source !== KO.kickFrame.contentWindow) {
    kickDiagDrop('source', d.__koKick);
    return;
  }
  const m = d.__koKick;
  kickDiagSeen(m);
  if (m.t === 'levels') {
    KO.kickState = KO.kickState || {};
    KO.kickState.qualities = Array.isArray(m.levels) ? m.levels : [];
    renderQualityMenu();
    return;
  }
  // 0.8.6 pain 2: IVS frame relays overlay keys (f / arrows) when focus sits
  // inside it (only when KO.player is kick — the kick layer owns the arrows).
  if (m.t === 'key') {
    if (KO.player === 'kick') dispatchOverlayKey(m.k);
    return;
  }
  if (m.t === 'ready') {
    // Only the actual player frame may declare ready — before the first
    // ready message KO.kickWin is null and the source guard below would
    // accept ANY window (page-world spoof would hijack kickSend).
    if (!KO.kickFrame || ev.source !== KO.kickFrame.contentWindow) return;
    KO.kickWin = ev.source;
    KO.kickReady = true;
    KO.lastKickSt = Date.now();
    // A fresh frame knows nothing: drop the command cache so the arbiter
    // re-asserts the user's state on the new one.
    if (window.KOAudio) {
      window.KOAudio.forget('kick');
      window.KOAudio.apply();
    }
    kickSend({ t: 'getLevels' }); // vertical menu = the frame's REAL levels
    if (KO.pendingUrl) {
      kickSend({ t: 'load', url: KO.pendingUrl });
      KO.pendingUrl = null;
      if (KO.player !== 'kick') {
        // Eager mount while youtube shows: the frame autoplays on load, so
        // park it at once (the rect loop re-asserts this if IVS wins the race).
        // The hidden layer is muted by the arbiter, not by a command here.
        kickSend({ t: 'pause' });
        if (window.KOAudio) window.KOAudio.apply();
      }
    }
  } else if (m.t === 'st') {
    // Carry a wall-clock freshness stamp ON the state object so the kick
    // LIVE pill (P3b) has a production-honest clock — 0.8.5 kept a stale
    // 'LIVE −Ns' aflame through a probe white-out / hidden-state reset.
    // Any freshly-assigned kickState (real st message OR a test fixture that
    // assigns a fresh object) is inherently fresh.
    if (m.st && typeof m.st === 'object') m.st.ts = Date.now();
    KO.kickState = m.st;
    KO.lastKickSt = Date.now();
    if (m.st && m.st.state === 'Playing') KO.kickEverPlayed = true;
    // Reconnect budget replenishes only after a stable Playing stretch —
    // a fresh url that plays 2s then errors must NOT reset the budget
    // (that was the endless reconnect loop: ensureKick reset it per try).
    if (m.st && m.st.state === 'Playing') {
      if (!KO.stableSince) KO.stableSince = Date.now();
      else if (Date.now() - KO.stableSince > 15000) KO.reconnectCount = 0;
    } else {
      KO.stableSince = null;
    }
    if (KO.kickOnDvr && m.st && m.st.state === 'Ended') kickBackToLive(); // kick: replay ended → go live
    if (KO.player === 'kick') {
      updateKickBar();
      // Levels appear only after the manifest parses; re-render while the
      // menu is open so the picker is never left showing just 'Auto'.
      const qw = KO.wrap && KO.wrap.querySelector('#ko-quality-wrap');
      if (qw && qw.classList.contains('ko-open')) renderQualityMenu();
    }
  } else if (m.t === 'ev') {
    if (m.e === 'error') {
      console.log('[ko] kick (IVS) error', m.d || '');
      diag('ivs_error', { msg: String(m.d || '').slice(0, 140), code: m.code || 0 });
      if (!KO.enabled || KO.player !== 'kick' || !KO.activeUrl) return;
      // DVR errors → go live once (kick-identical: replay failure returns to
      // the edge), never a reconnect storm. Live errors → budgeted reconnect.
      if (KO.kickOnDvr) kickBackToLive();
      else fire(reconnect);
    } else if (m.e === 'rebuffering') {
      diag('ivs_rebuffer', {});
    }
  }
});

// Attach the current playback_url to the IVS frame. Same-url loads are
// no-ops (switching players never re-attaches). The frame is created once
// and the player is re-created only when the url actually changes.
function ensureKick(url) {
  if (!KO.wrap) mount();
  if (KO.activeUrl === url && KO.kickFrame && KO.kickReady) {
    if (KO.kickState && KO.kickState.state !== 'Playing') kickSend({ t: 'play' });
    return;
  }
  KO.activeUrl = url;
  KO.kickUrlT = Date.now();
  KO.kickEverPlayed = false;
  KO.kickOnDvr = false;
  KO.kickDur = 0;
  KO.stableSince = null;
  kickFrame();
  kickFetchDvr(); // replay source (best-effort, once per url)
  KO.pendingUrl = url;
  if (KO.kickReady) {
    kickSend({ t: 'load', url });
    KO.pendingUrl = null;
  }
}

// DVR/replay source — the same path VOD.RIP's downloader uses: the channel's
// newest VOD entry (id == the live stream's id while live) → its video uuid →
// GET /api/v1/video/<uuid> → `source` (the broadcast's HLS master, served
// from stream.kick.com with Access-Control-Allow-Origin: *). The IVS player
// loads it like any other HLS master; rewinds seek within its timeline.
// Fetched once per playback_url. (The POST /api/v1/stream/<uuid>/playback
// bootstrap needs the page's playbackVideoId, which the overlay — running on
// the Twitch page — cannot see.)
async function kickFetchDvr() {
  if (!KO.activeUrl || KO.dvrFetchedFor === KO.activeUrl) return;
  KO.dvrFetchedFor = KO.activeUrl;
  try {
    const vids = await (await fetch(`https://kick.com/api/v2/channels/${encodeURIComponent(KO.kickSlug)}/videos`, { credentials: 'omit' })).json();
    const list = Array.isArray(vids) ? vids : [];
    const cur = KO.kickStreamId ? list.find((v) => v && v.id === KO.kickStreamId) : null;
    const item = cur || list[0];
    if (!item || !item.video || !item.video.uuid) {
      diag('dvr_fetch', { err: 'no vod entry', slug: KO.kickSlug, streamId: KO.kickStreamId });
      return;
    }
    const v1 = await (await fetch(`https://kick.com/api/v1/video/${item.video.uuid}`, { credentials: 'omit' })).json();
    const src = v1 && v1.source;
    if (typeof src === 'string' && src) {
      KO.kickDvrUrl = src;
      // created_at is ISO-8601 UTC ("...Z") — an ABSOLUTE timestamp, so the
      // full-broadcast elapsed (bar max) is wall-clock-safe on any TZ (the
      // naive "YYYY-MM-DD HH:MM:SS" on the v2 channel endpoint is not).
      KO.kickStreamStart = Date.parse(v1.created_at) || null;
      KO.kickDvrFetchedAt = Date.now();
      diag('dvr_fetch', { ok: true, uuid: item.video.uuid.slice(0, 8), host: (src.split('/')[2] || '').slice(0, 40) });
    } else {
      diag('dvr_fetch', { err: 'no source in v1/video', uuid: item.video.uuid.slice(0, 8) });
    }
  } catch (e) {
    diag('dvr_fetch', { err: String(e).slice(0, 120) });
  }
}

// ---- kick.com-identical seek UX ---------------------------------------------
// Kick's player: any back-seek ≤30s from the edge just goes live; farther
// back switches to the DVR (VOD) url of the same broadcast (sources.dvr),
// seeked to the target. "Go Live" switches back to the live url. We mirror
// that exactly — the live url is never back-sought.
function kickSeekTo(target) {
  const st = KO.kickState || {};
  const max = Math.max(1, KO.kickDur || Math.ceil((st.pos || 0) + (st.lat || 0)));
  const lat = isFinite(st.lat) && st.lat >= 0 ? st.lat : 0;
  const edge = max - lat; // newest frame actually available
  // kick semantics: a click within 30s of the edge means "go live"; farther
  // back seeks the DVR url, clamped to edge-30s so a mis-click into the
  // latency buffer can't request a future seek.
  const t = Math.min(target, Math.max(0, edge - 30));
  if (edge - t <= 30) {
    kickBackToLive();
    return;
  }
  kickStartDvr(t);
}

function kickStartDvr(target) {
  if (!KO.kickDvrUrl) {
    diag('dvr_rewind', { skip: 'no vod url' }); // bootstrap failed → nothing to rewind into
    return;
  }
  KO.kickOnDvr = true;
  kickSend({ t: 'load', url: KO.kickDvrUrl, seekTo: target });
  updateKickBar();
}

function kickBackToLive() {
  if (KO.kickOnDvr && KO.activeUrl) {
    KO.kickOnDvr = false;
    // A fresh load of the live url starts AT the live edge (kick.com's
    // goBackToLive does exactly this: switch to the live url, no seek).
    // Reset the url timer so the transition grace covers this reload, and
    // clear the DVR position so the full-broadcast bar never renders the
    // replay URL's playhead against the live URL's duration during the swap.
    if (KO.kickState) {
      KO.kickState.pos = 0;
      KO.kickState.lat = 0;
      KO.kickState.state = 'Buffering';
    }
    KO.kickUrlT = Date.now();
    kickSend({ t: 'load', url: KO.activeUrl });
  } else {
    kickSend({ t: 'seekToLive' });
  }
  updateKickBar();
}

// ---- playback ownership -----------------------------------------------------
// Exactly one player may run at a time. When a visible Kick or YouTube layer
// owns the overlay, pause and mute every native Twitch video; resume only a
// Twitch video that this overlay paused when the layer is hidden or removed.
// The rendering invariant: a layer may play only while it is the SELECTED
// layer of a SHOWN overlay. showKickLayer/showYtLayer/teardown assert it at
// the moment of switching, but an EAGER mount lands afterwards (its frame
// autoplays as soon as it reports ready) — so the rect loop re-asserts it
// every tick. Sends are conditional on the layer actually reporting playback,
// hence idempotent: a parked frame is never churned.
function enforceOverlayRendering(shown) {
  const kickPlays = !!(KO.kickFrame && KO.kickState && KO.kickState.state === 'Playing');
  const ytPlays = !!(KO.ytState.ready && KO.ytState.playing);
  const kickMay = shown && KO.player === 'kick';
  const ytMay = shown && KO.player === 'youtube';
  if (kickPlays && !kickMay) kickSend({ t: 'pause' }); // one rendering: hidden kick player PAUSED
  if (ytPlays && !ytMay) ytCmd('pause');
}

// ---- audio ownership (ko-audio.js) ------------------------------------------
// This extension never writes `.muted` or sends a mute command on its own. It
// registers the surfaces that can render the stream, says which ONE is being
// listened to, and declares the user's intent; ko-audio.js derives the rest
// (muted = intent || policy || not-visible). This replaced `muteWrites`,
// `KO.muted`, `onUserVolumeChange` and every `kickSend({t:'mute'})` /
// `ytCmd('mute')` that used to decide for itself — nine trackers, each holding
// a frozen snapshot of the value, which is why a swap kept restoring an old
// decision over the user's newer one.

function audioBoot() {
  const audio = window.KOAudio;
  if (!audio) return false;
  // The page's own <video> is a surface of its OWN per host: a decision made on
  // Twitch must never silence the YouTube page the extension happens to be
  // overlaying (different player, different volume scale).
  KO.audioNative = onYtHost() ? 'page' : 'twitch';
  audio.registerNative(KO.audioNative, {
    elements: () => document.querySelectorAll('video'),
    main: () => twitchVideo(),
  });
  audio.register('kick', {
    write: (s) => {
      kickSend({ t: 'mute', m: s.muted });
      kickSend({ t: 'volume', v: s.volume });
    },
  });
  audio.register('yt', {
    write: (s) => {
      ytCmd('mute', s.muted);
      ytCmd('setVolume', s.volume);
    },
  });
  // KO.kickMuted/kickVol/ytMuted/ytVol stay as the UI mirror of the intent
  // store (the bar, the popup and the badge read them); they are derived, never
  // authoritative.
  audio.onChange(mirrorAudio);
  mirrorAudio();
  return true;
}

// Which surface is being LISTENED to — one answer, from the same predicate that
// decides which layer is on screen.
function visibleSurface() {
  const page = KO.audioNative || 'twitch';
  if (KO.player === 'twitch' || !KO.wrap) return page;
  if (KO.wrap.style.display === 'none' && !KO.twDeleted) return page;
  return KO.player === 'youtube' ? 'yt' : 'kick';
}

// The 400 ms enforcement tick: PLAYBACK ownership only. Audio follows from
// declaring which surface is visible; there is no mute write here any more.
function syncMute() {
  const overlaySelected = KO.player !== 'twitch' && !!KO.wrap
    && (KO.wrap.style.display !== 'none' || KO.twDeleted);
  if (overlaySelected) {
    for (const v of document.querySelectorAll('video')) {
      if (v.paused) continue;
      v.pause();
      KO.twWasPlaying = true;
      KO.twPaused.add(v); // ownership: only an element we paused is ours to resume
    }
  }
  if (window.KOAudio) window.KOAudio.setVisible(visibleSurface());
}

function resumeTwitchIfOurs() {
  if (!KO.twWasPlaying) return;
  KO.twWasPlaying = false;
  // Resume ONLY the element this extension paused. KO.twWasPlaying is a
  // document-wide flag: a secondary (PBP / preview) video paused by the
  // overlay used to mark the whole page as ours, and the resume then started
  // the MAIN player — which the user had paused himself (owner report
  // 2026-11-07: "a paused Twitch tab is unpaused by the extension"). The
  // per-element set is the ownership record; a video the user parked is not
  // in it, so it stays parked.
  const v = twitchVideo();
  // Prune stale entries so a detached element cannot resurrect a later resume.
  for (const el of KO.twPaused) {
    if (!el || !el.isConnected || !el.paused) KO.twPaused.delete(el);
  }
  if (!v || !KO.twPaused.has(v)) return;
  KO.twPaused.delete(v);
  try {
    const p = v.play();
    if (p && p.catch) p.catch(() => { /* autoplay policy */ });
  } catch {
    /* detached */
  }
}

// Hand the page's own player back (player=twitch / overlay disabled).
//
// OWNERSHIP IS THE GUARD. This used to start any paused element, and probe()
// runs on a 20 s poll plus on every `playing` event, so on a YouTube watch page
// with player=twitch the extension resumed a video the user had paused himself
// (owner report 2026-10-26: "something unpauses my YouTube by itself"). Only a
// video THIS extension paused (KO.twWasPlaying, set by syncMute) is restarted.
// The old "a paused element should be started" case is a user intent, and the
// user intent lives in storage/popup, not in a periodic probe.
function resumeNativePagePlayer(opts) {
  const ours = opts && opts.ours !== undefined ? !!opts.ours : KO.twWasPlaying;
  if (!ours) return;
  const v = twitchVideo();
  if (!v || !v.paused) return;
  KO.twWasPlaying = false;
  try { v.play().catch(() => { /* autoplay policy */ }); } catch { /* detached */ }
}

// The overlay must sit ABOVE the Twitch player but BELOW page UI that
// overlaps the player (user profile cards, badge hovercards, menus).
// Measured live (2026-08-13): the player lives in main.twilight-main
// (z-index 1, stacking context) → persistent-player (z 1) → video; the
// viewer card renders INSIDE main (right-column z 1 → chat wrapper z 10 →
// card z 10). A body-level overlay with max z-index covers the whole main
// context — card included — which is why profile clicks vanished under
// the overlay. Fix: append the wrap AND the floating buttons INTO main and
// use z-index 5 / 6 — above the player (1), below the chat/card wrapper
// (10). ponytail: if Twitch reworks these z-indexes, re-measure the
// wrapper values; the anchor selector is layout-agnostic ('main').
function overlayAnchor() {
  // The chat-viewer-card stacking context the anchor dance below solves only
  // exists on Twitch; on a YT page body-level (z-index 5) is correct.
  if (onYtHost()) return document.body;
  return document.querySelector('main.twilight-main, main') || document.body;
}

function ensureAttached(el) {
  if (el && !el.isConnected) overlayAnchor().appendChild(el);
}

// ---- overlay lifecycle ------------------------------------------------------

// ---- kick.com-identical player chrome (mined 2026-08-14) ---------------------
// Markup + Tailwind classes copied from kick's real player chunk
// (0x2w0nqf7e3t1.js) + compiled CSS (assets.kick.com): seekbar root
// `group/seekbar absolute -top-7 left-0 h-5 w-full`, track `bg-subtle/50`
// (rgba(146,158,166,.5)), fill + thumb `bg-green-500`/`bg-primary-base`
// (#53fc18), loaded progress `bg-white/50` + indicator `bg-white/30`
// (scaleX), hover time pill `-top-10 rounded-md p-1 text-xs font-bold`,
// thumb hidden until hover (`lg:betterhover:group-hover/seekbar:block`),
// volume slider `w-[100px] h-[3px] bg-[#24272C]` + `bg-white` fill, root
// `bg-gradient-to-t from-black/80 to-black/0`, LIVE badge = OnlineIcon +
// `text-sm font-semibold`, live elapsed `text-xs font-bold tabular-nums`.
// Behavior mirrors the mined store: live → rewind = startPlayingDVR at
// min(click, edge−30s); DVR → ≤30s from edge = goBackToLive, else DVR seek;
// hover shows "LIVE" near the edge, a -countdown behind, the time in DVR.
const KO_SVG = {
  play: '<svg viewBox="0 0 20 20" fill="currentColor"><path d="M6.251 1H1.743v18h4.508l12.006-9z"/></svg>',
  pause: '<svg viewBox="0 0 20 20" fill="currentColor"><path d="M7.66 1H4.15v18h3.51zm8.19 0h-3.51v18h3.51z"/></svg>',
  sound: '<svg viewBox="0 0 20 20" fill="currentColor"><path d="M14.5 10A4.5 4.5 0 0 0 10 5.5v2.25A2.257 2.257 0 0 1 12.25 10 2.257 2.257 0 0 1 10 12.25v2.25a4.5 4.5 0 0 0 4.5-4.5"/><path d="M10 1v2.25A6.755 6.755 0 0 1 16.75 10 6.755 6.755 0 0 1 10 16.75V19c4.973 0 9-4.027 9-9s-4.027-9-9-9M1 5.5v9h2.25l4.5 4.5V1l-4.5 4.5z"/></svg>',
  muted: '<svg viewBox="0 0 20 20" fill="currentColor"><path d="M10 14.503c2.486 0 4.5-2.013 4.5-4.497v-.102l-4.489 3.53v1.069zm7.346-9.68L19 3.518l-1.384-1.753-1.777 1.394A9 9 0 0 0 10 1v2.249a6.73 6.73 0 0 1 4.016 1.338l-1.879 1.472A4.45 4.45 0 0 0 10 5.497v2.249L7.75 9.51v-8.5l-4.5 4.497H1v9.32l1.395 1.755zM7.75 19v-3.789l-2.126 1.664z"/><path d="M16.514 8.32c.146.539.236 1.101.236 1.686 0 3.721-3.026 6.745-6.75 6.745V19c4.973 0 9-4.025 9-8.994a8.7 8.7 0 0 0-.608-3.17l-1.878 1.472z"/></svg>',
  fs: '<svg viewBox="0 0 20 20" fill="currentColor"><path d="M16.188 12.25v3.938H12.25V19H19v-6.75zM7.75 16.188H3.813V12.25H1V19h6.75zM3.813 7.75V3.813H7.75V1H1v6.75zm8.437-3.937h3.938V7.75H19V1h-6.75z"/></svg>',
  settings: '<svg viewBox="0 0 20 20" fill="currentColor"><path d="m8.1 1-.4 2a7 7 0 0 0-1.6.9L4.2 2.8 2.8 4.2l1.1 1.9a7 7 0 0 0-.9 1.6l-2 .4v2l2 .4a7 7 0 0 0 .9 1.6l-1.1 1.9 1.4 1.4 1.9-1.1a7 7 0 0 0 1.6.9l.4 2h2l.4-2a7 7 0 0 0 1.6-.9l1.9 1.1 1.4-1.4-1.1-1.9a7 7 0 0 0 .9-1.6l2-.4v-2l-2-.4a7 7 0 0 0-.9-1.6l1.1-1.9-1.4-1.4-1.9 1.1a7 7 0 0 0-1.6-.9l-.4-2zM9.1 7a3 3 0 1 1 0 6 3 3 0 0 1 0-6"/></svg>',
};
function fmtDur(sec, incH) {
  // kick's formatVideoDuration: [HH if ≥1h]+[MM]+[SS], 0-padded
  sec = Math.max(0, Math.floor(sec));
  const hh = Math.floor(sec / 3600);
  const mm = Math.floor((sec % 3600) / 60);
  const ss = sec % 60;
  const p = (n) => String(n).padStart(2, '0');
  const out = p(mm) + ':' + p(ss);
  return incH || hh > 0 ? p(hh) + ':' + out : out;
}
function setKickFill(frac) {
  if (!KO.wrap) return;
  const fillEl = KO.wrap.querySelector('#ko-fill');
  const thumbEl = KO.wrap.querySelector('#ko-thumb');
  if (fillEl) fillEl.style.width = (Math.max(0, Math.min(1, frac)) * 100) + '%';
  if (thumbEl) thumbEl.style.left = (Math.max(0, Math.min(1, frac)) * 100) + '%';
}
function updateKickVolUI() {
  if (!KO.wrap) return;
  const isYt = KO.player === 'youtube';
  const muted = isYt ? (KO.ytMuted || KO.ytVol === 0) : (KO.kickMuted || KO.kickVol === 0);
  const v = muted ? 0 : (isYt ? KO.ytVol : KO.kickVol);
  const fillEl = KO.wrap.querySelector('#ko-volfill');
  const thumbEl = KO.wrap.querySelector('#ko-volthumb');
  const muteBtn = KO.wrap.querySelector('#ko-mute');
  if (fillEl) fillEl.style.width = (v * 100) + '%';
  if (thumbEl) thumbEl.style.left = (v * 100) + '%';
  if (muteBtn) {
    const want = v === 0 ? 'muted' : 'sound';
    if (muteBtn.dataset.st !== want) {
      muteBtn.dataset.st = want;
      muteBtn.innerHTML = want === 'muted' ? KO_SVG.muted : KO_SVG.sound;
    }
  }
}

function updatePlayUI() {
  if (!KO.wrap) return;
  const playing = KO.player === 'youtube'
    ? KO.ytState.playing
    : !!(KO.kickState && KO.kickState.state === 'Playing');
  const playBtn = KO.wrap.querySelector('#ko-play');
  if (!playBtn) return;
  const want = playing ? 'pause' : 'play';
  if (playBtn.dataset.st !== want) {
    playBtn.dataset.st = want;
    playBtn.innerHTML = want === 'pause' ? KO_SVG.pause : KO_SVG.play;
  }
}

function renderQualityMenu() {
  const menu = KO.wrap && KO.wrap.querySelector('#ko-quality-menu');
  if (!menu) return;
  const state = KO.player === 'youtube' ? KO.ytState : KO.kickState;
  const qualities = Array.isArray(state && state.qualities) ? state.qualities : [];
  menu.textContent = '';
  const add = (label, value, selected) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.classList.add('ko-q');
    button.role = 'menuitemradio';
    button.textContent = label;
    button.setAttribute('aria-checked', String(selected));
    button.dataset.quality = value === 'auto' ? 'auto' : String(value);
    button.addEventListener('click', () => {
      const q = button.dataset.quality;
      // setLevel is the authoritative round-trip: the frame answers with
      // {t:'levels'} so the checkmark follows the ENGINE, not the click.
      const message = { t: 'setLevel', l: q === 'auto' ? 'auto' : Number(q) };
      if (KO.player === 'youtube') ytSend(message);
      else kickSend(message);
      const wrapEl = menu.parentElement;
      if (wrapEl) wrapEl.classList.remove('ko-open');
    });
    menu.appendChild(button);
  };
  add('Auto', 'auto', !state || !state.q);
  qualities.forEach((quality, id) => {
    const label = quality.name || (quality.h ? `${quality.h}p` : `${quality.w || ''}w`);
    add(label, Number.isInteger(quality.id) ? quality.id : id, !!state && state.q && state.q.name === label);
  });
}

// The bar re-arms on pointer activity OVER the wrap. The wrap itself is
// pointer-events:none (page UI under it must stay clickable), so once the
// bar fades (it gets pointer-events:none too) NO event can ever reach a
// listener bound to the wrap — the 0.8.2/0.8.3 hot bar never came back after
// its 2.6s cooldown (owner symptom 4). The arm therefore lives at document
// level with a rect hit-test; the wrap's own listeners stay as the cheap
// path while the bar is still visible (events bubble from it).
function setupHotBar(wrap) {
  teardownHotBar();
  KO.hotWrap = wrap;
  const armHot = () => {
    if (!KO.hotWrap) return;
    KO.hotWrap.classList.add('ko-hot');
    clearTimeout(KO.hotTimer);
    KO.hotTimer = setTimeout(() => {
      if (KO.hotWrap) KO.hotWrap.classList.remove('ko-hot');
    }, 2600);
  };
  KO._hotArm = armHot;
  KO._hotArmDoc = (e) => {
    const w = KO.hotWrap;
    if (!w || w.style.display === 'none') return;
    const r = w.getBoundingClientRect();
    if (!r.width || !r.height) return;
    if (e.clientX >= r.left && e.clientX <= r.left + r.width &&
        e.clientY >= r.top && e.clientY <= r.top + r.height) armHot();
  };
  wrap.addEventListener('pointermove', armHot);
  wrap.addEventListener('pointerdown', armHot);
  wrap.addEventListener('mouseenter', armHot);
  document.addEventListener('pointermove', KO._hotArmDoc, true);
  document.addEventListener('pointerdown', KO._hotArmDoc, true);
  armHot();
}

function teardownHotBar() {
  clearTimeout(KO.hotTimer);
  KO.hotTimer = null;
  if (KO.hotWrap && KO._hotArm) {
    KO.hotWrap.removeEventListener('pointermove', KO._hotArm);
    KO.hotWrap.removeEventListener('pointerdown', KO._hotArm);
    KO.hotWrap.removeEventListener('mouseenter', KO._hotArm);
  }
  if (KO._hotArmDoc) {
    document.removeEventListener('pointermove', KO._hotArmDoc, true);
    document.removeEventListener('pointerdown', KO._hotArmDoc, true);
    KO._hotArmDoc = null;
  }
  KO.hotWrap = null;
  KO._hotArm = null;
}

function mount() {
  if (KO.wrap) return;
  const wrap = document.createElement('div');
  wrap.id = 'ko-wrap';
  wrap.style.display = 'none';
  wrap.classList.add('ko-kick');
  const bar = document.createElement('div');
  bar.id = 'ko-bar';
  bar.innerHTML =
    '<div id="ko-g1" class="ko-g">' +
    // Play/pause is the FIRST control on the KICK bar, then volume (owner order
    // 2026-11-09: "bota o botao de pause a esquerda de tudo do player da kick.
    // agora ta o botao de volume"). The volume-on-the-left order he asked for
    // earlier belongs to the player that swaps in on an ad (Twitch's own bar),
    // not to this one; moving it here was a misplacement.
    '<button id="ko-play" class="ko-icn" title="Play/Pause"></button>' +
    '<div id="ko-volwrap" class="ko-volwrap">' +
    '<button id="ko-mute" class="ko-icn" title="Mute"></button>' +
    '<div id="ko-vols"><div id="ko-voltrack"><div id="ko-volfill"></div><div id="ko-volthumb"></div></div></div>' +
    '</div>' +
    '<span id="ko-cur" class="ko-t"></span>' +
    '<span class="ko-t ko-sep">/</span>' +
    '<span id="ko-total" class="ko-t"></span>' +
    '</div>' +
    '<div id="ko-g2" class="ko-g"><div id="ko-quality-wrap"><button id="ko-settings" class="ko-icn" title="Quality" aria-label="Quality"></button><div id="ko-quality-menu" role="menu"></div></div><button id="ko-fs" class="ko-icn" title="Fullscreen" aria-label="Fullscreen"></button></div>' +
    '<div id="ko-seekbar">' +
    '<span id="ko-hov" class="ko-hov"></span>' +
    '<div id="ko-loaded" class="ko-prog"></div>' +
    '<div id="ko-loadind" class="ko-prog"></div>' +
    '<div id="ko-track"><div id="ko-fill"></div></div>' +
    '<div id="ko-thumb"></div>' +
    '</div>' +
    '<button id="ko-golive" class="ko-golive" title="Back to live" aria-label="Back to live">LIVE</button>';
  wrap.appendChild(bar);
  const rc = document.createElement('div');
  rc.id = 'ko-reconnecting';
  rc.textContent = 'RECONNECTING\u2026';
  rc.style.display = 'none';
  wrap.appendChild(rc);
  overlayAnchor().appendChild(wrap);
  KO.wrap = wrap;
  // Keyboard focusability (0.8.6 pain 2): the wrap must be reachable by Tab
  // so a keyboard-only user can focus the overlay and drive the seek arrows.
  // Key handling lives in ONE place — the document capture (onOverlayKeydown,
  // fires for any page/renderer focus) + the iframe-bridge relay; a bubble
  // listener here was dead weight because the document capture's
  // stopImmediatePropagation always wins (0.8.6 P3a).
  wrap.tabIndex = 0;
  KO.hideTicks = 0;

  const play = bar.querySelector('#ko-play');
  play.innerHTML = KO_SVG.play;
  play.addEventListener('click', () => {
    const playing = KO.player === 'youtube'
      ? KO.ytState.playing
      : !!(KO.kickState && KO.kickState.state === 'Playing');
    if (KO.player === 'youtube') ytCmd(playing ? 'pause' : 'play');
    else kickSend(playing ? { t: 'pause' } : { t: 'play' });
  });
  const muteBtn = bar.querySelector('#ko-mute');
  muteBtn.innerHTML = KO_SVG.sound;
  const fsBtn = bar.querySelector('#ko-fs');
  fsBtn.innerHTML = KO_SVG.fs;
  const qualityBtn = bar.querySelector('#ko-settings');
  const qualityWrap = bar.querySelector('#ko-quality-wrap');
  qualityBtn.innerHTML = KO_SVG.settings;
  qualityBtn.setAttribute('aria-haspopup', 'menu');
  qualityBtn.setAttribute('aria-expanded', 'false');
  qualityBtn.addEventListener('click', () => {
    renderQualityMenu();
    qualityWrap.classList.toggle('ko-open');
    qualityBtn.setAttribute('aria-expanded', String(qualityWrap.classList.contains('ko-open')));
  });
  // The bar is a user gesture: declare intent, let ko-audio.js write it to the
  // layer the user hears (and persist it once).
  muteBtn.addEventListener('click', () => {
    const audio = window.KOAudio;
    const surface = KO.player === 'youtube' ? 'yt' : 'kick';
    const cur = audio ? audio.intent(surface) : { muted: KO.player === 'youtube' ? KO.ytMuted : KO.kickMuted, volume: KO.player === 'youtube' ? KO.ytVol : KO.kickVol };
    const muted = !cur.muted;
    if (audio) audio.setIntent(surface, { muted, volume: !muted && cur.volume === 0 ? 1 : cur.volume }, { persist: true });
    updateKickVolUI();
  });
  const volwrap = bar.querySelector('#ko-volwrap');
  const volTrack = bar.querySelector('#ko-voltrack');
  const volFrac = (e) => {
    const r = volTrack.getBoundingClientRect();
    return r.width ? Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) : 0;
  };
  let volDrag = false;
  const setVolFrom = (e) => {
    const v = volFrac(e);
    const audio = window.KOAudio;
    const surface = KO.player === 'youtube' ? 'yt' : 'kick';
    if (audio) audio.setIntent(surface, { volume: v, muted: v === 0 });
    updateKickVolUI();
  };
  volwrap.addEventListener('pointerdown', (e) => {
    if (e.target === muteBtn || e.target.closest('#ko-mute')) return;
    e.preventDefault();
    volDrag = true;
    try {
      volwrap.setPointerCapture(e.pointerId);
    } catch {
      /* capture unsupported */
    }
    setVolFrom(e);
  });
  volwrap.addEventListener('pointermove', (e) => {
    if (!volDrag) return;
    if (e.buttons === 0) {
      // capture lost: release happened outside — still persist
      volDrag = false;
      saveState();
      return;
    }
    setVolFrom(e);
  });
  volwrap.addEventListener('pointerup', () => {
    volDrag = false;
    saveState();
  });
  volwrap.addEventListener('pointercancel', () => {
    volDrag = false;
  });
  const sb = bar.querySelector('#ko-seekbar');
  const hov = bar.querySelector('#ko-hov');
  let dragging = false;
  const fracFromEvent = (e) => {
    const r = sb.getBoundingClientRect();
    return r.width ? Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) : 0;
  };
  const showHover = (frac) => {
    const r = sb.getBoundingClientRect();
    const pos = frac * KO.kickDur;
    const dur = KO.kickDur || 1;
    hov.textContent = KO.kickOnDvr
      ? fmtDur(pos, dur >= 3600)
      : pos >= dur - 30
        ? 'LIVE'
        : '-' + fmtDur(dur - pos, dur >= 3600);
    hov.style.left = Math.max(14, Math.min(r.width - 14, frac * r.width)) + 'px';
    hov.style.display = 'block';
  };
  sb.addEventListener('pointermove', (e) => {
    if (dragging) {
      if (e.buttons === 0) {
        // capture lost: release happened outside the bar — end the drag
        endDrag(e);
        return;
      }
      setKickFill(fracFromEvent(e));
      KO.seeking = true;
      return;
    }
    showHover(fracFromEvent(e));
  });
  sb.addEventListener('pointerleave', () => {
    if (!dragging) hov.style.display = 'none';
  });
  sb.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    dragging = true;
    KO.seeking = true;
    sb.classList.add('ko-drag');
    try {
      sb.setPointerCapture(e.pointerId);
    } catch {
      /* capture unsupported */
    }
    setKickFill(fracFromEvent(e));
    showHover(fracFromEvent(e));
  });
  const endDrag = (e) => {
    if (!dragging) return;
    dragging = false;
    KO.seeking = false;
    sb.classList.remove('ko-drag');
    hov.style.display = 'none';
    const target = fracFromEvent(e) * KO.kickDur;
    if (KO.player === 'youtube') {
      // yt live window: the seekbar spans [edge - window, edge]; a drag maps
      // to an absolute media time, clamped by the frame's own seek logic.
      const edge = (KO.ytState.ct || 0) + (KO.ytState.lat || 0);
      const winStart = edge - KO.kickDur;
      ytCmd('seek', winStart + target);
    } else {
      kickSeekTo(target);
    }
  };
  sb.addEventListener('pointerup', endDrag);
  sb.addEventListener('pointercancel', () => {
    dragging = false;
    KO.seeking = false;
    sb.classList.remove('ko-drag');
    hov.style.display = 'none';
  });
  bar.querySelector('#ko-fs').addEventListener('click', toggleOverlayFullscreen);
  const golive = bar.querySelector('#ko-golive');
  golive.addEventListener('click', () => {
    if (KO.player === 'youtube') ytCmd('seekToLive');
    else kickBackToLive();
  });
  startRectLoop();
  setupHotBar(wrap);
}

function teardown() {
  teardownHotBar();
  stopRectLoop();
  if (KO.kickFrame) {
    try {
      KO.kickFrame.remove();
    } catch {
      /* already gone */
    }
    KO.kickFrame = null;
  }
  if (KO.wrap) {
    KO.wrap.remove();
    KO.wrap = null;
  }
  // the frame dies with the removed iframe; no ytCmd('destroy') exists
  KO.ytState = freshYtState();
  KO.ytUnlock = false;
  if (KO._ytUnlockDoc) {
    document.removeEventListener('pointerdown', KO._ytUnlockDoc, true);
    KO._ytUnlockDoc = null;
  }
  KO.ytWin = null;
  KO.lastYtSt = 0;
  KO.ytHlsUrl = null;
  KO.ytHlsAt = 0;
  KO.ytHlsFailed = false;
  KO.ytHlsFailedAt = 0;
  KO.ytLoadedUrl = null;
  KO.pendingYtUrl = null;
  KO.ytEmbedAt = 0;
  KO.ytProbeAt = 0;
  KO.ytNoEvidence = 0;
  KO.kickProbeAt = 0;
  KO.kickReady = false;
  KO.kickWin = null; // the destroyed iframe's contentWindow must not outlive it
  KO.kickState = null;
  KO.pendingUrl = null;
  KO.activeUrl = null;
  KO.kickEverPlayed = false;
  KO.kickOnDvr = false;
  KO.kickDur = 0;
  KO.reconnectCount = 0;
  KO.hideTicks = 0;
  KO.stallTicks = 0;
  KO.lastTickT = 0;
  KO.lastKickSt = 0;
  KO.twLive = false;
  KO.twWasPlaying = false;
  if (window.KOAudio) window.KOAudio.setVisible(KO.audioNative || 'twitch');
}

function showWrap() {
  if (!KO.wrap) return;
  KO.wrap.style.display = 'block';
  KO.hideTicks = 0;
  syncMute();
}

function hideWrap() {
  if (!KO.wrap) return;
  KO.wrap.style.display = 'none';
  if (KO.kickFrame && KO.kickState && KO.kickState.state === 'Playing') {
    kickSend({ t: 'pause' }); // one rendering: hidden kick player PAUSED
  }
  if (KO.ytState.ready && KO.ytState.playing) ytCmd('pause');
  syncMute(); // declares the page surface; the arbiter mutes both layers
}

// probe()'s wrap-hide sites: with the Twitch player deleted, hiding the wrap
// shows a blank page (there is no native player left) — keep the loading-state
// wrap up; the badge (chrome.action) + the #ko-golive LIVE pill carry the
// phase instead.
function hideWrapForProbe() {
  if (KO.twDeleted && KO.player !== 'twitch') return;
  if (KO.wrap) hideWrap();
}

// Source-liveness clocks for the rect-loop keep-up gate (0.8.4). 0.8.3
// asked TRANSIENT playback state and only about kick: an IVS re-buffer or
// DVR transition past the 25s grace hid a LIVE kick layer every 400ms
// (symptom 3), and a dead yt layer under twDeleted stayed pinned as a black box
// forever (symptom 1/2). The probes are authoritative (20s poll + event-driven): kickProbeAt/ytProbeAt mark the last time the
// ACTIVE player's source was confirmed — set on every confirming show
// branch, zeroed on a conclusive offline/failure. Transient player states
// never hide anything; the window (3 polls) only covers missed ticks.
function kickLayerLive() {
  // The transient arms are DVR/reconnect transitions — they are only
  // display-worthy while the poll loop still confirms the source (the
  // confirming branch stamps kickProbeAt every 20s). Without the clock test a
  // conclusive offline (`kickProbeAt = 0` + hideWrap) was overruled by a
  // leftover kickOnDvr flag, and the 400ms loop re-showed the black box the
  // poll had just declared dead.
  if ((KO.kickOnDvr || KO.reconnectCount > 0) && KO.kickProbeAt && Date.now() - KO.kickProbeAt < 3 * POLL_MS)
    return true;
  if (!KO.activeUrl) return false;
  const st = KO.kickState;
  if (st && st.state === 'Playing') return true;
  if (KO.kickProbeAt && Date.now() - KO.kickProbeAt < 3 * POLL_MS) return true;
  return !!(KO.kickUrlT && Date.now() - KO.kickUrlT < 25000);
}

// The yt leg's ONE liveness answer: the frame's transient 'st' state counts
// only while the bridge is still talking. 3 polls (60s) tolerates the
// hidden-tab throttling documented at the frame-death watchdog below; without
// the freshness AND, a drained/ended element kept reporting 'Paused' from the
// bridge's 1s timer and pinned a blank black wrap forever under twDeleted
// (owner symptom 1) — the sticky flag outlived any source evidence.
function ytBridgeLive() {
  return !!(KO.ytState.live && KO.lastYtSt && Date.now() - KO.lastYtSt < 3 * POLL_MS);
}

function ytLayerLive() {
  if (ytBridgeLive()) return true;
  return !!(KO.ytProbeAt && Date.now() - KO.ytProbeAt < 3 * POLL_MS);
}

// The rect-loop keep-up gate: a pinned overlay is only display-worthy when
// the ACTIVE player's source is live/loading. 0.8.3 asked only about kick,
// so under twDeleted a dead youtube layer stayed pinned as a black box.
function activeLayerLive() {
  if (KO.player === 'youtube') return ytLayerLive();
  if (KO.player === 'kick') return kickLayerLive();
  return true; // twitch mode never reaches this branch (overlay not shown)
}

function showKickLayer() {
  if (!KO.wrap) mount();
  const wasHidden = KO.wrap.style.display === 'none';
  KO.wrap.classList.remove('ko-yt');
  KO.wrap.classList.add('ko-kick');
  showWrap();
  if (KO.ytState.ready && KO.ytState.playing) ytCmd('pause');
  if (KO.kickFrame) {
    kickSend({ t: 'play' });
    // Freshest edge ONLY when re-showing the layer after a hide — probe()
    // re-shows every poll and a per-poll seek would stall live playback.
    if (wasHidden) { KO.kickOnDvr = false; kickSend({ t: 'seekToLive' }); }
  }
  syncMute();
}

function showYtLayer() {
  if (!KO.wrap) mount();
  KO.wrap.classList.remove('ko-kick');
  KO.wrap.classList.add('ko-yt');
  showWrap();
  if (KO.kickFrame && KO.kickState && KO.kickState.state === 'Playing') {
    kickSend({ t: 'pause' }); // one rendering: hidden kick player PAUSED
  }
  ytCmd('play');
  setTimeout(() => {
    // Muted autoplay fallback: unmute on the first user gesture.
    if (KO.player === 'youtube' && KO.ytState.muted) enableYtUnlock();
  }, 500);
  syncMute();
}

// kick fatal — reconnect IN PLACE: the wrap keeps covering Twitch (muted +
// paused) the whole time, so the user never sees the underlying player or
// an ad. Each attempt fetches a FRESH playback_url (IVS tokens rotate).
async function reconnect() {
  if (KO.reconnectCount >= MAX_RECONNECT) {
    teardown();
    setBadge('KICK', '#6b7280');
    return;
  }
  KO.reconnectCount++;
  setBadge('KICK', '#d97706');
  if (KO.wrap) {
    const rc = KO.wrap.querySelector('#ko-reconnecting');
    if (rc) rc.style.display = 'flex';
  }
  console.log(`[ko] kick reconnect attempt ${KO.reconnectCount}/${MAX_RECONNECT}`);
  diag('reconnect', { n: KO.reconnectCount, max: MAX_RECONNECT });
  const k = await kickPlaybackUrl(KO.kickSlug);
  if (!k.live || !k.url) {
    teardown();
    setBadge('KICK', '#6b7280');
    return;
  }
  await new Promise((r) => setTimeout(r, 2000)); // back off, then re-attach
  if (!KO.enabled || KO.player !== 'kick') return;
  ensureKick(k.url);
  if (KO.wrap) {
    const rc = KO.wrap.querySelector('#ko-reconnecting');
    if (rc) rc.style.display = 'none';
  }
}

// Unified bar: full-broadcast seek slider (kick-style DVR: rewinds switch
// to the replay url, ≤30s from the edge goes live) + the #ko-golive "back to
// live" pill, shown when the playhead sits behind the edge or on the DVR url
// on EITHER leg (click: seekToLive / kickBackToLive). For kick the bar is
// the whole broadcast; for the yt HLS layer it is the ~20s live window
// (liveBackBufferLength) tracking the current buffered range.
// Position/latency/duration come from the frame's ~1s messages.
function updateKickBar() {
  if (!KO.wrap) return;
  const isYt = KO.player === 'youtube';
  const st = isYt ? null : KO.kickState;
  const liveVisible = isYt
    ? !!KO.ytState.live
    : !!(st && (st.state === 'Playing' || st.state === 'Buffering' || KO.kickOnDvr));
  KO.wrap.classList.toggle('ko-offline', !liveVisible);
  renderQualityMenu();
  const goliveEl = KO.wrap.querySelector('#ko-golive');
  // Reveal the return-to-live pill only when the playhead actually sits
  // behind the edge (more than one arrow step) or on the DVR/replay url;
  // label it with the latency it will remove so the arrows have a readout.
  const setGoLive = (show, label) => {
    if (!goliveEl) return;
    goliveEl.classList.toggle('ko-show', !!show);
    if (show && label) goliveEl.textContent = label;
  };

  if (isYt) {
    // yt live window (hls.js liveBackBufferLength): pos rides the buffer,
    // lat is the gap to the live edge. The bar spans [edge - window, edge].
    let max = KO.ytState.dur || 0;
    if (!(max > 0) || !isFinite(max)) max = Math.max(1, KO.ytState.ct || 1);
    const lat = isFinite(KO.ytState.lat) && KO.ytState.lat >= 0 ? KO.ytState.lat : 0;
    KO.kickDur = max;
    const head = Math.max(0, max - lat);
    if (!KO.seeking) setKickFill(max > 0 ? head / max : 0);
    const loaded = KO.wrap.querySelector('#ko-loaded');
    const loadind = KO.wrap.querySelector('#ko-loadind');
    if (loaded) loaded.style.transform = 'scaleX(1)';
    if (loadind) loadind.style.transform = 'scaleX(1)';
    const cur = KO.wrap.querySelector('#ko-cur');
    const total = KO.wrap.querySelector('#ko-total');
    if (cur) cur.textContent = fmtDur(head, max >= 3600);
    if (total) total.textContent = fmtDur(max, max >= 3600);
    // Show the pill when the yt HLS window sits behind the live edge (lat > 1
    // arrow step); clicking sends seekToLive (player-bridge clamps to the edge).
    setGoLive(lat >= ARROW_SEEK_SEC, lat >= ARROW_SEEK_SEC ? 'LIVE −' + Math.max(1, Math.round(lat)) + 's' : '');
    updatePlayUI();
    updateKickVolUI();
    return;
  }

  if (!st) {
    // A hidden-state kickState reset must not leave a stale 'LIVE / LIVE −Ns'
    // pill shining from a dead state; clear it (0.8.6 P3b).
    setGoLive(false, '');
    return;
  }
  const pos = st.pos || 0;
  const lat = st.lat;
  const liveEdge = isFinite(lat) && lat >= 0 ? pos + lat : null;
  const dur = st.dur > 0 ? st.dur : null;
  // Full-broadcast range when the stream start is known (kick.com's bar is
  // the whole broadcast, playhead riding the edge); window fallback before
  // the first DVR fetch. The max GROWS as the stream runs (wall-clock).
  // Cap at 48h and require finite values — poisoned/NaN player readings
  // (a bad seek, getLiveLatency() quirks) must never reach the bar.
  let max = dur || 0;
  if (Number.isFinite(KO.kickStreamStart) && KO.kickDvrFetchedAt) {
    const elapsed = (Date.now() - KO.kickStreamStart) / 1000;
    if (elapsed > max) max = elapsed;
  }
  if (!(max > 0)) max = Math.ceil(liveEdge || pos || 1);
  if (!isFinite(max) || max > 172800) max = 172800; // 48h ceiling
  KO.kickDur = max;
  const head = KO.kickOnDvr ? pos : Math.max(0, max - (isFinite(lat) && lat >= 0 ? lat : 0));
  if (!KO.seeking) setKickFill(max > 0 ? head / max : 0);
  // Loaded progress (kick: bg-white/50 full + bg-white/30 indicator, scaleX).
  // IVS reports no buffered range; live is always "loaded" to the edge, DVR
  // gets a short lookahead.
  const loadedSec = KO.kickOnDvr ? Math.min(max, pos + 5) : max;
  const lf = max > 0 ? loadedSec / max : 1;
  const loaded = KO.wrap.querySelector('#ko-loaded');
  const loadind = KO.wrap.querySelector('#ko-loadind');
  if (loaded) loaded.style.transform = 'scaleX(' + lf + ')';
  if (loadind) loadind.style.transform = 'scaleX(' + lf + ')';
  const cur = KO.wrap.querySelector('#ko-cur');
  const total = KO.wrap.querySelector('#ko-total');
  if (cur) cur.textContent = fmtDur(head, max >= 3600);
  if (total) total.textContent = fmtDur(max, max >= 3600);
  // Kick pillar: reveal when behind live (lat > 1 arrow step) or on the DVR
  // replay url; clicking kickBackToLive reaches the edge (seekToLive on the
  // live url, a live reload only when actually on DVR).
  const behind = isFinite(lat) && lat >= ARROW_SEEK_SEC;
  // 0.8.6 P3b: gate on kick-state freshness — a probe white-out (no kick st
  // message for 3*POLL_MS) must not keep a stale LIVE / LIVE −Ns pill aflame.
  const freshKick = !!(st && st.ts) && Date.now() - st.ts < 3 * POLL_MS;
  setGoLive(freshKick && (behind || !!KO.kickOnDvr), behind ? 'LIVE −' + Math.max(1, Math.round(lat)) + 's' : KO.kickOnDvr ? 'LIVE' : '');
  updatePlayUI();
  updateKickVolUI();
}

function setPlayer(p) {
  if (p === KO.player) return;
  KO.player = p;
  // Manual switch = retry intent (see the storage.onChanged note): a flip to
  // youtube must attempt a FRESH mint, not replay a stale failure.
  if (p === 'youtube') { KO.ytHlsFailed = false; KO.ytHlsFailedAt = 0; }
  saveState(true).then(() => apply()); // apply() only toggles layers/pause/mute
}

// ---- decision loop ----------------------------------------------------------

async function probe() {
  const slug = currentSlug();
  if (!slug) {
    setBadge('');
    teardown();
    return;
  }
  // Route gate: only a route that actually hosts the mirrored player may run
  // the overlay. Both hosts keep a ghost player element after an SPA
  // navigation, so this is the ONLY reliable signal — see
  // overlayTargetRoute(). Resuming "if ours" first hands back a channel player
  // this overlay paused before the user left the player route.
  if (!overlayTargetRoute()) {
    resumeTwitchIfOurs();
    setBadge('');
    teardown();
    return;
  }
  if (onYtHost()) {
    // ---- YouTube page (inverse mapping) ---------------------------------
    KO.host = 'yt';
    // Re-resolve when the page identity changes OR when the mapping table
    // is edited (storage.onChanged replaces KO.mappings with a fresh
    // object, so an identity compare is enough — no reload needed).
    if (slug === KO.ytPageId && KO.mappings === KO.ytBoundMappings) {
      // Same YT page and the same table it was bound from — nothing to do.
    } else {
      KO.ytPageId = slug;
      KO.ytBoundMappings = KO.mappings;
      const t = resolveYtPageKick();
      if (!t) {
        // No stored mapping matches this page — never guess another
        // streamer's stream onto it.
        KO.slug = null;
        KO.kickSlug = null;
        KO.ytRaw = '';
        KO.ytId = null;
        KO.ytPageTarget = null;
        setBadge('');
        teardown();
        return;
      }
      KO.ytPageTarget = t;
      // The table row that owns this YT channel IS the stream identity here
      // (its key is the streamer's twitch slug): volume/mute prefs and the
      // popup's channel entry all key off it.
      KO.slug = t.slug;
      const m = KO.mappings[t.slug];
      KO.kickSlug = (typeof m === 'string' ? m : (m && m.kick)) || t.m.kick || t.slug;
      // The yt layer of a YT page is the PAGE'S OWN live stream: the stored
      // row's yt value when present, else the page identity itself (UC id or
      // @handle — both accepted by the background resolver).
      KO.ytRaw = (typeof m === 'object' && m && m.yt) || t.m.yt || slug.replace(/^host:yt:/, '');
      KO.ytId = (typeof m === 'object' && m && m.ytId) || t.m.ytId || (/^UC[0-9A-Za-z_-]{22}$/.test(KO.ytRaw) ? KO.ytRaw : null);
      teardown();
    }
    if (!KO.enabled) {
      setBadge('OFF', '#6b7280');
      // teardown() clears KO.twWasPlaying, so carry the ownership across it:
      // turning the overlay off must still hand back a player we paused.
      const ours = KO.twWasPlaying;
      teardown();
      resumeNativePagePlayer({ ours });
      return;
    }
    if (KO.player === 'twitch') {
      // No native player of ours to hand back on a YT page — 'twitch' means
      // "the page's own player": drop the overlay, leave YouTube alone.
      hideWrapForProbe();
      resumeTwitchIfOurs();
      resumeNativePagePlayer();
      setBadge('', undefined);
      return;
    }
    if (KO.player === 'kick') {
      await probeKickLayer();
      // Eager dual-mount (instant switch): while kick plays, mint the yt
      // layer in the background so a flip never waits on the network.
      if (KO.activeUrl && KO.kickState && KO.kickState.state === 'Playing') fire(ensureYtEager);
      return;
    }
    await probeYtLayer();
    // Symmetric eager mount: while YT plays, attach kick (paused+muted).
    if (!KO.activeUrl) fire(ensureKickEager);
    return;
  }
  // ---- Twitch page (forward mapping) -------------------------------------
  KO.host = 'twitch';
  KO.ytPageId = null;
  if (slug !== KO.slug) {
    KO.slug = slug;
    const m = KO.mappings[slug];
    KO.kickSlug = typeof m === 'string' ? m : (m && m.kick) || slug; // same-handle fallback
    KO.ytRaw = m && typeof m === 'object' ? m.yt || '' : '';
    KO.ytId = m && typeof m === 'object' ? m.ytId || null : null;
    teardown();
  }
  if (!KO.enabled) {
    setBadge('OFF', '#6b7280');
    const ours = KO.twWasPlaying;
    teardown();
    resumeNativePagePlayer({ ours });
    return;
  }
  // NOTE (2026-08-13): no Twitch-live gate here anymore. It used to
  // teardown() the whole overlay whenever the native player paused or
  // swapped elements during ad transitions, which made the manual KICK
  // switch appear broken (clicks did nothing until Twitch happened to be
  // playing). Manual switches always take effect; kick liveness is gated
  // by kickPlaybackUrl(), youtube by the embed's own live state.
  updateTwLiveSticky(twitchVideo());

  if (KO.player === 'twitch') {
    // Native player; overlay players paused (rect loop keeps them so).
    hideWrapForProbe();
    resumeNativePagePlayer();
    const kl = await kickPlaybackUrl(KO.kickSlug);
    const yl = KO.ytState.live;
    setBadge(kl.live ? 'KICK' : yl ? 'YT' : 'TW', kl.live ? '#059669' : yl ? '#ff0000' : '#6b7280');
    return;
  }

  if (KO.player === 'kick') {
    await probeKickLayer();
    return;
  }
  await probeYtLayer();
  // Eager dual-mount on twitch pages too: the popup flip becomes a class
  // change instead of a mint round-trip.
  if (!KO.activeUrl) fire(ensureKickEager);
}

// Kick layer decision path (identical logic on both hosts — on a YT page
// it covers the YT player instead of the twitch one).
async function probeKickLayer() {
  // Dead-url watchdog: the frame loaded a url but never reached Playing
  // within 15s. Kick's v2 API hands out a stale top-level playback_url for
  // offline channels; without this the layer would sit black over Twitch
  // (the user's nyro report). Playing-then-frozen is the stall watchdog's
  // job (reconnect with a FRESH url) — this one covers never-played.
  if (
    KO.activeUrl &&
    !KO.kickEverPlayed &&
    KO.kickState &&
    KO.kickState.state !== 'Playing' &&
    KO.kickUrlT &&
    Date.now() - KO.kickUrlT > 15000
  ) {
    console.log('[ko] kick url never played — teardown', KO.kickSlug, KO.kickState.state);
    diag('kick_stall', { slug: KO.kickSlug, state: KO.kickState.state, ct: KO.kickState.ct });
    KO.kickProbeAt = 0;
    teardown();
    if (KO.wrap) hideWrap();
    setBadge('KICK', '#6b7280');
    return;
  }
  // Already playing on a live url? Keep it — IVS playback_urls rotate on
  // every API call and a re-attach would reset the stream to the live edge.
  // The stall watchdog reconnects with a FRESH url when the current one
  // goes stale (8s frozen). This branch is network-free → the KICK button
  // switch is instant.
  if (KO.activeUrl && KO.kickState && KO.kickState.state === 'Playing') {
    KO.kickProbeAt = Date.now(); // keep-up clock re-anchored by playback
    showKickLayer();
    setBadge('KICK', '#059669');
    return;
  }
  // Transition grace: a url younger than 25s is still loading (fresh live
  // loads after a DVR replay take ~10s to first frames; the DVR→live
  // switch must NOT be interrupted by a mid-load url rotation — that was
  // the "reconnecting" loop: every 20s poll fetched a NEW playback_url
  // and restarted the load). Failure recovery is the watchdogs' job:
  // never-played (>15s) tears down, stuck-not-playing (>25s, below)
  // reconnects on budget, frozen-while-playing (>8s) reconnects on budget.
  if (KO.activeUrl && KO.kickUrlT && Date.now() - KO.kickUrlT < 25000) {
    showKickLayer();
    setBadge('KICK', '#d97706'); // url still loading — connecting phase
    return;
  }
  // Stuck not-playing watchdog: the url loaded but the player never left
  // Idle/Ready/Buffering (e.g. a live reload after the replay that IVS
  // won't start). Budgeted like any reconnect — a stable Playing resets
  // the budget, so real transient failures self-heal without looping.
  if (KO.activeUrl && KO.kickState && KO.kickState.state !== 'Playing' && KO.reconnectCount < MAX_RECONNECT) {
    console.log('[ko] kick not-playing for 25s — reconnecting', KO.kickState.state);
    diag('kick_stuck', { state: KO.kickState.state, ct: KO.kickState.ct });
    reconnect();
    return;
  }
  const k = await kickPlaybackUrl(KO.kickSlug);
  diag('kick_probe', { slug: KO.kickSlug, live: k.live, url: k.url ? 'yes' : 'no' });
  if (k.live && k.url) {
    KO.kickStreamId = k.streamId || null;
    // Live CONFIRMED: anchor the keep-up clock. A first frame slower than
    // the 25s url-grace (url rotation, DVR→live) must NOT make the 400ms
    // loop hide a genuinely-live layer — the next 20s poll re-anchors here.
    KO.kickProbeAt = Date.now();
    ensureKick(k.url);
    showKickLayer();
    setBadge('KICK', '#d97706'); // fresh url attached — frame still loading
    return;
  }
  // P8 (0.8.6): log only the slug + a short live/url status — the full
  // kickPlaybackUrl payload (playback_url) never hits the console.
  console.log('[ko] kick offline or unreachable', KO.kickSlug, 'live:', k.live, 'url:', k.url ? 'yes' : 'no');
  diag('kick_offline', { slug: KO.kickSlug, live: k.live, url: k.url ? 'yes' : 'no' });
  // Honest offline badge: after a yt→kick fallback the layer the user
  // actually chose is the failed one — say so instead of a KICK that
  // implies their own kick choice.
  setBadge(KO.ytHlsFailed ? 'YT' : 'KICK', '#6b7280');
  // A conclusive offline is not a loading state — nothing will play behind
  // the wrap — so hideWrapForProbe()'s twDeleted keep-up would pin an empty
  // black box over the deleted player forever. Hide directly; a later live
  // probe re-shows through showKickLayer(). The keep-up clock stops here so
  // the rect loop does not pin what the poll just declared dead.
  KO.kickProbeAt = 0;
  if (KO.wrap) hideWrap();
}

// Last-resort handover when YouTube is selected but no usable YouTube source
// exists. Probe the Kick channel first: KO.kickSlug is either the mapped Kick
// channel or the Twitch name (same-handle). Never switch to an offline Kick
// channel - that was the old black-box path. The preference stays 'youtube'
// in storage; this is a session-only fallback, exactly like the hls failure.
async function tryKickFallback(reason) {
  if (KO.host === 'yt' || !KO.kickSlug) return false;
  const now = Date.now();
  if (now - (KO.ytKickFallbackAt || 0) < 5000) return false;
  KO.ytKickFallbackAt = now;
  const k = await kickPlaybackUrl(KO.kickSlug);
  if (!k.live || !k.url) return false;
  diag('yt_fallback', {
    kick: KO.kickSlug,
    reason,
    sameHandle: KO.kickSlug === KO.slug,
  });
  KO.player = 'kick';
  fire(apply);
  return true;
}

// YouTube layer decision path (identical logic on both hosts).
async function probeYtLayer() {
  KO.ytProbeAt = Date.now(); // probe in flight: pin the layer across the mint round-trip
  if (!KO.ytRaw) {
    KO.ytProbeAt = 0;
    if (await tryKickFallback('no-yt-mapping')) return;
    setBadge('YT', '#6b7280'); // no mapping - map the channel in the popup
    hideWrapForProbe();
    return;
  }
  await ensureYtId();
  if (!KO.ytId && !ytDirectVideoId(KO.ytRaw)) {
    KO.ytProbeAt = 0;
    if (await tryKickFallback('yt-unresolved')) return;
    setBadge('YT', '#6b7280'); // could not resolve handle → check the popup value
    hideWrapForProbe();
    return;
  }
  await ensureYtHls();
  ensureYtIframe();
  // A stalled embed is a CONCLUSIVE verdict, not a loading state: the frame
  // existed for longer than YT_EMBED_GRACE and never said 'ready'. Computed
  // once so the handover gate AND the keep-up clock agree on it (the handover
  // is disarmed on a yt host / same-handle mapping, where a never-resolving
  // mint used to pin the clock forever through the in-flight stamp).
  const embedStalled = !!(KO.ytEmbedAt && !KO.ytState.ready && Date.now() - KO.ytEmbedAt > YT_EMBED_GRACE);
  // The HLS layer never initialized: the manifest mint failed (ytHlsFailed -
  // also set by the frame's fatal error handler after its one reload) or the
  // frame never reached ready within YT_EMBED_GRACE. Hand over to Kick only
  // after proving that Kick is live. tryKickFallback() probes KO.kickSlug,
  // which may be a real mapping OR the same Twitch name; a same-handle probe
  // is safe now because it never switches to an offline channel. The handover
  // must NOT persist: the user's stored player choice stays 'youtube' (only
  // the in-memory layer switches).
  // Give the bridge's one automatic reload time to recover before treating a
  // fatal hls error as a dead URL (1.5s reload + manifest parse).
  const ytHardFail = !!(KO.ytHlsFailed && Date.now() - (KO.ytHlsFailedAt || 0) > 4000);
  if (KO.host !== 'yt' && (ytHardFail || embedStalled)) {
    if (await tryKickFallback(ytHardFail ? 'yt-failed' : 'yt-embed-stalled')) return;
  }
  // The mint refreshed (TTL or post-failure re-mint) while the frame was
  // alive: hand the NEW url to the frame — the old one is dead (stream
  // restart) and would otherwise sit black forever.
  if (KO.ytState.ready && KO.ytHlsUrl && KO.ytLoadedUrl !== KO.ytHlsUrl) {
    ytSend({ t: 'load', url: KO.ytHlsUrl });
    KO.ytLoadedUrl = KO.ytHlsUrl;
  }
  if (KO.ytState.live || (KO.ytState.ready && KO.ytHlsUrl && KO.ytLoadedUrl === KO.ytHlsUrl)) {
    // live, or ready with the current url handed over and starting to load
    // (kick-style transition grace: show now, hls.js goes live in a moment;
    // a dead url posts a fatal error that flips ytHlsFailed → fallback).
    // Deliberately NOT freshness-gated here (unlike ytLayerLive): the frame
    // posts 'st' every second and a throttled-but-live tab must still get
    // this positive confirmation. The fatal handler clears `live`, so a
    // proven-dead url can no longer reach this branch.
    KO.ytProbeAt = Date.now();
    KO.ytNoEvidence = 0;
    showYtLayer();
    setBadge('YT', '#ff0000');
    return;
  }
  // Not live yet: amber while minting/loading (retry after the 30s backoff),
  // gray when the mint failed and no real kick mapping exists to fall back to.
  // The keep-up clock follows the VERDICT, not the attempt: the in-flight
  // stamp at the top of this function only carries the layer across ONE cycle
  // (a real mint round-trip). A cycle that learns nothing positive AND proves
  // nothing (no live, no fatal, embed still inside its grace) is a mint that
  // never resolves — after two such cycles the clock stops, so the 20s poll
  // cannot re-anchor it forever. A conclusive failure or a stalled embed
  // stops it at once.
  if (ytHardFail || embedStalled) {
    KO.ytProbeAt = 0;
    KO.ytNoEvidence = 0;
  } else if (++KO.ytNoEvidence >= 2) {
    KO.ytProbeAt = 0;
  }
  setBadge('YT', ytHardFail ? '#6b7280' : '#d97706');
  hideWrapForProbe();
}

// ---- eager dual-mount (instant player switching) ----------------------------
// Both layers are mounted as soon as their source is known; switching is a
// pure CSS class flip on #ko-wrap (showKickLayer/showYtLayer) — never a
// teardown, never a network round-trip on the click path. The hidden layer
// is paused + muted (one rendering, same as always); only its MINT is
// pre-warmed, which is what actually cost seconds.
async function ensureYtEager() {
  if (KO.player !== 'kick' || !KO.enabled || !KO.ytRaw) return;
  await ensureYtId();
  if (!KO.ytId && !ytDirectVideoId(KO.ytRaw)) return;
  await ensureYtHls();
  if (!KO.ytHlsUrl) return;
  ensureYtIframe(); // mounts hidden by .ko-kick #ko-yt{display:none}
}

async function ensureKickEager() {
  if (KO.player !== 'youtube' || !KO.enabled || !KO.kickSlug || KO.activeUrl) return;
  const k = await kickPlaybackUrl(KO.kickSlug);
  if (!k.live || !k.url) return;
  if (KO.player !== 'youtube') return; // choice moved on — don't hijack the state
  KO.kickStreamId = k.streamId || null;
  ensureKick(k.url);
  kickSend({ t: 'pause' });
  // The muted state of a hidden kick layer is derived (visible !== 'kick').
}

// Entry point for everything that is NOT the 20s poll (storage.onChanged
// player/mapping/enable flips, SPA navigation, the kick-overlay:set hook).
// Identity binding lives in probe() ONLY — a second copy here would have to
// duplicate the host-aware inverse-mapping resolution (and on a YT page the
// page identity is deliberately != the resolved table row, so a naive
// 'slug !== KO.slug' test here would teardown the overlay on every flip).
async function apply() {
  await probe();
}

function toggleOverlayFullscreen() {
  if (!KO.wrap || KO.player === 'twitch' || KO.wrap.style.display === 'none') return;
  if (document.fullscreenElement === KO.wrap) document.exitFullscreen().catch(() => {});
  else KO.wrap.requestFullscreen().catch((err) => diag('fullscreen', { err: String(err).slice(0, 100) }));
}

// Arrow-left/right seek inside the live window. The absolute media time is
// the current playhead +/- the step; each engine clamps to what it actually
// holds (yt/hls: the liveBackBufferLength window; kick: full-broadcast DVR).
function seekOverlayStep(delta) {
  if (!KO.wrap || KO.player === 'twitch') return;
  if (KO.player === 'youtube') {
    // yt HLS: the seekable range is the ~liveBackBufferLength window ending
    // at the live edge; a currentTime write past the edge would silently
    // snap back. Arrow-right at/over the edge must be "go live", not an
    // over-shoot that then snaps to whatever buffered head the player had.
    const ct = KO.ytState.ct || 0;
    const lat = isFinite(KO.ytState.lat) && KO.ytState.lat >= 0 ? KO.ytState.lat : 0;
    const edge = ct + lat;
    if (ct + delta >= edge) {
      ytCmd('seekToLive');
      return;
    }
    ytCmd('seek', ct + delta);
    return;
  }
  // kick: two different timelines, and mixing them was the "arrow goes to
  // the start of the broadcast" bug.
  //  - live url: getPosition() is relative to THIS playback session (the
  //    live window), not to the broadcast start. `KO.kickDur` is the whole
  //    VOD duration (hours), so a broadcast-timeline target built from
  //    pos+lat lands near 0 on the DVR url.
  //  - DVR url: pos is the broadcast offset, so a direct seek is correct.
  // A 5s step must stay on the current player: seeking the live element
  // backwards within its own seekable window is exactly a 5s rewind. The
  // DVR url is only for real jumps (seekbar / kick.com's >30s rule).
  const st = KO.kickState || {};
  const pos = st.pos || 0;
  const lat = isFinite(st.lat) && st.lat >= 0 ? st.lat : 0;
  if (!KO.kickOnDvr) {
    if (delta > 0) {
      // Behind live, ArrowRight advances one step — same as YouTube. Only
      // when already within a step of the edge does it mean "go live".
      if (lat > ARROW_SEEK_SEC + 1) {
        kickSend({ t: 'seek', s: pos + delta });
      } else {
        kickSend({ t: 'seekToLive' });
      }
      return;
    }
    // Stay inside the live element's own buffer. Once the accumulated
    // rewind reaches the buffer limit, IVS re-bases the player at the edge
    // (the "arrow jumps back to the start" symptom). The live buffer held
    // ~25s in testing; stop a step before that rather than reloading the
    // stream. One press is 5s, so this only guards long key-repeat runs.
    if (lat >= 25) return;
    // session-relative rewind: the IVS bridge feeds this to p.seekTo(), and
    // p.getPosition()/getLiveLatency() share that session timeline. Never
    // build this from KO.kickDur (the broadcast duration) — that was the
    // "arrow jumps to the start of the live" bug.
    kickSend({ t: 'seek', s: Math.max(0, pos + delta) });
    return;
  }
  // DVR url: already loaded, so seek it directly instead of reloading it.
  kickSend({ t: 'seek', s: Math.max(0, pos + delta) });
}

// Shared dispatch for an overlay key, whether it arrived from the page
// (document keydown capture) or relayed from a focused iframe player (pain 2:
// the bridge posts {t:'key', k} when focus sits inside the extension frame).
// Assumes k is already lowercased and whitelisted by the caller.
function dispatchOverlayKey(key) {
  // Gate on "overlay selected", NOT on visible: a transient rect miss can
  // hide the wrap for up to 20s, and a hidden-yet-selected overlay must
  // still answer arrows (0.8.5: dead arrow keys while the wrap was hidden).
  if (!KO.wrap || KO.player === 'twitch') return;
  // 0.8.6 P2-4: a HIDDEN wrap means hideWrap() has PAUSED the layer and the
  // frame-death watchdog only runs while shown — dispatching a seek into a
  // paused/derendered frame is a no-op at best and manufactures a load on a
  // stale DVR url at worst. Re-arm first: a live layer gets shown AND unpaused
  // via the layer-correct show helper (showWrap alone never sends play, so the
  // judge's P2: a re-shown frame stayed frozen/black); an off/loading layer
  // just re-runs rectTick (which re-attaches if the host dropped the wrap).
  // The seek below then targets a real, visible, PLAYING frame.
  // The kick re-arm routes through showKickLayer, whose wasHidden semantics
  // already seek to the live edge — a following ArrowRight step would dispatch
  // a SECOND seekToLive (judge P2 follow-up: one press, one dispatch).
  let rearmedToEdge = false;
  if (KO.wrap.style.display === 'none') {
    if (KO.player === 'kick') {
      if (KO.kickState && KO.kickState.state === 'Playing') { showKickLayer(); rearmedToEdge = true; }
      else fire(rectTick);
    } else if (KO.player === 'youtube') {
      if (KO.ytState && KO.ytState.ready && (KO.ytState.live || KO.ytHlsUrl)) showYtLayer();
      else fire(rectTick);
    } else {
      fire(rectTick);
    }
  }
  if (key === 'f') toggleOverlayFullscreen();
  else if (key === 'arrowleft') seekOverlayStep(-ARROW_SEEK_SEC);
  else if (key === 'arrowright' && !rearmedToEdge) seekOverlayStep(ARROW_SEEK_SEC);
}

function onOverlayKeydown(e) {
  const key = String(e.key).toLowerCase();
  const want = key === 'f' || key === 'arrowleft' || key === 'arrowright';
  if (!want || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
  const target = e.target;
  if (target && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))) return;
  if (!KO.wrap || KO.player === 'twitch') return;
  e.preventDefault();
  e.stopImmediatePropagation();
  dispatchOverlayKey(key);
}

function startWatchers() {
  KO.spaTimer = setInterval(() => {
    const p = location.pathname + '@' + location.hostname;
    if (p !== KO.lastPath) {
      KO.lastPath = p;
      fire(apply);
    }
  }, SPA_MS);
  KO.pollTimer = setInterval(() => {
    if (KO.enabled) fire(probe);
  }, POLL_MS);
  // The boot probe can race the Twitch player's start — re-probe the
  // moment the player starts playing, throttled. Video events don't
  // bubble; capture catches them.
  let lastPlayingProbe = 0;
  document.addEventListener(
    'playing',
    () => {
      if (!KO.enabled) return;
      const now = Date.now();
      if (now - lastPlayingProbe < 3000) return;
      lastPlayingProbe = now;
      fire(probe);
    },
    true,
  );
  document.addEventListener('keydown', onOverlayKeydown, true);
}

// The 400ms geometry tick alone makes a position:fixed overlay lag behind
// scrolling (it visibly "sticks" for up to RECT_MS). Re-run the same rect
// pass on the next animation frame after any scroll/resize; passive capture
// also catches Twitch's nested scroll containers.
function bindRectScroll() {
  if (KO.rectScrollBound) return;
  KO.rectScrollBound = true;
  const kick = () => {
    if (KO.rectScrollRaf) return;
    KO.rectScrollRaf = requestAnimationFrame(() => {
      KO.rectScrollRaf = 0;
      if (!KO.wrap || KO.player === 'twitch') return;
      try {
        rectTick();
      } catch {
        /* passive listener must never throw */
      }
    });
  };
  window.addEventListener('scroll', kick, { passive: true, capture: true });
  window.addEventListener('resize', kick, { passive: true });
}

function startRectLoop() {
  stopRectLoop();
  bindRectScroll();
  KO.rectTimer = setInterval(() => {
    try {
      rectTick();
    } catch (err) {
      // A per-tick crash would leave the wrap frozen at a stale rect (the
      // "mini player" symptom) — log it once and keep the loop alive.
      if (!KO.rectErrShown) {
        KO.rectErrShown = true;
        diag('rect_err', { m: String((err && err.message) || err).slice(0, 120) });
      }
    }
  }, RECT_MS);
}

// The <video> element rect jitters during boot/ad transitions (Twitch
// renders it at a transient smaller height — observed 1340x401 while the
// player card stayed 1340x751). The player CARD (.video-ref / the
// video-player wrapper) is layout-stable, so anchor the overlay to it;
// fall back to the video rect when no card is found (e.g. the video is a
// sidebar hover-preview).
function twitchAnchorRect() {
  const tv = twitchVideo();
  if (!tv) return null;
  let el = tv;
  for (let i = 0; i < 5 && el; i++) {
    const cls = (el.className || '').toString();
    if (cls.includes('video-ref') || cls.includes('video-player')) {
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0 ? r : tv.getBoundingClientRect();
    }
    el = el.parentElement;
  }
  return tv.getBoundingClientRect();
}

// The host element the overlay must cover: YouTube's own player slot (our
// extension runs on the page, so we may measure its DOM) or the Twitch
// player card. Never probe the other host's DOM — a YT page has no twitch
// player and vice versa.
function rectFromHost() {
  if (!onYtHost()) return twitchAnchorRect();
  const el =
    document.querySelector('#movie_player') || document.querySelector('.html5-video-player');
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0 ? r : null;
}

function rectTick() {
  if (!KO.wrap) {
    stopRectLoop();
    return;
  }
    ensureAttached(KO.wrap); // the host may re-render its layout root — re-parent if dropped
    const tv = onYtHost() ? null : twitchVideo();
    if (!onYtHost()) updateTwLiveSticky(tv);
    const overlaySelected = KO.player !== 'twitch' && !!KO.wrap;
    const overlayShown = overlaySelected && KO.wrap.style.display !== 'none';
    if (overlayShown) {
      // The SPA path poll is 900ms; do not spend that window mirroring a ghost
      // player over a route that has no player of ours (clips/videos/directory,
      // a YouTube channel page). Hide NOW; probe() tears the layer down.
      if (!overlayTargetRoute()) {
        hideWrap();
        enforceOverlayRendering(false);
        resumeTwitchIfOurs();
        return;
      }
      const pr = rectFromHost();
      if (pr) {
        const prev = KO.lastRect;
        const r = pr;
        // Do NOT clamp left/top to the viewport. This is a position:fixed
        // layer that mirrors the player's viewport rect: when the user
        // scrolls the player off-screen, top/left MUST go negative so the
        // overlay scrolls away with it. Clamping to 0 pinned the overlay to
        // the top of the viewport ("sticky overlay" bug). Width/height also
        // stay the player's real size; the browser clips at the viewport.
        const left = r.left;
        const top = r.top;
        const width = r.width;
        const height = r.height;
        KO.lastRect = { left, top, width, height };
        const s = KO.wrap.style;
        s.left = `${left}px`;
        s.top = `${top}px`;
        s.width = `${width}px`;
        s.height = `${height}px`;
        KO.wrap.classList.add('ko-placed');
        // One-shot anomaly dump: the applied rect and the rendered box
        // disagree (the "mini player" symptom) — capture the constraint
        // source. Rate-limited 30s; renders fresh ground truth.
        if (Math.abs(KO.wrap.offsetHeight - Math.round(r.height)) > 2 && r.height > 40) {
          if (!KO.rectFitAt || Date.now() - KO.rectFitAt > 30000) {
            KO.rectFitAt = Date.now();
            const cs = getComputedStyle(KO.wrap);
            let chain = [];
            let pel = KO.wrap.parentElement;
            for (let i = 0; i < 4 && pel; i++, pel = pel.parentElement) {
              const cr = pel.getBoundingClientRect();
              chain.push(pel.tagName + '.' + String(pel.className || '').split(' ')[0] + ' h=' + Math.round(cr.height) + ' ' + getComputedStyle(pel).position);
            }
            diag('rect_fit', {
              applied: { w: Math.round(r.width), h: Math.round(r.height) },
              box: { w: KO.wrap.offsetWidth, h: KO.wrap.offsetHeight },
              styleAttr: (KO.wrap.getAttribute('style') || '').slice(0, 160),
              csHeight: cs.height,
              csMaxH: cs.maxHeight,
              csPos: cs.position,
              wrapCount: document.querySelectorAll('#ko-wrap').length,
              parentChain: chain,
            });
          }
        }
        // Ground truth when the page video population is unusual (a second
        // visible video — hover preview, clips card — or a large shrink):
        // the wrap should mirror the picked card rect exactly.
        if (!KO.rectDiagAt || Date.now() - KO.rectDiagAt > 10000) {
          const all = [...document.querySelectorAll('video')]
            .filter((v) => v.getClientRects().length)
            .map((v) => {
              const rr = v.getBoundingClientRect();
              return { w: Math.round(rr.width), h: Math.round(rr.height), rs: v.readyState, p: v.paused };
            });
          if (all.length > 1 || (prev && r.height < prev.height * 0.7)) {
            KO.rectDiagAt = Date.now();
            diag('rect_pop', {
              picked: { w: Math.round(r.width), h: Math.round(r.height) },
              all,
              wrap: { w: Math.round(KO.wrap.offsetWidth), h: Math.round(KO.wrap.offsetHeight) },
            });
          }
        }
      } else if (KO.twDeleted) {
        // User deleted the Twitch player from the popup: keep the overlay
        // pinned at its last rect (the whole point is seeing the overlay
        // WITHOUT the Twitch player underneath). Re-apply the rect every
        // tick — the delete handler primes lastRect with the viewport when
        // no player rect was ever measured, so the wrap covers the page.
        if (!activeLayerLive()) {
          // Invariant (0.8.4): never displayed without a playable source for
          // the ACTIVE player — the stream is dead and Twitch is gone, so
          // hide and let the gray badge carry the state (<=400ms).
          hideWrap();
        } else {
          KO.hideTicks = 0;
          const lr = KO.lastRect;
          if (lr) {
            const s = KO.wrap.style;
            s.left = `${lr.left}px`;
            s.top = `${lr.top}px`;
            s.width = `${lr.width}px`;
            s.height = `${lr.height}px`;
            KO.wrap.classList.add('ko-placed');
          }
          if (KO.wrap.style.display === 'none') showWrap();
        }
      } else {
        // Debounce the hide: ad transitions / player re-layouts can briefly
        // drop the video from the tree — hiding on a single frame would blink.
        KO.hideTicks++;
        if (KO.hideTicks >= HIDE_TICKS) hideWrap();
      }
      enforceOverlayRendering(true);
      syncMute();
      updateKickBar();
      // Stall watchdog: kick stream frozen >8s while shown, visible, and
      // playing — IVS tokens can go stale silently (no error event). Force
      // a fresh playback_url via the normal reconnect budget. Hidden tabs
      // throttle the frame's 1s state timer, so frozen pos there is NOT a
      // stall (the stream keeps playing under the muted-audio exemption).
      if (!document.hidden && KO.player === 'kick' && KO.kickState && KO.kickState.state === 'Playing') {
        const t = KO.kickState.pos || 0;
        if (Math.abs(t - KO.lastTickT) < 0.05) {
          KO.stallTicks++;
        } else {
          KO.stallTicks = 0;
          KO.lastTickT = t;
        }
        if (KO.stallTicks > 20) {
          KO.stallTicks = 0;
          if (KO.reconnectCount < MAX_RECONNECT) {
            console.log('[ko] kick stalled (8s frozen) — reconnecting');
            diag('stall', { ct: Math.floor(t) });
            reconnect();
          }
        }
      }
      // Frame-death watchdog: the bridge went silent while shown. Rebuild
      // the frame (same url — IVS reloads it). Hidden tabs throttle the
      // frame's 1s state timer, so only run while the tab is visible.
      if (!document.hidden && KO.player === 'kick' && KO.kickFrame && KO.lastKickSt && Date.now() - KO.lastKickSt > 30000) {
        console.log('[ko] kick bridge silent — rebuilding frame');
        KO.kickFrame.remove();
        KO.kickFrame = null;
        KO.kickWin = null;
        KO.kickReady = false;
        KO.kickState = null;
        KO.kickOnDvr = false;
        if (KO.wrap) KO.wrap.classList.add('ko-offline');
        KO.pendingUrl = KO.activeUrl;
        kickFrame();
      }
      // yt frame-death watchdog (mirror of the kick one): the bridge went
      // silent while shown. Remove #ko-yt and reset the ready state — the
      // next probe recreates the frame. Hidden tabs throttle the frame's
      // 1s state timer, so only run while the tab is visible.
      if (!document.hidden && KO.player === 'youtube' && KO.ytState.ready && KO.lastYtSt && Date.now() - KO.lastYtSt > 30000) {
        console.log('[ko] yt bridge silent — rebuilding frame');
        const yf = document.getElementById('ko-yt');
        if (yf) yf.remove();
        KO.ytState = freshYtState();
        KO.ytWin = null;
        KO.lastYtSt = 0;
        fire(probe); // recreate now instead of waiting for the 20s poll
      }
    } else if (overlaySelected) {
      enforceOverlayRendering(false);
      syncMute();
      if (!KO.twDeleted && KO.wrap.style.display === 'none') resumeTwitchIfOurs();
    } else {
      enforceOverlayRendering(false);
      resumeTwitchIfOurs();
      syncMute();
    }
}

function stopRectLoop() {
  if (KO.rectTimer) {
    clearInterval(KO.rectTimer);
    KO.rectTimer = null;
  }
}

function injectStyles() {
  if (document.getElementById('ko-style')) return;
  const st = document.createElement('style');
  st.id = 'ko-style';
  st.textContent =
    '#ko-wrap{position:fixed;z-index:5;pointer-events:none;background:#000;overflow:hidden;visibility:hidden;}' +
    // Only a wrap that has been placed by the rect loop may paint: a mounted
    // wrap has no left/top/width/height yet and would otherwise render at the
    // top of its container (the "player fixed at the top of the page" look).
    '#ko-wrap.ko-placed{visibility:visible;}' +
    '#ko-wrap #ko-ivs{width:100%;height:100%;border:0;display:block;pointer-events:none;}' +
    '#ko-wrap.ko-kick #ko-yt{display:none;}' + // one rendering: the inactive player is hidden, not covered
    '#ko-wrap.ko-yt #ko-ivs{display:none;}' +
    '#ko-wrap.ko-yt iframe{width:100%;height:100%;border:0;display:block;pointer-events:auto;}' +
    '#ko-bar{position:absolute;left:0;right:0;bottom:0;pointer-events:auto;opacity:1;transition:opacity .18s ease;' +
    'display:flex;flex-direction:row;align-items:center;justify-content:space-between;padding:22px 10px 6px;color:#fff;' +
    'background:linear-gradient(0deg,rgba(0,0,0,.8),rgba(0,0,0,0));' +
    'font-family:system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;}' +
    '#ko-wrap:not(.ko-hot) #ko-bar{opacity:0;pointer-events:none;}' +
    '#ko-wrap.ko-yt #ko-bar{display:flex;}' +
    '#ko-reconnecting{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;' +
    'background:rgba(0,0,0,.82);color:#fff;font:700 15px system-ui,sans-serif;letter-spacing:.04em;pointer-events:none;}' +
    '.ko-g{display:flex;flex-direction:row;align-items:center;}' +
    '#ko-quality-wrap{position:relative;display:flex;align-items:center;}' +
    '#ko-quality-menu{display:none;position:absolute;right:0;bottom:42px;min-width:110px;padding:4px;' +
    'flex-direction:column;background:rgba(17,17,17,.96);border:1px solid rgba(255,255,255,.2);border-radius:6px;z-index:3;}' +
    '#ko-quality-wrap.ko-open #ko-quality-menu{display:flex;}' +
    '#ko-quality-menu button{display:block;width:100%;padding:7px 10px;border:0;background:transparent;color:#fff;' +
    'font:600 12px system-ui,sans-serif;text-align:left;cursor:pointer;border-radius:4px;}' +
    '#ko-quality-menu button:hover{background:rgba(255,255,255,.12);}' +
    '#ko-g1{gap:2px;}' +
    '.ko-icn{background:transparent;border:0;color:#fff;cursor:pointer;display:flex;align-items:center;' +
    'justify-content:center;width:40px;height:40px;border-radius:8px;padding:0;}' +
    '.ko-icn:hover{background:rgba(255,255,255,.1);}' +
    '.ko-icn svg{width:22px;height:22px;display:block;}' +
    '.ko-t{font-size:12px;font-weight:700;white-space:nowrap;color:#fff;font-variant-numeric:tabular-nums;}' +
    '#ko-g1 .ko-t{padding:0 6px;}' +
    '.ko-sep{opacity:.6;}' +
    '#ko-volwrap{position:relative;display:flex;align-items:center;height:40px;}' +
    // The slider opens ABOVE the mute icon at the bar's left edge: it used to
    // open rightwards over the play button and the time readout.
    '#ko-vols{display:none;position:absolute;left:0;bottom:100%;height:22px;align-items:center;' +
    'width:100px;padding:4px 8px;cursor:pointer;border-radius:6px;background:rgba(0,0,0,.72);}' +
    '#ko-volwrap:hover #ko-vols{display:flex;}' +
    '#ko-voltrack{position:relative;width:100%;height:3px;border-radius:999px;background:#24272c;}' +
    '#ko-volfill{position:absolute;left:0;top:0;bottom:0;border-radius:999px;background:#fff;}' +
    '#ko-volthumb{position:absolute;top:50%;width:16px;height:16px;border-radius:10px;background:#fff;' +
    'transform:translate(-50%,-50%);box-shadow:0 1px 3px rgba(0,0,0,.4);}' +
    '#ko-seekbar{position:absolute;top:6px;left:10px;right:10px;height:14px;cursor:pointer;touch-action:none;}' +
    '#ko-track{position:absolute;left:0;right:0;bottom:0;height:4px;border-radius:2px;background:rgba(146,158,166,.5);}' +
    '#ko-seekbar:hover #ko-track{height:6px;bottom:-1px;}' +
    '#ko-fill{position:absolute;left:0;top:0;bottom:0;background:#53fc18;border-radius:2px;}' +
    '#ko-wrap.ko-yt #ko-fill{background:#ff0000;}' +
    '.ko-prog{position:absolute;left:0;right:0;bottom:0;height:4px;transform-origin:left;}' +
    '#ko-loaded{background:rgba(255,255,255,.5);}' +
    '#ko-loadind{background:rgba(255,255,255,.3);}' +
    '#ko-thumb{position:absolute;top:50%;width:16px;height:16px;border-radius:50%;background:#53fc18;' +
    'transform:translate(-50%,-50%);display:none;}' +
    '#ko-wrap.ko-yt #ko-thumb{background:#ff0000;}' +
    '#ko-seekbar:hover #ko-thumb,#ko-seekbar.ko-drag #ko-thumb{display:block;}' +
    '#ko-hov{position:absolute;top:-20px;left:0;transform:translateX(-50%);background:rgba(0,0,0,.78);' +
    'border-radius:6px;padding:4px 6px;font-size:12px;font-weight:700;color:#fff;' +
    'font-variant-numeric:tabular-nums;white-space:nowrap;display:none;pointer-events:none;z-index:2;}' +
    '#ko-golive{display:none;position:absolute;right:54px;top:32px;background:#e60000;border:0;color:#fff;' +
    'font:700 12px system-ui,sans-serif;letter-spacing:.03em;padding:6px 12px;border-radius:999px;' +
    'cursor:pointer;z-index:6;pointer-events:auto;}' +
    '#ko-golive:hover{background:#f02222;}' +
    '#ko-golive.ko-show{display:block;}';
  (document.head || document.documentElement).appendChild(st);
}

// ---- popup actions ----------------------------------------------------------
// ko-delete-twitch: remove the native Twitch player element so the user can
// SEE that the visible video is the overlay's, not Twitch's. Restored on
// page reload (Twitch rebuilds its player). The overlay stays pinned at the
// last player rect. Twitch's SPA re-renders the player element, so while a
// non-twitch layer is active a MutationObserver re-applies the delete.
let twDeleteObserver = null;

function killTwitchVideo(v) {
  if (!v) return;
  try {
    v.pause();
  } catch {
    /* already gone */
  }
  try {
    v.remove();
  } catch {
    /* already gone */
  }
}

function ensureTwDeleteObserver() {
  if (twDeleteObserver) return;
  twDeleteObserver = new MutationObserver((muts) => {
    // Only re-apply while an overlay layer is active — in twitch mode the
    // user explicitly chose the native player (their problem if it is gone).
    if (!KO.twDeleted || KO.player === 'twitch') return;
    for (const m of muts) {
      for (const n of m.addedNodes) {
        if (!n || n.nodeType !== 1) continue;
        if (n.tagName === 'VIDEO') {
          killTwitchVideo(n);
          continue;
        }
        // Re-renders may wrap the player — scan the added subtree shallowly.
        if (n.querySelectorAll) {
          for (const v of n.querySelectorAll('video')) killTwitchVideo(v);
        }
      }
    }
  });
  twDeleteObserver.observe(document.body, { childList: true, subtree: true });
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.type === 'ko-delete-twitch') {
    KO.twDeleted = true;
    const v = twitchVideo();
    if (v) killTwitchVideo(v);
    // Twitch SPA re-renders the player element — re-apply the delete while a
    // non-twitch layer is active (the observer survives the element swap).
    ensureTwDeleteObserver();
    // Prime the pin: when no player rect was ever measured (deleted before
    // the first tick), the overlay covers the whole page instead of floating.
    if (!KO.lastRect) {
      const ar = twitchAnchorRect();
      if (ar && ar.width > 0 && ar.height > 0) {
        KO.lastRect = { left: ar.left, top: ar.top, width: ar.width, height: ar.height };
      }
    }
    // The point of the button is SEEING the overlay without the Twitch
    // player — if the current player is 'twitch' the overlay would stay
    // hidden and the click would look dead. Force an overlay player on.
    if (KO.player === 'twitch') {
      KO.player = 'kick';
      saveState(true);
    }
    // Youtube layer not shown (mint pending/failed)? Keep the wrap visible
    // in its loading state instead of hiding — the badge reports YT…/YT ✕
    // and the black layer covers the deleted player slot (probe()'s hide
    // sites respect twDeleted via hideWrapForProbe()).
    if (KO.player === 'youtube' && KO.wrap && KO.wrap.style.display === 'none') {
      if (KO.lastRect) {
        const s = KO.wrap.style;
        s.left = `${KO.lastRect.left}px`;
        s.top = `${KO.lastRect.top}px`;
        s.width = `${KO.lastRect.width}px`;
        s.height = `${KO.lastRect.height}px`;
      }
      showWrap();
    }
    apply();
    diag('tw_delete', {});
    sendResponse({ ok: true });
  }
});

// ---- test / automation hook -------------------------------------------------
// to flip the toggle or remap the current channel (used by smoke tests).
window.addEventListener('kick-overlay:set', (e) => {
  const d = e.detail || {};
  if (typeof d.enabled === 'boolean') {
    KO.enabled = d.enabled;
    saveState().then(() => fire(apply));
  }
  if (d.kickSlug && KO.slug) {
    const m = KO.mappings[KO.slug];
    KO.mappings[KO.slug] = typeof m === 'object' ? { ...m, kick: d.kickSlug } : { kick: d.kickSlug };
    KO.kickSlug = d.kickSlug;
    saveState().then(() => fire(apply));
  }
  if (d.ytChannel && KO.slug) {
    const m = KO.mappings[KO.slug];
    KO.mappings[KO.slug] = typeof m === 'object' ? { ...m, yt: d.ytChannel } : { yt: d.ytChannel };
    KO.ytRaw = d.ytChannel;
    KO.ytId = null;
    saveState().then(() => fire(apply));
  }
  if (d.player === 'kick' || d.player === 'youtube' || d.player === 'twitch') {
    // Round-trip through storage exactly like the popup does — the flip then
    // arrives via chrome.storage.onChanged, so this hook proves the real path.
    KO.player = d.player;
    if (d.player === 'youtube') { KO.ytHlsFailed = false; KO.ytHlsFailedAt = 0; }
    saveState(true).then(() => fire(apply));
  }
});
window.addEventListener('kick-overlay:status', () => {
  const v = twitchVideo();
  window.dispatchEvent(
    new CustomEvent('kick-overlay:status-reply', {
      detail: {
        enabled: KO.enabled,
        player: KO.player,
        slug: KO.slug,
        kickSlug: KO.kickSlug,
        ytRaw: KO.ytRaw,
        ytId: KO.ytId,
        mounted: !!KO.wrap,
        wrapShown: !!(KO.wrap && KO.wrap.style.display !== 'none'),
        kickPlaying: !!(KO.kickState && KO.kickState.state === 'Playing' && (KO.kickState.pos || 0) > 0),
        kickMuted: KO.kickMuted,
        yt: { ...KO.ytState },
        twitchLive: KO.twLive,
        twitchPlaying: twitchIsLive(v),
        twitchPausedByUs: KO.twWasPlaying,
        twitchMuted: [...document.querySelectorAll('video')].every((x) => x.muted),
        // --- additive (0.8.2): host routing + instant-switch identity ----
        host: KO.host,
        ytPageId: KO.ytPageId,
        ytPageVia: (KO.ytPageTarget && KO.ytPageTarget.via) || null,
        frameSeq: KO.frameSeq,
        wrapClasses: KO.wrap ? String(KO.wrap.className || '') : null,
        kickFrameConnected: !!(KO.kickFrame && KO.kickFrame.isConnected),
        ytFrameConnected: !!(KO.wrap && KO.wrap.querySelector('#ko-yt')),
        kickLevels: (KO.kickState && KO.kickState.qualities) || [],
        ytLevels: (KO.ytState && KO.ytState.qualities) || [],
      },
    }),
  );
});

// ---- boot -------------------------------------------------------------------

(async function init() {
  audioBoot(); // surfaces + intent store must exist before the first state load
  await loadState();
  // URL-param setup (?koyt=<yt channel>&kokick=<slug>&koplayer=<player>):
  // write this channel's mapping by opening a twitch URL — no popup clicks
  // needed (used to pre-configure channels, e.g. jb_sniper→JBSniperPRIME).
  const qp = new URLSearchParams(location.search);
  const qYt = qp.get('koyt');
  const qKick = qp.get('kokick');
  const qPlayer = qp.get('koplayer');
  const setupSlug = currentSlug(); // KO.slug is still null at init
  if (setupSlug && !onYtHost() && (qYt || qKick || qPlayer)) {
    const m = KO.mappings[setupSlug];
    // legacy mappings can be a plain string (mappings[slug] = 'foo'); keep it
    const base = typeof m === 'string' ? { kick: m } : m && typeof m === 'object' ? { ...m } : { kick: setupSlug };
    if (qKick) base.kick = qKick.toLowerCase();
    if (qYt) {
      base.yt = qYt;
      delete base.ytId;
    }
    if (qYt || qKick) {
      KO.mappings[setupSlug] = base;
      KO.kickSlug = (qKick || base.kick || setupSlug).toLowerCase();
      KO.ytRaw = qYt || base.yt || '';
      KO.ytId = null;
    }
    if (qPlayer && ['kick', 'youtube', 'twitch'].includes(qPlayer)) KO.player = qPlayer;
    saveState(Boolean(qPlayer)).then(() => fire(apply));
  }
  // Persist the resolved defaults (enabled: true) so the popup's toggle
  // always agrees with the content script.
  if (Object.keys(KO.mappings).length === 0) {
    await saveState();
  }
  injectStyles();
  startWatchers();
  diag('boot', { ver: KO_VER, url: location.href.slice(0, 70), slug: currentSlug(), enabled: KO.enabled, player: KO.player, kickSlug: KO.kickSlug, hidden: document.hidden });
  // Heartbeat: full overlay state every 8s while the page is open.
  setInterval(() => {
    const tv = twitchVideo();
    diag('hb', {
      ver: KO_VER,
      slug: KO.slug,
      player: KO.player,
      wrapShown: !!(KO.wrap && KO.wrap.style.display !== 'none'),
      hidden: document.hidden,
      focused: document.hasFocus(),
      tw: tv
        ? { rs: tv.readyState, paused: tv.paused, ct: Math.floor(tv.currentTime || 0), muted: tv.muted, err: tv.error ? tv.error.code : 0 }
        : null,
      kick: KO.kickState
        ? {
            state: KO.kickState.state,
            paused: KO.kickState.paused,
            ct: Math.floor(KO.kickState.pos || 0),
            muted: KO.kickState.muted,
            q: (KO.kickState.q && KO.kickState.q.name) || '',
            err: 0,
          }
        : null,
      yt: { ...KO.ytState },
      twLive: KO.twLive,
      bar: KO.wrap
        ? {
            mode: KO.kickOnDvr ? 'dvr' : 'live',
            cur: (KO.wrap.querySelector('#ko-cur') || {}).textContent || '',
            total: (KO.wrap.querySelector('#ko-total') || {}).textContent || '',
            fillPct: Math.round(parseFloat((KO.wrap.querySelector('#ko-fill') || {}).style?.width || '0')),
            vol: Math.round(((KO.kickMuted || KO.kickVol === 0) ? 0 : KO.kickVol) * 100),
            dur: Math.round(KO.kickDur || 0),
            hot: KO.wrap.classList.contains('ko-hot'),
          }
        : null,
      wr: KO.wrap ? { w: Math.round(KO.wrap.offsetWidth), h: Math.round(KO.wrap.offsetHeight) } : null,
      vr: tv ? { w: Math.round(tv.getBoundingClientRect().width), h: Math.round(tv.getBoundingClientRect().height) } : null,
    });
  }, 8000);
  fire(apply);
})().catch((e) => diag('guard', { err: String((e && e.message) || e).slice(0, 120) }));
