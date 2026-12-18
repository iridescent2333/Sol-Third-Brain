"""Run the existing Windows noon task without a console, browser or inference service."""
import argparse
import re
from collections import Counter
import ctypes
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4

from bili_collect import ACCOUNTS, BVID, HOME, ROOT, serialize, write_atomic
from bili_daily_queue import favorite_time
from bili_transcribe import local_lock, validate_segments
from knowledge import RELEASE, stable_id

CN = timezone(timedelta(hours=8))
BOQI = ACCOUNTS[1]
VERSION = "bili-noon-2"
RATE_LIMITS = {403, 412, 429, -352, -412}
COMPLETE = {"all_audio_processed_asr_unreviewed", "all_parts_text_available_unreviewed"}
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)


def read(path, fallback=None):
    return json.loads(path.read_bytes()) if path.is_file() else fallback


def save(path, value):
    write_atomic(path, [serialize(value)])


def now():
    return datetime.now(CN)


def published_sources(manifest):
    sources = {}
    for group in manifest["files"]:
        if group["group"] != "来源":
            continue
        for raw in (RELEASE / group["file"]).read_bytes().splitlines():
            row = json.loads(raw)
            url = urlsplit(row["provenance"].get("url") or "")
            segments = url.path.strip("/").split("/")
            if url.hostname in {"www.bilibili.com", "bilibili.com"} and segments[0] == "video":
                if len(segments) > 1 and BVID.fullmatch(segments[1]):
                    sources[segments[1]] = row["id"]
    return sources


def load_queue():
    state = read(HOME / "daily-queue.json", {})
    version = state.get("schema_version")
    if version == 2:
        return state
    if version not in {None, 1}:
        raise ValueError("unsupported queue version")
    return {"schema_version": 2, "baseline_at": state.get("baseline_at") or now().isoformat(),
            "legacy": state, "queue": {}, "last_lane": "new", "last_finished_date": None}


def save_queue(state):
    for delay in (2, 5, None):
        try:
            save(HOME / "daily-queue.json", state)
            return
        except PermissionError as error:
            if delay is None or getattr(error, "winerror", None) not in (5, 32):
                raise
            time.sleep(delay)


def failed_snapshot(run):
    run.update(remaining_queue=None,pending_review=None,queue_states=None,queue_read="unavailable")
    try:
        state=read(HOME / "daily-queue.json")
        counts=Counter(item["status"] for item in state["queue"].values())
        run.update(queue_states=dict(counts),queue_read="last_saved",
                   pending_review=counts["pending_semantic_review"],
                   remaining_queue=sum(counts[key] for key in ("queued","retry","blocked","fetching","quarantined")))
    except (OSError,ValueError,TypeError,KeyError,AttributeError):
        pass


def candidates():
    by_video = {}
    for account in ACCOUNTS:
        path = HOME / "candidates" / f"{account}.jsonl"
        if not path.is_file():
            continue
        for line in path.read_bytes().splitlines():
            row = json.loads(line)
            bvid = row["bvid"]
            if not BVID.fullmatch(bvid) or type(row["seconds"]) is not int or row["seconds"] <= 300:
                continue
            by_video.setdefault(bvid, {})[account] = row
    return by_video


def discover(state, by_video, sources, when):
    cutoff = datetime.fromisoformat(state["baseline_at"])
    old = state["legacy"]
    old_known = set(old.get("known", []))
    old_queue = old.get("queue", {})
    counts = Counter()
    for bvid, rows in by_video.items():
        item = state["queue"].get(bvid)
        favorite = favorite_time(rows.get(BOQI, {}))
        fresh = (bvid not in old_known and favorite is not None
                 and max(cutoff, when - timedelta(days=1)) <= favorite <= when)
        is_new = fresh or bvid in old_queue
        if item is None:
            item = {"bvid": bvid, "discovered_at": when.isoformat(),
                    "lane": "new" if is_new else "backlog", "status": "queued", "attempts": 0}
            state["queue"][bvid] = item
            counts["new" if fresh else "migrated" if is_new else "historical"] += 1
        item["duration_observations"] = sorted({row["seconds"] for row in rows.values()})
        item["presence"] = "seen_in_local_inventory"
        item["score"] = max(row["score"] for row in rows.values())
        item["source_published_at"] = item.get("source_published_at")
        if favorite and favorite <= when:
            item["favorited_at"] = favorite.isoformat()
        if bvid in sources:
            # A source may cover only selected parts. Keep all other evidence states.
            item["public_source_id"] = sources[bvid]
        else:
            item.pop("public_source_id", None)
    return counts


