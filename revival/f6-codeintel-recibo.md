# Recibo F6 — `codeintel full` sobre o VOD.RIP

Medido em 2026-11-27 pela lane `lane-gravador`, com o instalador
`H:/codeintel-worktrees/triad-milestones-20261105`.

## Comando e resultado

```
cd H:/codeintel-worktrees/triad-milestones-20261105
py -3 -m codeintel full "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP" \
      --scope backend --json > G:/Temp/f6-vodrip.json 2> G:/Temp/f6-vodrip.err
rc=2
```

```
verdict            cannot-measure
findings           426
population_counts  {scope: 426, outside-scope: 0, scratch: 0}
cannot_measure     1
detectors_completed 18        detectors_pending []
```

## Por que o veredicto e' `cannot-measure` com 426 achados

Nao e' falha do repo. E' um detector recusando medir o que nao consegue medir por inteiro:

```json
{"anchor_kind": "detector-module", "detector": "wired_read", "file": "codeintel/wired_read.py",
 "line": 1,
 "reason": "RuntimeError importing codeintel.wired_read: codeintel.wired_read population is
            795 files (cap 8); refuse instead of reporting a prefix scan as complete"}
```

O `wired_read` tem populacao propria limitada a **8 arquivos**; o escopo tem 795. Recusar em vez de
publicar varredura parcial e' a decisao correta. O efeito colateral e' de escala: **um** detector
recusando rebaixa o documento inteiro, entao o veredicto deixa de distinguir "17 detectores acharam
426 coisas" de "nada foi medido". Os 426 achados sao reais e estao no JSON; o que falta e' o
documento publicar a contagem por detector em vez de um veredicto unico.

## Escopo escolhido, e o que foi recusado

`backend` (795 `.py`) e' o diretorio que contem a populacao. `tmp/` foi **evitado de proposito**:
tem 1215 `.py` e faria o scorer recusar com `POPULATION-SCRATCH`.

## O que falta neste repo

`harness/angulos.tsv` nao existe aqui. Sem ele, o gate de revival nao tem a matriz de angulos
falsificadores que os outros projetos do parque ja tem (gravador 122 L, codeintel 26 L,
superharness 11 L, !watcher 45 L).

Placar dos 6 projetos: `H:/!gravador/revival/f6-frota.md`.

## Segunda medição — escopo de código, com o denominador ao lado dos achados

Primeira medição acima (escopo `backend`, 426 achados). Esta roda o mesmo
binário sobre o código-fonte sem os diretórios de dados, e imprime a população
junto — nunca um "limpo" sem denominador:

```
python -m codeintel full . --scope backend/services,backend/routers,backend/tests,backend/models,src,scripts \
       --max-population-files 1500 --json
rc=2
findings            478
population_counts   {scope: 478, outside-scope: 0, scratch: 0}
measured            17 / 18 detectores
detectors_pending   []
cannot_measure      1
```

A recusa nomeada (a mesma das duas medições, com a população que ela leu):

```
wired_read: codeintel.wired_read population is 852 files (cap 8);
            refuse instead of reporting a prefix scan as complete
```

Distribuição dos 478: `ABSOLUTE-DEFAULT-PATH 110`, `SUPPRESS-BROAD-EXCEPT 90`,
`TYPED-FIELD-GUARD 67`, `ENV-VAR-WITHOUT-PRODUCER 62`, `DUPLICATED-CONSTANT 46`,
`SILENT-TRUNCATION 35`, `SUBPROCESS-NO-CONSOLE 22`, resto < 20 cada.

Uma medição anterior no mesmo escopo mais `backend` inteiro leu 519 achados / 17
de 18 — o delta é `backend/static` (bundle) e amigos.

### Adjudicação de amostra (17 achados conferidos um a um)

`HALLUCINATED-IMPORT` = 17 achados, e **17/17 são falsos positivos** com a mesma
causa, nomeada pelos dois motivos do próprio resolvedor:

| arquivo | import | motivo do resolvedor | veredito |
|---|---|---|---|
| `scripts/angles-probe.py:14` (+14 outros) | `hidden_exec` | `file-local module dirs` | módulo existe em `scripts/lib/hidden_exec.py` |
| `scripts/observability/tests/test_laws.py:41-45` | `check_*`, `lawchecks`, `lawrunner` | `file-local module dirs` | irmãos do próprio diretório |
| `scripts/laws/check_probe_concurrent_platforms.py:122` | `probe_core` | `runtime_import_root` | existe em `scripts/observability/probe_core.py` |

Precisão dessa classe nesta árvore: **0/17** — o resolvedor não conhece
`scripts/lib` nem `scripts/observability` como raízes de import (elas entram por
`sys.path` em runtime). Registrado como limitação do instrumento, não como
achado do produto.

### `harness/angulos.tsv`

Existe e está versionado (`4f44b679`): renomeado de `harness/angles.tsv` com os
28 referenciadores migrados no mesmo commit. `python scripts/angles_gate.py` →
`PASS rows=336 pass=336 hole=0 malformed=0`. A falta que a preflight leu era o
nome antigo, não a ausência do arquivo.
