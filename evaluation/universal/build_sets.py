import argparse
import importlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from evaluation.universal import specgen  # noqa: E402

SETS = {"holdout2": ("specs_holdout2", 7200), "dev": ("specs_dev", 7300), "validation": ("specs_val", 7400)}
HERE = os.path.dirname(os.path.abspath(__file__))

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("set", choices=SETS)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    mod, seed = SETS[a.set]
    specs = importlib.import_module(f"evaluation.universal.{mod}").SPECS
    out = a.out or os.path.join(HERE, "data", a.set)
    print(specgen.build_set(specs, out, seed))
