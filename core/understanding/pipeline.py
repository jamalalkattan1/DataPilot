"""Orchestrates the ten understanding stages in their fixed order; each stage reads only the outputs of earlier stages."""
from __future__ import annotations

import time

from core.understanding import business, crosscol, meaning, patterns, profiling, relations, structure, validation
from core.understanding.common import Reader


def understand(engine, schema, *, budget: int = 6000, base_profiles: dict | None = None) -> dict:
    reader = Reader(engine, budget=budget)
    km: dict = {"stages": {}, "timings": {}}

    def run(key, fn):
        t0 = time.perf_counter()
        km[key.split("_", 1)[1]] = fn()
        km["timings"][key] = round(time.perf_counter() - t0, 3)
        km["stages"][key] = "done"

    run("1_structure", lambda: structure.discover(engine, schema, reader))
    run("2_profiles", lambda: profiling.profile(engine, schema, km["structure"], reader, base=base_profiles))
    run("3_patterns", lambda: patterns.discover(engine, schema, km["structure"], km["profiles"], reader))
    run("4_crosscol", lambda: crosscol.analyze(engine, schema, km["structure"], km["profiles"], km["patterns"], reader))
    run("5_relations", lambda: relations.discover(engine, schema, km["structure"], km["profiles"], km["patterns"], km["crosscol"], reader))
    run("6_meaning", lambda: meaning.understand(schema, km["structure"], km["profiles"], km["patterns"], km["crosscol"], km["relations"]))
    run("7_business", lambda: business.discover(engine, schema, km["structure"], km["profiles"], km["patterns"], km["crosscol"],
                                                 km["relations"], km["meaning"], reader))
    run("8_validation", lambda: validation.validate(engine, schema, km["structure"], km["profiles"], km["patterns"], km["crosscol"],
                                                    km["relations"], km["meaning"], km["business"], reader))
    km["reader"] = {"queries": reader.queries, "failures": reader.failures}
    return km
