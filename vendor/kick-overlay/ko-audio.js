// ko-audio.js - THE audio authority for this extension.
//
// WHY THIS FILE EXISTS. Mute used to be tracked in nine places at once:
// `KO.muted` (a Set), `muteWrites`, `KO.kickMuted`, `KO.ytMuted`, `KO.kickVol`,
// `KO.ytVol`, and in the ad path `muteIntent`, `muteSent`, `autoplayMuted`,
// `wasMuted`, `wasVolume`, `holdWasMuted`, `holdVolume` and the per-element
// snapshot in `hiddenVideos[]`. Nearly every one of those was a SNAPSHOT of
// "what the value happened to be", and a swap restored the frozen value on top
// of the user's newer decision. Every owner report on this subject for two days
// (2026-11-07 "unmuting during the swap mutes the clean player, or vice versa";
// 2026-11-08 "fica mutando quando eu desmuto o tempo inteiro") is that shape.
//
// THE MODEL (one line, everything derives from it):
//
//     muted(surface) = intent[surface].muted || policy(surface) || surface !== visible
//     volume(surface) = intent[surface].volume
//
//   intent   the USER's choice for that surface. Persisted. Only a real gesture
//            sets it (a volumechange we did not write, the popup, the badge).
//   policy   silence the BROWSER forced (autoplay refused). Never read back as
//            intent, cleared by a gesture.
//   visible  the one surface being listened to. Exactly one, or none.
//
// No snapshot, no restore: a surface that stops being visible is muted by the
// same rule that unmutes the next one, so both ends of every swap are a single
// expression. A user gesture on a hidden surface is transferred to the visible
// one, which is what the owner means by "I am talking about the sound I hear".
//
// Writers are registered, never inline: a native surface iterates the elements
// it owns, a command surface receives one state object. Nothing outside this
// file writes `.muted`, `.volume` or sends a mute command.

