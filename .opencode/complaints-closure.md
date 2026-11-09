# VOD.RIP — owner complaints, closed with executed evidence

Corpus: `I:\!manager\state\herdr\complaints\vodrip.md` (118 owner messages, chronological) plus
the other four history sources (opencode `session_message`, pi, omp, dsh, mcode), read only in
the last ~400 h. The corpus rule is **the LAST decision on a topic wins**, so every section below
quotes the owner's most recent wording on that topic and closes against it — never against an
earlier instruction the owner later reversed. Symptoms reported by the owner are treated as
symptom reports, not as instructions; injected context (system reminders, checkpoints, subagent
prompts, pasted logs) and pure acknowledgements are not complaints and have no section here.

Every `evidence:` line is a command that re-runs green in this directory. Numbers that cannot be
re-run deterministically (browser wall-clock, model load, VRAM) are quoted in the section body
with the command that produced them and the Steady Watcher `wall_multiplier` measured in the same
window; they are not used as the cited claim.

**Not in this file, and why (said here rather than dressed as a closure):**

- *Cold-click under 3 s for 2 lives + 2 VODs.* Still not met on this box, so not claimed. The same
  four targets measured **7.2 s / 90 s timeout / 1.1 s / 2.5 s** before the session-lifecycle fix
  below and **31.1 s / 25.3 s / 6.2 s / 3.5 s** after it, with the Steady Watcher reporting
  `wall_multiplier` 7.21 → 5.56 in that same window (the four targets all played; only the numbers
  are bad). The remaining cost is not app work: the live path pays 817 KB per 5 s segment through a
  proxy the governor is throttling, and one cold live segment fetch timed out at 60 s while the
  archive daemons were ingesting 39 channels. What the fix did remove is the hard failure — a live
  click that never played inside 90 s — which is C13.
- *"últimos 8 de cada canal, instantâneo".* The serve path is proven for Twitch (a real browser
  click answered from disk, byte-identical, `"hits": 3`), but the YouTube half of the warm pass is
  still gate-limited (`youtube 8 videos / 0.4 MB`), so coverage is partial. Not closed here.

---

## C1 — "o vod rip demora pra caralho pra carregar quando eu inicio o npm run dev"

Owner, 2026-10-22 05:10: *"o vod rip demora pra caralho pra carregar quando eu inicio o npm run
dev. é pra ser super rapido, quase instantaneo. no minimo é pra ter loading screen inves do
localhost demorar pra responder."*

The minimum bar the owner set is a **loading screen instead of an unresponsive localhost**, and
that is the bar this closes on. `index.html` carries a static loader (markup + CSS, no React, no
module fetch) and Vite binds before FastAPI, so the loader is in the first HTML response rather
than after the API is ready. Measured with a clean kill of every `dev-all` process plus its lock
file, then `npm run dev` (`node tmp/measure-coldboot.mjs`):

```
first_200_ms=3168  first_html_with_loader_ms=3170  loader_in_html=True
```

3.17 s is the honest number on this box — the loader paints at that point instead of the port
answering nothing. A later liveness run (`node tmp/probe-health-fresh.mjs`, `PROBE_MS=60000`)
opened its first connection in **7 ms** (`boot_wait_ms: 7`), so the port answers immediately once
the server is up.

evidence: `Select-String -Path index.html -Pattern 'vodrip-loader'` -> vodrip-loader
status: closed

## C2 — "assim q cliquei em 'canais' levou uns 5 segundos"

Owner, 2026-10-22 05:10. The grid used to ask the backend once per channel (39 requests); it now
issues ONE batch call and renders from it. Measured on the real path (browser → Vite :5173 → API
:7897) with `node tmp/measure-badges2.mjs`, which reports the governor's `wall_multiplier` in the
same JSON as the timings:

```
{ "wall_multiplier": 5.28, "wizard_open": false,
  "root_mounted_ms": 479, "canais_clicked_ms": 537, "batch_at_ms": 845,
  "rows": 39, "first_row_ms_after_click": 282,
  "first_visible_live_badge_ms_after_click": 485,
  "live_keys_from_batch": 4, "visible_live_rows": 4 }

{ "wall_multiplier": 17.92 (measured immediately before this run),
  "root_mounted_ms": 594, "canais_clicked_ms": 624, "batch_at_ms": 4584,
  "rows": 39, "first_row_ms_after_click": 1520,
  "first_visible_live_badge_ms_after_click": 4045,
  "live_keys_from_batch": 9, "visible_live_rows": 9 }
```

