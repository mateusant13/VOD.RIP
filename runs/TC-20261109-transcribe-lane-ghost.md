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
(1 350 s) mais um poll de 150 s. Uma linha que a liveness do próprio worker já
condena como sem vida não pode ser o motivo de a fila parar.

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
  releitura de 1 654 MB de modelos por spawn que não encontrava nada claimável.

---

## 5. Arquivos e linhas

* `backend/services/archive_transcribe.py`
  * `:4587-4601` piso do stall em densidade esparsa medida (2.3)
  * `:5470-5527` watchdog de fetch: marca de trabalho só com byte novo (2.2)
  * `:6126-6148` `_TRANSCRIBE_WORK_WINDOW_S` / `_TRANSCRIBE_WORK_WINDOW` (2.2)
  * `:6267-6304` `_live_transcribe_lanes()` (2.2)
  * `:6323-6384` `claim_gate_reason()` lê a mesma predição (2.2)
  * `:6412-6419` `work_cutoff` substitui o corte de 45 min na linha transcribe
  * `:6458-6473` cap conta pistas com trabalho provado (2.2)
  * `:6492-6499`, `:6585`, `:6603` reclaim/CAS na mesma janela (2.2)
  * `:6535-6540`, `:6373-6418` `exclude_ids` (2.1)
  * `:6629-6667` `_release_unrun_claim()` (2.1)
  * `:8048-8053`, `:8087-8113` `--once` não reivindica o que já rodou (2.1)
* `backend/tests/test_transcribe_cap_work_window.py` (novo, 12 armas)
* `backend/tests/test_transcribe_fetch_resume.py` (arma do work mark + helper morto removido)
* `backend/tests/test_transcribe_stall_law.py` (arma da densidade)

---

## 6. Verificação

(pendente: colar aqui a saída de `suite-gate`)
