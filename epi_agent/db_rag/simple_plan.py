"""Expand table-oriented requests into the existing reviewed DatasetPlan format."""
from collections import Counter
from dataclasses import replace
import json
import re
from typing import Literal, NoReturn

import duckdb
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from epi_agent.artifacts import PoolDerivation
from epi_agent.optional_provider import source_for
from epi_agent.protocol import ToolExecutionError, require_context_study


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Condition(_Input):
    column: str
    operator: str
    value: str | int | float | bool | list[str | int | float | bool] | None = None
    description: str = ""

    def bind(self, source, table, *, sql):
        op = self.operator.strip().upper()
        multi = op in {"IN", "NOT IN"}
        null = op in {"IS NULL", "IS NOT NULL"}
        if (not op or null != (self.value is None) or multi != isinstance(self.value, list)
                or (multi and not self.value)):
            _unsupported("Use a nonempty array for IN/NOT IN, omit value for NULL tests, otherwise use a scalar.")
        item = dict(source=source, table=table, column=self.column, operator=op)
        if null and sql:
            # The SQL fact validator represents a null comparison with a literal None.
            item.update(operator="!=" if op == "IS NOT NULL" else "=", value=None)
        elif not null:
            item["values" if multi else "value"] = self.value
        text = f"{self.column} {op}" + ("" if null else f" {self.value}")
        return dict(description=self.description or text, value_constraints=[item])


class Predicate(_Input):
    description: str
    predicate: str
    references: dict[str, list[str]] = Field(description="First physical table name to exact input columns.")


class SimpleTable(_Input):
    names: list[str] = Field(min_length=1, description="One exact table name or one per release in order.")
    columns: list[str] = Field(description="Selected fields. Use [] for linkage or filter only.")
    join: Literal["anchor", "left", "inner"]
    compatibility: str = Field(default="", max_length=1200, description="Explain pooled definitions, units and codes.")
    column_map: dict[str, list[str]] = Field(default_factory=dict, description="Pooled field to physical names in cycle order.")
    aliases: dict[str, str] = Field(default_factory=dict, description="Column to unique output name.")
    join_from: str = Field(default="", description="Earlier table's first name. Defaults to anchor.")
    keys: dict[str, str] = Field(default_factory=dict, description="SQL left to right keys verified against catalog.")
    filters: list[Condition] = Field(default_factory=list)
    group_by: list[str] = Field(default_factory=list)
    aggregate: dict[str, Literal["avg", "min", "max", "sum", "count"]] = Field(default_factory=dict)
    any_match: list[Condition] = Field(default_factory=list, description="Indicator conditions on one field.")
    first_by: list[str] = Field(default_factory=list, description="SQL first record by ordering column then tie breakers.")
    identifiers: list[str] = Field(default_factory=list, description="Required SQL identifiers among columns.")
    labels: dict[str, str] = Field(default_factory=dict, description="Column to scientific concept label.")


class SimplePlan(_Input):
    study_id: str
    goal: str
    cycles: list[str] = Field(default_factory=list, description="For release-based providers only. Ordered YYYY-YYYY releases.")
    tables: list[SimpleTable] = Field(min_length=1)
    source: str = Field(default="", description="SQL source if ambiguous.")
    row_definition: str = Field(default="", description="What one output row represents, including any retained repeated records.")
    predicates: list[Predicate] = Field(default_factory=list, description="Complex cohort conditions with exact references.")
    pool_derivations: list[PoolDerivation] = Field(default_factory=list)


class SimpleSaveArguments(_Input):
    plan: SimplePlan
    prior_id: str | None = None
    prior_version: int | None = Field(default=None, ge=1)


class SqlSaveArguments(SimpleSaveArguments):
    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema, handler):
        schema = handler(core_schema)
        fields = handler.resolve_ref_schema(schema["properties"]["plan"])["properties"]
        fields.pop("cycles")
        fields.pop("predicates")
        fields.pop("pool_derivations")
        table = handler.resolve_ref_schema(fields["tables"]["items"])["properties"]
        table.pop("compatibility")
        table.pop("column_map")
        table["names"]["description"] = "One exact SQL table name."
        table["columns"]["description"] = (
            "Exact physical column names. Put renames in aliases. Use [] for linkage or filter only."
        )
        table["aggregate"]["description"] = (
            'Map each selected measurement to its function, e.g. {"measurement": "avg"}. '
            'For an indicator of any qualifying record use any_match on the selected field instead.'
        )
        return schema


