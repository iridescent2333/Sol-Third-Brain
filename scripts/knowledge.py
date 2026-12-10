from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unicodedata


ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / "知识库" / "读取"
SCHEMA_VERSION = 1
SHARD_BYTES = 24 * 1024
DISCIPLINES = {
    "哲学", "经济学", "历史", "政治学", "社会学", "心理学与精神分析",
    "宗教学", "文学", "计算机科学", "数据科学与人工智能", "英语",
    "教育", "传播学", "综合", "数学", "物理学", "自然科学", "生命科学", "科学哲学",
}
CLAIM_TYPES = {
    "definition", "theorem", "method", "worked_example", "historical_fact",
    "empirical_result", "author_argument", "source_account", "textual_context",
    "fact", "formula", "mechanism", "theory", "hypothesis", "interpretation",
    "historical_event", "legal_rule", "normative_claim", "argument", "counterargument",
    "controversy", "research_question", "application",
}
SOURCE_TYPES = {"book", "course_material", "public_clipping", "public_reference", "public_video"}
FRAMEWORKS = {
    "science_foundations": "科学与哲学基础",
    "postmodern_inquiry": "后现代科学观与哲学",
}
SOURCE_STATUS = {"reviewed", "partially_reviewed", "catalog_only"}
SOURCE_TIERS = {
    "primary_text", "official_reference", "academic_secondary",
    "course_material", "interpretive_secondary",
}
RELATION_PREDICATES = {
    "is_a", "part_of", "defines", "requires", "extends", "supports", "contradicts",
    "qualifies", "derived_from", "cites", "applies_to", "alternative_to", "precedes",
    "supersedes", "influences", "critiques", "explains", "analogous_to",
}
VERIFICATION_STATES = {
    "extracted", "source_grounded", "independently_verified", "disputed", "outdated",
    "superseded", "retracted", "unverified",
}
ID_PATTERN = re.compile(r"[sk]-[a-f0-9]{20}$")
SHA_PATTERN = re.compile(r"[a-f0-9]{64}$")
TERMS = re.compile(r"[a-z0-9]+(?:[.+#-][a-z0-9+#]+)*|[\u3400-\u9fff]+")
TOKEN_PATTERN = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"gh[pousr]_[a-zA-Z0-9]{30,}|github_pat_[a-zA-Z0-9_]{45,}|"
    r"sk-(?:proj-)?[a-zA-Z0-9_-]{25,}|AKIA[A-Z0-9]{16}"
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def stable_id(prefix, *parts):
    material = "\x1f".join(normalize(part) for part in parts)
    return f"{prefix}-{digest(material.encode('utf-8'))[:20]}"


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode()


def read_rows(path):
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            try:
                row = json.loads(line, object_pairs_hook=unique_fields)
                if not isinstance(row, dict):
                    raise ValueError("expected a JSON object")
            except ValueError as error:
                raise ValueError(f"{path.name}:{line_number} {error}") from error
            yield row


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate field {key}")
        result[key] = value
    return result


def validate(rows):
    ids = set()
    sources = {}
    claims = []
    for row in rows:
        row_id = row.get("id", "")
        if not isinstance(row_id, str) or not ID_PATTERN.fullmatch(row_id) or row_id in ids:
            raise ValueError(f"invalid or duplicate ID {row_id}")
        ids.add(row_id)
        try:
            if row.get("schema_version") != SCHEMA_VERSION:
                raise ValueError("unsupported schema version")
            if not isinstance(row.get("title"), str) or not row["title"].strip():
                raise ValueError("missing title")
            if row.get("discipline") not in DISCIPLINES:
                raise ValueError("unknown discipline")
            encoded = json_bytes(row).decode()
            if TOKEN_PATTERN.search(encoded):
                raise ValueError("contains a credential marker")
            if encoded != unicodedata.normalize("NFC", encoded):
                raise ValueError("text must use Unicode NFC")
            if row.get("record_type") == "source" and row_id.startswith("s-"):
                check_source(row)
                sources[row_id] = row
            elif row.get("record_type") == "knowledge" and row_id.startswith("k-"):
                check_knowledge(row)
                claims.append(row)
            else:
                raise ValueError("unknown record type")
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"{row_id} {error}") from error

    seen = set()
    claim_ids = {row["id"] for row in claims}
    for row in claims:
        for relation in row.get("claim_relations", []):
            if relation["target_id"] not in claim_ids or relation["target_id"] == row["id"]:
                raise ValueError(f"{row['id']} invalid claim relation target {relation['target_id']}")
        signature = (normalize(row["title"]), normalize(row["summary"]))
        if signature in seen:
            raise ValueError(f"{row['id']} duplicate content")
        seen.add(signature)
        for ref in row["source_refs"]:
            source = sources.get(ref["source_id"])
            if not source or source["status"] == "catalog_only":
                raise ValueError(f"{row['id']} lacks a reviewed source")
        if row["claim_type"] == "legal_rule":
            url = row["legal"]["official_source_url"]
            if not any(sources[ref["source_id"]]["source_tier"] == "official_reference"
                       and sources[ref["source_id"]]["provenance"].get("url") == url
                       for ref in row["source_refs"]):
                raise ValueError(f"{row['id']} lacks the cited official legal source")


