# Retro: VOD.RIP — stutter de 2026-11-29 no trilho `angles` (passe duplicado)

Este retro cobre **um episódio máquina, não uma tendência de transcrição**: o DM
`H:/!watcher/state/herdr-inbox/dm-d2aeb8e79bce4a66cfbe.md` registra pressão de disco com
`machine-only signal (no ui_freeze recorded in window)` — não há aqui nenhuma alegação de
travamento visível ao dono, nem amostra de diálogos para agrupar. Li primeiro a skill canônica
`G:/superharness-rebase/.agents/skills/retro/SKILL.md`. O maior — e único — problema
confirmado é que uma única tripla pytest idêntica era executada duas vezes no mesmo passe do
harness, comando e perna negativa incluídos, enquanto o semáforo de tráfego já estava vermelho.
A correção mecânica já está no assento; este retro registra a evidência e a prova, sem propor
nova regra em prosa e sem mexer em teto ou fan-out.

## Achado 1 — tripla pytest duplicada executada duas vezes por passe (correção aplicada)

**Evidência datada**

- 2026-11-29, medição do episódio citada no DM e no briefing: `python -m watcher perf` devolveu
  tráfego **RED**, `max_slots=0`, `reason=disk-busy`, com `heavy granted=1 queued=3`; o próprio DM
  registra `heavy_queued=7 slots_held=0`. A ordem do dono de 2026-11-08, transcrita no DM, é:
  «acabou de acontecer stutter. culpa de quem? é pra sempre verificar o maior culpado do
  stutter, e mandar dm automaticamente. e se dois maiores culpados tem culpa semelhante,
  mandar dm pra dois». O DM também diz, textualmente: «ADMISSION ALREADY GATED BY TRAFFIC LIGHT
  (7 queued); no seat-side fan-out change — the traffic light is the single admission authority;
  do NOT cap workers or thin the cadence again».
- 2026-11-29, `watcher perf --json --probe-seconds 1`: `cpu_pct 87.6`, `commit_pct 48.23`,
  `disk_latency_ms 23.0`, `stall actor none`. O mesmo DM nomina o culpado do tick:
  `python.exe(34224)`, `cmdline = ... -m pytest backend/tests/test_transcribe_failure_classes.py -q`,
  `io 5.39461 MB/s`, atribuição `machine:disk.saturated`, cadeia
  `34224 <- 8608 <- 33284 <- 48076 <- 42456`, volume sob pressão `I:` (`q_avg 2.38`,
  `lat 35.81 ms/op`). O teto já vigente era
  `watcher run --cpu 20 --single RealVerifyConsumerStrict --io very-low`, Job Object herdado
  pelos filhos. O DM é explícito quanto ao limite da alegação: «A ranking at the moment of the
  verdict, not an attribution». Não reexecutei `perf` e não apresento esses números como estado
  atual — são os valores medidos no episódio.
- `harness/angulos.tsv:108` e `:282` contêm a **mesma** tripla
  (`node scripts/heavy-lock.mjs --timeout 900 -- py -3 -m pytest
  backend/tests/test_transcribe_failure_classes.py -q`, expect `12 passed` e o respectivo `-k
  __no_such_test__`); verificado por comparação direta dos campos `cmd`/`expect`/`neg` no HEAD
  `2bd0f0f9` (28 de novembro, `00:39:51-03:00`).
- No HEAD pré-correção, `scripts/angles-harness.py:168` (`run()`) e `:282` (`judge_rows()`)
  chamavam `run(cmd)` e `run(neg)` para cada linha, sem reuso: duas linhas idênticas custavam
  quatro processos filho. Depois do patch as funções passaram a `:173` e `:287`.

**Causa raiz:** o harness tratava cada linha da tabela como medição independente, mesmo quando
duas linhas carregavam a mesma tripla, então o mesmo pytest caro era pago duas vezes por passe
numa máquina cujo semáforo já tinha recusado admissão pesada.

**Correção aplicada (já no diff da árvore isolada; não atribuo este edit a este lane):**

