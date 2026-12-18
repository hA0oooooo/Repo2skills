##### 本地运行

在仓库根目录使用 `python3 cli.py`。需要 Python 3.11+、Git 和已登录的 GitHub CLI。模型网关参数放在 `.env`，默认模型为 `gpt-6.2-sol`，推理强度为 `high`，字段见 `.env.example`。[架构说明](architecture.md)

##### 建立清单并批量处理

```sh
python3 cli.py catalog
python3 cli.py batch pr/catalog.json --limit 10
```

`catalog` 读取已关闭且已合并的 PR，从变更文件识别题包。产物 `pr/catalog.json` 包含完整的已合并 PR 清单和按题目聚合的修订队列。仓库级维护仍进入 PR 总结清单。`catalog --limit N` 控制用于建清单的已合并 PR 数，`batch --limit N` 控制本批处理涉及的不同 PR 数，`0` 表示全部

`batch` 依次处理清单中的题目及其 PR。通用模式为每个已合并 PR 写一份选题与难度总结。统计模式筛选生物学任务，再按符合条件的窗口提炼统计或机器学习技能。处理过的 PR 写入 `pr/<题目目录>/pr-<编号>.json`，每个窗口记录快照和统计模式回执，通用模式回执在 PR 的证据日志中。重复执行时复用已完成的步骤。统计模式核对快照、模型、推理强度、提示词、预算、证据索引和输出文件。通用模式校验输入内容、模型配置、提示词、预算及输出。更改选窗标准后，执行 `discover --cached --select` 重新选择窗口

##### 生成完整目录

对完整清单执行以下命令。小样本测试请在独立临时目录运行

```sh
python3 cli.py batch pr/catalog.json
python3 cli.py supplement --workers 6
python3 cli.py index
```

已有完整批次时，直接执行后两行即可增量更新。`supplement` 会逐题读取已合并的版本、题面、作者说明和审阅材料，按统计机制跨学科提炼。每道题按合并时间顺序处理，题目之间允许并行。默认一个工作线程，所有线程共享请求频率限制。已归档的输入和提示词相同时复用处理结论。运行结束后可[按统计主题查看技能](../outputs/statistical-inference/README.md)

`index` 逐项核对清单中的 PR、窗口、统计技能行号、证据引用和输出文件，通过后写入 [技能目录](../outputs/README.md)。通用技能和维护摘要分开计数，统计技能按独立动作计数。只按标题归档的题目见 `src/pr_summary.py` 中的 `METADATA_ONLY_TASKS`

Git 收录该目录、两种模式的正文和 `outputs/log/` 中的证据索引。原始讨论、净 diff、模型回执和临时数据仅在本地保存。公开索引中的 `pr/` 路径用于定位本地归档。查看公开来源时，按目录中的 PR 链接查阅讨论和文件变更

##### 单独处理一条 PR

```sh
python3 cli.py discover --pr "$PR" --select
python3 cli.py capture "pr/${TASK_DIR}/pr-${PR}.json" --index "$INDEX"
python3 cli.py verify "$SNAPSHOT"
python3 cli.py extract "$SNAPSHOT" --mode statistical-inference
python3 cli.py summarize --pr "$PR"
```