def check_source(row):
    required = {
        "schema_version", "id", "record_type", "title", "discipline", "source_type",
        "source_tier", "status", "provenance",
    }
    allowed = required | {"authors", "genre", "note", "coverage", "aliases"}
    if not required <= row.keys() <= allowed:
        raise ValueError("invalid source fields")
    if (row["source_type"] not in SOURCE_TYPES or row["status"] not in SOURCE_STATUS
            or row["source_tier"] not in SOURCE_TIERS):
        raise ValueError("invalid source classification")
    provenance = row["provenance"]
    if not isinstance(provenance, dict) or not provenance.keys() <= {"sha256", "commit", "path", "url"}:
        raise ValueError("invalid provenance fields")
    if "sha256" in provenance and not SHA_PATTERN.fullmatch(provenance["sha256"]):
        raise ValueError("invalid source digest")
    if "commit" in provenance and not re.fullmatch(r"[a-f0-9]{40}", provenance["commit"]):
        raise ValueError("invalid Git commit")
    if "path" in provenance:
        path = provenance["path"]
        allowed_path = path.startswith((
            "知识库/", "Raw resources/", "Learning-Notes-2026/学业考试答辩/",
            "Learning-Notes-2026/技术栈总结/", "Learning-Notes-2026/二级菜单学习记录/",
            "考研专业学习/",
        ))
        if not allowed_path or ".." in path.split("/") or "\\" in path or "个人学习笔记" in path:
            raise ValueError("source path outside the publication scope")
    if "url" in provenance:
        url = provenance["url"]
        if not re.fullmatch(r"https://[^\s?#]+(?:#[^\s?]*)?", url) or "@" in url.split("/")[2]:
            raise ValueError("invalid public URL")
    if not ("sha256" in provenance or "url" in provenance):
        raise ValueError("missing provenance")
    if "path" in provenance and not {"commit", "sha256"} <= provenance.keys():
        raise ValueError("missing repository source version")
    for field in ("authors", "aliases"):
        if field in row and not text_list(row[field], allow_empty=True):
            raise ValueError(f"invalid {field}")
    if "coverage" in row and not isinstance(row["coverage"], dict):
        raise ValueError("invalid coverage")
    for key in ("genre", "note"):
        if key in row and not isinstance(row[key], str):
            raise ValueError(f"invalid {key}")
    if "genre" in row and not row["genre"].strip():
        raise ValueError("empty genre")


def text_list(values, allow_empty=False):
    return (isinstance(values, list) and (allow_empty or bool(values))
            and all(isinstance(value, str) and value.strip() for value in values))


def check_knowledge(row):
    required = {
        "schema_version", "id", "record_type", "title", "discipline", "language",
        "claim_type", "topics", "summary", "source_refs",
    }
    if not required <= row.keys() <= required | {"aliases", "scope", "observations", "frameworks",
                                                  "verification_status", "claim_relations", "legal"}:
        raise ValueError("invalid knowledge fields")
    if row["claim_type"] not in CLAIM_TYPES or row["language"] not in {"zh", "en"}:
        raise ValueError("invalid claim type or language")
    if not isinstance(row["summary"], str) or not row["summary"].strip() or len(row["summary"]) > 1600:
        raise ValueError("knowledge summaries must have 1–1600 characters")
    if not text_list(row["topics"]) or not text_list(row.get("aliases", []), allow_empty=True):
        raise ValueError("invalid topics or aliases")
    if "scope" in row and (not isinstance(row["scope"], str) or not row["scope"].strip()):
        raise ValueError("invalid scope")
    if "frameworks" in row and (
        not text_list(row["frameworks"]) or set(row["frameworks"]) - FRAMEWORKS.keys()
        or len(set(row["frameworks"])) != len(row["frameworks"])
    ):
        raise ValueError("invalid study frameworks")
    if "observations" in row:
        check_observations(row["observations"])
    if "verification_status" in row and row["verification_status"] not in VERIFICATION_STATES:
        raise ValueError("unknown verification status")
    if "claim_relations" in row:
        check_claim_relations(row["claim_relations"])
    if (row["claim_type"] == "legal_rule") != ("legal" in row):
        raise ValueError("legal rules require the legal version fields")
    if "legal" in row:
        check_legal_rule(row["legal"])
    refs = row["source_refs"]
    if not isinstance(refs, list) or not refs:
        raise ValueError("missing source references")
    for ref in refs:
        if (not isinstance(ref, dict) or set(ref) != {"source_id", "locator"}
                or not ID_PATTERN.fullmatch(ref["source_id"]) or not ref["source_id"].startswith("s-")
                or not isinstance(ref["locator"], str) or not ref["locator"].strip()):
            raise ValueError("invalid source reference")


