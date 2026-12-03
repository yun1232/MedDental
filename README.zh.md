# MedDental

使用图片与固定患者文本预测牙釉质白斑的病因和治疗方案，保留视觉、检索、推理、审查四个角色。配置v9只使用按文件名排序的第一张原图，其他同病例图继续成组划分和排除自检索。视觉只输出“发现及图像/区域、视觉依据、不确定点”。统一检索初筛10例，按相关性乘原生记忆分选正分前3例；每例独立指导一个区域，分别以“原图＋一个区域＋上一轮总结”识别，完成3次后审查是否有新信息并逐例评分，再由视觉角色生成压缩总结交给推理。下一轮只传最新总结，不累计旧台账。

推理输入仅为原图、患者信息、视觉总结、检索角色总结的参考病例成功/失败推理经验（保留适用条件和局限），并保留上一轮结构化推理结果及审查修改意见供修正；不传历史病例视觉记录、裁剪图或轮次信息。缺少经验时对应列表为空。视觉记忆只存发现和原图区域坐标；视觉贡献分不被后续诊断/标签审查覆盖。其他诊断贡献评价、训练来源经验生成、独立验证后激活与失败病例有界重访仍保留。训练只积累记忆，不更新模型权重；测试使用只读训练快照。

| 模式 | 输入文本 | 始终作为标签 |
| --- | --- | --- |
| history | 既往史 | 病因、治疗方案 |
| clinical | 既往史、分布、质地、色调、均一性 | 病因、治疗方案 |

编号只绑定病例和图片，边界及其他未列出的列不输入模型。

```sh
python -m pip install -r integrations/oral-memory/requirements.txt
# 复制 .env.oral.example 为 .env.oral，设置模型接口。
python train.py --input-mode history --output runs/compact-v9
python test.py --input-mode history --output runs/compact-v9
python train.py --input-mode clinical --output runs/compact-v9
python test.py --input-mode clinical --output runs/compact-v9
```

两个入口直接调用模型 API、memory 和图片处理函数，不启动前端、业务后端、患者/医生客户端或 Node/SDK 子进程。旧患者模拟、问询循环和医疗页面已移除。

经验生成、验证与迭代见 [经验机制与运行参数](integrations/oral-memory/EXPERIENCE.zh.md)。当前默认34例来源、8例训练内验证、11例最终测试；使用新输出目录 `--output runs/compact-v9`。

四角色的数据流见 [流程图与数据契约](integrations/oral-memory/DATAFLOW.zh.md)。

完整说明见 [离线流程](integrations/oral-memory/BATCH.zh.md)，验证范围见 [验证记录](integrations/oral-memory/BATCH-VERIFICATION.md)。默认输出在忽略的 `runs/vision/` 下，两种模式分别保存 memory 和结果。

原有病例库、版本化存储、检索和衰退分机制保留在 `integrations/oral-memory/`。上游 Harness/vendor 源码及其许可、依赖闭包单独保留，不参与本 Python 推理流程。

记忆v9的事实来源、问题导向召回、适用性总结、使用记录及逐条贡献验证见 [记忆系统更新](integrations/oral-memory/MEMORY-v9.zh.md)。
