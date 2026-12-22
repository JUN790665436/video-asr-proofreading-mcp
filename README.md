# Video ASR Proofreading MCP

一个本地运行的 **MCP (stdio) server**：把视频/音频转成带时间戳的文本，再把“读上下文、按句纠错、交付前审校”的完整方法作为 **Skill / server instructions** 交给调用它的 Agent。

适合：B 站/抖音等口播、教程、访谈的本地转写草稿与审校；不适合把未经人工复核的初稿直接当正式字幕发布。

## 它和普通 ASR 转写有什么区别？

- **原稿与复核稿严格分离**：`raw.json/.srt/.txt` 不被覆盖；Agent 的每处修改按句 ID 进入 `corrected.*` 和 `review.json`，带 before/after 与理由，时间戳不改。
- **MCP server instructions 就是纠错 Skill**：`SKILL.md` 在连接时交给 Agent，规定证据门槛与修改边界（专名/同音字/术语，不改普通口语、不猜补漏句）。
- **交付前审校关口**：`finalize_review` 要求 Agent 在复核稿上实际检查 **多写（重复/幻听）、错写（术语/同音字）、漏写（时间空洞/未验证风险）** 并写下依据，未解决项单列；只有这步完成才是 `audited`。
- **诚实的不确定性**：看得到标题/简介/上下文/OCR 或用户词表时可确认专名；背景音乐里的幻听、无音频证据的漏句只列待核，不冒充确定。

## Tools

| MCP tool | 用途 |
|---|---|
| `transcribe(target, hotwords?)` | 本地媒体绝对路径、抖音/哔哩哔哩链接或 BV 号；yt-dlp 下载、ffmpeg 抽 16k 单声道 WAV，再走 CPU FunASR `paraformer-zh` + `fsmn-vad` + `ct-punc`。 |
| `read(jobId, reviewed?, start?)` | 读原稿或复核稿，保留句 ID/起止时间；默认读复核稿。 |
| `apply_corrections(jobId, corrections, notes?)` | 提交 `[{id,text,reason?}]`；校验后写 `corrected.*`、`review.json`。无错也要传空数组和 notes 标 reviewed。 |
| `finalize_review(jobId, extra_check, typo_check, omission_check, unresolved?)` | 记录交付审校，写 `delivery_audit.json`，状态 `audited`。 |

连 DSH 时会自动加前缀：`mcp__video_asr__transcribe` 等。其他支持 MCP 的客户端直接使用原始工具名。

## 安装

需要：Python 3.11+（实测 3.13）、Node.js 18+、系统可执行的 `ffmpeg` / `ffprobe`，首次识别时联网下载 FunASR/ModelScope 模型（约 1GB，缓存后可离线）。

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate   Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
# 如没有可用 PyTorch，按官方方式先安装；CPU 可用：
pip install torch --index-url https://download.pytorch.org/whl/cpu
# 可选：pip install torchaudio==匹配你的torch版本
# FunASR 的 fbank 后端：requirements 已带 kaldi-native-fbank
python server.py   # stdio MCP server；不需要手动启动服务时由 MCP client 启动
```

在 DSH 中可参考 `examples/dsh-mcp-client.patch.yml` 通过 `@deepseek-ai/dsh-mcp-client` 接入；其他 MCP 客户端把 command 指向上面的 Python、args 指向本仓库 `server.py` 即可。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `VIDEO_TOOLS_PYTHON` | 启动 server 的 Python | 调 FunASR worker 的解释器 |
| `VIDEO_TOOLS_NODE` | PATH 中的 `node` | 运行内部桥接模块 |
| `VIDEO_ASR_OUTPUT_ROOT` | `~/video-tools-output/asr` | 每个 job 的产出目录 |
| `VIDEO_TOOLS_MODEL_CACHE` | `~/.cache/video-tools-models` | FunASR/ModelScope 模型缓存 |
| `VIDEO_TOOLS_COOKIES` | 无 | 可选 cookies.txt 绝对路径，供需要登录的 B站/抖音链接 |
| `VIDEO_TOOLS_FFMPEG` / `VIDEO_TOOLS_FFPROBE` | `ffmpeg`/`ffprobe` | 可执行文件覆盖 |

## 输出目录

`<root>/<jobId>/`：

- `raw.json` `raw.srt` `raw.txt`：ASR 原稿与时间戳
- `corrected.json` `corrected.srt` `corrected.txt`：复核稿
- `review.json`：每轮修改历史、理由、复核说明
- `delivery_audit.json`：finalize 后的多写/错写/漏写审校记录、unresolved、哈希
- `source.*`：链接下载的原始媒体；`source.info.json` 为 yt-dlp 元数据

## 验证与边界

已在 Windows 11 + RTX 4070 Ti 主机验证 MCP stdio 握手/工具发现/instructions，与 [mcp 2.x](https://pypi.org/project/mcp/) Python SDK 客户端互通（协商协议 2025-11-25）。B 站公开视频 `BV1mMxY6TEnH`（129s）实测：FunASR 输出 43 句；Agent 按标题/简介/上下文修改了 7 处高置信术语（`Krea 2`、`Raw`、`Turbo`、`LoRA`、`ComfyUI`、`FP8`、`Anima`），原稿保留，写入了 audited 审校记录并列出待核项。

**准确率没有吹成产品级**：FunASR 原稿会出现专名误识别、背景歌声幻听、漏句；本项目提升的是流程留痕与纠错纪律，不是 100% 纠错。没有金标准语料 benchmark；音乐重的片段、未实测的抖音链接可能失败，需要听核/重跑 ASR。

## 隐私与许可

- 本地处理；只对链接下载和首次模型下载联网。转写与审校文件留在本机。
- 本仓库代码 MIT。FunASR、ModelScope、PyTorch、yt-dlp、FFmpeg 等第三方组件有各自许可；未分发模型权重。请仅转写你有权处理的视频/音频。
- 这是一份由个人项目抽取、清理硬编码路径后的开源实现；DSH 配置示例仅为接入参考。
