"""Offline regression tests for the noon worker and semantic staging."""
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import bili_noon as noon
import bili_transcribe as transcription

A, B, C = "BV0000000001", "BV0000000002", "BV0000000003"


class NoonTests(unittest.TestCase):
    def test_clip_frontmatter_is_prioritized_without_body_links(self):
        with tempfile.TemporaryDirectory() as folder:
            raw=Path(folder)
            (raw/"clip.md").write_text(f"---\nsource: https://www.bilibili.com/video/{A}/?p=3\n---\nsource: https://www.bilibili.com/video/{B}/",encoding="utf8")
            state={"queue":{},"last_lane":"new"}
            ids=noon.prioritize(state,{},noon.now(),raw)
            self.assertEqual(ids,{A})
            self.assertEqual(state["queue"][A]["priority"],0)
            self.assertEqual(len(list(noon.choose(state,ids,noon.limits()))),1)
            state["queue"][A]["status"]="blocked"
            self.assertFalse(list(noon.choose(state,ids,noon.limits())))


    def test_multipart_resume_and_layout_change(self):
        view={"pages":[dict(page=n,cid=n+100,duration=100) for n in range(1,7)]}
        with tempfile.TemporaryDirectory() as directory, patch.object(transcription,"HOME",Path(directory)), \
                patch.object(transcription,"get_view",return_value=view), \
                patch.object(transcription.time,"sleep"), \
                patch.object(transcription,"official_subtitles",return_value=None):
            first=transcription.transcribe(A,None,scheduled=True)
            self.assertEqual(first["missing_pages"],[1,2,3,4])
            self.assertEqual(first["status"],"pages_deferred")
            last=transcription.transcribe(A,None,scheduled=True,cursor=first["next_cursor"])
            self.assertEqual(last["missing_pages"],[5,6])
            self.assertEqual(last["next_cursor"],"")
            view["pages"][0]["cid"]=500
            restart=transcription.transcribe(A,None,scheduled=True,cursor=first["next_cursor"])
            self.assertEqual(restart["missing_pages"],[1,2,3,4])

    def test_migration_dedup_and_fair_resume(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(noon, "HOME", Path(directory)):
            noon.save(noon.HOME / "daily-queue.json", {"schema_version": 1, "known": [A],
                "baseline_at": "2026-12-01T10:00:00+08:00", "queue": {},
                "undated_discoveries": [C]})
            state = noon.load_queue()
            row = {"seconds": 301, "score": 2, "favorited_at": "2026-12-11T12:00:00+08:00"}
            first, second = noon.ACCOUNTS
            current = {A: {first: row, second: row}, B: {second: row}, C: {first: row}}
            when = datetime(2026, 12, 11, 8, tzinfo=timezone.utc)
            self.assertEqual(noon.discover(state, current, {}, when), {"historical": 2, "new": 1})
            self.assertEqual(noon.discover(state, current, {}, when), {})
            self.assertEqual(state["legacy"]["undated_discoveries"], [C])
            result = list(noon.choose(state, current, {"max_retries": 3}))
            self.assertEqual([item["lane"] for item in result], ["backlog", "new", "backlog"])
            state["queue"][A]["status"] = "blocked"
            self.assertEqual(len(list(noon.choose(state, current, {"max_retries": 3}))), 2)

    def test_transcript_cue_roundtrip_keeps_words_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(noon, "HOME", Path(directory)):
            segment = {"start": 1.25, "end": 2.25, "text": "不  等于；仅当 x ≥ 2"}
            source = {"schema_version": 1, "bvid": A, "part_count": 2,
                      "completeness": "selected_parts_text_available_unreviewed",
                      "parts": [{"page": 1, "cid": 3, "duration_seconds": 59,
                                 "language": "zh", "method": "local_asr",
                                 "segments": [segment, segment]}]}
            noon.save(noon.HOME / "transcripts" / f"{A}.json", source)
            bundle = noon.transcript_bundle(A, None, None)
            self.assertFalse(bundle["complete_parts"])
            self.assertEqual(bundle["segments"], 1)
            path = noon.HOME / "pending_semantic_review" / f"{A}.jsonl"
            cue = json.loads(path.read_bytes())
            index = noon.read(path.with_suffix(".coverage.json"))
            self.assertEqual(index["chunks"][0]["segment_ids"], [cue["segment_id"]])
            self.assertEqual(cue["original_text"], segment["text"])
            self.assertIn("仅当 x ≥ 2", cue["normalized_text"])
            stamp = path.stat().st_mtime_ns
            self.assertEqual(noon.transcript_bundle(A, None, bundle), bundle)
            self.assertEqual(path.stat().st_mtime_ns, stamp)

    def test_eligibility_uses_sum_and_keeps_short_parts(self):
        def part(page, seconds):
            return {"page": page, "duration": seconds, "cid": page + 10, "part": f"P{page}"}
        def caption(*args, permitted):
            self.assertTrue(permitted)
            return {"method": "official_subtitle", "language": "zh",
                    "segments": [{"start": 0, "end": 1, "text": "测试"}]}
        view = {"title": "合成测试", "owner": {"name": "fixture"}, "pages": [part(1, 60), part(2, 240)]}
        with tempfile.TemporaryDirectory() as directory, patch.object(transcription, "HOME", Path(directory)), \
                patch.object(transcription, "get_view", return_value=view), \
                patch.object(transcription, "official_subtitles", side_effect=caption) as fetch:
            model = Path(directory)
            self.assertEqual(transcription.transcribe(A, model, scheduled=True)["status"], "excluded_duration")
            fetch.assert_not_called()
            view["pages"][1]["duration"] += 1
            noon.save(model / "asr-authorizations.json",
                      {f"{A}:11": {"caption_permission_basis": "fixture"},
                       f"{A}:12": {"caption_permission_basis": "fixture"}})
            self.assertEqual(transcription.transcribe(A, model, scheduled=True)["parts_available"], 2)
            self.assertEqual(fetch.call_count, 2)
            transcription.transcribe(A, model, scheduled=True)
            self.assertEqual(fetch.call_count, 2)

    def test_asr_checkpoints_resume_without_inference_repetition(self):
        class Model:
            def transcribe(self, audio, **options):
                cue = SimpleNamespace(start=1, end=2, text="证据", avg_logprob=-.4, no_speech_prob=.01)
                return iter([cue]), SimpleNamespace(language="zh")

        def fake_decode(audio, begin, end):
            return range(end - begin)

        with tempfile.TemporaryDirectory() as directory, patch.object(transcription, "HOME", Path(directory)), \
                patch.object(transcription, "decode_window", side_effect=fake_decode) as decode:
            model_path = Path(directory)
            (model_path / "model.bin").write_bytes(b"fixture")
            part = {"cid": 21, "duration": 130}
            audio = model_path / "fixture.wav"
            arguments = (A, part, Model(), model_path, audio, "a" * 64)
            result, spent = transcription.scheduled_audio_text(*arguments, 70)
            self.assertIsNone(result)
            self.assertEqual(spent, 70)
            result, spent = transcription.scheduled_audio_text(*arguments, 60)
            self.assertEqual(spent, 60)
            self.assertEqual([row["start"] for row in result["segments"]], [1, 61, 71])
            self.assertEqual(decode.call_count, 3)

    def test_worker_timeout_and_lock_recovery(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(noon, "HOME", Path(directory)):
            path = noon.HOME / "test.lock"
            with noon.local_lock(path):
                with self.assertRaises(OSError), noon.local_lock(path):
                    self.fail("duplicate acquired lock")
            with noon.local_lock(path):
                started = time.monotonic()
                with self.assertRaises(subprocess.TimeoutExpired):
                    noon.stage(["-c", "import time; time.sleep(30)"], .2, {"stages": 0})
                self.assertLess(time.monotonic() - started, 5)
            with noon.local_lock(path):
                self.assertTrue(path.is_file())


if __name__ == "__main__":
    unittest.main()
