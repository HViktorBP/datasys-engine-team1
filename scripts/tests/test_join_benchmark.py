"""Catch incorrect data multiplicities, result layouts and benchmark accounting."""

import csv
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from joinbench.datasets import generate, verify, expected_digest, result_digest
from joinbench.analysis import extract_trial, summarize
from joinbench.runner import verify_inputs, sources, check_process_interval
from experiments.artifacts import source_checksum

REPO = Path(__file__).resolve().parents[2]


def log_record(name, message, session="fixture", level="DEBUG"):
    return ["2026-11-26 12:00:00.000", session, "1", "1", level, name, message]


class JoinEvidenceTests(unittest.TestCase):
    def test_clock_discontinuities_and_overlong_processes_invalidate_the_trial(self):
        started = "2026-11-26T11:09:22+00:00"
        check_process_interval(started, "2026-11-26T11:09:24+00:00", 2.0, 300)
        with self.assertRaisesRegex(ValueError, "clock"):
            check_process_interval(started, "2026-11-26T12:22:40+00:00", 2.0, 300)
        with self.assertRaisesRegex(ValueError, "timeout"):
            check_process_interval(started, "2026-11-26T11:16:02+00:00", 400.0, 300)

    def test_extracts_only_executor_time_and_requires_complete_join_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "logs").mkdir()
            path = directory / "logs/engine.log"
            records = [
                log_record("SqlParser", "statements=1 durationMs=999"),
                log_record("Planner", "joinOrder=customers;shipments;orders mode=optimized"),
                log_record("HashJoinOperator", "join=1 tables=customers;shipments estRows=3 rowsBuild=1 keys=1 rowsProbe=300 rowsOut=3"),
                log_record("HashJoinOperator", "join=2 tables=customers;shipments;orders estRows=9 rowsBuild=3 keys=1 rowsProbe=300 rowsOut=9"),
                log_record("Executor", "statement=SELECT table=customers;shipments;orders rowsOut=9 version=1;1;1 durationMs=17"),
            ]
            def save(rows):
                with path.open("w", newline="") as stream:
                    csv.writer(stream).writerows(rows)
            save(records)
            sample = extract_trial(directory, 9)
            self.assertEqual(sample["duration_ms"], 17)
            self.assertEqual(sample["join_order"], "customers;shipments;orders")
            self.assertEqual([join["rowsOut"] for join in sample["joins"]], [3, 9])
            for malformed in (records + [records[-1]], records[:-1], records[:3] + records[4:],
                              records + [log_record("Engine", "failed", level="ERROR")],
                              records + [log_record("Engine", "stop", session="other")]):
                save(malformed)
                with self.assertRaises(ValueError):
                    extract_trial(directory, 9)
            for index, old, new in ((3, "rowsOut=9", "rowsOut=8"),
                                    (2, "tables=customers;shipments", "tables=orders;shipments"),
                                    (1, "mode=optimized", "mode=syntax")):
                corrupted = [row.copy() for row in records]
                corrupted[index][6] = corrupted[index][6].replace(old, new)
                save(corrupted)
                with self.assertRaises(ValueError):
                    extract_trial(directory, 9, config="optimized_min")
            save(records)
            with self.assertRaisesRegex(ValueError, "row count"):
                extract_trial(directory, 10)

    def test_legal_poor_optimized_order_is_reported_instead_of_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "logs").mkdir()
            records = [
                log_record("Planner", "joinOrder=orders;shipments;customers mode=optimized"),
                log_record("HashJoinOperator", "join=1 tables=orders;shipments estRows=900 rowsBuild=300 keys=100 rowsProbe=300 rowsOut=900"),
                log_record("HashJoinOperator", "join=2 tables=orders;shipments;customers estRows=9 rowsBuild=1 keys=1 rowsProbe=900 rowsOut=9"),
                log_record("Executor", "statement=SELECT rowsOut=9 durationMs=17"),
            ]
            with (directory / "logs/engine.log").open("w", newline="") as stream:
                csv.writer(stream).writerows(records)
            sample = extract_trial(directory, 9, config="optimized_min")
            self.assertEqual(sample["joins"][0]["rowsOut"], 900)
            records[0][6] = records[0][6].replace("optimized", "syntax")
            with (directory / "logs/engine.log").open("w", newline="") as stream:
                csv.writer(stream).writerows(records)
            with self.assertRaises(ValueError):
                extract_trial(directory, 9, config="min")

    def test_all_four_configurations_need_five_unique_successful_repetitions(self):
        samples = [dict(config=config, repetition=repetition, session=f"{config}-{repetition}",
                        duration_ms=duration, status="complete")
                   for config in ("min", "max", "optimized_min", "optimized_max")
                   for repetition, duration in enumerate((10, 20, 30, 40, 100), 1)]
        summaries = summarize(samples)
        self.assertEqual(len(summaries), 4)
        self.assertEqual((summaries[0]["median_ms"], summaries[0]["min_ms"],
                          summaries[0]["max_ms"], summaries[0]["mean_ms"]), (30, 10, 100, 40))
        for bad in (samples[:-1], samples + [samples[0]],
                    [dict(row, status="failed") if index == 0 else row for index, row in enumerate(samples)]):
            with self.assertRaises(ValueError):
                summarize(bad)


