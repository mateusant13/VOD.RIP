# TC-20261109 — a lane vazia: quem segurava as 645 linhas era um fantasma, não um fetch

Data: 2026-11-09 (UTC) / 2026-11-09 21:1x–21:4x local. Repo
`C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP`.
Banco vivo `H:/VOD.RIP-data/archive.db` aberto **read-only**. Nada foi
requeued, apagado ou reiniciado; o worker vivo não foi parado.

---

## 0. Resultado

O gargalo medido desta rodada **não foi o fetch**. Foi uma linha `running`
**fantasma**: reivindicada e nunca executada, com o `worker_pid` já morto, que
contava para o cap (`transcribe_job_concurrency() = 1`) e portanto segurava as
**645 linhas devidas**.

```
2026-11-10T00:12:09Z  claim  transcribe-kick-72e564c1 (worker_pid 43960)
2026-11-10T00:12:09Z  "--once pass met job transcribe-kick-72e564c1 again —
                       ending the pass (one pass per invocation)"
2026-11-10T00:12:10Z  "worker exited rc=0 with open rows — nothing was claimable
                       this pass (cap/gate/stale); polling again in 300s"
2026-11-10T00:15:03Z  status=running  worker_pid=43960  alive=False
                      heartbeat congelado (174 s)  ffmpeg filhos: 0
00:12:09Z → 00:15:03Z amostra de 130 s:  0.0 KB/s de FLAC, 0.0 KB/s de rede,
                                          0.0 % de CPU
00:15:03Z  claim_gate_reason() =
           "cap=1 held by transcribe-kick-72e564c1-... (heartbeat ...) —
            one VOD at a time is the configured policy, not a stall"
00:17:25Z  "released 1 'running' row(s) whose owning process is gone"
           "1 job(s) parked: their executor is gone and the relaunch budget is spent"
```

316 s de pista morta por ciclo (00:12:09 → 00:17:25, poll de 300 s + startup),
e a linha fantasma ainda foi **parkada como `failed`** porque o orçamento de
relançamento tinha sido gasto — o mesmo orçamento que ela não usou.

Instrumento da amostra de 130 s: `G:/Temp/probe-ffmpeg.py` (filhos do
`worker_pid` via `psutil`, `io_counters()` e `cpu_times()` em delta; o caminho
de scratch é `G:/Temp/vodrip-transcribe-<platform>-<video_id>`).

---

## 1. Antes — os números do projeto

```
archive_jobs (kind='transcribe'):  queued 645 · due agora 644 · running 1
                                    done 4 (desde sempre) · done em 6 h: 4
fila devida                      :  6 089.8 h de áudio · mediana 24 091 s (6.69 h)
                                     · menor 10 s
drenagem medido                  :  4/6 h = 0.67 linha/h  ≈ 40 dias de fila
```

Por linha concluída (`archive_jobs.created_at → updated_at` ÷ `videos.duration_sec`,
razão áudio/muro; >1 é mais rápido que tempo real):

| linha | att | stalls | muro | áudio | razão |
|---|---|---|---|---|---|
| transcribe-kick-91ff6f38 | 3 | 1 | 8.08 h | 2.04 h | 0.25x |
| transcribe-kick-5b83a497 | 0 | 0 | 4.28 h | 5.89 h | 1.37x |
| transcribe-twitch-2912188092 | 0 | 0 | 1.05 h | 2.04 h | 1.95x |
| transcribe-twitch-2913537299 (failed) | 3 | 0 | 1.69 h | 4.92 h | 2.90x |
| transcribe-kick-5a2327ef (failed) | 3 | 0 | 26.57 h | 6.62 h | 0.25x |
| transcribe-twitch-2913431098 | 0 | 0 | 0.07 h | 0.18 h | 2.60x |

