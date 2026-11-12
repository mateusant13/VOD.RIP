# alanzoka — last 5 lives, vibecoding / IA / mod / translation evidence

Measured 2026-11-12 22:2x–22:5x UTC against the live archive
(`H:\VOD.RIP-data\archive.db`, opened `mode=ro`), plus `GET http://127.0.0.1:7897/api/channel/videos`.
Every quote below is a verbatim row with its `messages.id` and offset, or a `transcripts.id`
with its segment index — nothing is paraphrased.

## The 5 most recent lives

| # | video_id | started_at (UTC) | duration | title | transcript state |
|---|----------|------------------|----------|-------|------------------|
| 1 | `2926018706` | 2026-11-11T18:33:04Z | 22 842 s (6.34 h) | O FINAL DE PHANTOM BLADE FINALMENTE | **NO TRANSCRIPT (0 segments)**, `running` 0.278 on the fetch leg at 22:51:41Z, prio 500 |
| 2 | `2925099337` | 2026-11-10T18:36:48Z | 23 206 s (6.45 h) | tentando terminar phantom blade esse jogo não acaba nunca não aguento amis | **NO TRANSCRIPT (0 segments)**, `queued` 0.210 (look-ahead lane), prio 500 |
| 3 | `2924214983` | 2026-11-09T18:28:33Z | 25 484 s (7.08 h) | terminando zelda ocarina of time | **NO TRANSCRIPT (0 segments)**, job `queued` prio 500 |
| 4 | `2921311569` | 2026-11-06T18:10:00Z | 27 116 s (7.53 h) | ZELDA OCARINA OF TIME REMAKE VOLTANDO NO TEMPO… | **NO TRANSCRIPT (0 segments)**, job `queued` prio 500 |
| 5 | `2920324534` | 2026-11-05T16:36:41Z | 32 564 s (9.05 h) | ZELDA OCARINA OF TIME REMAKE VOLTANDO NO TEMPO… | **NO TRANSCRIPT (0 segments)**, job `queued` prio 500 |
| — | `twitch-live-alanzoka-1794508132000` | 2026-11-12T18:28:52Z | live, still open | PARASITE EVE NO PS1? - CAMERA NOVA: YOLOCAM S… | live placeholder, 12 906 chat rows |

The archive holds 195 alanzoka Twitch rows / 1 117 h. **Only three of them have any transcript at
all**, and none of the three is in the last five lives:

| video_id | started_at | duration | segments | covered |
|---|---|---|---|---|
| `2895502791` | 2026-10-08T22:00:44Z | 9 063 s | 1 233 | 9 002 / 9 063 s |
| `2889172394` | 2026-10-01T19:39:59Z | 1 477 s | 166 | 1 477 / 1 477 s |
| `2889119066` | 2026-10-01T18:35:31Z | 3 634 s | 421 | 3 631 / 3 634 s |

So: **the spoken-word evidence for the five requested lives does not exist yet.** Nothing was
invented to fill it. What follows is (a) the chat evidence that DOES exist for those lives, and
(b) the only transcript-row evidence that exists anywhere on this channel.

### Where the chat lives (a real identifier split, not a typo)

Each live produces two rows for one stream: the numeric VOD (`kind='vod'`) and a live placeholder
(`twitch-live-alanzoka-<ts>`, `kind='live'`). The ingest attaches the chat replay to whichever row
it saw first, so a life's text is split across two ids with **no column joining them**
(`videos` has no `original_video_id`/parent key; `canonical_key` does not bridge the pair —
checked with `PRAGMA table_info(videos)`). Measured row counts:

| life | numeric VOD id | msgs | live twin id | msgs |
|---|---|---|---|---|
| 11-11 | `2926018706` | **0** | `…-1794421976000` | 14 468 |
| 11-10 | `2925099337` | 11 736 | `…-1794335802000` | 3 253 |
| 11-09 | `2924214983` | 940 | `…-1794248905000` | 9 072 |
| 11-06 | `2921311569` | 15 886 | (none) | — |
| 11-05 | `2920324534` | 555 | (none) | — |