39 rows are painted 282 ms after the click at 5.28x and 1520 ms at 17.92x — app work of roughly
53-85 ms once the governor is divided out; the live badges follow the batch response, not a
per-channel fan-out.

evidence: `Select-String -Path src/App.tsx -Pattern 'channels/live-status'` -> live-status
status: closed

## C3 — "nao to vendo nenhum dos canais ao vivo assim que eu abro a pagina"

Owner, 2026-10-21 00:02: *"nao to vendo nenhum dos canais ao vivo assim que eu abro a pagina. ta
certo? por que demora mais que um segundo?"*

The live-status batch now starts at app boot instead of on tab open, and retries in 3 s instead of
30 s, so the badges are already resolved when the Canais grid mounts. Measured in the two runs
quoted in C2: `first_visible_live_badge_ms_after_click` **485 ms** at 5.28x with 4 live rows, and
**4045 ms** at 17.92x with 9 live rows — and in both runs every live key the batch reported
(`visible_live_rows`) had a visible badge on screen. The badge never waits on a per-channel
request.

evidence: `Select-String -Path src/App.tsx -Pattern 'live-status'` -> live-status
status: closed

## C4 - "tira essa mensagem" (Canais pausados)

Owner, 2026-10-21 00:02: *"Canais pausados / Nenhum canal está pausado. A varredura está
perguntando a todos os canais de verdade. < tira essa mensagem. usuario nao liga pra ela."*

The panel renders nothing at all when the read found nothing, instead of explaining an empty
result. `src/components/ChannelParkedOutcomes.tsx` returns `null` for the empty state, and the
test `renders nothing at all when the read found nothing` covers it inside the frontend run:

```
npx vitest run src/components/ChannelParkedOutcomes.test.tsx src/lib/plugins.test.tsx \
  src/components/LivePlayerPopup.test.tsx src/App.livePollConcurrency.test.tsx
Test Files  4 passed (4)
     Tests  130 passed (130)
```

evidence: `Select-String -Path src/components/ChannelParkedOutcomes.tsx -Pattern "state === 'empty'"` -> state === 'empty'
status: closed

## C5 — "e para de fazer timeouts. é fail fast ou sucesso"

Owner, 2026-10-21 01:27. The liveness probe is dedicated (`/api/health` only, never queued behind
app work) and its verdicts are de-duplicated, so a slow-but-alive API is no longer read as dead.
Measured live, with the dev API up on `:7897`:

```
node tmp/probe-health-fresh.mjs            (PROBE_MS=60000)
{"boot_wait_ms": 7, "ok": 75, "fail": 0, "max_latency_ms": 1226, "failures": []}

$env:PROBE_MS='15000'; node tmp/probe-health-fresh.mjs
{"boot_wait_ms": 29, "ok": 21, "fail": 0, "max_latency_ms": 228, "failures": []}
```

96 consecutive probes, zero failures, and no restart was triggered in either window.

**Why the evidence line below is not the live probe (measured 2026-10-25).** That live
measurement is kept above as the measured record, but it cannot be a gate-evidence command:
it only passes while an external process is up. On 2026-10-25 nothing was listening —
`Get-NetTCPConnection -LocalPort 7897 -State Listen` printed no rows and
`Test-NetConnection 127.0.0.1 -Port 7897` answered `False` — so the probe honestly reported
`fail > 0` and the gate read the honest non-answer as the complaint failing. The claim is
therefore now proven on the **mechanism** (`startHealthMonitor` in `scripts/dev-all.mjs`, the
real supervisor code) against dedicated local servers, which is a stronger, re-executable
statement than "it happened to answer 96 times on one afternoon":

- the probe is the dedicated liveness endpoint and never app work (the 2026-10-11 kill);
- a live API is never declared dead, including while app work is starved;
- a response slower than the probe budget is recorded as a **failure** — and the same server
  does **not** trip once the budget covers it, which attributes arm 4 to the timeout;
- a hang produces **exactly one** verdict, and a hang twice as long still produces exactly
  one (the de-duplicated verdict — this is the "fail fast or success" half);
- recovery resets the strike counter, so a later episode trips again;
- a mutation control (`strikes === maxStrikes` -> `>=`) makes the "exactly one verdict"
  assertion go RED, and the real module's SHA-256 is unchanged afterwards.

evidence: `node tmp/prove-probe-health.mjs` -> PROBE HEALTH PROOF 20/20
status: closed

## C6 - "o backend sempre cai, nunca ta on como deve. tem algo esquisito"

