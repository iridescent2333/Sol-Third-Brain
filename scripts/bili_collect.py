"""Inventory explicitly scoped public Bilibili favorites and rank metadata for review."""

import argparse
import contextlib
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


ACCOUNTS = ("3546727005030792", "3546810354239903")
ROOT = Path(__file__).resolve().parents[1]
HOME = Path(os.environ.get("THIRD_BRAIN_BILI_HOME", ROOT / "仅本机" / "bilibili"))
API = "https://api.bilibili.com"
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com/"}
CN = timezone(timedelta(hours=8))
BVID = re.compile(r"BV[A-Za-z0-9]{10}")
PAGE_SIZE = 20
MIN_INTERVAL = 1.6
REQUESTS_PER_PAUSE = 20
FRESH_FOR = timedelta(days=7)
SEED_SCOPES = {
    "公开自建收藏夹，未包含登录才能访问的内容",
    "公开自建收藏夹与收藏的公开收藏夹；不含私密内容",
}
COURSE = re.compile(r"公开课|讲座|讲坛|学术报告|课程|授课|导论|第[\d一二三四五六七八九十]+讲|"
                    r"\b(?:lectures?|courses?|seminars?|symposium)\b", re.I)
INSTITUTION = re.compile(
    r"斯坦福|麻省理工|哈佛|耶鲁|剑桥|伯克利|普林斯顿|清华|北大|北京大学|南京大学|复旦|"
    r"浙江大学|东华大学|上海交大|中科院|中国社会科学院|中国人民大学|国家图书馆|"
    r"\b(?:MIT|Harvard|Yale|Stanford|Oxford|Cambridge|Berkeley|NPTEL)\b", re.I
)
SUBJECT = re.compile(
    r"机器学习|概率论|统计学|线性代数|微积分|计算机|数据库|编程|经济学|政治学|社会学|"
    r"人类学|历史|哲学|逻辑学|精神分析|心理学|法学|文学|物理|数学|天文学|"
    r"国际关系|政治经济|地理学|生物学|数据科学|地质学|社会科学|工程学|人工智能|"
    r"材料学|大语言模型|\b(?:economics|philosophy|history|psychology|physics|statistics)\b", re.I
)
SCHOLAR = re.compile(
    r"阿[尔爾]都塞|黑格[尔爾]|[马馬]克思|康德|[苏蘇]格拉底|柏拉[图圖]|[亚亞]里士多德|笛卡[尔爾]|"
    r"斯[宾賓]诺莎|尼采|海德格[尔爾]|胡塞[尔爾]|[维維]特根斯坦|[萨薩]特|福柯|德里[达達]|德勒[兹茲]|"
    r"[齐齊]泽克|拉康|弗洛伊德|荣格|波普[尔爾]|托[马馬]斯·[库庫]恩|阿[伦倫]特|哈[贝貝][马馬]斯|"
    r"[韦韋]伯|[凯凱]恩斯|孔子|孟子|老子|庄子|王[阳陽]明|阿奎那|"
    r"\b(?:Althusser|Hegel|Marx|Kant|Socrates|Plato|Aristotle|Spinoza|Nietzsche|Heidegger|"
    r"Husserl|Wittgenstein|Sartre|Foucault|Derrida|Deleuze|Lacan|Freud|Popper|Kuhn|Arendt|Habermas)\b", re.I
)
RESEARCH_TOPIC = re.compile(
    r"思想史|[观觀]念史|科[学學]史|[学學][术術]史|科[学學]哲[学學]|哲[学學]史|分析哲[学學]|政治哲[学學]|"
    r"[现現]象[学學]|[认認][识識][论論]|[辩辯][证證]法|形而上[学學]|本[体體][论論]|[结結][构構]主义|"
    r"[后後][现現]代|[后後][结結][构構]|[现現]代性|意[识識]形[态態]|[历歷]史唯物|唯心主义|精神分析|"
    r"批判理[论論]|[经經][济濟]史|制度[经經][济濟]|政治[经經][济濟][学學]|[国國][际際][关關]系|"
    r"[经經][济濟][学學]|社会[学學]|人[类類][学學]|演化[论論]|相[对對][论論]|量子力[学學]|"
    r"粒子物理|[热熱]力[学學]|[统統][计計]力[学學]|宇宙[学學]|黑洞|暗物[质質]|引力波|"
    r"地[质質]年代|板[块塊]构造|[认認]知科[学學]|[进進]化生物[学學]|拓扑[学學]|[数數][论論]|"
    r"算法分析|[贝貝][叶葉]斯|因果推[断斷]|[数數]据科[学學]|机器[学學][习習]|"
    r"深度[学學][习習]|大[语語]言模型|神[经經][网網][络絡]|"
    r"\b(?:phenomenology|epistemology|metaphysics|structuralism|historiography|"
    r"quantum mechanics|relativity|thermodynamics|causal inference|machine learning)\b", re.I
)
LOW_SIGNAL = re.compile(r"游戏攻略|鬼畜|带货|脱单|倒追|搭讪|盘点|自学列表|课程推荐|"
                        r"病毒工程|基因合成|武器制作|炸药|漏洞利用|渗透测试|攻击复现")