A keyword search run on the numeric id alone returns **zero hits for 11-11** — all of that night's
signal sits under the placeholder id. This is why the census below searches the union per life.

---

## Hits, grouped by life

### 2026-11-11 — `2926018706` (O FINAL DE PHANTOM BLADE) — 14 468 chat rows
Verdict: **weak**. No vibecoding thread; the stream is a game finale. One AI aside, one
translation request.

- `msg#26530997` @ 13 939.81 s · crimsonxwsp: `deve ser a IA do Alan`
- `msg#26588327` @ 17 388.57 s · tamandua_acreano: `traduz ai sem ler a legenda alan, só pra caso pare de aparecer`
- `msg#26665393` @ 20 700.99 s · lariyochi: `bugou a IA do jogo kkkkkkkkk`
- `msg#26429215` @ 1 885.50 s · narigudinha: `Ele precisa comprar um microfone com 50% de desconto no 11.11 da Kabum com o seu código` — `código` here is a discount coupon, **not** code.

### 2026-11-10 — `2925099337` (tentando terminar phantom blade) — 14 989 chat rows
Verdict: **strong** on the recurring theme, **jest** on the specific claim.

- `msg#26268144` @ 22 483.00 s · zed_melo: `Como assim o Alan ta traduzindo o jogo? Ele pede pro Claudio fazer um mod pra traduzir?` — the phrase that frames the whole thread: *"Claudio" = Claude*.
- `msg#26257787` @ 1 123.00 s · leo_champss: `alan oq vc acha de vibecodar no claude` — the only literal "vibecodar" on this life.
- `msg#26264153` @ 14 364.00 s · petrobrasoficial: `Chatgpt tá washed, o negocio hoje é Claude Code com plugin anti-woke aprovado por Elon Musk e seus comparsas` — jest (chat bait), but it names **Claude Code** as the tool of the moment.
- `msg#26257593` @ 891.00 s · ChayBressler: `vc vai botar na IA pra traduzir`
- `msg#26258724` @ 2 393.00 s · anattaarr: `O bug ta entre a cadeira e o teclado` — jest.
- `msg#26262911` @ 11 820.00 s · oceansgame: `…voce terminou o jogo com quais armas, pode falar em codigo se precisar?` — `código` = in-game, **not** programming.

### 2026-11-09 — `2924214983` (terminando zelda ocarina of time) — 10 012 chat rows
Verdict: **strong** — this is the night a `patch` (a Brazilian-Portuguese fan translation of
Ocarina of Time) is on screen and the chat attributes it to Claude.

- `msg#25624326` @ 18 169.09 s · SeyeK: `Nao ironicamente o nick desse cara que soltou o patch é nextage`
- `msg#25624361` @ 18 181.77 s · WesNeves: `fez com ia do claude`
- `msg#25624383` @ 18 191.51 s · lluaann918: `O claude trabalhou em seu apice`
- `msg#25624478` @ 18 230.72 s · lipita11: `@alanzoka qual o nome do patch?`
- `msg#25624513` @ 18 234.26 s · NotABell7: `vc foi pro futuro e soltou o patch` — jest (the patch is credited to "nextage", not to him).
- `msg#25624697` @ 18 273.67 s · henricarecao: `Claude tá errando`
- `msg#25624735` @ 18 285.18 s · lunaatico: `poe no CLAUDE`
- `msg#25624738` @ 18 287.60 s · w2efczk: `o outro ele (alan) corrigiu com chat gpt` — **the load-bearing line**: chat states Alan fixed the previous translation with ChatGPT.
- `msg#25624752` @ 18 288.43 s · anattaarr: `Vai ter que refazer o patch nextage`
- `msg#25624803` @ 18 304.02 s · feedforte: `Resolve com claude`
- `msg#25624809` @ 18 308.03 s · lluaann918: `Puxa o histórico dessa ia ai so pra confirmar q n foi nextage`
- `msg#25624837` @ 18 315.77 s · dgbragas: `chat gpt agora o problema é outro, vamos…`
- `msg#25624868` @ 18 323.43 s · biallgt: `chat gpt corrija`
- `msg#25624870` @ 18 326.58 s · b_mattrix: `ele mais tarde: gpt porra corrige ai` — jest.
- `msg#25624892` @ 18 336.15 s · storm7z_: `joga no claude fds`
- earlier: `msg#25587206` @ 696 s · TomateKru: `Alan, você viu que criaram um mod multiplayer para Ocarina of Time?` · `msg#25587272` @ 761 s · XavierLeozinn: `usa aquele negocio de IA pra misturar 2 jogos e mistura o oracina of tiem com o phantom blade` · `msg#25589686` @ 3 263 s · kauan_andrad3: `Ele falou q ia ser mais fácil ainda jkkkkkk`.
- `msg#25619654` @ 17 293.41 s · DevNewba: `parecia Unreal mesmo no trailer` and `msg#25619726` @ 17 310.67 s · cafenoCoador: `…e so tacarem umas textura meio unreal` — `unreal` as an adjective, **not** the engine being used.

