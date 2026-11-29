"""Database understanding pipeline: ten ordered stages that build one evidence-based Database Knowledge Model.

    1 structure      structural discovery            (declared metadata as declarations; observed storage, shape)
    2 profiling      data profiling                  (representative sample, exact counts, distributions)
    3 patterns       data pattern discovery          (value formats and value types, dirty / inconsistent values)
    4 cross_column   cross-column analysis           (keys, functional dependencies, date order, status links, sequences)
    5 relationships  relationship discovery          (direct, composite, conditional; data evidence first)
    6 semantics      semantic understanding          (column roles, table kinds, entities, concepts from evidence)
    7 business_logic business logic discovery        (lifecycles, sign conventions, derived measures, validity, duplicates)
    8 validation     hypothesis validation           (targeted read-only checks; conflicts resolved; tiers recalibrated)
    9 knowledge      database knowledge model        (one graph of facts, inferences and hypotheses with evidence)
   10 names          name-based investigation        (LAST RESORT: only for what is still unknown; never overrides data)

Names are not read by stages 1-9 (a stage that needs an identifier to address a column uses it as an opaque key). Every
conclusion carries evidence and a tier: observed / strong / supported / weak / ambiguous / unknown.
"""
from core.understanding.pipeline import understand  # noqa: F401
