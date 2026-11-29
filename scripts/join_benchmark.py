#!/usr/bin/env python3
"""Generate, measure and analyze the Exercise 12 join-order benchmark."""

import argparse
import subprocess
import sys
from pathlib import Path

from joinbench.datasets import generate
from joinbench.runner import REPO, run
from joinbench.analysis import analyze


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    generator = commands.add_parser("generate")
    generator.add_argument("--output", type=Path, required=True)
    generator.add_argument("--seed", type=int, default=42)
    generator.add_argument("--customers", type=int, default=1000)
    generator.add_argument("--facts-per-customer", type=int, default=100)
    runner = commands.add_parser("run")
    runner.add_argument("--datasets", type=Path, required=True)
    runner.add_argument("--output", type=Path, required=True)
    runner.add_argument("--heap", required=True)
    runner.add_argument("--repetitions", type=int, default=5)
    runner.add_argument("--order-seed", type=int, default=42)
    runner.add_argument("--timeout", type=float, default=300)
    runner.add_argument("--java", default="java")
    runner.add_argument("--jar", type=Path, default=REPO / "target/engine.jar")
    runner.add_argument("--diagnostic", action="store_true")
    analysis = commands.add_parser("analyze")
    analysis.add_argument("run", type=Path)
    analysis.add_argument("--output", type=Path, required=True)
    analysis.add_argument("--diagnostic", action="store_true")
    analysis.add_argument("--no-plots", action="store_true")
    return cli


def main():
    args = parser().parse_args()
    try:
        if args.command == "generate":
            generate(args.output, args.customers, args.facts_per_customer, args.seed)
        elif args.command == "run":
            run(args)
        else:
            summaries = analyze(args.run, args.output, plots=not args.no_plots, diagnostic=args.diagnostic)
            for row in summaries:
                print(f"{row['config']}: median={row['median_ms']} ms range={row['min_ms']}–{row['max_ms']} ms n={row['count']}")
        return 0
    except (ValueError, OSError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Join benchmark error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
