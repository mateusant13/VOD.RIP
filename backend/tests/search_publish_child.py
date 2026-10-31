"""Subprocess child for the `search()` cache-publish regression.

This is the *real* public entry point, not a copy of its logic: `archive_db.search()`
is loaded from `ARCHIVE_DB_SRC` and called. The two collaborators that would need a
database are stubbed, so the probe costs milliseconds and never touches SQLite or the
live archive:

  * `_db_path`         -> a fixture string (the cache key only needs something hashable)
  * `_search_uncached` -> [] (an empty hit list still takes the publish branch, because
                          `len(hits) <= _SEARCH_CACHE_MAX_HITS` is 0 <= 400)

That is the whole point: the defect is the LOCK NESTING in the publish branch, so the
publish branch is what gets executed. On the pre-fix module, `search()` holds
`_search_cache_lock` and then re-acquires it through `_search_gen_now()`, which is a
plain `threading.Lock` - so the call never returns and the parent's timeout is the
verdict. On the fixed module it returns immediately.

`ARCHIVE_DB_SRC` is what lets the same child run against a mutant copy (see
`tmp/prove-search-lock-guard.py`) without touching the production file.

Environment:
  ARCHIVE_DB_BACKEND  path of the `backend/` directory (for `import services`)
  ARCHIVE_DB_SRC      path of the archive_db.py to load

Output: a single `SEARCH_OK <hits> <seconds>` line on success, and nothing on a hang -
so "no marker" is unambiguous rather than a guess. The parent bounds the process.
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import sys
import time


def main() -> int:
    backend = pathlib.Path(os.environ["ARCHIVE_DB_BACKEND"]).resolve()
    src = pathlib.Path(os.environ["ARCHIVE_DB_SRC"]).resolve()

    # The self-check is a separate concern with its own coverage; this probe isolates the
    # publish path, so the module must not pay the DB-backed self-check on import.
    os.environ["VODRIP_ARCHIVE_SELFCHECK"] = "0"

    sys.path.insert(0, str(backend))
    import services  # noqa: F401  - the package only, so `services.*` imports resolve

    # Load exactly this file as `services.archive_db` (production path or a mutant copy).
    spec = importlib.util.spec_from_file_location("services.archive_db", src)
    if spec is None or spec.loader is None:
        print("CHILD-FAIL cannot load %s" % src, file=sys.stderr)
        return 2
    mod = importlib.util.module_from_spec(spec)
    sys.modules["services.archive_db"] = mod
    spec.loader.exec_module(mod)

    mod._db_path = lambda: pathlib.Path("fixture-archive.db")
    mod._search_uncached = lambda *a, **k: []

    t0 = time.monotonic()
    hits = mod.search("needle")
    elapsed = time.monotonic() - t0
    print("SEARCH_OK %d %.3f" % (len(hits), elapsed), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
