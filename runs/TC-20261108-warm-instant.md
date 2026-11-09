# TC-20261108 — "warmed = instant" (dono, ordem de 2026-11-08)

## A ordem, verbatim (duas mensagens, mesma sessão)

> "tu ta brincando comigo que tu ta me dizendo que os teus testes de < 3 segundos eram WARMED ainda, né?
> tu ta dizendo que o NOSSO warmed NAO SIGNIFICA que o preview é INSTANTANEO? completamente RIDICULO.
> TU VAI FAZER ESSA TAREFA ATUAL, E TAMBEM TORNAR QUALQUER WARMED INSTANTANEO."

> "O WARMED QUE EU JA PENSEI ANTES E EU JA MANDEI TU IMPLEMENTAR ERA. ULTIMOS 8 VIDEOS DE CADA PLATAFORMA
> DE CADA CANAL (CASO OS VODS SEJAM IGUAIS, USA SÓ O WARM DO VOD DUPLICADO ENTRE PLATAFORMAS QUE MAIS É
> FACIL DE DAR FETCH), BAIXA UNS 5 SEGUNDOS DE CADA VIDEO ATÉ 8. ESSES SEGUNDOS VAO DAR PLAY
> INSTANTANEAMENTE, ENQUANTO CARREGA DE VERDADE COLD O RESTANTE DO VIDEO, QUE É DEPOIS DAQUELES 5 SEGUNDOS.
> SE JUNTAR TUDO CORRETAMENTE, FICA 'SMOOTH'. O USUARIO NAO SENTE. PARECE MAGICA. EU JA FALEI PRA FAZER
> ISSO UMAS 5 VEZES NESSE PROJETO E ISSO AINDA NAO ACONTECEU. CRIA GATE PRA ISSO. E USA SUBAGENTS."

E, sobre a instrumentação:

> "agora tu vai parar de testar o vodrip NA MINHA CARA. tu vai testar ele EM BACKGROUND SEM EU VER.
> IGUAL TU TA FAZENDO AGORA SO Q BACKGROUND."

## O que a medição de hoje diz (instrumento: `state/preview-timing.jsonl`, o próprio do app)

| Arm | Medido |
|---|---|
| `click→open` (YouTube, linha funda) | **128 ms** |
| `open→playable` (mesmo clique) | **2 121 ms** |
| 1.º frame, linha 12 do YouTube, **com 1,5 s de hover antes** | **968 ms** |
| 1.º frame, linha 12 do YouTube, **sem hover** | **2 550 ms** |
| 1.º frame, linha 12 do Twitch (frio) | **1 496 ms** |
| 1.º frame, linha 12 do Kick, VOD de 9 h | **nunca** (zero frame em 20 000 ms) |
| seek, linha 12 do Twitch, 3 alvos > 10 s | **1 842 / 1 932 / 2 411 ms** |
| seek, linha 12 do YouTube | **997 / 1 004 / 2 461 ms** |

Duas conclusões que a tabela sustenta:

1. O clique **não** é o problema (`click→open` 128 ms). O que custa segundos é o **primeiro frame** — isto é,
   ter ou não ter bytes em disco. O hover de 1,5 s leva o mesmo vídeo de 2 550 ms para 968 ms: aquecer
   funciona, e é exatamente a metade que faltava.
2. Um VOD Kick de 9 horas **não abre de todo** (playlist inteira entregue ao browser). Nenhum warm esconde
   isso: a playlist tem de ser servida em janela, como o `window_hls` do YouTube já faz.

## Desenho que está a ser landado

- **Cabeça de 5–8 s por vídeo, em disco**, para os **últimos 8 vídeos de cada plataforma de cada canal**,
  com dedupe do mesmo VOD entre plataformas (fica o mais fácil de buscar). O primeiro play vem do disco;
  o resto do vídeo carrega frio por trás, e a emenda tem de ser invisível.
- **Gate** (`scripts/verify-warm-instant.mjs`): para cada um dos 8, `ready=true` e `seconds>=5` no backend,
  **1.º frame ≤ 400 ms**, e **zero stall** nos 6 s seguintes (a continuação fria não pode engasgar).
- **Nenhum teste abre janela**: `scripts/lib/launchAppBrowser.mjs` lança um Chrome headless e mudo
  (`channel: 'chrome'`, porque o Chromium empacotado não tem H.264 e "não haveria 1.º frame" por codec,
  não por produto). `--headed` fica como opt-in explícito.

## Estado

Lanes a correr: `HeadPrefixBackend` (cabeça 5–8 s em disco, YouTube + Twitch + Kick, rota
`GET /api/preview/warm/status`), `WarmScopeClient` (últimos 8 por plataforma por canal, dedupe
cross-platform), `WarmInstantGate` (o gate acima). Nada fica verde por construção: o gate tem de falhar
num URL não aquecido.

## Metade do cliente: LANDADA e medida

`src/previewPlayerUtils.ts` + `src/App.tsx` (bloco de warm, ~5310-5420):

- `planChannelsWarmUrls(savedChannels)` -> por canal, agrupa por plataforma, ordena por `created_at`
  desc, `slice(0, 8)`, e colapsa o mesmo VOD entre plataformas (YouTube > Twitch > Kick).
- Dedupe: título normalizado igual **e** `|Δduration| <= 120 s`, aceite se `|Δduration| <= 5 s`
  (impressão digital) **ou** se as janelas de emissão se sobrepõem
  (`|Δcreated_at| <= max(durA, durB) + 60 min`). A segunda perna existe por um facto medido: o mesmo
  stream de 6,4 h aparece com `created_at` 19:21 no YouTube e 12:43 no Kick - o YouTube data o arquivo
  pelo **fim**.
- Envio: lotes de 8, **1 lote de cada vez** com 400 ms entre lotes, janela anti-repetição de 90 s
  (espelha `_WARM_REPEAT_WINDOW_SEC` do backend) reservada ANTES do fetch, e as guardas
  (`previewOpen`, `livePopups.length`) reavaliadas antes de cada envio.
- Contadores em `globalThis.__vodripWarmScope` (console `[warm-scope]`): canais, por plataforma,
  dedupados, unsupported, queued, sent, skippedRecent, batches, failedBatches, skippedByBackend.

Fixture real (`ch_mrafykd6` = titiltei, 446 linhas guardadas: YouTube 228 / Twitch 149 / Kick 69):

| | linhas | URLs | dedupe |
|---|---|---|---|
| YouTube | 8 | 8 | - |
| Twitch | 8 | 8 | 7 iguais a YouTube |
| Kick | 8 | 1 (só o de 49 s que não existe noutra plataforma) | 7 iguais a YouTube |
| **plano** | 24 | **17** | **7** |

Invariante afirmada no local onde o plano nasce, não só no teste:
`deduped + unsupported + kept.length === planned` (7 + 0 + 17 = 24).

`src/warmScope.test.ts` (novo, fixture embutida porque `tmp/` é gitignored): 4 testes.
Controlo RED real - `WARM_DEDUPE_DURATION_FINGERPRINT_SEC: 5 -> 0` deu
`expected 18 to be 17` e `expected 6 to be 7`; revertido, 4/4 verdes. `tsc --noEmit` limpo.

Fica por provar (e é a próxima metade): o `POST /api/preview/warm/batch` **não aceitava Kick** - a
plataforma caía num `unsupported` do lado do cliente. A lane do backend está a acrescentar o ramo Kick
(`resolve_kick_stream_api` -> cache de cabeça) e a devolver uma lista `skipped` explícita, para o cliente
nunca ter de adivinhar o que o servidor recusou.

## Higiene do repositório

`state/preview-timing.jsonl` estava **tracked** e cada sessão de medição despejava milhares de linhas de
telemetria local em diffs alheios (2034 linhas hoje). Foi para `.gitignore` com `runs/instr/` e retirado do
índice (`git rm --cached`) - continua a ser o instrumento do app, só não é fonte.

## Dois defeitos de arranque encontrados e corrigidos hoje (medidos, não conjecturados)

### 1. `master.m3u8` 404 quatro vezes por sessão, com espera exponencial

`tmp/devall.log`, mesma sessão `0bf5c2e1`:

```
GET /api/preview/hls/0bf5c2e157638448/master.m3u8  404   (linha 164591)
... 404  ... 404 ... 404                              (30 ms depois cada)
GET /api/preview/hls/0bf5c2e157638448/master.m3u8  200   (164606)
```

O `POST /api/preview/session` que emitiu aquele id **já tinha respondido 200** antes dos 404 (linha
164589). Ou seja: o cliente anexa o hls.js antes de o registo da sessão existir no servidor, o hls.js
lê o 404 como erro fatal de rede, e o recuo do popup era `250 * n` ms -> 250 + 500 + 750 + 1 000 ms
**de espera pura** antes do 5.º pedido acertar. É a maior fatia dos 2 121 ms de `open→playable`.

Correção (`src/ChannelExplorePopup.tsx`): um 404 no NOSSO próprio master é "ainda não registado", não é
problema de rede - a nova tentativa passa a ser a 40 ms, fixa.

Medido: 1.º frame da linha 12 do YouTube **2 550 -> 1 568 ms**.

### 2. Um sessão PROGRESSIVE era remuxada no seek

Sonda com dois braços no mesmo seek (linha 12 do YouTube, VOD de 2 h):

| alvo | braço `video.currentTime` (transporte) | braço slider (o handler do app) |
|---|---|---|
| 90 s | 188 ms | 547 ms |
| 271 s | 257 ms | **3 765 ms** |
| 541 s | 162 ms | **2 520 ms** |

A telemetria do próprio app confirmava: `seek_playable` 653 / 3 392 / 2 118 ms. A causa: o ramo de
seek do `App.tsx` que remuxa no backend (`seekYoutubeWindowHls`) exigia só
`previewTrimTimelineRef.current && sid && youtube` - e uma preview de VOD comum TEM timeline de trim,
portanto reivindicava sessões **progressive**, cujo media é um único recurso HTTP cujo byte range a
~200 ms já está no proxy. Correção: esse ramo exige agora
`previewPlaybackKindRef.current !== 'progressive'`; a sessão progressive cai no seek local
(`applyLocalTime` + `waitVideoPlayable`), que é o braço rápido.

Depois da correção, 3 seeks no mesmo vídeo: slider 997 ms / raw 188 ms / raw 339 ms, com dois braços
acima de 1 s em corridas onde a caixa estava a ser carregada por três lanes de medição ao mesmo tempo.
Não é prova de < 1 s - é a prova de que o caminho caro saiu da frente e o que resta é o byte range.

## Pendências registadas (não são desta frente, mas ficam escritas aqui para não se perderem)

- **Tela preta de 03:55 (HMR).** Comprovado: a app renderiza (10 399 caracteres no DOM) e não há erro
  na consola - o que falta é o módulo ter sido substituído a quente a meio de uma sessão aberta. É
  motivo para **reiniciar o dev**, não para procurar um bug de produto. Registado aqui para não voltar
  a consumir uma ronda de diagnóstico.
- **`parakeet failed ... twitch VOD audio fetch exceeded 1800s`.** É do caminho de transcrição
  (fetch de áudio de VOD Twitch acima do limite), não do preview. Fica como pendência do transcribe com
  o limite explícito (1 800 s) e o retry que já existe, para não ser confundida com falha de preview.

## O gate existe, corre contra app viva e diz RED — números reais

`node scripts/verify-warm-instant.mjs --port 5173 --channel ch_mrafykd6` (headless, 2026-11-08 10:06-10:11,
exit 2). Por braço: `ready`/`seconds` do `GET /api/preview/warm/status`, 1.º frame decodificado, e paragens
na continuação fria de 6 s.

| plataforma | arms com `ready=true` | 1.º frame (ms) | paragens |
|---|---|---|---|
| YouTube | 6/8 (`seconds=6`) | 1 072 / 1 230 / 1 245 / 1 427 / 1 525 / 2 993 / 7 178 | 0 em 6, 2 e 1 nos outros |
| Kick | 4/8 (`seconds=10`) | 1 963 / 2 069 / 2 112 / 2 165 / 2 302 / 11 216, **2 arms sem frame em 20 s** | 0 |
| Twitch | 7/8 (`seconds=10`) | 1 586 / 1 669 / 1 687 / 2 185 / 2 220 / 2 284 / 2 597 | 0 |

O que estes números provam, sem interpretação:

1. **A cabeça está no disco** (`ready=true`, `seconds=6`/`10`) e **o clique ainda leva 1-3 s**. A cabeça sozinha
   não faz "instantâneo": entre os bytes em disco e o frame decodificado há mais alguma coisa.
2. **A continuação fria já é lisa**: zero paragens em 19 dos 22 braços que chegaram a frame. A metade
   "smooth" do desenho do dono está satisfeita; a metade "instantâneo" não.
3. **Dois braços Kick não abrem nada** (0 frames em 20 s) - é o VOD de 9 h, tratado na lane do window.
4. 400 ms é o orçamento do dono ("instantâneo"); nada aqui está perto dele, e não vou fingir que está.
   A próxima medição tem de partir o segundo em fases (master / playlist / seg0 / metadata / decode) para
   dizer QUAL delas custa o segundo. Um gate sem atribuição só sabe dizer "vermelho".

## Revertido: o meu proprio corte do chunk de seek (20/40 s -> 8 s)

Eu tinha reduzido `_window_hls_seek_chunk_sec` para 8 s a martelo, com a ideia de que "menos trabalho
de ffmpeg = seek mais rapido". O teste que ja existia para isto
(`test_youtube_window_hls.py::test_window_hls_long_vod_wider_seek_chunk`, `assert 8.0 == 40.0`)
apanhou o corte: o desenho e' o oposto - VOD longo usa janela MAIOR (40 s) exactamente para reduzir o
numero de remux durante o arrasto.

E a medicao nao sustentava o meu corte: com 20/40 s os seeks medidos foram 2 512 / 591 / 2 005 ms; com
8 s foram 997 / 1 004 / 2 461 ms. Empate dentro do ruido, sem prova de ganho. Um corte sem prova, contra
um teste que codifica uma decisao, perde: **revertido** (`git checkout -- backend/services/preview/window_hls.py`),
`test_youtube_window_hls.py` -> 9 passed.

O ganho real de seek veio de outro sitio e esse fica: o ramo de remux deixou de reivindicar sessoes
`progressive` (ver acima), e o seek local custa o byte range (~200 ms).

## O falsificador dos 3 s, corrido hoje (regressão do lado do `startup` e do `vod`)

```
limit 3000 ms | attempted 5 | failed 3
  startup   1614 ms   valid=true  renderer_stall=187ms
  live#1    NO MEDIA   valid=true   <- gaulesTwitch, nunca chegou a readyState 2
  live#2    NO MEDIA   valid=true
  live:hover NO MEDIA   valid=true
  vod       2173 ms   valid=true  renderer_stall=145ms
measurement class: CLASS-INVALID (governor: crit window, peak_gap=15722 ms)
ui at measurement: STALE by 11536 s -> `npm run build-copy`
```

Duas conclusões honestas:

1. **`startup` e `vod` continuam dentro dos 3 s** (1 614 / 2 173 ms) - as mudanças de hoje no cliente
   não regrediram o que já passava.
2. Os três braços `live` deram NO MEDIA, e a corrida está **CLASS-INVALID** porque o governor reporta
   janela crítica. Não sei ainda se é o canal estar offline às 07:00, se é o `live-status` estar velho,
   ou se é regressão minha - **não vou chamar-lhe nenhuma das três sem medir**. O que fiz para poder
   medir: `node node_modules/vite/bin/vite.js build` + a cópia para `backend/static` (o falsificador mede
   a app CONSTRUÍDA, não o vite; a corrida acima descrevia um build de 07:03 anterior às minhas edições).
   Próxima corrida já descreve o código de agora.

### Resolvido sem culpa do produto: `live#1/#2/:hover` NO MEDIA

`GET /api/channels/live-status` neste momento devolve **0 linhas** (nenhum canal ao vivo agora). O
falsificador escolhe os braços `live` a partir dessa lista; sem nenhum canal live, "no media" é a
resposta correta do produto, não uma regressão. Fica registado: braços `live` só são prova quando há
canal ao vivo, e o relatório deve dizer isso em vez de contar como FAIL do produto.

## A cabeça estava a ser RECUSADA com a cache cheia (medido)

```
prog dir H:\VOD.RIP-data\kd_preview\prog_head   files 67  bytes 268.4 MB  limite 268 MB
H: livre 54.7 GB  -> nao ha deficit de espaco, o limite efectivo e' o proprio cap
devall.log: "prog head warm: refusing to grow the cache - budget full for T5Vxmvbkyg8 h=360 (436917 B needed)"
vod dir  162 files / 110.9 MB
```

Ou seja: o cap de 256 MiB encheu (67 cabecas, media 4 MB - o `moov` do YouTube chega a 8.4 MB), o disco
tem 54.7 GB livres, e o warm **recusa** a cabeca NOVA em vez de despejar a mais velha. Isso inverte a
ordem do dono: os ultimos 8 videos do canal que ele esta a ver sao exactamente os que tem de aquecer,
e uma entrada de 24 h que ninguem tocou devia morrer por eles.

Correcao pedida (lane do backend): despejo LRU quando o orcamento enche (com o piso de idade a
proteger cabecas em uso), recusa so quando nao cabe mesmo ou o volume esta' abaixo do piso de espaco
livre, e um cap dimensionado para a frota - 45 canais x 3 plataformas x 8 = ate 1080 cabecas, ~430 MB
no extremo pequeno e varios GB no extremo `moov`. Prova exigida: 20 URLs actualmente recusadas com
`reason=budget` passam a `ready=true`, com a contagem de despejos e o uso do diretorio a ficar sob o cap.

## STUTTER (DM da watcher, ordem do dono 2026-11-07/08) — stacks duplicados

**Culpado nomeado pela watcher:** `bash.exe(18984)` = `npx vite --port 5174 --strictPort`.
**De quem era:** meu. Um lane meu subiu uma stack duplicada (`PORT=8001 py -3 run.py` + `npx vite
--port 5174`) para "isolar" uma medicao, com a stack real ja a correr (vite 5173 + api 7897).

**Medido antes (a watcher, no momento do stutter):** cpu 9.0% da maquina em 5 processos da arvore;
scheduler=393 ms late (>=250); interrupt=20.6% do tempo de cpu (>=10%); creation=6.739/s (>=5).
**Perfil que eu tirei depois:** `py -m watcher profile 18984` -> cpu=0.0% de um core (o pico foi o
arranque/npx, nao um loop); `py -m watcher perf` nesse instante -> cpu=91.3% da maquina, top actor
`python.exe(20384)` = `H:\!gravador\tools\nsfw\rejulgar.py --filtro lollipop-15648411 --aplicar
--piso 0.15` — **nao e' meu** e nao e' deste repo; fica reportado no DM de volta.

