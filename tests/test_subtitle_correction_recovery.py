"""Offline regressions for the subtitle-only, no-reference LLM correction path."""
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

from backend.app import pipeline
from backend.app.gemini_client import GeminiError, GeminiOutputTruncated


def corrected(items):
    # The model may reorder its answer; correspondence must be by id, not array position.
    return json.dumps({"items": [{"id": row["id"], "text": "已校：" + row["text"]}
                                 for row in reversed(items)]}, ensure_ascii=False)


class SubtitleCorrectionRecoveryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.timeline = self.root / "3_visual_template" / "scene_timeline.json"
        self.srt = self.root / "2_audio_srt" / "final_short.srt"
        self.timeline.parent.mkdir()
        self.srt.parent.mkdir()
        self.job_id = "subtitle-recovery"
        for patcher in (patch.object(pipeline, "WORKSPACE_DIR", self.root),
                        patch.object(pipeline, "JOBS_DIR", self.root / "jobs"),
                        patch.object(pipeline, "gemini_configured", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def source(self, count):
        rows = [{"id": f"s{i:04d}", "text_content": f"识别第{i}句", "start": i - 1,
                 "end": i - 0.25, "keep_field": {"index": i}} for i in range(1, count + 1)]
        self.timeline.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        pipeline.write_srt_from_scenes(rows, self.srt)
        return rows

    def run_correction(self, respond):
        def call(**request):
            return respond(json.loads(request["user_prompt"])["items"])

        # Each invocation gets a new Job and store, as after stopping the backend.
        with patch.object(pipeline, "generate_gemini_text", side_effect=call):
            pipeline.correct_asr_subtitles_with_language_model(pipeline.Job(id=self.job_id), Mock())

    def assert_corrected(self, original):
        output = json.loads(self.timeline.read_text(encoding="utf-8"))
        self.assertEqual(output, [{**r, "text_content": "已校：" + r["text_content"]} for r in original])
        blocks = self.srt.read_text(encoding="utf-8").strip().split("\n\n")
        self.assertEqual(len(blocks), len(original))
        for i, (block, row) in enumerate(zip(blocks, original), 1):
            self.assertEqual(block.splitlines(), [str(i), (
                f"{pipeline.format_srt_time(row['start'])} --> {pipeline.format_srt_time(row['end'])}"
            ), "已校：" + row["text_content"]])

    def test_985_rows_truncate_batch_15_without_resubmitting_other_batches(self):
        original = self.source(985)
        problem = {row["id"] for row in original[560:600]}
        requests = []

        def respond(items):
            ids = [r["id"] for r in items]
            requests.append(ids)
            if set(ids) == problem:
                raise GeminiOutputTruncated("offline: finish_reason=length")
            return corrected(items)

        self.run_correction(respond)
        self.assert_corrected(original)
        self.assertTrue(any(set(ids) == problem for ids in requests))
        unaffected = Counter(i for ids in requests for i in ids if i not in problem)
        self.assertEqual(unaffected, Counter(row["id"] for row in original if row["id"] not in problem))

    def test_plain_resume_reuses_whole_batch_and_successful_child_after_mid_split_failure(self):
        original = self.source(80)
        before = self.timeline.read_bytes(), self.srt.read_bytes()
        completed = set()
        calls = []
        fail_id = original[-1]["id"]

        def fail(items):
            ids = [r["id"] for r in items]
            calls.append(ids)
            if len(items) == 40 and fail_id in ids:
                raise GeminiOutputTruncated("offline truncation")
            if fail_id in ids:
                raise GeminiError("offline upstream unavailable")
            completed.update(ids)
            return corrected(items)

        with self.assertRaises(RuntimeError):
            self.run_correction(fail)
        self.assertEqual(before, (self.timeline.read_bytes(), self.srt.read_bytes()))
        self.assertGreater(len(completed), 40)  # At least one good split child survived.
        self.assertEqual(sum(fail_id in ids for ids in calls if len(ids) < 40), 1)

        resumed = []

        def finish(items):
            resumed.extend(row["id"] for row in items)
            return corrected(items)

        self.run_correction(finish)
        self.assertEqual(Counter(resumed), Counter(r["id"] for r in original if r["id"] not in completed))
        self.assert_corrected(original)

    def test_incomplete_duplicate_unexpected_and_blank_rows_never_replace_original_outputs(self):
        variants = {
            "missing": lambda r: [],
            "duplicate": lambda r: [r, r],
            "unexpected": lambda r: [{"id": "other", "text": "不应出现在结果里"}],
            "empty": lambda r: [{**r, "text": "   "}],
        }
        for name, mutate in variants.items():
            with self.subTest(name=name):
                self.job_id = "bad-" + name
                self.source(1)
                before = self.timeline.read_bytes(), self.srt.read_bytes()

                def broken(items):
                    return json.dumps({"items": mutate({"id": items[0]["id"], "text": "候选"})})

                with self.assertRaises((ValueError, RuntimeError)):
                    self.run_correction(broken)
                self.assertEqual(before, (self.timeline.read_bytes(), self.srt.read_bytes()))

    def test_a_changed_source_never_inherits_old_text_for_the_same_id(self):
        original = self.source(41)

        def fail(items):
            if any(r["id"] == original[-1]["id"] for r in items):
                raise GeminiError("offline failure")
            return corrected(items)

        with self.assertRaises(RuntimeError):
            self.run_correction(fail)
        original[0]["text_content"] = "同一编号下的新识别结果"
        self.timeline.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
        pipeline.write_srt_from_scenes(original, self.srt)
        self.run_correction(corrected)
        self.assert_corrected(original)

    def test_one_unfixable_row_does_not_loop_or_publish_uncorrected_srt(self):
        self.source(1)
        before = self.timeline.read_bytes(), self.srt.read_bytes()
        calls = []

        def too_long(items):
            calls.append([row["id"] for row in items])
            raise GeminiOutputTruncated("offline single-row truncation")

        with self.assertRaises(RuntimeError):
            self.run_correction(too_long)
        self.assertEqual(calls, [["s0001"]])
        self.assertEqual(before, (self.timeline.read_bytes(), self.srt.read_bytes()))

    def test_provider_outage_does_not_fan_out_into_many_paid_attempts(self):
        original = self.source(80)
        groups = []

        def outage(items):
            groups.append([r["id"] for r in items])
            if len(groups) != 1:
                raise GeminiError("503 offline")
            return corrected(items)

        with self.assertRaises(RuntimeError):
            self.run_correction(outage)
        self.assertEqual(groups, [[r["id"] for r in part] for part in (original[:40], original[40:])])

    def test_short_cue_and_missing_ids_across_batches_preserve_timing_and_identity(self):
        original = self.source(81)
        # All three batches have a first cue without an explicit id. Generated request
        # ids must not restart at 1 in each batch or their corrected texts can collide.
        for i in (0, 40, 80):
            original[i].pop("id")
            original[i]["end"] = original[i]["start"] + 0.071
        self.timeline.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
        seen = []

        def confirm(items):
            seen.extend(row["id"] for row in items)
            return corrected(items)

        self.run_correction(confirm)
        self.assertEqual((len(seen), len(set(seen))), (81, 81))
        self.assert_corrected(original)


if __name__ == "__main__":
    unittest.main()
