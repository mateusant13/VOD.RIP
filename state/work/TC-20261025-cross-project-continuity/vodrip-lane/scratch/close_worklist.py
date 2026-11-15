"""Close the lane worklist: r0 rows -> done rows + one status change row per id.

Generated from todo.r0.md rather than typed, so every `before` record is the exact
r0 serialization and no cell can drift from its change-log record. Append-only:
the r0 rows are replayed, never rewritten in place of their own history.
"""
import json
import sys
from pathlib import Path

LANE = Path(__file__).resolve().parents[1]
R0 = LANE / "todo.r0.md"
FINAL = LANE / "todo.md"
RECEIPT = ("state/work/TC-20261025-cross-project-continuity/vodrip-lane/receipt.md")
ACTOR = "vodrip-lane-task-resolver-continuation"

# Which receipt section proves each item. The anchor must name a real ATX heading.
ANCHOR = {
    "C-01": "skill-delivery-recorded-with-measured-digests",
    "C-02": "skill-delivery-recorded-with-measured-digests",
    "C-03": "skill-delivery-recorded-with-measured-digests",
    "C-04": "skill-delivery-recorded-with-measured-digests",
    "C-05": "skill-delivery-recorded-with-measured-digests",
    "C-06": "changed-paths-exact",
    "C-07": "changed-paths-exact",
    "C-08": "acceptance",
    "C-09": "acceptance",
    "C-10": "acceptance",
    "C-11": "observed-results",
    "C-12": "what-was-done",
    "C-13": "observed-results",
    "C-14": "acceptance",
    "C-15": "self-audit",
    "W-01": "what-was-done",
    "W-02": "what-was-done",
    "W-03": "acceptance",
    "W-04": "what-was-done",
    "T-01": "what-was-done",
    "T-02": "what-was-done",
    "T-03": "acceptance",
    "T-04": "what-was-done",
    "T-05": "self-audit",
}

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
assert len(rows) == 24, len(rows)

final_rows, changes = [], []
for index, (order, iid, title, status, receipt, parent, cond, note) in enumerate(rows, 1):
    assert status == "open" and receipt == "none" and note == "", (iid, status, receipt, note)
    anchor = ANCHOR[iid]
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
           json.dumps(after, sort_keys=True), order, order, anchor, ACTOR, RECEIPT))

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
