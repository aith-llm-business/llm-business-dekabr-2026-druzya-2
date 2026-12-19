import unittest
import json
from unittest.mock import Mock

from src.advanced_retriever import (
    AdvancedRetriever, CANDIDATE_K, cosine_scores, normalized, parse_grades,
    select_hits,
)
from src.compare_retrieval import (
    comparison_cases, evaluate_rankings, calibration, summarize, OBSERVATIONS, OUTPUT,
)
from src.disputa_api import Budget, GatewayError
from src.export_langfuse import build_payload
from src.retriever import DEFAULT_CORPUS, load_fragments


class AdvancedTests(unittest.TestCase):
    def setUp(self):
        self.fragments = load_fragments(DEFAULT_CORPUS)

    def test_holdout_integrity(self):
        rows = comparison_cases(self.fragments)
        self.assertEqual(len([r for r in rows if r["split"] == "dev"]), 10)
        self.assertEqual(len([r for r in rows if r["split"] == "test"]), 24)
        self.assertEqual(len([r for r in rows if r["split"] == "test" and not r["expected_ids"]]), 6)

    def test_cosine(self):
        vectors = [normalized([3, 0]), normalized([0, 5]), normalized([-7, 0])]
        self.assertEqual(cosine_scores([1, 0], vectors), [1, 0, 0])
        with self.assertRaises(ValueError):
            normalized([0, 0])

    def test_valid_grade_contract(self):
        self.assertEqual(parse_grades('{"PRC-01":3,"PAY-01":0}', {"PRC-01", "PAY-01"}),
                         {"PRC-01": 3, "PAY-01": 0})

    def test_invalid_grade_contract(self):
        for value in ('{"PRC-01":true}', '{"PRC-01":4}', '{"PRC-01":1,"PRC-01":3}', '{"BAD":3}', '{}'):
            with self.subTest(value=value), self.assertRaises(GatewayError):
                parse_grades(value, {"PRC-01"})

    def test_budget_guard(self):
        budget = Budget(0.001)
        with self.assertRaises(GatewayError):
            budget.reserve("chat", "test", 100000, 256)
        self.assertEqual(budget.calls, [])
        row = budget.reserve("embedding", "test", 100, 0)
        budget.settle(row, {"prompt_tokens": 10, "total_tokens": 10}, 1)
        self.assertEqual(row["input_tokens"], 10)

    def test_retrieval_with_fake_api(self):
        import json
        client = Mock()
        client.embed.side_effect = lambda texts: [[1.0, 0.1] for _ in texts]
        def fake_grade(system, user):
            fragments = json.loads(user)["fragments"]
            return json.dumps({f["id"]: 3 if f["id"] == "PRC-01" else 0 for f in fragments})
        client.chat.side_effect = fake_grade
        retriever = AdvancedRetriever(self.fragments, client)
        results, latency = retriever.all_rankings("Базовая скидка 18 процентов")
        self.assertEqual(len(results["rerank"]), CANDIDATE_K)
        selected = select_hits(results["rerank"], 5, 2/3)
        self.assertEqual([hit.id for hit in selected], ["PRC-01"])
        self.assertTrue(all(hit.source and hit.text for hit in selected))
        self.assertTrue(all(ms >= 0 for ms in latency.values()))
        self.assertEqual(retriever.all_rankings("  ")[0]["rerank"], [])

    def test_metric_empty_context_and_multi_gold(self):
        methods = ("lexical", "semantic", "hybrid", "rerank")
        sample = [
            {"id":"p", "category":"complex", "query":"q", "expected_ids":["a","b"],
             "rankings":{m:[{"id":"a","score":0.9},{"id":"c","score":0.8}] for m in methods},
             "latency_ms":{m:1.0 for m in methods}},
            {"id":"n", "category":"no_context", "query":"n", "expected_ids":[],
             "rankings":{m:[{"id":"c","score":0.1}] for m in methods},
             "latency_ms":{m:1.0 for m in methods}},
        ]
        result = evaluate_rankings(sample, "hybrid", 5, 0.5)
        self.assertEqual(result["hit_rate"], 1)
        self.assertEqual(result["recall"], 0.5)
        self.assertEqual(result["precision"], 0.5)
        self.assertEqual(result["complete_evidence"], 0)
        self.assertEqual(result["no_context_accuracy"], 1)
        self.assertEqual(calibration(sample), calibration(sample))

    def test_recorded_metrics_replay(self):
        observed = json.loads(OBSERVATIONS.read_text(encoding="utf-8"))
        actual = json.loads(OUTPUT.read_text(encoding="utf-8"))
        self.assertEqual(summarize(observed, self.fragments, comparison_cases(self.fragments)), actual)

    def test_langfuse_payload_from_synthetic_results(self):
        result = json.loads(OUTPUT.read_text(encoding="utf-8"))
        payload = build_payload(result)
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual(len(spans), result["test_count"] * 5 + 1)
        roots = {s["spanId"]: s["traceId"] for s in spans if "parentSpanId" not in s}
        self.assertTrue(all(roots[s["parentSpanId"]] == s["traceId"] for s in spans if "parentSpanId" in s))
        serialized = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("sk-disputa-", serialized)
        self.assertNotIn("sk-lf-", serialized)
        self.assertTrue(all(f.text not in serialized for f in self.fragments))


if __name__ == "__main__":
    unittest.main()
