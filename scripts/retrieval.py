"""Local, reproducible search and citation expansion for the published corpus."""
from __future__ import annotations

import argparse
from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as InvalidBase64
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys

from knowledge import DISCIPLINES, FRAMEWORKS, RELEASE, ROOT, digest, json_bytes, rank_baseline, stable_id, terms

CACHE = ROOT / "仅本机" / "index" / "knowledge-v1.sqlite3"


def encoded_terms(value):
    return [word.encode("utf-8").hex() for word in sorted(terms(value))]


def refresh(db, release=RELEASE):
    manifest = json.loads((release / "范围.json").read_bytes())
    current = {}
    for item in manifest["files"]:
        group, path = item["group"], item["file"]
        if group not in DISCIPLINES | {"来源"} or not re.fullmatch(re.escape(group) + r"/[0-9]+\.jsonl", path):
            raise ValueError("unexpected path in release manifest")
        if group != "来源":
            current[path] = item["sha256"]
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("CREATE TABLE IF NOT EXISTS shards (path TEXT PRIMARY KEY, sha TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS records (id TEXT PRIMARY KEY, path TEXT NOT NULL, "
                   "line INTEGER NOT NULL, discipline TEXT NOT NULL, body TEXT NOT NULL)")
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(id UNINDEXED, labels, body)")
        previous = dict(db.execute("SELECT path, sha FROM shards"))
        removed = sorted(previous.keys() - current.keys())
        changed = sorted(path for path in current if current[path] != previous.get(path))
        for path in removed + changed:
            db.execute("DELETE FROM search WHERE id IN (SELECT id FROM records WHERE path = ?)", (path,))
            db.execute("DELETE FROM records WHERE path = ?", (path,))
            db.execute("DELETE FROM shards WHERE path = ?", (path,))
        for path in changed:
            source = release / path
            if not source.resolve().is_relative_to(release.resolve()):
                raise ValueError("shard resolves outside the release")
            data = source.read_bytes()
            if digest(data) != current[path]:
                raise ValueError("shard hash differs from release manifest")
            for number, line in enumerate(data.splitlines(), 1):
                row = json.loads(line)
                if row["record_type"] != "knowledge" or row["discipline"] != path.split("/")[0]:
                    raise ValueError("unexpected row in knowledge shard")
                labels = " ".join([row["title"], *row["topics"], *row.get("aliases", [])])
                body = " ".join([row["summary"], row.get("scope", "")])
                db.execute("INSERT INTO records VALUES (?, ?, ?, ?, ?)",
                           (row["id"], path, number, row["discipline"], line.decode("utf-8")))
                db.execute("INSERT INTO search VALUES (?, ?, ?)",
                           (row["id"], " ".join(encoded_terms(labels)), " ".join(encoded_terms(body))))
            db.execute("INSERT INTO shards VALUES (?, ?)", (path, current[path]))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return {"removed_shards": len(removed), "updated_shards": len(changed), "manifest": manifest}


def rank_fts(db, query, discipline=None, framework=None):
    search = " OR ".join(encoded_terms(query)[:128])
    if not search:
        return []
    sql = ("SELECT bm25(search, 0, 4, 1), records.path, records.line, records.body "
           "FROM search JOIN records ON records.id = search.id WHERE search MATCH ?")
    args = [search]
    if discipline:
        sql += " AND records.discipline = ?"
        args.append(discipline)
    sql += " ORDER BY 1, records.path, records.line"
    ranked = []
    for score, path, line, body in db.execute(sql, args):
        row = json.loads(body)
        if not framework or framework in row.get("frameworks", []):
            ranked.append((score, (RELEASE / path).relative_to(ROOT).as_posix(), line, row))
    return ranked


def rank(db, query, engine, discipline=None, framework=None):
    if engine == "baseline":
        return rank_baseline(query, discipline, framework) if terms(query) else []
    lexical = rank_fts(db, query, discipline, framework)
    if engine == "fts":
        return lexical
    entries, scores = {}, {}
    for ranking in (lexical, rank_baseline(query, discipline, framework) if terms(query) else []):
        for position, (_, path, line, row) in enumerate(ranking, 1):
            key = row["id"]
            entries[key] = (path, line, row)
            scores[key] = scores.get(key, 0.0) + 1 / (60 + position)
    return [(-scores[key], *entries[key]) for key in sorted(entries, key=lambda key: (-scores[key], key))]


def resource(path, line):
    if not path.resolve().is_relative_to(RELEASE.resolve()) or type(line) is not int or line < 1:
        raise ValueError("invalid release location")
    return json.loads(path.read_bytes().splitlines()[line - 1])


def expand_hit(hit, manifest):
    score, path, line, row = hit
    citations = []
    for ref in row["source_refs"]:
        source_path, source_line = manifest["source_locations"][ref["source_id"]]
        source = resource(RELEASE / source_path, source_line)
        if source["id"] != ref["source_id"]:
            raise ValueError("source location does not match reference")
        citations.append({**ref, "evidence_id": stable_id("e", source["id"], ref["locator"]),
                          "title": source["title"], "source_status": source["status"],
                          "source_tier": source["source_tier"], "provenance": source["provenance"]})
    return {"file": path, "line": line, "score": -score, "record": row, "citations": citations}