### 2026-11-06 — `2921311569` (ZELDA OCARINA OF TIME REMAKE) — 15 886 chat rows
Verdict: **strongest single life**. Between ~350 s and ~1 300 s the chat is entirely about Alan
having made a mod/tool with an LLM — the vibecoding night.

- `msg#24861752` @ 357.00 s · xCarlosEduardo: `tudo feito por IA`
- `msg#24861800` @ 391.00 s · hug_new: `o cara virou o maior vibe coder da história`
- `msg#24861870` @ 431.00 s · lluaann918: `agr q ele descobriu a ia ele ta imparável`
- `msg#24861903` @ 448.00 s · henricarecao: `Yuri foi substituído por IA` — jest about his editor.
- `msg#24861909` @ 455.00 s · americorick: `escreveu o prompt`
- `msg#24861910` @ 456.00 s · thiago_bussola: `Posso ajudar com algumas skills pro claude`
- `msg#24861933` @ 463.00 s · AndreFpz: `como que traduz os jogos com ia alguem sabe ?` — **the task, stated by the chat**.
- `msg#24861970` @ 490.00 s · XavierLeozinn: `claude`
- `msg#24862050` @ 551.00 s · jocksvichetk: `fez no chatgpt ou no claudio?`
- `msg#24862061` @ 564.00 s · pdrvictorr: `usou qual IA`
- `msg#24862065` @ 569.00 s · Qbosta_: `sobe um commit no github pra nois`
- `msg#24862079` @ 570.00 s · LPlay3080: `Faz um mod desse pra HalfLife, não tinha legenda também` — confirms **the mod is a subtitle/translation mod**.
- `msg#24862092` @ 584.00 s · lipemf: `Claude que fez?`
- `msg#24862105` @ 600.00 s · werneckfs: `Alan e Claude dupla sertaneja?` — jest.
- `msg#24862111` @ 608.00 s · LipeSiix: `tio claude`
- `msg#24862160` @ 625.00 s · nicziinha: `ELE CRIOU`
- `msg#24862169` @ 631.00 s · mordecai_wp: `CRIOU COM IA KKKKkkk`
- `msg#24862173` @ 635.00 s · henricarecao: `Ele tá muito programador`
- `msg#24862180` @ 639.00 s · Moraes_CRF: `socializa o mod alan`
- `msg#24862199` @ 657.00 s · thiagomadurere: `claude penou com alanzoka`
- `msg#24862262` @ 713.00 s · lucas_bms: `Vibecoder`
- `msg#24862263` @ 714.00 s · iguknx: `e quando é que isso vai pro github?`
- `msg#24862270` @ 723.00 s · batata23765: `Alan vibe coder`
- `msg#24862271` @ 725.00 s · RagonZath: `vc que fez?? @alanzoka`
- `msg#24862280` @ 730.00 s · lluaann918: `quem diria q o alan iria fazer vibecode LUL`
- `msg#24862319` @ 772.00 s · ybosco: `usou qual ia p fazer esse mod`
- `msg#24862419` @ 799.00 s · JapazeeraTV: `Vibe coder o cara`
- `msg#24862424` @ 804.00 s · guzindapaz: `fez com o claude ne?`
- `msg#24862439` @ 817.00 s · B_RSK7: `Alan Vibe Coder`
- `msg#24862453` @ 833.00 s · LukevBR: `Agora conta ai... qual o nome da IA?`
- `msg#24862486` @ 862.00 s · 6eToxic: `Alan Claudeo GPT da Silva` — jest.
- `msg#24862489` @ 865.00 s · vinisb99: `Usou o GPT ou Claude?`
- `msg#24862509` @ 886.00 s · PAULO_BENEVIDES: `qual IA vc usa e qual versao vc paga ? se puder falar claro kkkkk`
- `msg#24862524` @ 896.00 s · overlok33: `@alanzoka isso é um mod que vc usou a ia para fazer ???`
- `msg#24862542` @ 914.00 s · vinisb99: `Assinou o Claude então ?`
- `msg#24862573` @ 946.00 s · lluaann918: `O funky ta locasso Pagou o mais caro do claude kkkkk`
- `msg#24862579` @ 952.00 s · sid96x: `claude code e melhor`
- `msg#24862599` @ 969.00 s · Linuxbrs: `Traduz os jogos da Nintendo`
- `msg#24862608` @ 978.00 s · marquinhodorna: `NEM TODO HEROI USA CAPA, USA O CLAUDE`
- `msg#24862609` @ 979.00 s · joao_cabeca_de_navio: `faz mod pra legendar suas lives tbm`
- `msg#24862683` @ 1 060.00 s · emilson_junior: `Dependendo da complexidade dos prompt, os tokens dura bastante`
- `msg#24862700` @ 1 078.00 s · pamellaindia: `tem que saber usar ia po`
- `msg#24862734` @ 1 120.00 s · Ner0_sr: `C fez um mod de que?`
- `msg#24862775` @ 1 165.00 s · itsLuizera: `Usar IA pra traduzir um jogo pra disponibilizar de graça é deferente de traduzir com IA e vender chat`
- `msg#24862798` @ 1 188.00 s · brocolismecanicorecursivo: `Que claude é esse, parabéns`
- `msg#24862865` @ 1 262.00 s · mat231130: `Funky fez varios mods de the witcher 3 com o claudio`
- `msg#24862873` @ 1 271.00 s · TwokiNorris: `foi vc SIM! Vc usou a IA como ferramenta!`
- `msg#24862874` @ 1 273.00 s · ermerson1998: `então vc só coloca a ia e ela faz só ?`
- `msg#24862876` @ 1 277.00 s · William_r_G: `A Unreal abandonando C++ LUL o futuro dos videogames vai ser essa "maravilha" ai` — names Unreal/C++ in argument, **not** as the tool in use.
- `msg#24862881` @ 1 285.00 s · amogoticasbundudas: `ele fez um mod la do mapa ir desbloqueando conforme a progressao`
- `msg#24862886` @ 1 292.00 s · ShockwaveLPS: `eu tava com um bug num mod do zomboid, ele encontrou o erro e criou um do zero e arrumado, bizarro`
- `msg#24862900` @ 1 307.00 s · LuizaRosaMag: `eu me perdi e não vi qual foi a IA que ele está usando. Eu trabalho com isso e queria só entender` — a viewer asking the question the report exists to answer; chat never gives a settled answer.
- `msg#24862998` @ 1 430.00 s · bielzinhodal (sub): `salve, ta sabendo que zelda foi todo feito com IA ne`
- `msg#24862847` @ 1 243.00 s · ERO0N: `funky fez uns 10 mods pro witcher KKKKKKKKKKKKKKKKK` — "funky" is another streamer, jest.

