# 后端监控、评测、备份与回归

以下 PowerShell 命令均从仓库根目录开始。使用 Python 3.11 或 3.12 和 `backend/requirements.txt` 中的依赖。本地语音使用 `backend/requirements-local.txt`。

## 运行监控

可直接调用下表中的管理接口。带运行监控面板的客户端可从右上角心电图图标或「设置 → 运行监控」进入。可切换近 7、14、30 天，悬停或点选柱形查看当天数据。点击「刷新」重新读取统计和当前明细。单机模式可直接访问，服务端登录模式仅限[管理员](AUTH.md)。统计覆盖整个数据库，包含历史测试记录，不能直接当作真实患者人数或临床效果。

管理接口使用 `GET /api/admin/` 加下表路径。除审计外，`days` 默认为 7，支持 1 至 31 天，按后端 `ZHENLU_TIMEZONE_OFFSET_HOURS` 对应的自然日计算，默认 UTC+8，包含今天。

| 路径 | 返回内容与口径 |
| --- | --- |
| `overview` | 问诊数量、趋势、任务分析、用量、接口耗时、后台执行器开关和降级服务列表 |
| `statistics` | 问诊按创建时间统计，处理任务按提交时间统计，实时建议按开始时间统计。成功率为成功数除以成功、失败和中断数之和。排队和运行中的任务不参与成功率 |
| `tasks` | 最新在前，`limit` 为 1 至 100，`offset` 从 0 开始。可选 `status` 为 queued、running、succeeded、failed、interrupted、cancelled、superseded |
| `model-usage` | 按提供方汇总有起止时间的任务、调用尝试、内部重试、输入及输出 Token、转写秒数、估算费用与费用不全的任务数 |
| `errors` | 按任务类型、错误码及类别汇总失败或中断，不返回错误消息、问诊原文或模型回答 |
| `performance` | 按 HTTP 方法及路由模板统计请求数、异常数、平均和 P95 耗时。仅当前进程最近 50,000 次，重启清零，`since` 表示实际统计窗口起点 |
| `report.csv` | UTF-8 带 BOM，包含每日趋势、提供方用量、任务、排队、执行、接口和失败分组。无需病历正文即可查看 |
| `audit` | 独立分页的操作轨迹，不受统计周期影响。含医生和会话编号，须限制访问 |

HTTP 计时从进入服务到发送响应头，含认证和业务处理。异常数包含 4xx 与 5xx。健康探测、设备心跳、管理页、OPTIONS 和显示回执不计入。SSE 反映建立订阅的耗时。统计任务执行耗时时，使用已开始且已结束的任务，排队时间从提交算到开始。实时建议没有独立提交时间，排队列留空。

本地模型标记为 `not_billed`，不计云端费用。转写秒数在本地取解码后的录音时长，在云端使用提供方回报的秒数。云端配置 `ZHENLU_QWEN_INPUT_PRICE_PER_MILLION` 与 `ZHENLU_QWEN_OUTPUT_PRICE_PER_MILLION` 时，按供应商已报告的输入、输出和单价估算。价格未配置、上游未上报或只返回部分费用时，单列费用不全的任务数。已知估算为零也可能有未上报费用。无调用记录的本地规则不计为模型请求。单次请求中的多次尝试分别计量，手动重试单独算一个任务。

### 处理失败和配置缺失

1. 先看任务分析中的错误码，再在「任务明细」筛选失败或中断。检查配置错误时可访问 `GET /api/health`。进程启动成功仍可能有 `service_status=degraded`。其中 `asr`、`draft`、`assistant`、`dialogue` 和 `advice` 分别指语音、草稿、问答、角色和建议服务。`local_model` 表示本机模型未通过可用性检查。健康检查只查询本机模型列表，不发送问诊数据或检查云端配额。
2. 语音、草稿、问答的模型工厂配置异常时，新任务返回 503。智能角色整理缺少配置时仅按明确标注判断。实时建议缺少配置时停用后台分析。可继续保存原文、查看和审核已有资料、执行本地质检。修复配置后重启并刷新，留意后台待处理任务。
3. 对超时、限流等暂时性失败或中断，管理员只能重试本人名下的任务。普通医生可在本人会话内调用 `POST /api/sessions/{session_id}/jobs/{job_id}/retry`。确认后可能再次计费。服务端检查材料、草稿版本与原输入摘要，每条失败任务最多关联一个后续任务。刷新查看后续状态，若后续任务再次失败，请在新任务上处理。模型质检需在[病历质检](QUALITY.md)中单独确认。