class ScopedSqlSaveArguments(SqlSaveArguments):
    """Enforce the same restricted shape for model calls as for their repairs."""

    @model_validator(mode="after")
    def sql_only(self):
        if (self.plan.model_fields_set & {"cycles", "predicates", "pool_derivations"}
                or any(t.model_fields_set & {"compatibility", "column_map"} for t in self.plan.tables)):
            raise ValueError("Only the advertised SQL fields are supported.")
        return self


def _unsupported(reason: str) -> NoReturn:
    raise ToolExecutionError("SIMPLE_PLAN_UNSUPPORTED", f"{reason} Correct dbrag-save_dataset_plan.",
                             recoverable=True)


def _sql_pairs(inventory, left, right, keys):
    from .tools import _bounded_model_dump, _profile_key_pairs

    try:
        if keys:
            edge = _bounded_model_dump(inventory.profile_relationship(left, right, list(keys.items())))
        else:
            paths = inventory.find_join_paths(left, right, max_hops=1, max_paths=2)
            profiles = _bounded_model_dump(paths[0]).get("profiles", []) if len(paths) == 1 else []
            if len(profiles) != 1:
                _unsupported("No unique direct relationship. Provide verified keys or include a bridge table.")
            edge = _bounded_model_dump(profiles[0])
    except (KeyError, ValueError, duckdb.Error):
        _unsupported("Cannot verify these tables and keys against the catalog.")
    pairs = _profile_key_pairs(edge)
    if ((edge.get("left_table"), edge.get("right_table")) != (left, right)
            or not pairs or len(pairs) != len(edge["key_pairs"])
            or keys and pairs != list(keys.items()) or edge.get("matched_keys", 0) <= 0):
        _unsupported("A catalog-authorized join with observed key overlap is required.")
    return pairs, edge


def _verified_anchor_id(inventory, table):
    """A declared, complete, unique ID establishes the unit independently of a shared lookup key."""
    if len(table.identifiers) != 1 or table.group_by or not hasattr(inventory, "require_table"):
        return False
    profile = inventory.require_table(table.names[0])
    identifier = profile.identifiers.get(table.identifiers[0])
    return (identifier is not None and identifier.null_count == 0
            and identifier.distinct_count == profile.row_count)


def _sql_links(study, source, tables, row_definition):
    """Resolve each edge before inferring any grouping, including bridge tables."""
    from .tools import _relationship_inventory_for_study

    required, operations, edges = [], [], []
    if len(tables) == 1:
        return required, operations
    inventory = _relationship_inventory_for_study(study, source)
    anchor = tables[0]
    seen = {anchor.names[0]: anchor}
    added = set()
    candidates = {}
    for i, table in enumerate(tables[1:], 1):
        left, right = table.join_from or anchor.names[0], table.names[0]
        pairs, edge = _sql_pairs(inventory, left, right, table.keys)
        for side, endpoint, cols in zip(("left", "right"), (seen[left], table), zip(*pairs)):
            name = endpoint.names[0]
            candidates.setdefault(name, set()).add(cols)
            edges.append((side, endpoint, cols, table, edge))
            for j, col in enumerate(cols, 1):
                key = name, col
                if col not in endpoint.columns and key not in added:
                    added.add(key)
                    alias = f"link_{side}_{j}" + (f"_{i}" if i > 1 else "")
                    required.append(dict(source=source, table=name, column=col,
                                         roles=["linkage"], output_column=alias))
        operations.append(dict(name="join", source=source, left_table=left, right_table=right,
                               join_type=table.join, key_pairs=[dict(left_column=l, right_column=r) for l, r in pairs]))
        seen[right] = table

    # Only infer a grouping after the model explicitly chose a summary operation.
    for table in tables:
        if not table.group_by and (table.aggregate or table.any_match or table.first_by):
            choices = candidates[table.names[0]]
            # A lookup key on the anchor does not specify the intended unit of analysis.
            if (table is anchor or len(choices) != 1
                    or not set(table.identifiers).issubset(next(iter(choices)))):
                _unsupported(f"Specify group_by for {table.names[0]} to identify the intended unit.")
            table.group_by = list(next(iter(choices)))
    for side, endpoint, cols, child, edge in edges:
        name = endpoint.names[0]
        # first_by retains the whole selected row, including keys used by later lookups.
        if (endpoint.aggregate or endpoint.any_match) and not set(cols).issubset(endpoint.group_by):
            _unsupported(f"Include every join key for {name} in group_by before reducing records.")
        if edge.get(side + "_cardinality") == "one" or set(endpoint.group_by) == set(cols):
            continue
        # A many-to-one lookup cannot multiply the rows of its left input.
        lookup = side == "left" and edge.get("right_cardinality") == "one"
        if row_definition.strip() and (child.keys or lookup):
            continue
        if lookup and endpoint is anchor and _verified_anchor_id(inventory, anchor):
            continue
        _unsupported(
            f"Repeated rows in {name} on {list(cols)}. To retain repeats specify the join's keys "
            "and plan.row_definition. To summarize choose aggregate, any_match or first_by "
            "on that table. Do not group without a summary rule."
        )
    return required, operations


