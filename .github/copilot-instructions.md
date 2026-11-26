# VOD.RIP — engineering principles

**VOD.RIP** is a Kick & Twitch downloader: Python/FastAPI backend, React/TypeScript frontend.

## Engineering Principles (user-mandated)

- **Do not preserve backward compatibility.** Remove obsolete paths instead of adding compatibility layers, fallbacks, or migrations.
- **Choose the simplest implementation that fully meets the current requirements.** Avoid speculative abstractions, configuration, and indirection.
- **Grow the system in layers.** Start from the smallest version that works end to end, and add each new capability on top of a product that already works. Never trade a working product for unfinished complexity.
- **Keep components modular and concerns clearly separated.**
- **Prefer established, well-maintained libraries** when they reduce overall complexity or improve reliability. Do not reimplement common functionality without a clear reason.
- **Lean on the dependencies already in the project** before writing your own implementation or adding packages. Do not assume a library lacks a capability without checking its documentation and types.
- **Make architectural decisions for the long term.** Do not accept a stopgap that only works for now and is meant to be replaced later.
- **Study how established products solve the problem before designing a solution.** Adopt their proven patterns and conventions rather than inventing an approach from scratch.

## Non-negotiables

Input validation, data-loss prevention, security, accessibility, and **running real verification before claiming done** (see `.cursor/rules/verify-before-ship.mdc`).

## How a claim about this repo is written (owner corrections, 2026-10 → 2026-11)

Two owner sentences keep recurring, and both are about the SAME two defects:

> "para de dar guess e tu vai testar tu mesmo essas coisas" (2026-11-07 16:18)
> "tu e incapaz de testar e fazer essa porra funcionar?" (2026-11-08 05:59)
> "nao e pra tu consertar os dois achados?" (2026-11-07 13:52)

- **A "done" carries the command and its exit code** (`py -3 scripts/suite-gate.py <slice>`, the gate script, the
  probe), or the words `[INFERENCE]`. "Should work now" is not a claim about this repo.
- **Two findings is two fixes, in the same pass.** When a measurement names siblings, closing one and reporting
  the class as handled is the defect the owner keeps reading back.
- **A ceiling on the AGENT'S OWN job is required; a cap on the OWNER'S pipeline is forbidden.** Both
  sentences are his and they are not in conflict: *"cap? tira todos os caps. pare de ser imbecil. nao e
  assim que se faz engenharia de software"* (2026-11-08T05:03Z) against *"e pra tu mandar otimizar, nao
  parar"* — a `watcher run --cpu N` Job Object around a build/scan/suite makes MY cost invisible to his
  interactive session, while a `--jobs 1` / readrate / thread cap that makes the PRODUCT do less work
  is the thing he refuses. The self-cage lives in `scripts/lib/cage.py`; a tool that walks a table calls
  `ensure_caged()` as its first statement.

- **One probe per question, not one probe per answer.** Every `py -3 -c` in this tree imports the backend
  (models, routes, the archive DB), so each is a real run of the product and the stutter DM counts them:
  measured 2026-11-16, `60 run(s) of this program from this directory in 60 min` was the MEASURING LANE,
  not the app. Ask all the questions in one script, print them together, and never loop a probe over a
  population the last probe already read. The lane that measures must not be the stutter.
- **Append a receipt section; never read-modify-write it.** `runs/TC-20261027-preview-3s.md` is a 23 000-line,
  1.35 MB file: a writer that reads it whole and rewrites it charges a full file read + write to the volume
  for every section, and it is the same volume the interactive work waits behind (`I: q_avg 9.09,
  395 ms/op` measured 2026-11-19 in the episode that named this lane). `with open(path, "a")` replaces the
  whole-file round trip; measured, a section append costs +1 816 bytes and no rewrite.
- **A probe's environment is part of its claim.** A shell that still exports `VODRIP_ARCHIVE_DB` (from an
  earlier test) sends every arm to that scratch file, so "temp data dir" is a lie and the numbers may be
  uncomparable. State the resolved `archive_db._db_path()` in the receipt when a measurement touches the
  archive, and set the variable explicitly, per arm, to a fresh file.
