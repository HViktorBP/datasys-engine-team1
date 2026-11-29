"""Validate raw evidence and label measurements with the engine's own joins."""

import csv
import json
import os
import re
import shutil
import statistics
import textwrap
from collections import Counter
from pathlib import Path

from experiments.datasets import checksum, write_json
from experiments.results import write_csv

CONFIGURATIONS = ("min", "max", "optimized_min", "optimized_max")


def fields(message):
    """Parse the engine's whitespace-delimited diagnostic key/value fields."""
    return dict(re.findall(r"(\w+)=(\S+)", message))


def load_records(directory):
    """Read active and rotated CSV logs, rejecting malformed rows and engine errors."""
    records = []
    for path in sorted((directory / "logs").glob("engine*.log")):
        with path.open(encoding="utf-8", newline="") as stream:
            for row in csv.reader(stream):
                if len(row) != 7 or row[4] == "ERROR":
                    raise ValueError(f"Malformed or ERROR log record: {path}")
                records.append(row)
    if not records:
        raise ValueError(f"Missing engine log records: {directory}")
    return records


def extract_trial(directory, expected_rows, config=None):
    """Extract one SELECT and both joins without adding nested operation timings."""
    records = load_records(directory)
    sessions = {row[1] for row in records}
    if len(sessions) != 1 or not next(iter(sessions)):
        raise ValueError("Expected one nonempty benchmark session")
    summaries = [fields(row[6]) for row in records
                 if row[5] == "Executor" and fields(row[6]).get("statement") == "SELECT"]
    orders = [fields(row[6]) for row in records if row[5] == "Planner" and "joinOrder=" in row[6]]
    joins = [fields(row[6]) for row in records if row[5] == "HashJoinOperator"]
    if len(summaries) != 1 or len(orders) != 1 or len(joins) != 2:
        raise ValueError("Expected one SELECT summary, one plan order and exactly two joins")
    if int(summaries[0]["rowsOut"]) != expected_rows:
        raise ValueError("SELECT row count differs from the independent expected result")
    joins.sort(key=lambda item: int(item["join"]))
    if [int(join["join"]) for join in joins] != [1, 2]:
        raise ValueError("Missing or duplicate join index")
    for join in joins:
        for key in ("join", "estRows", "rowsBuild", "keys", "rowsProbe", "rowsOut"):
            join[key] = int(join[key])
            if join[key] < 0:
                raise ValueError("Negative join counter")
    order = orders[0]["joinOrder"].split(";")
    if len(order) != 3 or set(order) != {"orders", "shipments", "customers"}:
        raise ValueError("Plan must contain each benchmark table once")
    if set(order[:2]) not in ({"orders", "shipments"}, {"customers", "shipments"}):
        raise ValueError("Plan's first join has no connecting predicate")
    if any(join["tables"] != ";".join(order[:index + 2]) for index, join in enumerate(joins)):
        raise ValueError("Join table prefixes disagree with the recorded plan")
    if joins[-1]["rowsOut"] != expected_rows:
        raise ValueError("Final join row count disagrees with SELECT")
    mode = orders[0]["mode"]
    if mode not in ("syntax", "optimized"):
        raise ValueError("Unknown logged join mode")
    if config is not None:
        if config not in CONFIGURATIONS or mode != ("optimized" if config.startswith("optimized") else "syntax"):
            raise ValueError("Logged mode disagrees with requested configuration")
        forced = {"min": "customers;shipments;orders", "max": "orders;shipments;customers"}
        if config in forced and orders[0]["joinOrder"] != forced[config]:
            raise ValueError("Syntax mode did not preserve the requested FROM order")
    duration = int(summaries[0]["durationMs"])
    if duration < 0:
        raise ValueError("Negative SELECT duration")
    return {"session": next(iter(sessions)), "duration_ms": duration,
            "rows_out": expected_rows, "join_order": orders[0]["joinOrder"],
            "mode": orders[0]["mode"], "joins": joins}


def summarize(samples, diagnostic=False):
    """Require a complete configuration matrix and retain all successful repetitions."""
    if any(sample.get("status") != "complete" for sample in samples):
        raise ValueError("Failed samples cannot enter the benchmark summary")
    if len({sample["session"] for sample in samples}) != len(samples):
        raise ValueError("Duplicate benchmark session")
    if {sample["config"] for sample in samples} != set(CONFIGURATIONS):
        raise ValueError("All four configurations are required")
    result = []
    for config in CONFIGURATIONS:
        group = [row for row in samples if row["config"] == config]
        if len({row["repetition"] for row in group}) != len(group):
            raise ValueError("Duplicate repetition")
        if len(group) < (1 if diagnostic else 5):
            raise ValueError("At least five repetitions per configuration are required")
        values = [row["duration_ms"] for row in group]
        if any(value < 0 for value in values):
            raise ValueError("Negative duration")
        result.append({"config": config, "count": len(group), "median_ms": statistics.median(values),
                       "mean_ms": statistics.mean(values), "min_ms": min(values), "max_ms": max(values),
                       "diagnostic": diagnostic})
    return result