def context_rows(ranked, manifest, limit, budget):
    emitted = 0
    for hit in ranked:
        payload = json_bytes(expand_hit(hit, manifest))
        if len(payload) > budget:
            continue
        yield payload
        budget -= len(payload)
        emitted += 1
        if emitted == limit:
            break


def find_id(manifest, identifier):
    machine = manifest.get("machine_index")
    if not machine:
        raise ValueError("run knowledge.py reindex to generate the ID index")
    if identifier in manifest["source_locations"]:
        path, line = manifest["source_locations"][identifier]
        record = resource(RELEASE / path, line)
        if record["id"] != identifier:
            raise ValueError("source location does not match ID")
        return [], {"file": path, "line": line, "record": record}
    for shard in machine["files"]["records"]:
        if not shard["first"] <= identifier <= shard["last"]:
            continue
        index_path = RELEASE / shard["path"]
        if not index_path.resolve().is_relative_to((RELEASE / "机器").resolve()):
            raise ValueError("unexpected ID index path")
        for raw in index_path.read_bytes().splitlines():
            index_row = json.loads(raw)
            if index_row["id"] == identifier:
                path, line = index_row["location"]
                record = resource(RELEASE / path, line)
                if record["id"] != identifier:
                    raise ValueError("knowledge location does not match ID")
                return [(0, (RELEASE / path).relative_to(ROOT).as_posix(), line, record)], None
    return [], None


def machine_rows(manifest, dataset):
    for shard in manifest["machine_index"]["files"][dataset]:
        path = RELEASE / shard["path"]
        if not path.resolve().is_relative_to((RELEASE / "机器").resolve()):
            raise ValueError("unexpected machine index path")
        raw = path.read_bytes()
        if digest(raw) != shard["sha256"]:
            raise ValueError("machine index changed during read")
        yield from map(json.loads, raw.splitlines())


def structured_search(ranked, manifest, snapshot, args):
    signature = digest(json_bytes([snapshot, args.query, args.engine, args.discipline, args.framework]))
    start = 0
    if args.cursor:
        try:
            cursor_args = json.loads(urlsafe_b64decode(args.cursor))
            if (not isinstance(cursor_args, list) or len(cursor_args) != 2
                    or cursor_args[0] != signature or type(cursor_args[1]) is not int
                    or not 0 < cursor_args[1] < len(ranked)):
                raise ValueError("cursor does not match this query and snapshot")
            start = cursor_args[1]
        except (InvalidBase64, UnicodeError, json.JSONDecodeError) as error:
            raise ValueError("invalid cursor") from error

    graphs = manifest["machine_index"]["files"]
    edges = list(machine_rows(manifest, "relations")) if "relations" in graphs else []
    result = {"query": args.query, "snapshot_id": snapshot,
              "coverage_scope": {"candidate_count": len(ranked), "engine": args.engine,
                                 "discipline": args.discipline, "framework": args.framework},
              "knowledge_ids": [], "results": [], "evidence": [], "related_concepts": [],
              "relations": [], "conflicts": [],
              "missing_information": ["relation_review_is_partial"],
              "truncated": False, "next_cursor": None}

    def render(accepted):
        next_index = start + len(accepted)
        evidence = {cite["evidence_id"]: cite for row in accepted for cite in row["citations"]}
        ids = [row["record"]["id"] for row in accepted]
        related = [edge for edge in edges if edge["subject_id"] in ids or edge["object_id"] in ids]
        result.update(knowledge_ids=ids, results=accepted, relations=related,
                      conflicts=[edge for edge in related if edge["predicate"] == "contradicts"],
                      evidence=list(evidence.values()),
                      related_concepts=sorted({topic for row in accepted for topic in row["record"]["topics"]}),
                      truncated=next_index < len(ranked),
                      next_cursor=(urlsafe_b64encode(json_bytes([signature, next_index])).decode("ascii")
                                   if next_index < len(ranked) and accepted else None))
        return json_bytes(result)

    if not ranked:
        result["missing_information"].append("no_matching_published_record")
        payload = render([])
    else:
        accepted = []
        payload = b""
        for hit in ranked[start:start + args.limit]:
            candidate = expand_hit(hit, manifest)
            data = render([*accepted, candidate])
            if len(data) > args.budget_bytes:
                break
            accepted.append(candidate)
            payload = data
        if not accepted:
            raise ValueError("output budget too small for the next record with evidence")
    if len(payload) > args.budget_bytes:
        raise ValueError("output budget too small")
    return payload


def adjacent_claims(manifest, identifier):
    if "relations" not in manifest["machine_index"]["files"]:
        return []
    return [row for row in machine_rows(manifest, "relations")
            if identifier in {row["subject_id"], row["object_id"]}]


