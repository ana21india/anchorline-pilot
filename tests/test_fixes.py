"""Regression tests for the fixes in FIXES (phase 1-4). Heavy tests run the offline simulation in subprocesses."""
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_sim(seed, emails=False, end="2026-12-18"):
    env = dict(os.environ, SIM_SEED=str(seed), SIM_EMAILS="1" if emails else "0", SIM_END=end, SIM_JSON="1",
               PYTHONPATH=ROOT)
    out = subprocess.run([sys.executable, os.path.join(ROOT, "tests", "simulate.py")], env=env,
                         capture_output=True, text=True, timeout=600)
    lines = [l for l in out.stdout.splitlines() if l.startswith("SIMJSON ")]
    assert lines, "simulation produced no summary:\n" + out.stdout[-800:] + out.stderr[-800:]
    return json.loads(lines[0][8:])


def test_A_twenty_trades_closed_by_pilot_end_every_seed():
    with ThreadPoolExecutor(4) as ex:
        results = list(ex.map(run_sim, range(1, 13)))
    # control: the harness works (trades happen, no broker violations)
    assert all(r["orders"] > 0 and not r["violations"] for r in results), results
    bad = [(i + 1, r["closed"], r["open_positions"]) for i, r in enumerate(results)
           if r["closed"] < 20 or r["open_positions"]]
    assert not bad, f"seed, closed, still-open: {bad}"
