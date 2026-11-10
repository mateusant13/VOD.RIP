"""Append-only worklist transition generator for vodrip-corrective-r4.

Rewrites the Worklist rows and appends one `status` change-log row per required id.
Usage: py -3 transition.py <receipt_sha256> <first_revision>
"""
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
LANE = ".agent-work/TC-20261024-cross-project-debug-workflow/vodrip-corrective-r4"
TODO = ROOT / LANE / "todo.md"
RECEIPT = f"{LANE}/receipt-r4.md"

digest = sys.argv[1]
first_rev = int(sys.argv[2])
assert re.fullmatch(r"[0-9a-f]{64}", digest), digest

text = TODO.read_text(encoding="utf-8")
lines = text.split("\n")

row_re = re.compile(
    r"^\| (\d+) \| ([CWT]-\d\d) \| (.+?) \| (\w+) \| (.+?) \| (\w+) \| (true|false) \| (.*?) \|$")
header_index = next(i for i, ln in enumerate(lines) if ln.startswith("| order | id | title |"))
start = header_index + 2

records = []
out = []
i = 0
while i < len(lines):
    m = row_re.match(lines[i])
    if m and i >= start:
        order, iid, title, status, receipt, parent, cond, note = m.groups()
        anchor = iid.lower()
        new_receipt = f"{RECEIPT}#{anchor}@sha256:{digest}"
        before = {"conditional": cond == "true", "id": iid, "note": note,
                  "parent_id": parent, "receipt": receipt, "status": status,
                  "title": title}
        after = dict(before)
        after["status"] = "done"
        after["receipt"] = new_receipt
        records.append((order, iid, title, parent, cond, before, after))
        out.append(f"| {order} | {iid} | {title} | done | {new_receipt} | {parent} | {cond} | {note} |")
    else:
        out.append(lines[i])
    i += 1

assert len(records) == 27, len(records)

# Append to the existing block sequence (pass 1 starts from "changes: []").
ci = next(i for i, ln in enumerate(out)
          if ln.strip() in ("changes: []", "changes:"))
rows = []
for n, (order, iid, title, parent, cond, before, after) in enumerate(records):
    rev = first_rev + n
    rows += [
        f"  - revision: r{rev}",
        f"    item_id: {iid}",
        "    action: status",
        f"    before: '{json.dumps(before, sort_keys=True)}'",
        f"    after: '{json.dumps(after, sort_keys=True)}'",
        f"    before_order: {order}",
        f"    after_order: {order}",
        "    child_ids: []",
        "    reason: 'status: settled by receipt-r4.md'",
        "    actor: vodrip-corrective-r4",
        "    approval_ref: none",
        f"    evidence: {RECEIPT}",
    ]
if out[ci].strip() == "changes: []":
    out[ci:ci + 1] = ["changes:"] + rows
else:
    insert_at = ci + 1
    while insert_at < len(out) and out[insert_at].startswith(("  - ", "    ")):
        insert_at += 1
    out[insert_at:insert_at] = rows

TODO.write_text("\n".join(out), encoding="utf-8", newline="\n")
print("rows", len(records), "revisions r%d..r%d" % (first_rev, first_rev + 26))
print("todo_sha256", hashlib.sha256(TODO.read_bytes()).hexdigest())