- **Re-check by SLICE, never by re-running the whole suite.** `scripts/suite-gate.py` runs every check under a
  declared CPU ceiling (20 % by default — `DEFAULT_CPU` at `scripts/suite-gate.py:53`, whose docstring argues
  for 20 over 12) and returns the child's exit code; six uncapped full-suite runs in one
  day put ~1.9 cores and 14.5 MB/s on the I: volume and the owner's interactive work waited behind it. A heavy
  job with no ceiling named in the command is a stutter in advance.
- **Correctness is `suite-gate`; budget is `metric-gate`.** `scripts/metric-gate.py --base-url <running app>`
  replays `scripts/metric-journeys.tsv` (every step carries a p95 ceiling and, where it matters, a `max_bytes`
  cap) and exits `0` only when every row is at or above the sample floor and under every ceiling, `2` on any
  breach, `3` when a declared step produced no sample, a row is under the floor, or the server is unreachable —
  so a missing row refuses instead of greening. The default window is 240 s because 20 samples per row is the
  smallest `n` where p95 is a percentile: measured 2026-11-25, the same settings read measured 1 028 ms at
  `n = 8` and 311 ms at `n = 27`. `--level-seconds 60 --min-samples 5` is smoke mode and its verdict is not a
  budget claim. A perf claim is a row in that file plus the printed number, because prose ceilings have been
  re-negotiated away every time the product got slower.
- **A pass on a surface the owner does not use is not a pass.** Measured 2026-11-08, three owner turns in nine
  minutes: *"tu e incapaz de testar e fazer essa porra funcionar? EU ACABEI DE ATUALIZAR O LOCALHOST (F5), FUI NUM
  CANAL, CLIQUEI NO PREVIEW, E ESSA PORRA TA CARREGANDO POR MUITOS SEGUNDOS"* (05:59) · *"ME FALA COMO QUE ESSE BUG
  SÓ ACONTECE QUANDO EU USO E QUANDO TU TESTA ESSA PORRA FUNCIONA?"* (06:03) · *"É PRA TU FECHAR OQ TU NAO
  CONSEGUI"* (06:33). Every preview/latency claim therefore names the SURFACE it was measured on — the owner's own
  Chrome tab (attached, `Target.attachToTarget`), the built UI at `:7897`, or a headless guest — **and** the
  number. A green arm in `scripts/verify-live-preview-3s.mjs` proves the guest path; it does not prove the tab he
  clicks. When the two disagree, the owner's report is the ground truth and the harness is the thing under
  suspicion.


### A reload is a 1.65 GB read, and a clip that never paints is not a slow clip (retro 2026-11-09)

Three dated owner turns, mined with `retro-scan.py` over this project (3 sessions, 313 owner
turns, 262 files in window):

> "tu e incapaz de testar e fazer essa porra funcionar? EU ACABEI DE ATUALIZAR O LOCALHOST (F5),
> FUI NUM CANAL, CLIQUEI NO PREVIEW, E ESSA PORRA TA CARREGANDO POR MUITOS SEGUNDOS."
> (2026-11-08T05:59Z)
> "ME FALA COMO QUE ESSE BUG SO ACONTECE QUANDO EU USO E QUANDO TU TESTA ESSA PORRA FUNCIONA?"
> (2026-11-08T06:03Z)
> "caralho irmao, tu vai fazer manual essa porra. loggando." (2026-11-08T06:08Z)

- **A preview claim is measured on the surface the owner uses.** An API body proving
  `playlist_ready` is not a frame: measured 2026-11-09, a Kick clip answers `POST
  /api/preview/session` in 97 ms with `playlist_ready` at 1 125 ms, and the URL card then shows a
  `<video>` whose `readyState` stays **0 for 40 s** — `master.m3u8` bound, no data, no error. The
  browser arm is the only one that can say "this plays"; the API arm says "this resolved".
- **The dev stack's reload is a 1.65 GB cost, not a dev nicety.** Every `/api/exit` reload
  respawns `archive_transcribe --once`, which re-reads 1 653.6 MB (torch + panns + parakeet)
  before its first inference. Measured today: 44 reloads in one session ≈ 72 GB of model
  re-reads, and the stutter DMs `dm-e3522e7f7ae5f8ae191e` / `dm-7aec7e8545f04240e29e` name that
  tree (29.5 → 140.6 MB/s). `scripts/dev-all.mjs` now uses a 4 s quiet window and an 8 s floor,
  and its `fire()` re-arms instead of dropping a late edit — a burst of saves costs ONE reload.
  A lane that edits `backend/**` while measuring is buying that bill.