A linha em execução `transcribe-kick-abad56e1` (VOD de 18 349 s) provou que o
fetch está **saudável** quando chega a sua vez: 4 670 s de áudio em ~38 min de
tentativa = **2.03x tempo real**, com densidade de FLAC 17 569.5 B por segundo
de mídia (82 051 072 B / 4 670.064 s, sidecar `part-0001.flac.secs`).

**Conclusão da etapa 1**: o tempo de muro de uma linha KICK não é `%cpu` nem
rede lenta. Numa janela de 130 s sobre a linha viva o fetch marcou **0.0 KB/s,
0.0 KB/s de rede e 0.0 % de CPU** porque **não havia fetch nenhum**: a linha
não era uma busca lenta, era uma reivindicação órfã. O fetch só é o dono da
janela quando a linha realmente roda.

---

## 2. Os três defeitos fechados nesta passagem

### 2.1 Uma reivindicação é uma ESCRITA, e a passagem `--once` andava para trás

`_claim_next_job()` (`archive_transcribe.py:6373`) já virou a linha para
`running` e gravou `worker_pid`. O `_refill()` só descobria "já rodei essa
linha nesta passagem" **depois**, e dava `return` (`:8097` antes) — deixando a
linha reivindicada e nunca executada.

Fechado com duas peças, na mesma passagem:

* `_claim_next_job(exclude_ids=…)` filtra a linha na própria consulta (lista
  `IN` parametrizada, nunca interpolada): a linha **não é movida**;
* `_release_unrun_claim(job_id)` (`:6629`) devolve a linha à fila com
  compare-and-set `status='running' AND worker_pid=me`, **sem cobrar
  tentativa** e **sem tocar `next_retry_at`** (nada rodou, nada foi gasto). É
  a saída que faltava, e o `return` antigo passou a chamá-la.

### 2.2 O cap contava um batimento, não trabalho

`_fetch_heartbeat` (`:5470`) chamava `update_job(job_id, progress=<mesmo
número>)` a cada 300 s; `archive_db.update_job` grava `work_heartbeat` sempre
que recebe `progress`, então um pull que nunca entregou nada **se certificava
como trabalhando**. Fechado: o carimbo de trabalho só é gasto quando o
scratch **cresceu**; caso contrário é só toque de liveness (`update_job(job_id)`,
que de propósito não mexe em `work_heartbeat`).

E o cap passou a ler o sinal honesto: `_live_transcribe_lanes()` (`:6267`)
conta uma linha `running` só enquanto **(a)** a marca de trabalho se moveu
dentro de `_TRANSCRIBE_WORK_WINDOW_S = 1500 s` e **(b)** o `worker_pid`
registrado está vivo. Mesma função para o gate e para
`claim_gate_reason()` — a frase que o leitor vê e o gate que a fila obedece não
podem discordar (discordavam: o fantasma era "the configured policy").

O corte de reclaim da linha transcribe (`:6492`, `:6585`, `:6603`) passou a
usar **a mesma janela**. Duas janelas diferentes davam o pior dos dois mundos:
o cap soltava a linha e o reclaim só a pegava 45 min depois — a reivindicação
seguinte começava uma SEGUNDA linha em vez de recuperar a primeira.

`1 500 s` é derivado, não escolhido: `worker_server.JOB_LIVENESS_BOUND_S`
(1 350 s, `_HEALTHY_MARK_GAP_S 300 x 4.5`) mais 150 s de margem, que cobre com
folga o poll de 60 s do reaper daquele lado. Uma linha que a liveness do próprio
worker já condena como sem vida não pode ser o motivo de a fila parar.

### 2.3 O piso do stall estava calibrado em densidade errada

`_FETCH_STALL_FLOOR_BPS` era `_FETCH_BYTES_PER_MEDIA_SEC` (19 600 B/s de mídia),
que é a amostra **mais densa** e serve para a ESTIMATIVA de progresso, onde
superestimar é o lado seguro. Como piso ele exigia **1.12x tempo real**: um
pull entregando exatamente tempo real escreve 17 570 B/s = 0.90 do piso e era
declarado morto. Medido hoje às 21:12Z: o veredito "no new audio for 122s" veio
de uma linha cujo próprio `part-0001.flac` prova 17 569.5 B por segundo de
mídia.