def _write_rows(path, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream, lineterminator="\n").writerows(rows)


def analyze(run, output, plots=True, diagnostic=False):
    """Run log/runs joins in the engine and derive validated summaries from their output."""
    from .runner import launch
    run, output = run.resolve(), output.resolve()
    metadata = json.loads((run / "run.json").read_text())
    if metadata.get("format_version") != 1 or metadata["status"] != "complete":
        raise ValueError("Only complete benchmark runs may be analyzed")
    if metadata["diagnostic"] and not diagnostic:
        raise ValueError("Diagnostic runs require explicit --diagnostic analysis")
    samples, records, mapping = [], [], []
    for path in sorted((run / "trials").glob("*/trial.json")):
        trial = json.loads(path.read_text())
        if trial["status"] != "complete" or not trial["fresh_jvm"] or trial["warm_cache"]["bytes_read"] <= 0:
            raise ValueError("Incomplete or unprepared trial")
        actual = extract_trial(path.parent, metadata["dataset_manifest"]["expected_rows"], config=trial["config"])
        if any(trial[key] != actual[key] for key in actual):
            raise ValueError("Trial metadata disagrees with its raw logs")
        samples.append(dict(trial, **actual))
        mapping.append([actual["session"], trial["config"], str(trial["repetition"])])
        records.extend(load_records(path.parent))
    summarize(samples, diagnostic)
    expected_matrix = {(config, repetition) for config in CONFIGURATIONS
                       for repetition in range(1, metadata["repetitions"] + 1)}
    if {(row["config"], row["repetition"]) for row in samples} != expected_matrix:
        raise ValueError("Missing or unexpected trial in the declared matrix")
    jar = Path(metadata["settings"]["jar"])
    if checksum(jar) != metadata["engine_jar_sha256"]:
        raise ValueError("Analysis must use the same engine JAR as measurement")
    output.mkdir(parents=True, exist_ok=False)
    _write_rows(output / "logs.csv", records)
    _write_rows(output / "runs.csv", mapping)
    engine = output / "engine"
    engine.mkdir()
    for name in ("logs.csv", "runs.csv"):
        shutil.copyfile(output / name, engine / name)
    sql = """CREATE TABLE logs (timestamp STRING, sessionId STRING, statementNumber LONG,
threadId LONG, logLevel STRING, className STRING, logMessage STRING);
CREATE TABLE runs (r_session STRING, r_config STRING, r_repetition LONG);
COPY logs FROM 'logs.csv';
COPY runs FROM 'runs.csv';
"""
    settings = metadata["settings"]
    launch(engine, sql, settings)
    # Later sessions share this analysis database but retain their own raw logs.
    derived = {}
    for name, class_name in (("joins", "HashJoinOperator"), ("timings", "Executor")):
        directory = output / f"{name}-query"
        shutil.copytree(engine / "data", directory / "data")
        query = ("SELECT * FROM logs, runs WHERE sessionId = r_session "
                 f"AND className = '{class_name}';\n")
        (output / f"{name}-analysis.sql").write_text(query)
        destination = output / f"{name}-labeled.csv"
        launch(directory, query, settings, stdout_path=destination)
        with destination.open(newline="") as stream:
            rows = list(csv.reader(stream))
        by_session = {row[0]: row for row in mapping}
        expected = [row + by_session[row[1]] for row in records if row[5] == class_name]
        if Counter(map(tuple, rows)) != Counter(map(tuple, expected)):
            raise ValueError("Engine log-analysis join disagrees with original evidence")
        derived[name] = rows
        shutil.rmtree(directory / "data")
    shutil.rmtree(engine / "data")
    # Use the actual joined timing rows, not the runner's cached timings.
    joined_samples = []
    for row in derived["timings"]:
        values = fields(row[6])
        if values.get("statement") == "SELECT":
            joined_samples.append({"session": row[7], "config": row[8], "repetition": int(row[9]),
                                   "duration_ms": int(values["durationMs"]), "status": "complete"})
    summaries = summarize(joined_samples, diagnostic)
    intermediates, join_samples = [], []
    for row in derived["joins"]:
        values = fields(row[6])
        join_samples.append({"session": row[7], "config": row[8], "repetition": int(row[9]),
                             "tables": values["tables"], **{key: int(values[key]) for key in
                             ("join", "estRows", "rowsOut", "rowsBuild", "rowsProbe", "keys")}})
    for config in CONFIGURATIONS:
        for index in (1, 2):
            group = [row for row in join_samples if row["config"] == config and row["join"] == index]
            signatures = {(row["tables"], row["estRows"], row["rowsOut"], row["rowsBuild"], row["rowsProbe"])
                          for row in group}
            if len(signatures) != 1:
                raise ValueError("Join counters changed between repetitions of a configuration")
            tables, estimate, actual, build, probe = next(iter(signatures))
            intermediates.append({"config": config, "join": index, "tables": tables,
                                  "estimated_rows": estimate, "actual_rows": actual,
                                  "rows_build": build, "rows_probe": probe, "repetitions": len(group)})
    write_csv(output / "samples.csv", joined_samples)
    write_csv(output / "join-samples.csv", join_samples)
    write_csv(output / "summary.csv", summaries)
    write_csv(output / "intermediates.csv", intermediates)
    write_json(output / "analysis.json", {"format_version": 1, "source_run": str(run),
               "diagnostic": diagnostic, "conditions": metadata,
               "sample_count": len(joined_samples), "joined_log_rows": {k: len(v) for k, v in derived.items()},
               "source_logs_sha256": checksum(output / "logs.csv"),
               "runs_sha256": checksum(output / "runs.csv"),
               "analysis": "Summaries derive from engine-produced logs JOIN runs output; bags checked against raw logs"})
    if plots:
        plot(summaries, joined_samples, output, metadata, diagnostic)
    return summaries