### 2026-11-05 — `2920324534` (ZELDA OCARINA REMAKE) — 555 chat rows
Verdict: **nothing**. 555 rows is ~1.7 min of chat for a 9 h stream — the replay is truncated
(`max(offset_sec)` = 596 s against a 32 564 s video). Keyword census over `messages_fts` for all
41 terms returns **0 hits**. No evidence available, and none invented.

### 2026-11-12 (tonight, still live) — `twitch-live-alanzoka-1794508132000` — 12 906 chat rows
Verdict: **strong and the most recent** — the translation work is happening again right now.

- `msg#27072879` @ 10 440.50 s · Biguael1: `como fez pra traduzir o jogo?`
- `msg#27074126` @ 12 036.50 s · Hyunya: `Se precisar de alguém pra fazer a tradução, eu posso ajudar, sou tradutora profissional @alanzoka`
- `msg#27074127` @ 12 038.60 s · nebobosky: `o cara viciou em traduzir pelo GPT`
- `msg#27074171` @ 12 061.10 s · Cielofd: `Tá traduzindo com o mega brain?`
- `msg#27074191` @ 12 070.90 s · Pexeroso: `É muito role pra traduzir jogo Alan? tava afim de traduzir siren, mas esse jogo é MUITO confuso`
- `msg#27074196` @ 12 075.40 s · SgtTito: `o claudio tá traduzindo`
- `msg#27074545` @ 12 130.60 s · biaoliveiraxo: `alan usando chatgpt plus`
- `msg#27000444` @ 3 110.00 s · SirRomanus: `Eu me achava o gênio abrindo esses armários usando dicionário para traduzir os textos na época LMAO`
- `msg#26992029` @ 2 049.10 s · RauanPlayer: `Não tem tradução pra português?`
- `msg#26992144` @ 2 061.40 s · vinimarqz: `Eu tive que pesquisar a expressão LARP no Claude, sou velho 34 anos já`
- `msg#26994850` @ 2 346.80 s · MadMartim: `o claude faz a mesma coisa kkk`
- `msg#26997522` @ 2 692.80 s · leo_champss: `q chat cara pede pro claude`
- `msg#26997593` @ 2 699.30 s · banhonaoecomigo: `o claudinho resolve isso melhor q o chatgpt`
- `msg#26997645` @ 2 706.90 s · DeyvisonMoraes: `qual plano você pegou no GPT?`
- `msg#27026151` @ 5 108.60 s · Tawqs: `É O CLAUDE`
- `msg#26997318` @ 2 664.60 s · Dukalavrese: `É só fazer um mod de legenda pra ele`
- `msg#26997321` @ 2 665.40 s · lluaann918: `A ia resolve esse problema em 10 seg`
- `msg#26994714` @ 2 335.80 s · gabimendesh: `UNITY` — single bare word, context unreadable from chat; **flagged as ambiguous, not counted as an engine claim**.
- `msg#26988482` @ 1 626.60 s · theusnz_: `aproveita e fala pra arrumar o servidor do ow :)` — `servidor` = game server, **not** a dev server.
- `msg#26995837` @ 2 456.30 s · MiroAyala / `msg#26995903` @ 2 462.80 s · diguu_0: `servidor caiu?` / `mds, o servidor caiu` — game server.
- `msg#26992217` @ 2 069.40 s · 4shenkk: `larper é um patch novo guys @alanzoka` — `patch` = game patch here, not the translation patch.

