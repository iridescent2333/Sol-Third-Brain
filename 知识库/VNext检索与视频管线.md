# VNext 视频管线与快照检索

从[读库清单](读取/范围.json)取当前分片与哈希。优先以认知问题和学科范围缩小候选，再用证据 ID、源 URL、文献章节或视频分 P 时间戳复核。刊物研究结果按样本、指标和时段引用，视频观点保留提出者与自动转写状态。

## 每日视频流程

Windows 原第三大脑任务每天北京时间 12:00 用 `pythonw.exe` 启动。任务保留用户登录会话和普通权限，错过时允许补跑。程序上限 30 分钟，任务计划外层上限 32 分钟。电池保护、静默子进程、进程锁和逐页保存共同控制后台开销。

两个既有公开收藏来源按账号交替优先，先观测公开目录与分批刷新首页，再从分页检查点续跑。合集、缺位和限流分别保留缺口。收藏行为留在本机。知识候选按 BV 去重。现有收藏时长为预筛，实际工作器将全视频各分 P 的时长相加，必须严格大于 300 秒。分 P 以 CID 标识，短分 P 可由长视频带入。标题和学科词仅决定先看哪些候选。后台队列中区分历史回填和波奇分析有已知收藏时间的增量。首次见到的旧记录按历史补采处理。

每日默认每账号 36 页、最多尝试 4 个缺稿视频。视频新候选和历史回填交替，待复查及重复失败留在本机。平台 403、412、429 和显式频率限制触发 24 小时退避。超预算时保留上轮成功页与分 P。语义审核通过的批次使用现有 `knowledge.py publish`，经索引重建与校验后提交公开树。后台缺少合格的授权语义引擎时，将文字证据留在待审目录，付费与后台模型调用为 0。

## 字幕和音频证据

先检查本机曾获得的合法文本和对应 CID。作者或平台提供的新字幕可检查公开可用性，完整本地留存需有使用依据。取得许可后按 `BV号:CID` 记入忽略的 `asr-authorizations.json`。字幕许可使用 `caption_permission_basis`。本机音频使用 `file`、`sha256` 和 `permission_basis`。文件位于本机音频目录，哈希吻合后才可处理。已有合法第三方 SRT 可以经 `bili_transcribe.py --srt` 导入，带时间戳的网页剪藏可经 `bili_clip.py` 导入。剪藏选段保留其局部覆盖标记。

调度只处理已登记的本机音频。ASR 路径使用 CPU INT8、VAD、单工作进程和两线程默认值。每 60 秒更新检查点，单视频每次最多处理 120 秒，日音频预算上限 30 分钟。本机 `noon-config.json` 可指定可用的 `asr_python`，并调整预算和资源保护。默认模型沿用既有本机缓存。边界附近的断句、专名、符号、屏幕文字及公式仍需核对。自动转写仅提供语音文字证据。

| 位置 | 本机用途 |
| --- | --- |
| `仅本机/bilibili/inventory` | 公开收藏分页、缺口与时间 |
| `仅本机/bilibili/daily-queue.json` | v2 队列、v1 原状态、发现时间、重试和回填 |
| `仅本机/bilibili/transcripts` | 按 BV、CID 保留源轨和分 P 文本 |
| `仅本机/bilibili/pending_semantic_review` | 原始和规范文字、毫秒定位、分组、哈希及覆盖 |
| `仅本机/bilibili/noon-runs` | 每次运行结构化报告 |
| `仅本机/bilibili/vnext-baseline` | 任务 XML、基线哈希、数据库备份和实测记录 |

发布前，从原始文件/字幕定位中确认出处，逐个标注核心问题、概念、论证、引用、反例及覆盖。表述和限制可进入规范知识；完整字幕、个人发现关系和权限配置留在本机。原作者观点使用 `author_argument`，独立研究的结论使用 `empirical_result`，并附样本和适用范围。当前机器索引中的 `source_grounded` 支持来源层面的复核，`independently_verified` 需要额外独立证据。

## 本机与 GitHub 的读取路径

```powershell
python -B -X utf8 scripts/retrieval.py '回音室效应 群体极化' --structured --limit 2
python -B -X utf8 scripts/retrieval.py --view neighbors --id k-9998f8949ebdace09bc5
python -B -X utf8 scripts/retrieval.py --view conflicts --id k-9998f8949ebdace09bc5
python -B -X utf8 scripts/retrieval.py --view topic --id '回音室效应'
python -B -X utf8 scripts/retrieval.py --view stats
```

给同一查询补传 `--cursor` 与返回的 `next_cursor` 可继续翻页。换快照、学科条件或排序引擎会使该游标失效。每页返回命中 ID、引用、主题、显式关联和证据缺口，剩余候选以 `truncated` 表示。证据 ID 用 `--view evidence --id` 精确定位。邻居输出分别列出有证据位置的断言关系，以及共享主题形成的检索线索。冲突视图包含矛盾、限定、对比解释和批评等已录关系。空结果随索引覆盖状态解释。

有 GitHub 连接时，从 `知识库/读取/范围.json` 的文件、来源和机器分片索引进入，逐条回读公开 JSONL。无本机或 GitHub 连接时，按实际可用工具说明数据取得情况。CLI 输出只包含公开快照，无开放端口和常驻服务。
