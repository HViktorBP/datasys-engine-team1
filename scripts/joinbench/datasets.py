"""Generate balanced fact tables and independently enumerate the expected join."""

import csv
import hashlib
import json
import random
from collections import defaultdict
from pathlib import Path

from experiments.datasets import checksum, write_json

DEFAULT_SEED = 42
TABLES = ("customers", "orders", "shipments")
PREDICATES = "o_custname = s_custname AND s_custname = c_name AND c_city = 'city042'"
QUERIES = {
    "min": f"SELECT * FROM customers, shipments, orders WHERE {PREDICATES};\n",
    "max": f"SELECT * FROM orders, shipments, customers WHERE {PREDICATES};\n",
}
SCHEMA = """CREATE TABLE customers (c_name STRING, c_city STRING);
CREATE TABLE orders (o_orderkey LONG, o_custname STRING, o_quantity LONG);
CREATE TABLE shipments (s_shipkey LONG, s_custname STRING, s_weight DOUBLE);
"""


def read_rows(path):
    """Read headerless generated ASCII rows without assuming row order."""
    with path.open(encoding="ascii", newline="") as stream:
        return list(csv.reader(stream))


def generate(output: Path, customers=1000, facts_per_customer=100, seed=DEFAULT_SEED):
    """Create exact 1% selectivity and balanced, independently shuffled foreign keys."""
    if customers < 100 or customers % 100 or facts_per_customer < 1:
        raise ValueError("Customers must be a positive multiple of 100; facts must be positive")
    output.mkdir(parents=True, exist_ok=False)
    with (output / "customers.csv").open("w", encoding="ascii", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerows((f"customer{index:06d}", f"city{index % 100:03d}")
                         for index in range(customers))
    for offset, name in enumerate(("orders", "shipments")):
        rng = random.Random(seed + offset)
        keys = [index for index in range(customers) for _ in range(facts_per_customer)]
        rng.shuffle(keys)
        with (output / f"{name}.csv").open("w", encoding="ascii", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            for index, key in enumerate(keys, 1):
                value = str(rng.randint(1, 10)) if name == "orders" else f"{rng.randint(1, 1000)}.0"
                writer.writerow((index, f"customer{key:06d}", value))
    for order, query in QUERIES.items():
        (output / f"{order}.sql").write_text(query, encoding="ascii")
    selected = customers // 100
    manifest = {
        "format_version": 1, "seed": seed, "fact_seeds": [seed, seed + 1],
        "customers": customers, "cities": 100, "facts_per_customer": facts_per_customer,
        "facts_per_table": customers * facts_per_customer, "selected_customers": selected,
        "filter": "c_city = 'city042'", "selectivity": 0.01,
        "expected_rows": selected * facts_per_customer ** 2,
        "first_intermediate": {"min": selected * facts_per_customer,
                               "max": customers * facts_per_customer ** 2},
        "files": {f"{table}.csv": {"sha256": checksum(output / f"{table}.csv"),
                                   "bytes": (output / f"{table}.csv").stat().st_size,
                                   "rows": customers if table == "customers" else customers * facts_per_customer}
                  for table in TABLES},
    }
    write_json(output / "manifest.json", manifest)
    return manifest


def verify(directory: Path):
    """Reject modified input files before preparing or measuring a database."""
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format_version") != 1 or set(manifest["files"]) != {f"{t}.csv" for t in TABLES}:
        raise ValueError("Unsupported dataset manifest")
    for name, metadata in manifest["files"].items():
        path = directory / name
        if checksum(path) != metadata["sha256"] or path.stat().st_size != metadata["bytes"]:
            raise ValueError(f"Dataset checksum mismatch: {name}")
    return manifest


def digest(rows):
    """Hash a sorted bag of canonical rows, retaining duplicate multiplicities."""
    lines = sorted(",".join(row) + "\n" for row in rows)
    result = hashlib.sha256()
    for line in lines:
        result.update(line.encode("ascii"))
    return len(lines), result.hexdigest()


def expected_digest(directory: Path):
    """Enumerate matching pairs independently of engine planning and its operators."""
    selected = {name: city for name, city in read_rows(directory / "customers.csv") if city == "city042"}
    orders, shipments = defaultdict(list), defaultdict(list)
    for name, groups in (("orders", orders), ("shipments", shipments)):
        for row in read_rows(directory / f"{name}.csv"):
            if row[1] in selected:
                groups[row[1]].append(row)
    return digest([name, city, *shipment, *order]
                  for name, city in selected.items()
                  for shipment in shipments[name] for order in orders[name])


def result_digest(path: Path, order: str):
    """Normalize SELECT * to customers/shipments/orders columns before hashing."""
    rows = read_rows(path)
    if order not in QUERIES or any(len(row) != 8 for row in rows):
        raise ValueError("Unknown FROM order or malformed SELECT row")
    if order == "max":
        rows = [row[6:8] + row[3:6] + row[0:3] for row in rows]
    return digest(rows)
