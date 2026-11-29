# Retro: recorrência do stutter do `run.py` — 2026-11-29

Escopo: um episódio datado, não uma mineração de 30 dias. A fonte é o DM do
watcher `dm-45157d3491628a423fd0` (arquivado em
`H:/!watcher/state/herdr-inbox/dm-45157d3491628a423fd0.md`, mtime
2026-11-29 01:30:53 −0300) mais os logs reais de `backend/logs/` e as medições
ao vivo da lane isolada. Não há here decoder de transcrições nem contagem de
sessões: afirmar tendência com uma amostra seria inventar evidência. O maior
problema encontrado não é um loop culpado — é que **o veredito do DM era um
ranking no instante da decisão, não uma atribuição**, e a re-medição não
sustentou a pressão. O desfecho é tipado `BLOCKER` / `CANNOT-MEASURE`, sem edição
de código.

## 1. O que foi medido — e o que a re-medição encontrou

O DM registrou, no tick que disparou o episódio, `python.exe(47904)` com
`io 2.82013 MB/s`, cadeia
`python.exe(47904) <- py.exe(44568) <- node.exe(44720) <- python.exe(46956) <- py.exe(45216)`,
sob o teto `watcher run --cpu 20 --single FinalServeBuilt7897` (Job Object
herdado pelos filhos), com `cwd = .../VOD.RIP/backend` e argv
`python.exe -u -X faulthandler run.py`. O sinal do próprio governador foi
`disk.saturated`; o dispositivo sob pressão era `I:` com
`q_avg=6.06 busy=606.5% lat=63.59ms r=0.54MB/s w=4.48MB/s`, janela de 0,73 s.
O texto do DM é explícito: "a ranking at the moment of the verdict, not an
attribution" e "re-measure before refuting it, and re-measure before believing
it is still happening". Foi isso que se fez.

Re-medições datadas em 2026-11-29:

| Fonte | Leitura | Interpretação |
|---|---|---|
| DM (tick, 0,73 s) | `I: q_avg 6.06`, `lat 63.59 ms`, `disk.saturated`, pid 47904 a 2,82013 MB/s | pico, retido só enquanto os sinais estavam vivos |
| Cadeira (receite compartilhado) | `I: q_avg 1.089`, `lat 1.592 ms`; `traffic` YELLOW `max_slots=1`; perfil `0.8%` de CPU da máquina, 164 threads | fila quase vazia; admissão já limitada pelo semáforo |
| Lane isolada (`watcher perf`, rc 0) | `I: q_avg 0.05 busy=4.7% lat=5.02ms` | 12× abaixo da latência do tick |
| Lane isolada (`watcher io 47904`, rc 0) | `0.117 MB/s`, `38.2 ops/s`, `3214 B/op`, classe `PAGE`; arquivos `cookies.db-wal`, `archive.db-wal`, `archive.db-shm`, `loop-stall.log` | 24× abaixo do tick; páginas de WAL, não re-leitura de pesos |
| Lane isolada (`watcher profile 47904`, rc 0) | `0.52 cores` (2,6% da máquina), 163–182 threads | outro consumidor, não o gargalo |
| Lane isolada (`watcher creations 47904`, rc 0) | 6 criados / 6 mortos por 60 s (3 `bun.exe` + 3 `deno.exe`) | cadência curta, mas sem assinatura de reload do app |

O semáforo já tinha recusado ou enfileirado a admissão pesada (`light=RED
max_slots=0 slots_held=1` no DM; `YELLOW max_slots=1` na re-medição). Não se
alterou fan-out nem teto: o semáforo é a única autoridade de admissão, e
reduzir workers aqui mudaria zero para o dono da máquina.

## 2. Locais de código verificados e arquivados (`file:line` cleared)

Cada site abaixo foi aberto e descartado como causa nesta janela. "Arquivado"
aqui significa **verificado e não culpado**, não "corrigido".

- `backend/run.py:1258-1280` — o *boot station* só faz trabalho quente no
  processo que já possui o listener; a janela do DM contém **um** boot
  (`BOOT_STATION ok=1 pid=47904` às 2026-11-29 00:34:46,625 em
  `api-seat.log.1:78450`) e nenhum marcador de saída/reinício. Sem segundo boot,
  não há caminho de reload para explicar o pico.
- `backend/routers/system.py:75-83` — `/api/exit` é o único gatilho explícito de
  parada; `Exit requested via API` tem zero ocorrências na janela.
- `backend/run.py:1143-1158` — `_PIP_INSTALL_TIMEOUT_S = 900` e
  `_install_dependencies()` são o único filho no boot; nenhum `pip` aparece na
  cadeia ou nos logs da janela.
- `backend/services/archive_transcribe.py:227-235` — o sampler
  `CHILD_PRIVATE_COMMIT_CEILING_MB = 8000` só arranca depois dos dois
  preflights; a API tinha **zero** mapeamentos ML, então a amostra não estava
  ativa no pid 47904.
