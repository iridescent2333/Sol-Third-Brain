# VNext 技术选择与证据

核查日期为 2026-12-11。继续使用[技术登记](technology_registry.jsonl)与[研究参考](research_references.jsonl)。Windows 的实测数据只适用于本次设备、当前索引和测试语料。

| 技术 | 工程选择与核查依据 |
| --- | --- |
| SQLite FTS5 和 BM25 | 采用。SQLite 3.45.3，本机已实现中文连续双字、英文词、主题/学科过滤和倒排。FTS5 文档提供 BM25 与 trigram。现行查询集保留 FTS5 默认，trigram 留待错拼、片段和术语测试。 [SQLite](https://www.sqlite.org/fts5.html) |
| Faster-Whisper、CTranslate2 | 采用本机可用的 Faster-Whisper 1.2.1、CTranslate2 4.9.1。官方仓库为 MIT。沿用已缓存的 large-v3-turbo 作小样本测量，VAD、INT8、两 CPU 线程。30 秒中文取样推理 31.226 秒，加载及解码 11.955 秒，实时率 1.041。因无人工标注，CER、WER 和功耗均未测。现有 PyAV 19.0.2 与 Faster-Whisper 便捷解码接口的参数不匹配，使用项目的 PyAV 解码链。 [Faster-Whisper](https://github.com/SYSTRAN/faster-whisper/releases/tag/v1.2.1) |
| yt-dlp | 维持已有人工控制的合法采集选项，后台使用本机授权音频。现有版本 2026.11.23，核对公开发行 2026.12.06。发行物存在组件许可差异，需按实际分发物核对。 [yt-dlp 发行](https://github.com/yt-dlp/yt-dlp/releases/tag/2026.12.06) |
| BGE-M3 与重排 | 暂缓。模型卡标注 MIT，覆盖多语言、dense/sparse/ColBERT 和最长 8192 token。现有 26 题主要适合定位，新增改写、表征不一致的中英文术语和跨主题难例后，才能测其增量价值。模型无需每日重复生成向量。 [模型卡](https://huggingface.co/BAAI/bge-m3) |
| LightRAG | 暂缓。Guo 等，Findings of EMNLP 2025，DOI 10.18653/v1/2025.findings-emnlp.568。论文在特定数据上比较图加向量的检索，项目提供增量更新。核查时发行页为 v1.5.9rc2。现阶段关系数量有限，直接从 JSONL 读边，先测跨学科路径准确性。 [论文](https://aclanthology.org/2025.findings-emnlp.568/) · [版本](https://github.com/HKUDS/LightRAG/releases/tag/v1.5.9rc2) |
| HippoRAG | 暂缓。Gutiérrez 等，NeurIPS 2024，DOI 10.52202/079017-1902。知识图谱与个性化 PageRank 在论文多跳问答中有收益，依赖知识抽取与图质量。本地尚无足够独立多跳标注样本。 [论文](https://proceedings.neurips.cc/paper_files/paper/2024/hash/6ddc001d07ca4f319af96a3024f6dbd1-Abstract-Conference.html) · [实现](https://github.com/OSU-NLP-Group/HippoRAG) |
| GraphRAG、RAPTOR | 暂缓。GraphRAG 核查发行 v3.3.0。RAPTOR 为 Sarthi 等 ICLR 2024 的递归分组总结工作。两者需要额外抽取、摘要和向量成本，长语料与全局主题测试仍待建立。 [GraphRAG](https://github.com/microsoft/graphrag/releases/tag/v3.3.0) · [RAPTOR](https://github.com/parthsarthi03/raptor) |
| Contextual Retrieval | 暂缓自动增写语境。Anthropic 报告来自指定检索集合，维护分 P、章、时间和已有来源信息的成本更低。后续用遮蔽标题和同名实体做对照。 [工程报告](https://www.anthropic.com/research/contextual-retrieval) |
| RAGAS | 暂缓日常评分。核查发行 v0.4.4。采用人工固定目标 ID、可重复排名程序和证据定位作为本轮验收。事实忠实度、引用完整度需要独立标档。 [RAGAS](https://github.com/explodinggradients/ragas) |
| FAIR、PROV-O 与增量 ETL | 采用稳定 ID、修订哈希和可定位来源，保留来源、处理与发布的边界。暂缓 RDF 服务与本体推理。维护可重建派生索引及按哈希的分片更新。 [FAIR](https://doi.org/10.1038/sdata.2016.18) · [PROV-O](https://www.w3.org/TR/prov-o/) |

## 架构决策

- **正本保持 JSONL v1。** 来源、原子记录、证据和派生图沿用原路径。新增关系字段可缺省，旧记录和旧快照仍通过校验。知识与学科关键词保持原有 Unicode 处理，确保原语言、限定词和公式仍可回读。
- **视频管线按权限终止于审阅边界。** ASR 按内容、模型快照与分 P 存检查点，字幕清洗保留原稿并保留未知视觉依赖。后台语义服务质量、权限和费用都未获验证，先把待审材料留在本机。
- **图关系与共享主题各有来源。** 篇目观点可以通过明确边关联到原始理论与实证边界。类型为限定时应保留其局限性，关系不自动升级为因果或传承。
- **继续按对照试验决定复杂度。** 扩展有外部证据的检索题、法源版本题、类比与证据不足题。分别评估语义匹配、图谱扩展和人工答案，再决定是否常设向量和重排。