def transcript_bundle(bvid, source_id, previous):
    path = HOME / "transcripts" / f"{bvid}.json"
    if not path.is_file():
        return None
    source_id = source_id or stable_id("s", "bilibili", bvid)
    raw = path.read_bytes()
    checksum = sha256(raw).hexdigest()
    review = HOME / "pending_semantic_review" / f"{bvid}.jsonl"
    if (previous and previous.get("sha256") == checksum
            and previous.get("version") == VERSION and previous.get("source_id") == source_id
            and review.is_file() and review.with_suffix(".coverage.json").is_file()
            and read(review.with_suffix(".coverage.json")).get("review_sha256")==sha256(review.read_bytes()).hexdigest()):
        return previous
    doc = json.loads(raw)
    if doc["schema_version"] != 1 or doc["bvid"] != bvid:
        raise ValueError("invalid transcript identity")
    known_cids = set()
    records = []
    chunks = []
    expected_pages = set()
    coverage = []
    if type(doc["part_count"]) is not int or doc["part_count"]<1:
        raise ValueError("invalid part count")
    for part in doc["parts"]:
        cid = part["cid"]
        if type(cid) is not int or cid < 1 or cid in known_cids:
            raise ValueError("invalid or duplicate CID")
        known_cids.add(cid)
        validate_segments(part["segments"], part.get("audio_duration_seconds", part["duration_seconds"]))
        seen = set()
        page = part["page"]
        if type(page) is not int or page < 1 or page in expected_pages:
            raise ValueError("invalid or duplicate video page")
        if page > doc["part_count"]:
            raise ValueError("page exceeds expected parts")
        duration = part["duration_seconds"]
        if duration<=0:
            raise ValueError("invalid duration")
        end = 0
        gaps = []
        for cue in sorted(part["segments"],key=lambda x:x["start"]):
            if not cue["text"].strip():
                continue
            if cue["start"]>end:
                gaps.append([end,min(duration,cue["start"])])
            end = max(end,min(duration,cue["end"]))
        if end<duration:
            gaps.append([end,duration])
        if end>0:
            expected_pages.add(page)
        coverage.append(dict(page=page,cid=cid,duration_seconds=duration,method=part["method"],
            language=part.get("language"),uncovered_intervals=gaps,
            text_time_ratio=1-sum(b-a for a,b in gaps)/duration))
        group = []
        characters = 0
        last_end = None
        for segment in part["segments"]:
            start, end = (round(segment[t] * 1000) for t in ("start", "end"))
            raw_text = segment["text"]
            normalized = " ".join(raw_text.split())
            key = (start, end, normalized)
            if key in seen:
                continue
            seen.add(key)
            segment_hash = sha256(raw_text.encode("utf-8")).hexdigest()
            if end <= start:
                raise ValueError("segment collapses at millisecond precision")
            flags = ["visual_dependency_unknown", "unreviewed"]
            if segment.get("avg_logprob", 0) < -1:
                flags.append("low_asr_logprob")
            if group and (characters + len(normalized) > 950
                          or start - last_end > 12000 or start - group[0]["start_ms"] >= 150000):
                chunks.append(chunk(group, source_id, cid, page))
                group = []
                characters = 0
            record = {"segment_id": stable_id("seg", bvid, str(cid), str(start), str(end), segment_hash),
                            "source_id": source_id, "cid": cid, "page": part["page"],
                            "start_ms": start, "end_ms": end, "original_text": raw_text,
                            "normalized_text": normalized, "language": part.get("language"),
                            "transcript_origin": part.get("subtitle_origin", part["method"]), "quality_flags": flags,
                            "processing_version": VERSION, "content_hash": segment_hash}
            records.append(record)
            group.append(record)
            characters += len(normalized)
            last_end = end
        if group:
            chunks.append(chunk(group, source_id, cid, page))
    complete = doc["completeness"] in COMPLETE and expected_pages == set(range(1,doc["part_count"]+1))
    write_atomic(review, map(serialize, records))
    save(review.with_suffix(".coverage.json"),
         {"source_id": source_id, "source_url": f"https://www.bilibili.com/video/{bvid}/",
          "corpus_sha256": checksum, "processing_version": VERSION,
          "status": "pending_semantic_review" if complete else "PARTIAL_CONTENT",
          "visual_coverage": "unknown","parts":coverage,
          "review_sha256":sha256(review.read_bytes()).hexdigest(),
          "expected_parts": doc["part_count"], "pages_with_text": sorted(expected_pages),
          "chunks": chunks})
    return {"sha256": checksum, "version": VERSION, "source_id": source_id,
            "segments": len(records), "parts": len(known_cids), "expected_parts": doc["part_count"],
            "methods": dict(Counter(part["method"] for part in doc["parts"])),
            "complete_parts": complete}