@unittest.skipUnless((REPO / "target/engine.jar").exists(), "Package the engine first")
class JoinBenchmarkIntegrationTests(unittest.TestCase):
    def test_real_four_configuration_sweep_and_engine_analysis(self):
        with tempfile.TemporaryDirectory(prefix="join benchmark '") as temporary:
            root = Path(temporary)
            cli = REPO / "scripts/join_benchmark.py"
            def invoke(*args, success=True):
                result = subprocess.run([sys.executable, str(cli), *map(str, args)],
                                        capture_output=True, text=True, timeout=120)
                if success:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0)
                return result
            datasets, run, output = root / "datasets", root / "run", root / "analysis"
            invoke("generate", "--output", datasets, "--customers", 100, "--facts-per-customer", 3)
            invoke("run", "--datasets", datasets, "--output", run, "--heap", "128m",
                   "--repetitions", 1, "--diagnostic")
            metadata = json.loads((run / "run.json").read_text())
            self.assertEqual(metadata["status"], "complete")
            self.assertEqual(len(metadata["execution_order"]), 4)
            self.assertEqual(len(metadata["correctness"]), 4)
            self.assertEqual({row["rows"] for row in metadata["correctness"]}, {9})
            trials = [json.loads(path.read_text()) for path in (run / "trials").glob("*/trial.json")]
            self.assertEqual(len({row["pid"] for row in trials}), 4)
            self.assertTrue(all(row["warm_cache"]["bytes_read"] > 0 for row in trials))
            self.assertFalse(list((run / "trials").rglob("data")))
            invoke("analyze", run, "--output", root / "undersampled", "--no-plots", success=False)
            invoke("analyze", run, "--output", output, "--diagnostic", "--no-plots")
            with (output / "summary.csv").open() as stream:
                summary = list(csv.DictReader(stream))
            self.assertEqual({row["config"] for row in summary},
                             {"min", "max", "optimized_min", "optimized_max"})
            with (output / "joins-labeled.csv").open() as stream:
                joined = list(csv.reader(stream))
            self.assertEqual(len(joined), 8)
            self.assertTrue(all(len(row) == 10 and row[1] == row[7] for row in joined))
            with (output / "intermediates.csv").open() as stream:
                intermediates = list(csv.DictReader(stream))
            first = {row["config"]: int(row["actual_rows"]) for row in intermediates if row["join"] == "1"}
            self.assertEqual((first["min"], first["max"]), (3, 900))
            for row in intermediates:
                if row["config"].startswith("optimized") and row["join"] == "1":
                    expected = 900 if set(row["tables"].split(";")) == {"orders", "shipments"} else 3
                    self.assertEqual(int(row["actual_rows"]), expected)


