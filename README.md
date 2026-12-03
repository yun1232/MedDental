# MedDental

Offline multimodal inference for dental enamel white spots. Run `python train.py` to learn versioned case memory and validated success/correction experiences and `python test.py` to evaluate against an immutable memory snapshot. Both call a model API directly; no frontend, application backend, patient simulator or Node/SDK subprocess is started.

| Input mode | Visible patient text | Hidden targets |
| --- | --- | --- |
| `history` | 既往史 | 病因、治疗方案 |
| `clinical` | 既往史、分布、质地、色调、均一性 | 病因、治疗方案 |

Four roles handle vision, retrieval/region planning, reasoning, and review. Configuration v9 uses the first image in filename order as the only current original; sibling images remain grouped for splitting and self-retrieval exclusion. Vision returns only observations (finding/image/box), visual evidence, and uncertainties. Unified recall selects up to three cases from ten candidates by relevance times the native memory score. Each selected case independently guides one current-image region. Three separate original-plus-one-region visual calls share the previous compact summary. Review scores each case's actual new information (+0.1 / -0.1 / neutral), then vision produces a bounded replacement summary for reasoning. Later visual rounds receive only that summary and the newest region. Visual memory stores findings and original-image regions only; diagnostic reviews do not overwrite visual novelty scores. Online reasoning receives only the original image, patient text, compact visual summary, retrieval-model summaries of selected cases' success/correction reasoning experiences, and the latest structured reasoning result plus concise review corrections. It receives no raw historical visual records, auxiliary crops, full past dialogues, or round counters. Empty experience categories remain empty. Training retains verified experience harvesting, independent admission checks, and bounded failure revisits; testing uses immutable snapshots.

```sh
python -m pip install -r integrations/oral-memory/requirements.txt
# Copy .env.oral.example to .env.oral and configure a vision-model API.
python train.py --input-mode history --output runs/compact-v9
python test.py --input-mode history --output runs/compact-v9
python train.py --input-mode clinical --output runs/compact-v9
python test.py --input-mode clinical --output runs/compact-v9
```

[Experience evolution](integrations/oral-memory/EXPERIENCE.zh.md) · [Four-agent data flow](integrations/oral-memory/DATAFLOW.zh.md) · [中文说明](README.zh.md) · [完整流程与参数](integrations/oral-memory/BATCH.zh.md) · [验证记录](integrations/oral-memory/BATCH-VERIFICATION.md)

The original case-library, descriptor/history retrieval and versioned decay mechanisms remain in `integrations/oral-memory/`. Existing upstream Harness/vendor source is retained independently, with its licenses and dependency closure; it is not a dependency of these Python entry points. Retired patient/doctor UI and inquiry workflows are no longer application entry points.

Memory v9 preserves all visible patient facts with provenance, recalls activated experience problems in the same case pool, and grounds experience summaries in current evidence. Offline scores are bounded to [0.2, 2.0], with one relevant lower-exposure recall slot. Activation now requires batch improvement, individual leave-one-out contribution and final-subset revalidation. See [memory v9](integrations/oral-memory/MEMORY-v9.zh.md); online role order and reasoning inputs are unchanged.
