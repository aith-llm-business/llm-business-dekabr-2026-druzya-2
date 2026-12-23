"""Synthetic unit-test fixtures; no actual experiment metrics are fabricated."""
import json
import unittest
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory

from src.analyze_checkpoint3 import quantile, summarize
from src.checkpoint3 import CONFIG, CASES, cost_from_usage, validate_report, Budget, BenchmarkError, Client, RateLimitError, retry_after_seconds
from src.retriever import DEFAULT_CORPUS, load_fragments


class Checkpoint3Tests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(CONFIG.read_text(encoding="utf-8"))
        self.rates = self.config["rates_per_million"]
        self.rule = next(f for f in load_fragments(DEFAULT_CORPUS) if f.id == "PRC-01")

    def report(self, status, evidence):
        return json.dumps({"checks": [{"condition":"Скидка", "status":status,
            "explanation":"Условие проверено по регламенту", "next_step":"Уточнить согласование", "evidence":evidence}]}, ensure_ascii=False)

    def test_dataset_and_load(self):
        cases = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
        self.assertEqual(len(cases), 24)
        self.assertEqual(len(set(c["id"] for c in cases)), 24)
        self.assertEqual(self.config["monthly_tasks"], 1000)

    def test_cache_no_double_count(self):
        m = "openai/gpt-oss-20b"
        u = {"prompt_tokens": 1000, "completion_tokens": 100, "prompt_tokens_details": {"cached_tokens": 200}}
        self.assertAlmostEqual(cost_from_usage(m,u,self.rates)["cost_usd"], (800*.017+200*.0085+100*.085)/1e6)
        self.assertEqual(cost_from_usage(m,{**u,"cost":0.123},self.rates)["cost_usd"],0.123)
        self.assertIsNone(cost_from_usage(m,{},self.rates)["cost_usd"])

    def test_uncached_embedding(self):
        self.assertAlmostEqual(cost_from_usage("text-embedding-3-small",{"prompt_tokens":1000},self.rates)["cost_usd"],0.00002)

    def test_candidate_without_public_rate(self):
        model = "google/gemini-4-neon"
        usage = {"prompt_tokens": 1000, "completion_tokens": 200}
        self.assertIsNone(cost_from_usage(model, usage, self.rates)["cost_usd"])
        self.assertEqual(cost_from_usage(model, {**usage, "cost": 0.003}, self.rates)["cost_usd"], 0.003)

    def test_final_selection(self):
        metadata = CONFIG.parent.parent / "results/cp3-final/metadata.jsonl"
        recorded = json.loads(metadata.read_text(encoding="utf-8"))
        self.assertEqual(self.config["models"], recorded["config"]["models"])

    def test_screen_catalog(self):
        catalog = self.config["models"] + self.config["candidate_models"]
        self.assertEqual(len(catalog), 15)
        self.assertEqual(len(set(catalog)), 15)
        cases = {c["id"]: c for c in json.loads(CASES.read_text(encoding="utf-8"))["cases"]}
        self.assertEqual(len(self.config["screening_cases"]), 4)
        self.assertEqual({cases[c]["category"] for c in self.config["screening_cases"]}, {"typical", "complex", "no_context"})

    def test_valid_citation_and_needed_approval(self):
        raw=self.report("требует согласования",[{"id":"PRC-01","quote":self.rule.text[:80]}])
        self.assertTrue(validate_report(raw,["PRC-01"],[self.rule])[0])
        self.assertFalse(validate_report(raw,["PRC-01","PAY-01"],[self.rule])[0])

    def test_fabricated_quote_and_clarification(self):
        raw=self.report("соответствует",[{"id":"PRC-01","quote":"Выдуманная цитата"}])
        self.assertFalse(validate_report(raw,["PRC-01"],[self.rule])[0])
        asking=self.report("недостаточно данных",[])
        self.assertTrue(validate_report(asking,[],[])[0])
        self.assertFalse(validate_report(asking,["PRC-01"],[])[0])

    def test_final_journal(self):
        from src.analyze_checkpoint3 import read_jsonl, local_scenario, SERVER
        directory = CONFIG.parent.parent / "results/cp3-final"
        runs = read_jsonl(directory / "runs.jsonl")
        calls = read_jsonl(directory / "calls.jsonl")
        metadata, = read_jsonl(directory / "metadata.jsonl")
        cases = {c["id"]: c for c in json.loads(CASES.read_text(encoding="utf-8"))["cases"]}
        fragments = {f.id: f for f in load_fragments(DEFAULT_CORPUS)}
        self.assertEqual(set(cases), set(metadata["cases"]))
        self.assertEqual(len(calls), 3 * len(runs) + 1)
        for row in runs:
            gold = cases[row["case_id"]]["expected_ids"]
            self.assertEqual(gold, row["expected_ids"])
            context = [fragments[key] for key in row["context_ids"]]
            if row["report"] is None:
                self.assertFalse(row["solved"])
                self.assertEqual(row["outcome"], "invalid_report_or_citation")
                continue
            result = validate_report(json.dumps(row["report"]), gold, context)
            self.assertEqual(result[:2], (row["solved"], row["outcome"]), row["run_id"])
        stats = summarize(runs, calls, metadata)
        stats["local_server"] = local_scenario(
            runs, calls, stats, json.loads(SERVER.read_text(encoding="utf-8"))
        )
        recorded = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
        # Python versions can differ in the last digits of floating-point sums.
        for model, saved in zip(stats["models"], recorded["models"], strict=True):
            for key in ("model", "runs", "solved", "outcomes", "quantiles"):
                self.assertEqual(model[key], saved[key])
            for key in ("total_cost_usd", "variable_usd_per_solved", "monthly_usd"):
                self.assertAlmostEqual(model[key], saved[key], places=10)
        local, saved = stats["local_server"], recorded["local_server"]
        self.assertEqual(local["capacity_solved_per_month"], saved["capacity_solved_per_month"])
        self.assertAlmostEqual(local["monthly_usd_expected_load"], saved["monthly_usd_expected_load"])
        self.assertFalse(any(i["within_capacity"] for i in local["intersections"]))

    def test_quantiles(self):
        self.assertAlmostEqual(quantile([1,2,3,4,None],.95),3.85)
        self.assertEqual(quantile([12],.90),12)
        self.assertIsNone(quantile([None],.50))

    def test_paid_failure_denominator(self):
        model="claude-haiku-5-5"
        cfg={**self.config,"models":[model]}
        calls=[{"run_id":"index_setup","cost_usd":.01},
              {"run_id":"run1","call_number":1,"stage":"generation","input_tokens":100,"output_tokens":10,"cost_usd":.10,"cost_source":"test"},
              {"run_id":"run2","call_number":1,"stage":"generation","input_tokens":200,"output_tokens":20,"cost_usd":.20,"cost_source":"test"}]
        runs=[{"run_id":"run1","case_id":"a","model":model,"solved":True,"outcome":"ok","error":None,"call_count":1,"input_tokens":100,"output_tokens":10,"total_tokens":110,"duration_s":1,"cost_usd":.10},
              {"run_id":"run2","case_id":"b","model":model,"solved":False,"outcome":"error","error":"http_error","call_count":1,"input_tokens":200,"output_tokens":20,"total_tokens":220,"duration_s":2,"cost_usd":.20}]
        result=summarize(runs,calls,{"config":cfg,"cases":["a","b"]})["models"][0]
        self.assertAlmostEqual(result["variable_usd_per_solved"],.30)
        self.assertAlmostEqual(result["monthly_usd"],300.01)
        self.assertEqual(result["technical_errors"],1)

    def test_budget_guard(self):
        b=Budget(.0001)
        with self.assertRaises(BenchmarkError):
            b.reserve(b'{"max_tokens": 2000}')

    def test_429_bounded_retry(self):
        budget = Budget(1.0, retry_429=1)
        client = Client("test", self.rates, budget, None, "run", "H01", "gpt-6-luna")
        with patch.object(client, "_post_once", side_effect=[RateLimitError(12), {"ok": True}]) as post, patch.object(budget, "cooldown") as cool:
            self.assertEqual(client.post("generation", "/chat/completions", {}), {"ok": True})
            self.assertEqual(post.call_count, 2)
            cool.assert_called_once_with(60.0)
        self.assertFalse(budget.stopped.is_set())

    def test_429_circuit_breaker(self):
        budget = Budget(1.0, retry_429=1)
        client = Client("test", self.rates, budget, None, "run", "H01", "gpt-6-luna")
        with patch.object(client, "_post_once", side_effect=RateLimitError(180)) as post:
            with self.assertRaises(RateLimitError):
                client.post("generation", "/chat/completions", {})
            self.assertEqual(post.call_count, 1)
        self.assertTrue(budget.stopped.is_set())
        with self.assertRaises(BenchmarkError):
            budget.wait_for_slot()
        self.assertEqual(retry_after_seconds("30"), 30)
        self.assertIsNone(retry_after_seconds("invalid"))


if __name__ == "__main__": unittest.main()
