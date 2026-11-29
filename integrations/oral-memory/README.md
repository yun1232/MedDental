# Offline case memory and visual refinement

The root `train.py` and `test.py` call a multimodal model API directly. Separate visual, retrieval, reasoning and diagnostic-review roles use one descriptor/history candidate pool and the existing versioned case library and decay mechanisms. Retrieval owns source-grounded case derivation and current-image region planning; review runs every round in both training and testing. The same review role evaluates actual reasoning and region-guidance contributions without current hidden labels. Native scores rise/fall by 0.1; a per-case overlay changes the next full-library retrieval immediately. Training persists one consolidated verdict per memory after inference; testing resets the overlay between cases and never writes the snapshot. Retrieval defaults to 10 candidates reranked to at most 3 positive-score cases. Visual evidence accumulates with explicit retractions and summaries. No patient simulator, inquiry state machine, medical UI or Node/SDK process participates in training/evaluation.

[四角色数据流](DATAFLOW.zh.md) · [完整中文流程](BATCH.zh.md) · [Module responsibilities](README.zh.md) · [Verification](BATCH-VERIFICATION.md)


v6离线经验生成、来源审查、独立验证激活与失败重访见 [经验迭代](EXPERIENCE.zh.md)。原生病例D由离线审查确认后持久化，成功/纠错经验子记录共享所属病例D；候选保持隔离，验证与最终测试不生成经验。
