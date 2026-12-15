"""Obtain time-coded text for explicitly selected public Bilibili videos."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
HOME = Path(os.environ.get("THIRD_BRAIN_BILI_HOME", ROOT / "仅本机" / "bilibili"))
DEFAULT_MODEL = Path(r"D:\55555\Sol-Second-Brain\B站收藏库\.local\models\models--mobiuslabsgmbh--faster-whisper-large-v3-turbo")
BVID = re.compile(r"BV[A-Za-z0-9]{10}")
API = "https://api.bilibili.com"
VIDEO = "https://www.bilibili.com/video/"
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com/"}
SRT_TIME = re.compile(
    r"(?P<start>\d{2,}:\d{2}:\d{2}[,.]\d{3})\s+-->\s+(?P<end>\d{2,}:\d{2}:\d{2}[,.]\d{3})(?:\s+.*)?"
)


@contextmanager
def local_lock(path):
    """Release the lock with the process, including after an interrupted worker."""
    with path.open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def model_dir(root):
    refs = root / "refs" / "main"
    if (root / "model.bin").is_file():
        return root
    if refs.is_file():
        snapshot = root / "snapshots" / refs.read_text(encoding="utf8").strip()
        if (snapshot / "model.bin").is_file():
            return snapshot
    raise FileNotFoundError("本机 Whisper 模型不存在")


def get_bytes(url):
    with urlopen(Request(url, headers=HEADERS), timeout=25) as response:
        return response.read()


class PlatformError(ValueError):
    def __init__(self, code, path):
        self.code = code
        super().__init__(f"B站返回 {code}，无法读取 {path}")


def endpoint(path, **params):
    obj = json.loads(get_bytes(API + path + "?" + urlencode(params)))
    if obj.get("code") != 0 or not isinstance(obj.get("data"), dict):
        raise PlatformError(obj.get("code"), path)
    return obj["data"]


def get_view(bvid):
    view = endpoint("/x/web-interface/view", bvid=bvid)
    if view.get("bvid") != bvid or not view.get("pages"):
        raise ValueError("视频或分P信息不可用")
    return view


def validate_segments(rows, duration):
    if not rows:
        raise ValueError("字幕没有可用文字")
    previous = -1
    for segment in rows:
        start, end = segment["start"], segment["end"]
        if (not math.isfinite(start) or not math.isfinite(end)
                or not 0 <= start < end <= duration + 2 or start < previous
                or not isinstance(segment["text"], str) or not segment["text"].strip()):
            raise ValueError("分段时间戳或文本无效")
        previous = start


def source_url(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("来源地址必须为可公开访问的 HTTPS URL")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def official_subtitles(bvid, page, *, permitted=True):
    data = endpoint("/x/player/v2", bvid=bvid, cid=page["cid"])
    captions = (data.get("subtitle") or {}).get("subtitles") or []
    tracks = [track for track in captions if track.get("subtitle_url")]
    if not tracks:
        return None
    def platform_generated(track):
        return str(track.get("lan", "")).startswith("ai-")

    tracks.sort(key=lambda track: (platform_generated(track), "zh" not in str(track.get("lan", ""))))
    if not permitted:
        return {"permission_required": True}
    track = tracks[0]
    url = str(track["subtitle_url"])
    if url.startswith("//"):
        url = "https:" + url
    clean_url = source_url(url)
    hostname = urlsplit(clean_url).hostname
    if not hostname.endswith((".bilivideo.com", ".hdslb.com", ".bilibili.com")):
        raise ValueError("字幕地址不在哔哩哔哩媒体域名下")
    raw = get_bytes(url)
    rows = sorted([
        {"start": float(row["from"]), "end": float(row["to"]), "text": row["content"].strip()}
        for row in json.loads(raw).get("body", []) if row.get("content", "").strip()
    ], key=lambda row: row["start"])
    validate_segments(rows, int(page["duration"]))
    return {
        "method": "official_subtitle",
        "language": track.get("lan"),
        "subtitle_origin": "platform_generated" if platform_generated(track) else "public_caption_track",
        "segments": rows,
        "subtitle_sha256": hashlib.sha256(raw).hexdigest(),
        "text_source_url": clean_url,
    }


def srt_seconds(timestamp):
    hours, minutes, seconds = timestamp.replace(",", ".").split(":")
    return round(int(hours) * 3600 + int(minutes) * 60 + float(seconds), 3)


def imported_subtitles(path, url, page, language):
    raw = path.read_bytes()
    content = raw.decode("utf-8-sig")
    rows = []
    for block in re.split(r"\n\s*\n", content.replace("\r\n", "\n").strip()):
        lines = block.strip().splitlines()
        if lines and lines[0].strip().isdigit():
            lines = lines[1:]
        match = SRT_TIME.fullmatch(lines[0].strip()) if lines else None
        if not match or len(lines) < 2:
            raise ValueError(f"SRT 存在无法解析的分段（P{page['page']}）")
        rows.append({"start": srt_seconds(match["start"]), "end": srt_seconds(match["end"]),
                     "text": "\n".join(lines[1:]).strip()})
    rows.sort(key=lambda row: row["start"])
    validate_segments(rows, int(page["duration"]))
    return {
        "method": "public_srt_import",
        "language": language,
        "segments": rows,
        "subtitle_sha256": hashlib.sha256(raw).hexdigest(),
        "text_source_url": source_url(url),
    }


def audio_text(bvid, page, model, scratch, local_audio=None):
    import av
    import numpy as np

    number = int(page["page"])
    with tempfile.TemporaryDirectory(prefix="bili-audio-", dir=scratch) as audio_folder:
        template = str(Path(audio_folder) / "audio.%(ext)s")
        if local_audio is None:
            subprocess.run([sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist",
                            "--quiet", "--retries", "0", "--fragment-retries", "0",
                            "-f", "bestaudio", "-o", template, "--",
                            f"{VIDEO}{bvid}/?p={number}"],
                           check=True, timeout=1200, stdin=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            audio = next((path for path in Path(audio_folder).glob("audio.*")
                          if path.suffix in {".m4a", ".mp4", ".webm", ".opus", ".aac", ".mp3"}), None)
        else:
            audio = local_audio
        if audio is None:
            raise ValueError(f"P{number} 缺少公开可读音频")
        with audio.open("rb") as stream:
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
        with av.open(str(audio), mode="r") as container:
            resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
            frames = [converted.to_ndarray().ravel() for frame in container.decode(audio=0)
                      for converted in resampler.resample(frame)]
            frames.extend(converted.to_ndarray().ravel() for converted in resampler.resample(None))
    if not frames:
        raise ValueError(f"P{number} 音频解码结果为空")
    samples = np.concatenate(frames).astype(np.float32) / 32768
    expected = int(page["duration"])
    duration = len(samples) / 16000
    if abs(duration - expected) > max(3, expected * 0.005):
        raise ValueError(f"P{number} 音频时长与平台不符")
    segments, info = model.transcribe(samples, beam_size=2, vad_filter=True,
                                       condition_on_previous_text=False)
    rows = [{"start": round(seg.start, 3), "end": round(seg.end, 3), "text": seg.text.strip(),
             "avg_logprob": seg.avg_logprob, "no_speech_prob": seg.no_speech_prob}
            for seg in segments if seg.text.strip()]
    validate_segments(rows, duration)
    return {
        "method": "local_asr",
        "language": info.language,
        "segments": rows,
        "audio_duration_seconds": round(duration, 3),
        "audio_sha256": sha,
    }


def decode_window(audio, begin, end):
    """Decode a bounded PCM interval without retaining earlier audio."""
    import av
    import numpy as np

    samples = []
    cursor = 0
    with av.open(str(audio), mode="r") as container:
        resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)

        def collect(frames):
            nonlocal cursor
            for frame in frames:
                next_sample = cursor + frame.samples
                if next_sample > begin and cursor < end:
                    data = frame.to_ndarray().ravel()
                    samples.append(data[max(0, begin - cursor):min(frame.samples, end - cursor)])
                cursor = next_sample

        for frame in container.decode(audio=0):
            collect(resampler.resample(frame))
            if cursor >= end:
                break
        if cursor < end:
            collect(resampler.resample(None))
    if not samples:
        return np.empty(0, dtype=np.float32)
    return np.concatenate(samples).astype(np.float32) / 32768


def scheduled_audio_text(bvid, page, model, model_path, audio, audio_hash, budget):
    rate = 16000
    duration = int(page["duration"])
    model_file = (model_path / "model.bin").stat()
    identity = f"cpu-int8-vad-beam2-v1:{model_path.name}:{model_file.st_size}:{model_file.st_mtime_ns}"
    key = hashlib.sha256(f"{audio_hash}:{identity}:{duration}".encode()).hexdigest()[:24]
    checkpoint = HOME / "working" / "asr-checkpoints" / f"{bvid}-{page['cid']}-{key}.json"
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    state = (json.loads(checkpoint.read_bytes()) if checkpoint.is_file()
             else {"offset": 0, "segments": [], "languages": []})
    offset = state["offset"]
    spent = 0
    while offset < duration and spent < min(120, budget):
        seconds = min(60, duration - offset, min(120, budget) - spent)
        stop = offset + seconds
        samples = decode_window(audio, offset * rate, stop * rate)
        if len(samples) < seconds * rate:
            if stop == duration and len(samples) >= max(0, seconds - 2) * rate:
                pass
            else:
                raise ValueError("已授权本机音频与分 P 时长不符")
        if len(samples):
            segments, info = model.transcribe(samples, beam_size=2, vad_filter=True,
                                               condition_on_previous_text=False)
            for seg in segments:
                start = round(offset + seg.start, 3)
                end = min(stop, round(offset + seg.end, 3))
                if seg.text.strip() and start < end:
                    state["segments"].append({"start": start, "end": end, "text": seg.text.strip(),
                                              "avg_logprob": seg.avg_logprob,
                                              "no_speech_prob": seg.no_speech_prob})
            state["languages"].append(info.language)
        spent += seconds
        offset = stop
        state["offset"] = offset
        save_transcript(checkpoint, state)
    if offset < duration:
        return None, spent
    rows = state["segments"]
    validate_segments(rows, duration)
    languages = set(state["languages"]) - {None}
    return {"method": "local_asr", "language": next(iter(languages)) if len(languages) == 1 else None,
            "segments": rows, "audio_duration_seconds": duration, "audio_sha256": audio_hash,
            "asr_windows": "60s_checkpointed_unreviewed"}, spent


def save_transcript(target, result):
    with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, prefix=target.stem + "-",
                                     suffix=".tmp", encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def existing_parts(target, bvid, pages):
    if not target.exists():
        return {}
    prior = json.loads(target.read_text(encoding="utf-8"))
    if prior.get("schema_version") != 1 or prior.get("bvid") != bvid:
        raise ValueError("本机已有转写的格式或视频 ID 不匹配")
    parts = {}
    for part in prior["parts"]:
        latest = pages.get(part["page"])
        if latest and latest["cid"] == part["cid"] and latest["duration"] == part["duration_seconds"]:
            validate_segments(part["segments"], part.get("audio_duration_seconds", part["duration_seconds"]))
            parts[part["page"]] = {"review_status": "unreviewed", **part}
    return parts


def transcribe(bvid, model_root, selected=None, imported=None, language=None, captions_only=False,
               *, scheduled=False, audio_seconds=0, cpu_threads=2, cursor=""):
    view = get_view(bvid)
    pages = {int(page["page"]): page for page in view["pages"]}
    if scheduled and sum(int(page["duration"]) for page in pages.values()) <= 300:
        return {"status": "excluded_duration", "audio_seconds": 0}
    if len(pages) != len(view["pages"]) or len({page["cid"] for page in pages.values()}) != len(pages):
        raise ValueError("视频分 P 身份重复")
    chosen = sorted(set(selected or pages))
    audio_used = 0
    missing = []
    permission_needed = []
    asr_in_progress = []
    permissions = HOME / "asr-authorizations.json"
    approvals = json.loads(permissions.read_bytes()) if scheduled and permissions.is_file() else {}
    source_published_at = (datetime.fromtimestamp(view["pubdate"], timezone.utc).isoformat()
                           if type(view.get("pubdate")) is int and view["pubdate"] > 0 else None)
    imported = imported or {}
    if set(chosen) - pages.keys() or imported.keys() - set(chosen):
        raise ValueError("指定分P不存在，或 SRT 分P不在本次选择范围内")
    target = HOME / "transcripts" / (bvid + ".json")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.with_suffix(".lock").is_dir():
        raise ValueError("存在旧版转写进程锁；需先核对旧进程状态")
    with local_lock(target.with_suffix(".lck")):
        parts = existing_parts(target, bvid, pages)
        model = None
        model_path = None
        next_cursor = ""
        if scheduled and selected is None:
            layout = hashlib.sha256(json.dumps([(n,pages[n]["cid"],pages[n]["duration"])
                                                 for n in chosen]).encode()).hexdigest()
            previous, _, offset = cursor.partition(":")
            start = int(offset) if previous==layout and offset.isdigit() else 0
            if start >= len(chosen):
                start = 0
            pending = [i for i in range(start,len(chosen)) if chosen[i] not in parts]
            if len(pending)>4:
                next_cursor = f"{layout}:{pending[4]}"
            chosen = [chosen[i] for i in pending[:4]]
        for number in chosen:
            if number in parts and number not in imported:
                continue
            page = pages[number]
            if number in imported:
                path, url = imported[number]
                text = imported_subtitles(path, url, page, language)
            else:
                entry = approvals.get(f"{bvid}:{page['cid']}", {})
                permitted = not scheduled or bool(entry.get("caption_permission_basis"))
                if scheduled:
                    time.sleep(1.6)
                text = official_subtitles(bvid, page, permitted=permitted)
                if text and text.get("permission_required"):
                    permission_needed.append(number)
                    text = None
            if text is None:
                local_audio = None
                if scheduled:
                    if entry:
                        name = entry.get("file")
                        audio_directory = HOME / "audio"
                        if (isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", name)
                                and name not in {".", ".."} and entry.get("permission_basis")
                                and audio_seconds > audio_used):
                            path = audio_directory / name
                            if path.is_file() and path.resolve().parent == audio_directory.resolve():
                                with path.open("rb") as stream:
                                    if hashlib.file_digest(stream, "sha256").hexdigest() == entry.get("sha256"):
                                        local_audio = path
                    if local_audio is None:
                        missing.append(number)
                        continue
                elif captions_only:
                    raise ValueError(f"P{number} 没有可访问的平台字幕")
                if not scheduled:
                    print(f"{bvid} P{number}: 开始处理公开音轨", flush=True)
                if model is None:
                    from faster_whisper import WhisperModel

                    model_path = model_dir(model_root)
                    model = WhisperModel(str(model_path), device="cpu", compute_type="int8",
                                         cpu_threads=cpu_threads, num_workers=1, local_files_only=True)
                if scheduled:
                    text, seconds = scheduled_audio_text(bvid, page, model, model_path, local_audio,
                                                         entry["sha256"], audio_seconds - audio_used)
                    audio_used += seconds
                    if text is None:
                        asr_in_progress.append(number)
                        continue
                else:
                    text = audio_text(bvid, page, model, HOME)
            parts[number] = {
                "page": number,
                "cid": page["cid"],
                "title": page["part"],
                "duration_seconds": int(page["duration"]),
                "review_status": "unreviewed",
                **text,
            }
            complete = set(parts) == set(pages)
            if complete and all(part["method"] == "local_asr" for part in parts.values()):
                completeness = "all_audio_processed_asr_unreviewed"
            elif complete:
                completeness = "all_parts_text_available_unreviewed"
            else:
                completeness = "selected_parts_text_available_unreviewed"
            save_transcript(target, {
                "schema_version": 1,
                "bvid": bvid,
                "url": f"{VIDEO}{bvid}/",
                "title": view["title"],
                "author": view["owner"]["name"],
                "retrieved_at": datetime.now(timezone.utc).isoformat(),
                "completeness": completeness,
                "part_count": len(pages),
                "expected_parts": [{"page": n, "cid": pages[n]["cid"], "duration_seconds": int(pages[n]["duration"])}
                                   for n in sorted(pages)],
                "parts": [parts[key] for key in sorted(parts)],
            })
            if not scheduled:
                print(f"{bvid} P{number}: {text['method']}，{len(text['segments'])} 段，待核查", flush=True)
        if scheduled:
            return {"status": "transcribed" if len(parts) == len(pages) else
                    "asr_in_progress" if asr_in_progress else
                    "pages_deferred" if next_cursor else
                    "permission_required" if permission_needed else "missing_parts",
                    "next_cursor": next_cursor if not asr_in_progress else cursor,
                    "parts_expected": len(pages), "parts_available": len(parts),
                    "missing_pages": missing, "permission_needed_pages": permission_needed,
                    "asr_in_progress_pages": asr_in_progress,
                    "source_published_at": source_published_at, "audio_seconds": audio_used}
        print(f"{bvid}: 本机有 {len(parts)}/{len(pages)} 个分P的文本")


def page_options(items, label):
    result = {}
    for option in items:
        number, separator, value = option.partition("=")
        if not separator or not number.isdecimal() or int(number) < 1 or not value or int(number) in result:
            raise ValueError(f"{label} 需按 分P编号=值 格式提供，每个分P仅一次")
        result[int(number)] = value
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bvid")
    parser.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--scheduled", action="store_true", help="后台模式只转写经过许可登记的本机音频")
    parser.add_argument("--audio-seconds", type=int, default=0)
    parser.add_argument("--cursor", default="")
    parser.add_argument("--cpu-threads", type=int, default=2)
    parser.add_argument("--part", type=int, action="append", help="指定分P，可重复。默认检查所有分P")
    parser.add_argument("--captions-only", action="store_true", help="缺少字幕时停止，关闭音频转写")
    parser.add_argument("--srt", action="append", default=[], help="导入公开 SRT，格式为 分P编号=文件路径")
    parser.add_argument("--srt-url", action="append", default=[], help="公开 SRT 来源，格式为 分P编号=HTTPS地址")
    parser.add_argument("--language", help="可选的导入字幕语言，例如 zh")
    args = parser.parse_args()
    if not BVID.fullmatch(args.bvid):
        parser.error("BV 号格式错误")
    try:
        paths = page_options(args.srt, "--srt")
        urls = page_options(args.srt_url, "--srt-url")
        if paths.keys() != urls.keys():
            raise ValueError("每份导入字幕必须提供来源地址")
        imported = {page: (Path(path), urls[page]) for page, path in paths.items()}
        selected = args.part or list(imported) or None
        if args.audio_seconds < 0 or not 1 <= args.cpu_threads <= 8:
            raise ValueError("后台资源预算无效")
        result = transcribe(args.bvid, args.model_dir, selected, imported, args.language, args.captions_only,
                            scheduled=args.scheduled, audio_seconds=args.audio_seconds, cpu_threads=args.cpu_threads, cursor=args.cursor)
        if result is not None:
            print(json.dumps(result))
    except (PlatformError, HTTPError) as error:
        if args.scheduled:
            print(json.dumps({"status": "platform_error", "failure_code": error.code, "audio_seconds": 0}))
        parser.exit(1, f"{args.bvid}: {error}\n")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{args.bvid}: {error}\n")


if __name__ == "__main__":
    main()
