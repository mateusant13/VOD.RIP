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