def timestamp():
    return datetime.now(CN).isoformat(timespec="seconds")


def age(value):
    try:
        return datetime.now(CN) - datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return timedelta.max


def integer(value):
    return value if type(value) is int and value >= 0 else None


def identifier(value):
    if isinstance(value, bool):
        return None
    result = str(value or "")
    return result if result.isascii() and result.isdecimal() and int(result) > 0 else None


def is_public(metadata):
    attr = integer(metadata.get("attr"))
    return attr is not None and (attr & 1) == 0


def read_json(path):
    return json.loads(path.read_bytes())


def write_atomic(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.", delete=False, mode="w", encoding="utf-8", newline="\n"
    ) as dest:
        temp_path = Path(dest.name)
        try:
            dest.writelines(lines)
        except BaseException:
            dest.close()
            temp_path.unlink(missing_ok=True)
            raise
    try:
        for attempt in range(5):
            try:
                os.replace(temp_path, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.5 * (attempt + 1))
    finally:
        temp_path.unlink(missing_ok=True)


def serialize(record):
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"


@contextlib.contextmanager
def collection_lock(uid):
    """Use an OS lock so an interrupted process can resume on the next run."""
    path = HOME / "inventory" / f".{uid}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class PublicAPIError(ValueError):
    def __init__(self, code, *, http=False):
        self.code = code
        self.http = http
        super().__init__(f"HTTP {code}" if http else f"Bilibili API {code}")


class PublicAPI:
    def __init__(self):
        self.last_request = 0.0
        self.requests = 0

    def get(self, path, **params):
        pause = 10 if self.requests and self.requests % REQUESTS_PER_PAUSE == 0 else MIN_INTERVAL
        time.sleep(max(0, self.last_request + pause - time.monotonic()))
        request = Request(f"{API}{path}?{urlencode(params)}", headers=HEADERS)
        self.requests += 1
        try:
            with urlopen(request, timeout=18) as response:
                result = json.load(response)
        except HTTPError as error:
            raise PublicAPIError(error.code, http=True) from error
        finally:
            self.last_request = time.monotonic()
        if not isinstance(result, dict) or result.get("code") != 0:
            code = result.get("code") if isinstance(result, dict) else None
            raise PublicAPIError(code)
        if not isinstance(result.get("data"), dict):
            raise ValueError("接口没有返回数据对象")
        return result["data"]


def inventory_path(uid):
    return HOME / "inventory" / f"{uid}.json"


def load_inventory(uid):
    path = inventory_path(uid)
    if path.exists():
        result = read_json(path)
        if result.get("schema_version") != 1 or result.get("uid") != uid:
            raise ValueError("本机清单版本或账号不匹配")
        return result
    return {
        "schema_version": 1, "uid": uid, "status": "partial",
        "directories": {kind: {"status": "unseen"} for kind in ("created", "collected")},
        "folders": {},
    }


def new_folder(folder_id, kind, target):
    return {"id": folder_id, "kind": kind, "target": target, "listed": True, "status": "unseen"}


def clean_item(bvid, title, author, seconds, valid, favorited_at=None):
    if not valid or not BVID.fullmatch(str(bvid or "")) or "失效视频" in str(title or ""):
        return None
    item = {
        "bvid": bvid, "title": str(title or "").strip(), "author": str(author or "").strip(),
        "seconds": integer(seconds),
    }
    if favorited_at is not None:
        item["favorited_at"] = favorited_at
    return item