class JoinDatasetTests(unittest.TestCase):
    def test_fingerprints_include_the_table_export_dependency(self):
        exporter = "scripts/experiments/results.py"
        self.assertEqual(sources().get(exporter), source_checksum(REPO / exporter))

    def test_replacing_data_and_manifest_or_preparation_snapshot_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original = generate(root / "original", customers=100, facts_per_customer=3)
            generate(root / "replacement", customers=100, facts_per_customer=3, seed=43)
            with self.assertRaises(ValueError):
                verify_inputs(root / "replacement", original)
            inputs = root / "snapshot"
            inputs.mkdir()
            for name in original["files"]:
                (inputs / name).write_bytes((root / "original" / name).read_bytes())
            (inputs / "orders.csv").write_text("changed during preparation\n")
            with self.assertRaises(ValueError):
                verify_inputs(root / "original", original, snapshot=inputs)

    def test_balanced_shuffled_foreign_keys_and_round_robin_cities(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "datasets"
            manifest = generate(root, customers=100, facts_per_customer=3, seed=42)
            with (root / "customers.csv").open() as stream:
                customers = list(csv.reader(stream))
            self.assertEqual(len(customers), 100)
            self.assertEqual(len({row[0] for row in customers}), 100)
            self.assertEqual(sum(row[1] == "city042" for row in customers), 1)
            for name in ("orders", "shipments"):
                with (root / f"{name}.csv").open() as stream:
                    rows = list(csv.reader(stream))
                self.assertEqual(len(rows), 300)
                self.assertEqual(set(Counter(row[1] for row in rows).values()), {3})
                self.assertGreater(len({row[1] for row in rows[:30]}), 10)
            self.assertEqual(manifest["expected_rows"], 9)
            self.assertEqual(manifest["first_intermediate"], {"min": 3, "max": 900})
            self.assertEqual(verify(root), manifest)
            other = Path(temporary) / "other"
            generate(other, customers=100, facts_per_customer=3, seed=42)
            for name in ("customers", "orders", "shipments"):
                self.assertEqual((root / f"{name}.csv").read_bytes(),
                                 (other / f"{name}.csv").read_bytes())
            with (root / "orders.csv").open("a") as stream:
                stream.write("edited\n")
            with self.assertRaisesRegex(ValueError, "checksum"):
                verify(root)

    def test_oracle_and_from_permutations_preserve_duplicate_rows(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "customers.csv").write_text("Anna,city042\nBob,city000\n")
            (root / "orders.csv").write_text("1,Anna,2\n2,Bob,3\n")
            (root / "shipments.csv").write_text("7,Anna,4.0\n7,Anna,4.0\n8,Bob,5.0\n")
            canonical = b"Anna,city042,7,Anna,4.0,1,Anna,2\n" * 2
            expected = (2, hashlib.sha256(canonical).hexdigest())
            self.assertEqual(expected_digest(root), expected)
            output = root / "result.csv"
            output.write_bytes(canonical)
            self.assertEqual(result_digest(output, "min"), expected)
            output.write_text("1,Anna,2,7,Anna,4.0,Anna,city042\n" * 2)
            self.assertEqual(result_digest(output, "max"), expected)
            output.write_text("1,Anna,2,7,Anna,4.0,Anna,city042\n")
            self.assertNotEqual(result_digest(output, "max"), expected)

    def test_invalid_scale_is_rejected_before_creating_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            for customers, facts in ((0, 3), (101, 3), (100, 0)):
                output = Path(temporary) / "bad"
                with self.assertRaises(ValueError):
                    generate(output, customers=customers, facts_per_customer=facts)
                self.assertFalse(output.exists())
