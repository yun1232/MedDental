# Offline Python verification — experience pipeline v6, 2026-11-29

The root Python entry points use four roles with configuration `four-agent-verified-experience` (v6). The implementation independently adapts MAGE's success/failure harvesting, revision history and validate-before-use ideas; the source reference and project-specific differences are in [EXPERIENCE.zh.md](EXPERIENCE.zh.md). No MAGE source is copied and no fifth online role, graph service or parameter training is introduced.

## Automated checks

**68 Python tests pass**: 16 native storage tests, 34 retained offline workflow tests and 18 new experience lifecycle tests. The real root train/test CLI is exercised against a synthetic local multimodal API in both history and clinical modes. No paid or real model is called.

New tests cover:

- Correct, grounded completed-source cases produce success candidates; wrong/unresolved cases produce correction candidates. Current reference labels first enter the offline reasoning/review modes after source inference ends.
- Unsupported/retracted evidence is refused. Source audit can reject or request one rewrite, retaining all rejected and approved revisions.
- Initial-only candidates are not penalized. Grounded offline review can cancel a tentative online penalty; persistent feedback is deferred until that review finishes.
- Pending/rejected experiences are absent from normal retrieval. Only explicitly requested audited candidate revisions are visible in validation preview.
- Repeated content is deduplicated. Case revisions preserve native D and statistics instead of resetting them.
- Direct and transitive derivative lineage excludes a source case even when the retrieved experience's immediate source ID differs.
- Read-only test memory refuses experience mutation and harvesting. Candidate preview does not change frozen snapshot bytes.
- Paired validation requires strict target-agreement repairs with no per-case target/resolution regression. Ties are not promoted. Only actually used candidates are activated.
- A worse new revision never replaces an existing active revision. Validation ancestry contamination is rejected before a model call.
- Failed source cases are revisited in bounded rounds with appended case/experience versions. Resuming does not repeat model calls. Extending a partial run creates a new source-scope validation receipt instead of reusing the smaller candidate batch. Snapshot publication before receipt creation is recoverable.
- Offline audit failures do not publish partial scores/candidates. An optional stronger multimodal teacher receives completed training-source experience calls only, never online inference or validation calls.
- Etiology agreement handles mixed causes, negations, and explicitly supplied ICDAS/TFI/mDDE/Nyvad fields. Missing or incorrect reference grading is not certified as successful experience.

Retained tests cover strict input allowlists, hidden-label separation, deterministic image-group splits, actual crop/mask pixels, cumulative/retracted visual evidence, all originals retained, correct 10→3 reranking, self/image exclusion, feedback deduplication, bounded retries and low-confidence handling.

## Real-data and source checks

Both `history` and `clinical` dry runs pass without model calls: **53 complete cases**, outer split **42 training / 11 final test**, with the training split reserved as **34 memory/experience source cases + 8 experience-validation cases**. Cases and byte-identical image groups remain together.

`check_core.py` verifies all retained source hashes, dependency patch references and entry points. The manifest is updated only for intentional business-code, configuration-example, documentation and diagram changes. Retained upstream Harness/vendor/native runtime files are unchanged. `git diff --check` passes.

## Limits of the evidence

No real-model experiment, accuracy improvement, clinical reliability or treatment success is claimed. Source auditing is model-based; it is not clinician confirmation. Admission is a paired **candidate-group** development-set check, not a per-memory causal proof. The fixed training validation set is used for development selection; final test cases never participate. With small validation sets, the strict gate may leave all new experiences pending. Treatment matching remains a conservative lexical proxy rather than medical semantic equivalence.

## Commands

```sh
python -m unittest discover -s integrations/oral-memory/tests -v
python train.py --dry-run --input-mode history --output runs/experience-v6
python train.py --dry-run --input-mode clinical --output runs/experience-v6
python integrations/oral-memory/check_core.py
```

For actual execution remove `--dry-run`, configure the model API, and use the same v6 output and parameters for `test.py`. Training adds source-only offline calls, paired validation and bounded failure revisits; test remains read-only and uses only activated experiences.


## 2026-12-02：配置v7视觉流程

- 73项unittest通过，包含逐病例3区域/两图提取、同一旧总结的独立分支、审查后总结再推理、部分新增/无新增/无法确认分别计分、视觉分不被离线标签审查覆盖、原图坐标视觉记忆、单原图与同病例图片排除，以及只读快照。
- 本地模拟多模态HTTP接口的train.py/test.py测试通过，涵盖实际消息与图像编码、训练提交和恢复；不代表真实VLM质量。
- 实际53例数据的history与clinical两个train.py --dry-run通过，42训练/11测试，其中34来源/8经验验证；未发起真实模型调用。
- 保留上游源文件完整性检查通过；仅更新本次有意修改文件的完整性哈希。
- 视觉输出仅observations/evidence/uncertainties；视觉记忆仅finding/image_id/box。配置v7须使用新的输出目录。

- 区域指导来源补充：必须引用实际已定位的记忆区域；测试覆盖缺失/越界/布尔型索引、无定位记忆的跳过，以及3个裁剪分别保留对应病例的原始指导记录。


## 2026-12-02：配置v8推理输入精简

- 76项unittest通过：推理核心输入为原图、固定患者信息、视觉总结及检索模型生成的成功/失败经验总结，额外保留最近一轮结构化推理与审查修改意见。HTTP消息测试验证没有辅助图、原始参考病例视觉数据和轮次输入；上一轮结构化结果与审查修改意见按最新需求保留。
- 新增经验总结来源、分类、遗漏与重复校验测试；条件/局限从源经验复制，缺失经验为空列表。独立验证和候选激活测试继续通过。
- history与clinical两种真实数据dry-run均通过；配置为v8，使用新输出目录。
- 原生评分仅评价实际提供非空经验的诊断参考；已发生的视觉区域贡献仍按原机制独立评分。源文件完整性检查通过；未运行真实模型质量实验。

- 迭代上下文：首次previous_reasoning/review_feedback均为空；后续只保留最近一轮六项结构化结果及审查修改意见，不嵌套历史输入。三轮重试测试验证该边界。

## Memory v9 verification (2026-12-03)

- Full Python regression suite: 89 tests passed, including new provenance, problem-recall isolation, current applicability, legacy zero-score recovery, bounded feedback, exploration, usage/citation, read-only snapshots, and irrelevant-experience admission checks.
- Real workbook/image dry-run: both history and clinical modes; 53 valid cases, 34 memory sources, 8 source-independent validation cases, 11 final test cases.
- Online role order, original/region image policy and reasoning top-level input fields remain unchanged.
- Individual leave-one-out and final-subset checks add offline validation calls. No real-model API experiment or clinical-benefit claim was run for this change.