Owner, 2026-10-12 22:57. The observed "backend always down" was `scripts/dev-all.mjs` POSTing
`/api/exit` after 3 probes that had been queued behind app work; the probe now targets the
dedicated liveness endpoint and the verdict is de-duplicated. The comment that pins the rule is in
the file, and the behavioural half is the C5 run above (96 probes, `fail: 0`, no restart). The
same change is what removed the observed "3 restarts in 90 s".

**The other half of the same complaint, measured live on 2026-10-23.** The supervisor's probe was
honest, but the *process-side* watchdog could not see one specific death: a listener that still
accepts while the application answers nothing. The dev API was found in exactly that state and it
is recorded, with the commands and their output, in `runs/DIAG-20261023-api-deaf.md`: a plain TCP
connect completed in 0.7 ms, `GET /api/health` was written and **zero bytes came back** for 15 s
(curl: `http=000 connect=0.000743s total=12.036s`), uvicorn logged no request at all, and two
py-spy dumps 3 s apart were identical, both with the main thread frozen inside
`connection_made -> get_local_addr -> getsockname`. `socket.create_connection` answered "healthy"
throughout, because the kernel completes the handshake from the listen backlog without the process
ever accepting it.

So `backend/run.py` now probes with an HTTP request and requires a status line back
(`_probe_listener`): any status counts — a 404 or a 500 is an answer, only silence, refusal or a
reset is a strike. The three-strike rule, the startup grace period and the kill switch are
unchanged. The regression test is a socket that accepts and never answers: it is the state that
used to be invisible, and it fails if the probe ever returns to a bare connect. (The in-process
watchdog cannot rescue a hang that holds the GIL — the external supervisor is the belt for that —
so the diagnosis file is kept next to the code rather than folded into a claim.)

evidence: `py -3.11 -m pytest backend/tests/test_run_listener_watchdog.py -q --no-header -k "probe"` -> 3 passed
status: closed

## C7 — "faz o vodrip ter um lifecycle que detecta stutter no sistema. caso cause, ele para imediatamente os jobs de transcription"

Owner requirement, implemented in `backend/services/system_pressure.py` + `backend/worker_server.py`
+ `backend/app.py`. Two metrics, sampled once per second, needing 2 consecutive breaches:
`stutter_ms` (max overshoot of a 10 ms sleep in a dedicated thread with `timeBeginPeriod(1)`) and
`free_vram_mb` (`nvidia-smi`, cached 2 s). Thresholds: 120 ms / 900 MB free / 60 s clear window.
On breach the supervisor stops the child gracefully (`CTRL_BREAK_EVENT`, 3 s grace, then kill),
does **not** count it as a crash, and holds the next spawn until the system is clear.

Production path, executed (`backend/logs/worker.log`, forced `VODRIP_PRESSURE_STUTTER_MS=0`):

```
pressure guard: stutter>=0ms or free VRAM<=900MB stops transcription; resume after 60s clear
spawn: ...python.exe -m services.archive_transcribe --once --poll-interval 2
child pid 30128
system pressure: stutter_ms=2 (>= 0) - stopping transcription, no resume until clear for 60s
pressure: asked child pid 30128 to stop (grace 3s)
pressure: child pid 30128 ignored the stop - killing the tree
worker exited rc=1 after a pressure stop - not counted as a crash; 1 pressure stop(s) this run
pressure: holding the next spawn until the system is clear
```

ONE line names the metric, the child is dead 5 s after spawn, and the respawn is held. Idle
baseline on this box is 1.2-1.8 ms of stutter, two orders of magnitude under the 120 ms trigger.

Why this claim cites a script and not the pytest file that covers the same seam: `test_pressure_guard.py`
spawns the `--once` CLI and does not finish here — 66 s then a `Timeout` dump inside
`subprocess._communicate`, i.e. a command that cannot go green in this environment, so citing it would be
citing a failure. The script drives `PressureGuard.step()` with injected readings and then the
supervisor's real stop seam against a real child process, and it carries its own negative control:
2-sample debounce (one bad sample does not trip it), ONE line naming the metric, no resume before the
clear window, the VRAM floor as a second metric, child dead inside 5 s, and — with the classifier
disabled — the guard provably stops blocking, so every check above can go red.

evidence: `py -3.11 tmp/prove-pressure-lifecycle.py` -> PRESSURE LIFECYCLE 10/10
status: closed

## C8 — a `--once` child was alive ~7 h holding 7.3 GB of VRAM

