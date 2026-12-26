# 本地中文转写与复测

主应用默认在本地转写上传录音，支持 WAV、MP3、FLAC、OGG、M4A 和 WebM。后端通过 PyAV 将音轨转换为 16 kHz 单声道，用 CPU 识别，不补造说话人。`stream_local_audio` 可对接采集端的 16 kHz 单声道 16 位 PCM 回调。外部实时转录接口仍接收最终文字。公开仓库的网页不会直接打开麦克风。

按[本地启动说明](LOCAL_MODEL.md)执行 `.\tools\prepare_local_models.ps1` 即可准备两套语音资源。集成测试用两份合成 WAV 回放，离线各得到 29 和 14 段，流式各得到 23 和 13 段。以下是独立测速步骤。

[`tools/probe_local_asr.py`](../tools/probe_local_asr.py) 只识别仓库中两段虚构问诊 WAV，识别后读取对应 JSON 文本评分。推理无需联网，不加载 `.env`、数据库或上传目录。脚本不会修改应用配置。

## 复现

从下列 k2-fsa 官方发布包中各取 `model.int8.onnx` 和 `tokens.txt`，放入对应目录。压缩包 SHA-256 可用 PowerShell 的 `Get-FileHash` 核对。

| 模型 | 压缩包 / ONNX 大小 | 仓库根目录下的存放位置 |
| --- | --- | --- |
| [离线 Zipformer CTC zh int8 · 2025-07-16](https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-zipformer-ctc-small-zh-int8-2025-07-16.tar.bz2) | 50.54 / 62.67 MB | `.tmp/local-model-qa/asr/offline/` |
| [流式 Zipformer CTC zh int8 · 2025-04-01](https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-streaming-zipformer-small-ctc-zh-int8-2025-04-01.tar.bz2) | 21.26 / 26.34 MB | `.tmp/local-model-qa/asr/streaming/` |

- 离线包与官方发布页的 `6a71c0cc442ba85ac1455ca23e4561e2a1ef18e55269a184a649d54e9cd0524c` 一致。
- 流式包的本机计算值为 `b3b309f7ce4a737195fcc6963ea19b0653a7d3401580af5ae0d3e284cbb71f0b`，发布页未提供校验值。

在仓库根目录用 PowerShell 准备独立 Python 3.12 环境。已有该环境和依赖时可跳过创建、安装两步。

```powershell
$py = ".\.tmp\local-model-qa\asr\venv\Scripts\python.exe"
python -m venv .tmp/local-model-qa/asr/venv
& $py -m pip install sherpa-onnx==2.0.4 numpy==2.2.6
& $py -I -B -X utf8 tools/probe_local_asr.py
```

默认只打印指标。可用 `--models` 指定包含上述两个子目录的本机路径，或用 `--mode offline` / `--mode streaming` 单独验证其中一种。需要合成转写时指定新文件。

```powershell
& $py -I -B -X utf8 tools/probe_local_asr.py --repeat 3 --json .tmp/asr-synthetic.json
```

`results.offline.rows[].segments` 和 `results.streaming.rows[].segments` 包含从 0 起的 `seq`、`text`、`speaker`（未知）、`start_ms` 和 `end_ms`。时间表示离线切片或流式输入窗口，可能含静音和等待时间，不宜当作精确发音边界。

## 两段样本上的结果

Windows 11、Ryzen 7 7735H、CPU 两线程。16 kHz 单声道 PCM 合计 157.72 秒。每段跑三遍，取各自中位数相加，另计模型加载。下表列出探索和脚本复测两轮数据，耗时受本机负载影响。

| 模式 | 加载（秒） | 计算（秒） | 保留标点字错率 | 去标点字错率 |
| --- | --- | --- | --- | --- |
| 离线 | 4.89 / 4.62 | 3.26 / 5.98 | 90/575 = 15.65% | 10/495 = 2.02% |
| 流式 | 1.30 / 1.59 | 3.91 / 7.93 | 113/575 = 19.65% | 33/495 = 6.67% |

离线按 20 ms 帧检测低于 −48 dBFS 且持续至少 760 ms 的静音，在中点切分，单片最长 20 秒。流式按 100 ms 送入音频，保留编码器状态，端点规则为 1.6 / 0.76 / 20 秒。两例均输入 0.8 秒音频后出现初步文字，分别输入 2.8 和 3.4 秒后确认首段。这里采用加速回放，未测麦克风到界面显示的耗时。

字错率按两例总编辑距离除以参考字符总数。保留标点时沿用[评测报告](OPERATIONS.md)的 NFKC 和去空白口径。两模型均不恢复标点或区分医患，流式将“青霉素”听成“青梅素”，两者都未完整识别“氨氯地平”。样本少且用于调参，不能据此推定真实门诊准确率。实际使用前应另测授权样本，重点复核药名、剂量、过敏史、否定词和说话人。