## 生成问诊评测

下面的命令使用内存中的合成记录，生成 Markdown 与 SVG。它不会读取本机问诊数据，也不会调用云服务。样例中的时延、角色、识别文本、用量与价格都为演示值。

```powershell
$env:PYTHONUTF8 = "1"
.\backend\.venv\Scripts\python.exe tools/eval_report.py --sample --md .tmp/reports/sample.md
```

评测已获授权的数据库时，先把人工标注保存在受保护的位置。下例中的键替换为实际问诊会话 ID。`text` 为逐字核对的完整转录，`roles` 的键是原始 `seq`，可跳号。两者均可单独提供，缺少标注时相应指标显示为 `—`。

```json
{
  "会话ID": {
    "text": "哪里不舒服？咳嗽三天。",
    "roles": {"0": "医生", "1": "患者"}
  }
}
```

```powershell
.\backend\.venv\Scripts\python.exe tools/eval_report.py --db .\backend\data\zhenlu.db --labels .tmp\labels.json --md .tmp\reports\evaluation.md
```

- `--db` 默认指向 `backend/data/zhenlu.db`。数据库以只读方式打开。若音频目录与数据库不同级，用 `--uploads` 指定，以便补读缺少时长的 WAV 头。指定 `--md` 时一并写入同名 SVG，可用 `--svg` 指定图表路径。省略输出路径时只打印 Markdown。
- 数据库模式覆盖库内所有会话，包括多医生数据。请限定由获授权的运维人员运行。报告按创建时间赋予临时序号，不写出患者姓名、会话 ID、录音路径或问诊原文。仍应限制报告与标注文件的访问，避免提交、分享或上传。
- 转录、对话整理或草稿中任一项带 `is_mock` 标记，整次会话归入模拟组。未标为模拟的记录也可能含测试输入，发布实测指标前需要核实样本来源。建议在独立评测库中采集同一模型、同一配置的数据。

### 指标口径

| 指标 | 计算方式 |
|---|---|
| 首句转写耗时 | 单次转写任务开始至该任务时间范围内最早的 `segment_saved`。写入时间记录在事务提交前。整段返回的模型在收到完整结果后开始记录，外部文字流没有转写任务，此项留空。 |
| 逐句延迟 | 按句子 ID 配对。服务端耗时从 `segment_received` 开始。采集端提供带时区的 `speech_ended_at` 后，另列说话结束到可见的时间，采集端与服务器应校时。 |
| 可见时间 | 工作台在首次显示时向 `POST /api/sessions/{id}/live/display` 提交 `segment_ids` 或 `run_id`。服务端收件时刻包括回执传输耗时。缺少回执或时间倒置不计入分位数。 |
| 建议延迟 | 成功的建议任务单列开始到结束耗时。收到显示回执后，按任务对应的最后一句分别统计接收至可见、说话结束至可见耗时。排队和等待新句子也会影响可见耗时。 |
| 生成耗时 | 成功的生成与重新生成任务的起止时间差。P50 和 P95 使用排序后第 `ceil(p × n)` 个样本，并展示样本数。小样本 P95 可能就是最大值。 |
| 字符错误率 | 按会话依序拼接转录文本，做 Unicode NFKC 归一化并移除空白，保留标点。总编辑距离除以人工参考总字符数。增字很多时可能超过 100%。 |
| 角色准确率 | 仅对人工标注的医生、患者句计分。优先采用正式角色，再按与工作台相同的明确前缀规则和暂定角色取值。未知或缺失的预测计错。该数值衡量已存的角色归属结果，含显式角色。 |
| 来源覆盖 | 至少引用本次转录一个有效句子 ID 的已填字段数，除以非空且非“未提及”的字段数。医学正确性和证据充分性仍需医生核对。 |
| 单次估算费用 | 汇总本次问诊所有普通任务与建议任务的已知估价。Token 按各次尝试加总，ASR 计费秒数单列。未报价、部分报价会列出任务数，不能据此推断实际账单。 |

