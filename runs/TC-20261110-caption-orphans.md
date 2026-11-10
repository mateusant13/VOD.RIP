# TC-20261110 — cursores órfãos de legenda (`deep_jobs`, `kind='caption'`)

Fecho do achado **T-A** de `runs/TC-20261109-transcribe-audit.md` (§ linha 481):
15 de 16 cursores `kind='caption'` presos em `status='running'` sem thread dona.
A correção está em `backend/routers/archive.py` (`_deep_reap_stale_caption_cursors`,
chamada de `_ensure_deep_jobs_table`), commit `68c6de31`.

## O predicado, exato

```sql
UPDATE deep_jobs SET status = CASE
         WHEN total > 0 AND scanned >= total THEN 'done' ELSE 'interrupted' END
 WHERE kind='caption' AND status='running' AND updated_at < ?   -- ? = _ARCHIVE_ROUTER_STARTED_AT
```

`_ARCHIVE_ROUTER_STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")`,
avaliado uma vez no import do módulo do router (portanto antes de qualquer thread do
pump poder escrever). `scanned`, `cursor` e `total` **não** são tocados.

Por que é seguro: um pump vivo reescreve a sua linha no fim de cada passagem e a cada
`_DEEP_CURSOR_EVERY` (= 20) vídeos dentro de uma passagem; logo um cursor com thread
dona tem sempre `updated_at` dentro do tempo de vida deste processo. Um cursor cujo
último escrito **precede** este processo não tem thread — a thread que o escreveu morreu
com o processo anterior. "`running` significa vivo" é exatamente a leitura que produziu
os 15 órfãos.

**Desvio declarado:** o brief/`T-A` pediam `status='idle'`; a implementação usa os dois
estados que o repo já escreve — `'done'` (passagem chegou ao fim: `scanned >= total`) e
`'interrupted'` (parou a meio). `'idle'` não é escrito por nenhum escritor de `deep_jobs`
(inventar o nome é o que o próprio brief proíbe), e o pump **não filtra por status** para
retomar: lê o `cursor` (`_run_channel_caption_ingest`, linhas 2152-2154 —
`row = _deep_jobs_caption_get(norm); cursor = int(row.get("cursor") or 0)`) e
`_deep_jobs_caption_get` não tem cláusula de status. Manter `'done'` preserva o facto
"backlog deste canal drenado", que `'idle'` apagaria.

## Medição read-only na base viva (`H:\VOD.RIP-data\archive.db`)

Antes (tabela de `T-A`, medida 2026-11-09, comando: `SELECT status, COUNT(*) FROM deep_jobs
WHERE kind='caption' GROUP BY status`) — **16 `running`, zero fechados**: os 15 órfãos do
achado mais `jynxzi`, que ainda tinha `updated_at` de 14:46 (o único que se moveu naquele
dia).

Depois, medido agora com a mesma query, ligação `file:...?mode=ro`:

```
BY STATUS:
   ('done', 10)
   ('interrupted', 6)
BY KIND:
   ('caption', 'done', 10)
   ('caption', 'interrupted', 6)
   ('deep', 'done', 1)
   ('deep', 'interrupted', 1)
running caption rows: (nenhuma)
```

O flip **já está aplicado na base viva** e a prova de quem o fez é a linha de startup do
próprio API (`tmp/vodrip-devall-api.log:38567`):

```
2026-11-09T19:03:27.437 [api] 2026-11-09 16:03:27,438 INFO routers.archive: closed 16 orphaned caption-ingest cursor(s) from an earlier process
```

Reinícios seguintes fecharam 1 cada (`...39284` 16:11, `...41978` 19:28, `...43631` 19:54) —
um cursor deixado a meio pela passagem do processo que morreu. Idempotente: um segundo
arranque sem resíduo não escreve nada.

### As 15 linhas órfãs viradas (a 16ª, `jynxzi`, foi virada e depois re-pumpada)

`updated_at` é o **antigo**: é o que prova que quem mudou o `status` foi o `UPDATE` do
reaper (o pump reescreve `updated_at`).

