import unittest
from collections import Counter

from src.evaluate import DEFAULT_CASES, evaluate_cases, load_cases, select_threshold
from src.retriever import ContextRetriever, DEFAULT_CORPUS, load_fragments


class Checkpoint2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fragments = load_fragments(DEFAULT_CORPUS)
        cls.retriever = ContextRetriever(cls.fragments)
        cls.cases = load_cases(DEFAULT_CASES, {fragment.id for fragment in cls.fragments})

    def test_corpus_structure(self):
        self.assertEqual(len(self.fragments), 32)
        self.assertEqual(len({fragment.source for fragment in self.fragments}), 8)
        self.assertEqual(len({fragment.id for fragment in self.fragments}), 32)

    def test_dataset_structure(self):
        self.assertEqual(len(self.cases), 30)
        self.assertEqual(Counter(case["split"] for case in self.cases), {"dev": 10, "test": 20})
        self.assertEqual(
            Counter(case["category"] for case in self.cases),
            {"typical": 15, "complex": 10, "no_context": 5},
        )

    def test_direct_query(self):
        hits = self.retriever.search("Отсрочка платежа 15 календарных дней", top_k=3)
        self.assertIn("PAY-01", {hit.id for hit in hits})
        self.assertTrue(all(hit.source and hit.text and hit.document for hit in hits))
        self.assertLessEqual(len(hits), 3)
        self.assertEqual([hit.score for hit in hits], sorted(
            (hit.score for hit in hits), reverse=True
        ))

    def test_empty_or_unknown_query(self):
        self.assertEqual(self.retriever.search(""), [])
        self.assertEqual(self.retriever.search("   "), [])
        self.assertEqual(self.retriever.search("zzzzzzzzzz yyyyyyyyy"), [])

    def test_invalid_parameters(self):
        with self.assertRaises(ValueError):
            self.retriever.search("скидка", top_k=0)
        with self.assertRaises(ValueError):
            self.retriever.search("скидка", min_score=-0.1)
        with self.assertRaises(ValueError):
            self.retriever.search("скидка", min_score=float("nan"))

    def test_reproducible_calibration(self):
        dev = [case for case in self.cases if case["split"] == "dev"]
        threshold, _ = select_threshold(self.retriever, dev)
        self.assertEqual(threshold, select_threshold(self.retriever, dev)[0])
        self.assertGreaterEqual(threshold, 0)
        self.assertLessEqual(threshold, 1)

    def test_metric_denominators(self):
        test = [case for case in self.cases if case["split"] == "test"]
        result = evaluate_cases(self.retriever, test, k=5, threshold=0.1)
        self.assertEqual(result["case_count"], 20)
        self.assertEqual(result["answerable_count"], 17)
        self.assertEqual(result["no_context_count"], 3)
        for metric in ("hit_rate", "recall", "complete_evidence", "no_context_accuracy"):
            self.assertGreaterEqual(result[metric], 0)
            self.assertLessEqual(result[metric], 1)


if __name__ == "__main__":
    unittest.main()