def plot(summaries, samples, output, metadata, diagnostic=False):
    """Show individual samples, medians and full min/max spread with explicit units."""
    os.environ.setdefault("MPLCONFIGDIR", str(output / ".matplotlib"))
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    labels = ["Forced min\nsyntax", "Forced max\nsyntax", "Optimized\nmin FROM", "Optimized\nmax FROM"]
    with plt.rc_context({"svg.fonttype": "none", "font.size": 10}):
        fig, ax = plt.subplots(figsize=(9, 5.8))
        try:
            for index, summary in enumerate(summaries):
                values = [row["duration_ms"] for row in samples if row["config"] == summary["config"]]
                offset = [(i - (len(values) - 1) / 2) * 0.035 for i in range(len(values))]
                ax.scatter([index + shift for shift in offset], values, color=f"C{index}", alpha=0.65, s=24)
                median = summary["median_ms"]
                ax.errorbar(index, median, yerr=[[median - summary["min_ms"]],
                                                [summary["max_ms"] - median]],
                            fmt="D", color="black", capsize=7, markersize=6)
                ax.annotate(f"{median:,.0f} ms", (index, summary["max_ms"]),
                            xytext=(0, 10), textcoords="offset points", ha="center")
            low, high = min(row["min_ms"] for row in summaries), max(row["max_ms"] for row in summaries)
            if low > 0 and high / low >= 100:
                ax.set_yscale("log")
                ax.set_ylim(low * 0.7, high * 1.5)
            else:
                ax.set_ylim(0, high * 1.22 if high else 1)
            ax.set_xticks(range(4), labels)
            ax.set_xlabel("Join-plan configuration")
            ax.set_ylabel("SELECT statement duration (ms)")
            ax.set_title(("DIAGNOSTIC — " if diagnostic else "") + "Exercise 12: join-order benchmark")
            ax.grid(axis="y", alpha=0.25)
            data = metadata["dataset_manifest"]
            caption = (f"{data['customers']:,} customers; {data['facts_per_table']:,} rows per fact table; "
                       f"1% city filter. {metadata['repetitions']} measured fresh JVMs per configuration.\n"
                       "Pre-read warm filesystem cache; no in-JVM warmup. Dots: individual trials; "
                       "diamonds: medians; whiskers: minimum–maximum.\n"
                       f"Heap -Xmx{metadata['settings']['heap']}. Engine Executor durationMs includes planning, "
                       "execution and CSV to null; excludes JVM startup/catalog loading.")
            caption = "\n".join(textwrap.fill(line, 130) for line in caption.splitlines())
            fig.text(0.08, 0.025, caption, fontsize=8, va="bottom")
            fig.tight_layout(rect=(0, 0.21, 1, 1))
            for extension in ("png", "svg", "pdf"):
                fig.savefig(output / f"runtime.{extension}", dpi=180)
        finally:
            plt.close(fig)
