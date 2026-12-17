import unittest
from unittest.mock import patch

from scripts.render_short import ATTACH, layout, subtitle_chunks, timed_tokens


def words(text):
    return [dict(word=" " + word, start=i * .4, end=(i+1) * .4)
            for i, word in enumerate(text.split())]


class SubtitleTest(unittest.TestCase):
    @patch("scripts.render_short.font")
    def test_phrase_and_line_breaks(self, font):
        font.return_value.getlength.side_effect = lambda text: len(text) * 40
        for text in ("В этом фильме мы говорим о новых методах работы с большими данными.",
                     "Sharing knowledge with people from around the world is important.",
                     "Сегодня мы говорим о новых открытиях"):
            with self.subTest(text=text):
                items = words(text)
                cues = list(subtitle_chunks(items, 0, items[-1]["end"]))
                self.assertEqual(" ".join(" ".join(t.split()) for t, _, _ in cues), text)
                previous = 0
                for cue, begin, end in cues:
                    self.assertEqual(previous, begin)
                    self.assertGreater(end, begin)
                    previous = end
                    self.assertLessEqual(len(cue.splitlines()), 2)
                    for line in cue.splitlines():
                        self.assertGreater(len(line.split()), 1)
                        self.assertNotIn(line.split()[-1].casefold(), ATTACH)
                        self.assertLessEqual(len(line) * 40, 900)
                self.assertEqual(previous, items[-1]["end"])

    def test_number_stays_with_unit(self):
        _, lines = layout("Мы обработали 12 миллионов писем".split(), lambda text: len(text) * 40)
        self.assertIn("12 миллионов", lines)
        self.assertIn("\n", lines)

    def test_split_token_and_local_correction(self):
        items = words("Open GLAM here here")
        items[1]["word"] = "GLAM"
        tokens = timed_tokens(items, "OpenGLAM here there")
        self.assertEqual([x["word"] for x in tokens], ["OpenGLAM", "here", "there"])
        self.assertEqual(tokens[0]["end"], items[1]["end"])