---

## Transcript-row hits that DO exist (Oct 2026 lives, for reference)

These are the only `transcripts` rows on the channel. They contain **no** vibecoding signal —
the words matched are game text and in-game codes. Reported so the absence is provable, not
assumed.

- `transcripts.id 4673019` · `2895502791` seg #287 @ 2 173.2 s: `O código frigorífico foi atualizado, eu continuei atualizando todo o dia até acharmos o ladrão. Agora temos um sistema para que seja mais fácil de gerenciar, não fale isso para ninguém, além do assogueiro. O código é 23 mais o dia do Mel.` — in-game dialogue; `código` = a safe combination.
- `4673021` · `2895502791` #289 @ 2 194.3 s: `Como que eu faça o código 34.` — in-game.
- `4673108` · `2895502791` #376 @ 2 635.8 s: `Um escopeto e um pacote de tumbo grosso dentro do armário só abre com código.` — in-game.
- `4673212` · `2895502791` #480 @ 3 384.9 s: `…A mulher do quarto 3 sabe o código do armário de armas da loja…` — in-game.
- `4673651` · `2895502791` #919 @ 6 942.2 s: `…Ela me deu o código da baga de Karma…` — in-game.
- `4673313` · `2895502791` #581 @ 4 030.2 s: `The code is Mia` — in-game.
- `3776215` · `2889119066` #235 @ 2 043.5 s: `Como é desse mod é uma plaquinha volta, pô. Isso daqui, ó. Textation. Tem vários, eu acho. Não sei se tem vários.` — a game mod, not his own.
- `3776248` · `2889119066` #268 @ 2 212.7 s: `…É tipo você entra, Vi ter um campo de treinamento tipo Code, tá ligado?…` — "Code" here is a game mode; the ASR also mangles "vá" into "Vi" repeatedly on this life.
- `3776324` · `2889119066` #303 @ 2 512.6 s: `…não sabem otimizar, né? Mas não precisa otimizar, que é tudo iá hoje em dia.` — the token `iá` is the ASR's rendering of **"IA"** in "tudo IA hoje em dia". **Flagged as mis-ASR**, weak.
- `3776052` · `2889119066` #72 @ 729.6 s: `…achei vários bugs, mano. Eu não vou jogar não.` — bugs found in a game, not his code.