- `backend/services/archive_transcribe.py:6942-6945` (`_flac_seconds_probe`,
  citado em `AGENTS.md:158`) — o decodificador que já foi culpado em
  2026-11-26 não tem `ffmpeg` na cadeia do DM nem na janela.
- `backend/services/archive_transcribe.py:12136-12139, 12423, 12482` — o filho
  residente dorme em `poll_interval=2`; o pid 42600, criado às 00:35:02, roda
  `python -m services.archive_transcribe --poll-interval 2` com 40 mapeamentos
  ML, ou seja, os pesos foram carregados **uma** vez, no filho, não no app.
- `backend/worker_server.py:13` e `backend/worker_server.py:2148-2162` — o
  contrato é explicitamente **um filho residente**, não o antigo `--once` que
  relia 1 653,6 MB a cada intervalo. Zero linhas `--once` na janela; o filho
  `42600` é a geração correta.
- `backend/worker_server.py:514-535` — `_child_cost()` imprime
  `child CANNOT-MEASURE` / `self CANNOT-MEASURE` quando o contador não existe,
  nunca `0`. A leitura de 0,117 MB/s é medição direta, não silêncio de
  instrumento.
- `backend/services/loop_beat.py:250-355` — `loop-stall.log` aparece nos arquivos
  do `io 47904`, mas o observador é limitado a 16 MB, uma geração e 5 dumps por
  episódio; é diagnóstico limitado, não o pulso.
- `backend/services/archive_db.py:738-775` e `:2579-2597` — o snapshot com TTL
  de 2,0 s agrupa leitores e a escrita invalida o cache;
  `archive.db-wal`/`-shm` no `io 47904` são páginas do WAL do filho residente,
  não uma reabertura de banco por reload.
- `AGENTS.md:90-168` (Retro, passo 2) — já há regra permanente para teto em
  threads/GiB, `setdefault` vs. atribuição das cinco variáveis BLAS/OMP, e
  "cap só depois de o trabalho ficar mais barato". A regra **precede** o
  episódio; portanto não se adicionou prosa de aceleração no `AGENTS.md`.

## 3. Comandos executados, rc e procedência

Os itens 1–9 foram executados pela lane `RunPyStutterTrace` em 2026-11-29; os
itens 10–13 vêm de receites de outras lanes e estão nomeados como tal, não como
medição deste retro.

1. `PYTHONPATH=I:/!watcher py -3 -m watcher perf` → **rc 0**.
2. `PYTHONPATH=I:/!watcher py -3 -m watcher traffic` → **rc 0**, YELLOW
   `max_slots=1`.
3. `PYTHONPATH=I:/!watcher py -3 -m watcher io 47904` → **rc 0**, números na
   tabela acima.
4. `PYTHONPATH=I:/!watcher py -3 -m watcher profile 47904` → **rc 0**.
5. `PYTHONPATH=I:/!watcher py -3 -m watcher creations 47904` → **rc 0**.
6. `PYTHONPATH=I:/!watcher py -3 -c "import psutil,time; ..."` sobre
   `47904, 42600, 25808, 40292` (create_time, cmdline, threads, memory_maps) →
   **rc 0**. `47904` criado às 00:34:31, 0 mapeamentos ML; `42600` às 00:35:02,
   40 mapeamentos ML; `25808` `background_server.py`; `40292`
   `worker_server.py`.
7. `grep -nE 'BOOT_STATION|child .* exited|restarting in|Daemon warm|detached supervisor|already serving|NOT READY|WEDGED|archive_transcribe|REFUSED' .../backend/logs/api-seat.log` → **rc 0**;
   um boot (no `.1`), zero saída/reinício/WEDGED, zero `--once`.
8. `grep -nE 'BOOT_STATION|Exit requested via API|child .* exited|restarting in|WEDGED' .../backend/logs/api-seat.log.1 | tail -80` → **rc 0**;
   boots históricos `2026-11-28 02:01:09 pid=32624` e
   `2026-11-28 02:14:21 pid=101180`.
9. Braço RED/GREEN:
   `py -3 -m watcher run --cpu 40 --single RunPyStutterArm --io very-low --timeout 180 -- py -3 -c <asserções inline sobre logs reais + psutil>` →
   **rc 0**. Teto declarado: **1 worker** (`--single`), **%c = 30** informado
   pelo próprio wrapper ("job CPU hard cap 30%"), **IO very-low**, **180 s** de
   wall; duas tentativas anteriores deram rc 1 por strings de asserção erradas
   e foram corrigidas antes da final. Saída: RED histórico 02:00–03:00 com
   `boots=[02:01:09 1/32624, 02:14:21 1/101180]`; GREEN na janela do DM
   00:30–01:30 com `boots=[00:34:46 1/47904]`; `exit requests=[]`,
   `restart/WEDGED=[]`, `--once lines=0`, ML mappings API `0`, worker
   `--poll-interval 2` com `40`.
