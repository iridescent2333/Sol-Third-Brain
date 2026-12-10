"""Evaluate local retrieval against versioned, independently assigned relevance IDs."""
import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
from statistics import median
import tempfile
from time import perf_counter

from knowledge import RELEASE, ROOT, digest, json_bytes, read_rows, verify
from retrieval import rank, refresh


def measure(db, engine, queries, known, limit, repeats, *, filters=True):
    timings = []
    scores = []
    unanswered = []
    for case in queries:
        wanted = set(case["relevant"])
        if not wanted <= known:
            raise ValueError(f"fixture references unknown knowledge: {case['query']}")
        for _ in range(repeats):
            started = perf_counter()
            discipline = case.get("discipline") if filters else None
            framework = case.get("framework") if filters else None
            result = rank(db, case["query"], engine, discipline, framework)
            timings.append((perf_counter() - started) * 1000)
        hits = [hit[3] for hit in result[:limit]]
        if not wanted:
            unanswered.append(not hits)
            continue
        positions = [i for i, hit in enumerate(hits, 1) if hit["id"] in wanted]
        hit_evidence = sum(len(hit["source_refs"]) for hit in hits if hit["id"] in wanted)
        dcg = sum(1 / math.log2(i + 1) for i in positions)
        ideal = sum(1 / math.log2(i + 1) for i in range(1, min(limit, len(wanted)) + 1))
        scores.append({"query": case["query"], "precision": len(positions) / limit,
                       "recall": len(positions) / len(wanted),
                       "rr": 1 / positions[0] if positions else 0, "ndcg": dcg / ideal,
                       "evidence_hit": int(hit_evidence > 0)})
    return {
        **{name: round(sum(row[name] for row in scores) / len(scores), 6)
           for name in ("precision", "recall", "rr", "ndcg", "evidence_hit")},
        "unanswerable_zero_hits": sum(unanswered), "unanswerable_count": len(unanswered),
        "p50_ms": round(median(timings), 3),
        "p95_ms": round(sorted(timings)[math.ceil(.95 * len(timings)) - 1], 3),
        "failed_queries": [row["query"] for row in scores if row["recall"] == 0],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.k < 1 or args.repeats < 1:
        parser.error("k and repeats must be positive")
    fixture = ROOT / "评估" / "queries.v1.jsonl"
    queries = list(read_rows(fixture))
    rows = verify(RELEASE)
    known = {row["id"] for row in rows if row["record_type"] == "knowledge"}
    with tempfile.TemporaryDirectory(prefix="third-brain-benchmark-") as temp:
        cache = Path(temp) / "index.sqlite3"
        with closing(sqlite3.connect(cache)) as db:
            started = perf_counter()
            cold = refresh(db)
            cold_ms = (perf_counter() - started) * 1000
            started = perf_counter()
            no_change = refresh(db)
            noop_ms = (perf_counter() - started) * 1000
            metrics = {engine: measure(db, engine, queries, known, args.k, args.repeats)
                       for engine in ("baseline", "fts", "rrf")}
            metrics["fts_without_filters"] = measure(db, "fts", queries, known, args.k, args.repeats, filters=False)
        result = {
            "k": args.k, "repeats": args.repeats, "queries": len(queries),
            "answerable_queries": sum(bool(case["relevant"]) for case in queries),
            "fixture_sha256": digest(fixture.read_bytes()),
            "release_manifest_sha256": digest((RELEASE / "范围.json").read_bytes()),
            "index": {"sqlite_version": sqlite3.sqlite_version, "cold_ms": round(cold_ms, 3),
                      "warm_refresh_ms": round(noop_ms, 3), "cold_shards": cold["updated_shards"],
                      "warm_shards": no_change["updated_shards"], "bytes": cache.stat().st_size},
            "results": metrics, "model_calls": 0,
        }
    formatted = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.write_text(formatted, encoding="utf-8", newline="\n")
    print(formatted, end="")


if __name__ == "__main__":
    main()
