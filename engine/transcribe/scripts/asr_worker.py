# -*- coding: utf-8 -*-
"""Local video/URL -> 16k mono -> FunASR paraformer-zh raw transcript.
No daemon: this script runs only when called and exits.
Stdout is exactly one JSON result. Progress/logs go to stderr.
"""
import argparse, contextlib, datetime, json, os, re, subprocess, sys, time
from pathlib import Path

FFMPEG = os.environ.get("VIDEO_TOOLS_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("VIDEO_TOOLS_FFPROBE", "ffprobe")
DEFAULT_MODELS = os.path.join(os.path.expanduser("~"), ".cache", "video-tools-models")
MEDIA_SKIP = (".info.json", ".srt", ".vtt", ".ass", ".description", ".json", ".part", ".ytdl", ".jpg", ".jpeg", ".webp", ".png")


def log(*a):
    print("[video-asr]", *a, file=sys.stderr, flush=True)


def run_cmd(args, timeout=900):
    p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def pick_url(text):
    s = text.strip()
    m = re.search(r"https?://[^\s，。；;）)< >\"']+", s)
    if m:
        return m.group(0)
    m = re.search(r"\b(BV[0-9A-Za-z]{10})\b", s)
    if m:
        return "https://www.bilibili.com/video/" + m.group(1)
    return None


def probe_duration(path):
    rc, out, err = run_cmd([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)], timeout=60)
    if rc != 0:
        raise RuntimeError("ffprobe failed: " + err[-500:])
    return round(float(json.loads(out)["format"]["duration"]), 3)


def resolve_target(target, job_dir):
    """Returns (video_path, metadata)."""
    text = target.strip()
    if not text:
        raise ValueError("target 不能为空")
    url = pick_url(text)
    meta = {"target": text, "input_kind": "url" if url else "local"}
    if url:
        outtmpl = os.path.join(job_dir, "source.%(ext)s")
        cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist", "--no-progress", "--newline", "--retries", "3", "--fragment-retries", "3", "--merge-output-format", "mp4", "-f", "bv*+ba/b", "--write-info-json", "--no-clean", "-o", outtmpl]
        cookies = os.environ.get("VIDEO_TOOLS_COOKIES")
        if cookies and os.path.isfile(cookies):
            cmd += ["--cookies", cookies]
        cmd.append(url)
        log("downloading", url)
        t0 = time.time()
        rc, out, err = run_cmd(cmd, timeout=1800)
        if rc != 0:
            tail = (err + "\n" + out)[-2500:]
            raise RuntimeError("yt-dlp download failed (B站/抖音链接可能需要登录 Cookie 或链接失效): " + tail)
        candidates = []
        for p in Path(job_dir).iterdir():
            if p.is_file() and p.name.startswith("source.") and not p.name.lower().endswith(MEDIA_SKIP) and not p.name.endswith(".part"):
                candidates.append(p)
        if not candidates:
            raise RuntimeError("yt-dlp finished but no media file found")
        media = max(candidates, key=lambda p: p.stat().st_size)
        meta.update({"webpage_url": url, "downloaded_path": str(media), "download_seconds": round(time.time() - t0, 1)})
        info_files = list(Path(job_dir).glob("source*.info.json"))
        if info_files:
            try:
                inf = json.loads(info_files[0].read_text(encoding="utf-8"))
                meta.update({k: inf.get(k) for k in ("title", "uploader", "description", "extractor_key", "duration", "webpage_url") if inf.get(k) is not None})
            except Exception as e:
                log("info json read failed", repr(e))
        return media, meta
    p = Path(text.strip('"').strip("'")).expanduser()
    if not p.is_absolute():
        raise ValueError("本地视频请传绝对路径: " + text)
    if not p.is_file():
        raise FileNotFoundError("本地视频不存在: " + str(p))
    meta.update({"local_path": str(p), "title": p.stem})
    return p, meta


def srt_ts(t):
    ms = int(round(float(t) * 1000))
    h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_outputs(job_dir, raw):
    segs = raw["segments"]
    (Path(job_dir) / "raw.json").write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    (Path(job_dir) / "raw.txt").write_text("\n".join(s["text"] for s in segs) + "\n", encoding="utf-8")
    blocks = []
    for i, s in enumerate(segs, 1):
        blocks.append(f"{i}\n{srt_ts(s['start'])} --> {srt_ts(s['end'])}\n{s['text']}\n")
    (Path(job_dir) / "raw.srt").write_text("\n".join(blocks), encoding="utf-8")