def chunk(records, source, cid, page):
    ids = [row["segment_id"] for row in records]
    return {"chunk_id": stable_id("segset", *ids), "source_id": source, "cid": cid, "page": page,
            "start_ms": records[0]["start_ms"], "end_ms": max(row["end_ms"] for row in records),
            "segment_ids": ids, "boundary_basis": "speech_pause_or_unreviewed_size_hint"}


def stage(args, timeout, run, program=None, interpreter=None):
    python = Path(interpreter or sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    with (HOME / "noon-stderr.log").open("ab") as errors:
        prefix = [program] if program else [str(python), "-B", "-X", "utf8"]
        proc = subprocess.run([*prefix, *args], cwd=ROOT,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
                              timeout=timeout, creationflags=FLAGS, check=False)
    if proc.stdout:
        with (HOME / "noon-stdout.log").open("ab") as log:
            log.write(proc.stdout)
    run["stages"] += 1
    return proc


def limits():
    config = {"daily_wall_time_minutes": 30, "pages_per_account": 36, "max_videos": 4,
              "max_retries": 3, "max_new_asr_audio_minutes": 30, "asr_cpu_threads": 2,
              "pause_on_battery": True, "pause_on_high_load": True, "asr_python": None}
    overrides = read(HOME / "noon-config.json", {})
    if overrides.keys() - config.keys():
        raise ValueError("unknown noon resource controls")
    config.update(overrides)
    bounds = {"daily_wall_time_minutes": (1, 30), "pages_per_account": (1, 200),
              "max_videos": (0, 30), "max_retries": (1, 3),
              "max_new_asr_audio_minutes": (0, 30), "asr_cpu_threads": (1, 2)}
    for key, (low, high) in bounds.items():
        if type(config[key]) is not int or not low <= config[key] <= high:
            raise ValueError(f"invalid bound for {key}")
    for key in ("pause_on_battery", "pause_on_high_load"):
        if type(config[key]) is not bool:
            raise ValueError(f"invalid boolean for {key}")
    python = config["asr_python"]
    if python is not None and (not isinstance(python, str) or not Path(python).is_absolute()
                               or Path(python).name.lower() != "python.exe"
                               or not Path(python).is_file()):
        raise ValueError("invalid local ASR interpreter")
    return config


def environment_pause(config):
    if os.name != "nt":
        return None
    if config["pause_on_battery"]:
        info = (ctypes.c_ubyte * 12)()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(info)) and info[0] == 0:
            return "on_battery"
    if config["pause_on_high_load"]:
        readings = []
        for sample in range(2):
            values = [ctypes.c_ulonglong() for _ in range(3)]
            if not ctypes.windll.kernel32.GetSystemTimes(*(ctypes.byref(value) for value in values)):
                return None
            readings.append([value.value for value in values])
            if sample == 0:
                time.sleep(0.3)
        idle, kernel, user = [after - before for before, after in zip(*readings)]
        if kernel + user and idle / (kernel + user) < 0.1:
            return "high_system_cpu"
    return None


