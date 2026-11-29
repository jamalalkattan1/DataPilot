"""Engine adapter contract (Phase 5.5; ENTERPRISE_ARCHITECTURE §2.1).

An adapter knows the engine-specific facts the rest of DATAPILOT must not hard-code: which namespaces are system namespaces,
which extra namespaces to discover, how a table is addressed, and its SQL dialect for sqlglot. Connection handling, read-only
enforcement and introspection stay in core/db_connector.py, which asks the adapter. Document engines (MongoDB, 5.7) implement
the same `name` / `kind` surface with a different catalog builder.
"""
from __future__ import annotations


class EngineAdapter:
    name = "generic"
    kind = "relational"          # relational | document
    sqlglot_dialect = None       # None = sqlglot's default dialect
    system_namespaces: frozenset = frozenset()
    system_prefixes: tuple = ()

    def is_system_namespace(self, ns: str) -> bool:
        n = (ns or "").lower()
        return n in self.system_namespaces or any(n.startswith(p) for p in self.system_prefixes)

    def extra_namespaces(self, schema_names: list, default_ns: str | None) -> list:
        """Namespaces to discover besides the default one, in a stable order, filtered by DISCOVERY_NAMESPACES."""
        from config import Config
        mode = (getattr(Config, "DISCOVERY_NAMESPACES", "all") or "all").strip()
        if mode.lower() in ("default", "default-only", "none"):
            return []
        wanted = None if mode.lower() == "all" else {n.strip().lower() for n in mode.split(",") if n.strip()}
        out = []
        for ns in schema_names or []:
            if not ns or ns == default_ns or self.is_system_namespace(ns):
                continue
            if wanted is not None and ns.lower() not in wanted:
                continue
            out.append(ns)
        return sorted(out, key=str.lower)