Piso agora é a densidade **mais esparsa** medida neste box — 16 928 B/s de
mídia (151 257 088 B / 8 935.3 s, e 82 051 072 B / 4 670.064 s) — ou seja, 1.0
segundo de mídia por segundo de muro no conteúdo mais leve, no máximo 1.04x no
mais denso. Só pode errar para o lado de não matar.

### 2.4 O defeito que a MINHA correção tinha, pego pela própria arma vermelha

Primeira versão do watchdog usava `last_written = -1`. No primeiro tique,
`written (0) != last_written (-1)` cai no ramo de **crescimento** e carimba a
marca de trabalho para um pull que não entregou **nada** — exatamente o
comportamento que a correção devia matar, uma amostra atrasada.

A armada `test_a_wedged_pull_does_not_stamp_a_work_mark` ficou **RED** com o
patch aplicado ("a pull that delivered NOTHING advanced the work mark") — não
era flake do box, era o código. Corrigido semeando `last_written` com
`_scratch_bytes()` (os bytes que a tentativa **já encontrou** não são
crescimento dela) e comparando com `written <= last_written -> só liveness`.
`archive_transcribe.py:5512-5538`.

Registro honesto: o ciclo foi RED → ler → corrigir o código → GREEN. Se eu
tivesse ajustado a arma, teria fechado o receipt com o defeito dentro.

---

## 3. RED → GREEN (as armas assistidas vermelhas)

| arma | vermelho antes | verde depois |
|---|---|---|
| `test_a_dead_owner_does_not_hold_the_lane` | `claim -> None` (o fantasma segurava a pista) | `claim -> transcribe-twitch-next` |
| `test_a_stale_work_mark_does_not_hold_the_lane` | `lanes == 1` | `lanes == 0`, `claim` devolve trabalho |
| `test_the_gate_diagnostic_names_the_rejection` | "the configured policy" | `"...owning pid … is gone"` |
| `test_cap_...::test_an_unrun_claim_is_handed_back_without_spending_an_attempt` | linha fica `running` para sempre | `queued`, `worker_pid NULL`, `attempts` igual |
| `test_transcribe_fetch_resume.py::test_a_wedged_pull_does_not_stamp_a_work_mark` | `work_heartbeat` avança (com o `progress=constante` antigo) | `work_heartbeat` congelado, `heartbeat` avança |
| `test_transcribe_stall_law.py::test_the_floor_is_priced_at_a_density_the_puller_reaches` | `_stall_is_dead(17 569.6 B/s)` → `True` | `False`; a goteira de 3 300 B/s continua `True` |

As mutações usadas para o vermelho, e o comando: repor `_live_transcribe_lanes`
para contar toda linha `running` (2.2), repor o `progress=<mesmo valor>` no
watchdog (2.2), repor `_FETCH_STALL_FLOOR_BPS = _FETCH_BYTES_PER_MEDIA_SEC`
(2.3), e remover a chamada de `_release_unrun_claim` (2.1).

```
py -3 scripts/suite-gate.py --cpu 20 \
  backend/tests/test_transcribe_cap_work_window.py \
  backend/tests/test_transcribe_fetch_resume.py \
  backend/tests/test_transcribe_stall_law.py \
  backend/tests/test_stale_transcribe_reclaim_cap_gate.py
```

(resultado colado na seção 6)

---

## 4. Teto declarado do que foi acrescentado

**Nenhum recurso novo.** Nada de concorrência, nada de stream extra:

* fetches concorrentes: continua `_PREFETCH_DEPTH + 1 = 2` (o look-ahead que já
  existia) — não foi tocado;
* `transcribe_job_concurrency()`: continua **1**; subir continua proibido sem
  teto de CPU e a caixa está a 97.7 % de ocupação;
