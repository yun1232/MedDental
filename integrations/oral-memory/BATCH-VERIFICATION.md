# Offline Python verification — 2026-11-29

Pipeline configuration version 5 is `four-agent-rerank-feedback`. Use a fresh output directory after upgrading; old inference receipts/configurations are intentionally not mixed with the new contracts.

## Verified behavior

The Python business suite passes **50 tests**: 16 retained native storage tests and 34 offline application tests. The suite includes the real root train/test CLI against a local synthetic OpenAI-compatible multimodal endpoint, for both history and clinical modes, plus completed-case resume and failure rollback.

New/updated regressions verify:

- A library of 12 cases is initially shortened to 10, model-reranked to the correct 3, and zero-score candidates are excluded. Initial-only memories receive no penalty for not being selected.
- Reasoning-only helpful references receive a real native score increase from 1.0 to 1.1 without any crop. Three repeated judgments in one episode create only one persistent positive event.
- Negative feedback immediately changes the next full-library selection, including candidates outside the original ten. Native scores stay unchanged until inference ends.
- A later clear positive judgment can replace a prior tentative penalty; uncertain-only judgments do not create a feedback event. The final clear verdict is persisted once per memory/version/episode.
- Read-only test memory can adapt its per-case selection through a transient score overlay. The next test case resets that overlay, and the frozen SQLite bytes remain unchanged.
- Region planning receives only the reranked selected cases and their available historical originals. The actual crop uses the current patient's selected original, never a historical image or a previous crop. Actual regional sponsors remain reviewable even after visual reranking replaces them.
- Earlier crop evidence remains in the cumulative ledger and can be cited after a later auxiliary view. Explicit retractions remove only named evidence while keeping other valid observations and revision history.
- Low-confidence approval triggers an explained reasoning retry instead of an unexplained early stop. Missing clinical facts remain unresolved. Visual uncertainty still overrides accidental reviewer approval.
- Every review assesses exactly the cases actually used for reasoning or executed region guidance; unselected and duplicated feedback is rejected. Current hidden labels do not enter inference or contribution evaluation. No fifth `memory_review` role is called.

Retained tests also cover strict input allowlists, hidden-label separation, deterministic image-group splits, actual crop/mask pixels, global originals retained, duplicate/self exclusion, bounded rounds, repeated-view/no-new-evidence stops, source-grounded derivations and cross-role contract validation.

Both real-data dry runs pass: **53 valid cases, 42 train / 11 test** at seed 42, for both input modes. These checks validate input/image binding and deterministic splits without a model call.

The source-integrity check verifies retained source hashes, dependency patches and entry references. Intentional business-code/document changes and the new data-flow documentation/image sources are included in the updated manifest. No retained upstream Harness/vendor/native runtime was modified.

`git diff --check` passes. No real or paid model experiment was run; no accuracy improvement, calibration improvement, clinical correctness or treatment success is claimed. Existing lexical label-agreement metrics remain unchanged by this workflow update.

## Entry points and diagrams

- `python train.py --input-mode history --output runs/vision-v5`
- `python test.py --input-mode history --output runs/vision-v5`
- `python -m unittest discover -s integrations/oral-memory/tests -v`
- `python integrations/oral-memory/check_core.py`
- [Data flow and feedback](DATAFLOW.zh.md), including Mermaid diagrams, PNG, SVG and editable Graphviz source.