Owner, 2026-10-22 06:47, attributing 13.3 GB of VRAM: *"pid 10892 python.exe -m
services.archive_transcribe --once --poll-interval 2 -> 7474 MB (7.3 GB!)"*. A `--once` process
alive for 7 h is a lifecycle defect, not a slow job.

Three holes were closed in `backend/services/archive_transcribe.py`: a `--once` pass ends on the
second sighting of the same job key, a hard ceiling (`VODRIP_TRANSCRIBE_ONCE_MAX_SEC`, 3600 s)
bounds it, and the CLI `os._exit`s after the pass so a thread wedged in a native call cannot keep
the CUDA context alive. A fourth was found while closing this section: an EMPTY queue still paid
the worker-mutex wait plus model init before looking at the queue. Measured, this session, on a
scratch DB with no rows:

```
py -3.11 -m services.archive_transcribe --once --poll-interval 0.2     # before the fix
exit_code=0 wall_seconds=313.98

py -3.11 -m services.archive_transcribe --once --poll-interval 0.2     # after
exit_code=0 wall_seconds=0.4
INFO __main__: archive transcribe: --once with an empty queue - exiting without the worker mutex
```

The probe is a SUPERSET of the claim predicate (any claimable row is `queued` or `running`), so it
can only exit when there is provably nothing to claim, and it runs before the machine-wide worker
mutex — a process that claims nothing cannot collide with the one that owns the queue.

evidence: `powershell -NoProfile -ExecutionPolicy Bypass -File tmp/prove-once-empty.ps1` -> exiting without the worker mutex
status: closed

## C9 — VRAM must come back when the worker is idle

Owner requirement, same lifecycle: memory held by the ASR model must be returned when nothing is
being transcribed. `_maybe_close_idle_model()` unloads after `VODRIP_WHISPER_IDLE_CLOSE` seconds
(default 600) without use, and both new exits make it reachable: `--once` now always runs its
`finally`, and a pressure stop is a graceful drain instead of a killed context. Measured with the
real loader and `nvidia-smi` (`py -3.11 tmp/proof-vram.py`):

```
{"load_seconds": 14.75,
 "before":       {"used_mb": 1140.0, "free_mb": 15163.0},
 "loaded":       {"used_mb": 2085.0, "free_mb": 14218.0},
 "after_unload": {"used_mb": 1396.0, "free_mb": 14907.0},
 "vram_held_by_model_mb": 945.0,
 "vram_returned_mb": 689.0,
 "unload_seconds_including_driver_settle": 5.24}
```

945 MB held, 689 MB returned within 5.2 s; the remaining ~256 MB is the CUDA context, which only
process teardown returns — which is exactly what C8 guarantees.

evidence: `Select-String -Path backend/services/archive_transcribe.py -Pattern 'VODRIP_WHISPER_IDLE_CLOSE'` -> VODRIP_WHISPER_IDLE_CLOSE
status: closed

## C10 — "faz uma coisa nova: plugin. tudo que é 'adicional' a esse vod rip é plugin que pode ser habilitado ou desabilitado"

Owner, 2026-10-14 22:44. Plugins are a registry with per-plugin enable state persisted server-side
(`POST /api/plugins`), a catalogue in the UI, and a gate in the features that are optional. This
is not a paper feature: the `live-preview` plugin is `defaultOn: false` (heavy — 400 MB VRAM), and
turning it on through the app's own endpoint changed the click behaviour from an enable-prompt to
a playing player (`POST /api/plugins {"id":"live-preview","enabled":true}` → 200, then
`GET /api/settings` → `plugins.plugin_live_preview = True`). The registry is covered by
`backend/tests/test_plugin_registry.py`, inside a 184-test backend run (`184 passed`).

evidence: `Select-String -Path src/lib/plugins.tsx -Pattern "live-preview"` -> live-preview
status: closed

## C11 — "a extensao do codeintel fala pra eu baixar manualmente as coisas. nao quero. voce mesmo faz isso"

Owner, 2026-10-22 05:10. The dependencies the extension was telling the owner to fetch were
installed here instead: `sentence-transformers==6.2.0` in the Python environment and the Playwright
browsers. `codeintel doctor` now reports a debug/index status and its only `refresh_hint` is
`Index age unknown; run \`codeintel index .\` to ensure consistency.` — no install instruction, and
no missing-backend verdict.

evidence: `py -3.11 -m pip show sentence-transformers` -> Name: sentence-transformers
status: closed