def own_favorite_time(folder, value):
    if folder["kind"] == "created" and type(value) is int and 0 < value < 4_102_444_800:
        return datetime.fromtimestamp(value, CN).isoformat(timespec="seconds")
    return None


def seed(snapshot, inventory):
    if snapshot.get("scope") not in SEED_SCOPES:
        raise ValueError("仅支持已确认公开范围的双账号快照")
    items = snapshot.get("items")
    folders = snapshot.get("folders")
    if not isinstance(items, list) or not isinstance(folders, list):
        raise ValueError("公开收藏快照缺少清单和条目")
    grouped = {}
    for item in items:
        kind = item.get("collection_kind", "created")
        folder_id = identifier(item.get("folder_id"))
        if folder_id and item.get("account_id") == inventory["uid"]:
            row = clean_item(item.get("bvid"), item.get("title"), item.get("author"),
                             item.get("seconds"), not item.get("invalid") and item.get("valid_video") is not False)
            grouped.setdefault(f"{kind}:{folder_id}", []).append(row)
    for folder in folders:
        kind = folder.get("collection_kind", "created")
        folder_id = identifier(folder.get("id"))
        target = integer(folder.get("media_count"))
        if kind not in ("created", "collected") or not folder_id or ("attr" in folder and not is_public(folder)):
            continue
        key = f"{kind}:{folder_id}"
        entry = inventory["folders"].setdefault(key, new_folder(folder_id, kind, target))
        if entry.get("snapshot") or entry.get("pending") or not entry["listed"]:
            continue
        observed = grouped.get(key, [])
        if observed or folder.get("complete_snapshot"):
            entry["snapshot"] = {
                "origin": "local_public_export",
                "observed_at": folder.get("last_completed_at") or snapshot.get("observed_at"),
                "complete": bool(folder.get("complete_snapshot")),
                "items": observed,
            }
            entry["status"] = "partial_or_stale"
            entry["reason"] = "本机快照导入，尚未由本轮公开接口核对"
            entry["platform_type"] = folder.get("platform_type")
    for kind in ("created", "collected"):
        state = inventory["directories"][kind]
        if state["status"] == "unseen" and any(f["kind"] == kind for f in inventory["folders"].values()):
            state.update(status="imported", observed_at=snapshot.get("observed_at"))


def fetch_directory(api, uid, kind):
    path = f"/x/v3/fav/folder/{kind}/" + ("list-all" if kind == "created" else "list")
    entries = []
    total = None
    for page in range(1, 31):
        params = {"up_mid": uid}
        if kind == "collected":
            params.update(pn=page, ps=PAGE_SIZE, platform="web")
        data = api.get(path, **params)
        values = data.get("list")
        declared = integer(data.get("count"))
        if values is None and declared == 0:
            values = []
        if not isinstance(values, list) or not all(isinstance(value, dict) for value in values):
            raise ValueError("收藏夹目录结构异常")
        if declared is None or (total is not None and declared != total):
            raise ValueError("收藏夹目录声明条数缺失或在分页中变化")
        total = declared
        entries.extend(values)
        more = data.get("has_more")
        if kind == "collected" and type(more) is not bool:
            raise ValueError("收藏夹目录缺少分页终止标记")
        if not more:
            keys = [identifier(f.get("id")) for f in entries]
            if len(entries) != total or None in keys or len(set(keys)) != total:
                raise ValueError("收藏夹目录返回条数或 ID 与声明不一致")
            return entries, page
        if not values:
            raise ValueError("收藏夹目录空页仍声明后续分页")
    raise ValueError("收藏夹目录到达本次分页上限")


