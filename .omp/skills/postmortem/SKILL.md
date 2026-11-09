---
name: postmortem
description: Adapter — the canonical postmortem skill for VOD.RIP lives at .agents/skills/postmortem/SKILL.md. Use postmortems only after the failure is contained or a meaningful near miss is understood; active diagnosis stays in BUG-HUNT.
---

# Postmortem — adapter

This file exists only because `.omp/skills/` is this repo's older local skill
directory (`steady-watcher` lives here too). **Do not add content here.**

The canonical skill is `.agents/skills/postmortem/SKILL.md`, which is the path
OpenCode Go discovers. It carries the workflow, the minimize/replay procedure,
the receipt template and the repo traps.

- Active failure → **BUG-HUNT** (`runs/DIAG-*.md`, `runs/TC-*.md`). No postmortem yet.
- Contained, resolved, or a meaningful near miss → read
  `.agents/skills/postmortem/SKILL.md` and write `runs/PM-YYYYMMDD-<slug>.md`.