(function () {
  'use strict';
  // Injected once per matching content_scripts entry (twitch lists three), so
  // the FIRST instance is the authority: a second one would rebuild the intent
  // store from defaults and silently discard the user's choice.
  if (window.KOAudio) return;

  const TTL = 700;            // a write this young is OURS, not the user's
  const VOL_EPS = 0.02;       // volume granularity below which nothing changes

  // Every surface starts AUDIBLE. A default `muted: true` is a decision the
  // user never made, and it becomes the state of whatever player a swap brings
  // in (owner report 2026-11-09: "acabou de trocar o player e MUTAR a live do
  // player novo sozinho"). "Only one surface is heard" is the job of
  // `visibleNow() !== surface` below, not of a mute default.
  const intents = {
    twitch: { muted: false, volume: 1 },
    kick: { muted: false, volume: 1 },
    yt: { muted: false, volume: 1 },
  };
  const writers = Object.create(null);   // surface -> { kind, ... }
  const shares = Object.create(null);    // surface -> the surface whose intent it uses
  const policy = new Set();              // surfaces silenced by browser policy
  const sent = Object.create(null);      // surface -> last state COMMANDED (echo guard)
  const writes = new WeakMap();          // Element -> { at, muted, volume }
  const listeners = new Set();           // intent change subscribers
  let requested = null;                  // the surface the page's own layers show
  let claimed = null;                    // a surface that COVERS the page (the ad
                                         // path's clean player); wins while set
  const visibleNow = () => claimed || requested;
  let listening = false;
  // TAB SCOPE. The intent is the user's choice FOR THIS TAB: two Twitch tabs are
  // two independent sound decisions (owner report 2026-11-08: "mutar uma aba e
  // todas mutarem. e vice versa"). It used to live in the shared `ko.v2` record,
  // so every tab applied every other tab's mute through storage.onChanged; here
  // it is persisted per tab (sessionStorage survives a reload, never crosses a
  // tab) and the shared record carries no audio at all.
  const TAB_KEY = 'ko.audio.v1';
  const tabStore = () => {
    try {
      return window.sessionStorage || null;
    } catch {
      return null; // storage denied (sandboxed frame): in-memory for this tab
    }
  };
  const isNum = (v) => typeof v === 'number' && isFinite(v);
  const clamp = (v) => Math.max(0, Math.min(1, Number(v)));

  // Restore this tab's own choices. Runs once, before the object is exported.
  function restoreTab() {
    const store = tabStore();
    if (!store) return;
    let rec = null;
    try {
      rec = JSON.parse(store.getItem(TAB_KEY) || 'null');
    } catch {
      rec = null;
    }
    if (!rec || typeof rec !== 'object') return;
    for (const key of Object.keys(rec)) {
      const v = rec[key];
      if (!v || typeof v !== 'object') continue;
      const it = intents[key] || (intents[key] = { muted: false, volume: 1 });
      if (typeof v.m === 'boolean') it.muted = v.m;
      if (isNum(v.v)) it.volume = clamp(v.v);
    }
  }

  function persistTab() {
    const store = tabStore();
    if (!store) return;
    const rec = {};
    for (const key of Object.keys(intents)) {
      rec[key] = { m: !!intents[key].muted, v: clamp(intents[key].volume) };
    }
    try {
      store.setItem(TAB_KEY, JSON.stringify(rec));
    } catch {
      /* quota/denied: the in-memory intent still holds for this page */
    }
  }

  const surfaceOf = (s) => shares[s] || s;

  function intentOf(surface) {
    const key = surfaceOf(surface);
    const it = intents[key] || (intents[key] = { muted: false, volume: 1 });
    return it;
  }

  // The single desired state for a surface, derived. Never stored.
  function want(surface) {
    const it = intentOf(surface);
    return {
      muted: !!(it.muted || policy.has(surface) || visibleNow() !== surface),
      volume: clamp(it.volume),
    };
  }

  function markWrite(el) {
    try {
      writes.set(el, { at: Date.now(), muted: !!el.muted, volume: Number(el.volume) });
    } catch {
      /* detached */
    }
  }

  // Is this element state the one WE just wrote? Shared by every reader of
  // `volumechange`; a write we made can never be mistaken for a user decision.
  function isOwnWrite(el, muted, volume) {
    const w = el && writes.get(el);
    if (!w || Date.now() - w.at > TTL) return false;
    if (w.muted !== !!muted) return false;
    return isNum(volume) ? Math.abs(w.volume - Number(volume)) <= VOL_EPS : true;
  }

  function emit() {
    for (const fn of listeners) {
      try {
        fn(visibleNow());
      } catch {
        /* a subscriber must never break the arbiter */
      }
    }
  }

  function notify() {
    emit();
  }

  // Apply the derived state to every registered surface, writing only diffs.
  function apply() {
    for (const name of Object.keys(writers)) {
      const w = writers[name];
      const target = want(name);
      if (w.kind === 'command') {
        const last = sent[name];
        if (last && last.muted === target.muted && Math.abs(last.volume - target.volume) <= VOL_EPS) continue;
        sent[name] = target;
        try {
          w.write(target);
        } catch {
          /* the frame can be gone mid-swap */
        }
        continue;
      }
      // Element surface: per-element diff, per-element attribution.
      let els;
      try {
        els = w.elements ? w.elements() : [];
      } catch {
        els = [];
      }
      for (const el of els) {
        if (!el || !el.isConnected) continue;
        try {
          if (!!el.muted !== target.muted) {
            el.muted = target.muted;
            markWrite(el);
          }
          if (isNum(el.volume) && Math.abs(Number(el.volume) - target.volume) > VOL_EPS) {
            el.volume = target.volume;
            markWrite(el);
          }
        } catch {
          /* a detached element mid-write */
        }
      }
    }
  }

  // A fresh frame/element replaces the old one: forget what was commanded to it
  // so the next apply() re-asserts instead of trusting a dead surface.
  function forget(surface) {
    delete sent[surface];
  }

  function register(surface, spec) {
    writers[surface] = Object.assign({ kind: 'command' }, spec);
    if (spec && spec.shares) shares[surface] = spec.shares;
    forget(surface);
    return KOAudio;
  }

  function registerNative(surface, spec) {
    writers[surface] = Object.assign({ kind: 'native' }, spec);
    if (spec && spec.shares) shares[surface] = spec.shares;
    installGestureReader();
    return KOAudio;
  }

  // The swap carries the user's sound. Owner rule 2026-11-09, verbatim:
  // "se antes tava desmutado > vai pra desmutado no player. e vice versa."
  // The incoming surface inherits the outgoing one's decision, so replacing the
  // player never invents a mute (and never invents sound either).
  function inheritState(from, to) {
    if (!from || !to || surfaceOf(from) === surfaceOf(to)) return;
    const src = intentOf(from);
    const dst = intentOf(to);
    if (dst.muted === !!src.muted && Math.abs(dst.volume - clamp(src.volume)) <= VOL_EPS) return;
    dst.muted = !!src.muted;
    dst.volume = clamp(src.volume);
    persistTab();
  }

  // The surface the extension's own layers show. Overridden by a claim.
  function setVisible(surface) {
    const next = surface || null;
    if (next === requested) return KOAudio;
    const prev = requested;
    requested = next;
    inheritState(prev, next);
    apply();
    notify();
    return KOAudio;
  }

  // A surface that covers the whole page (the ad path's clean player) owns the
  // sound while it is up: the page's own layers must not steal it back from
  // their 400 ms tick. claim(null) releases.
  function claim(surface) {
    const next = surface || null;
    if (next === claimed) return KOAudio;
    claimed = next;
    apply();
    notify();
    return KOAudio;
  }

  function setPolicy(surface, on) {
    const had = policy.has(surface);
    if (on) policy.add(surface);
    else policy.delete(surface);
    if (had !== !!on) apply();
    return KOAudio;
  }

  function setIntent(surface, patch, opts) {
    const it = intentOf(surface);
    const before = { muted: it.muted, volume: it.volume };
    if (patch && typeof patch.muted === 'boolean') it.muted = patch.muted;
    if (patch && isNum(patch.volume)) it.volume = clamp(patch.volume);
    const changed = before.muted !== it.muted || Math.abs(before.volume - it.volume) > 0.0001;
    if (changed && !(opts && opts.silent)) {
      apply();
      notify();
    }
    if (changed) persistTab();
    return KOAudio;
  }

  function onChange(fn) {
    if (typeof fn === 'function') listeners.add(fn);
    return KOAudio;
  }

  // A volumechange that we did not write is the ONLY signal carrying the user's
  // decision. Read it from the surface's main element only: Twitch fires the
  // same event from preview/PBP videos and from its own ad element, and none of
  // those are the user talking.
  // Has this tab ever seen a real user activation? Chrome's own autoplay mute
  // fires a volumechange without one; Twitch's volume button cannot.
  function userActive() {
    try {
      const nav = (typeof window !== 'undefined' && window.navigator) || (typeof navigator !== 'undefined' ? navigator : null);
      const ua = nav && nav.userActivation;
      if (ua && typeof ua.hasBeenActive === 'boolean') return ua.hasBeenActive;
    } catch {
      /* older engine: no signal */
    }
    return true; // no signal must not silence the feature: assume the user
  }

  function installGestureReader() {
    if (listening || typeof document === 'undefined') return;
    listening = true;
    document.addEventListener('volumechange', (ev) => {
      const el = ev && ev.target;
      if (!el || el.tagName !== 'VIDEO' || !el.isConnected) return;
      if (isOwnWrite(el, el.muted, el.volume)) return; // our own write echoing
      let owner = null;
      for (const name of Object.keys(writers)) {
        const w = writers[name];
        if (w.kind !== 'native' || typeof w.main !== 'function') continue;
        let main = null;
        try {
          main = w.main();
        } catch {
          main = null;
        }
        if (main && main === el) {
          owner = name;
          break;
        }
      }
      if (!owner) return; // not a surface's main element: not a user decision
      // A volumechange before the tab has seen ANY user activation cannot be a
      // human: it is Chrome silencing an autoplay. Chrome muted this way was
      // read as the user's own choice and persisted, so the next player to be
      // swapped in came up muted with nobody having asked (owner report
      // 2026-11-09). Record it as policy instead: the intent stays audible and
      // the first real gesture clears it.
      if (!userActive()) {
        // Machine-driven: a player that muted itself, or Chrome's autoplay
        // policy. Neither is the user's choice, so it must not become one; and
        // it must not silence the surface either, because the intent says the
        // user wants sound. Re-assert the derived state instead: the surface
        // goes back to what the user left it at.
        apply();
        return;
      }
      policy.delete(owner);
      const patch = { muted: !!el.muted, volume: Number(el.volume) };
      setIntent(owner, patch, { silent: true });
      const now = visibleNow();
      if (now && now !== owner) setIntent(now, patch, { silent: true });
      apply();
      notify();
    }, true);
  }

  const KOAudio = {
    // ---- state readers
    intent: (surface) => {
      const it = intentOf(surface);
      return { muted: !!it.muted, volume: clamp(it.volume) };
    },
    wanted: (surface) => want(surface),
    visible: () => visibleNow(),
    isOwnWrite,
    // ---- state writers
    setIntent,
    setVisible,
    claim,
    setPolicy,
    apply,
    forget,
    // ---- wiring
    register,
    registerNative,
    onChange,
  };

  restoreTab();

  try {
    Object.defineProperty(window, 'KOAudio', { value: KOAudio, enumerable: true });
  } catch {
    window.KOAudio = KOAudio;
  }
})();