def reconcile_directory(inventory, kind, entries, pages):
    now = timestamp()
    listed = set()
    for data in entries:
        if not is_public(data):
            continue
        folder_id = identifier(data["id"])
        target = integer(data.get("media_count"))
        key = f"{kind}:{folder_id}"
        listed.add(key)
        folder = inventory["folders"].setdefault(key, new_folder(folder_id, kind, target))
        if folder["target"] != target:
            folder.pop("pending", None)
            folder.pop("last_attempt_at", None)
            folder["status"] = "partial_or_stale"
        if not folder["listed"]:
            folder["status"] = "partial_or_stale"
        folder.update(target=target, listed=True, listed_at=now, platform_type=data.get("type"))
        if kind == "collected" and (data.get("type") != 11 or data.get("state") != 0):
            folder.update(status="unsupported_type", reason="公开目录项目类型不适用普通收藏夹的资源接口")
            publisher = identifier(data.get("mid"))
            if data.get("type") == 21 and data.get("state") == 0 and publisher:
                folder["public_page"] = f"https://space.bilibili.com/{publisher}/lists/{folder_id}?type=season"
    for key, folder in inventory["folders"].items():
        if folder["kind"] == kind and key not in listed:
            folder.update(listed=False, status="unlisted", reason="未出现在本轮公开目录")
    inventory["directories"][kind] = {
        "status": "complete", "observed_at": now, "declared": len(entries),
        "public": len(listed), "excluded": len(entries) - len(listed), "pages": pages,
    }


class FolderObservationError(ValueError):
    """The public response for this folder cannot support a coherent page."""


def read_resource_page(api, folder, page):
    try:
        data = api.get("/x/v3/fav/resource/list", media_id=folder["id"], pn=page, ps=PAGE_SIZE,
                       order="mtime", platform="web")
    except PublicAPIError as error:
        if not error.http and error.code in {-403, -404}:
            folder.update(status="access_restricted", resource_access="restricted", reason=str(error))
            raise FolderObservationError(folder["reason"]) from error
        raise
    info = data.get("info")
    values, more = data.get("medias"), data.get("has_more")
    if not isinstance(info, dict) or not is_public(info):
        folder.update(status="access_restricted", resource_access="restricted", reason="资源响应没有确认公开")
        raise FolderObservationError(folder["reason"])
    folder["resource_access"] = "public"
    if integer(info.get("media_count")) != folder["target"]:
        folder["response_target"] = integer(info.get("media_count"))
        raise FolderObservationError("收藏夹资源声明和目录计数不一致，等待后续刷新")
    if values is None and more is False:
        values = []
    if not isinstance(values, list) or type(more) is not bool or (not values and more):
        raise FolderObservationError("收藏夹资源分页结构异常")
    items = []
    for value in values:
        if not isinstance(value, dict):
            raise FolderObservationError("收藏夹资源返回了非对象条目")
        author = value.get("upper") or {}
        if not isinstance(author, dict):
            author = {}
        items.append(clean_item(value.get("bvid"), value.get("title"), author.get("name"),
                                value.get("duration"), value.get("type") == 2,
                                own_favorite_time(folder, value.get("fav_time"))))
    return {"items": items, "has_more": more, "observed_at": timestamp()}


def has_fresh_snapshot(folder):
    snapshot = folder.get("snapshot") or {}
    return (folder.get("status") == "complete" and snapshot.get("origin") == "public_api"
            and snapshot.get("complete") and len(snapshot.get("items", [])) == folder.get("target")
            and age(snapshot.get("observed_at")) < FRESH_FOR)


def has_visible_count_gap(folder):
    partial = folder.get("partial") or {}
    return (partial.get("pagination_exhausted") is True and partial.get("missing_slots", 0) > 0
            and partial.get("target") == folder["target"])


def has_fresh_visible_pages(folder):
    partial = folder.get("partial") or {}
    return (folder.get("status") == "count_gap" and has_visible_count_gap(folder)
            and age(partial.get("observed_at")) < FRESH_FOR)


def finish_observation(folder, pages, observed_at):
    items = [item for page in pages for item in page["items"]]
    video_ids = [item["bvid"] for item in items if item]
    duplicate = len(video_ids) - len(set(video_ids))
    gap = folder["target"] - len(items)
    result = {"origin": "public_api", "observed_at": observed_at, "items": items, "pages": len(pages),
              "target": folder["target"], "pagination_exhausted": True,
              "page_observations": [page.get("observed_at") for page in pages],
              "first_page_size": len(pages[0]["items"])}
    folder["last_attempt_at"] = observed_at
    if gap == 0 and duplicate == 0:
        folder["snapshot"] = {**result, "complete": True}
        folder["status"] = "complete"
        for key in ("reason", "partial", "incomplete_slots", "response_target"):
            folder.pop(key, None)
    elif gap > 0 and duplicate == 0:
        folder.update(status="count_gap", partial={**result, "missing_slots": gap},
                      reason="已取得接口末页，返回位置少于声明计数")
    else:
        folder.update(status="partial_or_stale", partial={**result, "duplicate_video_slots": duplicate},
                      reason="跨页重复或位置超过声明计数，保留上次可用快照")
    folder.pop("pending", None)