def remaining(deadline, cap):
    return max(0, min(cap, deadline - time.monotonic()))


def backoff(state):
    state["network_not_before"] = (now() + timedelta(hours=24)).isoformat()
    save_queue(state)


def collect(state, config, run, deadline, scheduled_date):
    accounts = ACCOUNTS if scheduled_date.toordinal() % 2 else ACCOUNTS[::-1]
    for account in accounts:
        timeout = remaining(deadline, 210)
        if timeout < 20 or environment_pause(config):
            run["errors"].append("collection_budget_or_resource_limit")
            break
        try:
            result = stage(["scripts/bili_collect.py", "refresh", account, "--daily",
                            "--max-pages", str(config["pages_per_account"])], timeout, run)
        except subprocess.TimeoutExpired:
            run["errors"].append("collection_deadline")
            continue
        inventory = read(HOME / "inventory" / f"{account}.json", {})
        outcome = inventory.get("last_refresh", {})
        run["collection"][account] = {"exit": result.returncode, "status": inventory.get("status"),
                                      "requests": outcome.get("requests"),
                                      "page_state": outcome.get("status"),
                                      "failure_code": outcome.get("failure_code")}
        if result.returncode:
            run["errors"].append("collection_incomplete")
        if outcome.get("failure_code") in RATE_LIMITS:
            backoff(state)
            break


def prioritize(state, current, when, raw_root):
    # Only source frontmatter in this repository. No private notes or user comments.
    clips = set()
    for path in raw_root.glob("*.md"):
        if path.is_symlink():
            continue
        with path.open("r", encoding="utf-8-sig", errors="replace") as stream:
            head = stream.read(4096)
        if head.startswith("---"):
            match = re.search(r"""(?m)^source:\s*["']?https://(?:www\.)?bilibili\.com/video/(BV[A-Za-z0-9]{10})(?=[/?#\s"']|$)""",
                              head.split("\n---",1)[0])
            if match:
                clips.add(match[1])
    for bv in sorted(clips):
        state["queue"].setdefault(bv, dict(bvid=bv, discovered_at=when.isoformat(),
            status="queued", attempts=0, lane="backlog", score=0))
    for bv, item in state["queue"].items():
        titles = " ".join(str(row.get("title","")) for row in current.get(bv,{}).values())
        item["priority"] = (0 if bv in clips else 4 if item.get("last_error") else
            1 if re.search(r"考研|数据结构|操作系统|计算机网络|计算机组成|高等数学|线性代数",titles)
            else 2 if item["lane"]=="new" else 3)
    return set(current) | clips


def choose(state, current, config):
    lanes = {"new": [], "backlog": []}
    when = now().isoformat()
    for bvid, item in state["queue"].items():
        if (bvid in current and item["status"] in {"queued", "retry", "fetching"}
                and item.get("retry_after", "") <= when and item["attempts"] < config["max_retries"]):
            lanes[item["lane"]].append(item)
    for items in lanes.values():
        # Pop the oldest attempt, using metadata only to order the first look.
        items.sort(key=lambda item: (item.get("last_attempt") or item.get("discovered_at",""),
                                     item.get("priority",3), -item["score"], item["bvid"]), reverse=True)
    # Reserve at least half the budget for normal alternating lanes.
    slots = config.get("max_videos", 0) // 2
    fast = sorted((x for items in lanes.values() for x in items if x.get("priority",3)<2),
                  key=lambda x:(x["priority"],x.get("last_attempt",""),x["discovered_at"],x["bvid"]))
    for item in fast[:slots]:
        lanes[item["lane"]].remove(item)
        yield item
    lane = state["last_lane"]
    while any(lanes.values()):
        other = "new" if lane == "backlog" else "backlog"
        lane = other if lanes[other] else lane
        yield lanes[lane].pop()


