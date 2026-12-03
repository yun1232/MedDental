# 记忆系统 v9

本次修改保持四角色、统一候选池、默认10→3、逐病例区域分析、压缩视觉总结及后续推理/审查轮转。推理的顶层输入仍是原图、患者信息、视觉总结、经验总结、上一轮结构化结果和审查修改意见。

## 病例事实与经验

`cases/case_versions`增加`patient_facts`，保存当前输入档位允许的全部字段，每项包含field、value、source=patient_text及source_ref。history只有既往史；clinical包含既往史、分布、质地、色调、均一性。患者文本不伪装为视觉观察。视觉regions仍只保存finding/image_id/box；隐藏病因/治疗仍单独保存。

`learning_experiences`增加problem、operation、result、source_verification和operation_ids。来源状态为observed或proposed；observed必须引用真实完成的推理步骤或区域分析；成功经验必须observed。知道标签后提出但未执行的纠正方法必须标proposed。来源审查和迁移验证是不同证据，不把后者反写为原病例的实际操作。

旧快照可读：缺少patient_facts时沿用既往史context；缺少操作字段的旧经验标legacy_unknown，不补造操作、结果或额外患者字段。配置哈希变化，新训练/测试必须使用新输出目录。

## 统一召回与适用性

初筛分数为`(视觉表征匹配 + 0.1 × 可见患者背景匹配 + 经验问题匹配) × D`。经验问题只索引当前可暴露的active经验，或验证明确指定的candidate预览；索引problem、operation、conditions、limitations，不索引参考标签、原始预测或result。来源/衍生关系和图像排除在构建索引之前执行。

首次无曝光时使用原有顺序。已有曝光且候选超过召回上限时，最多以一个基本相关、曝光更少的病例替换召回末位；不扩大候选数量，也不绕过模型重排。后续仍以模型相关性M乘D选正分前3例。

经验总结接收检索产生的相同点、差异、适用性意见，并根据当前文本/视觉证据重新核查。每条源经验必须被提供或明确跳过；无关/条件不满足的经验进入skipped_experiences，仅保留在轨迹。提供的经验保留源conditions/limitations，并附上current_applicability：状态、实际当前证据、当前限制。applicable必须有当前证据ID；uncertain必须说明未知条件。无经验时不调用总结模型。

## 分数与使用记录

离线D初始1.0、下限0.2、上限2.0，每次helpful加0.1、not_helpful减0.1、uncertain中性。旧越界分先归一再更新，临时分与持久分一致。同一病例内仍只合并一次，视觉新增信息评分不被后续诊断/标签审查覆盖。

`memory_usage_events`在训练来源病例推理和离线审查结束后写入同一个数据库，区分recalled、selected、provided、cited、effective/assessed。记录病例/经验版本、区域或经验通道、轮次和理由。被提供不等于被引用，被引用不等于有效。

推理仍使用原有evidence.source_ids字段；精确经验引用用`experience_id@version`。旧case_id引用只记为病例级引用，不将该病例全部经验算作已引用。视觉指导关联的经验元数据不作为推理已提供/已引用证据。

测试和验证均只读；病例内分数覆写仍在内存，usage表也不写入冻结快照。

## 激活门槛

1. baseline与整组候选配对验证：达到min_gain_cases且任何病例的病因结构化匹配、治疗匹配、解决状态均不退化。
2. 仅对实际提供给推理的候选做逐条移除。全组相对移除该条的结果必须严格修复至少1例且无退化；单候选直接复用baseline作为移除结果。
3. 仅启用具有逐条贡献依据的子集，再相对baseline验证整体收益、无退化以及实际提供。
4. 通过后激活对应版本；其余候选保留隔离。存储接口拒绝只有整组通过、没有逐条及子集检查的激活请求。

验证报告包含batch_gate、individual_checks、subset_gate和activated；各组轨迹保存在validation工作目录。该门槛保守：冗余有效经验可能无法证明独立贡献而继续作为候选。逐条验证增加离线API调用量，不增加线上调用步骤；没有验证病例时不激活。

```sh
python -m unittest discover -s integrations/oral-memory/tests -v
python train.py --dry-run --input-mode history --output runs/compact-v9
python train.py --dry-run --input-mode clinical --output runs/compact-v9
python integrations/oral-memory/check_core.py
```

dry-run只检查真实数据、划分及配置，不调用模型，也不证明真实模型收益。