def _name_sql_outputs(draft, tables):
    """Keep user aliases and all physical columns. Qualify only colliding automatic names."""
    from .tools import _plan_output_fields

    fields = _plan_output_fields(draft)
    order = {t.names[0]: i for i, t in enumerate(tables, 1)}
    explicit = {(t.names[0], c) for t in tables for c in t.aliases}
    counts = Counter((f.output_column or f.column).casefold() for f in fields)
    used = set(counts)
    for field in fields:
        if counts[(field.output_column or field.column).casefold()] == 1:
            continue
        if (field.table, field.column) in explicit:
            continue
        suffix = re.sub(r"[^a-zA-Z0-9_]+", "_", field.column).strip("_")[:60] or "column"
        prefix = f"t{order[field.table]}_{suffix}"
        candidate = prefix
        n = 1
        while candidate.casefold() in used:
            n += 1
            candidate = f"{prefix}_{n}"
        field.output_column = candidate
        used.add(candidate.casefold())


def _reduction(table, source, name, group, *, sql):
    def ref(col):
        return dict(source=source, table=name, column=col)

    modes = sum(bool(v) for v in (table.aggregate, table.any_match, table.first_by))
    if modes != 1 or not group:
        _unsupported("Choose one of aggregate, any_match or first_by and supply group_by if the key is ambiguous.")
    item = dict(source=source, table=name, group_by=[ref(col) for col in group])
    outputs = set(table.columns) - set(group)
    if table.aggregate:
        if set(table.aggregate) != outputs:
            _unsupported("Aggregate each selected non-grouping field exactly once.")
        item.update(strategy="aggregate", aggregates=[dict(field=ref(c), function=fn) for c, fn in table.aggregate.items()])
    elif table.any_match:
        if len(outputs) != 1 or {v.column for v in table.any_match} != outputs:
            _unsupported("Select the single indicator field used by any_match.")
        item.update(strategy="any_match", filters=[v.bind(source, name, sql=sql) for v in table.any_match])
    else:
        item.update(strategy="first", order_by=ref(table.first_by[0]), tie_breakers=[ref(c) for c in table.first_by[1:]])
    return item


def _assemble(plan, source, names, required, operations, filters, reductions, mappings, row_definition, *, sql_study=None):
    from .tools import SaveDatasetPlanArguments, _alias_sql_join_keys, _plan_output_fields

    concepts = []
    for table in plan.tables:
        name = names[table.names[0]]
        for col in table.columns:
            field = dict(source=source, table=name, column=col)
            if col in table.aliases:
                if not table.aliases[col].strip():
                    _unsupported("Supply nonempty aliases.")
                field["output_column"] = table.aliases[col]
            if col in table.identifiers:
                required.append(field)
            else:
                concepts.append(dict(concept_id=f"field_{len(concepts)+1}", label=table.labels.get(col, col),
                                     fields=[field]))
        filters.extend(v.bind(source, name, sql=not plan.cycles) for v in table.filters)
    full = SaveDatasetPlanArguments.model_validate({"plan": dict(
        study_id=plan.study_id, goal=plan.goal, concepts=concepts, required_fields=required,
        operations=operations, cycle_mappings=mappings, filters=filters, reductions=reductions,
        pool_derivations=plan.pool_derivations, row_definition=row_definition,
    )})
    if sql_study is not None:
        _alias_sql_join_keys(full.plan, sql_study)
        _name_sql_outputs(full.plan, plan.tables)
    outputs = [(f.output_column or f.column).casefold() for f in _plan_output_fields(full.plan)]
    if len(outputs) != len(set(outputs)):
        _unsupported("Explicit aliases must be unique across selected fields.")
    return full