def process(state, current, sources, config, run, deadline, cached_only):
    queue = state["queue"]
    # Existing evidence can include publications no longer present in the visible folders.
    for path in (HOME / "transcripts").glob("BV*.json"):
        if not BVID.fullmatch(path.stem):
            continue
        if remaining(deadline, 90) < 2:
            return True
        item = queue.setdefault(path.stem, {"bvid": path.stem, "status": "queued", "lane": "backlog",
                                            "discovered_at": now().isoformat(), "attempts": 0, "score": 0})
        old = item.get("transcript")
        try:
            bundle = transcript_bundle(path.stem, sources.get(path.stem), old)
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            item["status"] = "quarantined"
            run["failed_items"] += 1
            continue
        if bundle != old:
            item["transcript"] = bundle
            item["processed_at"] = now().isoformat()
            if old and old.get("sha256")==bundle["sha256"]:
                run["coverage_rechecked"] = run.get("coverage_rechecked",0)+1
            else:
                run["prepared_transcripts"] += 1
            if bundle["complete_parts"]:
                item["status"] = "pending_semantic_review"
            elif item["status"] not in ("retry","blocked","quarantined"):
                item["status"] = "queued"
            save_queue(state)
    if cached_only or (state.get("network_not_before") or "") > now().isoformat():
        return False
    approvals = read(HOME / "asr-authorizations.json", {})
    audio_videos = {key.partition(":")[0] for key, approval in approvals.items()
                    if approval.get("permission_basis") and approval.get("file")}
    audio_budget = config["max_new_asr_audio_minutes"] * 60
    for n, item in enumerate(choose(state, current, config)):
        timeout = remaining(deadline, 240)
        if n >= config["max_videos"] or timeout < 20 or environment_pause(config):
            return timeout < 20
        bvid = item["bvid"]
        previous = item.get("transcript")
        state["last_lane"] = item["lane"]
        item["status"] = "fetching"
        item["last_attempt"] = now().isoformat()
        item["attempts"] += 1
        save_queue(state)
        result = {"status": "worker_failed", "audio_seconds": 0}
        try:
            audio_limit = min(120, audio_budget) if bvid in audio_videos else 0
            interpreter = config["asr_python"] if audio_limit else None
            proc = stage(["scripts/bili_transcribe.py", bvid, "--scheduled", "--audio-seconds",
                          str(audio_limit), "--cpu-threads", str(config["asr_cpu_threads"]),
                          "--cursor", item.get("page_cursor","")], timeout, run,
                         interpreter=interpreter)
            if proc.returncode == 0:
                result = json.loads(proc.stdout)
            else:
                # The worker distinguishes an explicit platform response from malformed evidence.
                result = json.loads(proc.stdout) if proc.stdout else result
                audio_budget = 0
        except (OSError, ValueError, subprocess.TimeoutExpired):
            # The worker might have started ASR before termination. Do not spend the budget twice.
            audio_budget = 0
        if result["status"] == "worker_failed":
            run["errors"].append("transcript_worker_failed_or_timed_out")
        used = result["audio_seconds"]
        audio_budget = max(0, audio_budget - used)
        run["asr_audio_minutes"] += used / 60
        outcome = result["status"]
        if "next_cursor" in result:
            before_cursor = item.get("page_cursor","")
            after_cursor = result["next_cursor"]
            if not before_cursor or (after_cursor and before_cursor.split(":")[0]!=after_cursor.split(":")[0]):
                item["missing_pages"] = []
                item["caption_permission_needed_pages"] = []
            item["page_cursor"] = after_cursor
            for field,key in (("missing_pages","missing_pages"),("caption_permission_needed_pages","permission_needed_pages")):
                item[field] = sorted(set(item.get(field,[])) | set(result.get(key,[])))
            if outcome=="missing_parts" and item["caption_permission_needed_pages"]:
                outcome="permission_required"
        if outcome == "excluded_duration":
            item["status"] = "excluded"
        else:
            try:
                bundle = transcript_bundle(bvid, sources.get(bvid), previous)
            except (OSError, ValueError, KeyError, TypeError, OverflowError):
                item["status"] = "quarantined"
                run["failed_items"] += 1
                save_queue(state)
                continue
            if bundle != previous:
                item["transcript"] = bundle
                item["processed_at"] = now().isoformat()
                run["prepared_transcripts"] += 1
                before = (previous or {}).get("methods", {})
                methods = bundle["methods"]
                run["asr_completed"] += max(0, methods.get("local_asr", 0) - before.get("local_asr", 0))
                run["transcripts_fetched"] += max(0, methods.get("official_subtitle", 0)
                                                 - before.get("official_subtitle", 0))
            if result.get("source_published_at"):
                item["source_published_at"] = result["source_published_at"]
            if bundle and bundle["complete_parts"]:
                item["status"] = "pending_semantic_review"
                item.pop("last_error", None)
            elif outcome == "pages_deferred":
                item["status"] = "queued"
                item["attempts"] = max(0,item["attempts"]-1)
                run["page_batches_deferred"] = run.get("page_batches_deferred",0)+1
            elif outcome == "asr_in_progress":
                item["status"] = "queued"
                item["attempts"] = 0
                item["asr_in_progress_pages"] = result["asr_in_progress_pages"]
                item.pop("last_error", None)
            else:
                item["status"] = "blocked" if item["attempts"] >= config["max_retries"] else "retry"
                item["last_error"] = outcome
                run.setdefault("failure_reasons", {}).setdefault(outcome, 0)
                run["failure_reasons"][outcome] += 1
                delay = 2 ** item["attempts"]
                if outcome in {"missing_parts","permission_required"}:
                    delay *= 24
                item["retry_after"] = (now() + timedelta(hours=delay)).isoformat()
                run["failed_items"] += 1
        save_queue(state)
        if result.get("failure_code") in RATE_LIMITS:
            backoff(state)
            run["errors"].append("platform_access_backoff")
            break
    return False


