"""Translate the compact table request using the NHANES participant and release conventions."""
import re

from pydantic import model_validator

from epi_agent.db_rag.simple_plan import SimpleSaveArguments, _assemble, _reduction, _unsupported
from .joins import join_operation


class ReleaseSaveArguments(SimpleSaveArguments):
    """Only advertise inputs supported by codebook-based preparation."""

    @model_validator(mode="after")
    def release_only(self):
        if not self.plan.cycles or any(
            t.model_fields_set & {"keys", "identifiers", "first_by"} for t in self.plan.tables
        ):
            raise ValueError("Specify releases and use only the advertised table fields.")
        return self

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema, handler):
        schema = handler(core_schema)
        plan = handler.resolve_ref_schema(schema["properties"]["plan"])
        fields = plan["properties"]
        fields["source"]["description"] = "Exact release source if supplied."
        fields["cycles"]["minItems"] = 1
        plan["required"].append("cycles")
        table = handler.resolve_ref_schema(fields["tables"]["items"])["properties"]
        for key in ("keys", "identifiers", "first_by"):
            table.pop(key)
        return schema


def expand_cycles(plan, provider):
    cycles, tables = plan.cycles, plan.tables
    if (provider.cycles and len(cycles) < 2) or (not provider.cycles and cycles != [provider.cycle]):
        _unsupported("Choose the NHANES MCP study matching the requested releases.")
    if len(set(cycles)) != len(cycles) or plan.source and plan.source != provider.source_id:
        _unsupported("Use each release once with its matching source.")
    source = provider.source_id
    mappings = [dict(cycle=c, tables={}) for c in cycles] if len(cycles) > 1 else []
    if not mappings and plan.pool_derivations:
        _unsupported("Pool derivations require multiple cycles.")
    names = {t.names[0]: f"t{i}" if mappings else t.names[0] for i, t in enumerate(tables, 1)}
    anchor = tables[0].names[0]
    required = [dict(source=source, table=names[anchor], column="SEQN")]
    operations = [join_operation(source, names[t.join_from or anchor], names[t.names[0]], t.join)
                  for t in tables[1:]]
    reductions, filters = [], []
    extra = {name: set() for name in names}
    for pred in plan.predicates:
        if not pred.references or not pred.predicate.strip() or set(pred.references) - names.keys():
            _unsupported("Supply a predicate and exact references to selected tables.")
        refs = []
        for physical, cols in pred.references.items():
            if not cols:
                _unsupported("List all predicate columns.")
            extra[physical].update(cols)
            refs.extend(dict(source=source, table=names[physical], column=c) for c in cols)
        filters.append(dict(description=pred.description, predicate=pred.predicate, referenced_columns=refs))
    for table in tables:
        name = names[table.names[0]]
        selected = set(table.columns)
        if table.keys or table.identifiers:
            _unsupported("NHANES supplies the SEQN key and participant identifier.")
        if mappings and not table.compatibility.strip():
            _unsupported("Explain measurement comparability for each pooled table.")
        if not mappings and table.column_map:
            _unsupported("Use column_map only when pooling releases.")
        inputs = selected | {c.column for c in table.filters} | extra[table.names[0]]
        if ({"SEQN", "CYCLE"} & inputs or any(not re.fullmatch(r"[A-Z][A-Z0-9_]{0,39}", c)
                                                        for c in [*table.names, *inputs])):
            _unsupported("Use uppercase CDC identifiers. Omit SEQN and CYCLE.")
        if table.column_map.keys() - inputs or any(len(v) != len(cycles) for v in table.column_map.values()):
            _unsupported("Map each renamed input to one physical column per cycle in order.")
        if table.group_by or table.aggregate or table.any_match or table.first_by:
            group = table.group_by or ["SEQN"]
            if group != ["SEQN"] or table.first_by or bool(table.aggregate) == bool(table.any_match):
                _unsupported("Choose aggregate or any_match grouped by SEQN for a repeated NHANES table.")
            reductions.append(_reduction(table, source, name, group, sql=False))
        for j, mapping in enumerate(mappings):
            columns = {"SEQN": "SEQN", **{c: table.column_map[c][j] if c in table.column_map else c for c in sorted(inputs)}}
            mapping["tables"][name] = dict(table=table.names[j], columns=columns, compatibility=table.compatibility)
    return _assemble(plan, source, names, required, operations, filters, reductions, mappings,
                     plan.row_definition or "One row per participant per release")