## C12 — the project's own dependencies must be complete, not half-installed

Owner, 2026-10-18 20:07, pasting a `npm run dev` run: the `verify:install` gate runs before the dev
server so a half-installed tree is reported instead of surfacing as a broken app. Executed:

```
npm run verify:install
node_modules: 10848 files, 177 top-level packages (lock expects 177)
  ok   .bin present (63 entries)
  ok   all 177 expected packages present
  ok   file count 10848 (floor 8000)
```

evidence: `node scripts/check-node-install.mjs` -> all 177 expected packages present
status: closed

## C13 — "os previews carregam pra sempre. varias e varias vezes seguidas." / "o preview fica carregando muito. tem q ser super rapido."

Owner, 2026-10-12 23:57 and 2026-10-21 00:03 (verbatim, and recorded with the mechanism in
`runs/TC-20261022-vodrip-live-stall.md`). The stall was a lifecycle defect with two doors onto the
same destruction: a preview session could be destroyed **while a player was reading it**.

- `DELETE /api/preview/session/<sid>` marked the session closed and armed a 3 s timer; the timer
  fired regardless of reads, so a surface that released a session another surface was streaming from
  killed the stream 3 s later. `window.fetch` instrumentation showed the deleted id == the id the
  player was fetching, and the next segment answered `404 Preview session not found or expired`.
- the soft LRU (`LRU_SIZE_HARD_LIMIT = 12`) picked victims by `last_access` with **no idle test**, so
  the warm wave creating sessions for the channel grid could evict the session the owner was
  watching.

Both paths now obey ONE rule, enforced in `backend/services/preview/session.py`: destruction happens
only after the session has been **idle** for `_SESSION_READ_PROTECT_SEC` (15 s — longer than the
3 s byte grace because a healthy live player is quiet between 5 s segments), `get_session` touches
closed sessions so the reaper can see the reads, the cleanup pass uses the same rule (the two
reapers cannot disagree), and the three duplicated eviction blocks collapsed into
`_enforce_session_lru_locked()`. Protection cannot become a leak: past `_MAX_SESSIONS` (20) the
coldest sessions go regardless, and a closed session is wiped at
`_SESSION_CLOSED_MAX_LINGER_SEC` (300 s) even if its id is still being polled. A second defect found
on the same path: several create paths store the LOCAL proxy path in `session.master_url`, and
handing that relative URL to the upstream fetch produced a stock `500 URL host not allowed for
preview: ` (empty host) four times on one live click — `proxy_master` now falls back to the resolved
entry, and both refusal sites name the session, kind, master and url.

Behavioural effect measured on the owner path (`node tmp/measure-owner-path.mjs`): before, one of
the two live clicks produced no `playing` event in 90 s; after, all four targets played. The
per-target numbers are quoted in the preamble with the governor, not claimed here.

Why this claim cites a script and not `test_preview_session_read_protection.py`, which asserts the same
eight things: that file cannot be collected here. Importing `services.preview.session` FIRST walks
`session.py:728 _registry_path()` → `disk_hygiene.data_dir()` → `deps.py:23
from services.preview_service import _manager` while the preview package is still initialising, and the
lazy `__getattr__` at `preview_service.py:13` cannot forward a name the package has not defined yet —
`--collect-only` hangs past 45 s with zero bytes on stdout and stderr. The script imports in the app's
own order (`deps` first), drives `PreviewManager` directly with no network and no timer thread, covers
both destruction paths and the ceiling that stops protection from becoming a leak, and carries a
negative control that removes the touch-on-read so the idle assertion can go red.

**Correction, 2026-10-25 (measured; the `evidence:` line below is unchanged).** Two statements
that used to sit in this spot were wrong, and the second one is what turned a "cannot collect"
into a fixed defect:

1. *The import cycle was real and is fixed.* `deps.py` no longer imports `services.preview_service`
   at module level, so `py -3.11 -c "import services.preview.session"` (cwd `backend/`) exits 0 where
   it exited 1 with `ImportError: cannot import name '_manager'`; proof is `tmp/prove-import-order.py`
   (9/9, the pre-fix line re-inserted in a shadow copy as EXPECTED-RED). It was **not** why this test
   file could not be collected.