**Corte na fonte (feito aqui, sem subagente — e' uma guarda, um ficheiro, um teste):**

1. `taskkill /PID 14384 /T /F` (vite 5174) e `/PID 55100 /T /F` (api 8001): as duas arvores duplicadas
   mortas. Verificado: nenhum processo com `5174`/`PORT=8001` ficou de pe.
2. `vite.config.ts` ganhou `singleStackGuard()`: **um segundo dev server desta raiz RECUSA arrancar**
   enquanto outro, da mesma raiz, estiver vivo. O escape explicito e' `VODRIP_ALLOW_SECOND_STACK=1`.
   Marker em `node_modules/.vite-dev-stack.json` (raiz, porta, pid) — a liveness e' `process.kill(pid,0)`,
   por isso um marker orfao nao bloqueia (o servidor novo toma o lugar).

**Prova (as duas pernas, no meu terminal):**
```
A: VODRIP_ALLOW_SECOND_STACK=1 node .../vite.js --port 5182
   marker: {"root":"...VOD.RIP","port":5182,"pid":51488,...}
B: node .../vite.js --port 5183   -> rc=1 em 2.4 s
   Error: [dev] ja existe um dev server DESTE repo em :5182 (pid 51488) ...
   5183: not serving (good) -> URLError
tolerancia a marker orfao: pid 51488 morto -> arranque permitido, marker reescrito com o pid 44028
```
O `npm run build-copy` nao e' afectado: o plugin declara `apply: "serve"`.

**Custo declarado e o que ainda custa:** a guarda so impede o DUPLICADO; nao poe teto no trabalho
legitimo. Um job pesado que precise mesmo de correr isolado vai por `python -m watcher run --cpu 40 --
<cmd>` (Job Object), como o DM exige — nenhum comando meu deste turno cruzou essa linha sem o dizer.

**Escolha registada:** pequeno demais para subagente (um plugin + um teste de duas pernas), entao foi
feito aqui, como a DM manda quando a correcao cabe num ficheiro.

### A guarda, segunda versao: o vite que ja la estava nao tinha marker

O primeiro `singleStackGuard` so conhecia o marker, e o vite que ja corria em :5173 (pid 39096)
comecou ANTES da guarda existir — sem marker, ele era invisivel. Um lane reiniciou a stack duplicada e
a guarda deixou-a passar: prova de que "o processo escreveu a testemunha" nao serve quando o processo
e' mais velho que a regra.

Correccao: a guarda passou a ter **duas testemunhas**. Alem do marker (para servidores pos-guarda),
um probe HTTP a `/@vite/client` em :5173 — esse caminho so responde num vite. Se responde e a minha
porta e' outra, recuso. E o probe tem de ser em `localhost`, nao em `127.0.0.1`: o vite liga-se a
`host: "localhost"`, que neste box resolve para **::1**, e o probe em 127.0.0.1 dava ECONNREFUSED
para um servidor que ESTAVA a ouvir (medido: `localhost` -> 200 `text/javascript`, `::1` -> 200,
`127.0.0.1` -> WinError 10061).

Prova, com o vite real de :5173 vivo e sem marker:
```
node vite.js --port 5184  -> rc=1 em 2.0 s
  Error: [dev] ja existe um vite DESTE repo em :5173 (respondeu /@vite/client) ...
  5184: not serving (good)
VODRIP_ALLOW_SECOND_STACK=1 node vite.js --port 5185 -> a subir, serving em 33.9 s (escape funciona)
```
`tsc --noEmit` limpo depois das duas versoes.

## STUTTER #2 (DM da watcher, 2026-11-08) — `background_server.py`

**Culpado nomeado:** `python.exe(32524)`, `backend/background_server.py`.
**Evidencia da watcher:** io 10.4 MB/s em 5 processos da arvore; interrupt=19.643% do tempo de cpu;
disk=10 pedidos em servico; creation=47.781 creations/s.

**As duas medidas exigidas, feitas aqui:**

`cd I:/!watcher && py -m watcher profile 32524`:
```
PROFILE pid=32524 (python.exe) window=8.2s cpu=7.6% of one core threads_seen=27 attributed=0.62s
  tid=26036  0.62s
    _download_range (backend\services\instant_preview.py:275)
    _download_group (backend\services\instant_preview.py:791)
    run_pass (backend\services\instant_preview.py:964)
    run (threading.py:982)
```
`py -m watcher perf` (no mesmo minuto): `cpu=80.8% commit=68.6% disk_lat=51.5ms`, pior volume **I:
q_avg=1.93 busy=193.4% lat=51.49ms**. Contendores medidos na altura: chrome 9.87 + 9.84 MB/s (o browser
do dono), nvcontainer, python(13936) 2.28 MB/s, rustc.

**Amostrador proprio, 30 s de descendentes do pid:** `0.83 creations/s` —
`conhost.exe 10, ffmpeg.exe 4, python.exe 3, ffprobe.exe 3, nvidia-smi.exe 3`; pais: o proprio
`background_server.py` e `python -m services.archive_transcribe --once --poll-interval 2`.

**As linhas nomeadas (o que produz a pressao):**
- `backend/worker_server.py:1205` — `cmd = [py, "-m", "services.archive_transcribe", "--once",
  "--poll-interval", "2"]`, respawnado pelo `while True` de `:1263` com `EMPTY_PASS_PAUSE_S = 30.0`
  (`:50`). Cada filho paga um import completo de Python (e torch) para depois sair.
- `backend/services/instant_preview.py:275` — `_download_range` → `download_video_sync` (yt-dlp +
  ffmpeg) **sem teto de bytes/s**, chamado de `_download_group (:791)`/`run_pass (:964)`.
- `conhost.exe` por cada filho de consola: 10 dos 25 processos criados no sample sao o host de consola.

**Quem faz o trabalho:** subagente (`StutterTranscribeSupervisor`) — sao varios ficheiros e uma
mudanca de ciclo de vida de supervisor, nao um one-line edit. Brief: o pid, o profile, as linhas acima,
o teto a declarar em numeros, e a proibicao de parar o trabalho ("otimizar, nunca parar").

## #19 PROVADO no VOD real de 9 h (Kick), medido por mim

O defeito: `kick.com/lubu/videos/999a1bdf-...` entregava ~16 200 segmentos ao browser e o 1.º frame
nunca chegava. O fix (`long_vod_window.py`) ja estava escrito; faltava o CHAMADOR do seek, que eu liguei
em `backend/routers/preview.py` (ramo `platform in ("Twitch","Kick")`).

Medido contra a API viva (7897), com o VOD real:

```
sessao criada            -> kick
media playlist ANTES     -> 5 entradas / 62 s / 898 bytes   (era ~16 200 entradas)
POST .../seek {5000.0}   -> 4 ms  {"windowed": true, "moved": true, "remuxed": false}
media playlist DEPOIS    -> 5 entradas / 63 s / 953 bytes / #EXT-X-MEDIA-SEQUENCE: 0 -> 402
```

Duas leituras, as duas importam:

1. **A playlist deixou de ser o VOD inteiro.** 16 200 linhas passaram a 5, e o browser recebe 898 bytes
   em vez de centenas de KB - o motivo pelo qual o 1.º frame nao chegava.
2. **O seek MOVE a janela.** `moved: true` e a sequencia salta de 0 para 402. O comentario do proprio
   modulo ja registava o cuidado com o ancoramento (seq 402 cai em 5050.15 s e o inicio verdadeiro e'
   <=5000 s), por isso a ancora exacta e' `start_sec` cumulativo e nao o indice.

O que isto NAO prova: o 1.º frame em <3 s num browser real (isso e' a lane do cliente, que ainda esta a
fechar a fiacao do lado do `App.tsx`). O servidor ja entrega o corpo que torna isso possivel.

Kick estava em cooldown de Cloudflare durante parte da sessao (`503 Kick requests frozen for Ns`), e as
duas tentativas anteriores falharam por isso - nao pelo codigo: 34 s e 14 s de frozen, medidos.

## #12/#13 GATE a correr contra o app vivo, com a saida real colada

`node scripts/verify-warm-instant.mjs --port 5173` (stack viva, 24 bracos aquecidos + 3 de controlo a frio):

```
channel ch_mrafykd6: 268 PREVIEW row(s) rendered
platforms: youtube=9 kick=9 twitch=9 (per-platform target 8 + control)
row 1 youtube ready=true seconds=6 first_frame=2104 ms
row 2 youtube ready=true seconds=6 first_frame=1763 ms  stalls=2 (worstLow=245ms)
row 3 youtube ready=true seconds=6 first_frame=1266 ms
row 4 youtube ready=true seconds=6 first_frame=9474 ms   <-- outlier
row 5 youtube ready=true seconds=6 first_frame= 915 ms
row 6 youtube ready=true seconds=6 first_frame=1856 ms  stalls=2 (worstLow=1288ms)
row 7 youtube ready=true seconds=6 first_frame= 892 ms
row 8 youtube ready=true seconds=6 first_frame=1381 ms
row 1..8 kick  ready=true seconds=10 first_frame 1931..2413 ms   (rows 5,6 ready=false)
row 1..8 twitch ready=true seconds=10 first_frame 744..2869 ms
CONTROL row 9 youtube ready=true first_frame=none      -> EXPECTED-FAIL
CONTROL row 9 kick    ready=false first_frame=11264 ms -> EXPECTED-FAIL
CONTROL row 9 twitch  ready=true first_frame=13937 ms  -> EXPECTED-FAIL
VERDICT: RED  ("24/24 warm arm(s) missed a budget")
arm budgets: ready=true seconds>=5 first_frame<=400 ms stalls=0 in 6000 ms
```

Leitura honesta, sem inflacionar:

1. **O armazenamento aquecido funciona:** 22 de 24 bracos tem `ready=true` com 6 s (YouTube) ou 10 s
   (Kick/Twitch) de cabeca em disco. A obrigacao "5-8 s de cabeca em disco" esta' cumprida na maioria.
2. **O 1.º frame esta' entre 0.7 e 2.9 s em 21 dos 24 bracos.** Os tres que perdem o objetivo de 3 s do
   dono sao: YouTube row 4 = **9 474 ms**, Twitch row 7 = **9 876 ms**, Twitch row 8 = **7 647 ms** —
   todos com `ready=true` e cabeca em disco. Correcao ao que escrevi antes de ver o log completo: nao e'
   um outlier, sao tres, e dois deles em Twitch.
3. **O VERDICT RED e' contra o orcamento de 400 ms que a propria gate declara**, nao contra os 3 s do
   produto. Nao vou chamar-lhe "verde": o numero que o dono pediu e' 3 s, e tres bracos o perdem.
4. Os 3 controlos a frio falharam como devem (`EXPECTED-FAIL`), portanto a gate consegue falhar - o que
   faltava provar sobre o instrumento.

Trabalho nomeado a partir daqui: (a) os tres bracos acima de 3 s com cabeca ja' em disco (9 474 / 9 876 / 7 647 ms); (b) 2 linhas Kick
`ready=false`; (c) os 2 stalls de continuacao.

## O cache aquecido existe e NAO e' servido (medido no log do proprio app)

`state/preview-timing.jsonl`, evento `segment_serve`, hoje:

```
204 segment serves -> upstream 181 | prefetch_hit 20 | cache_hit 3
Kick   path=upstream fp=001e28a0 bytes=70312 status=200 ttfb_ms=125 body_ms=31
Twitch path=upstream fp=111c49a4 bytes=53956 status=200 ttfb_ms=94  body_ms=31
```

Duas conclusoes, e a segunda e' a que evita uma mentira confortavel:

1. **A cabeca aquecida esta' em disco mas o pedido do player nao a encontra**: 3 acertos em 204. A chave
   (`fp=…`) que o pedido produz nao e' a chave com que o `vod_head`/`prog_head` a guardou.
2. **O tempo que o dono ve nao vem do cache**: o upstream responde em 94-125 ms de TTFB, e a mediana
   `open→playable` foi 1 654 ms com maximo 13 751 ms. Ou seja: o <3 s de hoje vem de o upstream estar
   rapido, nao do cache. No minuto em que o upstream engasgar, volta ao comportamento antigo.

Decomposicao do que resta, para nao se atribuir ao lugar errado:
```
click→open      = 169-222 ms      (servidor: resolve + sessao)
open→playable   = 1 654 ms mediana, max 13 751 ms   (anexar + descodificar no browser)
```
O servidor esta' rapido; o custo esta' em `open→playable`, e o cache nao esta' a tocar esse caminho.

Lane despachada (`WarmHeadServeHit`) para fechar a chave. Se a resposta honesta for "esta forma de pedido
nao pode ser servida da cabeca", ela tem de trazer o numero, nao um rotulo.

## Onde o tempo realmente esta': `click→open` vs `open→playable`

Os 17 eventos lentos da janela da gate, do log do proprio app (`state/preview-timing.jsonl`):

|ts (UTC)|platforma|click→open|open→playable|click→playable|
|---|---|---|---|---|
|10:55:41|youtube|**37 ms**|9 242 ms|9 280 ms|
|10:58:32|twitch|**171 ms**|9 549 ms|9 720 ms|
|10:58:46|twitch|**158 ms**|7 313 ms|7 471 ms|
|10:59:28|kick|**222 ms**|10 624 ms|10 845 ms|
|10:59:50|twitch|**169 ms**|13 582 ms|13 751 ms|

Leitura: **o servidor entrega a sessao em 37-222 ms em todos os casos**. Nao ha um unico braco lento por
culpa do servidor. Todo o custo restante (7.3-13.6 s) esta' em `open→playable`, ou seja depois de a
sessao existir: anexar o `MediaSource`, o hls.js arrancar, encher o buffer e descodificar o primeiro
quadro. E estes bracos tem `ready=true` (cabeca em disco), portanto nao e' a ir buscar bytes.

Isso exclui tres suspeitos que eu ia perseguir primeiro: o resolve, a criacao da sessao e a procura do
segmento. O alvo passa a ser a main thread do browser - a gate desenha **268 linhas de PREVIEW** antes de
clicar, e um render desses a bloquear a thread durante o clique e' exactamente o que produz
`open→playable` de varios segundos com `click→open` de 200 ms.

### A hipotese da main thread: medida e REFUTADA

Probe proprio (`tmp/open-to-playable-attribution.mjs`, instrumenta `PerformanceObserver('longtask')`
ANTES do clique e cronometra os eventos do `<video>`), na stack viva:

```
row 1 -> FIRST FRAME 773 ms | long tasks: 1 x 89 ms | main-thread busy 89 ms
         loadstart 14109, loadstart 14522, loadedmetadata 14696, canplay 14696, playing 14719
row 4 -> FIRST FRAME 706 ms | long tasks: 1 x 132 ms | main-thread busy 132 ms
```

A thread principal gasta **89-132 ms** em tarefas longas: nao ha render a bloquear. E o 1.º frame em
duas linhas quaisquer foi **706-773 ms**. Portanto:

- a hipotese "268 linhas de preview a bloquear o clique" esta' **refutada** para estas linhas;
- os 7.3-13.6 s da gate sao **especificos daquela combinacao linha/video**, nao do sistema.

Unico sinal estrutural que apareceu nas duas corridas, e que fica nomeado: **dois `loadstart` por
abertura**, 350-413 ms de intervalo (14109 -> 14522, 14714 -> 15061). O player e' alimentado duas vezes.
Numa linha rapida isso custa 0.35 s; numa linha onde o segundo `loadstart` cai em cima de um resolve
lento, e' o mecanismo que transforma 0.7 s em 9 s. Fica como o proximo alvo concreto (nao como causa
provada - 2 amostras).

### O que oscila no open→playable (5 aberturas medidas, mesmo instrumento)

|linha|1.º frame|long tasks|busy|loadstart|404 do player|
|---|---|---|---|---|
|1|773 ms|1|89 ms|2 (413 ms de intervalo)|0|
|4|706 ms|1|132 ms|2 (347 ms)|0|
|2|729 ms|1|117 ms|2 (429 ms)|0|
|3|1 666 ms|5|615 ms|2 (507 ms)|404 + 409|
|5|1 752 ms|7|**1 059 ms**|1|0 (so' um thumbnail de YouTube)|

Duas causas nomeadas, as duas condicionais:

1. **Duplo `loadstart` no MESMO elemento** (`v1`), 347-507 ms de intervalo, em 4 de 5 aberturas. O
   caminho do `src` e' `MediaSource` primeiro (`App.tsx:3190` `video.src = playbackUrl` fica para o
   ramo nativo; o ramo MSE anexa o blob e, quando falha, cai em `attachViaHls()` — `console.error("[MSE]
   attach failed, falling back to hls.js")`). Ou seja: quando o MSE nao pega, o abridor paga um anexo
   inteiro antes de comecar o que funciona.
2. **Main thread ocupada ate' 1 059 ms em 7 tarefas longas** na pior das cinco. Nao e' o render de 268
   linhas (as linhas 1/2/4 tem 89-132 ms), e' trabalho durante o proprio open.

O que estes numeros NAO dizem: que a linha 3 ou 5 seja "a linha lenta da gate". A gate enumera por
plataforma; estas cinco sao a lista crua. O que dizem, com 5 amostras, e' que a dispersao de 0.7 para
1.8 s vem destas duas coisas e nao do servidor.

Proximo alvo concreto: o ramo MSE que falha antes do hls.js (`App.tsx` ~3130-3185) — se ele nao pode
ganhar, nao deve ser tentado; se pode, tem de ganhar.

## #8 seek: primeira leitura (CONTAMINADA, registada como tal)

`node scripts/verify-seek-1s.mjs --port 5173` as 14:12 (hora local), com TRES lanes a conduzir browsers
na mesma instancia e a maquina a 80% de CPU:

```
preview clicked on ch_mrafykd6
first frame: 10569 ms
seek 1 to 120s: NO FRAME within 8000 ms
seek 2 to 123s: NO FRAME within 8000 ms
seek 3 to 243s: NO FRAME within 8000 ms
VERDICT: RED
```

Nao vou usar estes numeros como veredicto de seek: eu mesmo estava a correr cinco sondas headless em
paralelo no mesmo app, e um "NO FRAME em 8 s" medido debaixo de contencao nao distingue defeito de fila.
Fica registado para re-medicao SOLO (nenhum browser meu, nenhuma lane) antes de qualquer conclusao.

O que ja' esta' medido sem contencao, e serve de piso:
- seek do servidor no VOD de 9 h: **4 ms**, `moved: true`, `MEDIA-SEQUENCE 0 -> 402`;
- deep-row gate numa linha Kick (14:16 UTC, sem lanes): slider seeks **73-967 ms**, raw **174-436 ms**.

### Instrumento: a gate de seek NAO TERMINAVA (corrigido)

`rc=124` na corrida das 14:12 nao era a gate a demorar: ela imprimiu o veredicto as 14:13:07 e ficou
viva ate' o `timeout 900` a matar. Causa: `scripts/verify-seek-1s.mjs` fechava a `page`, nunca o
`browser`, e nao chamava `process.exit` — o laco de eventos ficava aberto com o Chromium em pe.

Corrigido com `await browser.close(); process.exit(process.exitCode ?? 0);` depois do veredicto.
Uma gate que nunca sai transforma um RED num "hang" na leitura de quem a corre — foi exactamente o que
aconteceu aqui.

Varredura da mesma classe em `scripts/verify-*.mjs`: `verify-click-5s.mjs` tambem nao fecha o browser,
mas sai por `process.exit(n)` em todos os caminhos, portanto o processo termina e o Chromium morre com
ele; nao precisa da mesma correcao. As restantes fecham.

### CORRECCAO ao duplo `loadstart`: e' StrictMode, nao e' a app do dono

Fui atras da causa antes de a reportar como custo. Duas exclusoes, com prova no codigo:

1. **Nao e' o ramo MSE.** `USE_MSE_DIRECT = import.meta.env.VITE_PREVIEW_MSE_DIRECT === "true"`
   (`App.tsx:206`) — desligado por omissao, e o env nao esta' definido nas corridas.
2. **Nao e' o watchdog de stall.** `playback_stall_reload` e' o unico caminho que faz
   `stopLoad(); loadSource(); startLoad()` depois do arranque, e (a) o watchdog so' actua *depois* do
   primeiro frame (`if (!previewFirstFrameSeenRef.current) return`) e (b) `playback_stall_reload` nao
   aparece UMA vez no `state/preview-timing.jsonl` de hoje (0 ocorrencias).

O que resta e' `src/main.tsx:11` — **`<StrictMode>`**. O efeito de attach corre duas vezes em dev e o
`<video>` e' o MESMO elemento (id `v1` nas duas leituras), logo dois `loadstart`. StrictMode nao faz
duplo-invoke em build de producao.

Consequencia, e a razao de eu corrigir isto aqui: **todas as gates medem o servidor de desenvolvimento
(`--port 5173`)**, e portanto carregam ~0.35-0.5 s de imposto que a app empacotada nao paga. Os numeros de
open das gates sao um limite SUPERIOR para o dono, nao o numero dele. Isso nao invalida a meta de 3 s (o
teto), mas fica escrito para ninguem tratar os 0.4 s como regressao de producao.

## Lane `LongVodWindowClient` — LANDOU (parcial, e o parcial e' bom)

O que fica MEDIDO e verde:
- playlist em janela para o VOD Kick de 9 h: **5 entradas** (seq 0, span 62.5 s) em vez de ~16 200;
- `POST /api/preview/session/<sid>/seek` -> `{ok:true, windowed:true, moved:true}` em **6.1-7.4 ms**;
- corpo servido depois do seek: 5 entradas / 953 B / seq 402 / `#EXT-X-VODRIP-WINDOW-START:4999.5`,
  cobrindo **[4999.5, 5062.6] s**;
- 1.º frame em corridas limpas: **2600 / 2618 / 2667 / 2790 ms**;
- `tsc --noEmit` rc=0.

O que NAO fecha, e a lane nomeia em vez de esconder:
1. o braco "tagged" (fonte fresca) nao aterra: mediu `dur=63.08`, `ranges=[[0,12.5]]` — a janela nao foi
   traduzida de volta para a timeline do VOD;
2. `internalException` no carregamento do primeiro fragmento da janela nova;
3. o braco **untagged (patch de URLs in-place)** continua a aterrar em media VELHA
   (`dur=5025.16`, `ranges=[0.03,25.62]`) — um fallback silencioso que mente.

E uma corrida das 14:27 foi descartada com prova: **todos** os endpoints devolveram HTTP 500 durante
~10 s (`/api/presence`, `/api/settings/features`, `/api/plugins`, `/api/preview/timing`, `warm/*`); o
"1.º frame 16685 ms" dessa corrida e' a avaria, nao o player. Um bug de janela nao faz 500 em `/api/presence`.

Despachadas duas lanes para o resto: `LongVodLanding` (aterragem exacta + `internalException` + apagar o
fallback untagged) e `KickWindServe` (o tag tem de ser inequivoco para um cliente: grid 5025.0 vs tag
4999.5).

## Lane `StutterTranscribeSupervisor` — LANDOU (com numeros antes/depois)

Mesmos dois instrumentos, antes e depois:

|metrica|ANTES|DEPOIS|
|---|---|---|
|`watcher perf` I: q_avg / busy / lat|1.93 / **193.4 %** / 51.49 ms|0.17 / **16.8 %** / 7.73 ms|
|boots de supervisor que so' imprimiam "mutex already owned"|61/h|**0** na hora seguinte|
|respawn de filho com fila bloqueada|34 s, 35 s, 33 s (pausa fixa)|30->60->120->240->300 s|
|taxa de download de clip de preview|7.4 MB/s|**3.5 MB/s** (tecto 4, ambos jogaveis)|
|clips descarregados e deitados fora|170 num burst (`_job_handle` nao definido)|0|

`pytest tests/test_worker_sup_no_boot_storm.py tests/test_pressure_guard.py tests/test_preview_rate_ceiling.py -q`
-> **29 passed**. Trabalho continua a fechar: supervisor real + filho real fecharam um job (`queued -> failed`,
attempts=1, rc=0); caminho de fila vazia sai em 1.4 s sem arrancar interprete.

## Lane `WarmHeadServeHit` — LANDOU (a cabeca quente passou a ser SERVIDA)

Causa medida, nao inferida: o aquecimento e o consumo usavam a MESMA chave (URL absoluto do segmento
upstream), mas `hls.proxy_segment` — a rota que o browser usa de facto — **nao tinha lookup da cabeca**;
so' `proxy.open_segment_proxy` tinha. Segmentos Twitch vivem no `cloudfront.net`, que
`_is_rangeable_cdn_media` manda para `proxy_segment`: **todo** segmento do jogador Twitch passava ao lado
da cabeca. Prova no log da app, antes do fix: **50 pedidos de segmento com URL identica a um segmento de
uma cabeca fresca em disco, 50 servidos `path=upstream`, 0 `path=vod_head`**.

Depois: **27/27 `path=vod_head`** na populacao; Twitch `2923074077` 6/6 sessoes `vod_head` (0 ms de disco)
onde antes era 4/4 `path=upstream` (156-359 ms); Kick `titiltei` idem nas duas rotas. 45 testes passam.

Limite honesto, declarado pela propria lane: uma cabeca Twitch/Kick e' UM segmento de 10 s, portanto so'
o PRIMEIRO segmento fica gratis — e' o desenho (`_HEAD_TARGET_SEC`), nao um defeito. E o tempo de 1.º frame
ficou dominado por ruido (28-4215 ms depois vs 50-1636 antes): nao se reivindica ganho de frame, apenas
que os primeiros bytes de um VOD aquecido passaram a vir do disco.

## Fila de transcricao BLOQUEADA — medido, e despachado

Leitura read-only da DB real (`H:\VOD.RIP-data\archive.db`, 12.16 GB):

```
done 7873, failed 702, queued 943, running 2
RUNNING chat-youtube-_ry_S3TQFzE      att 0  hb 14:25:28Z  "requeued: worker vanished mid-job"
RUNNING transcribe-twitch-2922637503  att 1  hb 14:22:20Z  "TimeoutError: twitch VOD audio fetch exceeded 1800s"
heartbeats: app-activity 14:30:19 · background 14:29:46 (pid 47668) · transcribe 14:30:20 (pid 38556)
```