def advance_folder(api, folder, budget, checkpoint, head_checked=False):
    pending = folder.setdefault("pending", {"target": folder["target"], "pages": []})
    pages = pending["pages"]
    used = 0
    if pages and not head_checked:
        # The first page guards against combining pages from different list orders.
        if budget < 2:
            return 0
        first = read_resource_page(api, folder, 1)
        used = 1
        if any(pages[0].get(key) != first[key] for key in ("items", "has_more")):
            pages[:] = [first]
            pending["observed_at"] = first["observed_at"]
            if not first["has_more"]:
                finish_observation(folder, pages, pending["observed_at"])
                checkpoint()
                return used
        else:
            pages[0] = first
    while used < budget and len(pages) < 500:
        result = read_resource_page(api, folder, len(pages) + 1)
        used += 1
        pages.append(result)
        pending["observed_at"] = result["observed_at"]
        folder.update(status="partial_or_stale", reason="资源分页进行中")
        if not result["has_more"]:
            finish_observation(folder, pages, pending["observed_at"])
            checkpoint()
            return used
        checkpoint()
    if len(pages) == 500:
        folder["status"] = "page_limit"
        folder["reason"] = "达到本机分页上限"
    return used


def current_items(folder):
    # Use the last coherent snapshot while a replacement is being prepared.
    snapshot = folder.get("snapshot")
    pending = folder.get("pending") or {}
    partial = folder.get("partial") or {}
    if has_visible_count_gap(folder):
        return partial["items"]
    if snapshot:
        return snapshot["items"]
    if pending.get("pages"):
        return [item for page in pending["pages"] for item in page["items"]]
    return partial.get("items", [])


def screen(item):
    title = item["title"]
    names = title + " " + item["author"]
    signals = (("course_title", COURSE, title), ("institution_mention", INSTITUTION, names),
               ("discipline_mention", SUBJECT, title), ("scholar_mention", SCHOLAR, title),
               ("academic_topic", RESEARCH_TOPIC, title), ("low_specificity", LOW_SIGNAL, title))
    matched = {name: [match.group() for match in pattern.finditer(value)] for name, pattern, value in signals}
    course, institution, subject, scholar, research_topic, low_specificity = map(bool, matched.values())
    screening = "metadata_only"
    if not low_specificity:
        if course and institution and (subject or scholar or research_topic):
            screening = "high_confidence"
        elif scholar or research_topic or (course and (institution or subject)):
            screening = "candidate"
    return {
        **item, "url": f"https://www.bilibili.com/video/{item['bvid']}/",
        "screening": screening,
        "score": 6 * course + 5 * institution + 4 * subject + 4 * scholar + 3 * research_topic
                 if screening != "metadata_only" else 0,
        "screening_basis": [name for name, terms in matched.items() if terms],
        "matched_terms": list(dict.fromkeys(term for terms in matched.values() for term in terms)),
    }