A broad `LIKE '%cod%'` over these three videos returns exactly **two** rows beyond the five above
(`#268` and `#581`), so the transcript corpus carries no other `cod-` token to mis-read.

---

## Verdict

1. **The five requested lives have no transcripts. Coverage is 0 segments / 0 s on all five.**
   All five `transcribe` rows sit at priority 500; the channel's 28 `transcribe` rows sum to
   `sum(segs) = 0`. Measured twice, 15 min apart: at 22:36:32Z `2926018706` was claimed and at
   22:43:06Z sat at `progress 0.139`; at 22:51:41Z it is `running` at `progress 0.278` with a
   look-ahead lane on `2925099337` at `0.210` — both still on the **fetch** leg, **0 segments**.
   The lane is moving; a 6.3–9.1 h row against a single-lane cap cannot yield text on the scale of
   one session, so no spoken-word evidence exists yet.
2. **The signal is in the chat, and it is unambiguous for two lives.** 2026-11-06
   (`2921311569`, ~350–1 430 s) is a full-on vibecoding night around a **subtitle/translation mod
   built with Claude**; 2026-11-09 (`2924214983`, ~18 170–18 340 s) is the night a `nextage`
   translation `patch` was discussed with chat explicitly claiming *"o outro ele (alan) corrigiu com
   chat gpt"*. 2026-11-10 and tonight's live repeat the same theme (translation by Claude/GPT).
3. **Which model is never settled by the record.** Chat alternates Claude / "claudio" / GPT /
   ChatGPT / "mega brain" across all five lives; nobody in the record states a definitive answer,
   and the transcripts that would carry Alan's own words do not exist. Any claim of a specific model
   is `[INFERENCE]`.
4. **No `unreal`/`unity`/`godot`/`python`/`deploy`/`localhost` evidence exists.** `unreal` appears
   only as a visual adjective (11-09, 11-06), `UNITY` as one bare word (11-12), `github` only as a
   joke request, `servidor` only ever means a game server. The work being referenced is
   **translation/subtitle modding via a hosted LLM**, not engine work.

---

## Defects found

### D1 — the CLAIM path still bypasses the long-row ceiling (OPEN, not mine to land)