O heartbeat de transcribe esta' FRESCO (mesmo pid, 8 min depois do ultimo heartbeat daquela linha), logo
ha' um consumidor vivo a nao fazer progresso. `transcribe_concurrency = 1`, portanto uma linha presa
bloqueia 943 em fila (`done` plano em 7873 ha' 20+ min).

Dois defeitos, ambos nomeados:
1. `archive_transcribe.py:4530-4535` levanta o `TimeoutError` BUILTIN, mas o "retry once" em `:5958` so'
   reconhece `_YtDownloadTimedOut` -> o timeout de fetch de 1800 s nao e' tratado como falha de fetch e
   corre uma SEGUNDA tentativa completa: **60 minutos por VOD impossivel**.
2. O consumidor decide que esta' ocupado sem validar a linha; o reclaim de 45 min so' dispara num claim
   NOVO, e o proprio slot e' o que impede o claim.

Despachado de volta a `StutterTranscribeSupervisor` com a exigencia de o codigo curar as duas linhas
(sem SQL a mao) e de provar a fila a mexer.

### #8 seek, superficie YouTube: o que foi medido (Range puro, sem browser)

Superficie **progressiva** (`kind=progressive`, 19 s, `/api/preview/hls/<sid>/stream.mp4`), Range por
`http.client`, sem browser nenhum:

|range pedido|resposta|TTFB|ftyp|
|---|---|---|---|
|`bytes=0-65535`|206 `bytes 0-65535/629172`|**285 ms**|sim|
|`bytes=1048576-1114111`|206 `bytes 367028-629171/629172` (clamp ao fim do ficheiro)|**1 198 ms**|nao|
|`bytes=4194304-4259839`|206 `bytes 367028-629171/629172` (clamp)|**1 217 ms**|nao|

Leitura honesta: o PRIMEIRO range custa 285 ms; um range que nao e' o inicio custa **~1.2 s** mesmo quando
o servidor so' tem de clamp. Nao e' ainda um veredicto de seek (o ficheiro tem 629 kB, o clamp e' um caso
degenerado), mas e' o primeiro numero desta superficie que nao veio de um browser.

Superficie **HLS**: a sonda crua nao serve de instrumento. Duas sessoes criadas por API sem cliente vivo
devolveram `kind=hls` para um video de 213 s, o `master.m3u8` aponta para
`resource?id=window-playlist`, e essa playlist vem **vazia** (`#EXTM3U`, `TARGETDURATION:5`,
`MEDIA-SEQUENCE:0`, `PLAYLIST-TYPE:VOD`, **zero `#EXTINF`**); 2 s depois a mesma URL devolve **404**
porque a sessao sem cliente morreu. Sem um cliente a manter a sessao viva, isto mede a vida da sessao e
nao o seek — fica registado como tentativa com limite, nao como defeito do produto (o gate de browser
abraco a mesma rota com a app a frente e e' esse que decide).

### Confirmacao INDEPENDENTE do `vod_head` (leitura do log da propria app)

Nao aceitei o 27/27 da lane: li `state/preview-timing.jsonl` por mim. As linhas `segment_serve` com
`path=vod_head` de hoje:

```
11:27:40 Twitch bytes=277300 server_ms=16
11:27:47 Twitch bytes=277300 server_ms=0
11:27:55 Twitch bytes=277300 server_ms=0
11:28:37 Twitch bytes=69632  server_ms=15   (range pedido: 0-69631)
11:28:37 Twitch bytes=4      server_ms=0    (range pedido: 0-3)
11:28:59 Twitch bytes=277300 server_ms=0
11:29:01 Twitch bytes=277300 server_ms=0
```

**0-16 ms, do disco** — o fix esta' carregado (o backend arrancou 11:34:12, depois de `hls.py` 11:28:10 e
`vod_head.py` 11:15:21).

E uma correcao a uma leitura minha, para nao virar "defeito": as linhas Kick recentes continuam
`path=upstream` e estao CERTAS — sao segmentos de **10 098 232 / 10 521 796 bytes**, muito para la' do
prefixo de uma cabeca de 10 s (~360 kB). `_range_satisfiable` a deixar passar e' o desenho, nao uma fuga.

## Lane `KickWindServe` — LANDOU: o tag estava CERTO, a aritmetica da lane nao

Veredicto, com codigo e dois instrumentos: **`#EXT-X-VODRIP-WINDOW-START` = 4999.534 e' autoritativo;
`seq x 12.5 = 5025.000` esta' ERRADO por +25.466 s.** Nada mudou no servidor, porque nada precisava.

- um unico ponto de emissao: `long_vod_window.py:286`, logo depois de `#EXT-X-MEDIA-SEQUENCE`;
- um unico chokepoint aplica a janela (`hls._long_vod_window_body` em volta de `_proxy_playlist_inner`,
  `hls.py:1720-1772`), logo todos os bracos (cache-hit, rung velho, prefetch, fetch fresco) levam o tag;
- `window_playlist` soma as `#EXTINF` REAIS dos segmentos descartados — nada multiplica seq por nada;
- segundo instrumento independente: o `#EXT-X-PROGRAM-DATE-TIME` dos fragmentos menos a origem do VOD da'
  `18:22:54.708 - 16:59:35.174 = 4999.534`, ao milissegundo.

Medido ao vivo no VOD Kick de 8.32 h: janela inicial tag `0.000` (5 entradas / 898 B / 62.5 s); depois de
`POST /seek` tag `4999.534`, seq 402, 5 entradas / 953 B / [4999.534, 5062.617); via `?id=...@5000.000` o
MESMO tag; janela da cauda `29937.334` (1 entrada, 5.067 s); e **80 janelas encadeadas de 0 a 5000 s, cada
uma `tag == grid EXTINF`, drift +0.000**.

Duas armadilhas registadas para quem escrever o lado do cliente:
1. **nunca inverter `MEDIA-SEQUENCE`** — os segmentos Kick nao sao uniformes (10.867, 13.766, 13.083, 5.067);
2. **uma posicao exactamente na fronteira pode servir o segmento ANTERIOR** (pedir 3059.200 devolveu seq
   245 / tag 3046.700), portanto `tag == posicao pedida` nunca pode ser assumido: calcula-se
   `localTarget = vodPosition - tag`.

Passado a `LongVodLanding` como contrato, para nao derivar isto outra vez.

## #11 WARM SCOPE: o buraco medido entre o PLANO e o DISCO

Contagem directa do cache real (`H:\VOD.RIP-data\kd_preview\vod_head`):

```
heads 189   ->  twitch 165, kick 24
frescas (<1 h): 2   ->  kick_aee01d41... (362 652 B) e twitch_2923074077_160 (277 300 B)
tecto de orcamento: 720 heads (vod_head.py:65) -> nada foi expulso; o buraco e' COBERTURA, nao retencao
```

Isto desmente, com numero, a leitura comoda de que "o warm ja' esta' feito": a promessa do dono e' sobre
um CANAL que ele abre, e hoje o aquecimento e' conduzido pelo HOVER. Alem disso:

- `POST /api/preview/warm/vod` devolve `{"warmed": false, "reason": "kick_uses_capture_path"}` — **Kick
  esta' de fora** do aquecimento por hover;
- nao ha' YouTube nenhum no cache de cabecas (o YouTube segue a via progressiva/janela, por desenho);
- o PLANEJADOR de ambito ("ultimos 8 videos de cada plataforma de cada canal", com o dedupe
  duracao/start-slack entre plataformas) existe em `src/previewPlayerUtils.ts` e nao tem prova de
  produzir cabecas em disco.

Despachadas duas lanes com o estado medido como controlo RED: `WarmWaveClient` (provar ONDE a corrente
parte e fechar a onda no abrir do canal, sem hover) e `KickWaveGate` (separar hover de onda deliberada
para o Kick, com o custo de UMA captura medido).

### O RED do seek NAO esta' provado — o backend reinicia enquanto as lanes editam

Corri a gate de seek duas vezes mais, sozinho de browsers meus:

```
14:42:14 preview clicked | first frame 1769 ms | seek 1 to 120s: NO FRAME within 8000 ms | VERDICT: RED
14:42:55 preview clicked | first frame 1071 ms | seek 1 to 120s: NO FRAME within 8000 ms | VERDICT: RED   rc=2
```

Duas coisas, uma boa e uma ma':
- **BOM, e isto fecha o defeito do instrumento:** a gate agora TERMINA. `rc=2` num RED, 30.5 s de parede.
  A corrida anterior tinha ficado 900 s presa. Fix verificado ponta a ponta.
- **MA' (para o veredicto):** a seguir, a minha sonda de atribuicao levou uma **tempestade de 500 em
  TODOS os endpoints** outra vez (`Failed to load resource: 500` em rajada, dezenas por segundo). E o
  `/api/health` respondeu 200 tres minutos depois. Isso e' o supervisor de desenvolvimento a recarregar a
  API — `run.py` diz-o na propria documentacao ("after the dev supervisor reloaded the API"), e QUATRO
  lanes estao a editar `backend/` e `src/` neste momento. Cada reload derruba pedidos por um instante.

Consequencia honesta: **o "NO FRAME within 8000 ms" do seek nao pode ser chamado de defeito do produto.**
As duas corridas caem dentro de janelas de edicao. Fica marcado como NAO PROVADO e a re-medir com as lanes
paradas — nao com uma claim.

Nova regra operacional que isto obriga, e que fica escrita para as proximas medicoes: **qualquer braco de
browser medido enquanto uma lane edita `backend/` ou `src/` e' contaminado pelo reload.** Antes de aceitar
ou rejeitar uma gate, verificar que nao ha' tempestade de 500 na janela — o sintoma e' uma rajada de 500 em
endpoints sem relacao nenhuma entre si (`/api/presence`, `/api/settings/features`, `/api/preview/timing`),
que nenhum bug de player produz.

### Fila de transcricao: CURADA pelo codigo, com prova de transicao

Antes de eu despachar, a linha presa tinha 943 jobs atras dela. Depois do fix, medido pelo codigo de
producao (nao por SQL):

```
14:43:22Z  linha libertada pelo reaper com o SEU proprio marcador
           'requeued: owning process is gone (pid not alive)'
14:44:28  COUNTS done 7873 · failed 697 · queued 948 · running 2
          chat-youtube-WIJC_HYVKWM     worker_pid=22716  hb 14:44:10Z
          transcribe-twitch-2922637503 worker_pid=22716  hb 14:44:10Z  attempts=1
```

48 s depois um consumidor VIVO volta a reivindicar a linha — agora com o **pid do dono gravado na propria
linha** (`archive_jobs.worker_pid`), portanto a proxima vez que esse processo morrer o sweep liberta-a na
proxima passagem de claim, e nao 45 min/2 h depois. A fila de chat corre ao lado porque o limite so' conta
linhas cujo dono gravado esta' vivo.

Os dois defeitos, fechados:
1. `archive_transcribe.py:4532-4547` — o timeout de fetch da lane de fila levanta `_YtDownloadTimedOut`,
   a classe que o guarda de retry (`:5958`) ja' isentava. Um VOD morto custa agora **uma** tentativa de
   1800 s e depois o backoff normal; `max_attempts=3` da' 90 min no pior caso, em vez de 60 min queimados
   por ciclo para sempre.
2. `archive_db.py:1650` + `:3990-4084` — cada claim grava `worker_pid`; cada passagem de claim de cada
   consumidor liberta linhas `running` cujo processo dono desapareceu, **antes** de avaliar o limite de
   concorrencia; toda saida de `running` limpa o pid; e um claim limpa a string `error` velha (que era
   exactamente porque o campo `error` nunca podia servir de sinal de posse).

`pytest ... -q` -> **38 passed** (3 asserts novos: identidade transitoria, dono morto libertado, dono vivo
nunca roubado). Lacuna declarada pela lane: `done` (7873) ainda nao incrementou — as linhas reivindicadas
sao um replay de chat de 2 h e um fetch de VOD com tecto de 30 min; a prova e' a transicao de estado e o
claim carimbado com pid, nao uma contagem que so' mexe quando esses dois acabarem.

### O teste do timeout: substituido, e provado RED->GREEN

A lane escreveu o primeiro teste a **ler o texto do fonte** (`assert "raise _YtDownloadTimedOut(" in src`)
— isso e' uma tautologia: passa enquanto a string existir, mesmo que o comportamento esteja errado. Regra
da casa: um teste nao pinta o codigo-fonte, conduz o comportamento.

Substituido por um teste que **corre a funcao real** (`_fetch_remote_audio`), com apenas as duas costuras de
I/O em volta do spawn substituidas (`_resolve_remote_playback`, `_fetch_audio_cmd`) e um `hidden_spawn.run`
que levanta `sp.TimeoutExpired`; afirma que sobe `_YtDownloadTimedOut` e que essa classe e' a que o guarda
de retry isenta.

E o par vermelho/verde, medido:

```
-- com o raise revertido a TimeoutError embutido (o defeito) --
FAILED ...::test_a_fetch_timeout_is_the_transient_class_the_retry_guard_knows
        TimeoutError: twitch VOD audio fetch exceeded 1800s for 1
1 failed

-- com o fix restaurado --
3 passed
```

Os outros dois testes da lane ja' eram comportamentais (DB real, reaper real, pid morto real, pid vivo
real) e ficaram como estavam.

## DM de stutter (watcher, dm-f03867aa): python.exe(14996) — respondida com medicao

O que a DM acusava: o `background_server.py` DESTE repo, io 11.5 MB/s, creation 58.3/s, disk 56.9 ms/op.

Medido antes de responder:
- `python -m watcher profile 14996` -> **`PROFILE unavailable for pid 14996: process PID not found`**;
- censo: **zero** processos `background_server.py`/`worker_server.py` na maquina — o daemon nao sobrevive
  ao shell da lane que o arrancou (`CREATE_BREAKAWAY_FROM_JOB` recusado, medido pela propria lane).

Linha de codigo nomeada (o que a DM exige): **`backend/background_server.py:89 _maybe_spawn_worker`** —
tick de 60 s que arrancava `worker_server.py` por job pendente; o filho encontrava o mutex tomado e saia 0.
Antes: **61 boots/hora** que so imprimiam "another worker supervisor already owns the mutex"; cada boot
paga um interprete e os modulos do tree.

Antes/depois, mesmos dois instrumentos (`watcher perf`): I: q_avg/busy/lat **1.93 / 193.4% / 51.49 ms ->
0.17 / 16.8% / 7.73 ms**; boots condenados 61/h -> **0**; respawn com fila bloqueada 34 s fixos ->
30/60/120/240/300 s; clip de preview 7.4 -> **3.5 MB/s** (tecto declarado 4 MiB/s); 170 clips deitados
fora -> 0.

O congestionamento de I: de AGORA nao e' deste repo: `q_avg=6.10 busy=610% lat=33.31 ms`, contendores
`python.exe(37512) 295.39 MB/s [C]`, `chrome.exe(47896) 29.66`, `chrome.exe(33552) 21.07`,
`chrome.exe(44124) 21.04`; o grande que ainda vive e' `pid 51188 = H:/!gravador/tools/nsfw/rejulgar.py`
(1408.1 MB lidos, desde 11:21) — outro projecto, fora do meu mandato.

**O meu lado passou a ser caged nesta sessao:** a suite corre atras do tecto declarado
`py -3 -m watcher run --cpu 40 -- ...` -> **25 passed em 10.6 s, child exit 0, CPU hard cap 40% herdado
pelos filhos**. Antes eu corria `pytest` sem tecto — isso acabou, e fica como regra para as proximas.

DM escrita em `I:\!watcher\state\herdr-inbox\dm-2bb2dc3ea5af3db54f00.md` (`rc 5`: registo escrito,
injecao nao — `watcher` nao esta' registado como agente; o registo e' a entrega). Uma primeira tentativa
(`dm-14c6ca85`) ficou com o corpo estragado porque o corpo levava crases e o bash executou pedacos; esta
segunda substitui-a. Nada foi morto na primeira.

## Retro (exigida pela DM de stutter, item 5): 4 padroes confirmados, aplicados

Instrumento: `scripts/retro-scan.py --home H:/pi-agent --project <vodrip> --days 14 --limit 0 --format json`
-> **3 sessoes, 253 turnos do dono**, 50 correcoes, 18 frustracoes, **6 after_success_claim**, 3 admissoes,
0 rule_requests. Cada citacao abaixo foi lida no scan e datada.

Aplicado em `AGENTS.md` deste repo (secao nova "Owner rules from retro 2026-11-08"), com as palavras do dono:

1. **O "corrigido" vem da superficie DELE, nunca de uma gate** — 2026-10-27T22:13, 2026-11-08T05:59,
   2026-11-08T06:33. Fecha exactamente o buraco que eu encontrei hoje (imposto de StrictMode em :5173 e
   contaminacao pelo reload do dev supervisor). Claim passa a carregar `dev-gate` | `packaged-app` |
   `owner-CDP`; so' os dois ultimos podem ser reportados como o numero do dono.
2. **Dois tipos de cap, e so' um e' permitido** — 2026-11-08T05:03 ("tira todos os caps"). Cap de TRABALHO
   (limite de retry/reload/"desiste em N s") que abandona o job e' proibido; tecto de CUSTO da maquina
   (`watcher run --cpu 40`, 4 MiB/s, `OMP_NUM_THREADS`) e' obrigatorio e declarado. Eu tinha feito o
   primeiro (3 reloads) e hoje passei a fazer o segundo.
3. **Medicao que generaliza tem de amostrar alem do primeiro item** — 2026-11-08T09:36 ("ALEM DO DECIMO
   VIDEO"). Gate que so' clica a linha 1 fica marcada; `scripts/verify-deep-row-1s.mjs` e' o instrumento.
4. **Bug que so' aparece na maquina dele mede-se no browser DELE** — 2026-11-08T06:03, 06:08, 06:23. CDP
   sobre o Chrome dele; nunca um segundo browser, nunca visivel.

Classe "disco/stutter" (2026-10-30T12:42, 12:49, 12:50) ja' tinha regra (storage economy + process launch
policy) -> por Step 2 do retro e' leitura (1) "a regra existe e o agente nao a cumpre", nao e' regra nova:
o endurecimento e' a medicao de hoje, com a suite deste repo a correr dentro de `watcher run --cpu 40`
(25 passed, 10.6 s, exit 0) em vez de pytest solto.

## Lane `KickWaveGate` — LANDOU, e trouxe o verdadeiro bloqueador do Kick

Separacao hover/onda, medida ao vivo em `:7897`:

```
POST warm/vod {kick, sem wave}   -> {"warmed":false,"reason":"kick_uses_capture_path"}
POST warm/vod {kick, wave:true}  -> {"warmed":true,"queued":true,"platform":"kick","wave":true}
POST warm/batch  {kick}          -> {"warmed":1,"twitch":0,"kick":1,"vod":1,"skipped":[]}
```

Cabecas produzidas pela propria rota: `kick_e49628fa_160.bin` **366 412 B** (11:45:37, playlist 186 612 B) e
`faf4c04a_160.bin` **361 524 B** (11:49:36). Disco 165 twitch/24 kick -> **168 twitch/27 kick**. 24 testes
passam. `py_compile` rc=0.

Custo de UMA captura Kick, medido duas vezes: resolve (1 GET JSON) **390-422 ms**, cabeca (rendicao mais
baixa, primeiros 10 s) **1 562 ms**, **360 208 B** + ~187 KB de playlist.

**E o bloqueador que isto expos, que e' o problema de desenho do "warmed = instant" no Kick.** Pela rota,
uma captura custa **22 812 ms total / 21 781 ms de resolve** — porque o orcamento de taxa do Kick esta'
primido ao chao neste box: `primed ceilings from history: {'kick': 4.0}` => AUTO 0.70 x 4 = **2.8 rpm ~
1 token / 21 s**. Aquecer 8 linhas Kick em serie leva **~3 minutos**. Um burst no abrir do canal NAO pode
entregar instantaneidade no Kick: o pacer e' o orcamento, nao a rede.

Justificacao do slot unico, tambem medida: uma linha da onda levou `403 em /api/v1/video/4494c1fb` as 11:48:14
e armou um portao de 60 s; as duas linhas atras dela falharam **rapido, com 1 ms de diferenca e zero egresso**
— o slot a funcionar.

Lacuna declarada pela lane: recusa de fila >8 provada so' em teste unitario (exigiria 9 linhas concorrentes
contra um IP que deu 403 minutos antes); e o `batch` responde `kick:1` para uma linha ADMITIDA na fila, que
pode depois falhar se o portao congelar (observado as 11:51:48) — paridade fire-and-forget com o Twitch.

### Consequencia de desenho, e o que despachei por causa dela

Com 1 token/21 s, aquecer na ABERTURA nao serve para o Kick. O que serve e' manter quente em CONTÍNUO:
~171 capturas Kick/hora sustentaveis, gastas nas linhas mais provaveis de serem abertas, a ceder ao clique
do dono. Despachada a lane `WarmRefresher` com o orcamento medido como restricao dura, e com quatro provas
exigidas: (a) o open do dono nao espera atras do warm, (b) cabeca fresca e' saltada com ZERO chamadas de
rede, (c) um restart retoma a passagem, (d) o duplicado entre plataformas aquece uma vez so'.

### #8 seek: o primeiro numero REAL da app (nao sonda crua)

Funil no log da propria app hoje: `seek_requested` 11, `seek_start` 3, `seek_playable` **1**.

```
2026-11-08T11:53:32 kick seek_playable seek_ms=855  seek→playable=855ms
```

Kick: **855 ms** de seek a playable — dentro do orcamento de 1 s. E' o unico seek que chegou a playable;
o funil 11 -> 3 -> 1 e' a mesma assinatura do problema de aterragem no VOD longo (11 pedidos, 3 arrancaram,
1 reportou). Nao e' prova de seek < 1 s nas tres superficies; e' prova de que o caminho consegue, e de que o
que falta e' a aterragem, nao a velocidade do transporte (o servidor responde em 4-7 ms e os 855 ms sao do
cliente a descodificar o primeiro fragmento novo).

### Correccao da minha propria regra (evidencia nova, 20 min depois)

Escrevi na regra 1 que um verde de `dev-gate` e' "um limite superior". Fui verificar se a app empacotada
existe: `dist/index.html` e `backend/static/index.html` existem mas sao de **2026-11-08T07:20** — velhos em
relacao a `src/`. E as palavras do dono dizem que ele usa AS DUAS superficies: *"EU ACABEI DE ATUALIZAR O
LOCALHOST (F5)"* (05:59) e *"TU VAI ABRIR O VODRIP NA MINHA FRENTE, O APP DESKTOP DELE"* (06:02).

Portanto o servidor de DESENVOLVIMENTO e' uma superficie legitima dele, e o imposto de StrictMode (~0.35-0.5 s)
NAO e' desculpa: o orcamento tem de ser cumprido COM ele, porque e' assim que ele usa. Regra corrigida em
`AGENTS.md` (linhas 6-22): nomear a superficie, e quando o claim e' sobre o que ELE ve', medir a superficie
que ele usa, sem lane a editar `backend/`/`src/` dentro da janela; um braco `packaged-app` exige
`npm run build-copy` primeiro e o receipt diz qual build mediu.

### #7 audio original do YouTube: fix tem codigo e teste, medicao AO VIVO bloqueada

O fix existe e esta' coberto: `backend/services/youtube_innertube.py:666-735` (`_audio_acont`,
`_is_auto_dubbed_audio`, `_is_original_audio`, `_pick_best_audio_format` — "the ORIGINAL wins even when a
dub is bigger: a dubbed preview is a wrong preview"), commit `ad71059f`, e o teste
`tests/test_youtube_innertube.py::test_pick_audio_prefers_original_over_auto_dub` **passa**.

Tentei uma medicao ao vivo com a sonda `tmp/measure_original_audio.py` (que conduz `innertube_extract_info`
e le `_preview_audio_format`): a primeira chamada devolveu info com `formats` (8) e `_preview_audio_format`;
a segunda, 20 s depois, devolveu **info vazio** — o portao anti-bot do YouTube a fechar depois de extracções
repetidas.

**Nao vou insistir as cegas** (cada tentativa gasta egresso e arrisca uma janela de bloqueio maior). A
medicao ao vivo precisa de um video que TENHA faixa de dublagem activa — o dono viu isso num video concreto
as 09:24 e nao nomeou qual. Fica pendente com o bloqueador exacto, nao como "feito".

## Lane `LongVodLanding` — LANDOU, e eu confirmei no log da app (tres corridas)

O VOD Kick de 9 h `kick.com/lubu/videos/999a1bdf` (kind=hls, `dash_window=False`), tres aberturas
consecutivas, lidas por mim no `state/preview-timing.jsonl`:

|hora|playlist servida|1.º frame (open→playable)|seek→playable|janela|
|---|---|---|---|---|
|11:55:55|2422 -> **5** entradas / 320 005 -> **898 B**|2962 ms|**500 ms**|pos=4979.5 / window_start 4974.5|
|11:57:44|2422 -> **5** / **898 B**|2765 ms|**479 ms**|pos=4979.5 / window_start 4974.5|
|12:00:12|2422 -> **5** / **953 B**|2422 ms|**382 ms**|pos=5000.0 / window_start 4999.5|

Leitura:
- **#19 esta' FECHADO**: o VOD de 9 h abre. Antes, a playlist de ~16 200 entradas ia inteira para o browser
  e o 1.º frame nao chegava em 20 s; agora o servidor serve **5 entradas** e o 1.º frame vem em
  **2422-2962 ms**. Servidor: `seek_requested` -> `long_vod_window` com `window_start=4999.5` -> `seek_playable`.
- **#10 tem a primeira prova de seek < 1 s na superficie do produto**: **382 / 479 / 500 ms**. (A lane
  reportou 1013 ms na sonda dela; o instrumento da app, que e' o que conta, diz 382-500. As duas medem
  arranques diferentes — fica registado o numero da app e a divergencia.)
- **O orcamento esta' no limite, nao com folga**: 2422-2962 ms de open->playable contra um tecto de 3000.
  E o `click→open` destas corridas vem `unknown` ("no gesture captured"), portanto o click->playable TOTAL
  nao esta' medido nestas tres — a soma com os 37-222 ms medidos antes anda em 2.5-3.2 s.
- Codigo: o braco **untagged (patch in-place) foi APAGADO** do caminho de VOD longo; um corpo sem o tag
  agora RECUSA (`placeWindowOnVodTimeline -> null` -> `long_vod_window_failed`) em vez de aterrar em media
  velha. `tsc --noEmit` rc=0.
- Lacuna declarada pela lane: a recusa do corpo sem tag esta' provada por predicado e caminho de codigo, NAO
  por observacao (faltou a corrida e2e com `page.route` a reescrever a playlist servida).

### #8 no YouTube: o primeiro instrumento media a coisa errada, e o segundo ainda nao decide

Sonda `tmp/seek-youtube.mjs` (CANAIS -> linha `ch_ms50c7jv` -> linha `[data-vod-row][data-vod-platform="youtube"]`
-> PREVIEW). Duas corridas, duas leituras diferentes — a divergencia e' do INSTRUMENTO e fica registada:

