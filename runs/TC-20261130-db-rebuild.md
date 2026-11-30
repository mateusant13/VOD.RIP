# TC-20261130-db-rebuild — archive.db layout measurement + rebuild CLI

## Scope
Owner p0: the deleted `H:\VOD.RIP-data\archive.db` must be rebuildable "de forma
mais otimizada, com melhor compressão e fácil acesso", with modern techniques
researched first. This slice lands the measured decision and the tool; it does
NOT recreate live data (the main file was deleted by the owner; WAL alone cannot
rebuild a SQLite main file; orphans are owner-decided).

## Ground truth measured before any edit
- `H:/VOD.RIP-data/archive.db` MISSING; `-wal` 127,596,432 B; `-shm` 32,768 B.
- `C:/VOD.RIP-data/archive.db` 366,202,880 B, growing (worker holds
  `VODRIP_ARCHIVE_DB=C:\VOD.RIP-data\archive.db`); `G:` orphan 15,216,640 B.
- `%APPDATA%\VOD.RIP\settings.json` `data_dir=''` again → auto tier picked C:.
- `pyarrow 25.0.0`, `sqlite3` SQLite 3.43.1, zlib 1.3.1 installed; duckdb,
  polars, zstandard, lancedb, hnswlib, sqlite-vec absent.

## Research (ModernDbResearch, read-only, sources in agent://ModernDbResearch)
51 production callers import `archive_db`; FTS5 external-content tables already
avoid duplicate text. `detail=column/none` is 54.2%/82.0% smaller but removes
phrase/NEAR queries the repo uses (`backend/services/archive_db.py:8792,12519`). sqlite-zstd
replaces tables with views and breaks `sqlite3_changes()`. DuckDB FTS has no
`fts5vocab` equivalent. ATTACH/sharding has no compression benefit and recreates
the orphan domain. e5 Q8V1 sidecar is 392 B/row vs 1536 B float32.

## Benchmarks (both under declared 20% CPU / 2 threads / VeryLow IO)
- `G:/Temp/vodrip-page-size-bench.py`, rc 0, 24.6 s, 20k rows: page 4096
  12,808,192 B / 1.878 ms token / 4.316 ms range; 8192 12,623,872 B /
  2.923 / 6.915; 16384 12,697,600 B / 2.845 / 6.153; auto_vacuum adds bytes.
- `DbLayoutBenchmark` (worker, commit `cca0d54d`, rc 0): TEXT+FTS5 4,923,392 B
  / 0.68 ms token; zlib BLOB 4,046,848 B (ratio 1.088 = expansion) / 34.89 ms;
  Parquet zstd 784,238 B / 29.37 ms; Parquet snappy 1,076,331 B / 30.14 ms.
- `words_json` sample from the read-only C: orphan: 500 rows, 1000 B raw →
  5000 B zlib-1 (ratio 0.2, all rows `[]`).

Decision: keep single SQLite on H: with 4096-byte pages, WAL, external-content
FTS5 and the Q8 vector sidecar. No caller rewrite. Parquet+zstd only as a cold
export store, never the live SQL surface.

## Change
- `scripts/vodrip-db.py`: `rebuild` (fresh H: DB from production `SCHEMA` +
  `_migrate_fts_contentless` triggers, phrase-MATCH selfcheck, page-size check,
  overwrite refusal), `cold-export` (bounded 200k-row Parquet zstd `mode=ro`),
  `verify` (typed facts). Typed exit 3 for off-root paths and overwrite.
- `.artifacts.toml`: `archive-cold-export` family, H:/VOD.RIP-data/cold, 4 GiB
  cap, rebuildable retention, 200k-row pass bound.
- `AGENTS.md`: measured layout table and the C: fallback trap.
- `backend/tests/test_vodrip_db_rebuild.py`: 5 RED/GREEN arms.

## Verification
- `python -m py_compile scripts/vodrip-db.py` → rc 0.
- `python scripts/hidden-py.py --cpu 20 -m pytest backend/tests/test_vodrip_db_rebuild.py -q` →
  **5 passed, 1 warning in 3.82 s, rc 0** (20% CPU, 2 threads, VeryLow IO,
  traffic light RED at 62% commit; no retries after the final edit).
- RED arms observed before fixes: `NOT NULL constraint failed: messages.username`
  (rc 1), `no such column: id` (rc 1); both fixed at the exact sites and rerun.
- LIKE/phrase selfcheck on the fresh DB: `FTS phrase MATCH=1`, 29 tables,
  page_size 4096.
- Gate results: see run output files in `G:/Temp/vodrip-db-rebuild-{artifact,
  featuremap}.out`; typed refusals reported verbatim, no fake PASS.

## Residual / typed refusals
- No live H: data recreated — owner decision, not a worker's.
- C: worker process (`VODRIP_ARCHIVE_DB=C:\VOD.RIP-data\archive.db`) untouched;
  fixing settings.data_dir is a config change with its own owner/protection
  mechanism, not part of this code slice.
- `cold-export` on the real archive is CANNOT-MEASURE until the H: DB exists.
