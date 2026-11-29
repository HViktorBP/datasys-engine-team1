"""Run each join configuration in a fresh JVM with explicitly pre-read inputs."""

import json
import os
import platform
import random
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from experiments.artifacts import engine_fingerprint, source_checksum
from experiments.datasets import checksum, write_json
from .datasets import QUERIES, SCHEMA, TABLES, expected_digest, result_digest, verify

REPO = Path(__file__).resolve().parents[2]
CONFIGS = {
    "min": ("syntax", "min"), "max": ("syntax", "max"),
    "optimized_min": ("optimized", "min"), "optimized_max": ("optimized", "max"),
}


def capture(command):
    """Capture version and repository facts without a shell."""
    return subprocess.run(command, cwd=REPO, check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.strip()


def sources():
    """Fingerprint the benchmark and the existing helpers it directly uses."""
    paths = [REPO / "scripts/join_benchmark.py", *sorted((REPO / "scripts/joinbench").glob("*.py")),
             REPO / "scripts/experiments/artifacts.py", REPO / "scripts/experiments/datasets.py",
             REPO / "scripts/experiments/results.py"]
    return {path.relative_to(REPO).as_posix(): source_checksum(path) for path in paths}


def machine():
    """Record observed guest hardware; do not infer the physical host's storage."""
    cpu, memory = platform.processor(), "unknown"
    if Path("/proc/cpuinfo").exists():
        cpu = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                    if line.startswith("model name")), cpu)
    if Path("/proc/meminfo").exists():
        memory = Path("/proc/meminfo").read_text().splitlines()[0]
    return {"cpu": cpu, "logical_cpus": os.cpu_count(), "memory": memory,
            "os": platform.platform(), "storage": "Repository filesystem; physical host device not verified"}


def verify_inputs(directory, original_manifest, snapshot=None):
    """Compare current inputs and any imported snapshot to the original immutable manifest."""
    if verify(directory) != original_manifest:
        raise ValueError("Dataset manifest changed during the sweep")
    if snapshot is not None:
        for name, expected in original_manifest["files"].items():
            if checksum(snapshot / name) != expected["sha256"]:
                raise ValueError(f"Preparation input checksum mismatch: {name}")


def warm_cache(database):
    """Sequentially read every input file before launch, without claiming cache residency."""
    files, count = [], 0
    for path in sorted(database.rglob("*")):
        if path.is_file():
            size = 0
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    size += len(block)
            files.append({"path": path.relative_to(database).as_posix(), "bytes": size})
            count += size
    if not files:
        raise ValueError("No database files to pre-read")
    return {"method": "Sequentially read all catalog and binary files immediately before JVM launch",
            "scope": "Pre-read warm filesystem cache; residency is not locked; JVM/JIT and CPU caches uncontrolled",
            "files": files, "bytes_read": count}


def check_process_interval(started_at, finished_at, elapsed_seconds, timeout):
    """Reject interrupted intervals or clock steps that compromise trial conditions."""
    wall_seconds = (datetime.fromisoformat(finished_at) - datetime.fromisoformat(started_at)).total_seconds()
    if abs(wall_seconds - elapsed_seconds) > 5:
        raise ValueError("Process wall clock and monotonic interval differ by more than five seconds")
    if elapsed_seconds > timeout:
        raise ValueError("Process exceeded its timeout even though an exit was observed")