def transcribe(audio_path, hotwords=""):
    with contextlib.redirect_stdout(sys.stderr):
        import setuptools  # Python 3.13: FunASR auto-registration still imports distutils
        from funasr import AutoModel
        log("loading model paraformer-zh + fsmn-vad + ct-punc on CPU (first run downloads models)")
        t0 = time.time()
        model = AutoModel(model="paraformer-zh", vad_model="fsmn-vad", punc_model="ct-punc", device="cpu", disable_update=True)
        log("model loaded in %.1fs; transcribing" % (time.time() - t0))
        kwargs = {"input": str(audio_path), "batch_size_s": 300, "sentence_timestamp": True}
        if hotwords.strip():
            kwargs["hotword"] = hotwords.strip()
        result = model.generate(**kwargs)
    segs = []
    joined = []
    for item in result or []:
        txt = (item.get("text") or "").strip()
        if txt:
            joined.append(txt)
        for s in item.get("sentence_info") or []:
            st = (s.get("text") or "").strip()
            if not st:
                continue
            segs.append({"start": round(float(s.get("start", 0)) / 1000.0, 3), "end": round(float(s.get("end", 0)) / 1000.0, 3), "text": st})
    if not segs and joined:
        segs = [{"start": 0.0, "end": 0.0, "text": "".join(joined)}]
    for i, s in enumerate(segs, 1):
        s["id"] = f"s{i:04d}"
    return "".join(joined), segs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", required=True)
    ap.add_argument("--job", required=True)
    ap.add_argument("--hotwords", default="")
    ap.add_argument("--job-id", required=True)
    a = ap.parse_args()
    job_dir = Path(a.job)
    job_dir.mkdir(parents=True, exist_ok=True)
    models_dir = os.environ.get("VIDEO_TOOLS_MODEL_CACHE", DEFAULT_MODELS)
    os.makedirs(models_dir, exist_ok=True)
    os.environ.setdefault("MODELSCOPE_CACHE", models_dir)
    os.environ.setdefault("HF_HOME", os.path.join(models_dir, "hf"))
    t0 = time.time()
    try:
        media, meta = resolve_target(a.target, job_dir)
        duration = probe_duration(media)
        wav = job_dir / "audio_16k.wav"
        log("extracting 16k mono wav from", media)
        rc, out, err = run_cmd([FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(media), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)], timeout=1200)
        if rc != 0 or not wav.exists() or wav.stat().st_size < 100:
            raise RuntimeError("ffmpeg audio extraction failed: " + err[-1500:])
        import soundfile as sf
        audio, sr = sf.read(str(wav), dtype="float32", always_2d=False)
        if getattr(audio, "ndim", 1) > 1:
            audio = audio.mean(axis=1)
        log("audio duration %.1fs sr %s" % (len(audio) / sr, sr))
        raw = {"schema_version": 1, "job_id": a.job_id, "created_at": datetime.datetime.now().isoformat(timespec="seconds"), "source": meta, "duration": duration, "engine": "FunASR paraformer-zh + fsmn-vad + ct-punc", "device": "cpu", "hotwords": a.hotwords, "segments": []}
        text, segs = transcribe(wav, a.hotwords)
        raw["segments"] = segs
        raw["text"] = text
        raw["elapsed_seconds"] = round(time.time() - t0, 1)
        raw["media_path"] = str(media)
        write_outputs(job_dir, raw)
        try:
            wav.unlink()
        except Exception:
            pass
        out = {"ok": True, "jobId": a.job_id, "jobDir": str(job_dir), "title": meta.get("title") or Path(str(media)).stem, "duration": duration, "segmentCount": len(segs), "elapsedSeconds": raw["elapsed_seconds"], "engine": raw["engine"], "files": {"raw_json": str(job_dir / "raw.json"), "raw_srt": str(job_dir / "raw.srt"), "raw_txt": str(job_dir / "raw.txt")}}
        print(json.dumps(out, ensure_ascii=False))
    except Exception as e:
        log("FAILED", repr(e))
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