10. Receite `RealVerifyConsumer` (verificado por `TypedRefusalAudit`):
    `pwsh -NoProfile -File scripts/verify.ps1 -Strict`, embrulhado em
    `PYTHONPATH=I:/!watcher py -3 -m watcher run --cpu 20 --single RealVerifyConsumerStrict --timeout 2700 --io very-low --cwd <repo> ...`
    → **rc 2**, 2440,81 s; STEP0 (task-record) PASS, STEP1 RED; `feature_map`
    REFUSED (3 arquivos vendor sem mapeamento) e `angles` REFUSED (2400,17 s,
    linhas inválidas); nenhuma linha `GATE VERDICT`.
11. Receite `BlockerInventoryFinal` (reportado por `TypedRefusalAudit`, **não**
    reaberto por ele): `pwsh -NoProfile -File scripts/verify.ps1`, gaiola 20% →
    **rc 2**, 1870,6 s, `budgets:basic` TIMEOUT e `angles` REFUSED (1800,56 s);
    `py -3 scripts/revival-gate.py --repo . --require angles --json` → **rc 2**,
    2486,0 s; `py -3 scripts/angles-harness.py --budget 3000 --json` → **rc 2**,
    1505,8 s.
12. Portões verdes de contexto (não re-executados nesta lane):
    `py -3 scripts/angles_gate.py` → 357 linhas, **rc 0**; selfcheck do harness →
    26 braços, **rc 0**; portões de lane `feature_map` e `loop_friction` verdes.
13. Verificação independente feita neste retro: leitura de
    `backend/logs/api-seat.log.1` com `grep -nE` filtrando `BOOT_STATION`,
    `restarting`, `WEDGED` → **rc 0**. Confirma o boot `pid=47904` em
    `api-seat.log.1:78450` (2026-11-29 00:34:46,625), o `WEDGED` de
    `2026-11-29T00:23:30.606Z` que matou o filho 47748
    (`api-seat.log.1:76448-76460`) e os boots históricos de 2026-11-28 às
    02:14:21 (`:34387`), 03:51:56 (`:41190`), 10:00:21 (`:59694`), 10:08:26
    (`:61121`), 21:15:26 (`:75773`) e 21:23:41 (`:76460`). O `api-seat.log`
    corrente não contém `BOOT_STATION` próprio; a linha 13 registra apenas
    `Archive worker: detached supervisor spawned (pid 9716)` às 00:34:56,221,
    coerente com o contrato de filho destacado.

A contagem `3 invocation(s) ... in 60 min` do DM não é contagem de reload: ela
vem de `I:/!watcher/watcher/herdr_notify.py:4899, :5499-5530` (`_run_clause`,
`runs()`), que agrupa por `image|cwd`, raiz dupla. Lê-la como "três boots" foi
o erro que o braço RED/GREEN corrigiu.

## 4. Veredito tipado

`BLOCKER` / `CANNOT-MEASURE`. Não há caminho de código nesta árvore que se
possa nomear como causa do tick sem inventar evidência: a janela do DM tem um
boot, zero saídas/reinícios, o filho residente está na geração correta, a API
não carregou pesos e o pid 47904 move 0,117 MB/s quando medido diretamente. O
padrão de dois boots por hora **existe** e foi reproduzido em `api-seat.log.1`
entre 02:00 e 03:00 de 2026-11-28 — é um achado histórico real, mas não é o
episódio de 2026-11-29 e não autoriza edição às cegas.

Consequências explícitas desta passagem:

- **Nenhuma edição de código, nenhum `git checkout --`, nenhuma mudança de
  fan-out ou de teto.**
- **Nenhuma linha nova de prosa de aceleração no `AGENTS.md`**: a regra já
  existe (`AGENTS.md:90-168`) e o Retro, passo 2, manda endurecer o portão, não
  repetir a lei.
- Nenhum veredito verde de "corrigido" e nenhum silenciamento de sinal: nenhum
  skip, filtro ou janela foi acrescentado para fazer o DM desaparecer.
- Os quatro números de gate acima são de receites alheios e estão marcados
  como tal; não são apresentados como medição deste retro.

## 5. Mudanças aplicadas

Única mudança desta passagem: este arquivo de receita. Não há diff de código —
isso é o resultado do veredito, não uma omissão. Uma correção proposta sem
reprodução na janela do DM seria conselho disfarçado de achado, e o Retro
proíbe achado só em prosa.

## O que está indo bem

O semáforo fez o trabalho que devia: `RED max_slots=0` no episódio e
`YELLOW max_slots=1` na re-medição, sem que nenhuma lane precisasse cortar
workers. O contrato de filho residente (`worker_server.py:13, :2148-2162`)
também cumpriu o que promete: os 40 mapeamentos ML ficaram no filho 42600 e a
API permaneceu com zero — o antigo custo de 1 653,6 MB por intervalo não
voltou.

BIGGEST BLOCKER: qual caminho de código produziu o pico de 63,59 ms em
`I:` no tick do DM — a resposta exigiria uma captura do `watcher perf` e do
`watcher io` **dentro** da janela do sinal, ou um segundo boot/exit marker no
`api-seat.log` dessa janela; nenhum dos dois existe no material disponível.
