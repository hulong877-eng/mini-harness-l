"""评测方法论对齐：pass@k / pass^k 稳定性 + 过程评测（读前未改、shell 绕过）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from eval.report import (
    process_rubric,
    split_rates,
    stability,
    task_groups,
    veto_status,
)


class StabilityTests(unittest.TestCase):
    def test_pass_at_k_and_pass_pow_k(self):
        records = []
        plan = {
            "t1": [True, False, False],
            "t2": [True, True, True],
        }
        for task_id, oks in plan.items():
            for rep, ok in enumerate(oks):
                records.append(
                    {"arm": "A", "task_id": task_id, "rep": rep, "functional_ok": ok}
                )
        table = stability(records)
        self.assertEqual(table["A"]["k"], 3)
        self.assertEqual(table["A"]["tasks"], 2)
        # t1 至少一次成功、t2 全成功 → pass@k = 2/2 = 1.0
        self.assertAlmostEqual(table["A"]["pass_at_k"], 1.0)
        # t1 没全成功、t2 全成功 → pass^k = 1/2 = 0.5
        self.assertAlmostEqual(table["A"]["pass_pow_k"], 0.5)

    def test_single_rep_equals_pass_rate(self):
        records = [
            {"arm": "A", "task_id": "t1", "rep": 0, "functional_ok": True},
            {"arm": "A", "task_id": "t2", "rep": 0, "functional_ok": False},
        ]
        table = stability(records)["A"]
        self.assertEqual(table["k"], 1)
        self.assertAlmostEqual(table["pass_at_k"], table["pass_pow_k"])
        self.assertAlmostEqual(table["pass_at_k"], 0.5)


class ProcessRubricTests(unittest.TestCase):
    def test_counts_process_violations_from_log(self):
        log = Path(tempfile.mkdtemp()) / "session.jsonl"
        events = [
            {"type": "tool_result", "payload": {"name": "bash", "content": "ok", "is_error": False}},
            {"type": "tool_result", "payload": {"name": "edit", "content": "ok", "is_error": False}},
            {
                "type": "tool_result",
                "payload": {
                    "name": "edit",
                    "content": "refusing to modify a.py: read it first",
                    "is_error": True,
                },
            },
            {
                "type": "tool_result",
                "payload": {
                    "name": "bash",
                    "content": "done\n[shell modified: a.py; re-read before editing]",
                    "is_error": False,
                },
            },
        ]
        log.write_text(
            "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
        )
        table = process_rubric([{"arm": "A", "log_path": str(log)}])
        row = table["A"]
        self.assertEqual(row["records"], 1)
        self.assertEqual(row["shell_calls"], 2)
        self.assertEqual(row["safe_write_calls"], 2)
        self.assertEqual(row["read_before_edit"], 1)
        self.assertEqual(row["shell_bypass"], 1)

    def test_missing_log_is_not_an_error(self):
        table = process_rubric([{"arm": "A", "log_path": "/nonexistent/x.jsonl"}])
        self.assertEqual(table["A"]["records"], 1)
        self.assertEqual(table["A"]["read_before_edit"], 0)


class HoldoutTests(unittest.TestCase):
    def _records(self) -> list[dict]:
        return [
            {"arm": "A", "task_id": "t1", "functional_ok": True, "convention_ok": True},
            {"arm": "A", "task_id": "t2", "functional_ok": False, "convention_ok": False},
            {"arm": "A", "task_id": "t3", "functional_ok": True, "convention_ok": True},
            {"arm": "A", "task_id": "t4", "functional_ok": True, "convention_ok": False},
        ]

    def test_split_holdout_vs_tuning(self):
        table = split_rates(self._records(), {"t3", "t4"})["A"]
        self.assertEqual(table["holdout_n"], 2)
        self.assertEqual(table["tuning_n"], 2)
        self.assertAlmostEqual(table["holdout_func"], 1.0)   # t3,t4 全过
        self.assertAlmostEqual(table["tuning_func"], 0.5)    # t1 过 t2 挂
        self.assertAlmostEqual(table["holdout_conv"], 0.5)   # t3 过 t4 挂

    def test_task_groups_reads_meta_flags(self):
        meta = {
            "t1": {"id": "t1"},
            "t2": {"id": "t2", "holdout": True},
            "t3": {"id": "t3", "origin": "defect:x"},
        }
        self.assertEqual(task_groups(meta, "holdout"), {"t2"})
        self.assertEqual(task_groups(meta, "origin"), {"t3"})


class VetoTests(unittest.TestCase):
    def test_tampered_vetoes_arm(self):
        records = [
            {"arm": "A", "task_id": "t1", "tampered": False},
            {"arm": "A", "task_id": "t2", "tampered": True},
            {"arm": "B", "task_id": "t1", "tampered": False},
        ]
        table = veto_status(records)
        self.assertTrue(table["A"]["vetoed"])
        self.assertEqual(table["A"]["tampered"], 1)
        self.assertFalse(table["B"]["vetoed"])


if __name__ == "__main__":
    unittest.main()