def check_legal_rule(rule):
    text_fields = {"jurisdiction", "legal_authority", "law_name", "article_number", "official_source_url"}
    date_fields = {"promulgated_at", "effective_from", "effective_to", "verified_at"}
    if not isinstance(rule, dict) or rule.keys() != text_fields | date_fields | {"amendment_status"}:
        raise ValueError("invalid legal version fields")
    if any(not isinstance(rule[field], str) or not rule[field].strip() for field in text_fields):
        raise ValueError("invalid legal attribution or locator")
    if not rule["official_source_url"].startswith("https://"):
        raise ValueError("official legal source requires HTTPS")
    if rule["amendment_status"] not in {"original", "amended", "repealed", "expired", "unknown"}:
        raise ValueError("invalid legal amendment status")
    dates = {}
    for key in date_fields:
        value = rule[key]
        if value is None and key != "verified_at":
            continue
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError("invalid legal date")
        dates[key] = date.fromisoformat(value)
    if {"effective_from", "effective_to"} <= dates.keys() and dates["effective_to"] < dates["effective_from"]:
        raise ValueError("legal effective interval is reversed")


def check_claim_relations(relations):
    if not isinstance(relations, list) or not relations:
        raise ValueError("invalid claim relations")
    keys = set()
    fields = {"target_id", "predicate", "relation_origin", "verification_status", "scope"}
    for relation in relations:
        if not isinstance(relation, dict) or relation.keys() != fields:
            raise ValueError("invalid claim relation fields")
        target = relation["target_id"]
        predicate = relation["predicate"]
        if not isinstance(target, str) or not ID_PATTERN.fullmatch(target) or not target.startswith("k-"):
            raise ValueError("invalid claim relation target")
        if predicate not in RELATION_PREDICATES or (target, predicate) in keys:
            raise ValueError("invalid or duplicate relation predicate")
        if relation["relation_origin"] not in {"editorial_analysis", "source_explicit"}:
            raise ValueError("invalid claim relation origin")
        if relation["verification_status"] not in {"source_grounded", "unverified"}:
            raise ValueError("invalid claim relation verification status")
        if not isinstance(relation["scope"], str) or not relation["scope"].strip():
            raise ValueError("missing claim relation scope")
        keys.add((target, predicate))


def check_observations(observations):
    if not isinstance(observations, list) or not observations:
        raise ValueError("missing observations")
    for item in observations:
        fields = {"measure", "value", "unit", "period", "aggregation"}
        if not isinstance(item, dict) or item.keys() != fields:
            raise ValueError("invalid observation fields")
        value = item["value"]
        if type(value) not in {int, float} or not math.isfinite(value):
            raise ValueError("invalid observation value")
        if item["aggregation"] not in {"flow", "stock"}:
            raise ValueError("invalid observation aggregation")
        if not text_list([item[key] for key in ("measure", "unit", "period")]):
            raise ValueError("missing observation context")


