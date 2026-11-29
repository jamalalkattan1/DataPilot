"""Unified catalog model (Phase 5.2; ENTERPRISE_ARCHITECTURE §2.3, ADR-013 basics; technique N-06).

namespaces -> objects -> fields -> relationships. Relational engines map schema -> namespace and table/view -> object;
MongoDB (step 5.7) will map database -> namespace and collection -> object with nested fields.

`SchemaInfo` (core/db_connector.py) stays the type every existing caller uses. It is *derived* from a Catalog with
`to_schema_info`, and `from_schema_info` builds a Catalog from it; the round trip is exact (tests/test_catalog_model.py),
so existing behaviour does not depend on which side produced the SchemaInfo.

Each object carries its original relational info dict unchanged (`info`), so fields the model does not model explicitly
(check constraints, indexes, comments, view definitions, row counts filled in by the profiler) survive the round trip.
"""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field


@dataclass
class Field:
    name: str
    type: str
    nullable: bool = True
    primary_key: bool = False
    comment: str | None = None
    path: tuple = ()          # nested path for document fields (5.7); () for relational columns


@dataclass
class Relationship:
    column: str
    ref_object: str
    ref_column: str
    constraint: str | None = None
    provenance: str = "declared"   # declared | inferred | human_confirmed


@dataclass
class CatalogObject:
    name: str                      # key used by SchemaInfo.tables (unqualified today; qualified once 5.5 lands)
    namespace: str | None
    kind: str                      # table | view | collection
    fields: list[Field]
    relationships: list[Relationship]
    fingerprint: str
    identity: str | None = None    # stable engine identity (PG oid, SQL Server object_id, MongoDB UUID); None = unavailable
    info: dict = field(default_factory=dict)


@dataclass
class Catalog:
    dbms: str
    dialect: str
    default_schema: str | None
    schema_names: list
    objects: dict                  # name -> CatalogObject, in introspection order
    schema_text: str = ""
    fingerprint: str = ""
    version: int | None = None     # assigned by core.catalog.versioning when stored

    @property
    def namespaces(self) -> list:
        seen = []
        for obj in self.objects.values():
            if obj.namespace not in seen:
                seen.append(obj.namespace)
        return seen


def overall_fingerprint(object_fps: dict) -> str:
    """Same formula as core.db_connector.introspect_schema."""
    return hashlib.sha256(json.dumps(sorted(object_fps.items())).encode("utf-8")).hexdigest()[:32]


def from_schema_info(schema, identities: dict | None = None) -> Catalog:
    """Build a Catalog from a SchemaInfo. `identities` maps object name -> stable engine identity."""
    identities = identities or {}
    default_ns = schema.default_schema
    objects = {}
    for name, info in schema.tables.items():
        fields = [Field(name=c["name"], type=c["type"], nullable=c.get("nullable", True),
                        primary_key=bool(c.get("primary_key")), comment=c.get("comment"))
                  for c in info.get("columns", [])]
        rels = [Relationship(column=fk["column"], ref_object=fk["ref_table"], ref_column=fk["ref_column"],
                             constraint=fk.get("constraint"))
                for fk in info.get("foreign_keys", [])]
        fp = schema.table_fingerprints.get(name, "")
        if not fp:
            from core.db_connector import table_fingerprint
            fp = table_fingerprint(info)
        objects[name] = CatalogObject(
            name=name, namespace=info.get("schema") or default_ns, kind=info.get("kind", "table"), fields=fields,
            relationships=rels, fingerprint=fp, identity=identities.get(name), info=copy.deepcopy(info))
    return Catalog(dbms=schema.dbms, dialect=schema.dialect, default_schema=default_ns,
                   schema_names=list(schema.schema_names or []), objects=objects, schema_text=schema.schema_text,
                   fingerprint=schema.fingerprint or overall_fingerprint({n: o.fingerprint for n, o in objects.items()}))


def to_schema_info(catalog: Catalog):
    """Derive the backward-compatible SchemaInfo. Returns fresh copies; mutating it does not change the catalog."""
    from core.db_connector import SchemaInfo
    tables = {name: copy.deepcopy(obj.info) for name, obj in catalog.objects.items()}
    return SchemaInfo(dbms=catalog.dbms, dialect=catalog.dialect, tables=tables, schema_text=catalog.schema_text,
                      default_schema=catalog.default_schema, schema_names=list(catalog.schema_names),
                      fingerprint=catalog.fingerprint,
                      table_fingerprints={name: obj.fingerprint for name, obj in catalog.objects.items()},
                      catalog_version=catalog.version)


def to_json(catalog: Catalog) -> str:
    return json.dumps({
        "dbms": catalog.dbms, "dialect": catalog.dialect, "default_schema": catalog.default_schema,
        "schema_names": catalog.schema_names, "schema_text": catalog.schema_text, "fingerprint": catalog.fingerprint,
        "objects": [{"name": o.name, "namespace": o.namespace, "kind": o.kind, "fingerprint": o.fingerprint,
                     "identity": o.identity, "info": o.info} for o in catalog.objects.values()],
    }, default=str, sort_keys=True)


def from_json(blob: str, version: int | None = None) -> Catalog:
    from core.db_connector import SchemaInfo
    d = json.loads(blob)
    tables = {o["name"]: o["info"] for o in d["objects"]}
    schema = SchemaInfo(dbms=d["dbms"], dialect=d["dialect"], tables=tables, schema_text=d["schema_text"],
                        default_schema=d["default_schema"], schema_names=d["schema_names"], fingerprint=d["fingerprint"],
                        table_fingerprints={o["name"]: o["fingerprint"] for o in d["objects"]})
    cat = from_schema_info(schema, {o["name"]: o["identity"] for o in d["objects"] if o.get("identity")})
    cat.version = version
    return cat
