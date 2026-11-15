# Friction ledger

One entry per thing that made the work harder than it needed to be.


## 2026-10-26 — /goal told lanes to run tooling that only exists in the manager repo

**What happened.** The /goal protocol's STEP 0 command is

```
powershell -NoProfile -ExecutionPolicy Bypass -Command "& 'scripts\goal.ps1' set '...' -DoneWhen @(...) -Dir '<project dir>'"
```

and the gate is `node tools\goal-loop.mjs --dry --once --strict`. Both files live only in
`I:\!manager`. In a project directory the first command fails with "Cannot find scripts\goal.ps1" and
the second with "Cannot find module ...\tools\goal-loop.mjs". A lane that cannot run the registration
either skips it (and the loop has nothing to re-prompt) or hard-codes the manager path and risks writing
its goal into the wrong tree.

**Cost.** One round of "is goal mode even working?" and a hand-built registration through the absolute
manager path before the adapters existed.

**Fix shipped.** `scripts/goal.ps1` and `tools/goal-loop.mjs` in this repo, both delegating to the
single canonical implementation (the loop must import the manager copy, because it derives ROOT from its
own location). Verified from the project directory: `status` exit 0, gate exit 0, lane visible as
odrip wJ:p4.

## 2026-10-26 — a higher-integrity process is unreachable from a medium-integrity agent, and the error is only "Acesso negado"

**What happened.** The owner's Vite was started from an elevated terminal. `taskkill /F /PID 31700`
returns `Acesso negado`; `dev-all --kill` inherits the same refusal, so a stale dev server survived
for hours holding `:5173` with an old config while the lane reported "I cannot kill it".

**Cost.** Two API restarts that still reused the stale Vite, and a documented caveat that the boot-gate
fix "is not live until the owner closes that terminal".

**Fix shipped.** `VodripAgentKill` + broker + client + verifier (§2 of the receipt). Proven RED then
GREEN on the real process.

## 2026-10-26 — a "gate" that exits 0 without judging anything

**What happened.** The first version of `verify-live-preview-3s.mjs` filtered results on
`value !== null`; arms that produced **no media at all** were excluded instead of failed, and the
script exited **0** while two live previews had never played.

**Cost.** One run that looked green and meant nothing.

**Fix shipped.** `attempted` decides the verdict; NO MEDIA is a FAILURE. Re-run exits 1.

## F-20261026-04 — I edited backend/app.py while the tree was already dirty

- **What happened:** I added a 3-line `from services import http_opener` import to `backend/app.py`
  (for the shared-TLS fix) while the file already carried 5 uncommitted hunks from another lane.
  The manager's later ruling measured the file as dirty (mtime frozen, author not live) and asked for
  patch artifacts instead of collided edits.
- **Why it matters:** a collided edit is lost work for both lanes, and it made my hunk indistinguishable
  from the orphaned lane's work until I disclosed it.
- **What I did about it:** disclosed the exact hunk (`@@ -5,7 +5,13 @@`, worktree app.py sha
  `17184254…B070`) in the manager DM and in receipt section 8, and re-emitted it as its own patch
  (`runs/patches/TC-20261026-app-py-shared-tls-import.patch`, sha `99764320…4DF1`) so it survives any
  cleanup. The STARTUP_SYNC_WARM change was delivered as a patch only (7 hunks, `git apply --check`
  clean on pristine HEAD) and was NOT applied.
- **Rule going forward:** before editing a shared file, check `git diff -- <path>`; if it is dirty,
  deliver a patch artifact under `runs/patches/` and let the manager sequence the write.

## 2026-10-26 - a done_when that looks correct fails on an LF-only file

**What happened.** The /goal handshake bound its falsifier to indstr /X /C:ready 
uns\TC-2026-10-26-ready-handshake.md. The receipt was written by a tool that emits LF, so indstr
listed the line with /N but /X (exact line) exited **1** - exact-line matching assumes CRLF record
terminators. A done_when can be right and still be broken by the line endings of the artifact it reads.

**Cost.** One red/green cycle spent on the oracle instead of the goal; and a false "the receipt is
missing" reading, since indstr with /N found the line in the same file.

**Fix shipped.** Normalise the artifact to CRLF (same text, 
 records) before relying on
indstr /X; re-verified indstr /X /C:ready <file> prints eady and exits 0. Rule going forward:
a done_when that greps a file must name the line-ending assumption, or use a grep that does not care.

## 2026-10-26 - a regex that counted 0 of 82 real restarts, and would have certified everything

**What happened.** countSupervisorRestarts matched - restarting in . The supervisor log's separator is
an **EM DASH** (API silent on :7897 for 60s — restarting in 3s), so the counter returned 0 for every
window. Every rep would have been stamped supervisor_restarts=0, valid=true - a green that cannot go
red, on the exact field that exists to stop corrupted reps from counting.

**Cost.** One red arm in 	mp/prove-supervisor-restarts.mjs (the positive arm demanding exactly 1 for a
known restart). Without that arm the defect shipped silently.

**Fix shipped.** Regex accepts [-—–]; proof is 9/9 with the naive no-window counter as the red arm.

## 2026-10-26 - Node's default keep-alive agent made a CLOSED port read as BUSY

**What happened.** The first probeApi used http.get(url, cb). On Node 24 the global agent keeps
sockets alive, so a probe could be handed a pooled socket to a server that had already closed; the
request errored *after* connect and the classifier reported usy for a dead port. The self-check's
"refused must be dead" arm caught it (usy !== dead).

**Cost.** One debug cycle.

**Fix shipped.** gent: false - one socket per probe - with the reason in a comment, because "why
does a liveness probe disable keep-alive" is not obvious later.

## 2026-10-26 - an existing proof encoded the defect it was protecting

**What happened.** 	mp/prove-probe-health.mjs asserted *"a server slower than the probe timeout trips
the monitor (a timeout is a failure)"*. That is precisely the behaviour that killed a live API 82 times
in 7 hours. After the classifier change the file went 12/20 and looked like a regression.

**Cost.** A full rewrite of arms 4-8 plus a new dead arm, instead of a quick fix.

**Rule going forward:** when a proof fails after a contract change, first ask whether the proof pinned
the behaviour that was wrong. Green-over-the-old-contract is not evidence for the new one.
