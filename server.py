# -*- coding: utf-8 -*-
"""MCP stdio server: video/URL ASR transcription + Agent proofreading + delivery audit."""
from __future__ import annotations
import datetime, hashlib, json, os, re, shutil, subprocess, sys
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

HERE = Path(__file__).resolve().parent
BRIDGE = HERE / "mcp_bridge.mjs"
NODE = os.environ.get("VIDEO_TOOLS_NODE") or shutil.which("node") or "node"
OUTPUT_ROOT = Path(os.environ.get("VIDEO_ASR_OUTPUT_ROOT") or (Path.home() / "video-tools-output" / "asr"))
SKILL_PATH = HERE / "SKILL.md"
INSTRUCTIONS = SKILL_PATH.read_text(encoding="utf-8") if SKILL_PATH.exists() else ""
mcp = MCPServer(name="video_asr", version="2.0.0", instructions=INSTRUCTIONS)


def _bridge(tool: str, args: dict[str, Any], timeout: int = 2450) -> dict[str, Any]:
    env = dict(os.environ)
    env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
    env.setdefault("VIDEO_TOOLS_PYTHON", str(Path(sys.executable)))
    env.setdefault("VIDEO_TOOLS_MODEL_CACHE", str(Path.home() / ".cache" / "video-tools-models"))
    env.setdefault("VIDEO_ASR_OUTPUT_ROOT", str(OUTPUT_ROOT))
    p = subprocess.run([NODE, str(BRIDGE), "engine/transcribe/index.js", tool], input=json.dumps(args, ensure_ascii=False).encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=env)
    if p.returncode != 0:
        msg = p.stderr.decode("utf-8", "replace")[-3000:] or p.stdout.decode("utf-8", "replace")[-1500:]
        raise RuntimeError(msg.strip() or f"bridge exit {p.returncode}")
    try:
        return json.loads(p.stdout.decode("utf-8", "replace"))
    except Exception as e:
        raise RuntimeError("bridge returned invalid JSON: " + p.stdout.decode("utf-8", "replace")[-1000:]) from e


@mcp.tool(name="transcribe", description="把本地视频/音频绝对路径或链接（优先抖音、哔哩哔哩；也接受完整视频URL或B站BV号）下载并转成带时间戳的原始文字。仅在调用时运行一次 FunASR paraformer-zh（CPU，VAD+标点），返回 jobId、原稿路径和逐句原稿。返回后必须按服务器 SKILL 指令主动复核，而不是把原稿直接交付。")
def transcribe(target: str, hotwords: str = "") -> str:
    return _bridge("video_asr_transcribe", {"target": target, **({"hotwords": hotwords} if hotwords else {})})["text"]


@mcp.tool(name="read", description="分段读取转写任务。默认读复核后的版本；reviewed=false 时读未改原文。start 是起始句序号（1 开始）。")
def read(jobId: str, reviewed: bool = True, start: int = 1) -> str:
    args: dict[str, Any] = {"jobId": jobId, "reviewed": reviewed, "start": start}
    return _bridge("video_asr_read", args)["text"]


@mcp.tool(name="apply_corrections", description="Agent 读完原稿后按句 id 提交纠错（同音字、专名、断句）。插件逐条校验并写 corrected.json/.srt/.txt、review.json；原文保留、时间戳不改。无错也要传空 corrections 与 notes。修改必须依据上下文/标题/词表/OCR，不能润色普通口语或凭想象补句。")
def apply_corrections(jobId: str, corrections: list[dict[str, Any]] | None = None, notes: str = "") -> str:
    payload: dict[str, Any] = {"jobId": jobId, "corrections": corrections if corrections is not None else []}
    if notes: payload["notes"] = notes
    return _bridge("video_asr_apply_corrections", payload)["text"]


@mcp.tool(name="finalize_review", description="交付前审校记录。必须在 corrected 复核稿上通读检查『多写/错写/漏写』三类潜在问题后调用。三个 *_check 字段必须填写实际查了什么、依据什么、结果如何（不能只写已检查）；未解决项放 unresolved，不得写成已确认。成功才把任务标为 audited。")
def finalize_review(jobId: str, extra_check: str, typo_check: str, omission_check: str, unresolved: list[str] | None = None) -> str:
    if not isinstance(jobId, str) or not re.fullmatch(r"[A-Za-z0-9_-]{4,80}", jobId):
        raise ValueError("jobId 格式不对")
    checks = {"多写/重复/背景歌声幻听检查": extra_check, "错写/术语/同音字检查": typo_check, "漏写/时间空洞/缺失风险检查": omission_check}
    for k, v in checks.items():
        if not isinstance(v, str) or not v.strip(): raise ValueError(f"{k} 必须填写实际复核依据与结果")
    d = OUTPUT_ROOT / jobId
    rp, cp = d / "review.json", d / "corrected.json"
    if not rp.is_file() or not cp.is_file(): raise RuntimeError("任务尚未完成 Agent 逐句复核（缺少 review.json / corrected.json），先调用 apply_corrections")
    review = json.loads(rp.read_text(encoding="utf-8"))
    if review.get("status") != "reviewed": raise RuntimeError("任务尚未标记 reviewed，不能 finalize")
    aud = {"schema_version": 1, "jobId": jobId, "status": "audited", "audited_at": datetime.datetime.now().isoformat(timespec="seconds"), "checks": {k: v.strip() for k, v in checks.items()}, "unresolved": [str(x).strip() for x in (unresolved or []) if str(x).strip()], "corrected_sha256": hashlib.sha256(cp.read_bytes()).hexdigest(), "files": {"raw_json": str(d / "raw.json"), "corrected_json": str(cp), "corrected_srt": str(d / "corrected.srt"), "corrected_txt": str(d / "corrected.txt"), "review_json": str(rp), "delivery_audit": str(d / "delivery_audit.json")}}
    (d / "delivery_audit.json").write_text(json.dumps(aud, ensure_ascii=False, indent=2), encoding="utf-8")
    return "交付前审校已记录 · jobId %s · status=audited\n多写检查：%s\n错写检查：%s\n漏写检查：%s\n未解决/待核：%s\n审校文件：%s\n交付件：%s / %s" % (jobId, audit_text := aud["checks"]["多写/重复/背景歌声幻听检查"], aud["checks"]["错写/术语/同音字检查"], aud["checks"]["漏写/时间空洞/缺失风险检查"], "；".join(aud["unresolved"]) or "（无）", aud["files"]["delivery_audit"], aud["files"]["corrected_srt"], aud["files"]["corrected_json"])


if __name__ == "__main__":
    mcp.run("stdio")