def lookup_view(manifest, snapshot, args):
    view = args.view
    payload = {"snapshot_id": snapshot, "view": view, "id": args.id, "truncated": False}
    if view == "stats":
        quality = manifest["machine_index"]["files"]["quality"]
        raw = (RELEASE / quality["path"]).read_bytes()
        if digest(raw) != quality["sha256"]:
            raise ValueError("quality report changed during read")
        payload["statistics"] = json.loads(raw)
    elif view == "manifest":
        payload["manifest"] = {key: manifest[key] for key in
                               ("schema_version", "counts", "files", "machine_index")}
    elif view == "evidence":
        match = next((row for row in machine_rows(manifest, "evidence") if row["id"] == args.id), None)
        if match:
            _, source = find_id(manifest, match["source_id"])
            match["source"] = source
        payload["evidence"] = match
    elif view == "topic":
        match = next((row for row in machine_rows(manifest, "topics")
                      if args.id in {row["id"], row["label"]}), None)
        if match:
            payload["truncated"] = len(match["knowledge_ids"]) > args.limit
            match["knowledge_ids"] = match["knowledge_ids"][:args.limit]
        payload["topic"] = match
    elif view == "conflicts":
        related = [edge for edge in adjacent_claims(manifest, args.id)
                   if edge["predicate"] in {"contradicts", "qualifies", "alternative_to", "critiques"}]
        payload["conflicts"] = related[:args.limit]
        payload["truncated"] = len(related) > args.limit
        payload["status"] = "partial_review"
    else:
        ranked, source = find_id(manifest, args.id)
        topics = set(ranked[0][3]["topics"]) if ranked else set()
        neighbors = {}
        for row in machine_rows(manifest, "topics"):
            if row["label"] in topics:
                for related in row["knowledge_ids"]:
                    if related != args.id:
                        neighbors.setdefault(related, []).append(row["label"])
        ids = sorted(neighbors, key=lambda related: (-len(neighbors[related]), related))
        edges = adjacent_claims(manifest, args.id)
        payload["relations"] = edges[:args.limit]
        payload["neighbors"] = [{"knowledge_id": related, "shared_topics": neighbors[related],
                                 "relation_origin": "shared_index_labels",
                                 "verification_status": "retrieval_hint"} for related in ids[:args.limit]]
        payload["truncated"] = len(ids) > args.limit or len(edges) > args.limit
        payload["status"] = "available" if ranked else "source_has_no_topic_view" if source else "missing_id"
    return json_bytes(payload)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query", nargs="?")
    parser.add_argument("--id", help="按稳定 ID 或精确主题读取")
    parser.add_argument("--view", choices=("evidence", "topic", "neighbors", "conflicts", "stats", "manifest"))
    parser.add_argument("--structured", action="store_true", help="返回带快照和游标的 JSON 对象")
    parser.add_argument("--cursor", help="上页 next_cursor")
    parser.add_argument("--engine", choices=("fts", "rrf", "baseline"), default="fts")
    parser.add_argument("--discipline", choices=sorted(DISCIPLINES))
    parser.add_argument("--framework", choices=sorted(FRAMEWORKS))
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--budget-bytes", type=int, default=12000)
    args = parser.parse_args()
    if args.limit < 1 or args.budget_bytes < 1:
        parser.error("output limits must be positive")
    if args.view:
        if args.query or args.structured or args.cursor or bool(args.id) == (args.view in {"stats", "manifest"}):
            parser.error("provide an ID or exact topic for this view")
    elif bool(args.query) == bool(args.id) or ((args.structured or args.cursor) and not args.query):
        parser.error("provide a query or ID")
    if args.cursor and not args.structured:
        parser.error("--cursor requires --structured")
    if args.query and not terms(args.query):
        parser.error("query must contain searchable characters")
    try:
        manifest_path = RELEASE / "范围.json"
        if args.view:
            raw = manifest_path.read_bytes()
            payload = lookup_view(json.loads(raw), digest(raw), args)
            if digest(manifest_path.read_bytes()) != digest(raw) or len(payload) > args.budget_bytes:
                raise ValueError("snapshot changed or output budget exceeded")
            sys.stdout.buffer.write(payload)
            return
        if args.id:
            manifest = json.loads((RELEASE / "范围.json").read_bytes())
            ranked, source = find_id(manifest, args.id)
            if source:
                payload = json_bytes(source)
                if len(payload) <= args.budget_bytes:
                    sys.stdout.buffer.write(payload)
            else:
                for payload in context_rows(ranked, manifest, 1, args.budget_bytes):
                    sys.stdout.buffer.write(payload)
            return
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(CACHE, timeout=20)) as db:
            before = digest(manifest_path.read_bytes()) if args.structured else None
            metadata = refresh(db)
            ranked = rank(db, args.query, args.engine, args.discipline, args.framework)
            if args.structured:
                payload = structured_search(ranked, metadata["manifest"], before, args)
                if digest(manifest_path.read_bytes()) != before:
                    raise ValueError("snapshot changed during query, retry")
                sys.stdout.buffer.write(payload)
            else:
                for payload in context_rows(ranked, metadata["manifest"], args.limit, args.budget_bytes):
                    sys.stdout.buffer.write(payload)
    except (OSError, ValueError, IndexError, KeyError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