- `scripts/angles-harness.py:49` — `CACHE_MARKER = "cache:per-pass"`, marcador **opt-in** na nota
  da linha; as demais linhas, especialmente as sensíveis a estado, ficam de fora por omissão.
- `scripts/angles-harness.py:302` — `cache: dict[tuple[str,str,str], dict]` dentro de
  `judge_rows()`, escopo de um único passe.
- `scripts/angles-harness.py:317-328` — só linhas com o marcador entram com chave
  `(cmd, expect, neg)`; um acerto devolve a decisão anterior com `s=0.0` e
  `detail="cached <verdict> from line N ...; no child re-run"`.
- `scripts/angles-harness.py:331-334` — só `PASS`/`FAIL` concluídos, sem corte de orçamento e sem
  `TIMEOUT`, entram no cache. Recusa de lock, `CANNOT-MEASURE`, timeout e refusing não são
  congelados: o estado do instrumento nunca se torna o veredito da linha seguinte.
- `harness/angulos.tsv:108,282` — as duas triplas idênticas passaram a levar `; cache:per-pass`
  na nota; os arquivos de código/fan-out/teto não foram alterados.
- `scripts/angles-harness.py:446-481` — duas armas de selfcheck: uma prova que um par
  `cmd`+`neg` atende duas linhas marcadas (`counter == "xx"`, `cached PASS from line 2`, `s=0.0`);
  outra prova que uma recusa de lock é medida nas duas linhas (`counter == "xx"`, nenhum
  `cached` no detalhe).

**Prova com comando e rc**

- RED, reproduzido contra o código do HEAD (`a59f03a0`, 2026-11-28 `20:29:07-03:00`, o commit
  anterior do arquivo), via `git show HEAD:scripts/angles-harness.py`, executado com
  `python - <<'PY' ... PY` que escreve duas linhas idênticas com contador de processos filho em
  arquivo temporário e chama `judge_rows(..., 10.0, budget=60.0)`:
  `verdicts: ['PASS', 'PASS'] child_runs: 4`, `AssertionError`, **`rc=1`**. O contador desta
  reprodução conta as duas pernas (`cmd`+`neg`): 4 processos = 2 triplas completas; o
  `child_runs 2` do briefing conta apenas a perna `cmd` — a duplicação é a mesma.
- GREEN, executado nesta árvore após o último edit: `py -3 scripts/angles-harness.py --selfcheck`
  → `angles-harness selfcheck: ok (26 arms (18 table, 2 budget, 1 missing-instrument, 3
  link-detection, 2 per-pass cache), 1 PASS / 9 FAIL / 4 HOLE / 4 CANNOT-MEASURE)`, **`rc=0`**
  (11,02 s). As duas armas de cache são as que provam o reuso e a não-reutilização de recusa.

**O que não foi provado:** não rodei a tabela `angles` inteira nem o consumidor estrito depois
do patch; o resultado `rc=2` do `pwsh -NoProfile -File scripts/verify.ps1 -Strict` com trilhos
obrigatórios `feature_map` e `angles` REFUSED continua sendo o estado conhecido, e este retro
não o reclassifica como verde. Também não reexecutei a pressão: o episódio foi `machine-only`.

**O que não mudou:** nenhuma alteração de fan-out, worker, threads, MB/s ou ceilings; o semáforo
continua sendo a única autoridade de admissão, e nenhum `cap` novo foi introduzido para esconder
o custo. A economia veio de fazer o mesmo trabalho uma vez só, não de medir menos.

**Lição que generaliza (no ponto único de decisão):** quando duas linhas da tabela são a mesma
medição, o reuso é permitido apenas por marcador explícito, apenas dentro do passe e apenas para
decisões concluídas; tudo o que significa «o instrumento não respondeu» tem de ser medido
de novo. A regra vive no `judge_rows()` e na sua arma de selfcheck — não em prosa de AGENTS.md —
e é o que impede a próxima linha duplicada de reintroduzir o mesmo custo de disco.