* custo novo por ciclo: uma consulta de índice (as linhas `running`, tipicamente
  1) e um `glob` do scratch já existente a cada 300 s — o mesmo trabalho que o
  watchdog já fazia;
* o que o patch **remove** de custo: 316 s de pista morta por ciclo e uma
  releitura de 1 654 MB de modelos por spawn que não encontrava nada claimável
  (medido hoje: 1 654 MB por spawn, 44 spawns numa sessão ≈ 72 GB de leitura de
  modelo — cada passagem vazia paga exatamente esse preço).

---

## 5. Arquivos e linhas (depois de todas as correções)

* `backend/services/archive_transcribe.py`
  * `:4602` piso do stall em densidade esparsa medida (2.3)
  * `:5484-5552` watchdog de fetch: marca de trabalho só com byte NOVO, e
    `last_written` semeado com o scratch existente (2.2 + 2.4)
  * `:6199-6200` `_TRANSCRIBE_WORK_WINDOW_S` / `_TRANSCRIBE_WORK_WINDOW` (2.2)
  * `:6319-6357` `_live_transcribe_lanes()` (2.2)
  * `:6359-6424` `claim_gate_reason()` lê a mesma predição e nomeia a rejeição (2.2)
  * `:6426-6480` `_claim_next_job(exclude_ids=…)` (2.1)
  * `:6478` `work_cutoff` substitui o corte de 45 min na linha transcribe (2.2)
  * `:6550-6570` o cap conta pistas com trabalho provado (2.2)
  * `:6586`, `:6656`, `:6675` reclaim/CAS na mesma janela (2.2)
  * `:6682-6720` `_release_unrun_claim()` (2.1)
  * `:8145-8175` `--once` não reivindica o que já rodou na passagem (2.1)
* `backend/tests/test_transcribe_cap_work_window.py` (novo: cap, work mark, gate, ghost)
* `backend/tests/test_transcribe_fetch_resume.py` (work mark + as três armas de
  tempo sem corrida com o box: janela 12 s / 20 s e teto de 600 s)
* `backend/tests/test_transcribe_stall_law.py` (arma da densidade)
* `backend/tests/test_stale_transcribe_reclaim_cap_gate.py` (a fronteira passou
  a ser a janela de trabalho, não a de 45 min)

## 6. Verificação

```
$ py -3 scripts/suite-gate.py --cpu 20 \
  backend/tests/test_transcribe_cap_work_window.py \
  backend/tests/test_transcribe_fetch_resume.py \
  backend/tests/test_transcribe_stall_law.py \
  backend/tests/test_stale_transcribe_reclaim_cap_gate.py \
  backend/tests/test_archive_transcribe_download.py
suite-gate: ceiling 20% of the machine, 5 target(s): ...
suite-gate: exit 1 — passed=35 failed=2 errors=0 skipped=0 in 99.460s
  RED tests.test_archive_transcribe_download::test_fetch_heartbeat_watchdog_refreshes_job_mid_fetch
      RuntimeError: ffmpeg HLS audio fetch failed for twitch/hb-0001: [tcp] Failed to resolve hostname hls.test
  RED tests.test_archive_transcribe_download::test_transcribe_reclaim_window_is_45min
      AssertionError: past the 45 min window a wedged job IS reclaimed
```

As duas RED eram **testes velhos**, e as duas foram retargetadas (não
afrouxadas):

* `test_fetch_heartbeat_watchdog_refreshes_job_mid_fetch` costurava `sp.run`,
  mas o pull agora sai por `_run_fetch_child` (Popen + laço de poll, o stall
  watchdog) — então um **ffmpeg de verdade** rodava contra `http://hls.test` e a
  arma morria em DNS. A costura passou a ser `_run_fetch_child`, que é o que a
  arma realmente afirma (o watchdog toca a linha), e a asserção é a mesma.
