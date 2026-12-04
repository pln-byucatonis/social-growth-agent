#!/usr/bin/env python3
"""Split the unittest suite into N balanced shards for CI.

Each test module (tests/test_*.py) goes to one shard; a module heavier than half a shard is split
into its TestCase classes. Units are packed longest-first onto the least-loaded shard (LPT), using
the per-module wall times in scripts/test_timings.json. A module that is not in the timing file (a
new one) is estimated from its number of `def test_` methods times the median seconds-per-test of
the timed modules, so new modules are always run. `--check` proves every test runs exactly once.

Usage (from the repo root):
  python scripts/test_shards.py --shards 6 --plan             # show the split
  python scripts/test_shards.py --shards 6 --index 0          # print shard 0's modules
  python scripts/test_shards.py --shards 6 --index 0 --run    # run shard 0 (python -m unittest ...)
  python scripts/test_shards.py --shards 6 --check            # every test in exactly one shard
  python scripts/test_shards.py --update-timings --jobs 4     # re-time every module, rewrite the JSON

Modules are named `tests.test_x`; tests/__init__.py puts tests/ on sys.path so the modules'
`from helpers import ...` resolves either way.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import statistics
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
TIMINGS = Path(__file__).resolve().parent / "test_timings.json"
DEFAULT_PER_TEST = 1.2  # seconds; only used if the timing file is empty or missing
MIN_ESTIMATE = 2.0  # interpreter start + imports
SPLIT_MIN = 30.0  # never split a module faster than this


def discover() -> list[str]:
    return sorted(p.stem for p in TESTS.glob("test_*.py"))


def count_tests(module: str) -> int:
    src = (TESTS / f"{module}.py").read_text(encoding="utf-8")
    return len(re.findall(r"^\s+(?:async\s+)?def test_\w*\(", src, re.M))


def test_classes(module: str) -> dict[str, int] | None:
    """Top-level TestCase classes of a module -> number of test methods they define.
    None when the module can't be split safely (tests outside a class, or nothing found)."""
    tree = ast.parse((TESTS / f"{module}.py").read_text(encoding="utf-8"))
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef)]
    names: set[str] = set()
    changed = True
    while changed:  # TestCase subclasses, directly or through another class in this module
        changed = False
        for c in classes:
            bases = {ast.unparse(b).split(".")[-1] for b in c.bases}
            if c.name not in names and any(b.endswith("TestCase") or b in names for b in bases):
                names.add(c.name)
                changed = True
    counts = {c.name: sum(isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name.startswith("test")
                          for f in c.body) for c in classes if c.name in names}
    if not counts or sum(counts.values()) != count_tests(module):
        return None
    return counts


def load_timings() -> dict[str, float]:
    try:
        data = json.loads(TIMINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: float(v) for k, v in data.get("modules", {}).items()}


def units(n: int) -> dict[str, float]:
    """unittest names (`tests.test_x`, or `tests.test_x.SomeTest` for a split module) -> est. seconds.
    A module heavier than half a shard is split into its TestCase classes, weighted by test count."""
    modules = discover()
    timed = load_timings()
    rates = [timed[m] / c for m in modules if m in timed and (c := count_tests(m))]
    per_test = statistics.median(rates) if rates else DEFAULT_PER_TEST
    w = {m: timed[m] if m in timed else max(MIN_ESTIMATE, per_test * count_tests(m)) for m in modules}
    split_over = max(SPLIT_MIN, sum(w.values()) / n / 2)
    out: dict[str, float] = {}
    for m in modules:
        classes = test_classes(m) if n > 1 and w[m] > split_over else None
        if classes and len(classes) > 1:
            total = sum(classes.values())
            for cls, k in classes.items():
                out[f"tests.{m}.{cls}"] = max(1.0, w[m] * k / total) if total else 1.0
        else:
            out[f"tests.{m}"] = w[m]
    return out