| handle | scanned/total | updated_at (inalterado) | status novo |
|---|---|---|---|
| deepchan | 6/6 | 2026-09-15T12:39:29+00:00 | done |
| seeelbr | 132/191 | 2026-10-03T06:39:16+00:00 | interrupted |
| jbsniperprime | 65/65 | 2026-10-19T23:42:00+00:00 | done |
| surtepi | 2/2 | 2026-10-20T02:27:03+00:00 | done |
| srdoglol | 97/97 | 2026-10-20T02:29:10+00:00 | done |
| nicklink | 114/114 | 2026-10-20T02:29:22+00:00 | done |
| necrosow | 853/853 | 2026-10-26T12:07:09+00:00 | done |
| caedrel | 1160/1501 | 2026-11-05T10:39:02+00:00 | interrupted |
| titiltei | 300/547 | 2026-11-05T12:00:12+00:00 | interrupted |
| gaveta | 838/1222 | 2026-11-05T12:14:42+00:00 | interrupted |
| whindersson | 542/1485 | 2026-11-05T12:28:47+00:00 | interrupted |
| adolfz | 3/3 | 2026-11-05T12:29:01+00:00 | done |
| mandiocaa | 665/665 | 2026-11-05T12:33:43+00:00 | done |
| astrallixs | 1/1 | 2026-11-08T15:36:11+00:00 | done |
| lubumr | 329/1061 | 2026-11-08T18:07:40+00:00 | interrupted |

Contagem corrigida em relação ao `T-A`: **9** das 15 órfãs estavam em `scanned == total`
(não seis) — somadas a `jynxzi`, a família tem agora 10 `done` + 6 `interrupted`.

### Retoma de facto

`jynxzi` é a prova viva: estava `running` com `updated_at` 14:46 (anterior ao processo que
arrancou às 16:03), logo entrou nos **16** que o reaper fechou; o pump voltou a visitá-lo
às 21:05:53 (local) e reescreveu a linha em `done` com `updated_at` novo. Um cursor que o
reaper fechou **não** é um fim de linha — o scheduler volta a chamá-lo e o pump retoma do
`cursor`. Para os 6 `interrupted` ainda não houve passagem (probe/backoff); a retoma deles
é leitura de código (linhas 2152-2154), marcada `[INFERENCE]`.

## Braço negativo (proteção do cursor VIVO) e família `kind='deep'`

`backend/tests/test_caption_ingest_f3.py` (commit `68c6de31`) fixa os três braços:

| teste | assegurado |
|---|---|
| `test_a_caption_cursor_older_than_the_process_is_reaped_keeping_its_cursor` | `updated_at` antigo → `interrupted`, `scanned=42`/`cursor=42` intactos |
| `test_a_finished_caption_cursor_older_than_the_process_is_closed_done` | `scanned == total` → `done`, `scanned`/`cursor` intactos |
| `test_a_live_caption_cursor_is_left_alone` | `updated_at` dentro do tempo de vida do processo → **continua `running`**; e uma linha `kind='deep'` 'running' → intocada |

**RED antes da mudança**: o ficheiro pré-correção não tem sequer a função —
`git show 68c6de31^:backend/routers/archive.py | grep -c _deep_reap_stale_caption_cursors` → `0`.
Com o reaper substituído por um no-op (o mesmo mundo pré-correção: nada é virado),
os quatro braços caem:

```
PYTHONPATH=G:/Temp PYTEST_ADDOPTS="-p reap_neuter_plugin" py -3 -m pytest tests/test_caption_ingest_f3.py -q
FAILED test_a_caption_cursor_older_than_the_process_is_reaped_keeping_its_cursor
       AssertionError: the stale cursor was not reaped  (assert 0 >= 1)
FAILED test_a_finished_caption_cursor_older_than_the_process_is_closed_done
       AssertionError: {'status': 'running', ...}  assert 'running' == 'done'
FAILED test_a_live_caption_cursor_is_left_alone
       AssertionError: the positive control did not flip, so the negative arm is vacuous
FAILED test_a_broken_reap_never_escapes_into_the_router
       AssertionError: positive control: the reaper did not flip a stale cursor
4 failed, 5 passed in 10.57s
```