def expand(plan, study):
    if plan.study_id != study.study_id or not plan.goal.strip():
        _unsupported("Supply the selected study and a research goal.")
    seen = set()
    for table in plan.tables:
        if len(table.names) != (len(plan.cycles) or 1):
            _unsupported("Supply one name per release." if plan.cycles else "Use one physical name per SQL table.")
        selected = set(table.columns)
        if len(selected) != len(table.columns) or not (table.aliases.keys() | table.labels.keys() | set(table.identifiers)) <= selected:
            _unsupported("List selected columns once and reference only those in aliases, labels and identifiers.")
        if not seen:
            if table.join != "anchor" or table.join_from or table.keys:
                _unsupported("Start with one anchor without join_from or keys.")
        elif table.join == "anchor" or (table.join_from and table.join_from not in seen):
            _unsupported("Use left or inner with an earlier table as join_from.")
        seen.add(table.names[0])
    if any(len(set(release)) != len(plan.tables) for release in zip(*(t.names for t in plan.tables))):
        _unsupported("Use each physical table only once per source or release." if plan.cycles else
                     "Use each physical table only once in a SQL plan.")
    provider = source_for(study)
    if plan.cycles:
        if provider is None:
            _unsupported("This study has no release-based provider. Select a supported source.")
        return provider.expand_plan(plan)

    sources = set(study.data_sources) - ({provider.source_id} if provider else set())
    source = plan.source or (next(iter(sources)) if len(sources) == 1 else "")
    if study.catalog is None or source not in sources:
        _unsupported("Supply the release list for this provider." if not sources and provider else
                     "Select an unambiguous SQL source for the study.")
    if plan.predicates:
        _unsupported("Use structured table filters for SQL study plans.")
    if plan.pool_derivations or any(t.column_map for t in plan.tables):
        _unsupported("Column mapping and pooled derivations require multiple releases.")
    tables = [t.model_copy(deep=True) for t in plan.tables]
    required, operations = _sql_links(study, source, tables, plan.row_definition)
    reductions = [_reduction(t, source, t.names[0], t.group_by, sql=True) for t in tables
                  if t.group_by or t.aggregate or t.any_match or t.first_by]
    names = {t.names[0]: t.names[0] for t in tables}
    return _assemble(plan, source, names, required, operations, [], reductions, [], plan.row_definition, sql_study=study)


def save_simple(arguments, context):
    from .tools import _save_dataset_plan

    if "tables" not in arguments["plan"]:
        return _save_dataset_plan(arguments, context)
    request = SimpleSaveArguments.model_validate(arguments)
    study = require_context_study(context, request.plan.study_id)
    try:
        full = expand(request.plan, study)
    except ValidationError as error:
        _unsupported(f"Invalid plan at {error.errors()[0]['loc']}.")
    full.prior_id, full.prior_version = request.prior_id, request.prior_version
    result = _save_dataset_plan(full.model_dump(), context, reject_unchanged_draft=True)
    if request.plan.cycles:
        return result
    from .tools import _plan_output_fields
    outputs = [[f.table, f.column, f.output_column] for f in _plan_output_fields(full.plan) if f.output_column]
    if not outputs:
        return result
    # Make exact generated aliases available for SQL without exposing participant data.
    note = json.dumps(outputs, ensure_ascii=False)
    if len(note) > 4000:
        note = "Use the full frozen output fields returned at plan approval for the exact names."
    return replace(result, message=f"{result.message} SQL outputs [table, column, alias] {note}")