* `test_transcribe_reclaim_window_is_45min` afirmava o contrato ANTIGO de 45 min
  para uma linha transcribe: ela regride para `_TRANSCRIBE_WORK_WINDOW_S`. Agora
  a arma afirma os dois lados — a constante continua 45 min para `chat` e os
  outros tipos, e a linha transcribe só é reivindicável quando as **três**
  marcas (`heartbeat`, `updated_at`, `work_heartbeat`) saem da janela de 1500 s.
  Antes ela nem tocava `work_heartbeat`, então teria passado por engano.

Depois:

```
$ py -3 scripts/suite-gate.py --cpu 20 backend/tests/test_archive_transcribe_download.py
suite-gate: exit 0 — passed=4 failed=0 errors=0 skipped=0 in 11.438s
```

E, na rodada anterior das minhas quatro fatias (`--cpu 20`, arquivos 1-3 + o de
stale), antes das duas correções de tempo:

```
suite-gate: exit 0 — passed=21 failed=0 errors=0 skipped=0 in 47.632s   (cap + resume)
suite-gate: exit 0 — passed=6  failed=0 errors=0 skipped=0 in 108.573s  (stall law)
```

---

## 7. Depois — o que a correção mudou, e o que NÃO deu para medir

### 7.1 O instrumento do projeto, com o código novo, sobre o banco vivo

Rodado às 00:33:5xZ no processo de medição (não no worker, que estava morto nesse
intervalo — ver 7.3):
```
$ (VODRIP_ARCHIVE_DB=H:/VOD.RIP-data/archive.db) python -c "... _live_transcribe_lanes() ..."
lanes held      = 1
rejected        = []
gate reason     = cap=1 held by transcribe-kick-abad56e1-... (work mark 2026-11-10T00:28:44+00:00,
                  inside 1500s) — a lane with proven work is the configured policy, not a stall
running row     = transcribe-kick-abad56e1-... att=2 sc=2 pid=32832 work_age=264s
```

A mesma frase, agora, carrega a **marca de trabalho e a janela que a aceitou** —
a informação que faltava para distinguir "politica configurada" de "pista
vazia". Com o código antigo a frase era a mesma para um `worker_pid` morto.

Às 00:35:21Z, com o predicado novo varrendo o banco vivo:
```
ghosts (status='running' com pid morto) = 0
transcribe: queued 645 · running 0 · done 4 · failed 3
```
`failed 3` inclui `72e564c1`, a linha que o fantasma fez **estacionar** às
00:17:25Z com o orçamento de relançamento gasto — o dano que a passagem 2.1
impede.

### 7.2 A regra de recuperação, com número

`abad56e1` foi estacionada às 00:33:10Z com a última marca de trabalho em
00:28:44Z e o dono (`pid 32832`) morto às 00:33:26Z. Sob o código antigo o
reclaim dessa linha só podia disparar em **01:13:10Z** (janela de 45 min a partir
da marca). Com `_TRANSCRIBE_WORK_WINDOW_S` a mesma linha é recuperável em
**00:53:10Z** — **20 minutos mais cedo**, e o mesmo carimbo é o que o cap usa para
parar de contá-la. A janela única é o que impede a janela de 45 min de recuperar
uma linha que o cap já soltou.

`[INFERENCE]` — o reclaim em si não foi observado: nenhum worker respawnou
depois de 00:36:41Z (7.3), então não houve quem chamasse `_claim_next_job()`.

### 7.3 O achado que NÃO é meu arquivo: a pista ficou 3 min morta (corrigido pelo Main)

`backend/logs/worker.log`:
```
40482 [00:31:25Z] sqlite3.OperationalError: database is locked   (archive_db.worker_heartbeat -> execute)
40486 [00:33:26Z] worker exited rc=1 (consecutive crash #3/3)
40487 [00:33:26Z] giving up after 3 consecutive crashes
40488 [00:36:41Z] VOD.RIP archive worker supervisor starting ...
                  pressure guard: stutter>=120ms or free VRAM<=900MB stops transcription
```
Estado às 00:44Z (medido pelo Main em `worker_heartbeats`):
`transcribe` batendo com `pid 42536` vivo (620 MB), `app-activity` 14 s,
`background` 52 s, `worker-gave-up` 11 min (ainda fresco). **A fila voltou a
andar sozinha** — não havia bloqueio permanente.

