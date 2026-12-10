"""Deterministic, read-only projections of the public knowledge release."""
from collections import Counter, defaultdict
import json


def write_machine_index(path, manifest, records, locations):
    from knowledge import SHARD_BYTES, digest, json_bytes, normalize, stable_id

    directory = path / "机器"
    directory.mkdir()
    sources = {row["id"]: row for row in records if row["record_type"] == "source"}
    claims = [row for row in records if row["record_type"] == "knowledge"]
    evidence = {}
    claims_by_id = {row["id"]: row for row in claims}
    relations = []
    concepts = defaultdict(set)
    lineage = []
    candidate_groups = defaultdict(list)
    for row in sorted(records, key=lambda item: item["id"]):
        revision_hash = digest(json.dumps(row, ensure_ascii=False, allow_nan=False,
                                           sort_keys=True, separators=(",", ":")).encode("utf-8"))
        node = {"id": row["id"], "revision_id": f"{row['id']}@{revision_hash}",
                "content_sha256": revision_hash, "location": locations[row["id"]],
                "record_type": row["record_type"], "access_level": "public_summary", "license": None}
        if row["record_type"] == "knowledge":
            cites = []
            for ref in row["source_refs"]:
                source_id = ref["source_id"]
                evidence_id = stable_id("e", source_id, ref["locator"])
                evidence[evidence_id] = {"id": evidence_id, "source_id": source_id,
                                         "locator": ref["locator"], "relation": "cites",
                                         "source_status": sources[source_id]["status"],
                                         "support_verified": None}
                cites.append(evidence_id)
            review_status = ("automated_subtitle_alignment"
                             if row.get("scope", "").startswith("已通过独立自动字幕证据复核。")
                             else "legacy_unspecified")
            node.update(claim_type=row["claim_type"], evidence_ids=sorted(set(cites)),
                        verification_status=row.get("verification_status", review_status))
            for relation in row.get("claim_relations", []):
                object_id = relation["target_id"]
                relation_id = stable_id("r", row["id"], relation["predicate"], object_id)
                other_refs = claims_by_id[object_id]["source_refs"]
                edge = {"id": relation_id, "subject_id": row["id"], "object_id": object_id,
                        "predicate": relation["predicate"], "relation_origin": relation["relation_origin"],
                        "verification_status": relation["verification_status"], "scope": relation["scope"],
                        "evidence_ids": sorted(set(cites) | {
                            stable_id("e", ref["source_id"], ref["locator"]) for ref in other_refs
                        })}
                revision = digest(json.dumps(edge, ensure_ascii=False, sort_keys=True,
                                             separators=(",", ":")).encode("utf-8"))
                relations.append({**edge, "revision_id": f"{relation_id}@{revision}"})
            candidate_groups[normalize(row["title"])].append(row["id"])
            for label in row["topics"]:
                concepts[label].add(row["id"])
        lineage.append(node)

    topic_rows = [{"id": stable_id("t", label), "label": label, "relation": "tagged_with",
                   "knowledge_ids": sorted(ids)} for label, ids in sorted(concepts.items())]
    review = [{"kind": "same_normalized_title", "ids": sorted(ids), "status": "unreviewed"}
              for ids in candidate_groups.values() if len(ids) > 1]
    coverage = {
        "scope": "validated_public_release",
        "knowledge_units": len(claims), "source_records": len(sources),
        "evidence_pointers": len(evidence), "citation_edges": sum(len(x.get("evidence_ids", [])) for x in lineage),
        "topic_labels": len(topic_rows), "topic_edges": sum(len(x["knowledge_ids"]) for x in topic_rows),
        "discipline_counts": dict(sorted(Counter(row["discipline"] for row in claims).items())),
        "source_provenance_counts": dict(sorted(Counter(
            field for row in sources.values() for field in row["provenance"]
        ).items())),
        "missing": {key: sum(key not in row for row in claims) for key in ("scope", "aliases", "frameworks")},
        "schema_valid_rows": len(records), "dangling_source_ids": 0, "exact_duplicate_claims": 0,
        "claims_with_source_links": len(claims), "same_title_review_groups": len(review),
        "semantic_support_rate": None, "raw_corpus_coverage": None, "fact_accuracy": None,
        "resolved_entities": 0, "verified_conflicts": 0,
    }
    files = {}
    datasets = {"records": lineage, "evidence": sorted(evidence.values(), key=lambda row: row["id"]),
                "topics": topic_rows, "review_queue": review}
    if relations:
        datasets["relations"] = sorted(relations, key=lambda edge: edge["id"])
        coverage["claim_relations"] = len(relations)
        coverage["verified_conflicts"] = sum(edge["predicate"] == "contradicts"
                                             and edge["verification_status"] == "source_grounded"
                                             for edge in relations)
    for name, rows in datasets.items():
        files[name] = []
        buffer = bytearray()
        labels = []
        for row in rows:
            line = json_bytes(row)
            if len(line) > SHARD_BYTES:
                raise ValueError(f"derived {name} row exceeds shard size")
            if len(buffer) + len(line) > SHARD_BYTES:
                files[name].append(output(directory, name, len(files[name]), buffer, labels, digest))
                buffer, labels = bytearray(), []
            buffer.extend(line)
            labels.append(row.get("label", row.get("id")))
        if labels:
            files[name].append(output(directory, name, len(files[name]), buffer, labels, digest))
    quality = json_bytes(coverage)
    (directory / "quality.json").write_bytes(quality)
    files["quality"] = {"path": "机器/quality.json", "rows": 1, "bytes": len(quality), "sha256": digest(quality)}
    schema_path = "../../schemas/record.schema.json"
    manifest["machine_index"] = {"version": 1, "files": files, "canonical_schema": schema_path}


def output(directory, dataset, index, payload, labels, digest):
    name = f"{dataset}-{index + 1:03}.jsonl"
    (directory / name).write_bytes(payload)
    return {"path": f"机器/{name}", "rows": len(labels), "bytes": len(payload), "sha256": digest(payload),
            "first": labels[0], "last": labels[-1]}