def git_state(run, cached_only, deadline):
    def git(*argv):
        result = stage(list(argv), remaining(deadline, 15), run, program="git")
        if result.returncode:
            raise ValueError("git command failed")
        return result.stdout.decode("utf-8").strip()

    try:
        run["git_commit"] = git("rev-parse", "HEAD")
        if cached_only:
            return
        if git("remote", "get-url", "origin").removesuffix(".git") != (
                "https://github.com/iridescent2333/Sol-Third-Brain"):
            run["sync_status"] = "unexpected_remote"
            return
        remote = git("ls-remote", "--exit-code", "origin", "refs/heads/main").split()[0]
        run["sync_status"] = "unchanged_in_sync" if remote == run["git_commit"] else "diverged_or_ahead"
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        run["errors"].append("git_status_unavailable")


def execute(args, run, deadline, scheduled_date):
    config = limits()
    deadline = min(deadline, time.monotonic() + config["daily_wall_time_minutes"] * 60)
    pause = environment_pause(config)
    if pause:
        run["errors"].append(pause)
        return "skipped"
    state = load_queue()
    if not args.cached_only and state.get("last_finished_date") == scheduled_date.isoformat():
        return "skipped"
    manifest_path = RELEASE / "范围.json"
    raw = manifest_path.read_bytes()
    run["snapshot_id"] = sha256(raw).hexdigest()
    sources = published_sources(json.loads(raw))
    git_state(run, args.cached_only, deadline)
    when = now()
    old_ids = set(state["queue"])
    old_pending = {k for k,v in state["queue"].items() if v["status"]=="pending_semantic_review"}
    initial = candidates()
    counts = discover(state, initial, sources, when)
    save_queue(state)
    if not args.cached_only and (state.get("network_not_before") or "") <= now().isoformat():
        collect(state, config, run, deadline, scheduled_date)
    elif not args.cached_only:
        run["errors"].append("platform_access_backoff")
    for item in state["queue"].values():
        if item["status"] == "fetching":
            item["status"] = "retry"
            item["attempts"] = max(0, item["attempts"] - 1)
            item["last_error"] = "previous_run_interrupted"
    discovered = candidates()
    counts.update(discover(state, discovered, sources, now()))
    for bvid, item in state["queue"].items():
        if bvid not in discovered:
            item["presence"] = "current_coverage_unconfirmed"
    run["new_videos"] = counts["new"]
    run["migrated_v1_candidates"] = counts["migrated"]
    run["historical_backfill"] = counts["historical"]
    run["eligible_videos"] = len(discovered)
    run["duplicate_videos"] = sum(len(rows) - 1 for rows in discovered.values())
    save_queue(state)
    eligible = prioritize(state, discovered, now(), ROOT/"Raw resources")
    exhausted = process(state, eligible, sources, config, run, deadline, args.cached_only)
    pending = {k for k,v in state["queue"].items() if v["status"]=="pending_semantic_review"}
    run["queue_delta"] = dict(added=len(set(state["queue"])-old_ids), ready_for_review=len(pending-old_pending),
        net_unreviewed=len(state["queue"])-len(pending)-len(old_ids)+len(old_pending),
        priorities=dict(Counter(x["priority"] for x in state["queue"].values() if "priority" in x)))
    counts = Counter(item["status"] for item in state["queue"].values())
    run["queue_states"] = dict(counts)
    run["excluded_videos"] = counts["excluded"]
    run["pending_review"] = counts["pending_semantic_review"]
    run["remaining_queue"] = sum(counts[key] for key in ("queued", "retry", "blocked", "fetching", "quarantined"))
    if not args.cached_only:
        state["last_finished_date"] = scheduled_date.isoformat()
    save_queue(state)
    if exhausted:
        return "budget_exhausted"
    if run["errors"] or run["failed_items"]:
        return "partial_success"
    return "success" if run["new_videos"] + run["migrated_v1_candidates"] + run["historical_backfill"] + run["prepared_transcripts"] else "no_changes"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cached-only", action="store_true", help="只检查现有缓存，不占用当天运行日期")
    parser.add_argument("--deadline-seconds", type=int, default=1800)
    args = parser.parse_args()
    if not 1 <= args.deadline_seconds <= 1800:
        parser.error("deadline must be between 1 and 1800 seconds")
    start, clock, cpu = now(), time.monotonic(), time.process_time()
    scheduled = start.replace(hour=12, minute=0, second=0, microsecond=0)
    if start < scheduled:
        scheduled -= timedelta(days=1)
    HOME.mkdir(parents=True, exist_ok=True)
    run_id = uuid4().hex
    run = dict.fromkeys(("new_videos", "historical_backfill", "duplicate_videos", "eligible_videos",
                         "excluded_videos", "transcripts_fetched", "asr_completed", "asr_audio_minutes",
                         "knowledge_created", "knowledge_updated", "relations_created", "verified_claims",
                         "prepared_transcripts", "pending_review", "failed_items", "remaining_queue",
                         "model_calls", "token_usage", "stages"), 0)
    run.update(run_id=run_id, scheduled_at=scheduled.isoformat(), started_at=start.isoformat(),
               snapshot_id=None, git_commit=None, peak_memory=None, sync_status="no_publication",
               errors=[], collection={}, mode="cached_only" if args.cached_only else "scheduled")
    try:
        with local_lock(HOME / "daily.lock"):
            try:
                run["status"] = execute(args, run, clock + min(1800, args.deadline_seconds), scheduled.date())
            except Exception as error:
                run["status"] = "failed"
                failed_snapshot(run)
                run["errors"].append(type(error).__name__)
                with (HOME / "noon-stderr.log").open("a", encoding="utf8") as stream:
                    import traceback
                    traceback.print_exc(file=stream)
    except (OSError, PermissionError):
        run["status"] = "skipped"
        run["errors"].append("daily_lock_unavailable")
    run.update(finished_at=now().isoformat(), elapsed_seconds=round(time.monotonic() - clock, 3),
               cpu_time=round(time.process_time() - cpu, 3), cpu_scope="launcher_only")
    save(HOME / "noon-runs" / f"{start:%Y%m%dT%H%M%S}-{run_id}.json", run)
    if sys.stdout is not None:
        print(json.dumps(run, ensure_ascii=False))
    return {"failed": 1, "partial_success": 2, "budget_exhausted": 2}.get(run["status"], 0)


if __name__ == "__main__":
    raise SystemExit(main())
