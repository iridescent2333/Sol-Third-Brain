"""Snapshot retrieval and evidence relations with real public release records."""
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from knowledge import RELEASE, digest, verify, validate
from retrieval import rank, refresh, structured_search, lookup_view

VIDEO_VIEW = "k-9998f8949ebdace09bc5"
EXPERIMENT = "k-7b77912de7b0c6c03c22"


class SnapshotTests(unittest.TestCase):
    def test_pagination_and_changed_query(self):
        with sqlite3.connect(":memory:") as db:
            manifest = refresh(db)["manifest"]
            raw = (RELEASE / "范围.json").read_bytes()
            args = SimpleNamespace(query="回音室效应", engine="fts", discipline="传播学",
                                   framework=None, cursor=None, limit=1, budget_bytes=14000)
            ranked = rank(db, args.query, args.engine, args.discipline)
            first = json.loads(structured_search(ranked, manifest, digest(raw), args))
            self.assertTrue(first["truncated"])
            self.assertTrue(first["evidence"])
            args.cursor = first["next_cursor"]
            second = json.loads(structured_search(ranked, manifest, digest(raw), args))
            self.assertNotEqual(first["knowledge_ids"], second["knowledge_ids"])
            with self.assertRaisesRegex(ValueError, "cursor"):
                structured_search(ranked, manifest, "different", args)

    def test_graph_reaches_experiment_and_both_evidence_nodes(self):
        raw = (RELEASE / "范围.json").read_bytes()
        manifests = json.loads(raw)
        snapshot = digest(raw)
        args = SimpleNamespace(view="conflicts", id=VIDEO_VIEW, limit=10)
        result = json.loads(lookup_view(manifests, snapshot, args))
        edge = next(row for row in result["conflicts"] if row["subject_id"] == EXPERIMENT)
        self.assertEqual(edge["predicate"], "qualifies")
        self.assertEqual(len(edge["evidence_ids"]), 2)
        for identifier in edge["evidence_ids"]:
            evidence = json.loads(lookup_view(manifests, snapshot,
                                              SimpleNamespace(view="evidence", id=identifier)))["evidence"]
            self.assertTrue(evidence["source"]["record"]["provenance"]["url"].startswith("https://"))

    def test_dangling_relation_rejected(self):
        rows = verify(RELEASE)
        claim = next(row for row in rows if row.get("claim_relations"))
        claim["claim_relations"][0]["target_id"] = "k-00000000000000000000"
        with self.assertRaisesRegex(ValueError, "relation target"):
            validate(rows)


if __name__ == "__main__":
    unittest.main()
