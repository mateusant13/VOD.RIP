# Instrumentation protocol — what VOD.RIP adopts, and what it does not

Derived from the Sotto observability/debugging protocols (2026-10-23). The rule that carries over is
one line: **a claim without an instrument and a date is an opinion with a shelf life.** Everything
below exists because that failure has already happened in *this* repo, not because it happened there.

Read this before adding a claim to `.opencode/complaints-closure.md`, before quoting a number to the
owner, and before trusting a green.

---

## 1. The three instruments added here

| tool | what it is for | why it exists |
|---|---|---|
| `scripts/facts.mjs` | prints the numbers with the instrument that produced each one, or `unavailable` | numbers were being quoted from memory. A stale number is worse than no number: the archive-DB orphan incident built a whole backlog plan on a file that was not the live archive |
| `scripts/verify-closures.ps1` | drops the gate cache, re-executes every claim, prints a receipt binding the verdict to HEAD + worktree fingerprint | the gate caches on the **SHA of the closure file**, so editing the code a claim describes (today: `backend/run.py`, the subject of C6) does **not** invalidate the green. That is a green describing a tree that no longer exists |
| `tmp/watch-api-silence.py` | polls `/api/health`, and on silence writes a py-spy dump of every thread to `runs/api-silence-stacks.log` | the 2026-10-23 deaf state was diagnosed by hand, minutes after the fact. The next one is captured at the moment it happens |

`backend/run.py`'s listener watchdog was the same class of bug in code form: it probed with a bare TCP
connect, which the kernel completes from the listen backlog, so "accepts but never answers" read as
healthy. It now requires an HTTP status line back (`_probe_listener`).

## 2. Protocol-by-protocol: adopted, already present, or not applicable

| Sotto protocol | here | note |
|---|---|---|
| BUG-HUNT 11 steps | **partly adopted** | `runs/TC-*.md` and `runs/DIAG-*.md` carry expected/observed, the mechanism, and the falsifier. What is missing is the ledger (below) |
| bug ledger with states + `FIXED, NOT VERIFIED` | **not adopted** | the closure gate already refuses a claim whose cited command does not re-run green. A second state machine would be a second source of truth about the same fact |
| coverage by invocator | **adopted in spirit** | the reproach is real: `test_preview_session_read_protection.py` pins the invariant for DELETE, the cleanup pass and the LRU, not just for the one path that broke. A seam inventory (a table of invocators per module) is not built here yet |
| negative arm executed, always | **adopted** | every test added today has a negative control that must fail on regression — the deaf-listener probe test fails if the probe returns to a connect, the 480p test fails if the size rule is dropped, the Alt+C tests fail if the shortcut is added to a text field |
| skipped ≠ passed | **adopted** | `closure-gate.mjs` distinguishes re-ran / failed / `CACHED GREEN`; the receipt above prints "0 claim(s) re-ran OK" for a PAUSED run instead of a verdict word. A cached green is never quoted as proof |
| profiler as a first-class tool | **adopted** | `py-spy dump` is what named the 2026-10-23 hang (`connection_made -> get_local_addr -> getsockname`). `watch-api-silence.py` automates it |
| declare what is NOT measured | **already present** | the closure record has a "not in this file" preamble; section 4 below is the equivalent for this document |
| content-keyed step cache | **not applicable** | no battery of 115 steps here; the equivalent (the closure gate's cache) is exactly the thing §1 exists to distrust |
| incident capsule + recurrence-watch | **partly adopted** | `runs/DIAG-20261023-api-deaf.md` is the capsule. The recurrence-watch has an instrument (`watch-api-silence.py`) and is armed only when someone starts it — it is not a daemon |
| tooling intent (`# BLOCKS:` / `# NO-BUG:`) | **not adopted** | this repo's tools live in `tmp/` and are disposable by design; a declaration gate would tax the thing that is cheapest to throw away |

## 3. `fewer trips to memory` — the three readings, applied here

### 3.1 Fewer trips to the human memory (the owner's and the lane's)

Already in place: evidence lines that are executed, not quoted; `runs/` capsules. Added today:
`scripts/facts.mjs`. What is still missing is the rule that a **numeric claim must carry its date** —
the closure record does this for browser numbers (governor quoted beside them) but not for every number.

### 3.2 Fewer trips to the process memory (RAM)

Measured on this box, 2026-10-23/24 (`scripts/facts.mjs`):

| fact | value | instrument |
|---|---|---|
| `/api/settings` payload | **3,254,269 B**, of which `saved_channels` is 3,252,184 B (**100 %**) | `GET /api/settings` |
| worst single channel | 366 KB (`clipVideos` 286 KB + `vodVideos` 80 KB) | same payload, per-field |
| `JSON.parse` / `JSON.stringify` of that blob | 7.8 ms / 11.5 ms **on an unclamped CPU** | `node` benchmark of the captured body |
| the same blob's path | SQLite/JSON → Python dict → bytes → Node proxy buffer → `JSON.parse` → Zustand → `JSON.stringify` → **localStorage** (`channelUtils.ts:972`) → parsed again at next boot | code + timing |
| boot fetch through the Vite proxy | **12.7 s** observed in the page, **0.45 s** direct | `probe-cold-click.mjs` vs `curl` |
| same segment, two paths | **382 ms** backend-direct vs **4,792 ms** through the Vite proxy, governor rate 16.52 % | `probe-live-session.py` vs the browser's Resource Timing |

That is the shape of "fewer trips": the same 3.2 MB is copied six times, and every media request pays a
proxy hop that costs an order of magnitude more than the backend's own work. The candidate fixes, in
measured order of leverage: stop shipping the per-channel video caches in `/api/settings`; dedupe the
three identical `POST /api/preview/live` per click; keep preview media off the dev proxy; window the
2,759-line Twitch DVR playlist (797 KB, rewritten line-by-line with one `urlparse` per line, every ~5 s).

### 3.3 Fewer trips to disk

Not measured here yet: which of the preview start cost is disk (thumbnail/metadata reads) versus
network. The harness exists (`tmp/probe-cold-click.mjs` reports per-request timing and bytes); nobody
has separated the two.

## 4. What this document does NOT establish

- **The cause of the intermittent >12 s liveness stall** is not attributed. Two episodes were observed
  (a 12 s+ silence, then a 2 s miss), then four quiet minutes. The stack capture tool exists; the
  attribution does not.
- **Cold click is not < 3 s.** Measured: 17.7 s with the boot storm, 7.5 s on an idle backend
  (POST 385-449 ms, master 119 ms, variant 1,812 ms, first segment 4,792 ms). The three fixes above are
  candidates with measurements behind them, not a result.
- **Proxy bypass is not proven** to help end-to-end; only the two per-request numbers above are.
- **`goal.ps1 complete` cannot succeed** while `PAUSED.json` lists this directory. The gate is green
  (15/15 re-executed on 2026-10-23); the pause is manager-owned.
- **A green from the closure gate can be stale** — that is the hazard `scripts/verify-closures.ps1`
  exists to remove, and it is why a cached verdict is never quoted here as proof.
