import unittest
from unittest.mock import patch

from contracts import ContractError, validate_plan, validate_review
from planner import NoSuitableStory, build_plan, choose_timed_plan, continuous_catalog, story_candidates
from reviewer import review_plan, review_payload


def source(lengths):
    segments = []
    start = 0
    for i, length in enumerate(lengths):
        end = start + length
        segments.append(dict(segment_id=str(i), start=start, end=end, transcript=f"Part {i}.",
                             frame_paths=[f"{i}.jpg"], words=[
                                 dict(start=start, end=end, word=f" Part {i}.")]))
        start = end
    return dict(schema_version="1.1", assets_are_real=True, segments=segments, source_duration=start)


class SceneCountTests(unittest.TestCase):
    def test_one_to_three_scenes_with_matching_reviews(self):
        for lengths in ([36], [9, 10], [6, 6, 6]):
            with self.subTest(lengths=lengths):
                catalog = source(lengths)
                plan = build_plan("topic", catalog, demo=True)
                self.assertEqual(len(plan["scenes"]), len(lengths))
                review = review_plan("topic", catalog, plan, {}, demo=True)
                validate_review(review, plan)
                with self.assertRaises(ContractError):
                    validate_review(dict(review, items=review["items"][:-1]), plan)

    def test_continuous_take_and_trimmed_speech(self):
        catalog = continuous_catalog(source([6, 6, 6, 6]))
        plan = build_plan("topic", catalog, demo=True)
        self.assertEqual(len(plan["scenes"]), 1)
        self.assertEqual(plan["scenes"][0]["source_end"], 18)
        scene = plan["scenes"][0]
        scene.update(source_start=6, source_quote="Part 1.")
        payload = review_payload("topic", catalog, plan)
        self.assertEqual(payload["scenes"][0]["selected_speech"], "Part 1. Part 2.")

    def test_repeated_footage_rejected(self):
        catalog = continuous_catalog(source([10, 10, 10]))
        plan = build_plan("topic", catalog, demo=True)
        scene = plan["scenes"][0]
        plan["scenes"].append(dict(scene, scene_id="repeat", segment_id="1", source_start=10,
                                   source_end=20, source_quote="Part 1."))
        with self.assertRaisesRegex(ContractError, "повторяют"):
            validate_plan(plan, catalog)

    def test_used_passage_does_not_offer_its_parts_as_unused_footage(self):
        catalog = continuous_catalog(source([6] * 6))
        plan = build_plan("topic", catalog, demo=True)
        unused = review_payload("topic", catalog, plan)["unused_segments"]
        ids = {segment["segment_id"] for segment in unused}
        self.assertTrue(ids.isdisjoint({"0", "1", "2", "passage_1_2"}))
        self.assertNotIn("3", ids)  # Six seconds alone is too short.
        self.assertIn("passage_4_6", ids)

    def test_partial_overlap_only_allows_replacing_the_overlapping_scene(self):
        catalog = source([12, 10, 10])
        plan = build_plan("topic", source([12, 10]), demo=True)
        segment = catalog["segments"][2]
        segment.update(start=14, end=24, words=[dict(start=14, end=24, word=" Part 2.")])
        unused = review_payload("topic", catalog, plan)["unused_segments"]
        self.assertEqual(unused[0]["replaces"], ["scene_2"])

    def test_non_adjacent_cut_available_alongside_adjacent_cut(self):
        choices = story_candidates(source([10, 10, 10]))
        self.assertIn(["0", "1"], choices)
        self.assertIn(["0", "2"], choices)

    def test_no_passage_across_long_break(self):
        catalog = source([16, 16])
        catalog["source_duration"] = 42
        catalog["segments"][1].update(start=26, end=42, words=[dict(start=26, end=42, word=" Part 1.")])
        self.assertEqual(continuous_catalog(catalog), catalog)

    def test_free_selection_uses_context_and_repairs_out_of_order_ids(self):
        def pick(ident):
            return {"segment_id": ident, "caption": "A complete answer", "reason": "Direct evidence"}

        answers = [{"scenes": [pick("2"), pick("0")]}, {"scenes": [pick("0"), pick("2")]}]
        with patch("planner.chat_json", side_effect=answers) as chat:
            catalog = source([9, 8, 10])
            plan = choose_timed_plan("topic", catalog)
        self.assertEqual(chat.call_count, 2)
        self.assertEqual([s["segment_id"] for s in plan["scenes"]], ["0", "2"])
        self.assertEqual(chat.call_args.args[1]["timeline"][1]["speech"], "Part 1.")
        payload = review_payload("topic", catalog, plan)
        self.assertEqual(payload["scenes"][1]["context_before"], "Part 1.")
        self.assertEqual(payload["scenes"][0]["context_after"], "Part 1.")

    def test_declined_choice_does_not_fall_back_to_freeform_timestamps(self):
        with patch("planner.chat_json", return_value={"scenes": []}) as chat:
            with self.assertRaises(NoSuitableStory):
                choose_timed_plan("topic", source([34]))
        chat.assert_called_once()