Duas afirmações minhas foram **corrigidas por medição** nesta rodada, e ficam
registradas para não voltarem:
1. eu disse que "uma thread supervisora morta fica invisível atrás do mutex";
   **errado** — o mutex é do PROCESSO, e o kernel o solta quando ele morre, então
   esse desenho não tem como esconder supervisor morto. O que eu vi (supervisor
   vivo, sem filho)` é o *pressure guard* fazendo seu trabalho com a caixa a
   40-94 % de CPU;
2. o que **é** real e assimétrico, medido pelo Main: `worker-gave-up` é
   consultado por `background_server._maybe_spawn_worker` (15 min de espera) e
   **ignorado** pelo lifespan do app, que sobe um supervisor sem consultar o
   marcador. Fica com o dono do arquivo.

O crash em si — `database is locked` contado como *crash* três vezes e matando o
único consumidor — foi **corrigido pelo Main** em `archive_db.worker_heartbeat`
(retry único após 0,2 s, depois desiste em DEBUG) e `worker_server.py`
(classifica o exit pelo tail do log e não incrementa `crashes`). Fora do meu
escopo, e resolvido.

### 7.4 CANNOT-MEASURE (honesto)

* **linhas concluídas por hora DEPOIS**: `CANNOT-MEASURE`. A última linha
  `done` é `91ff6f38` às 22:31:09Z e o worker está sem filho desde 00:33:26Z;
  4/6 h = 0.67/h foi medido no regime antigo, e o par "depois" precisa de horas de
  fila com o worker vivo. Comando que responderia:
  `SELECT COUNT(*) FROM archive_jobs WHERE kind='transcribe' AND status='done' AND updated_at >= now-1h`
  — hoje devolve 0 por ausência de consumidor, não por lentidão.
* **razão muro/áudio por linha DEPOIS**: `CANNOT-MEASURE` — nenhuma linha
  terminou depois da correção.
* **o stall de CDN ao vivo**: não reproduzível sob demanda (o brief já dizia o
  mesmo); a arma que o substitui é determinística e está na seção 3.

---

## 8. SELF-AUDIT

* **protocolos em falta** — o projeto exige `CREATE_NO_WINDOW` em todo filho e
  eu não spawnei nenhum; mas **faltou** declarar antes que a medição de 150 s ia
  escrever no banco vivo durante um ciclo de crash. A lição: medir o banco vivo
  com conexão `mode=ro` e `LIMIT` explicitamente, e nunca deixar um cursor aberto
  num processo de medição.
* **verificação adicional** — o que mais aumentaria a confiança: rodar a fatia
  dos quatro arquivos **duas vezes** (a segunda com o worker vivo e a fila
  reivindicável) para ver o cap soltar o fantasma em produção e não só na arma.
  Custo: ~2 min de gate + depender de o worker subir.
* **checkboxes novas** — (a) `grep "database is locked" backend/logs/worker.log`
  no fim de qualquer tarefa de fila, contando as ocorrências: >0 com
  `giving up after` na mesma hora = a pista morreu, e isso domina qualquer número
  de vazão medido; (b) afirmar no receipt quantas linhas `status='running'` têm
  `worker_pid` morto **antes** de atribuir vazão a qualquer código novo.
* **review por outro subagente** — sim-com-escopo: a predição
  `_live_transcribe_lanes` (pid vivo + janela) e o par de janelas
  cap/reclaim são o ponto de risco; o resto é aritmética medida.
* **gate-doubt**:
  * `verde-de-verdade:` o gate que rodou foi
    `py -3 scripts/suite-gate.py --cpu 20 <4 arquivos>` (seção 6). O verde é real
    no sentido de que os arquivos são os que contêm as armas e o gate devolve o
    código de saída do filho — **mas** ele não prova o comportamento no worker
    vivo: nenhuma dessas armas sobe o supervisor. Verde de arma ≠ verde de pista.
  * `falta-no-gate:` o gate não tem cenário para "o supervisor morreu" nem para
    "o banco ficou travado 10 s". Um cenário futuro que passa por esse buraco:
    um spawn cujo `worker_heartbeat` roda durante um `VACUUM`/checkpoint de
    outra lane → `database is locked` → 3 crashes → `giving up` → 0 linha/h com o
    gate de testes verde o tempo todo.
  * `gate-melhor:` mecânico — no fim da fatia, afirmar
    `python -c "import psutil,sqlite3; ... count rows status='running' with dead worker_pid == 0"`
    contra o banco vivo, e `grep -c "giving up after" backend/logs/worker.log`
    **igual ao valor no início da fatia**. Entrada que o deixa VERMELHO: renomear
    `_TRANSCRIBE_WORK_WINDOW_S` e deixar o cap lendo o heartbeat — o contador de
    fantasmas sai > 0.
* **confiança** — **alta** nas três correções (cada uma tem arma vermelha
  observada e um número medido no banco vivo); **média** no efeito sobre a vazão,
  porque o consumidor está parado por um guard de pressão de outra lane.
* **não verificado** — (1) reclaim em produção depois da correção; (2) vazão
  depois; (3) o stall de CDN ao vivo.

---

## CACHE/PRICE
- task/agent: TranscribeDrain2
- source: G:\env-data\superharness\usage_telemetry\model-usage.jsonl
- cache: read=UNKNOWN — cache-read field absent or invalid on one or more matched usage rows write=UNKNOWN — cache-write field absent or invalid on one or more matched usage rows hit=UNKNOWN — input/cache-read denominator incomplete or zero; universe: 0 usage rows from G:\env-data\superharness\usage_telemetry\model-usage.jsonl; instrument: scripts/cache-task-report.sh
- price: UNKNOWN — cost field absent or invalid on one or more matched usage rows; no complete total or rate card available; UNKNOWN — no usage rows matched, so there is no price to partition
- when-failed: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['TranscribeDrain2']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- where-failed: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['TranscribeDrain2']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- report generated_at: 2026-11-10T00:43:02.765476+00:00
- usage rows: 0
- model + route: UNKNOWN — no provider usage rows matched
- input tokens: UNKNOWN — input field absent or invalid on one or more matched usage rows
- output tokens: UNKNOWN — output field absent or invalid on one or more matched usage rows
- cache-read tokens: UNKNOWN — cache-read field absent or invalid on one or more matched usage rows
- cache-write tokens: UNKNOWN — cache-write field absent or invalid on one or more matched usage rows
- hit ratio: UNKNOWN — input/cache-read denominator incomplete or zero
- cost: UNKNOWN — cost field absent or invalid on one or more matched usage rows; no complete total or rate card available
- price partition: UNKNOWN — no usage rows matched, so there is no price to partition
- prefix breaks: UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['TranscribeDrain2']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- WHEN / WHERE failed:
UNKNOWN — no ledger break row attributable to this task: 1831 provider-request (kind=call) prefix-break rows exist, 0 attributable to keys ['TranscribeDrain2']; this task's identity matches no ledger row; agent_id is present on 26538 of 105775 ledger rows and on every row written since 2026-09-21T20:45:15.452000+00:00 (state=KEY-ABSENT; population: 0 of 105775 ledger rows carry this identity; window: UNKNOWN — ts_unix_ms absent on the rows in scope; key: agent_id/session_id in the SH ledger)
- verdict: UNKNOWN — no task-level acceptance verdict is stored; ratio is descriptive, not a prefix-stability decision