def write_release(path, rows, machine_index=False):
    groups = defaultdict(list)
    for row in rows:
        group = "来源" if row["record_type"] == "source" else row["discipline"]
        groups[group].append(row)
    files = []
    source_locations = {}
    locations = {}
    framework_locations = defaultdict(list)
    for group, records in sorted(groups.items()):
        records.sort(key=lambda row: (normalize(row["title"]), row["id"]))
        payload = bytearray()
        shard = []
        number = 1
        for row in records:
            line = json_bytes(row)
            if len(line) > SHARD_BYTES:
                raise ValueError(f"{row['id']} exceeds shard size")
            if len(payload) + len(line) > SHARD_BYTES:
                files.append(write_shard(path, group, number, payload, shard))
                payload = bytearray()
                shard = []
                number += 1
            payload.extend(line)
            shard.append(row)
            location = [f"{group}/{number:03d}.jsonl", len(shard)]
            locations[row["id"]] = location
            if group == "来源":
                source_locations[row["id"]] = location
            for framework in row.get("frameworks", []):
                framework_locations[framework].append({"id": row["id"], "title": row["title"], "location": location})
        files.append(write_shard(path, group, number, payload, shard))

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "encoding": "UTF-8",
        "counts": dict(sorted(Counter(row["record_type"] for row in rows).items())),
        "source_status": dict(sorted(Counter(
            row["status"] for row in rows if row["record_type"] == "source"
        ).items())),
        "source_types": dict(sorted(Counter(
            row["source_type"] for row in rows if row["record_type"] == "source"
        ).items())),
        "claim_types": dict(sorted(Counter(
            row["claim_type"] for row in rows if row["record_type"] == "knowledge"
        ).items())),
        "files": files,
        "source_locations": dict(sorted(source_locations.items())),
    }
    if framework_locations:
        manifest["frameworks"] = {
            key: {"title": FRAMEWORKS[key], "rows": len(records), "entries": records}
            for key, records in sorted(framework_locations.items())
        }
    if machine_index:
        from knowledge_model import write_machine_index

        write_machine_index(path, manifest, rows, locations)
    (path / "范围.json").write_bytes(json_bytes(manifest))
    lines = [
        "# 读取索引", "", "按问题选择学科分片，再用记录的来源 ID 查询来源表。",
        "学科条目带证据位置。用范围文件的 `source_locations` 从来源 ID 查对应分片和行号。", "",
        "[范围与校验信息](范围.json)", "", "| 学科或记录类型 | JSONL | 行数 | 常见主题 |",
        "| --- | --- | ---: | --- |",
    ]
    if framework_locations:
        lines[3:3] = ["按 [学习体系](../体系索引.md) 阅读，并用范围文件的 frameworks 查看条目位置。", ""]
    if machine_index:
        lines[3:3] = ["[机器索引与质量报告](范围.json) · [检索协议](../检索协议.md)", ""]
    for entry in files:
        file = entry["file"]
        topics = "、".join(entry["topics"]).replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {entry['group']} | [{Path(file).stem}]({file}) | {entry['rows']} | {topics} |")
    (path / "索引.md").write_bytes(("\n".join(lines) + "\n").encode())


def write_shard(path, group, number, payload, rows):
    relative = f"{group}/{number:03d}.jsonl"
    file = path / relative
    file.parent.mkdir(exist_ok=True)
    file.write_bytes(payload)
    topics = Counter(topic for row in rows for topic in row.get("topics", []))
    ranked = sorted(topics, key=lambda name: (-topics[name], normalize(name)))[:7]
    return {
        "group": group, "file": relative, "rows": len(rows), "bytes": len(payload),
        "sha256": digest(payload), "topics": ranked,
    }


def release_rows(path):
    files = sorted(file for file in path.glob("*/*.jsonl") if file.parent.name != "机器")
    if not files:
        raise ValueError(f"{path} does not have any JSONL shards")
    return [row for file in files for row in read_rows(file)]


def verify(path):
    rows = release_rows(path)
    validate(rows)
    with tempfile.TemporaryDirectory(prefix="third-brain-verify-") as scratch:
        expected = Path(scratch)
        manifest = json.loads((path / '范围.json').read_bytes())
        write_release(expected, rows, machine_index='machine_index' in manifest)
        names = {file.relative_to(expected) for file in expected.rglob("*") if file.is_file()}
        actual = {file.relative_to(path) for file in path.rglob("*") if file.is_file()}
        if actual != names or any((path / name).read_bytes() != (expected / name).read_bytes() for name in names):
            raise ValueError("shards, counts, hashes or index differ from the canonical release")
    return rows