def publish_local(inventory):
    unique = {}
    durations = {}
    favorite_times = {}
    declared, captured, valid, invalid, fresh = 0, 0, 0, 0, 0
    fresh_gap_sizes = []
    folder_statuses = {}
    for folder in inventory["folders"].values():
        status = folder["status"]
        folder_statuses[status] = folder_statuses.get(status, 0) + 1
        if not folder["listed"]:
            continue
        declared += folder["target"] or 0
        if folder.get("resource_access") == "restricted":
            continue
        fresh += has_fresh_snapshot(folder)
        if has_fresh_visible_pages(folder):
            fresh_gap_sizes.append(folder["partial"]["missing_slots"])
        items = current_items(folder)
        captured += len(items)
        for item in items:
            if item is None:
                invalid += 1
                continue
            valid += 1
            bvid = item["bvid"]
            if item["seconds"] is not None and item["seconds"] > 0:
                durations.setdefault(bvid, set()).add(item["seconds"])
            favorited_at = item.get("favorited_at") if folder["kind"] == "created" else None
            if favorited_at and favorited_at > favorite_times.get(bvid, ""):
                favorite_times[bvid] = favorited_at
            previous = unique.get(bvid)
            if previous is None or (not previous["seconds"] and item["seconds"]):
                unique[bvid] = item
    candidates = []
    threshold_unresolved = 0
    for bvid, item in unique.items():
        values = durations.get(bvid)
        if not values:
            continue
        shortest = min(values)
        if shortest > 300:
            candidate = screen({**item, "seconds": shortest})
            candidate.pop("favorited_at", None)
            if bvid in favorite_times:
                candidate["favorited_at"] = favorite_times[bvid]
            if len(values) > 1:
                candidate["observed_seconds"] = sorted(values)
            candidates.append(candidate)
        elif max(values) > 300:
            threshold_unresolved += 1
    candidates.sort(key=lambda item: (-item["score"], -min(7200, item["seconds"]), item["bvid"]))
    counts = {
        "folder_statuses": folder_statuses, "fresh_folders": fresh, "listed_folders": sum(
            folder["listed"] for folder in inventory["folders"].values()
        ),
        "fresh_visible_count_gap_folders": len(fresh_gap_sizes),
        "fresh_visible_count_gap_slots": sum(fresh_gap_sizes),
        "declared_slots": declared, "captured_slots": captured, "valid_slots": valid, "invalid_slots": invalid,
        "unique_videos": len(unique), "duration_unknown": len(unique) - len(durations),
        "duration_conflicts": sum(len(values) > 1 for values in durations.values()),
        "duration_threshold_unresolved": threshold_unresolved,
        "over_300_sec": len(candidates),
        "lecture_metadata_candidates": sum(item["screening"] != "metadata_only" for item in candidates),
    }
    complete = (all(entry["status"] == "complete" for entry in inventory["directories"].values())
                and counts["listed_folders"] == fresh)
    inventory.update(checked_at=timestamp(), status="complete" if complete else "partial", counts=counts)
    write_atomic(inventory_path(inventory["uid"]), [serialize(inventory)])
    write_atomic(HOME / "candidates" / f"{inventory['uid']}.jsonl", map(serialize, candidates))
    return counts


def due_folders(inventory):
    return [
        folder for folder in inventory["folders"].values()
        if accessible_folder(folder) and not has_fresh_snapshot(folder) and not has_fresh_visible_pages(folder)
    ]


def accessible_folder(folder):
    return (
        folder["listed"] and folder["target"] is not None
        and folder["status"] not in {"unsupported_type", "page_limit"}
        and not (folder.get("resource_access") == "restricted" and age(folder.get("last_attempt_at")) < FRESH_FOR)
    )


def refresh_head(api, folder):
    result = read_resource_page(api, folder, 1)
    checked_at = result["observed_at"]
    folder["last_head_at"] = checked_at
    pending = folder.get("pending") or {}
    pages = pending.get("pages") or []
    if pages:
        previous_head = pages[0]["items"], pages[0]["has_more"]
    else:
        prior = folder.get("partial") if has_visible_count_gap(folder) else folder.get("snapshot")
        if prior:
            first_size = prior.get("first_page_size", PAGE_SIZE)
            previous_head = prior["items"][:first_size], len(prior["items"]) > first_size
        else:
            previous_head = None
    if previous_head == (result["items"], result["has_more"]):
        if pages:
            pages[0] = result
        return
    if result["has_more"]:
        folder.update(status="partial_or_stale", reason="首页面已改变，重新分页",
                      pending={"target": folder["target"], "pages": [result], "observed_at": checked_at})
    else:
        finish_observation(folder, [result], checked_at)


