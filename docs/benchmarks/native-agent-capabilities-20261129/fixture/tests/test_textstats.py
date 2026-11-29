import unittest
from textstats import word_count, top_words, average_word_length


class T(unittest.TestCase):
    def test_word_count_whitespace(self):
        self.assertEqual(word_count("a  b\tc\nd"), 4)

    def test_word_count_empty(self):
        self.assertEqual(word_count(""), 0)

    def test_top_words_order(self):
        self.assertEqual(top_words("b a b c b a", 2), ["b", "a"])

    def test_top_words_tie_alpha(self):
        self.assertEqual(top_words("y x z", 3), ["x", "y", "z"])

    def test_average_empty(self):
        self.assertEqual(average_word_length(""), 0.0)

    def test_average_punct(self):
        self.assertAlmostEqual(average_word_length("ab, cd."), 2.0)


if __name__ == "__main__":
    unittest.main()