Esse run foi direto (`-m pytest`, 10.57 s de teste, sem cage) porque o cage a 20 % estava
faminto com a caixa a 100 %; a linha do gate acima é a que vale para a aceitação.

O "mundo pré-correção" foi o plugin de 3 linhas em `G:/Temp/reap_neuter_plugin.py` (apagado
depois; é reproduzível por si):

```python
def pytest_collection_finish(session):
    from routers import archive
    archive._deep_reap_stale_caption_cursors = lambda: 0
```

Duas correções de força nos braços, feitas nesta passagem (o run acima já as inclui):

1. **O braço negativo era vacuamente verde no mundo pré-correção** (nada vira → "ficou
   `running`" passa sem reaper nenhum). Agora ele carrega um **controlo positivo** na
   mesma chamada: uma irmã obsoleta `caption-stale-sibling` tem de virar `interrupted`, e
   a linha `kind='deep'` passou a ter `updated_at` antigo (2026-01-01) — antes ela era
   futura, logo um reaper sem o filtro `kind` também a deixaria em paz e o braço (c)
   passava por construção.
2. **Guard novo** (`test_a_broken_reap_never_escapes_into_the_router`): com
   `archive_db.execute` a levantar `RuntimeError` no `UPDATE`, `_deep_reap_stale_caption_cursors()`
   tem de devolver `0` e a linha tem de ficar `running`. É o braço do alargamento
   `except sqlite3.Error` → `except Exception` (o `RuntimeError` não é um `sqlite3.Error`,
   logo em `HEAD` escapava para dentro de `_deep_jobs_put`).

## Verificação

```
COMANDO: py -3 scripts/suite-gate.py --cpu 20 backend/tests/test_caption_ingest_f3.py
suite-gate: ceiling 20% of the machine, 1 target(s): backend/tests/test_caption_ingest_f3.py
suite-gate: exit 0 — passed=9 failed=0 errors=0 skipped=0 in 110.581s
GATE_EXIT=0
```

Esse é o mesmo ficheiro que carrega os quatro braços do reaper (8 testes antes desta
passagem, 9 com o guard novo); nenhum outro alvo foi rodado (a caixa está a 91-100 % com
outras lanes).

## Escopo que NÃO foi tocado

- `backend/services/archive_transcribe.py`, `backend/services/queue_policy.py` (lane viva), `backend/routers/preview.py`, `src/**`.
- Nenhuma linha de `deep_jobs` foi apagada; o `UPDATE` só muda `status`.
- Nenhum reinício foi forçado por esta lane: o flip já estava aplicado pela recarga de
  16:03 do stack de dev; só se leu a base (`mode=ro`).

## CACHE/PRICE

```
## CACHE/PRICE
- task/agent: CaptionOrphans
- source: G:\env-data\superharness\usage_telemetry\model-usage.jsonl
- cache: read=UNKNOWN — cache-read field absent or invalid on one or more matched usage rows write=UNKNOWN — cache-write field absent or invalid on one or more matched usage rows hit=UNKNOWN — input/cache-read denominator incomplete or zero; universe: 0 usage rows from G:\env-data\superharness\usage_telemetry\model-usage.jsonl; instrument: scripts/cache-task-report.sh
- price: UNKNOWN — cost field absent or invalid on one or more matched usage rows; no complete total or rate card available; UNKNOWN — no usage rows matched, so there is no price to partition
- when-failed: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['CaptionOrphans']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- where-failed: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['CaptionOrphans']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- report generated_at: 2026-11-10T00:33:10.698974+00:00
- usage rows: 0
- model + route: UNKNOWN — no provider usage rows matched
- input tokens: UNKNOWN — input field absent or invalid on one or more matched usage rows
- output tokens: UNKNOWN — output field absent or invalid on one or more matched usage rows
- cache-read tokens: UNKNOWN — cache-read field absent or invalid on one or more matched usage rows
- cache-write tokens: UNKNOWN — cache-write field absent or invalid on one or more matched usage rows
- hit ratio: UNKNOWN — input/cache-read denominator incomplete or zero
- cost: UNKNOWN — cost field absent or invalid on one or more matched usage rows; no complete total or rate card available
- price partition: UNKNOWN — no usage rows matched, so there is no price to partition
- prefix breaks: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['CaptionOrphans']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- WHEN / WHERE failed:
UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['CaptionOrphans']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- verdict: UNKNOWN — no task-level acceptance verdict is stored; ratio is descriptive, not a prefix-stability decision
```

## SELF-AUDIT

- **protocolos em falta** — o bilhete mandava *implementar* um flip que já estava entregue
  (`68c6de31`, 14:09) e já aplicado na base viva às 16:03. O protocolo certo para um bilhete
  "implementa X" é procurar X **e a sua história** (`git log -S _deep_reap_stale_caption_cursors`,
  `git log --oneline -5 -- backend/routers/archive.py`) antes de planear; aqui o primeiro
  `grep` apanhou-o por sorte, mas gastei leitura a reconstruir o desenho antes de saber que
  já existia. Diferente: abrir com a história do ficheiro.
- **verificacao adicional** — correr o pump sobre uma base scratch com uma linha
  `interrupted` e assertar que a passagem seguinte começa no `cursor` e não em 0.
  `test_caption_pump_respects_budget_and_advances_cursor` já cobre isso para `running` e o
  `SELECT` de `_deep_jobs_caption_get` não filtra `status`, mas a prova direta para
  `interrupted` custaria ~10 min e matava o `[INFERENCE]` que fica abaixo.
- **checkboxes novas** — (i) **todo** o braço negativo deste ficheiro tem de trazer um
  controlo positivo na mesma chamada (foi exatamente o defeito encontrado:
  `test_a_live_caption_cursor_is_left_alone` passava sem reaper nenhum); (ii) o gate desta
  classe tem de correr o ficheiro **duas vezes** — normal (verde) e com
  `PYTEST_ADDOPTS="-p reap_neuter_plugin"` (exige exit 1 e ≥3 `FAILED`).
- **review por outro subagente** — `sim-com-escopo`: os quatro braços de
  `backend/tests/test_caption_ingest_f3.py` (não-vacuidade e o guard novo) e a atribuição
  das 15 linhas no §"As 15 linhas órfãs".
- **gate-doubt**
  - `verde-de-verdade:` o `exit 0 — passed=8` anterior era um run real (o veredicto vem do
    JUnit XML, não do stdout), mas **parcialmente vazio**: `..._is_left_alone` passou no
    replay pré-correção, onde nada é virado. Não era verde de verdade — era verde por
    construção. Corrigido com o controlo positivo; o RED agora dá `4 failed`.
  - `falta-no-gate:` nada verifica que o reaper corre **uma vez por processo e por caminho
    de DB** (`_deep_jobs_tables_ok`), nem que a chamada fica no ponto lazy. Cenário futuro:
    alguém move a chamada para dentro de `_run_channel_caption_ingest` (a cada passagem) ou
    remove o `_deep_jobs_tables_ok.add(path)`; os testes continuam verdes porque chamam a
    função diretamente, e o custo passa a ser um `UPDATE` por passagem por canal.
  - `gate-melhor:` um passo mecânico no comando do gate que corre o ficheiro com o reaper
    no-op e exige `exit 1` com `≥3 FAILED`; o input que o deixa RED é exatamente
    `PYTEST_ADDOPTS="-p reap_neuter_plugin"`.
- **confianca** — `alta` no flip e no predicado (base viva + linha de log do startup +
  medição `mode=ro`); `media` na "retoma de facto" dos 6 `interrupted` (leitura de código,
  não observação).
- **nao verificado** — (i) a passagem do pump para os 6 `interrupted` nesta sessão
  (probe/backoff); (ii) o modo de falha do braço de guard é sintético (`RuntimeError`
  injetado, não uma falha real de SQLite); (iii) nenhum reload do owner foi forçado por esta
  lane.
