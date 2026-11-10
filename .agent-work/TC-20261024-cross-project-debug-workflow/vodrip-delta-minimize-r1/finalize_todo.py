#!/usr/bin/env python3
"""Generate the returned TODO from immutable r0 plus one status change per item.

Idempotent by construction: it always starts from todo.r0.md, so refreshing the
receipt digest is `py -3 finalize_todo.py` and nothing else. The receipt digest is
read from receipt.md at run time, so it is never transcribed by hand.
"""

import hashlib
import json
import pathlib
import re
import sys

LANE = pathlib.Path(__file__).resolve().parent
REPO = LANE.parents[2]
R0 = LANE / "todo.r0.md"
FINAL = LANE / "todo.md"
RECEIPT = LANE / "receipt.md"
ACTOR = "vodrip-delta-minimize-r1"

REASON = "item settled; evidence executed and recorded in receipt.md"


def cells(line):
    s = line.strip()
    assert s.startswith("|") and s.endswith("|"), line
    return [c.strip() for c in s[1:-1].split("|")]


def item(rid, title, status, receipt, parent, conditional, note, order):
    return {"id": rid, "title": title, "status": status, "receipt": receipt,
            "parent_id": parent, "conditional": conditional, "note": note}


def dump(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def main() -> int:
    digest = hashlib.sha256(RECEIPT.read_bytes()).hexdigest()
    rel = RECEIPT.relative_to(REPO).as_posix()

    text = R0.read_text(encoding="utf-8")
    lines = text.split("\n")

    try:
        start = lines.index("## Worklist")
        log = lines.index("## Change log", start)
    except ValueError:
        print("GEN-ERROR: r0 is missing ## Worklist / ## Change log", file=sys.stderr)
        return 2

    out = lines[: start + 1]
    table, rows = [], []
    for line in lines[start + 1:log]:
        if line.strip().startswith("|"):
            table.append(line)
    assert len(table) == 26, "expected header + separator + 24 rows, got %d" % len(table)

    out.append(table[0])   # header
    out.append(table[1])   # separator
    for line in table[2:]:
        order_s, rid, title, status, receipt, parent, conditional, note = cells(line)
        assert status == "open" and receipt == "none", (rid, status, receipt)
        anchor = rid.lower()
        ref = "%s#%s@sha256:%s" % (rel, anchor, digest)
        new_receipt = ref
        out.append("| %s | %s | %s | %s | %s | %s | %s | %s |"
                   % (order_s, rid, title, "done", new_receipt, parent, conditional, note))
        rows.append((int(order_s), rid, title, parent, conditional, note))

    out.append("")
    out.append("## Change log")
    out.append("changes:")
    for n, (order, rid, title, parent, conditional, note) in enumerate(rows, start=1):
        before = item(rid, title, "open", "none", parent, conditional == "true", note, order)
        after = item(rid, title, "done", "%s#%s@sha256:%s" % (rel, rid.lower(), digest),
                     parent, conditional == "true", note, order)
        out.extend([
            "- revision: r%d" % n,
            "  item_id: %s" % rid,
            "  action: status",
            "  before: %s" % dump(before),
            "  after: %s" % dump(after),
            "  before_order: %d" % order,
            "  after_order: %d" % order,
            "  child_ids: []",
            "  reason: '%s'" % REASON,
            "  actor: %s" % ACTOR,
            "  approval_ref: none",
            "  evidence: none",
        ])

    FINAL.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")
    print("todo.md rows=%d digest=%s" % (len(rows), digest))
    return 0


if __name__ == "__main__":
    sys.exit(main())
