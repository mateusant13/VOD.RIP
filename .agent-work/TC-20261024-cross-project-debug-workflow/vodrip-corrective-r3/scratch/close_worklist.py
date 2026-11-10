"""Close the worklist: r0 rows -> done rows + one status change row per id.

Generated from todo.r0.md rather than typed, so every `before` record is the exact
r0 serialization and no cell drifts from its change-log record.
"""
import json
import sys
from pathlib import Path

LANE = Path(__file__).resolve().parents[1]
R0 = LANE / "todo.r0.md"
FINAL = LANE / "todo.md"
RECEIPT = (".agent-work/TC-20261024-cross-project-debug-workflow/"
           "vodrip-corrective-r3/receipt-r3.md")
ACTOR = "vodrip-corrective-r3"

ARG = sys.argv[1] if len(sys.argv) > 1 else ""
if len(ARG) != 64 or any(c not in "0123456789abcdef" for c in ARG):
    raise SystemExit("usage: close_worklist.py <64-lowercase-hex receipt sha256>")

text = R0.read_text(encoding="utf-8")
lines = text.splitlines()
wl = lines.index("## Worklist")
lg = next(i for i, l in enumerate(lines) if l.strip() == "## Change log" and i > wl)

head = lines[:wl + 1]
table = [l for l in lines[wl + 1:lg] if l.strip()]


def cells(line):
    parts = line.strip().split("|")
    if parts[0].strip() or parts[-1].strip():
        raise SystemExit("row does not start/end with a pipe: %r" % line)
    return [p.strip() for p in parts[1:-1]]


header = cells(table[0])
assert header == ["order", "id", "title", "status", "receipt", "parent_id",
                  "conditional", "note"], header
rows = [cells(l) for l in table[2:]]
assert len(rows) == 26, len(rows)

final_rows, changes = [], []
for index, (order, iid, title, status, receipt, parent, cond, note) in enumerate(rows, 1):
    assert status == "open" and receipt == "none" and note == "", (iid, status, receipt, note)
    anchor = iid.lower()
    ref = "%s#%s@sha256:%s" % (RECEIPT, anchor, ARG)
    before = {"id": iid, "title": title, "status": status, "receipt": receipt,
              "parent_id": parent, "conditional": cond == "true", "note": note}
    after = dict(before, status="done", receipt=ref)
    final_rows.append("| %s | %s | %s | done | %s | %s | %s |  |"
                      % (order, iid, title, ref, parent, cond))
    changes.append(
        "  - revision: r%d\n"
        "    item_id: %s\n"
        "    action: status\n"
        "    before: '%s'\n"
        "    after: '%s'\n"
        "    before_order: %s\n"
        "    after_order: %s\n"
        "    child_ids: []\n"
        "    reason: 'closed against the receipt; see its %s section'\n"
        "    actor: %s\n"
        "    approval_ref: none\n"
        "    evidence: '%s'\n"
        % (index, iid, json.dumps(before, sort_keys=True),
           json.dumps(after, sort_keys=True), order, order, iid, ACTOR, RECEIPT))

out = list(head)
out.append("| order | id | title | status | receipt | parent_id | conditional | note |")
out.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
out.extend(final_rows)
out.append("")
out.append("## Change log")
out.append("changes:")
for change in changes:
    out.extend(change.rstrip("\n").split("\n"))
out.append("")

FINAL.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")
print("wrote %s: %d rows, %d change rows" % (FINAL, len(final_rows), len(changes)))