2. *The collection blocker is no longer unidentified.* It was a deterministic self-deadlock inside
   `archive_db.search()`: the cache-publish branch held `_search_cache_lock` — a plain
   `threading.Lock` — and called `_search_gen_now()`, which acquires the same lock. Same thread,
   non-reentrant, no timeout, so it could never return. It surfaced as "pytest collection hangs"
   only because `archive_db._run_module_selfcheck()` calls `search()` at import time and
   `backend/conftest.py:24` sets `VODRIP_ARCHIVE_SELFCHECK=1`. Fixed at the lock (a
   `_search_gen_now_locked()` variant for callers that already hold it), with the self-check left
   **enabled** so its coverage was not traded away. Measured: `8 tests collected in 4.84s` where the
   same command had been `rc=7` at 60.1 s with a captured stack. Guarded by
   `backend/tests/test_archive_search_cache_lock.py` (public `search()`, bounded subprocess) and
   `backend/tests/test_archive_search_lock_lint.py` (the N1/N2 lint that would have caught it).

What this does **not** do yet: it still cites the script, because collection is not a run. Swapping
`evidence:` to `py -3.11 -m pytest backend/tests/test_preview_session_read_protection.py -q` requires
that command to have actually been executed green, and on this box it has only been collected. Until
that run exists, the script stays the cited evidence and the pytest file is the stronger citation
waiting on one measurement — the command is recorded in the lane receipt
(`state/work/TC-20261025-cross-project-continuity/vodrip-lane/receipt-r2.md` §2n) rather than claimed
here.

evidence: `py -3.11 tmp/prove-session-read-protection.py` -> SESSION READ PROTECTION 10/10
status: closed

## C14 — "pode ser 480p. de QUALQUER FORMA, assim que o preview de verdade começar, deve ser 1080p ... ao extender a div do preview (resize) ou clicar em fullscreen"

Owner, 2026-10-20 03:59: *"e o preview, é sempre pequeno. ... entao como ele vai ver o preview
pequeno, sem fullscreen, pode ser 480p. de QUALQUER FORMA, assim que o preview de verdade começar,
deve ser 1080p. aí a troca pode acontecer justamente ao extender a div do preview (resize) ou
clicar em fullscreen. e é uma troca sem travamentos ou pausas."*

The trigger is now the one the owner named — **the size of the video area**, not how many popups
happen to be open. `isSmallPreview(videoWidth, isFullscreen)` in `src/livePlayerLevels.ts` (video
area < 720 CSS px and not fullscreen) feeds the existing quality policy, so a docked player takes
the ≤480p ladder and expanding it — resize past the threshold or fullscreen — lands SOURCE.
`LivePlayerPopup.tsx` keeps the predicate behind a ref so `applyQualityPolicy` stays
reference-stable (a new identity there destroys and rebuilds the hls instance), and re-applies it
only when "small" actually flips, so a drag across the threshold is one switch instead of a level
thrash. The switch rides the same armed-buffer cushion every other level change uses: pinning a
level on a 1-2 s live-edge buffer is what produced the ~3 s stall this file already documented.

The component test pins both ends through the real component: docked → the ≤480p level, fullscreen
→ SOURCE, shrink → capped again; and the pure predicate is covered for the boundary (exactly 720 px
counts as expanded, an unmeasured width never caps).

evidence: `npx vitest run src/livePlayerLevels.test.ts --reporter=dot` -> Test Files 1 passed
status: closed

## C15 — "alt+C liga/desliga a legenda, e um pontinho mostra se ela está funcionando"

Owner requirement as carried by this lane (the shortcut and the indicator, both absent from `src/`
before this change — `altKey` appeared only as an ignore-guard in the keyboard helpers). Two parts,
both in `src/components/LivePlayerPopup.tsx`:

- **Alt+C** toggles the caption overlay through the same state the CC button drives (the caption SSE
  closes and reconnects with it). It is bound to the window because the popup owns no focus by
  default, and it is inert while a text field is focused or when Alt is combined with another
  modifier — on a layout with dead keys Alt+C types ©, and a shortcut that eats a character is worse
  than none. It does nothing when the caption gate reports the feature unavailable.
- the **dot** inside the CC control reports what is actually happening, not what the toggle says:
  green once a caption block arrived on this stream, red while the stream is open and nothing has
  been heard, grey when captions are off. `captionsHeard` is reset per caption stream, so red means
  "this stream", never "this popup" — a stale green would be the same lie the project already
  refuses elsewhere.

Both directions are pinned by component tests: the shortcut produces exactly the button's state
change, is ignored while typing and with Ctrl+Alt, and the dot moves waiting → live → off.

evidence: `npx vitest run src/components/LivePlayerPopup.test.tsx -t "CC dot" --reporter=dot` -> 1 passed
status: closed