def launch(directory, sql, settings, mode="optimized", stdout_path=None):
    """Execute one CLI session and preserve command, PID, logs and failures."""
    directory.mkdir(parents=True, exist_ok=True)
    if (directory / "logs").exists():
        raise ValueError(f"Session directory already contains logs: {directory}")
    script = directory / "workload.sql"
    script.write_text(sql, encoding="ascii")
    command = [settings["java"], f"-Xmx{settings['heap']}", "-jar", settings["jar"],
               "-j", mode, "-f", "workload.sql"]
    metadata = {"command": command, "cwd": str(directory), "status": "pending",
                "started_at": datetime.now(timezone.utc).isoformat(),
                "stdout": str(stdout_path) if stdout_path else "operating-system null device"}
    process = None
    started_monotonic = time.monotonic()
    try:
        with open(stdout_path or os.devnull, "wb") as out, (directory / "stderr.log").open("wb") as err:
            process = subprocess.Popen(command, cwd=directory, stdout=out, stderr=err)
            metadata["pid"] = process.pid
            write_json(directory / "process.json", metadata)
            try:
                metadata["returncode"] = process.wait(timeout=settings["timeout"])
            except BaseException:
                process.kill()
                process.wait()
                raise
        if metadata["returncode"]:
            raise RuntimeError(f"Engine exited {metadata['returncode']}; see {directory / 'stderr.log'}")
        metadata["monotonic_elapsed_seconds"] = time.monotonic() - started_monotonic
        metadata["finished_at"] = datetime.now(timezone.utc).isoformat()
        check_process_interval(metadata["started_at"], metadata["finished_at"],
                               metadata["monotonic_elapsed_seconds"], settings["timeout"])
        metadata["status"] = "complete"
    except BaseException as error:
        metadata.update(status="failed", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        metadata.setdefault("finished_at", datetime.now(timezone.utc).isoformat())
        write_json(directory / "process.json", metadata)
    return metadata


def run(args):
    """Prepare once, validate all outputs independently, then measure the shuffled matrix."""
    from .analysis import extract_trial, load_records
    datasets = args.datasets.resolve()
    manifest = verify(datasets)
    if not re.fullmatch(r"[1-9][0-9]*[kKmMgG]?", args.heap):
        raise ValueError("Heap must be a positive JVM size")
    if args.repetitions < (1 if args.diagnostic else 5) or args.timeout <= 0:
        raise ValueError("Use at least five repetitions, or explicitly request --diagnostic")
    jar = args.jar.resolve()
    if not jar.is_file():
        raise ValueError("Missing engine JAR; run mvn -B verify")
    java = shutil.which(args.java)
    if not java:
        raise ValueError("Java executable not found")
    java = str(Path(java).resolve())
    version = capture([java, "-version"])
    if not re.search(r'version "(?:2[5-9]|[3-9][0-9])(?:\.|\")', version):
        raise ValueError("Java 25 or newer is required")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    settings = {"java": java, "heap": args.heap, "jar": str(jar), "timeout": args.timeout}
    jobs = [(config, repetition) for repetition in range(1, args.repetitions + 1) for config in CONFIGS]
    random.Random(args.order_seed).shuffle(jobs)
    metadata = {"format_version": 1, "status": "running", "diagnostic": args.diagnostic,
                "started_at": datetime.now(timezone.utc).isoformat(), "machine": machine(),
                "jvm_version": version, "python_version": platform.python_version(),
                "settings": settings, "engine_commit": capture(["git", "rev-parse", "HEAD"]),
                "working_tree_status": capture(["git", "status", "--porcelain"]),
                "engine_jar_sha256": checksum(jar), "engine_content_sha256": engine_fingerprint(jar),
                "source_sha256": sources(), "dataset_manifest": manifest,
                "dataset_directory": str(datasets), "repetitions": args.repetitions,
                "order_seed": args.order_seed, "execution_order": jobs, "correctness": [],
                "cache_condition": "Pre-read warm filesystem cache; fresh JVM per SELECT; no in-JVM warmup",
                "process_interval_guard": "Reject wall/monotonic differences above 5 seconds and processes exceeding timeout",
                "partition_rows": 1000, "logging": "Unmodified packaged logging configuration",
                "timing": "Executor SELECT durationMs; includes planning/execution/CSV to null; excludes JVM startup/catalog loading",
                "ambient_java_options": {key: os.environ.get(key, "") for key in
                                         ("JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS")}}
    write_json(output / "run.json", metadata)
    preparation = output / "preparation"
    try:
        inputs = preparation / "inputs"
        inputs.mkdir(parents=True)
        for table in TABLES:
            shutil.copyfile(datasets / f"{table}.csv", inputs / f"{table}.csv")
        verify_inputs(datasets, manifest, snapshot=inputs)
        sql = SCHEMA + "".join(f"COPY {table} FROM 'inputs/{table}.csv';\n" for table in TABLES)
        launch(preparation, sql, settings)
        copies = [row for row in load_records(preparation) if row[5] == "Executor" and "statement=COPY " in row[6]]
        counts = {dict(re.findall(r"(\w+)=(\S+)", row[6]))["table"]:
                  int(dict(re.findall(r"(\w+)=(\S+)", row[6]))["rows"]) for row in copies}
        if counts != {table: manifest["files"][f"{table}.csv"]["rows"] for table in TABLES}:
            raise ValueError("Preparation imported incorrect row counts")
        metadata["catalogs"] = {path.name: json.loads(path.read_text())
                                for path in sorted((preparation / "data/catalog").glob("*.json"))}
        expected = expected_digest(datasets)
        if expected[0] != manifest["expected_rows"]:
            raise ValueError("Independent result count disagrees with the dataset manifest")
        for config, (mode, order) in CONFIGS.items():
            directory = output / "correctness" / config
            shutil.copytree(preparation / "data", directory / "data")
            result_file = directory / "result.csv"
            launch(directory, QUERIES[order], settings, mode, result_file)
            actual = result_digest(result_file, order)
            if actual != expected:
                raise ValueError(f"Independent result verification failed: {config}")
            extract_trial(directory, manifest["expected_rows"], config=config)
            metadata["correctness"].append({"config": config, "rows": actual[0],
                                             "canonical_sha256": actual[1], "verified_against": "Independent Python enumeration"})
            shutil.rmtree(directory / "data")
        write_json(output / "run.json", metadata)
        for index, (config, repetition) in enumerate(jobs, 1):
            print(f"[{index}/{len(jobs)}] {config} repetition={repetition}", flush=True)
            directory = output / "trials" / f"{index:03d}-{config}-r{repetition}"
            shutil.copytree(preparation / "data", directory / "data")
            trial = {"config": config, "repetition": repetition, "status": "pending",
                     "fresh_jvm": True, "warm_cache": warm_cache(directory / "data")}
            write_json(directory / "trial.json", trial)
            mode, order = CONFIGS[config]
            try:
                trial.update(launch(directory, QUERIES[order], settings, mode))
                trial.update(extract_trial(directory, manifest["expected_rows"], config=config))
                trial["status"] = "complete"
            except BaseException as error:
                trial.update(status="failed", error=f"{type(error).__name__}: {error}")
                raise
            finally:
                write_json(directory / "trial.json", trial)
            shutil.rmtree(directory / "data")
        verify_inputs(datasets, manifest, snapshot=inputs)
        if sources() != metadata["source_sha256"] or checksum(jar) != metadata["engine_jar_sha256"]:
            raise ValueError("Benchmark source or engine JAR changed during the sweep")
        metadata["status"] = "complete"
        shutil.rmtree(preparation / "data")
    except BaseException as error:
        metadata.update(status="failed", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        metadata["finished_at"] = datetime.now(timezone.utc).isoformat()
        write_json(output / "run.json", metadata)
    return output