def refresh(inventory, api, budget, daily=False):
    uid = inventory["uid"]
    run = {"started_at": timestamp(), "page_budget": budget, "requests": 0, "status": "in_progress",
           "mode": "daily" if daily else "full"}
    inventory["last_refresh"] = run

    def checkpoint():
        run["requests"] = api.requests
        write_atomic(inventory_path(uid), [serialize(inventory)])

    for kind in ("created", "collected"):
        try:
            entries, pages = fetch_directory(api, uid, kind)
        except (OSError, HTTPException, ValueError) as error:
            inventory["directories"][kind].update(status="partial_or_stale", checked_at=timestamp(),
                                                   reason=str(error)[:140])
            run["failure_code"] = getattr(error, "code", None)
            run.update(status="stopped_directory_error", finished_at=timestamp(), requests=api.requests)
            return
        reconcile_directory(inventory, kind, entries, pages)
        checkpoint()
    head_checked = set()
    if daily:
        heads = [folder for folder in inventory["folders"].values() if accessible_folder(folder)]
        heads.sort(key=lambda folder: (folder.get("last_head_at") or "", folder["id"]))
        head_budget = min(len(heads), budget - budget // 4)
        run.update(head_checks=0, head_folders=len(heads))
        for folder in heads[:head_budget]:
            try:
                refresh_head(api, folder)
                head_checked.add((folder["kind"], folder["id"]))
                run["head_checks"] += 1
            except FolderObservationError as error:
                folder["last_head_at"] = timestamp()
                folder["last_attempt_at"] = folder["last_head_at"]
                if folder.get("resource_access") != "restricted":
                    folder.update(status="partial_or_stale", reason=str(error)[:140])
            except (OSError, HTTPException, ValueError) as error:
                folder.update(status="partial_or_stale", reason=str(error)[:140])
                run["failure_code"] = getattr(error, "code", None)
                run.update(status="stopped_request_error", finished_at=timestamp(), requests=api.requests,
                           resource_requests=run["page_budget"] - budget + 1)
                return
            finally:
                budget -= 1
            checkpoint()
    due = due_folders(inventory)
    due.sort(key=lambda folder: (
        not bool(folder.get("pending")), folder.get("last_attempt_at") or "",
        (folder.get("partial") or folder.get("snapshot") or {}).get("observed_at") or "", folder["id"],
    ))
    end_status = ("head_budget_reached" if daily and head_budget < len(heads) else "finished_due_folders")
    for folder in due:
        if budget < 1:
            end_status = "page_budget_reached"
            break
        before = api.requests
        try:
            key = (folder["kind"], folder["id"])
            advance_folder(api, folder, budget, checkpoint, head_checked=key in head_checked)
        except FolderObservationError as error:
            if folder.get("resource_access") != "restricted":
                folder.update(status="partial_or_stale", reason=str(error)[:140])
            folder["last_attempt_at"] = timestamp()
            checkpoint()
        except (OSError, HTTPException, ValueError) as error:
            if folder["listed"]:
                folder.update(status="partial_or_stale", reason=str(error)[:140])
            run["failure_code"] = getattr(error, "code", None)
            end_status = "stopped_request_error"
            break
        finally:
            budget -= api.requests - before
    run.update(status=end_status, finished_at=timestamp(), requests=api.requests,
               resource_requests=run["page_budget"] - budget)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    seed_command = commands.add_parser("seed")
    seed_command.add_argument("snapshot", type=Path)
    refresh_command = commands.add_parser("refresh")
    refresh_command.add_argument("uid", choices=ACCOUNTS)
    refresh_command.add_argument("--max-pages", type=int, default=16, metavar="1–200")
    refresh_command.add_argument("--daily", action="store_true", help="按上次检查时间轮询首面，再继续未完成分页")
    args = parser.parse_args()
    if args.command == "seed":
        snapshot = read_json(args.snapshot)
        uid = str(snapshot.get("account_id"))
        if uid not in ACCOUNTS or args.snapshot.name != f"{uid}.json":
            parser.error("快照文件名及账号必须与指定的两个 UID 匹配")
    else:
        uid = args.uid
        if not 1 <= args.max_pages <= 200:
            parser.error("--max-pages 须在 1 至 200 之间")
    with collection_lock(uid):
        inventory = load_inventory(uid)
        if args.command == "seed":
            seed(snapshot, inventory)
        else:
            refresh(inventory, PublicAPI(), args.max_pages, daily=args.daily)
        counts = publish_local(inventory)
    print(serialize({"uid": uid, "status": inventory["status"], "counts": counts}).strip())
    return 0 if args.command == "seed" or inventory["status"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