## 联合备份、校验和恢复演练

先确认 `ZHENLU_DATABASE_URL` 和 `ZHENLU_UPLOAD_DIR` 指向同一套数据。备份包含病历、录音、账号密码摘要及审计记录，应使用有访问控制的加密存储。下例的输出目录必须尚不存在。

```powershell
Push-Location backend
try {
    $stamp = Get-Date -Format yyyyMMdd-HHmmss
    $backup = ".\data\backups\joint-$stamp"
    $restore = ".\data\restore-$stamp"
    .\.venv\Scripts\python.exe -m app.maintenance backup-bundle --output $backup
    if ($LASTEXITCODE) { throw "备份失败" }
    .\.venv\Scripts\python.exe -m app.maintenance verify-bundle --source $backup
    if ($LASTEXITCODE) { throw "备份校验失败" }
    .\.venv\Scripts\python.exe -m app.maintenance restore-bundle --source $backup --output $restore
    if ($LASTEXITCODE) { throw "恢复校验失败" }
} finally {
    Pop-Location
}
```

1. SQLite 在线备份 API 保存一致快照，包含已提交的 WAL 内容。仅清空副本中的 `doctor_sessions`，保留医生账号和审计记录。恢复后需重新登录。
2. 只复制快照中 `audio_files` 引用的已保存音频，排除孤立文件和未完成上传。校验每条录音的路径、大小及已登记的 SHA-256。旧数据若没有摘要，备份时建立摘要，无法据此证明备份前的录音内容正确。
3. `manifest.json` 记录数据库与各文件的大小、SHA-256 和创建时间。校验时同时运行 SQLite 完整性及外键检查。缺失文件、路径异常、损坏或仍含登录会话的备份会拒绝恢复。清单用于发现意外损坏，不提供数字签名，仅恢复可信来源的备份。
4. 恢复先验证备份，再在临时目录重建并复核 `zhenlu.db` 和 `uploads/`，成功后发布到指定的新目录。命令不切换运行中的服务。正式切换前停服、保留原目录，指向新数据库与录音目录并核实账号模式、排队任务及模型配置。演练时可设置 `ZHENLU_JOB_WORKER_ENABLED=false`，避免重放待处理的云端任务。

旧命令 `app.maintenance backup` 仅复制数据库，适用于数据库迁移前的快照。需要恢复录音及清空登录会话时应选择联合备份。

## 自动回归

```powershell
Push-Location backend
try {
    .\.venv\Scripts\python.exe -m pytest -q --durations=10 --junitxml=..\.tmp\reports\tests.xml
    if ($LASTEXITCODE) { throw "测试失败" }
} finally {
    Pop-Location
}
.\backend\.venv\Scripts\python.exe tools/benchmark_backend.py --check --json .tmp/reports/benchmark.json
```

基准使用临时 SQLite、合成数据及本地 TestClient，不启动模型线程。固定 101 个会话、11,500 句，其中一个会话包含 1,500 句。每条路由预热一次，默认测量 20 次，分别记录中位耗时、P95 和最大 SQL 语句数。可用 `--repeat` 调整样本量。脚本还检查分页返回数、快照句数和摘要接口是否意外读取转录正文。

`--check` 会在中位耗时或 SQL 语句数超过 `tools/benchmark_backend.py` 中各路由的预算时返回失败。预算用于发现明显回退，不能作为生产环境延迟承诺。比较版本时请使用相同硬件、负载和 Python 版本。

[GitHub Actions 工作流](../.github/workflows/backend.yml) 在相关代码推送、拉取请求及手动触发时运行 Python 3.11 和 3.12 的后端回归。运行摘要展示基准表，测试产物保留 14 天，包括 JUnit XML、合成报告、图表和性能 JSON。工作流无需云端密钥。