def plan(n: int) -> list[tuple[float, list[str]]]:
    if n < 1:
        raise SystemExit("--shards must be >= 1")
    w = units(n)
    shards: list[tuple[float, list[str]]] = [(0.0, []) for _ in range(n)]
    for u in sorted(w, key=lambda u: (-w[u], u)):  # deterministic: same input -> same split
        i = min(range(n), key=lambda i: (shards[i][0], i))
        shards[i] = (shards[i][0] + w[u], shards[i][1] + [u])
    return [(load, sorted(us)) for load, us in shards]


def check(n: int) -> int:
    """Load every shard's names with unittest and compare with whole-module discovery: every test
    must land in exactly one shard."""
    import unittest

    sys.path[:0] = [str(ROOT), str(TESTS)]

    def ids(suite) -> list[str]:
        out = []
        for t in suite:
            out.extend(ids(t) if isinstance(t, unittest.TestSuite) else [t.id()])
        return out

    loader = unittest.TestLoader()
    want = sorted(ids(loader.loadTestsFromNames([f"tests.{m}" for m in discover()])))
    got = sorted(i for _, names in plan(n) for i in ids(loader.loadTestsFromNames(names)))
    if want != got:
        missing, extra = sorted(set(want) - set(got)), sorted(set(got) - set(want))
        dupes = len(got) - len(set(got))
        print(f"shard split is wrong: {len(missing)} missing {missing[:5]}, {len(extra)} extra {extra[:5]}, {dupes} duplicated")
        return 1
    print(f"shard split OK: {len(got)} tests across {n} shards, each exactly once")
    return 0


def update_timings(jobs: int) -> int:
    """Run every module on its own (`jobs` at a time) and write the wall times to the timing file."""
    import time
    from concurrent.futures import ThreadPoolExecutor

    def timed(m: str) -> tuple[str, float, int]:
        t = time.monotonic()
        rc = subprocess.call([sys.executable, "-m", "unittest", f"tests.{m}"], cwd=ROOT,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return m, round(time.monotonic() - t, 1), rc

    with ThreadPoolExecutor(jobs) as ex:
        results = list(ex.map(timed, discover()))
    failed = [m for m, _, rc in results if rc]
    TIMINGS.write_text(json.dumps({
        "note": f"seconds per test module, {jobs} modules timed in parallel; regenerate with --update-timings",
        "modules": {m: dt for m, dt, _ in sorted(results)},
    }, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {TIMINGS.name}: {len(results)} modules, {sum(dt for _, dt, _ in results):.0f}s total")
    if failed:
        print("failed (timed anyway): " + " ".join(failed))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--shards", type=int)
    ap.add_argument("--update-timings", action="store_true", help="re-time every module, rewrite the JSON")
    ap.add_argument("--jobs", type=int, default=4, help="parallel modules for --update-timings")
    ap.add_argument("--index", type=int, help="0-based shard to print or run")
    ap.add_argument("--plan", action="store_true", help="print every shard with its estimated seconds")
    ap.add_argument("--run", action="store_true", help="run the shard with python -m unittest")
    ap.add_argument("--check", action="store_true", help="verify every test lands in exactly one shard")
    a = ap.parse_args(argv)
    if a.update_timings:
        return update_timings(a.jobs)
    if a.shards is None:
        ap.error("--shards is required")
    if a.check:
        return check(a.shards)
    shards = plan(a.shards)
    if a.plan or a.index is None:
        for i, (load, mods) in enumerate(shards):
            print(f"shard {i}: ~{load:.0f}s, {len(mods)} units: {' '.join(mods)}")
        return 0
    if not 0 <= a.index < a.shards:
        raise SystemExit(f"--index must be in 0..{a.shards - 1}")
    load, names = shards[a.index]
    if not a.run:
        print(" ".join(names))
        return 0
    print(f"shard {a.index}/{a.shards}: ~{load:.0f}s, {len(names)} units: {' '.join(names)}", flush=True)
    if not names:
        return 0
    return subprocess.call([sys.executable, "-m", "unittest", *names], cwd=ROOT)


if __name__ == "__main__":
    sys.exit(main())