`discover` 输出题目 PR 记录的路径。`--cached` 使用已下载的 PR 材料，`--select` 开启选窗。`capture --index` 接受从零开始的窗口编号并打印快照路径。也可向 `capture` 传入独立的窗口 JSON，字段见[窗口定义](architecture.md#怎样确定一轮修改)

`extract --mode` 可选 `both`、`general-hardening` 或 `statistical-inference`。`--budget` 设置分块读取和写卡的单段证据预算，默认 36,000 字符。这是单次证据正文预算，提示词和请求中的 ID 列表另计。按约 1,800 字符拆分长片段，按块筛选后取回原文。无修订窗口且材料能放入一个分块时，通用模式直接用全部材料写作。统计模式在一个窗口内统一生成技能。两种模式同时运行可以复用同一 PR 的分块阅读结果。`--context-only` 只记录阅读分段大小，无须模型调用

##### 固定窗口回放

对比写作方案时，用同一快照路径执行 `verify` 和 `extract`，固定模型与预算。重新执行 `discover --select` 会重新判断讨论和版本边界，可能改变样本。旧快照可以按原路径单独核对

在 `run.json` 中查看 `input_chars`、`evidence_sources`、`writing_sources`、`writing_chars` 和 `omitted_groups`。最后一项只统计排序后因预算未能放入的核心证据组。它无法衡量阅读模型从未识别的动作。核对质量时，可从 `evidence.json` 中依次查找对应讨论、净 diff 片段和评测。检查每条方法的假设是否成立、改法能否独立实施、建议的验证能否区分真实推断错误与评分问题

##### 查看本地产物

| 路径 | 内容 |
| --- | --- |
| `pr/catalog.json` | 题目、目录和按合并时间排列的 PR 队列 |
| `pr/<题目目录>/pr-<编号>.json` | PR 处理状态、候选窗口和证据引用 |
| `pr/reviews/pr-<编号>.json` | 按时间交错排列的讨论与提交、变更文件清单、已选窗口首尾的代码差异 |
| `pr/_evidence/pr-<编号>/` | 共享的原始 PR 材料、窗口快照、提交 diff、评测和运行回执 |
| `outputs/summaries/pr-<编号>/` | 维护及证据有限的摘要 |
| `outputs/general-hardening/pr-<编号>/` | 按题目关键词命名的通用加难技能 |
| `outputs/statistical-inference/pr-<编号>/` | 按统计或机器学习知识点命名的统计推断技能 |
| `outputs/log/<模式>/pr-<编号>/evidence.json` | 技能对应的窗口、讨论、代码和评测证据 |

其他仓库使用 `--repo OWNER/REPO`，产物按仓库命名空间保存。可复用的部分包括 PR 时间线、代码归档、证据选择和技能生成。题包结构和评测格式不同的项目可调整任务路径识别和评测解析

##### 归档与试跑

`pr/` 保存 TB-Science 的出题与评审材料。`harbor/` 和 `rollout/` 分别保存用这些方法做实验的题包和试跑结果，二者使用相同的相对路径

| 两个目录共用的路径 | 内容 | 题包数 |
| --- | --- | ---: |
| `original/with-difficulty/<task>/` | 附有五维难度标签的原题 | 40 |
| `original/without-difficulty/<task>/` | 无难度标签的原题 | 40 |
| `refined/general-hardening/<task>/` | 使用通用技能改写 | 3 |
| `refined/statistical-inference/<task>/` | 使用统计推断技能改写 | 3 |

在本地打开 [试跑排名](../rollout/index.html) 可查阅单次轨迹，也可以直接读取 [80 道原题的 CSV](../rollout/results.csv)。按三次试跑中满分次数从少到多排序，同分时按助手回复轮数中位数从多到少排列，再按题名排列。12 道发生过重试的题按最后保留的有效试跑计分。两组改写来自同三道原题，单独比较，未计入 80 道原题的通过率

每道题的 `summary.json` 记录题包指纹、评测协议、每轮成绩与公开轨迹的 SHA-256。`traj-01.json` 至 `traj-03.json` 保存题面、工具操作、观察和判分，`oracle.json` 是参考解验证结果。有标签的原题另有 `difficulty.json`。改写版用 `parent_sha256` 关联原题，用 `skill` 标出选用的方法

完整归档另存 `harbor/`、`pr/_evidence/` 和每道题的 `rollout/.../<task>/raw/`。公开版去除运行主机、容器标识、模型内部推理字段和私人联系信息。查看公开时间线无需访问原始 API 缓存。需要重放原始窗口时使用完整归档

##### 模型调用

进程内相邻两次模型请求的发起时间默认至少相隔八秒。对超时、限流和可恢复的服务端错误，默认最多补试两次，每次请求默认等待上限设为 480 秒。运行回执保留每次尝试的 HTTP 状态或流式事件与网关错误码。设置见 `.env.example`

##### 测试

单元测试运行 `python3 -B -m unittest discover -s tests`。实跑小样本时使用独立临时目录，核验后删除测试生成的技能、日志和缓存