`backend/services/archive_transcribe.py:8782` submits the claimed row's own fetch **directly** to the
download pool:

```python
_prefetch_future = _get_download_pool().submit(
    _prefetch_twitch_kick_audio, platform, video_id, audio_stash,
    job_id,
)
```

It never goes through `_prefetch_start` (`:1720`), which is the only place that adds to
`_long_lane_keys` (`:1778`) — the set `_long_row_holder()` (`:1539`) reads at `:1915`. So a claimed
long row is invisible to the ceiling, and the drain is free to admit a second long row beside it.

Measured live, in `backend/logs/worker.log`, after commit `97362bd4` ("claim the long-row ceiling at
submit") was already in the tree:

```
[2026-11-12 19:36:32] pull drain: started 1 lane(s) — 1/2 declared lanes in flight
[2026-11-12 19:36:33] twitch 2925099337 audio fetch attempt: … of 23206s   <- 6.45 h, DRAIN lane
[2026-11-12 19:36:33] twitch 2926018706 audio fetch attempt: … of 22842s   <- 6.34 h, CLAIMED row
```

Two long pulls, one of them the claim's. Same pattern at 18:46:09 (`2914873637` 18 343 s claimed +
`2911458663` 23 492 s drained, both `audio fetch attempt` in the same 1 ms). The `_long_lane_keys`
registration added in §100.16 covers only drain lanes.

Minimal fix (not applied — the parent lane explicitly took ownership of the pipeline this turn and
told me not to touch `archive_jobs` or re-drive transcription): register the claimed row's key in
`_long_lane_keys` under `_prefetch_lock` immediately before the `submit()` at `:8782` when
`videos.duration_sec > _LONG_ROW_SEC`, and discard it in `_resolve_prefetch`'s `finally`
(`:8971-8975`) — the claim path has no `_settle` callback, so nothing else releases it.
A red-first test belongs beside `tests/test_transcribe_pull_drain.py` §3.

### D2 — the chat is split across two ids per stream, with no join column (workaround used, defect unfixed)

Numbers in the table above: 11-11 chat lives **entirely** under the placeholder (14 468 vs 0), 11-09
mostly under it (9 072 vs 940), 11-10 mostly under the numeric id (11 736 vs 3 253). A search
issued against the numeric id alone answers "no signal" for the newest life. `videos` carries no
parent/original-id column bridging the pair (`PRAGMA table_info(videos)`, 28 columns, checked), so
every consumer has to guess by `channel` + `started_at` within a few seconds. This report uses the
union of both ids per life. Fixing it means recording the link at ingest time; I did not invent one.

### D3 — `/api/channel/videos` rows do not carry `video_id` (cosmetic, noted not fixed)

`GET /api/channel/videos?url=alanzoka&platforms=Twitch&content=vods&limit=8&days=15` answers
`HTTP 200` in 31 ms with the eight expected titles, but each row exposes the id as `id`
(`'2926903009'`), so `row["video_id"]` is `None` — a caller keying on `video_id` silently gets
nothing. A request that names the channel the other way
(`?platform=twitch&channel=alanzoka&limit=8`) answers `HTTP 422`: `url` is a required query param
and the slug is not accepted under its own name. Neither blocked this hunt — the archive DB is
authoritative for ids.

## Commands run (all read-only against the live DB)

- `sqlite3 file:H:\VOD.RIP-data\archive.db?mode=ro` via
  `python scripts/hidden-py.py --cpu 4 <probe>.py` — video/segment/job censuses.
- `messages_fts` / `transcripts_fts` MATCH per life (41 terms) — the counts quoted above.
- `GET http://127.0.0.1:7897/api/channel/videos?url=alanzoka&platforms=Twitch&content=vods&limit=8&days=15` → 200.
- `grep` over `backend/logs/worker.log` for lane starts, fetch attempts, the stall kill at 19:36:22.

No console window was shown (every python child went through `scripts/hidden-py.py`), no browser tab
was opened, the dev stack was not restarted, and no `archive_jobs` row was written.