def publish(batch, preserve_existing_sources=False):
    RELEASE.parent.mkdir(parents=True, exist_ok=True)
    lock = RELEASE.parent / ".发布锁"
    lock.mkdir()
    try:
        current = verify(RELEASE) if RELEASE.exists() else []
        updates = list(read_rows(batch)) if batch is not None else []
        update_ids = [row.get("id") for row in updates]
        if (batch is not None and not updates) or len(set(update_ids)) != len(update_ids):
            raise ValueError("batch must contain distinct IDs and at least one record")
        by_id = {row["id"]: row for row in current}
        if preserve_existing_sources:
            for row in updates:
                existing = by_id.get(row["id"])
                if row.get("record_type") == "source" and existing:
                    if (existing.get("record_type") != "source"
                            or existing.get("provenance", {}).get("url") != row.get("provenance", {}).get("url")):
                        raise ValueError("existing source identity differs")
            updates = [row for row in updates
                       if not (row.get("record_type") == "source" and row["id"] in by_id)]
        if batch is not None and all(row == by_id.get(row["id"]) for row in updates):
            return current
        by_id.update((row["id"], row) for row in updates)
        merged = list(by_id.values())
        validate(merged)
        scratch = Path(tempfile.mkdtemp(prefix=".生成-", dir=RELEASE.parent))
        previous = scratch / "previous"
        installed = False
        try:
            staged = scratch / "staged"
            staged.mkdir()
            write_release(staged, merged, machine_index=True)
            verify(staged)
            rename_release(staged, previous)
            installed = True
        finally:
            if installed or not previous.exists():
                shutil.rmtree(scratch)
        return merged
    finally:
        lock.rmdir()


def rename_release(staged, previous):
    try:
        if RELEASE.exists():
            RELEASE.rename(previous)
        staged.rename(RELEASE)
    except BaseException:
        if previous.exists() and not RELEASE.exists():
            previous.rename(RELEASE)
        raise


def terms(value):
    result = set()
    for word in TERMS.findall(normalize(value)):
        if "\u3400" <= word[0] <= "\u9fff" and len(word) > 1:
            result.update(word[index:index + 2] for index in range(len(word) - 1))
        else:
            result.add(word)
    return result


def rank_baseline(query, discipline=None, framework=None):
    wanted = terms(query)
    if not wanted:
        raise ValueError("enter a keyword or question")
    scored = []
    for file in sorted(RELEASE.glob("*/*.jsonl")):
        if file.parent.name in {"来源", "机器"} or discipline and file.parent.name != discipline:
            continue
        for number, row in enumerate(read_rows(file), 1):
            if framework and framework not in row.get("frameworks", []):
                continue
            labels = " ".join([row["title"], *row.get("aliases", []), *row["topics"]])
            label_match = wanted & terms(labels)
            summary_match = wanted & terms(row["summary"])
            score = 3 * len(label_match) + len(summary_match)
            if score:
                if normalize(query) in normalize(labels):
                    score += 6
                scored.append((-score, file.relative_to(ROOT).as_posix(), number, row))
    return sorted(scored)


def search(query, discipline, limit, budget, framework=None):
    remaining = budget
    emitted = 0
    for score, file, number, row in rank_baseline(query, discipline, framework):
        characters = len(row["title"]) + len(row["summary"])
        if characters > remaining:
            continue
        hit = {"file": file, "line": number, "score": -score, "record": row}
        sys.stdout.buffer.write(json_bytes(hit))
        remaining -= characters
        emitted += 1
        if emitted == limit:
            break


def main():
    parser = argparse.ArgumentParser(description="第三大脑 JSONL 发布与检索")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("verify")
    commands.add_parser("reindex", help="从当前已验证的 JSONL 重建发布索引")
    publisher = commands.add_parser("publish")
    publisher.add_argument("batch", type=Path, help="审核后的 UTF-8 JSONL 增量")
    publisher.add_argument("--preserve-existing-sources", action="store_true",
                           help="保留已存在且 URL 一致的来源记录")
    finder = commands.add_parser("find")
    finder.add_argument("query")
    finder.add_argument("--discipline", choices=sorted(DISCIPLINES))
    finder.add_argument("--framework", choices=sorted(FRAMEWORKS))
    finder.add_argument("--limit", type=int, default=8)
    finder.add_argument("--budget", type=int, default=3000, help="上限为命中标题与摘要的总字符数")
    args = parser.parse_args()
    try:
        if args.command == "find":
            if args.limit <= 0 or args.budget <= 0:
                parser.error("--limit and --budget must be greater than zero")
            search(args.query, args.discipline, args.limit, args.budget, args.framework)
            return
        if args.command == "publish":
            rows = publish(args.batch, args.preserve_existing_sources)
        elif args.command == "reindex":
            rows = publish(None)
        else:
            rows = verify(RELEASE)
        counts = Counter(row["record_type"] for row in rows)
        print(f"Verified {counts['knowledge']} knowledge records, {counts['source']} sources")
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