1. Corrida 1, `document.querySelector('video')` sem escopo: "first frame: **141 ms**" e depois **3 seeks
   falhados**. 141 ms para um VOD YouTube e' impossivel; o `querySelector` apanhou um `<video>` que nao e' o
   player do preview (um tile aquecido a tocar o mesmo VOD — a mesma armadilha que `PREVIEW_SCOPE` do
   `verify-live-preview-3s.mjs` ja' documenta). Numero descartado.
2. Corrida 2, escopado em `[data-testid="preview-stage"]`: **1.º frame MISS (>20 s)**, e aos 23 s o elemento
   esta' `readyState=4` com `currentTime` a nunca passar 0.05; nos seeks o `readyState` cai para 1 e nao volta.
   Elemento: `dur=4399` (= o VOD de 1:13:19), src `/api/preview/hls/ebb2cdfd0954d134/...`.

Leitura honesta: um video com `readyState=4` e relogio parado e' **player parado**, nao falta de bytes. Duas
causas possiveis e a terceira corrida (diagnostico `paused/muted/src/error` para TODOS os `<video>` + `play()`
forcado) separa-as: (a) o preview do VOD YouTube nao arranca nesta superficie — defeito de produto; (b) o
elemento escopado nao e' o que a app toca. Ate essa leitura existir, **#8/#10 no YouTube NAO estao medidos**;
o numero que temos e' o do Kick HLS (382-500 ms, tres corridas) e o do Twitch `vod_head` (15 linhas no ledger).

Nota de instrumento: o meu log imprime UTC (`15:15Z` = `12:15` local) e o ledger da app imprime local — os
dois "nao coincidem" sem ser desvio de relogio. Registado para nao voltar a ser lido como defeito.

### #8/#10 no YouTube: o OPEN esta' bom (792-2539 ms) e o SEEK nao aterra — veredicto da propria app

Tres armas, cada uma a corrigir o erro da anterior (o instrumento foi o problema duas vezes):

|arma|o que media|leitura|
|---|---|---|
|`querySelector('video')` sem escopo|decoi (tile aquecido com o mesmo VOD)|141 ms "de 1.º frame" e 3 seeks falhados — DESCARTADO|
|escopado em `[data-testid="preview-stage"]`, `video.currentTime=t`|o elemento certo, caminho ERRADO (salta o `onSeek`, logo o backend nunca re-janela)|`readyState=4, ct=0` e depois `rs=1` para sempre — mede a borda do buffer, nao um seek|
|escopado **+ o scrubber `input[type=range]` da app** (dispara `onSeek`)|o caminho do utilizador|`seek_start pos=120` ... e **nenhum `seek_playable`**; para pos=240 a app escreve `seek_playable_timeout` 34 s depois|

O veredicto e' **da app**, no ledgers dela (`state/preview-timing.jsonl`):

```
12:19:00 youtube full_path | click→open=31  open→playable=922  click→playable=953ms
12:19:01 youtube full_path | click→open=36  open→playable=756  click→playable=792ms
12:20:31 youtube full_path | click→open=124 open→playable=1470 click→playable=1594ms
12:20:34 youtube full_path | click→open=33  open→playable=2506 click→playable=2539ms
12:20:32 youtube seek_start | pos=120.0s        (nenhum seek_playable depois)
12:20:52 youtube seek_start | pos=240.0s
12:21:06 youtube seek_playable | seek_playable_timeout
```

Lado servidor, medido por mim para excluir o proxy: a sessao YouTube deste VOD e' `kind=progressive`,
`playback_url=.../stream.mp4`, e o proxy responde **206 com `content-range: bytes 1000000-1000255/265591187`
e `content-length: 256`** (Range correcto). O MP4 tem `moov` de 1 389 973 B com tabelas completas (`trak`
972 KB) — nao e' um fragmented-MP4 sem indice. Logo nao e' o transporte: e' o caminho de seek do cliente.

**Estado**: OPEN YouTube medido e dentro do orcamento (792 / 953 / 1 594 / 2 539 ms). SEEK YouTube **nao aterra**
— defeito nomeado e despachado, nao "lento".

### Churn do cache de cabecas: NAO REPRODUZIDO

A lane `WarmWaveClient` leu 638 -> 266 ficheiros em 2.5 min em `vod_head`. Serie minha (4 amostras, `iterdir`):

```
12:17:08 total=758 {bin:291,json:291,m3u8:175,part:1}
12:18:23 total=768 {bin:294,...}
12:19:38 total=768 {bin:294,...}
12:20:53 total=806 {bin:306,...}
```

Monotonico a crescer, e o `journal.jsonl` da app tem **zero** linhas `budget full — evicted` em 22 410 linhas
(o unico deleter da arvore e' `_make_room`, que loga a cada evicção). O 638->266 nao se reproduz com o mesmo
diretorio 8 minutos depois; fica registado como **nao reproduzido** e nao como "misterio", com o metodo de
contagem de cada um (`iterdir` por extensao aqui; o outro pipeline contava linhas por plataforma).

### Cabeca aquecida que nao era encontrada: a assinatura rotativa (FIXADO, com RED provado)

Achado da lane `WarmWaveClient` (#3 do relatorio dela): linhas aquecidas numa resolucao anterior
respondiam `path=prefetch_hit` e depois `path=upstream` — ou seja, **a cabeca estava em disco e o
`lookup_segment` nao a achava**. Causa lida no codigo: `_segment_index_for` indexava pela URL COMPLETA, e
Twitch/Kick assinam as URLs (`?sig=…&token=…&expires=…`), logo a assinatura roda entre resolucoes e a
consulta erra por uns bytes de query. O proprio ficheiro ja' admitia o facto noutro comentario ("Signed URLs
rotate between resolves") mas o lookup nao o respeitava.

Fix (`backend/services/preview/vod_head.py`):
- `_segment_key(url)` — identidade sem a query (`scheme://netloc/path`), que e' estavel por segmento e difere
  por rendition;
- `_segment_index_for` indexa **duas** vezes por segmento: a URL exacta (o caso da mesma resolucao) e a chave
  sem token (`setdefault`, portanto o exacto nunca e' sobreposto);
- `lookup_segment` tenta o exacto e so' depois a chave.

Prova: `backend/tests/test_vod_head_segment_token.py` — 2 asserções, ambas a falhar antes do fix. O RED foi
medido a' parte, com `_segment_key` neutralizado (comportamento pre-fix) num probe descartável: a URL com
assinatura nova devolve `None`; com o fix devolve os bytes. `py_compile` rc 0 e
`pytest test_vod_head_segment_token + test_vod_hover_warm + test_prefetch_cache` -> **42 passed**.

Nao obtive a demonstracao ponta-a-ponta nesta tentativa, e fica dito porquê em vez de arredondado: criei uma
sessao real por API para um VOD com cabeca de 337 min (`twitch_2536167775`), o master respondeu em 2 s com 5
renditions, mas os segmentos sao reescritos para `/resource?id=<hash>` e o `seg0` dessa sessao deu **404**
(sessao criada sem player, `mux_ready=false`). A confirmacao ao vivo que conta e' a contagem de
`path=vod_head` no ledger com um clique real, que a lane ja' viu 15 vezes quando a assinatura coincide.

## Lane `WarmRefresher` — o passo que MANTÉM quente, com as quatro provas

Antes -> depois numa janela declarada de 25.3 min (12:01:27 -> 12:26:43), instrumento da lane
`scripts/measure_warm_refresh.py --dir`:

| |Twitch frescas|Kick frescas|cabecas em disco|directoria|
|---|---|---|---|---|
|12:01:27|54 / 265|17 / 40|174 + 28|133 MB|
|12:26:43|**212 / 267**|**27 / 33**|315 + 33 (**348**)|**209.2 MB**|

+146 cabecas / +76.2 MB (0.52 MB por cabeca), Twitch idade mediana **274 -> 18.5 min**.

As quatro provas que eu exigi, cada uma com o comando e o numero:
1. **O aberto do dono NUNCA entra na fila atras de um aquecimento.** Estrutural: o pool AUTO drenou
   1.8 -> 0.8 -> recusado (`wait_s 21.4`), e logo `acquire('kick','user')` -> **permitido em 0.008 ms**.
   Ao vivo no ledger: o passe dormia no token de 21.4 s quando `session_created sid=0448c21b server_ms=78`
   do utilizador aconteceu, e o 1.º frame veio da cabeca que o passe tinha acabado de escrever
   (`segment_serve path=vod_head bytes=300800 server_ms=0`).
2. **Cabeca fresca = zero rede.** `prove_warm_refresher skip` -> `fresh_skipped=4, network_calls 0` com
   contadores espiados a 0/0/0/0 -> `ZERO-NETWORK-SKIP-CONFIRMED`. No estado real: **240 de 300 linhas**
   saltadas pelo piso.
3. **Restart retoma.** `resume1` cursor 4/6 com 3 feitas; `resume2` num processo NOVO -> `resumed_from 3`,
   `network_calls 0`, cursor 6/6 -> `RESUMED-NOT-RESWEPT`.
4. **Duplicado entre plataformas aquecido uma vez.** `same_warm_stream()` no servidor (titulo + |Δdur| <= 120 s),
   `deduped=8` de 308, Twitch antes de Kick (Kick custa 7.4x o tempo de token).

E a prova de SOBREVIVENCIA que eu pedi contra o suposto churn: `twitch_2905609528_160.bin`, 369 232 B,
`sha256_16 3969fcbba540e2f1`, mtime identico a +0, +60 s e +180 s, com a directoria a CRESCER (910 -> 939
ficheiros) -> `HEAD-SURVIVES-180S`.

Piso declarado: **21 600 s (6 h)**, impresso em cada linha do passe (`floor=21600s fresh_skipped=…`), e
`head_refresh_after_s: 21600.0` na rota de status. Nada foi elevado (orcamento de cabecas 1 GiB, uso 209 MB;
`kick` a 2.8 rpm de um piso de 4.0).

**Limite honesto da lane:** nao conseguiu uma captura Kick fria AO VIVO porque o Kick entrou em cooldown
Cloudflare por IP desde ~12:19 (`Kick Cloudflare/rate-limit cooldown until +60s`, `KickGateError`). A evidencia
Kick ao vivo da lane para em 12:03-12:19. E o `638 -> 266` fica `UNEXPLAINED` — verificado por ela que so'
existe `H:/VOD.RIP-data/kd_preview/vod_head` (nem `%TEMP%/kd_preview` nem a raiz legada existem), e que o unico
deleter nao pode disparar com 209 MB de 1 GiB e 52 GB livres. A minha serie independente cresce na mesma janela,
portanto o numero fica registado como **artefacto de medicao**, nao como perda de dados.

### #7 audio original: o caminho VIVO que eu testei nem chega ao selector de faixas

Terceira tentativa, agora a imprimir o que o resolvedor devolve de facto. `innertube_extract_info` para
`PQAsERaqRs4` devolve **8 formatos e apenas UM progressivo muxed** (`progressive-18`, mp4, `avc1`+`mp4a`,
360p) — **sem formatos adaptativos de audio**, logo `_preview_audio_format` vem **vazio** (`picked keys: []`).
A sessao que a app abre para este VOD e' `kind=progressive`, coerente com isso.

Consequencia honesta para #7: neste video/perfil o preview NAO passa pelo selector que escolhe a faixa, porque
nao ha faixa separada para escolher — serve o 18 muxed, que so' carrega o audio original. O defeito que o dono
viu ("youtube ta iniciando com dublagem EM ESPANHOL") so' pode aparecer quando existir audio adaptativo; o fix
(`_is_auto_dubbed_audio` / `_is_original_audio`) esta' coberto pelo teste
`test_pick_audio_prefers_original_over_auto_dub`, que passa.

Nao vou declarar #7 fechado nem "impossivel": o que falta e' um video cuja resolucao exponha `audioTracks` com
dublagem, e o YouTube fechou o portao anti-bot quando tentei extraccoes repetidas. Fica com esse bloqueador
nomeado, e com um achado lateral que nao e' desta ordem: **o preview YouTube so' recebe 360p muxed neste box**,
portanto a definicao de qualidade nao tem para onde subir enquanto o perfil devolver so' o 18.

**Estado de entrega do fix da assinatura**: `backend/run.py` nao usa `--reload` (run.py:587), MAS o supervisor
do dev stack reinicia a API quando um ficheiro muda: o `run.py` em curso (pid 55096) tem 3.4 min de vida, ou
seja nasceu DEPOIS da minha edicao ao `vod_head.py` — o fix esta' vivo no processo que serve o dev server. Nao
reiniciei nada (regra: nunca reiniciar a stack do dono).

## Lane `YoutubeVodSeek` — a causa nao era lentidão, era um ficheiro ERRADO

A lane isolou duas causas, ambas medidas:

1. **Cabeca progressiva obsoleta colada a um ficheiro re-encodado** (`backend/services/preview/prog_head.py`).
   A cabeca era chaveada so' por `(video_id, height)` e guardava `total`: `{"total": 265591187,
   "index_end": 1389997}` com as caixas a fecharem exactamente em 265 591 187. O upstream AO VIVO da sessao
   tinha `clen=292959226, lmt=1794133792717738` — o YouTube re-encodou. Logo bytes `[0, head_len)` vinham do
   ficheiro antigo e o resto do novo; o Chromium calculava os offsets a partir do `moov` velho, o proxy servia
   esse offset do ficheiro novo e o elemento morria em **`err:3` (MEDIA_ERR_DECODE)** com `rs` a cair para 1 e
   um ciclo de re-attach (4 tentativas) ate' ao `seek_playable_timeout`. Isto e' corrupcao de leitura, nao
   lentidão — e nenhuma medicao de tempo a teria encontrado.
   Fix: `_entry_media_identity()` le' `clen`/`lmt` do `entry_url` da propria sessao; uma cabeca cuja identidade
   nao bate e' lida como MISS e **apagada** (senao ficaria suspeita para sempre, porque o warm regressa cedo em
   qualquer cabeca em cache); o warm passou a gravar `lmt` ao lado de `total` para apanhar re-encode de igual tamanho.
2. **O seek nunca era MARCADO mesmo quando aterrava** (`src/App.tsx:1810`). O ramo de seek distante pedia
   `POST /refresh` a cada seek de um ficheiro progressivo inteiro e so' marcava `seek_playable` dentro do
   `.then` desse refresh — que re-resolve o URL durante segundos, quando o elemento ja' tinha aterrado
   nativamente. Fix: `previewSeekNeedsServerWindow(seekable, localTimeSec)` so' manda re-janelar quando o
   `seekable` do proprio elemento nao contem o alvo.

Prova RED: stub de `_prog_head_stale_reason` devolvendo `''` -> `_try_prog_head_proxy` serve a cabeca colada e o
`assert spliced is None` FALHA; com o guard, `4 passed` (e `21 passed` com os testes de splice/moov/eviccao do
mesmo ficheiro). `tsc --noEmit` rc=0.

### #10 — seek < 1 s provado com cliques reais, com a variacao dita por inteiro

Ledger da app, marca a marca (nao uma media):

```
12:40:07 seek→playable=2694ms      (antes do guard)
12:40:08 seek→playable=755ms
12:42:48 seek→playable=168ms
12:42:49 seek→playable=1106ms
12:43:24 seek→playable=637ms       <- par final, alvo 120.5 s
12:43:25 seek→playable=463ms       <- par final, alvo 240.8 s
```

Kick (superficie que ja' estava verde), no mesmo periodo: **382 / 479 / 500 ms** no ledger da app e
**113 / 167 ms** no `verify-seek-1s.mjs` rc=0.

**Nao vou dizer "todos abaixo de 1000"**: ha' um 1106 e um 2694 na serie. A atribuicao e' medida, nao inventada —
`curl` directo ao googlevideo para o MESMO range deu TTFB 0.05 / 0.44 / 1.9 / **28.8 s**, e o controlo Kick
tambem ficou VERMELHO (1513/2769 ms) na mesma janela e voltou a VERDE dois minutos depois. Portanto o residual e'
upstream/contensao da caixa (ondas de aquecimento + HMR), nao o caminho de seek. O que mudou de estado e' o que
importa: **o seek do YouTube passou de "nunca aterra" para "aterra em 168-637 ms com um pico explicado"**.

## §190 — o gate que faltava na onda do Kick (`wave`) + a factura real do `archive.db`

### A — `wave` era uma afirmação sem gate (a lane KickWavePriority nomeou-a no seu SELF-AUDIT)

Palavras da própria lane: *"nothing checks the client sends `wave:true`; rename it to `wav` and tsc + 245 tests
stay green while the fix is dead"*. Era verdade, e o silêncio tinha dois lados:

- **servidor**: pydantic descartava a chave desconhecida (`extra` por omissão = `ignore`), portanto
  `{"wav": true}` voltava ao `wave=False` e a fila da onda voltava a ficar atrás da varredura — sem erro.
- **cliente**: nada afirmava o corpo do `POST`.

Fechado nos dois lados:

| # | mudança | ficheiro |
|---|---|---|
| 1 | `model_config = ConfigDict(extra="forbid")` no `PreviewBatchWarmRequest` → uma chave trocada é **422**, não um silêncio | `backend/models/schemas.py:324-338` |
| 2 | `test_the_batch_hands_the_wave_flag_to_the_kick_lane` — o `wave` que o cliente mandou chega a `_kick_wave_admit` como `True`, e a sua ausência como `False` | `backend/tests/test_twitch_batch_warm.py:197` |
| 3 | `test_a_mistyped_wave_key_is_refused_instead_of_silently_background` — `wav=True` levanta `ValidationError`, `wave=True` continua a passar | `backend/tests/test_twitch_batch_warm.py:221` |
| 4 | `postWarmBatch` põe `wave` no corpo — `true` na onda, `false` por omissão | `src/previewPlayerUtils.test.ts:386` |

Prova RED do lado do cliente (feita, não afirmada): trocar a chave no literal
(`{ urls: fresh, prefer_height: preferHeight, wav: wave }`) e correr
`node node_modules/vitest/vitest.mjs run src/previewPlayerUtils.test.ts` →

```
× puts wave: true on a channel-open batch and false otherwise
  expect(bodies[0].wave).toBe(true);   (recebido: undefined)
```

restaurado o ficheiro → `Tests 43 passed (43)`. Quatro chamadores conferidos antes de fechar o `extra="forbid"`:
`src/previewPlayerUtils.ts:441` (`urls`+`prefer_height`), `:916` (`+wave`), `scripts/measure-warm-wave.py`,
`scripts/verify-prefetch-isolation.mjs` — todos só com chaves do modelo. `tsc --noEmit` rc=0, `py_compile` rc=0. Selecção alargada que a própria lane exigiu: `py -3 -m pytest backend/tests -q --timeout=120 -k "warm or kick"` → **247 passed, 1 skipped** (os 245 da lane + os 2 novos), 150.78 s — nenhuma regressão do `extra="forbid"`.

Prova ao nível do HTTP (o `TestClient` do FastAPI, rota real):

```
POST {'urls': [], 'wav': True}   -> 422  detail[0].type = 'extra_forbidden'
POST {'urls': [], 'wave': True}  -> 200  {'wave': True, 'n': 0}
POST {'urls': []}                -> 200  {'wave': False, 'n': 0}
```

Nota de honestidade: a API em `:8000` **não está a correr** neste momento (só o vite em `:5173`), portanto a recusa
foi provada no `TestClient` sobre a rota real, não contra um servidor vivo.

### B — o disco: quem é o actor, medido com instrumento e não com suspeita

A DM de stutter de hoje acusava `background_server.py(5900)`. Medido:

```
watcher profile 5900   -> janela 8.26 s, cpu=0.0% de um core, 11 threads, attributed=0s
io_counters(5900)      -> read_bytes=19.5 MB na VIDA INTEIRA (arrancou 12:51), write 36 KB
delta io 11.0 s (caixa)-> bun 10.60 MB/s · chrome 4.63 · chrome 4.40 · nvcontainer 4.23 · python 3.75 (3.14 de ESCRITA)
                         5900: fora do top-10
detalhe da própria DM  -> disk=35.793 ms por operação
```

O actor facturado estava **bloqueado** no volume, não a gerá-lo: `cpu == 0` numa janela com `ms/op` alto é a
assinatura de quem espera. Regra nova (aplicada) em
`C:/Users/Administrador/.agents/skills/perf-instrument/SKILL.md:75-86`: um veredicto de demotion carrega `cpu > 0`
na mesma janela; `cpu == 0` anula a atribuição e reaponta-a ao recurso.

E a factura real, `H:/VOD.RIP-data` (**15.21 GB** de 16 entradas):

| objecto | bytes | nota |
|---|---:|---|
| `archive.db` | **12.17 GB** | 2 970 096 páginas × 4 096 B, `freelist_count = 0`, `auto_vacuum = 0`, WAL activo |
| `.archive.db.embeddings.2113135.mat.npy` | **3.01 GB** | mmap do corpus; `MAX(transcript_id)` = 2 113 135 → **é o cache VIVO**, não lixo |
| `.archive.db.embeddings.2113135.ids.npy` | 15.7 MB | par do anterior |

Dentro do DB (dbstat, top-5 = 93.1% do ficheiro):

| tabela | bytes | linhas | média/linha |
|---|---:|---:|---:|
| `messages` | 4.48 GB | 25 451 898 | 176 B |
| `transcript_embeddings` | 4.03 GB | 1 961 817 | 2 053 B (`vec` BLOB de 1 536 B = 384 floats) |
| `idx_messages_video` | 1.23 GB | 25 451 898 | 48 B |
| `transcripts` | 1.21 GB | 5 829 516 | 208 B |
| `messages_fts_data` | 0.37 GB | — | FTS |

Clusters: **chat 6.36 GB (52.3%) · embeddings 4.03 GB (33.1%) · transcrições 1.76 GB (14.4%)**.
Nenhuma destas tabelas tem retenção por idade: `archive_retention.py:79` diz explicitamente *"evicted file (row
kept, path cleared)"* e `app.py:325` *"DB rows/transcripts/chat stay forever"*. As inserções sem limite estão em
`archive_db.py:2637` (1 msg), `:3250` (1 segmento), `:6788/:6802` (1 vector por segmento). Crescimento medido:
~**1.55 MB por VOD arquivado** (686 KB chat + 263 KB transcrição + 604 KB embeddings na cobertura de hoje).

Consequência para o produto: as mesmas 1.96 M de vectores existem **duas vezes** em disco (BLOB no DB + `mat.npy`),
7.03 GB dos 15.21 GB. A única mudança grande e segura é a precisão do vector (fp16/int8 = −1.5 a −5.5 GB) ou a
chave de `idx_messages_video` no id inteiro (−0.85 GB); ambas exigem migração com verificação de qualidade da
pesquisa semântica, portanto **não** são um edit de passagem. Fica aberto como item #23 com estes números.

## §191 — a gaiola deixou de ser uma regra e passou a ser código (queixa do dono, 2026-11-08)

Palavras dele: *"por que tu fica causando queda de performance no meu pc desnecessaria e por que o watcher tem que
ficar fazendo babysitting seu e voce por padrao nao faz um codigo decente que impede do babysitting de acontecer"*.

**A contagem, para não discutir no vazio:** `I:/!watcher/state/herdr-inbox/dm-*.md` com `vodrip|sotto|VOD.RIP` no
corpo → **62 registos**. Cada um é uma vez que o actuator do watcher teve de descer um processo meu.

**Três causas, cada uma com o seu número:**

| causa | medida |
|---|---|
| a verificação é cara | suite completa `backend/tests`: **775.6 s** (3 000+ testes) debaixo de um teto de 40 % de CPU |
| uma varredura estreita pode não terminar | `-k "vod_head or prog_head or preview_seek or segment or warm"` **pendurou os 1 200 s** do orçamento e não reportou nada |
| o tecto era PROSA | `AGENTS.md` diz "cage at launch", e a cage dependia de eu me lembrar → 62 DMs |

**O que passou a ser código** (não disciplina):

| ficheiro | o que faz |
|---|---|
| `backend/conftest.py:37-145` | no import — antes de numpy/BLAS fixarem threads — põe `OMP/MKL/OPENBLAS/NUMEXPR_NUM_THREADS=2`, e baixa o processo a **IDLE** quando `GetLastInputInfo` diz que o dono mexeu no PC nos últimos 60 s, **BELOW_NORMAL** quando está idle, e liga **EcoQoS** (`PROCESS_POWER_THROTTLING_EXECUTION_SPEED`). Custo medido do hook: **0.000 s**. Opt-out: `VODRIP_TEST_CAGE=0` |
| `backend/pytest.ini` | `timeout = 120` + `timeout_method = thread` por omissão: nenhum teste pendurado come a caixa durante 20 min |

**Preço, medido (mesmos 2 testes, `test_twitch_batch_warm.py -k "wave_flag or mistyped"`):**

```
caged (dono no PC)   22.26 s
uncaged (controlo)    8.31 s      -> 2.7x mais lento PARA MIM, e a caixa dele intocada
```
Depois de 60 s sem input o processo sobe sozinho para BELOW_NORMAL, portanto o preço só é este enquanto ele está
a trabalhar.

**Defeito encontrado por arrasto (não era meu, era vermelho na árvore):** `test_sync_ceiling_is_measured_not_guessed`
falhava 3× em `App.tsx` porque o tecto do sync foi baixado de 3 para 2 por uma medição **mais recente** (pressão no
clique: 1 286-1 372 ms a 2 vs 3 113-3 755 ms a 3) e o ficheiro de teste ainda exigia 3 (A/B antiga, 6 120 ms vs
15 606 ms de *sync completo*, que é trabalho de fundo sem prazo). Rebaseado na decisão actual + teste novo que
exige o `fallback` próprio da onda de arranque. Prova RED: mutar o tecto para 3 → `assert 3 == 2` FALHA;
restaurado → **4 passed**.

**O que continua por fechar, dito em vez de escondido:** os *daemons* (`sotto_webview.py`, `background_server.py`,
`worker_server.py`) não passam por pytest, portanto a gaiola acima não os apanha — e vários dos 62 DMs são deles.
O próximo passo é o mesmo tratamento no ponto de lançamento deles, não uma regra nova.

## §192 — o tecto de custo dos daemons, anexado ao Job Object (a segunda metade da queixa)

A gaiola do §191 só apanha pytest. Os **daemons** (`background_server`, `worker_server`, `sotto_webview`) nascem
fora dele — e vários dos 62 DMs são deles. O `hidden_spawn.py` já tinha um Job Object, mas só com
`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`: **matar-o-com-o-pai**, nenhum tecto de custo. O próprio docstring do teste
admitia-o: *"the CPU ceiling the owner ordered had nothing to attach to"*.

Agora o tecto viaja no mesmo job, portanto aplica-se a **todo** o filho que esta árvore lança:

| peça | valor |
|---|---|
| classe do job | `JobObjectCpuRateControlInformation` (15), `ENABLE`+`HARD_CAP` |
| tecto por omissão | **40 % da máquina** (`VODRIP_BG_CPU_PERCENT`, 0 desliga) |
| o que NÃO faz | não é limite de trabalho: o filho acaba a fila, só não pode tomar a caixa enquanto a faz |

**Prova de que morde (par medido, 8 filhos a arder em `while`):**

```
VODRIP_BG_CPU_PERCENT=1   -> 8 filhos usam  19% de UM core   (= o tecto de 20%)
VODRIP_BG_CPU_PERCENT=0   -> 8 filhos usam 169% de UM core   (sem tecto; a caixa já estava carregada
                                                              pela suite cagada a correr em paralelo)
```

19 % contra 169 % com o tecto a 1 %: o job não passa da quota declarada. Mecanismo também preso por teste
(`test_hidden_spawn_job.py`): `test_the_job_carries_the_declared_cpu_ceiling` lê os flags e o `CpuRate` **do
sistema operativo** pelo handle do job, e `test_zero_disables_the_ceiling` prova que 0 significa 0. **4 passed.**

Nota de honestidade: a primeira tentativa deste par deu 645 %/773 % (tecto a 40 %, 8 filhos) — os dois braços
ficaram ABAIXO do tecto, portanto não provavam nada, e não são usados como prova.

## §193 — veredicto das suites depois de landar (§190-§192)

| suite | comando | resultado |
|---|---|---|
| frontend inteira, cagada | `watcher run --cpu 40 -- node node_modules/vitest/vitest.mjs run` | **94 ficheiros, 1 381 testes, todos passaram**, 111.3 s (child cpu 8.25 s) |
| backend `warm or kick` | `pytest -k "warm or kick" --timeout=120` | **247 passed, 1 skipped** |
| portão de ofensores | `pytest backend/tests/test_perf_offender_gate.py` | **3 passed** (depois de registar as tarefas da onda com números) |
| tecto do job | `pytest backend/tests/test_hidden_spawn_job.py` | **4 passed** (mecanismo lido do OS) |
| `tsc --noEmit` | — | rc 0 |

Commits: `a804647d` (gaiola + timeout + pins de sync rebaseados + allowlist), `5ce2f5cd` (tecto de CPU no Job
Object), `3a16131a` (lanes de preview: onda ordenada do Kick + `wave` como contrato de fio + seek/prog-head).

**Custo observável da gaiola na suite completa:** a corrida anterior do backend deu **863 s**. Com o processo a
IDLE enquanto o dono está ao PC a mesma suite passou de **52 min** e foi CANCELADA em vez de reportada — um
tecto que torna o portão impraticável não protege a caixa, só empurra a pressão para quem o contorna. Daí a
régua nova `VODRIP_TEST_CAGE=below` (`82fae340`): BELOW_NORMAL mesmo com o dono presente, cede às threads
interactivas e não morre de fome. As três réguas (below/idle/off) passam a mesma selecção. É o negócio feito, não um defeito — e é a razão
para a suite completa deixar de ser trabalho de agente: a selecção (`-k`) é a ferramenta certa para iterar, e a
completa é para landar.

## §194 — um defeito aberto, e o instrumento que já o cercou

A suite completa do backend morre no meio, sem traceback e sem resumo, com **rc=1**: três corridas, aos
82%, 82% e 57%/60% da mesma zona. O `tail` não é a causa da perda (a terceira corrida escreveu para
ficheiro): o processo simplesmente desaparece.

O que já está descartado, cada um por medição:

| hipótese | instrumento | veredicto |
|---|---|---|
| `tail` cortou o resumo | saída completa para ficheiro (`full2.log`, 46 linhas) | descartada |
| o `pytest-timeout` matou a corrida | `-p no:timeout` na zona inteira | **descartada** — morre igual, aos 57% |
| `os._exit(...)` chamado por código | patch de `os._exit` no driver, com stack + lista de threads | **descartada** — nunca foi chamado (`zone5.log`) |
| excepção nativa (access violation) | `-X faulthandler` + stderr capturado | **descartada até agora** — nenhuma linha "Windows fatal exception" |
| o próprio ficheiro `test_upstream_stall.py` | isolado: 5 passed; com 2 vizinhos: 17 passed | descartada |
| primeira metade da zona (76 ficheiros, 558 testes) | `slice_run.py 0 76` | **558 passed, rc 0** — a morte está na segunda metade |

Candidato vivo, ainda por medir: **morte externa por pid reciclado** — `TerminateProcess(handle, 1)` fixa o
exit code em **1**, que é exactamente o observado, e `server_lifecycle._terminate_process_windows(pid)` não
guarda identidade nenhuma antes de matar (`os_services._kill_pid` guarda — exige que o pid ainda seja ffmpeg).
Se for isto, o defeito é o mesmo da família §74/§75: matar por pid sem provar que o pid ainda é o mesmo
processo. A bissecção `76..152` está a correr.

Três defeitos reais que a corrida expôs e que já estão fechados, com prova:
`test_transcribe_fetch_readrate` (dois testes fixavam o 8.0 de um valor agora derivado — `708aab05`),
o docstring falso do `background_fetch_pace` e do `_fetch_timeout_s` (mesmo commit), e
`test_transcribe_queue_starvation` a herdar o `_WORKER_STOP` de um vizinho (`925016c3`).

## §195 — a DM de stutter de hoje nomeava `herdr.exe(15064)`, e a resposta é uma medição

O DM diz "culprit = herdr.exe(15064), cpu 10.7 % da máquina, interrupt=22.034 %, creation=64.151/s". O par de
medições pedido, corrido nesta pane:

| comando | número |
|---|---|
| `python -m watcher perf` | `cpu=84.1% commit=84.5% ram_free=7.5G dpc=1.31% irq=3.03% disk_lat=2.2ms`; contendores: `python.exe(57496) 18.05MB/s`, `python.exe(44532) 15.85MB/s`, `node.exe(4616) 8.33MB/s` |
| `python -m watcher profile 15064` | **1.8 % da máquina** (35.7 % de UM core), 64 threads espalhadas (27160 0.92 s, 18844 0.81 s, 7456 0.41 s) — sem uma thread quente para cortar |

**15064 não é um processo do VOD.RIP nem meu**: é `herdr.exe server`, o *host de panes* (cwd
`C:\Users\Administrador`). O CPU dele é a ÁRVORE, e a árvore medida tem **103 descendentes**, dominados pelos
agentes de pane (`bun ... pi-coding-agent --continue` a 10 004 s / 6 680 s / 5 548 s de CPU acumulada). Agregar
por árvore faz do host o culpado do trabalho de todas as panes.

O que É meu e foi caro hoje: **o portão de aterragem** — seis corridas de suite (775 s, 863 s, 704 s, 697 s).
Já está em código, não em regra: `a804647d` (conftest caga todo pytest no import; hook 0.000 s; preço 22.26 s vs
8.31 s nos mesmos dois testes), `5ce2f5cd` (Job Object com `ENABLE│HARD_CAP`, 40 % por omissão), `82fae340`
(régua `below`), `7111f86f` (relógio de 180 s para o timeout do filho falar primeiro).

**Tecto declarado a partir daqui: `python -m watcher run --cpu 20`** (era 40) com `VODRIP_TEST_CAGE=below`, e
**nenhuma corrida cega da suite inteira**: ela morre a meio sem traceback (§194), por isso o portão passou a ser
por fatias de ~200 ficheiros, que é também o formato mais barato.

Não é meu e continua a gastar CPU: `node.exe(36436)` `scripts/dev-all.mjs` + o filho `node.exe(39096)` dentro do
VOD.RIP — 1 038 s + 980 s de CPU. Não o iniciei e não o matei. É o maior custo não-agente desta árvore.

Duas lanes despachadas com este brief (o DM manda despachar quando passa de uma edição óbvia):
`SilentSuiteDeath` (a morte silenciosa, com a lista do que já está descartado) e `WorkerPidColumn` (o
`no such column: worker_pid` da §194). Ambas correm com o tecto de 20 %.

## §196 — /retro pedido pela própria DM de stutter (skill `H:/pi-agent/skills/retro/SKILL.md`)

Scanner: `py -3 G:/superharness/scripts/retro-scan.py --home H:/pi-agent --project "VOD.RIP" --days 14
--limit 0 --format json` → **3 sessões, 256 turnos do dono, 51 correcções, 18 frustração, 6
after_success_claim, 4 admissões**. Poucas sessões (3): sem padrões cruzados de semanas, mas o suficiente para
um dia.

Os quatro padrões com mais evidência já tinham regra escrita **hoje** (o `AGENTS.md` linhas 5-50: a regra do
browser dele, a dos dois tipos de tecto, a de medir além do 10.º vídeo, a do stutter). Pela regra 2 da própria
skill, não se re-reportam.

O que NÃO estava coberto, e que este dia produziu com número: **o instrumento que mente**. Duas corridas sem
resumo foram reportadas por mim como "falhou", e uma terceira morreu a meio com `rc=1`; e a gaiola que eu tinha
posto a IDLE tornou o portão de aterragem impraticável (863 s → mais de 52 min). Fechado em `4e7690cc`
(AGENTS.md, secção "A gate that cannot print a verdict is not a gate"), com os quatro números que o sustentam.
Ordenado e aplicado na mesma corrida, como a skill manda: sem pedir selecção ao dono.

### §196.1 — o DB vivo, lido em `mode=ro` (sem cópia, sem escrita)

`H:/VOD.RIP-data/archive.db` = **12 167 397 376 B**; `archive_jobs` tem **16 colunas** e **`worker_pid` presente**;
`running=0`, `queued=968`, `failed=687`. Ou seja: o defeito do §196 **não** está vivo nesta base agora — ele
morde na ORDEM de upgrade (coluna acrescentada e depois apagada pela reconstrução) e a base do dono passou por um
caminho que a manteve. Fica dito em vez de se assumir: a prova do fix é sintética, e esta leitura é a razão.

## §197 — §194 fechado: a morte silenciosa era um watchdog de escuta que ninguém podia desarmar

Causa nomeada: `backend/run.py:468` — `os._exit(1)` dentro de `_watch()`, a thread
`listener-watchdog` que `_start_listener_watchdog` iniciava e **nunca devolvia**. O teste
`test_run_listener_watchdog.py` fazia `monkeypatch` de `run.os._exit` e dos botões 60 s / 5 s / 3, arrancava a
thread e ia-se embora; o `monkeypatch` repunha os quatro, a thread órfã voltava a ler os valores REAIS e, ~75 s
depois, chamava o `os._exit(1)` REAL dentro do processo do pytest. A corrida instrumentada escreveu a linha:

```
856.16s OS_EXIT code=1 stack=threading.py:1002 _bootstrap | run.py:468 _watch  (2692/3213 testes = 82%)
```

Descartes que ficaram medidos, não assumidos: `taskkill /F` → rc 1, `TerminateProcess(handle,1)` → rc 1,
fechar o job com `KILL_ON_JOB_CLOSE` → **rc 0**, `TerminateJobObject(1)` → rc 1. Ou seja: o job do
`hidden_spawn` **não** era o mecanismo — isso fecha a hipótese que eu tinha posto como candidata viva na §194.

Fix de classe (`780d9a90`): `_start_listener_watchdog` devolve o `Event` que a desarma; o laço é
`while not stop.wait(...)`; o kill tem guarda `if stop.is_set(): return`; `_stop_listener_watchdogs()` desarma o
registo; e um guard autouse do `conftest` **falha pelo nome** o teste que deixar um watchdog capaz de terminar o
processo. O kill em si fica: é produção correcta.

Segundo defeito do mesmo dia, na mesma commit: **duas sessões de pytest partilham a raiz de temp**, e a limpeza
de fim de sessão apaga os scratch da outra (`FileNotFoundError` em
`archive-enrich-v2-*/transcribe-1.mp4`, verde no ficheiro e vermelho em companhia — 3 das 8 falhas). Agora há um
cadeado de máquina (`.vodrip-pytest-suite.lock`, pid do dono dentro) que faz a segunda sessão ESPERAR com
mensagem, toma o cadeado de um dono morto, e ao fim de 600 s segue devendo dizê-lo (uma espera nunca passa a ser
um portão pendurado).

E um trap que custou duas armas vermelhas e quase custou um processo alheio: **`os.kill(pid, 0)` não é sonda de
vida no Windows** — o CPython encaminha para `TerminateProcess`, portanto perguntar "o dono do cadeado está
vivo?" MATAVA-o, e um pid reciclado tornaria isso num processo inocente (incluindo a app do dono). `_pid_alive`
usa `OpenProcess` + `GetExitCodeProcess`, como `backend/services/photon_asr.py:863` já documentava.

## §198 — três pins a mais, todos medidos antes de tocar em nada

1. **`cookie_store.get_conn()` respondia pelo ficheiro ERRADO.** A connessão era cacheada sem guardar de que
   caminho veio; um chamador que rebindasse `VODRIP_COOKIE_DB` (teste, override, self-check) recebia as respostas
   da base do teste ANTERIOR. Medido: `test_cookie_store_close_releases_file_lock` corria sozinho e passava,
   dentro do ficheiro falhava em `assert db.exists()` — porque a connessão partilhada tinha aberto o `cookies.db`
   de outro teste. Dois fixtures já punham `_conn = None` à mão; dois esqueceram-se. Agora a connessão grava o
   caminho e rebind quando difere (`_conn_path`); na app o caminho nunca muda, portanto só dispara em teste/override.
   Resultado medido: 12 passed / 1 failed → **23 passed** em 8.2 s (antes 12.5 s).

2. **Disco: 195.7 MB de scope dirs de sessões mortas.** O `G:/Temp` tinha 14 dirs
   `vodrip-shardtest-scope-*`, cada um com um shard de ~30 MB, mantidos pelo piso de 6 h porque a pergunta
   "esta sessão está viva?" só se podia responder pelo mtime — e o `test_transcribe_shards.py` rebinda
   TMP/TEMP no IMPORT, portanto apagar cedo quebra a coleção. O criador passou a escrever `.owner` (o seu pid), e
   o reaper pregunta um FACTO: dono morto → apagado já; dono vivo ou sem marca → fica (o piso continua como rede
   para dirs antigos). Braço novo `test_a_dead_owner_marker_reaps_a_young_scope_dir` afirma as duas metades na
   mesma varredura.

3. **`GET /api/session/cookies/token`: três pins do contrato REVOGADO.** Os testes exigiam 403 sem token; esse
   403 era o deadlock do PRÓPRIO app (o Settings pede o token que precisa de mostrar, leva 403, engole-o, e o
   campo nunca enche — 151 recusas no log do dono, 2026-11-08). Re-pinado onde o portão está de verdade:
   `/token` 200 para loopback, `/pull` 403 com token errado, e a recusa a uma origem de página web a apontar
   para `/pull` (os dados) em vez de `/token` (a ajuda de emparelhamento). **60 passed** (era 56/4).

Ordem de evidência: cada ficheiro correu SOZINHO primeiro (para separar defeito de poluição de ordem), e só
depois em conjunto com os vizinhos que partilham os mesmos fixtures.

## §199 — a suite vermelha é TRÊS perguntas, e a caixa não é o código

Depois de §197/§198 a suite completa passou a **terminar com sumário**: 3 218 testes, 3 214 passed / 4 failed
em 22 min sob `--cpu 20`. Os quatro não eram quatro defeitos:

1. **`test_pressure_guard` ×3** — `assert 29.56 < 5.0`. As armas medem LATÊNCIA de kill contra um prazo de 5 s,
   logo só valem numa caixa que dá CPU ao processo. A forma de arranque obrigatória para trabalho pesado é
   limitada, e o limite **não é legível**: `QueryInformationJobObject(hJob=None,
   JobObjectCpuRateControlInformation)` devolve `ControlFlags=0` com o estrangulamento em vigor (sondado duas
   vezes de dentro do filho limitado). Portanto mede-se: um laço ocupado de 0,3 s, segundos-de-CPU a dividir por
   segundos-de-relógio. Abaixo de 0,60 as armas dizem-se SKIPPED com o número e a razão; acima correm estritas.
   Provado dos dois lados: `--cpu 5` → SKIPPED "gets 0.00 cpu-seconds per wall second"; `--cpu 20` em caixa
   ociosa → 13 passed em 19,7 s; sem limite → 13 passed.
2. **`test_worker_lane_planner` ×1** — duas lanes em vez de três dentro da suite, três sozinho. O plano é
   limitado por uma leitura VIVA de RAM e todos os outros inputs acoplados à carga já estavam fixados — menos a
   RAM. A isolação partilhada passa a fixar `_free_system_ram_bytes` a 64 GiB **por DADO**, e não desligando o
   clamp: o braço que testa o clamp (`test_background_three_lanes_ram_clamped`) remenda a RAM mais tarde e
   portanto ganha. `test_worker_lane_planner.py`: 16 passed.
3. **`test_youtube_cookie_policy` ×2** — **não reproduzidos**: sozinhos e com a família youtube inteira
   (278 passed, 1 skipped) ficam verdes. Fica registado como suspeita de contenção, não como corrigido.

E o achado que foi para o harness em vez de ficar no relatório: `.agents/skills/bug-hunt/SKILL.md` ganhou a
secção "A red suite is three questions, not one" — defeito real / global vazado / a caixa — cada um com o seu
mecanismo de correcção, os quatro casos medidos hoje por nome, e os dois corolários (duas sessões de pytest
disputam uma raiz de temp; rc=1 sem sumário é um fusível, não um segfault). O passo `/retro` foi corrido com o
scanner a sério (`G:/superharness/scripts/retro-scan.py --home H:/pi-agent --project <vodrip> --days 2`): 1
sessão no intervalo, 50 correcções, 18 frustrações, 6 `after_success_claim` — e o padrão único que o registo
sustenta é exactamente este: tratar 40 armas vermelhas como 40 defeitos quando são três classes.

## §200 — as três últimas vermelhas eram o MEU ambiente, não os caminhos que nomeiam

Run completa seguinte (3 218 testes, 3 215 passed / 3 failed) deixou exactamente três, e nenhuma delas é um
defeito do caminho que acusa. As duas famílias:

1. **`test_youtube_cookie_policy` ×2** (`KeyError: 'cookiesfrombrowser'`; `anonymous is False`). A família
   youtube inteira junta dá **278 passed**, e cada braço sozinho também; o input vinha da CAIXA:
   `apply_ytdlp_cookie_opts` pergunta primeiro a `find_fresh_cookie_cache()`, que varre o directório REAL do
   appdata e depois a exportação da bridge — um ficheiro deixado por um teste anterior fazia-a remover
   `cookiesfrombrowser`; e `youtube_session_from_values` cai em `_bridge_youtube_session()`, portanto cookies da
   bridge faziam o braço anónimo responder `anonymous is False`. É comportamento correcto do produto e input
   errado para um teste de POLÍTICA: uma fixture autouse prende o directório de cache a `tmp_path` e a bridge a
   `None`. **5 passed.**

2. **`test_rl_counter::test_comment_page_path_adds_no_db_writes`** via `['DELETE']` na run completa e nada
   sozinho. O espião é do PROCESSO, logo também vê a escrita de uma thread de fundo enquanto o burst de 200
   páginas corre — o que não é a propriedade que o braço afirma. Uma escrita passa a contar como do caminho
   apenas quando `archive_twitch.py` está na pilha, e o resto fica em `spy.foreign` para a mensagem. O controlo
   (`test_the_write_spy_still_catches_a_write_from_the_path`) compila um escritor cujo `co_filename` acaba em
   `archive_twitch.py` e exige que o espião registe o `INSERT`: **um filtro que só subtrai é indistinguível de um
   filtro que subtrai tudo**. A primeira versão do controlo falhou pela razão honesta — um lambda escrito no
   ficheiro do teste é uma moldura estrangeira — e isso ficou escrito no comentário. **23 passed**, e 3 para o par.

## §201 — o "stutter" acusava o servidor de terminal; os criadores de processos estão noutros panes

Dois DMs (`dm-45872aa473951c941708`, `dm-04d949780599e4b8d393`, `dm-b48b55e5e6e4cc65fadf`) acusaram
`herdr.exe(15064)`. O par medido que a ordem exige, corrido nesta pane:

```
python -m watcher profile 15064 --seconds 8
  PROFILE pid=15064 (herdr.exe) window=8.41s cpu=45.9% of one core = 0.46 cores
          = 2.3% of the machine (20 logical cores) threads_seen=65
          tid 18888 1.22s · 18844 0.72s · 7456 0.61s · 9812 0.38s · 27860 0.30s
python -m watcher perf
  stalls atribuídos na janela: python.exe(7144), MsMpEng.exe(5464), msedge.exe(36144)
  (gaps 10 s / 17.8 s / 32.8 s). herdr.exe não aparece como fonte de stall.
```

`15064` é o **servidor de terminal desta pane** (cadeia `python 62136 <- py <- bun <- omp <- pwsh <- herdr
15064`), com 65 threads e 2,3 % da máquina: é o que um host de panes custa a servir cinco sessões. O sinal que
realmente nomeia produtor é `creation=60.947/s`, e esse foi medido à parte, em duas janelas de 10 s com psutil
(`3.5/s` e `4.1/s` no momento da medição), agrupando cada pid novo pelo pai:

| pai | comando | filhos / 10 s |
|---|---|---|
| `python.exe(42396)` | `scripts/perf-controller/scenario500/scenario.py --self-test` | `superharness-rebase/scripts/h…`, `codeintel health` (+ conhost cada) |
| `node.exe(56520)` | `H:\!gravador\src\supervisor.mjs` | conhost.exe |
| `cmd.exe(56504)` | `I:\!manager\scripts\defender-exclusion-…` | bash.exe + conhost.exe |
| `python.exe(53016)` | `python -m watcher perf` | conhost.exe |
| `bun.exe(46408)` | runners de subagente do omp (×3) | python.exe |
| `chrome.exe(8980)` / `msedge.exe(36896)` | `--user-data-dir=C:\ChromeD…` / `--headless=new` | 9 / 8 browsers |

Nenhum destes é filho de `15064`. E `conhost.exe` como filho de `python`/`node`/`cmd` é a classe VISÍVEL ao dono:
cada um é **uma consola pintada no ecrã** por um spawn sem `CREATE_NO_WINDOW` — cinco numa janela de 10 s.
O caminho correcto é DM ao pane dono de `H:\!gravador`, `G:\superharness-rebase` e `I:\!manager`, que é o que
foi feito; **não** se fecha nem se mata pane (ordem de 2026-11-07).

Tecto declarado desta pane, e continua: **uma** suíte pytest, `python -m watcher run --cpu 20` (20 % de um core,
herdado pelos filhos), agora serializada em-repo por `.vodrip-pytest-suite.lock`; nenhum subagente despachado
porque cada correcção de hoje foi de um ficheiro, com o seu braço RED próprio.

## §202 — VOD.RIP: o pacote Bend 2 está FECHADO e verificado (14 leis, gate verde, espelho verde)

A metade que faltava do port (leis + provas + gate + espelhos) já não falta. Comandos e saída, corridos nesta
árvore agora:

```
bend bend_core/LAWS.bend            -> SOME PROOFS FAIL / Error: 14 TODOs found   (as 14 leis como claims abertos)
bend bend_core/PROOF.bend --verdict -> ALL PROOFS CHECK
bend bend_core/NEGATIVE.bend        -> SOME PROOFS FAIL  Location: retry_decides_is_the_session_silence
bend bend_core/NEGATIVE_DEADLINE.bend -> SOME PROOFS FAIL  Location: judge_deadline_never_fires_both
bend bend_core/NEGATIVE_SELECT.bend -> SOME PROOFS FAIL  Location: choose_the_candidate_that_exists
bash tools/bend_verify.sh           -> "== gate green =="
   PASS negative control NEGATIVE_DEADLINE.bend fails on judge_deadline_never_fires_both, as it must
   PASS law inventory matches the pinned 14 laws
   PASS LAWS.bend alone reports its laws as open claims: Error: 14 TODOs found
   PASS tamper probe A is detected (proof state is checked, not assumed)
   PASS tamper probe B is detected
node ./node_modules/vitest/vitest.mjs run src/previewRetryLaw.test.ts -> 12 passed (12)
```

Os três controlos negativos nomeiam cada um a SUA lei, que é a condição do bundle (`Location:` obrigatório); o
inventário está pinado em 14 e o gate detecta estado de prova adulterado. O espelho `src/previewRetryLaw.test.ts`
liga as leis à função de produção e corre verde (12/12). O orçamento de 3000 ms continua a ser do falsificador
(`scripts/verify-live-preview-3s.mjs`); as leis cobrem só o núcleo de decisão — é a divisão que o
`BEND_PROOFS_REFERENCE.md` exige.

## §203 — os DOIS projectos estão Bend-verdes (corrido daqui, não lido de um relatório)

A metade de `H:\sotto` também fechou desde o último instantâneo (quando `LAWS.bend` nem fazia parse por causa de
`Rows.live`). Verificado nesta sessão, com os comandos e a saída:

```
vodrip  bend bend_core/LAWS.bend             -> 14 TODOs   (14 leis como claims abertos)
vodrip  bend bend_core/PROOF.bend --verdict  -> ALL PROOFS CHECK
vodrip  bash tools/bend_verify.sh            -> == gate green ==  (inventário pinado em 14, 2 tamper probes)
vodrip  vitest src/previewRetryLaw.test.ts   -> 12 passed
sotto   bend bend_core/LAWS.bend             -> 28 TODOs   (agora PARSEIA)
sotto   bend bend_core/PROOF.bend --verdict  -> ALL PROOFS CHECK
sotto   bash tools/bend_verify.sh            -> == gate green ==  (inventário pinado em 28, 2 tamper probes)
```

O `Location:` de cada controlo negativo nomeia a SUA lei nos dois projectos, o inventário está pinado em 14 e 28
respectivamente, e os dois gates detectam estado de prova adulterado. O orçamento de 3000 ms e os dois oráculos
de sincronização do sotto continuam a ser dos falsificadores — as leis cobrem o núcleo de decisão puro, que é a
divisão exigida pelo `BEND_PROOFS_REFERENCE.md`.

## §204 — DM de stutter: o pid acusado é o HOST; o produtor era a MINHA suite (medido, e o tecto passou a código)

A DM `dm-ed81dca4142dc07843e0` acusa `herdr.exe(15064)`, culpado do atuador de alívio. O par de medições que a
ordem exige — e que responde por si:

```
python -m watcher perf                       -> I: busy=407.0% lat=205.36ms q_avg=4.07; contenders:
                                                python.exe(56364) 14.539MB/s [C], ... ; CREATION 80.00/s
                                                parent=bash.exe(12108)
python -m watcher profile 15064 (herdr.exe)  -> cpu=21.9% of ONE core = 1.1% of the machine, 64 threads,
                                                máx 0.34s por thread   (o host NÃO é o produtor)
python -m watcher profile 56364 (python.exe) -> cpu=193.3% of one core = 9.7% of the machine, 97 threads,
                                                unattributed=3.88s (churn de threads = os spawns por teste)
```

**Quem produziu a pressão:** a suite `py -3 -m pytest backend/tests` — que eu corri SEIS vezes hoje. O
`herdr.exe` é o host dos panes: o work é dos filhos (eu), e matar o host mataria as lanes do dono (regra: pane
não é janela).

**Custo cortado na fonte, com número declarado:** o tecto deixou de viver numa mensagem de chat e passou a
código — `scripts/suite-gate.py` (commit `84c9adbd`), que lança por
`python -m watcher run --cpu 12 -- py -3 -m pytest ...` (Job Object herdado pelos filhos), recusa correr sem
gaiola (`rc 4`) em vez de correr sem tecto em silêncio, e devolve o exit code do filho. Linha do spawn:
`scripts/suite-gate.py:main` -> `subprocess.call(... watcher run --cpu 12 ...)`; o gerador dos 8-80
criações/s são os subprocessos por teste de `backend/tests/test_asr_stall_supervisor.py` (`_spawn`) e dos
testes de worker, todos dentro da mesma gaiola agora.

**Prova:** `py -3 scripts/suite-gate.py backend/tests/test_pressure_guard.py` -> `child exit code 0`,
`child cpu 2.34s`, com "ceiling 12% of the machine" impresso pelo launcher. Redução de cadência declarada:
(1) re-checagem é por FATIA, não suite inteira; (2) tecto 12 % por omissão; (3) uma corrida pesada de cada vez.
O trabalho continua e completa — é otimização, nunca paragem.

## §205 — /retro (pedido pela DM de stutter, passo 5): 37 sessões, 3 padrões confirmados, 1 chokepoint endurecido

Scanner: `py -3 G:/superharness/scripts/retro-scan.py --home H:/pi-agent --days 3 --limit 0 --format json` ->
`sessions_scanned 37`, `candidates_examined 37 of 37`; totais `corrections 351`, `frustration 94`,
`after_success_claim 31`, `admissions 24`, `rule_requests 27`, `error_loops 0`, `abandoned 0`. Os `themes` do
scanner saíram degenerados (1 ocorrência por tema), por isso o agrupamento foi feito à mão sobre as 31 entradas
com o `ts` de cada uma. Relatório completo em `runs/TC-20261108-retro.md` (fica fora do git: `runs/*.md` é
`gitignore` neste repo, e a substância foi para o chokepoint abaixo).

Padrões confirmados, com citação datada:
1. **fechar sem correr a superfície real** — `2026-11-07T16:18` "para de dar guess e tu vai testar tu mesmo";
   `2026-11-08T05:59` "tu e incapaz de testar e fazer essa porra funcionar?"; `2026-11-05T19:41` "tu tem os
   numeros de antes e depois?". A regra (`verify-before-ship`) já existia: endurecida, não duplicada.
2. **um achado fechado, a classe dada por resolvida** — `2026-11-07T13:52` "nao e pra tu consertar os dois
   achados?"; `2026-11-08T16:21` "tu nao deu update nas skills relevantes".
3. **o custo da própria verificação** — `2026-11-08T05:03` "cap? tira todos os caps" (era sobre o trabalho
   interativo do dono) contra a MEDIÇÃO de hoje: seis corridas da suite completa, ~1.9 cores e 14.5 MB/s em I:
   enquanto o `herdr.exe` acusado media 1.1 % da máquina.

Aplicado em código, não em conselho: `.github/copilot-instructions.md` § "How a claim about this repo is
written" (commit `7c3cbcc9`) com as três obrigações e as citações, e `scripts/suite-gate.py` (commit `84c9adbd`)
para o tecto. Descartado: "prompt a outro agente em INGLÊS" (`2026-11-08T20:18`) — uma só ocorrência e o alvo é o
`AGENTS.md` global do harness, que não é desta árvore.

## §206 — segunda DM de stutter (mesma árvore): as criações são os spawns por teste; o host continua inocentado

Par medido para esta segunda DM (`dm-62a085a5d05566e9d786`), colado tal como saiu:

```
python -m watcher perf      -> CREATION 140.00/s parent=python.exe(50212); I: busy=177.7% lat=8.73ms;
                               cpu=92.9% commit=86.3% ram_free=5.1G
python -m watcher profile   -> pid=15064 herdr.exe cpu=29.1% of ONE core = 1.5% of the machine,
                               65 threads, máx 0.44s por thread
```

`creation=219 creations/s` (a medição da DM) é o custo dos filhos: a suite pytest desta lane — cada braço que
precisa de um processo real (`backend/tests/test_asr_stall_supervisor.py::_spawn`, os braços de worker) cria o
seu. O host não é o produtor; matá-lo mataria as lanes do dono.

Cortado na fonte, com o tecto em código:
- `scripts/suite-gate.py` (commits `84c9adbd`, `1e7532b3`, `2bf9c029`): todo o pytest passa por
  `python -m watcher run --cpu 20 -- py -3 -m pytest ...`; o spawn usa `hidden_exec.hidden_kwargs` (o censo
  `test_no_console_children` apanhou o meu próprio ficheiro e foi corrigido — 7 passed); devolve o exit code do
  filho; re-checagem por FATIA em vez de suite inteira.
- Despachadas duas lanes por ordem da DM (fix maior que uma edição): `SuiteSpawnChurn` (instrumento
  `scripts/spawn-census.py`, corte do creations/s com before/after no MESMO workload) e `RedArmsTriage` (as seis
  vermelhas da corrida capada, um veredicto por cada, sem enfraquecer propriedade).

Números da corrida capada a 12 % que gerou as seis: `6 failed, 3213 passed, 4 skipped` em 967.84 s, com
`child cpu 180.53s` — o wrapper devolveu o exit code do filho, que é o que o launcher promete. A 12 % os braços
de relógio de parede ficam vermelhos pela máquina e não pelo código, por isso o omissão passou a 20 % (`1e7532b3`
traz a razão escrita ao lado do número).

## §207 — terceira DM: o produtor era a MINHA frota de lanes; par antes/depois medido, lane excedente morta

Terceira DM (`dm-9a51a750a0ecb1f1da1d`, io 14.4 MB/s sobre 8 processos da árvore de `herdr.exe(15064)`). O par
de medições, mesma janela, mesmo instrumento:

| | I: busy | I: lat | q_avg | cpu | ram_free | CREATION |
|---|---|---|---|---|---|---|
| ANTES (duas lanes pesadas minhas em paralelo) | 407.0 % | 205.36 ms | 4.07 | 92.9 % | 5.1 G | 140/s, parent python.exe(50212) |
| DEPOIS (lane excedente morta) | 31.4 % | 2.91 ms | 0.31 | 57.2 % | 14.4 G | 150/s, parent python.exe(43924) |

`python -m watcher profile 15064` nas duas amostras: **1.5 %** e **1.1 % da máquina** — o host nunca foi o
produtor; o custo é dos filhos.

**A causa nomeada, sem rodeio:** eu despachei DUAS lanes (`SuiteSpawnChurn` e `RedArmsTriage`) e cada uma corre
pytest — exactamente o que a regra que eu tinha acabado de escrever proíbe ("uma tarefa pesada de cada vez"). A
regra existia no `.github/copilot-instructions.md` (commit `7c3cbcc9`) e foi violada no mesmo turno em que foi
escrita. `SuiteSpawnChurn` estava parada em 15 % sem baseline (o seu censo media o próprio launcher) — **morta**;
o trabalho dela fica por fazer e não foi dado por feito. `RedArmsTriage` (45 %, quatro veredictos já assentes)
continua, sozinha.

Estado do tecto: em código (`scripts/suite-gate.py`, commits `84c9adbd`/`1e7532b3`/`2bf9c029`) — 20 % por
omissão, gaiola herdada pelos filhos, spawn escondido por `hidden_exec`, exit code do filho devolvido, re-checagem
por fatia.

## §209 - the six reds, one verdict each

(Pedido como §207; esse numero ja' era a "terceira DM" neste recibo quando a seccao foi anexada, e o §208
landou antes. Titulo preservado para a busca.)

Corrida que os produziu: `py -3 scripts/suite-gate.py` a **12 %**, `6 failed, 3213 passed, 4 skipped` em 967.84 s.
Omissao passou a 20 % (`1e7532b3`); cada braco abaixo foi re-checado por FATIA via `scripts/suite-gate.py`.
Evidencia de resultado em XML (`--junitxml`): o launcher (via job object) nao repassa o stdout do filho neste
harness, por isso os numeros citados sao contagens de `testcase`/`failure` do junit, nao "parece verde".

| # | braco | veredicto | prova |
|---|---|---|---|
| 1 | `test_app_lifespan_dispose.py::test_second_shutdown_is_idempotent` | **MACHINE** (premissa do braco) | 2 passed @20 % |
| 2 | `test_cookie_bridge.py::test_settings_roundtrip_auto_install_flag` | **FIXED** (codigo) | 60 passed @20 %; 0 reversoes |
| 3 | `test_no_console_children.py::test_no_invisible_program_spawn_in_tools` | **FIXED** (`2bf9c029`) | 7 passed @12 % |
| 4 | `test_perf_offender_gate.py::test_repository_is_clean` | **FIXED** (codigo + censo) | 3 passed @12 %; census `VERDICT: PASS` |
| 5 | `test_pressure_guard.py::test_supervisor_graceful_stop_kills_a_real_child` | **MACHINE** (prazo escalado) | 13 arms @20 % |
| 6 | `test_transcribe_fetch_readrate.py::test_the_support_probe_answers_for_the_real_binary` | **MACHINE** (sem gap) + sonda endurecida | 10 passed @12 % |

### 1 — `archive_db._conn` vivo depois do shutdown: e' o proprio desenho, e o braco mediu a hora errada

`close_connections()` documenta-se como RELEASE: a leitura seguinte de QUALQUER thread reabre (via
`_ensure_schema_ready` -> `_init_schema`, que reconstroi a ligacao de escrita). O braco afirmava `_conn is None`
depois de (a) ele mesmo ter feito `query("SELECT 1")` — que reabre — e (b) o segundo `with TestClient(app)`
relancar o `_boot_maintenance` da app.

Threads nomeadas no instrumento novo (`archive_db._last_opener`, log DEBUG `opened conn thread=...` por abertura,
`[OPEN]` no probe): **`boot-maintenance`**, **`entity-watcher`**, **`asyncio_0`**, `MainThread`.

Correcao: o braco observa o estado NO INSTANTE em que o dispose regressa (`_lifespan()` embrulha
`archive_db.close_connections`, que a app chama por `getattr(mod, fn)`), onde `_conn is None` e `_conns == []` SAO
propriedade; o que ficar vivo depois e' nomeado por `last_open_thread()`. Se o loop de shutdown for removido, o
snapshot nao existe e `_last()` levanta — o braco continua a poder ficar VERMELHO.

### 2 — a flag `auto_install_extension` revertia por uma sonda de ffmpeg em voo

Medido com um probe que embrulha `SettingsManager.save`:
`[LEAK] thread=ffmpeg-probe auto_install False -> True file=settings.json base=set`, stack
`_run_ffmpeg_probe -> _autofill_ffmpeg_if_needed -> self.save(updated)`.
A sonda lia `self._settings`, e cometia um payload inteiro FORA do `self._lock`: um `POST /api/settings` que ja
tinha gravado `False` era sobrescrito quando a sonda (de um modulo anterior, ainda a correr `_find_ffmpeg`) fechava
o ciclo. E' um defeito de producao, nao do braco.

Correcao em `backend/services/settings.py`: ler+compor+gravar sob UM `self._lock`, com `_vodrip_base` re-carimbado
ao estado de onde o payload foi derivado (para o merge CAS atribuir cada chave). Prova: mesma fatia de 3 ficheiros
que logava a reversao -> **0 revertidas** (`[LEAK]` so' a transicao esperada do proprio POST, e no ficheiro temp do
pid, nunca no `settings.json` real). `test_settings_*` (14 testes) verdes.

### 3 — `test_no_console_children`: 7 passed

`2bf9c029` (spawn por `hidden_exec.hidden_kwargs`). Re-checado a 12 %: 7 `testcase`, 0 `failure`. A minha edicao
seguinte no mesmo ficheiro (`scripts/suite-gate.py`, ver #4) manteve `hidden_kwargs` e o censo continua verde.

### 4 — `LRU-UNBOUNDED` em `archive_embed.py:100`: o achado era verdadeiro, e o resto do censo tambem

`@functools.lru_cache(maxsize=None)` e' cache de processo sem tecto — a regra do `tools/perf_offenders.py` esta
certa; a entrada no registry era uma excepcao sem NUMERO no `bound` (o proprio `_doc` exige um). Correcao no
codigo: `maxsize=_MODEL_ROOTS_CACHE_SIZE = 8` (2x o conjunto alcancavel de 4 strings de config) e a entrada
`LRU-UNBOUNDED|backend/services/archive_embed.py|_resolve_model_roots` **removida** do
`tools/perf_offenders_allow.json` (senao fica STALE).

Feito isso, o censo passou a falhar noutra linha — `SPAWN-NO-TIMEOUT scripts/suite-gate.py:78 main()` — porque o
meu proprio fix de #3 nao declara parede nenhuma. Correcao: `timeout=43200` como keyword REAL da chamada (dentro
do dict de `hidden_kwargs` o censo nao o ve) e `TimeoutExpired` -> exit 5 com mensagem. 12 h e' >7x a corrida
inteira mais lenta do censo (967 s a 20 %); nao trunca corrida honesta, impede e' o pendurado.

`py -3 tools/perf_offenders.py` -> `FINDINGS: 34 (accepted: 34, UNREGISTERED: 0, stale registry entries: 0)` /
`VERDICT: PASS`; `test_perf_offender_gate.py` 3 passed a 12 %.

### 5 — prazo de 5 s debaixo de tecto: o braco dizia a hora sem dizer a partilha

O `SHARE` de `backend/tests/cpu_share.py` e' medido UMA vez no import: na corrida vermelha ele estava >= 0.60 na
colecta, e a 10.45 s o processo ja' estava esfomeado. Medido agora com a mesma funcao, 5 amostras de 0.30 s, dentro
da gaiola:

```
--cpu 12 : 0.625, 0.729, 0.572, 0.520, 0.469   mediana 0.572  ->  prazo 5 s vira 8.7 s
--cpu 20 : 0.469, 0.362, 0.417, 0.156, 0.104   mediana 0.362  ->  prazo 5 s vira 13.8 s
in-gate  : [SHARE] first=0.625 second=0.520 third=0.051        (a cauda importa)
```

(A 12 % o `SHARE` de import mediu 0.21 e o pytestmark saltou 13 bracos com o numero no motivo — o guarda do modulo
funciona; o que nao funcionava era o prazo dentro dos bracos que chegavam a correr.)

Correcao: `_wall_budget(5.0)` mede `cpu_share(0.15)` NO MOMENTO da afirmacao e escala o prazo
(`5 / max(min(share, 1), 0.10)`, piso 0.10 = 50 s, dentro do relogio de 180 s do `pytest.ini`). A propriedade
("o filho morre, o supervisor confirma, ha' uma linha de log") fica intacta; so' o prazo deixa de mentir. Aplicado
ao vermelho/verde R4 e ao stop graciosos. 13 arms verdes a 20 %.

### 6 — o ffmpeg da WinGet TEM `-readrate`; a sonda e' que podia mentir

A mao: `ffmpeg -h full | grep -i readrate` ->
`-readrate <speed>   read input at specified rate`, versao `8.1.1-full_build-www.gyan.dev`; e dentro da gaiola o
probe real mediu `[READRATE] ff=...WinGet\Links\ffmpeg.exe ok=True elapsed=0.15s` (0.16 s a 12 %). Nao ha' gap de
capacidade.

Havia, isso sim, um defeito: uma sonda que FALHA (spawn transitorio/timeout) gravava `False` no
`_READRATE_SUPPORT` para o resto do processo — e um `False` em cache desliga em silencio o tecto de leitura que a
sonda existe para manter ligado (~160x realtime medido a 2026-11-07). Correcao em
`backend/services/archive_transcribe.py`: falha de sonda responde `False` para ESTA chamada e NAO e' cacheada.

### Ficheiros

`backend/services/settings.py` · `backend/services/archive_db.py` · `backend/services/archive_transcribe.py` ·
`backend/tests/test_app_lifespan_dispose.py` · `backend/tests/test_pressure_guard.py` · `scripts/suite-gate.py` ·
`tools/perf_offenders_allow.json` · este recibo.

Nada foi enfraquecido: nenhum skip virou passe, nenhuma propriedade caiu, o filho real continua filho real em #5 e a
negativa de capacidade continua a existir em #6 (so' deixa de ser cacheada a partir de uma falha).

## §208 — a "morte silenciosa" (rc=1, sem traceback) era o LOCK da suite a esperar 600 s dentro de um deadline de 180 s

Fechado com a causa medida, não com uma hipótese. Sintoma: corridas que terminavam `exit 1` sem resumo e sem
JUnit (`exit 1 (no JUnit report at G:\Temp\suite-gate-*.xml)`), gastas três vezes hoje.

Causa, lida na pilha que o wrapper finalmente mostrou:

```
File "backend/conftest.py", line 550, in _reap_vodrip_scratch
    _acquire_suite_lock()  # one pytest session per temp root
File "backend/conftest.py", line 709, in _acquire_suite_lock
    time.sleep(2.0)
+++++++++++++++++++++++++++ Timeout +++++++++++++++++++++++++++
```

`conftest` toma `.vodrip-pytest-suite.lock` para correr UMA suite de cada vez, e esperava até
`VODRIP_PYTEST_SUITE_WAIT_S` (600 s por omissão). `backend/pytest.ini` tem `timeout = 180` por teste, e a espera
acontece DENTRO de uma fixture — a segunda sessão era morta a meio da espera: sem traceback, sem resumo, exit 1.
Uma espera que não cabe no deadline não é espera, é morte silenciosa; e a linha "waiting for the other session"
ia para um stdout que o launcher não retransmite.

Corrigido nos dois sítios que decidem:
- `backend/conftest.py`: a espera passa a **120 s** (abaixo dos 180 s), por isso desiste primeiro e a corrida
  continua na sua própria scratch — a mensagem aparece no log em vez de ser cortada;
- `scripts/suite-gate.py`: **recusa** arrancar quando o lock está na mão de um pid vivo (`exit 6`, nomeando-o).
  "Uma tarefa pesada de cada vez" é o motivo de o ficheiro existir, logo é imposto onde a segunda sessão nasce.

Prova: `scripts/suite-gate.py backend/tests/test_no_console_children.py` -> `exit 0 — passed=7 failed=0
errors=0 skipped=0 in 123.803s` **com veredicto JUnit**. Antes da mudança, a mesma forma devolvia
`exit 1 (no JUnit report ...)`. Commit `9275d3cf`.

Nota de honestidade sobre o `123.803s`: o ficheiro corre em 3.6 s; o resto foi uma espera de lock de uma sessão
anterior minha. Foi essa espera, agora limitada, que produzia o "silent death".

## §208 — §206's number, settled: the suite's creation rate, before and after

§206 already carries the second stutter DM; this section is the follow-through the ticket asked for under that
number. §207 named the fleet as the producer of the *interactive* stutter; this one is about the suite's own
creation rate, measured with one instrument, before and after.

### The instrument

`scripts/spawn-census.py` (commit `99bfed3a`). It polls `psutil.Process(root).children(recursive=True)` every
50 ms and counts every PID it has never seen as one creation; it launches nothing of its own (the workload is the
command after `--`, spawned through `hidden_exec.hidden_kwargs`), paints no console, needs no admin, and does not
invent a number when it cannot read a parent: **the count happens first, the attribution is best-effort**.

```
py -3 scripts/spawn-census.py --run --interval 0.05 --json runs/spawn-census-{before,after}.json \
      -- py -3 scripts/suite-gate.py backend/tests
```

Caveat, stated because it bounds every number below: a child that lives shorter than 50 ms between two polls is
never seen. The count is therefore a FLOOR, and both runs share it.

### BEFORE — the whole backend suite under the ceiling launcher

```
creations/s peak : 10   (busiest second 1030)
mean creations/s : 0.20 over 1291.6 s    (13006 samples)
total creations  : 253
top parents by count:
    107  python.exe :: python -m pytest backend/tests -q --no-header -rf
     62  System Idle Process ::                                    <- parent already dead at read time
     10  powershell.exe :: ... Get-PhysicalDisk ...
      8  nvidia-smi.exe :: --query-gpu=utilization.gpu,memory.total,memory.free ...
      7  python.exe :: -c import ctypes, os, sys, threading, time  <- the wedge child, test_asr_stall_supervisor
      4  python.exe :: ...\backend\scripts\...
      4  python.exe :: -m pytest --impact tests/_impact_scratch/... <- the nested runs of test_impact_selfcheck
      3  node.exe :: scripts/write-asr-runtime-manifest.mjs
      3  nvidia-smi.exe :: --query-compute-apps=pid,used_gpu_memory ...
top CHILDREN by cmdline (what was actually created):
     81  conhost.exe :: \??\C:\WINDOWS\system32\conhost.exe 0x4
     62  ?  (metadata lost: the parent was already gone)
     22  nvidia-smi.exe --query-gpu=utilization...
     10  powershell.exe ... Get-PhysicalDisk ...
      7  python -c import ctypes ...            <- real kill arms
      6  python -u -m services.preview_asr_worker
      5  nvidia-smi.exe --query-compute-apps...
      4  ffmpeg.exe -hide_banner -encoders
      3  python -m pytest --impact ...
workload rc: 1 (the reds of §207, inherited — see below)
```

### Where the 253 actually are

| family | creations | what it is | cut? |
|---|---|---|---|
| `conhost.exe` | 81 (32 %) | one per **hidden** spawn: `CREATE_NO_WINDOW` gives the child its OWN console | **NO — it is a law** |
| telemetry (`nvidia-smi` 27 + `powershell` 13) | 40 + their conhosts | `services/resource_governor.py:324`, `services/gpu_detect.py:44,125,273,294`, `services/disk_detect.py:306`, `services/os_services.py:139` — TTL-cached probes of the host the tests happen to run on | no (production caching, not a test spawn) |
| one-interpreter-per-arm pids | 8 (4 children + 4 conhosts) | `backend/tests/conftest.py` + 4 call sites | **YES — landed** |
| real children that ARE the property | 30 | see the KEPT table | no |
| orphans whose parent was gone before the read | 62 | short-lived children; the instrument cannot attribute what no longer exists | n/a |

### The cut: four arms that only needed a NUMBER now share one session child

The four arms (dead owner row, dead lock holder, dead `.owner` marker, a live foreign consumer) differ in the
**data** they write, never in the child's existence — exactly the "reuse across arms that differ only in data"
case. Two session-scoped fixtures replace four per-arm interpreters:

- `backend/tests/conftest.py:137` `dead_pid` — one child, already reaped, for the whole session;
- `backend/tests/conftest.py:147` `live_foreign_pid` — one live child kept for the session, killed at its end;
- call sites: `backend/tests/test_scratch_db_teardown.py:375`, `backend/tests/test_suite_lock.py:44`
  (its own `_reaped_pid` helper deleted), `backend/tests/test_transcribe_queue_starvation.py:70`
  (its `_dead_pid` helper deleted), `backend/tests/test_dead_owner_and_fetch_timeout.py:55`;
- the three per-file `SpawnPopen(...)` helpers and their function-level `import sys` are gone with them.

4 children (+1 conhost each) → 2 children (+2 conhosts): 8 creations → 4, on every full run.

### The cut I measured, refused, and REVERTED (recorded so nobody re-derives it)

Tempting and wrong: "route the tests' own `subprocess.run` through `hidden_spawn` so they stop allocating
consoles". I converted twelve test files before measuring the premise. The premise is FALSE on this box:

```
5 children of a console-less parent, same probe, same census:
  plain  subprocess.run  -> total creations  7   (1 conhost for the whole family)
  hidden hidden_spawn    -> total creations 12   (6 conhosts: one per child)
```

`CREATE_NO_WINDOW` does not remove the console, it **allocates a private one**, so every hidden spawn costs
TWO creations, while a plain child of a process that already owns a (hidden) console costs ONE and inherits
silently. The 81 `conhost.exe` rows are the invoice for `scripts/lib/hidden_exec.py`'s and
`backend/services/hidden_spawn.py`'s flags — the flags the law at `backend/tests/test_hidden_spawn.py:37`
requires unconditionally because of the 4.09 s window flash measured on 2026-11-07. Turning that law into a
predicate ("flags only when the parent owns no console") would delete ~30 % of the suite's creations, and it is
the OWNER's decision, not a perf lane's: it trades a measured window flash for a measured creation count.
The twelve converted files were reverted byte-identical (`git checkout --` on the explicit paths); `git status`
shows none of them.

### KEPT, per site, with the reason

| site | why the spawn stays |
|---|---|
| `backend/tests/test_asr_stall_supervisor.py:_spawn` (7) | the child IS the property: a stalled supervisor is killed and the kill is observed |
| `backend/tests/test_pressure_guard.py` (kill arms) | a real `TerminateProcess` on a real child; a stub would assert nothing |
| `backend/tests/test_preview_asr_sidecar_e2e.py:62` (6) | a live `services.preview_asr_worker` spoken to over real pipes — the pipe protocol is the subject |
| `backend/tests/test_impact_selfcheck.py:105` (4 nested pytest) | the pytest run IS the subject: the plugin must work inside a real pytest |
| `backend/tests/test_archive_search_cache_lock.py:43`, `test_lock_lint.py:35`, `test_perf_offender_gate.py:35` | the linter/gate under test is a real program; a fake would test the fake |
| `taskkill` arms | killing a real wedged pid is the assertion |
| telemetry probes | production TTL-cached behaviour; the suite is not the place to change what the app does |

### AFTER — the same command, the same workload, the same instrument

```
creations/s peak : 14   (busiest second 732)
mean creations/s : 0.25 over 971.4 s
total creations  : 239
top parents: 109 pytest, 37 orphans, 15 nvidia-smi, 7 powershell, 7 wedge `-c`, 4 backend\scripts, 4 conhost
top children: 90 conhost.exe, 37 "?", 24 nvidia-smi, 8 wedge `-c`, 7 powershell, 6 nvidia-smi compute-apps,
              3 nested pytest, 3 preview_asr_worker
workload rc: 1
```

| | before | after |
|---|---|---|
| total creations, one full run | **253** | **239** (−5.5 %) |
| mean creations/s | 0.20 | 0.25 |
| peak creations/s | 10 (s 1030) | 14 (s 732) |
| seconds watched | 1291.6 | 971.4 |

**Read those honestly, not as a win.** The two runs are the same workload but not the same box state: the BEFORE run
shared the machine with another lane's slice (1291.6 s), the AFTER run had it alone (971.4 s). Total fell 14, of
which only 4 are mine; the rest is telemetry/orphan variance (nvidia-smi 27→30, powershell 13→7, orphans 62→37).
The PEAK **rose** and the rise is not my change either: with per-creation records now in the JSON, second 732 is
**three `services.preview_asr_worker` children started in the same second** by
`backend/tests/test_preview_asr_sidecar_e2e.py:161` — `test_replies_are_correlated_by_id_over_a_real_pipe` gives
each of its 3 threads its OWN child (the comment at :175 says why: a shared child's `recv()` would read another
thread's reply, so sharing would hang or assert on the wrong response). Ten more rows in that second are orphans
whose parent was already gone. A storm like that is a property, not a leak.

### Verdict

**The per-arm pid cut is landed and green; it buys 4 creations of 239 (1.7 %) and it cannot move the peak.** The
suite's creation budget, measured, is:

- **32 % — the conhost invoice of the anti-paint law** (`CREATE_NO_WINDOW` = one private console per hidden
  spawn). Only the owner can spend that: the flags exist because of a measured 4.09 s window flash over a game, and
  `backend/tests/test_hidden_spawn.py:37` asserts them unconditionally. **The lever, exactly:** make
  `hidden_exec.hidden_kwargs` / `hidden_spawn.kwargs` pass the flags only when the parent owns no console
  (`GetConsoleCP() == 0`). Measured cost/benefit on the same probe: 5 children, 7 creations plain versus 12 hidden.
  On the suite's population that is ~81 creations of 239.
- **16 % — host telemetry** (`nvidia-smi` 30 + `powershell` 7) from TTL-cached probes
  (`services/resource_governor.py:324`, `services/gpu_detect.py:273,294`, `services/detect/disk_detect.py:306`,
  `services/os_services.py:139`). Cutting it means changing what the app does between requests; not a perf lane's call.
- **~12 % — real children that ARE the property** (wedge kills, sidecars, linters, nested pytest). Kept, per site,
  in the table above.
- **~5 % — one-interpreter-per-arm pids.** Cut to session scope here.

What was actually wrong on my side, and is now fixed: four arms booted an interpreter each just to learn a pid, and
my own first instinct — routing the tests' plain spawns through `hidden_spawn` — would have made the number
**worse**, which the 7-versus-12 probe caught before it landed.

### Reds of the AFTER run, so nobody reads them as this section's

`6 failed, 4 skipped`, rc=1, from `G:\Temp\suite-gate-45796.xml`:

| red | standalone verdict |
|---|---|
| `test_archive_enrich_v2.py::test_transcribe_enqueue_not_gated_on_worker_live` | **PASSES alone** (74 passed with the search-filters file) — merged-run ordering |
| `test_archive_enrich_v2.py::test_transcribe_skips_covered_and_recently_failed` | same slice, PASSES alone |
| `test_archive_enrich_v2.py::test_endpoint_archive_smart_enrich_gate` | same slice, PASSES alone |
| `test_archive_search_filters.py::test_migration_adds_kind_column_and_backfills` | same slice, PASSES alone |
| `test_archive_search_filters.py::test_fts_migrated_to_external_content` | same slice, PASSES alone |
| `test_archive_transcribe_download.py::test_fetch_heartbeat_watchdog_refreshes_job_mid_fetch` (`'Proc' object has no attribute 'stdout'`) | **RED standalone too** (`3 passed, 1 failed`, 5.2 s) — that file is **another lane's uncommitted WIP** (`git status`), untouched here; the red is inherited, not mine |

The BEFORE run (rc=1) predates the JUnit verdict of `§207`; the reds it carried were that section's six.

## §210 — `archive.db` (H:/VOD.RIP-data): atribuição por tabela, medida (contagem de linhas; bytes NÃO atribuídos)

Pendência #23 do quadro. Medido agora, só leitura (`mode=ro`, URI), sem tocar no ficheiro:

```
H:/VOD.RIP-data/archive.db   11.33 GiB
33 tabelas; linhas por tabela (top 14):
  25 459 338  messages            (e o gémeo FTS: messages_fts + messages_fts_docsize, mesmo número)
   5 829 516  transcripts         (idem: transcripts_fts + transcripts_fts_docsize)
   1 961 817  transcript_embeddings
   1 340 694  messages_vocab
     278 837  transcripts_vocab
      92 952  messages_fts_data
      42 563  transcripts_fts_data
      24 695  messages_fts_idx
      20 171  videos
      15 265  entity_hits
```

**Bytes por tabela: NÃO PROVADOS.** `SELECT ... FROM dbstat` devolve `no such table: dbstat` nesta build do
sqlite (a extensão não está compilada no `sqlite3` do Python 3.11 desta caixa), e o `sqlite3_analyzer` não está
instalado. O que fica medido é a contagem de linhas; o que falta é o peso. `CANNOT-MEASURE` declarado, com o
comando tentado colado, em vez de uma estimativa apresentada como facto.

O que as contagens já decidem: `messages` (25.5 M) com o seu índice FTS é o candidato dominante, e
`transcript_embeddings` (1.96 M × 384/1536 floats) é o segundo. Retenção e inserção sem limite são o eixo do fix,
e a decisão fica para quando houver bytes por tabela — via uma build do sqlite com dbstat ou `sqlite3_analyzer`.

## §211 — A SUÍTE COMPLETA DO BACKEND ESTÁ VERDE: `exit 0 — passed=3219 failed=0 errors=0 skipped=4 in 843.407s`

Corrida definitiva na árvore corrigida, através do launcher com tecto declarado:

```
py -3 scripts/suite-gate.py
suite-gate: ceiling 20% of the machine, 1 target(s): backend/tests
suite-gate: exit 0 — passed=3219 failed=0 errors=0 skipped=4 in 843.407s
```

É o veredicto que a pendência #24 pedia desde o §193, e o primeiro `exit 0` de uma corrida completa hoje. O
caminho até aqui, cada passo com a sua medição:

| corrida | rc | resultado | o que mudou depois |
|---|---|---|---|
| §197-§200 (antes) | 1 | morte silenciosa, sem resumo | lock de 600 s dentro de um deadline de 180 s (§208) |
| 12 % de tecto | 1 | `6 failed / 3213 passed` | seis vermelhas triadas (§209): 4 defeitos reais, 2 de máquina |
| 20 %, primeira | 1 | `3217 passed / 2 failed` | um duplo sem `.stdout` e um snapshot lido tarde demais |
| **20 %, final** | **0** | **3219 passed, 0 failed, 4 skipped** | — |

Os 4 skipped são os braços que medem a share de CPU e a declaram abaixo do piso quando o processo está
estrangulado (`cpu_share.require_cpu`), cada um nomeando o número — não são verdes disfarçados. As 843 s de parede
são o custo real da suite a 20 % de tecto (antes: 967-1291 s sem tecto nenhum), e a caixa ficou livre para o
trabalho interativo do dono durante toda a corrida.

## §212 — Bend 2: a família 6 de leis vem para a frente (o plano de warm particiona todas as linhas)

O dono ordenou (2026-10-29) que vodrip **use** o bundle Bend 2, não que o copie. O que faltava não era o
porte (`docs/bend/` já é byte-idêntico ao `I:\!manager`) nem o gate (`tools/bend_verify.sh` já corria): era uma
lei sobre a decisão que **este** trabalho novo introduziu, o plano de warm por canal.

### O que é afirmado

`planChannelWarmUrls` (`src/previewPlayerUtils.ts`) percorre cada linha de um canal, fica com as N mais recentes
por plataforma, e classifica cada uma em **exactamente uma** de três classes: DEDUPED (a mesma media já aceite
noutra plataforma), UNSUPPORTED (o URL não nomeia plataforma nenhuma) ou KEPT (vai para o endpoint de batch).
O código já afirma isto — `console.assert(deduped + unsupported + kept.length === planned)` — mas um assert só
cobre as entradas que alguém correu. Em Bend é uma afirmação sobre **todas**:

```
warm_plan_dedupes_exactly_the_duplicate
warm_plan_never_keeps_a_duplicate
warm_plan_keeps_exactly_the_url_that_is_not_a_duplicate
```

### A prova

```
bash tools/bend_verify.sh   -> gate green  (17 leis, 4 controlos negativos, 7.5 s)
python tools/bend_proof_ledger.py -> green  laws=17
```

`NEGATIVE_WARM.bend` é o controlo: classifica um duplicado como deduped **e** como kept, o defeito que o
assert de produção existe para apanhar, e o gate exige que ele falhe nomeando
`Location: warm_plan_never_keeps_a_duplicate`.

### O espelho, visto vermelho

`src/warmScope.test.ts` ganhou três braços nomeados pelas leis, contra as 27 linhas reais do canal `ch_mrafykd6`.
Foi **visto falhar** contra um planner com o ramo de dedupe removido — 3 falhas, a que importa é
`warm_plan_never_keeps_a_duplicate: expected true to be false` — e verde (7/7) contra o planner real:

```
node node_modules/vitest/vitest.mjs run src/warmScope.test.ts
  mutado: Tests 3 failed | 4 passed (7)
  real:   Tests 7 passed (7)
```

### Duas leis removidas antes do commit, e porquê

A primeira versão trazia também `judge_join_accelerates_*` (a decisão de acelerar no join warm→cold). **Foi
removida**: não existe função de produção que a alcance. A regra F-6 do bundle exige que cada lei nomeie a
entrada de produção que a atinge, e uma lei sobre uma decisão que nenhum código consulta é um modelo virado para
a frente — prosa com sintaxe de prova. Fica registada aqui como o trabalho seguinte: quando o jogador passar a
consultar essa decisão (`headLow` = o head warm a acabar, `coldReady` = a fonte cold respondeu), a família volta
com a função que a consome no mesmo diff.

### O que isto NÃO prova

Nem um milissegundo. O orçamento de 3000 ms continua a ser do falsificador, e na mesma sessão a matriz de
plataformas voltou a passar com números reais:

| braço | ms | veredicto |
|---|---|---|
| Twitch VOD (`url:card`) | 2229 | PASS |
| YouTube (`url:card`) | 2345 | PASS |
| Kick (startup) | 1452 | PASS |
| Kick (live + vod, cache de head) | 506-791 | PASS |

## §213 — STUTTER: quem é o culpado quando o acusado é um HOST (medido, com par antes/depois)

O DM do watcher acusou a árvore de `herdr.exe(23724)` — que é **hospedeiro de terminal**: a CPU/IO medidas
são dos filhos. Cadeia encontrada com `psutil` (não por palpite):

```
python.exe(44872)  <- python.exe(34016) <- bun.exe(32472) <- omp.exe(2340) <- herdr.exe
   cmdline: python tools/nsfw/intervalo-nsfw.py --files-from state/mapa-2026-11-08/alvos.txt ...
ffmpeg.exe(29448)  <- python.exe(39468) <- python.exe(45236) <- omp.exe(30108) <- herdr.exe
   cmdline: python tools/nsfw/intervalo-nsfw.py --files-from state/mapa-2026-11-08/alvo1.txt ...
pythonw.exe(38336) <- pythonw.exe(14108)          # ÓRFÃO, sem lane nenhuma
   cmdline: pythonw.exe H:\!gravador\tools\nsfw\scan.py --files-from ...
```

Três produtores da **mesma classe**: `intervalo-nsfw.py:70` (`threads = ... or 2`) e a linha ~81
(`nf.iter_frames(..., threads=threads, hwaccel=False)`) que canaliza rgb24 de resolução cheia
(720x1280@15fps = 41.5 MB/s por stream, contado duas vezes como leitura + escrita), mais um órfão com
3.41 GB de commit.

### O que foi feito, e o número

| passo | instrumento | antes | depois |
|---|---|---|---|
| parei a MINHA duplicata e a fundi na varredura da lane irmã | `python -m watcher perf` | `disk_lat=18.3ms stall_gap=19ms cpu=53.5%` | `disk_lat=0.8ms stall_gap=0ms` |
| mesma medição, segundo passe | idem | — | `cpu=61.9% I: busy=18.7% G: 20.9%` |
| o sweep sobrevivente **continua a trabalhar** | stdout do próprio sweep | — | `400/14284 quadros (3%) 44s` |

Teto declarado para qualquer relançamento desta varredura:
`python -m watcher run --cpu 20 -- env NSFW_THREADS=1 python tools/nsfw/intervalo-nsfw.py --fps 15 --piso 0.20 --resume`.

O conserto de classe (trava de instância única, `threads=1` por omissão, spawn escondido, linha de
lançamento com teto) foi **despachado** para a lane `GravadorSweepCage`, porque não é uma edição de uma
linha e o dono ordenou que a DM de stutter mande subagente quando o conserto é maior que isso.

### E o que o DM vai carregar daqui para a frente

O composer `watcher/herdr_notify.py` agora nomeia **o projecto do maior movedor de bytes**
(`_owner_project()`, mapa `state/herdr/project-map.json`, raiz mais longa vence, correspondência por
substring porque uma raiz pode ter espaços; `None` em vez de um projecto vizinho). Commit `3b7163b` em
`I:\!watcher`, 2 braços de teste novos, arquivo inteiro verde (36 → 38).

### §213.1 — o conserto de classe CHEGOU (H:\!gravador `bf3a1bd`), com os números da própria lane

| o que | antes | depois |
|---|---|---|
| io da varredura (instrumento: `watcher perf`) | `118.16 MB/s` python + `118.72 MB/s` ffmpeg, resolução nativa | `0.16 MB/s` no braço isolado com teto; `18.35 + 13.14 MB/s` no sweep de produção (lê o mp4 de origem) |
| decodes do mesmo acervo | dois (duas cópias a correr) | um — a segunda cópia publica o pid dono e sai com **rc 0** |
| `mp.Pool` de `scan.py:638` | `CreateProcess` flags `[0, 0]` (sem console flag) | `CREATE_NO_WINDOW`, provado nas flags reais: 2/2 marcados, controlo 0/2 |
| threads | `or 2` (`intervalo-nsfw.py:117`, `scan.py:47`) | `or 1`, com `NSFW_THREADS` propagado a nf/picos/onnxruntime |
| pipe do quadro | rgb24 720x1280@15fps = 41.5 MB/s | lado maior em 320 (input real do `320n`), 16x menos pipe |
| teto | nenhum | `vigia.py:67 TETO_CPU = 20`, aplicado em `vigia.py:424` |
| trabalho | — | **continua a completar**: json de produção escrito às 22:14, `8819 amostras`, `dur 587.9`, `completo True`, 32 trechos |

A equivalência do detector foi MEDIDA antes de mexer no pipe (6 quadros reais: tensor bit-idêntico no
caminho de refino, `max|Δ| = 0.0`; no caminho ffmpeg o score decisivo moveu no máximo `0.045`), e o
coalescing foi provado com dois braços vivos + um controlo negativo com o dono do lock morto (o lock é
roubado corretamente).

### §213.2 — o mapa de projectos tinha um buraco, e era este

`H:\!gravador` **não estava** em `I:\!watcher\state\herdr\project-map.json`, então `_owner_project()`
respondia `None` justamente para o produtor do incidente. Registado (o mapa é a identidade de panes, e um
projecto que move bytes pertence lá). O braço de teste do `None` foi movido para uma raiz que não existe,
e o de `gravador` passou a exigir a atribuição — 2/2 verdes.

## §214 — o stutter nº8 era desta lane: uma varredura recursiva SEM tecto (e o que ficou de guarda)

Atribuição honesta: o DM acusa a árvore de `herdr.exe(23724)`, mas o produtor desta vez **não** é código
do projeto — é um comando meu: `grep -rln "warm_refresher" --include=*.py .` sobre a árvore inteira
(`node_modules`, `.git`, `tmp/`), na mesma janela que um `vitest` e um `pytest`. As duas ocorrências
anteriores foram um sweep órfão e um sweep duplicado, ambos já consertados (`H:\!gravador bf3a1bd`);
esta é a terceira forma da mesma classe: trabalho pesado nascendo fora do `watcher run`.

| | medido |
|---|---|
| episódio (DM) | io 19.0 MB/s em 2 processos da árvore, **57.947 ms/op** no disco, interrupt 24.4 % |
| depois (mesmo instrumento, `watcher perf`) | cpu 24.4 % de 20, `disk_lat=4.2ms`, `stall_gap=3ms`, `I:` q_now=5 busy 3.3 % w=2.74 MB/s |
| veredicto vivo | `stall.window [crit] measured=35 attributed=ffmpeg.exe(38444)` — e esse pid **já não existe** (verificado com psutil: nenhum ffmpeg vivo), logo é a cauda do mesmo episódio |

Regra que fica: busca em árvore usa a ferramenta `grep` (ripgrep, limitada), não `bash grep -r`; e o que
tiver de varrer passa por `watcher run --cpu N --cwd <repo> -- …`. Medido agora: nada meu fora do tecto.

### Dois consertos de ferramenta que o episódio expôs

1. **`herdr-dm.py --body-file`** (`I:\!watcher 9a4014a`). O corpo de uma DM passou por `--body "…"` com
   backticks e o **shell executou** os comandos: o registo chegou com os trechos substituídos por nada e o
   rc foi 5, ou seja "entregue". Agora `--body-file` lê UTF-8 de ficheiro e é recusado junto com `--body`;
   dois braços provam que backticks/aspas/`$HOME`/newline chegam byte-idênticos (40 testes verdes).
2. **O gate do Kick já não enterra linhas** (`backend/services/preview/warm_refresher.py`). Medido no
   ledger real `vod-warm-refresh.jsonl`: **63 falhas Kick contra 12 sucessos**, oito delas `KickGateError`
   no **mesmo segundo**, cada uma escrita em `dead` com cooldown de 1 h e nunca retentada até expirar —
   cobertura warm do Kick em **2/33 (6 %)** enquanto as cabeças em disco passavam dos 6 h do piso.
   Uma recusa de gate é a resposta da **plataforma**, não da linha: o resto das linhas daquela plataforma
   é saltado e nenhuma vai para `dead`.

   Prova (`py -3 -m scripts.prove_warm_refresher gate`, estado isolado por braço):

   ```
   com o conserto:    {"rows": 4, "gate_closed_skipped": 4, "failed": 0, "dead_kick_after": 0}  GATE-PROOF PASS
   sem o conserto:    {"rows": 4, "gate_closed_skipped": 0, "failed": 2, "dead_kick_after": 2}  GATE-PROOF FAIL
   ```

   O braço também ganhou reset de estado: a primeira corrida verde falhou com `dead_kick_after=2` porque o
   estado de rascunho guardava o enterro do braço RED anterior — um cooldown de 1 h lido como resultado.

### Cobertura warm medida por plataforma (o instrumento do próprio refresher)

`head_is_fresh` sobre as 300 linhas do plano, canal × plataforma:

| plataforma | planeadas | quentes | cobertura |
|---|---|---|---|
| Twitch | 267 | 229 | **86 %** |
| Kick | 33 | 2 | **6 %** (o defeito acima) |
| YouTube | 0 | — | caminho próprio (`prog_head`), fora deste plano por desenho |

19 de 41 células (canal, plataforma) não estavam completas; as de Kick são todas as mesmas — o gate fechado.

### §214.1 — o conserto do gate, medido ao vivo: Kick 2/33 → 10/33 numa passagem com tecto

Uma passagem **só de Kick** com o conserto carregado (`tmp/prove_kick_recovery.py`, estado isolado,
`watcher run --cpu 30`, orçamento 180 s, `max_rows=8`):

```json
{"kick_rows": 33, "warm_before": 2, "warm_after": 10, "captured": 8, "failed": 0,
 "gate_closed_skipped": 0, "dead_skipped": 0, "by_platform": {"Twitch": 0, "Kick": 8},
 "network_calls": 8, "ms": 120125}
```

Leitura: antes do conserto a mesma passagem gastava as linhas de Kick em `KickGateError` e as enterrava
(`dead_skipped=67` na passagem real); agora 8 capturas reais, **zero** falhas, **zero** enterros, e a
cobertura sai de 2/33 para 10/33 (o resto é ritmo do governor de rate, não defeito). Tecto declarado: 30 %
da máquina, 120 s de parede.

O braço de prova (`prove_warm_refresher gate`) ficou determinístico: linhas sintéticas com título,
duração e data distintos (quatro falsas iguais dedupavam para UMA via `same_warm_stream`, medido
`gate_closed_skipped=1` em vez de 4) e estado de rascunho apagado por braço (o `dead` de 1 h do braço RED
era lido como resultado do GREEN). Vermelho: `{0, failed:4, dead:4} FAIL` → verde: `{4, 0, 0} PASS`.

## §215 — a fila de transcrição estava morta, e a causa tinha 284 linhas de lixo à frente

Pedido: "AUDITORIA transcrições: pipeline, custo, cobertura, falhas silenciosas — system-shape + números".

### Cobertura real (arquivo de 12 GB, leitura read-only)

| plataforma | vídeos | com transcrição | % | parqueado `captions_unavailable_at` | `blocked` | sem transcrição e SEM razão registada |
|---|---|---|---|---|---|---|
| youtube | 13 023 | 6 474 | 49,7 % | 1 487 | 0 | 5 062 |
| twitch | 5 737 | 178 | 3,1 % | 0 | 15 | 5 544 |
| kick | 1 430 | 14 | 1,0 % | 0 | 0 | 1 416 |
| total | 20 190 | 6 666 | 33,0 % | 1 487 | 15 | **12 022 (59,5 %)** |

`transcripts`: 5 829 516 segmentos em 6 667 vídeos. `transcript_kind` só tem 15 linhas (`blocked`) — o sucesso
não escreve veredicto, e o silêncio de 12 022 vídeos não distingue "nunca tentado" de "falhou sem registo".

### A falha silenciosa, com o culpado

`archive_jobs`: 896 `transcribe` em `queued` (1 `running`, 335 `done`, 175 `failed`). Amostra de 400 linhas
em fila: **400/400 com `archive_path IS NULL`**, durações até 160 340 s (44 h) — são sessões de livestream
(`twitch-live-<canal>-<epoch>`), não VODs. A porta (`enqueue_job`) recusa-as desde 2026-10-28, mas **as 284 que
já estavam na tabela nunca foram varridas**: cada claim gastava uma tentativa a baixar dezenas de horas de HLS
antes do ASR, e é por isso que o ledger de 24 h lê 1 `done` / 3 `failed`, com `reclaimed 3/3 times` e
`ASR worker wedged: no progress for 150 s`.

Conserto: `archive_db.park_live_placeholder_transcribe_jobs()` — parque TERMINAL (`attempts = max_attempts`,
razão escrita) e uma varredura por processo dentro de `_claim_next_job`. **Aplicado ao vivo: 896 → 612 em fila**
(495 Twitch numéricos + 85 Kick uuid + 32 YouTube continuam legítimos). Vermelho primeiro: com a varredura
desligada o teste de claim escolhe `live-9` em vez de `real-9`; verde depois: 2 testes.

## §216 — o clique quente: o master vinha de um resolve (404), e a onda de boot varria 45 canais por chardet

### O defeito, reproduzido em três linhas

`warm/status` de uma linha Kick totalmente quente: `ready=true seconds=10.0 playlist_cached=true`. O pedido
seguinte, `GET /api/preview/hls/<sid>/master.m3u8`, respondeu **404 "Preview session has no upstream master
yet" em 16 ms** — três vezes seguidas, até o resolve do Kick terminar. Ou seja: o clique **não usava o head que
já estava no disco**; esperava por uma resolução que não precisava. O gate traduziu isso em
`ATTRIB: master-retries(N)-despite-ready` e **24/24 braços** acima do orçamento de 400 ms (frames 629–4699 ms).

Conserto em duas metades, ambas medidas:

| metade | antes | depois (mesma linha, mesmo servidor) |
|---|---|---|
| master da sessão | 404 ×3–21, 16 ms cada, até o resolve | **200 em 15–31 ms**, variante única apontando para a playlist quente via proxy local |
| playlist de mídia | — | **200 em 32 ms**, `#EXT-X-ENDLIST` do disco |
| criar sessão (Twitch) | **357–552 ms** (GQL+Usher por clique) | **94 ms** — o resolve é pulado quando o head está no disco |
| segmentos | — | 10–46 ms do disco (`resource?id=`) |

### O gate depois do conserto (mesmo instrumento, mesma máquina)

`node scripts/verify-warm-instant.mjs --port 7897 --phase` → **RED 24/24** ainda, mas com a atribuição
mudada: os braços Kick/Twitch agora mostram `master [...]` **s=200** e segmentos de 10–80 ms. Os melhores
braços caíram para **586 ms (Twitch #2)** e **633 ms (Kick #6)**; e apareceu a classe que faltava ver, porque
antes ela estava escondida atrás do resolve:

- **fome de executor**: `session-create` de **16 520 ms** (Kick #7), 3 432 ms e 2 069 ms (Twitch #8/#3) em
  linhas que já estavam quentes — não é rede, é fila.
- **YouTube** continua em ~1,0–1,3 s até `meta`, e o master dele responde 404 por desenho (é progressivo).

### A causa medida da fome: `chardet` na onda de boot

`py-spy record --pid <servidor> -d 6` e a contagem de folhas de pilha: **15,7 % de todas as amostras dentro de
`chardet.detect`**, alcançado por `requests.models.text` → `apparent_encoding` em
`youtube_innertube._resolve_profile` → `manifest.text`. O processo segurava **182 473 chamadas de leitura por
segundo a 0,37 MB/s** (2 bytes por syscall) e 87,5 % de um núcleo **sem nada a fazer** — o mesmo "interrupt"
que o watcher cobra. Conserto: `_body_text(resp)` decodifica UTF-8 direto de `resp.content`, sem varrer o corpo.
O `chardet` só existe para adivinhar codificação de texto desconhecido; uma playlist HLS e um JSON da
InnerTube são UTF-8 por especificação.

## §217 — a classe do `chardet` (cinco chamadas, não uma) e o frame a 80 ms do teardown

### 1. O `chardet` não era um sítio, era uma classe

O conserto do §216 tocava `youtube_innertube`. Medido hoje no MESMO servidor: o mesmo
`requests.Response.text` estava em mais quatro pontos, e todos no caminho do clique:

| ficheiro | o que lê | quantas vezes por preview |
|---|---|---|
| `services/ytdlp_hls.py:1901` | playlist de mídia (resolve) | 1 |
| `services/ytdlp_hls.py:1969` | playlist de mídia (parse) | 1 |
| `services/live_capture.py:218` | master Usher (Twitch live) | 1 |
| `services/live_capture.py:232` | playlist de anúncio (`stitched`) | 1 |
| `services/size_estimate.py` | master, playlist de mídia, master→melhor | 3 |

Corpo de playlist HLS é UTF-8 **por especificação** (RFC 8216 §3), então adivinhar a
codificação é trabalho puro a menos. Um leitor só agora serve os cinco:
`services/http_body.py::body_text(resp)` decodifica `resp.content` direto. Slice:
`backend/tests -k 'innertube or ytdlp_hls or live_capture or size_estimate or hls'` →
**97 passed, 1 skipped** (commit `1dbb40e6`).

### 2. O frame esperava 80 ms por uma caixa que ele mesmo ia usar

A linha de fase do gate dizia, em linha quente:

    session 191ms@153ms[...session] | master 17ms@375ms | seg0 39ms@399ms ...

Ou seja: **o POST só saía do browser 153 ms depois do clique**, e o servidor registrava
`session_created server_ms=78` para o mesmo pedido. Os 100 ms restantes estavam dentro do
próprio handler: `destroyPreviewPlayer()` roda ANTES de `awaitPlayerBox(...)`, que então
não encontrava `previewContainerRef` (desmontado), caía no `requestAnimationFrame` e pagava
o seu limite inteiro de **80 ms** — para medir a caixa que o player novo ia ocupar, isto é,
a mesma caixa do player antigo. Conserto: a caixa é medida antes do teardown
(`src/App.tsx`, `awaitPlayerBox` movido para cima de `destroyPreviewPlayer`), com o
comentário a dizer por que na ordem anterior isso custava um orçamento inteiro.

### 3. O que continua vermelho, com o número na mão

Medido no build anterior (gate4, 24 braços): melhores braços **frame 678 ms (Twitch #2)** e
**736 ms (Kick #2)**, típico 750-960 ms, pior 4676 ms (um master que voltou 404 três vezes).
Contra o orçamento de 400 ms: **RED 24/24**. A atribuição por braço, que antes não existia,
mostra as quatro parcelas: 100-330 ms de trabalho do CLIENTE antes de o POST sair, 100-440 ms
de POST (com 78-100 ms de resolve do servidor), 10-300 ms de segmentos, e o resto no pipeline
de mídia (`canplay`→`frame` custa 130-300 ms).

## §218 — a caixa medida antes do teardown, e o que o gate passou a poder nomear

### O que mudou desde o §217

| mudança | ficheiro | efeito medido |
|---|---|---|
| a caixa do player é medida **antes** de `destroyPreviewPlayer()` | `src/App.tsx` | o POST pode sair sem esperar o desmontar do container |
| a espera de caixa cai para **1 frame** quando já há uma medida na página | `src/App.tsx` + `measuredPreviewCap()` | cada braço pagava o limite de 80 ms outra vez, porque o gate fecha o popup antes do clique seguinte |
| a linha de cada braço passou a **nomear o URL medido** | `scripts/verify-warm-instant.mjs` | sem isto, um número do recibo não apontava para o recurso que o produziu |

### O gate, agora com URL e sem `chardet` a correr por baixo

`node scripts/verify-warm-instant.mjs --port 7897 --phase` → **RED 24/24** contra o orçamento de 400 ms.
Extremos medidos, todos no mesmo run:

| plataforma | melhor braço | típico | pior braço |
|---|---|---|---|
| Kick | **644 ms** (`72e564c1…`: session 105@136, master 32, seg0 32, seg1 17) | 800-960 ms | 1061 ms |
| Twitch | **673 ms** (`2911458663`: session 213@121, master 11, seg0 24, seg1 60) | 770-1060 ms | 2213 ms |
| YouTube | **660 ms** (`EEfebU4Jwnk`: session 110@92, prog 12@324) | 800-1550 ms | **3846 ms** |

### A classe que atravessa a linha de 3 s, nomeada

Os três piores braços são YouTube e todos mostram o mesmo padrão na linha de fase:

    youtube U_d1pSDFdoY  master 16ms@597 x15(last=1393ms) → seg0 1108ms@1400 → frame 3846ms
    youtube rIqzygjXN9E  master 624ms@579 x2(last=1699ms) → seg0 1015ms@1714 → frame 3227ms

Medido directamente no POST para os dois URLs:

    U_d1pSDFdoY  90ms kind=hls        resolving=True  playback_url=…/master.m3u8  segment_buffer_ready=False
    UfW8P9M9_sM  25ms kind=progressive resolving=False playback_url=…/stream.mp4 segment_buffer_ready=True

Ou seja: quando o mux do YouTube ainda não tem segmentos, o create responde `kind=hls` com um
`master.m3u8` que **não existe** (`404`), e o cliente insiste nele até **15 vezes** antes de cair no
caminho de segmentos. `src/App.tsx` já conhece o sinal — o ramo
`else if (youtubePreview && (res.trim_timeline || !res.segment_buffer_ready))` — mas só escreve
`timing.mark('attach_before_segments')`: **etiqueta o defeito em vez de o tratar**. É o próximo item, e
o conserto é esperar o poll de mux em vez de abrir um master que o backend já disse que não está pronto.

### O objectivo do dono, medido pelo ledger da própria app

`state/preview-timing.jsonl`, eventos `first_playable` desde 22:00 desta noite (38 cliques):

| p50 | p90 | p99 | máx | sob 3000 ms |
|---|---|---|---|---|
| 613 ms | 1 289 ms | 3 390 ms | 3 390 ms | **37 / 38** |

O clique que passou dos 3 s é YouTube (`3390 ms`, sessão `de3ef583`) — a mesma classe acima.

## §219 — a caminhada de perfis por canal (e o que o contador de leituras NÃO prova)

### O que o stack nomeou

`py-spy dump` durante um pico do boot do servidor (45 canais a aquecer):

    Thread 41804 (active) live-transport-warm:
        _walk (<frozen os>:368/419) <- _walk <- _walk <- _walk
        _find_files (yt_dlp\cookies.py:1133) <- _newest (cookies.py:1126)

`yt_dlp.cookies._find_files` faz um `os.walk` **recursivo** da raiz de perfis à procura do ficheiro de
cookies, e `_cookie_browser_candidates` oferece quatro candidatos (firefox, o default detectado, edge,
chrome, brave). Numa onda de 45 canais isso é a árvore de perfis percorrida ~180 vezes. O cache que já
existia (`_BROWSER_FAIL_UNTIL`) só regista **excepções**; "percorreu bem e não tem cookies do YouTube"
não é excepção, portanto era essa a metade que repetia.

Conserto: `_export_browser_once()` — memo por processo (TTL 5 min) **e single-flight** (um lock em volta
da caminhada, para os outros 44 threads esperarem em vez de repetirem). Slice
`backend/tests -k 'youtube_auth or cookie'` → **170 passed, 1 skipped**.

### O que o contador NÃO prova — corrigir uma afirmação minha

Eu tinha escrito ao watcher que os **182 473 / 767 667 read ops/s** eram o `chardet` e depois a caminhada
de perfis. Medido depois do conserto, com o mesmo instrumento: os picos **continuam**
(160 887 · 523 955 · 360 332 ops/s) e, dentro deles, os threads activos são só de rede:

    40584 (active) ytchat-youtube-sVfLiV4YD0 :: ssl_wrap_socket <- _ssl_wrap_socket_and_match_hostname <- connect
    46280 (active) twitch-probe-warm-kingsman265_twitch :: ssl_wrap_socket <- ... <- connect

Ou seja: `psutil.Process.io_counters().read_count` no Windows conta **também** as leituras de socket, e
um punhado de conexões TLS activas produz centenas de milhares de `read` por segundo a poucos bytes cada.
O número **não** é um instrumento de leitura de disco, e citá-lo como se fosse foi um erro meu — o
instrumento certo para o efeito no disco é a latência de disco do `watcher perf`, e para CPU é o py-spy.

O que fica de pé, medido: o boot deste servidor usa **2.36-2.68 núcleos** durante a onda de aquecimento
de 45 canais (confirmação: pico 235.9 % num sample de 3 s após o memo, 267.7 % antes). É o custo da
própria onda (rede + TLS + uma instância de yt-dlp por canal), não um laço infinito.

## 220. MATRIZ 3×4 medida (`verify-live-preview-3s.mjs`), 2026-11-08

Uma execução por célula, `VODRIP_UI=http://localhost:7897/`, `VODRIP_PREVIEW_REPS=1`, cada uma dentro
de `py -3 -m watcher run --cpu 40 --` (Job Object, teto declarado: 40 % de um núcleo, crianças herdam).
O host relata a própria classe da medição; ela vai na tabela porque um número sem a classe é um número
que não pode ir a tribunal.

|plataforma|célula|pin|medido|classe do host|
|---|---|---|---|---|
|YouTube|live|`Mandiocaa` (strip, `live#1`)|**673 / 899 / 1100 / 1399 ms** (4 execuções)|CLASS-INVALID na 1ª, passed-in-stalled-window nas outras 3|
|YouTube|live 20 s (`live#1:hold`)|idem|**frozen 16 s** na 1ª (buffer no bordo, `ns=2`, 12 media reqs), **PLAYED THROUGH** nas 3 seguintes|idem|
|YouTube|vod / video|`watch?v=UfW8P9M9_sM` (`url:card`)|**2466 ms** `single-press`, kind=`hls,progressive`|passed-in-stalled-window (cpu 90 % de 20)|
|Twitch|live|`gaules` (`live#1`)|**1770 ms**, hold **PLAYED THROUGH**|passed-in-stalled-window|
|Twitch|vod|row 6 do strip (`vod`)|**733 / 1107 / 1225 / 1694 ms**|idem|
|Twitch|video|`twitch.tv/videos/2918670556` (`url:card`)|**514 ms** / **339 ms** (2ª medição, lista de pins)|idem|
|Twitch|clip|`clips.twitch.tv/…` e `twitch.tv/gaules/clip/…`|**400 em 31 ms / 2 ms**: `"Twitch clips are not supported for preview"` — recusa explícita, não lacuna|n/a (recusa rápida)|
|Kick|live|—|**não medido**: dos 45 canais guardados, 5 estão em direto (1 YouTube + 4 Twitch) e nenhum em Kick (`GET /api/channels/live-status`, `live now 5`); a API pública do Kick recusa sondagem sem UA (`HTTP 403` em 8 slugs)|—|
|Kick|vod|`kick.com/titiltei/videos/72e564c1…` (`url:card`)|**1648 ms** `single-press`, kind=`hls`|CLASS-INVALID (governor crit window)|
|Kick|video|mesmo URL (o `url:card` é o caminho de vídeo arbitrário)|**1648 ms**|idem|
|Kick|clip|—|**não medido**: nenhum `clip_…` no arquivo local (`archive.db` só tem `session_cookies`) e a listagem pública exige auth|—|

**O que a matriz muda no veredicto.** Nenhuma célula medida passou de 3000 ms; a mais lenta é o YouTube
VOD a **2466 ms**, e a atribuição do próprio braço diz porquê: `other[1822ms POST /api/settings,
1157ms GET /api/channels/live-status]` — a carta compete com escritas de settings e uma varredura de
live-status no mesmo instante. A célula live do YouTube falhou UMA vez em quatro (hold 20 s congelado
com `ns=2` e 12 pedidos de media feitos) e o próprio falsificador a marcou **CLASS-INVALID** (máquina sob
crit window); nas três seguintes, com a mesma máquina mais carregada (cpu 73-90 % de 20), tocou até ao
fim. Sem repetição, atribuição não está feita — fica como aberto, não como consertado.

**Contas honestas das lacunas:** Kick live e Kick clip não foram medidos e o motivo está na tabela
(nenhum canal Kick em direto entre os 45; nenhum clip no arquivo). Twitch clip não é lacuna: é recusa
de produto, em 2-31 ms.

## 221. Stutter (DM `a77dc140` / `e24cd54a`): o que a árvore deste pane devia e o que não devia

Demanda do watcher: nomear `file:line`, cortar na fonte, provar antes/depois. Medições feitas nesta
caixa, 2026-11-08:

1. **`python -m watcher profile 23724`** → herdr.exe **0.4 % da máquina** (0.08 núcleos de 20); o custo
   acusado está nos filhos, como o próprio DM diz.
2. **IO por processo (5 s, psutil)**: os maiores escritores do sistema nesse instante eram
   `msedge.exe(45040/34580)` a **2.01 / 1.58 MB/s** e `node.exe(11036)` a **1.76 MB/s** — cadeia
   `node H:\!gravador\src\supervisor.mjs` ← `pythonw tools/em-job.py` ← `wscript.exe(43212)` ←
   `svchost` ← `wininit`. **Não é esta árvore**: o agendador lançou-a, não o herdr. O servidor deste
   projeto no mesmo intervalo ficou **abaixo de 0.2 MB/s** de escrita.
3. **A/B do fan-out do próprio falsificador** (o que esta lane realmente cria): uma execução do
   `verify-live-preview-3s.mjs` sem flags → **31 pids únicos em 35 s**, pico 15 filhos vivos; com
   `--renderer-process-limit=1` + `--disable-features=RendererCodeIntegrity,MediaRouter,SpareRendererForSitePerProcess`
   → **43 pids únicos em 39 s**, mesmo pico. As flags não reduzem criação de processos: **revertidas**
   com o número escrito no sítio (nada de decoração).
4. **O corte que mediu de verdade — menos LANÇAMENTOS.** O braço `url:card` passou a aceitar lista:
   `VODRIP_URL_PIN=urlA,urlB,…` mede N cartas dentro de UM Chrome (a partir da 2ª, custa uma navegação).
   Prova: execução única com dois pins → `url:card 1435 ms` (Kick VOD) e `url:card:2 339 ms` (Twitch
   VOD), 7 braços no total, **40.2 s de parede** contra os ~80 s de duas invocações separadas.
   `scripts/verify-preview-platform-matrix.mjs` aceita o rótulo `url:card:N`.
5. **Nada aqui roda sem teto**: cada braço foi lançado por `py -3 -m watcher run --cpu 40 --`
   (40 % de um núcleo, herdado). Duas cartas por lançamento é a redução de fan-out que o DM pede,
   medível e permanente.

## 222. Um id morto é um veredicto, não um retry (`ytdlp_hls` soft cache)

**Medido, mesmo id, mesma janela** (`GET /api/info/video?id=watch?v=xcU-KZFptYQ`, servidor vivo):

|chamada|resultado|
|---|---|
|1ª|**25 506 ms** → HTTP 404|
|2ª (imediata)|**1 322 ms** → HTTP 404 (acerto do soft cache de 30 s)|

O mesmo id, mais `XH_jXJ4vVKc` e `-vkmsrFwK4w`, aparece no log como
`extract fail … reason=preview_race_exhausted` seguido de `all_fallbacks_exhausted`, com `wall_ms=24062`
— ou seja, cada passagem do warm refresher re-pagava ~25 s por uma linha que não existe. O TTL de 30 s
só cobre tentativas encostadas; uma passagem de warm é mais espaçada do que isso.

**Mudança** (`backend/services/ytdlp_hls.py`): `_escalate_neg_cache(key, pb_kind)` — strike 1 mantém os
30 s; a partir do strike 2 o TTL sobe para 180 s, dobrando até ao tecto de **900 s**; o mapa de strikes é
limitado (poda acima de 512 entradas). O guarda é o mesmo do cache fatal: `pb_kind == "retry"` **não
escala**, porque esse veredicto É o bot-gate e um gate levanta-se no seu próprio calendário — um id
bloqueado por gate continua a recuperar em 30 s.

**Prova**: `backend/tests/test_neg_cache_strike_escalation.py` — 4 armas, `4 passed in 7.53s` (strike 1
curto · strike 2 escala · tecto · `retry` nunca escala · mapa limitado). O binário do servidor que
respondeu à tabela acima é anterior a esta mudança, portanto a escalada entra no ar no próximo arranque
do servidor; a cache curta está provada ao vivo, a escalada está provada em teste.

## 223. 409 em vez de 404 quando o MP4 morno está pronto — 345-420 ms por braço YouTube

**Antes** (`verify-warm-instant.mjs --phase --per-platform 2`, antes de qualquer mudança): cada linha
YouTube pagava `master 5-6 ms [s=404] ×10-11` entre 527 e 577 ms antes de cair no `stream.mp4`, e o
primeiro frame ficava em **1 250 / 1 331 ms** para um orçamento de 400 ms. O clipe morno estava em disco
o tempo todo (`ready=true seconds=6`): o 404 dizia ao hls.js "tenta outra vez" quando a resposta certa
era "usa o stream.mp4".

**Mudança** (`backend/services/preview/hls.py`, `proxy_master`; excepção `PreviewProgressiveReady` em
`backend/services/preview/proxy.py`, mapeada a **409** em `backend/routers/preview.py`): quando a sessão
tem `cached_progressive_path` e nenhum `custom_master`, o `master.m3u8` responde 409 com o mesmo texto
que o caminho progressivo já usava — e ambos os players já tratam 409 com UM flip (`App.tsx:3003-3027`,
`ChannelExplorePopup.tsx:1677-1700`). Se houver master sintético, o master ganha como antes.

**Depois** (mesmo gate, servidor reiniciado, `--per-platform 3 --phase`):

|braço|antes|depois|master no depois|
|---|---|---|---|
|youtube row 1|1 250 ms|**912 ms**|nenhum pedido|
|youtube row 2|1 331 ms|**778 ms**|nenhum pedido|
|youtube row 3|—|**861 ms**|nenhum pedido|

Os `master-retries(527-577ms)` desapareceram da atribuição. O gate continua **RED** porque o orçamento é
400 ms e o primeiro frame está em 778-1 155 ms; o ATTRIB que resta é `meta` (255-622 ms, o
`loadedmetadata` do MP4 progressivo), que é o próximo degrau — não um efeito desta mudança.

**Prova**: `backend/tests/test_master_progressive_ready.py` — 3 armas (`3 passed`): o MP4 local levanta o
sinal · um master sintético vence (200 com `#EXTM3U`) · sem MP4 local o caminho antigo fica intacto
(`proxy_playlist` chamado com o upstream).

## 224. Rodada de review: 5 achados, 2 blockers — todos fechados na mesma passada

Reviewer independente sobre o conjunto (§220-§223) devolveu `VERDICT: FINDINGS`, 5 itens. Cada um com o
fix e o braço que o prova:

| # | achado | fix | prova |
|---|---|---|---|
| 1 | **blocker** `_escalate_neg_cache` re-adquire `_EXTRACT_CACHE_LOCK` (não-reentrante) DENTRO do `with` do único caller -> o 1.º id YouTube escalado travava a thread do worker segurando o lock global | lock removido do helper; contrato escrito na docstring (`CALLER MUST HOLD`) | `test_escalation_never_reacquires_the_cache_lock` — **RED provado**: com o `with` reinjetado, `assert not t.is_alive()` falha (`1 failed`); revertido, verde |
| 2 | **blocker** o 409 de `PreviewProgressiveReady` foi mapeado em `POST /refresh`, rota que nunca o levanta; o caminho real (`proxy_master`) caía em `except Exception -> 500` | `except PreviewProgressiveReady -> 409` em `_preview_master_response`; mapeamento morto do `/refresh` removido | `test_the_master_route_answers_409_and_not_500` — chama o handler real `preview_hls_master` e exige `409` + `stream.mp4` no detail; antes era `500` por construção |
| 3 | **major** strikes e TTL escalado nunca eram limpos no sucesso -> um vídeo recuperado herdava até 900 s de 404 obsoleto na próxima falha transitória | `_cache_extract_result` faz `pop` dos dois mapas sob o mesmo lock | `test_a_successful_resolve_ends_the_strike_history` |
| 4 | **major** `url:card:2..N` eram parseados mas filtrados fora -> pins 2..N podiam estourar o budget e o gate saía 0 | filtro aceita `url:card` e `url:card:*`; header explica a lista por vírgula numa única launch | leitura do filtro; o braço multi-pin ainda não foi corrido com URLs reais (não medido hoje) |
| 5 | **major** o deadline de `decode_audio` só era checado ENTRE reads; um ffmpeg mudo bloqueava o `read` para sempre | leitura num thread próprio + fila limitada a 4 chunks (1 MiB) com `get(timeout=remaining)`; `queue.Empty` até o prazo -> `TimeoutExpired` -> `kill` | `test_decode_audio_throttle.py` 4 passed (inclui braço do budget DEFAULT, que faltava) |

**Atribuição corrigida (§223).** O reviewer mostrou que a rota já respondia 409 para `kind == "progressive"`
antes da mudança, então o ganho medido de 345-420 ms pode vir do restart que re-resolveu as linhas, não do
sinal novo. O docstring do teste agora diz `MECHANISM UNPROVEN`; o que está pinado é comportamento, não a
causa. Medição vale, atribuição não.

**Servidor reiniciado** para carregar o fix do deadlock: `run.py` (pid 23332) morto, relançado
`CREATE_NO_WINDOW` (pid 34704), `/api/health` `ok:true` após 16 s. Sem isso a instância viva continuaria com
o lock aninhado.

Suites: `test_neg_cache_strike_escalation` + `test_master_progressive_ready` + `test_decode_audio_throttle`
= **14 passed**, todos sob `watcher run --cpu 40`.

## 225. Re-medição no servidor corrigido: 619-1124 ms, e a atribuição honesta do que falta

`watcher run --cpu 40 -- node scripts/verify-warm-instant.mjs --phase --per-platform 2`, servidor
reiniciado com o fix do §224 (uma única launch de Chromium, sem lane a editar `backend/`):

| braço | session | master | prog | 1.º byte de mídia | meta | frame |
|---|---|---|---|---|---|---|
| youtube #1 | 89ms@218 | — | 41ms@320 | 320 | 793 | **1040** |
| youtube #2 | 55ms@179 | — | 16ms@315 | 315 | 601 | **774** |
| kick #1 | 115ms@133 | 13ms@269 | — | seg0 295 | 448 | **619** |
| kick #2 | 113ms@177 | 16ms@306 | — | seg0 325 | 405 | **758** |
| twitch #1 | 176ms@163 | 15ms@356 | — | seg0 376 | 441 | **628** |
| twitch #2 | 187ms@350 | 16ms@559 | — | seg0 601 | 809 | **1124** |

Controlos negativos: 3/3 vermelhos como esperado. Zero stalls em todos os 6 braços. `VERDICT: RED`
(ceiling 400 ms).

**Onde o tempo vai (medido, não inferido):**
1. `session` 55-187 ms — POST + resolve morno;
2. **buraco cliente entre a resposta da sessão e o 1.º pedido de mídia: 60-200 ms** (twitch #2: sessão
   termina em 350, master só arranca em 543) — é React/attach, não rede;
3. mídia: 16-41 ms para o 1.º byte (servidor responde bem, `prog_head`/`vod_head` em disco);
4. **meta-primeiro-byte: 290-475 ms** — demux/decode do MP4/TS no browser até `loadedmetadata`, e o
   `first_frame` ainda paga +130-300 ms até ao `requestVideoFrameCallback`.

**Atribuição do §223 corrigida:** o braço youtube foi para `prog` direto porque o corpo da sessão já
dizia `kind=progressive`; a rota já respondia 409 nesse estado antes da mudança. A melhoria medida é
real, a causa não está provada — está escrito como `MECHANISM UNPROVEN` no docstring do teste.

**Próximos dois alavancas nomeadas** (nenhuma delas é cap de trabalho, as duas são custo de máquina
ou de latência de attach): (a) eliminar o buraco de 60-200 ms arrancando o pedido de mídia a partir do
próprio handler da resposta da sessão, em vez de depois dos updates de estado do React; (b) reduzir o
decode do primeiro frame (keyframes densos no clip morno / GOP curto) — mede-se no mesmo gate.

## 226. Resultado NEGATIVO de um alavanca, e o instrumento que faltava: mediana de N repetições

**Alavanca testada e REVERTIDA: pré-aquecer o socket de mídia antes do commit do React.** A ideia era
fechar o buraco de 60-200 ms entre a resposta da sessão e o 1.º pedido de mídia, chamando o range fetch
que `attachProgressivePreview` já faz, mas a partir do handler da sessão (`warmProgressivePreviewSocket`
em `previewPlayerUtils.ts`, chamado em `App.tsx`/`ChannelExplorePopup.tsx`).

Medido, mesmo build, mesmo servidor, mesmo gate (`--phase --per-platform 2`):

| braço (frame) | sem a alavanca | com (todas as sessões) | com (só bytes locais) |
|---|---|---|---|
| youtube #1 | 1 040 | **2 675** | 1 133 |
| youtube #2 | 774 | **1 133** | 809 |
| kick #1 | 619 | 669 | 1 147 |
| kick #2 | 758 | **432** | 1 067 |
| twitch #1 | 628 | 1 031 | **2 203** |
| twitch #2 | 1 124 | 776 | 720 |

No braço sem restrição o youtube passou de 29 para **70** pedidos: o fetch duplicado compete com o pedido
do próprio elemento quando o MP4 é proxyado do googlevideo. Restringir a `cached_progressive` não salvou
o resultado (720-2 203 contra 619-1 124). **Revertido inteiro** — helper, chamadas e o teste do helper.
O comentário no ponto de attach diz o número para a próxima lane não repetir.

**O achado que fica: o instrumento não conseguia julgar.** O MESMO build mediu 774 e 1 133 ms no MESMO
braço; 619 -> 1 147 ms entre duas corridas. A dispersão é maior do que qualquer alavanca restante, então
uma corrida única nem credita nem recusa uma mudança. `scripts/verify-warm-instant.mjs` ganhou
**`--reps N`**: cada braço é clicado N vezes, cada amostra é impressa (`rep a.b | platform |
first_frame=…`), e o budget é julgado na **MEDIANA** (`median of N reps: 720/933/1133 ms`).
Com `--reps 1` o comportamento é o de antes, exactamente.

Teto continua 400 ms e a mediana ainda está acima: o que falta agora mede-se com `--reps 5` e só uma
alavanca por vez, senão a próxima "melhoria" é ruído com nome bonito.
