"""Physical value lineage shared by output validation and dataset metadata."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class OutputLineage:
    alias: str
    fields: frozenset[tuple[str, str]]
    expression_sql: str
    error: str | None = None


def resolve_output_lineage(
    expression: Any, *, reference_columns: list[dict[str, Any]] | None = None,
) -> list[OutputLineage]:
    from sqlglot import exp
    from sqlglot.lineage import lineage

    def value_expression(node: Any) -> Any:
        # These clauses use support fields without projecting their values.
        if isinstance(node, (exp.Window, exp.Filter, exp.Order, exp.ArgMax, exp.ArgMin)):
            return node.this
        if isinstance(node, (exp.Except, exp.Intersect)):
            left = node.this.copy()
            if node.args.get("with_"):
                inherited = node.args["with_"].copy()
                own = left.args.get("with_")
                if own:
                    inherited.set("expressions", [*inherited.expressions, *own.expressions])
                left.set("with_", inherited)
            return left
        return node

    values = expression.copy()
    wrappers = (exp.Window, exp.Filter, exp.Order, exp.ArgMax, exp.ArgMin, exp.Except, exp.Intersect)
    while any(isinstance(node, wrappers) for node in values.walk()):
        values = values.transform(value_expression)

    def output_fields(node: Any) -> set[tuple[str, str]]:
        if node.downstream:
            downstream = node.downstream[:1] if isinstance(node.source, (exp.Except, exp.Intersect)) else node.downstream
            return set().union(*(output_fields(child) for child in downstream))
        if not isinstance(node.expression, exp.Table):
            raise ValueError("Output does not resolve to a physical field.")
        return {(node.expression.name.casefold(), exp.to_column(node.name).name.casefold())}

    schema: dict[str, dict[str, str]] = {}
    for field in reference_columns or []:
        schema.setdefault(str(field["table"]).casefold(), {})[str(field["column"]).casefold()] = "UNKNOWN"
    result: list[OutputLineage] = []
    for projection, original in zip(values.selects, expression.selects, strict=True):
        alias = projection.alias_or_name
        try:
            fields = output_fields(lineage(alias, values, schema=schema or None, dialect="duckdb"))
            if not fields:
                raise ValueError("Output does not resolve to a physical field.")
            result.append(OutputLineage(alias, frozenset(fields), original.sql(dialect="duckdb")))
        except Exception as error:
            result.append(OutputLineage(alias, frozenset(), original.sql(dialect="duckdb"), str(error)))
    return result
