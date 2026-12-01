"""Validate output permissions separately from SQL support references."""
from __future__ import annotations

from typing import Any

from db_rag.service.output_lineage import resolve_output_lineage


def approved_output_issues(
    expression: Any,
    *,
    reference_columns: list[dict[str, Any]],
    output_columns: list[dict[str, Any]],
) -> list[dict[str, str]]:
    from sqlglot import exp

    issues: list[dict[str, str]] = []

    def add(code: str, message: str) -> None:
        issues.append({'stage': 'approved_output', 'code': code, 'message': message})

    # BY NAME can add outputs that are absent from the left-hand SELECT,
    # whereas sqlglot's positional output lineage exposes only that SELECT.
    if any(node.args.get('by_name') for node in expression.find_all(exp.SetOperation)):
        add('SQL_OUTPUT_BY_NAME_UNSUPPORTED', 'Use positional set operations with the same explicit approved outputs in every branch; BY NAME may add unchecked outputs.')
        return issues

    approved = {(str(field['table']).casefold(), str(field['column']).casefold()) for field in output_columns}
    names = [projection.alias_or_name for projection in expression.selects]
    if len(names) != len({name.casefold() for name in names}):
        add('SQL_OUTPUT_ALIAS_AMBIGUOUS', 'Give every approved output a unique SQL alias.')
        return issues
    observed: set[tuple[str, str]] = set()
    for output in resolve_output_lineage(expression, reference_columns=reference_columns):
        name, fields = output.alias, output.fields
        if output.error:
            add('SQL_OUTPUT_LINEAGE_UNRESOLVED', f'Output {name!r} cannot be matched to the approved fields: {output.error}')
            continue
        if len(fields) != 1:
            add('SQL_OUTPUT_SOURCE_MISMATCH', f'Output {name!r} must represent the same single approved source field in every output branch.')
        if fields & observed:
            add('SQL_DUPLICATE_OUTPUT', f'Output {name!r} repeats a source field already projected. Include each approved field once.')
        observed.update(fields)
        for table, column in sorted(fields - approved):
            add('SQL_UNAPPROVED_OUTPUT', f'Output {name!r} includes {table}.{column}, which is not an approved output. Support fields may be used for joins or filters but must not be projected.')
    for table, column in sorted(approved - observed):
        add('SQL_APPROVED_OUTPUT_MISSING', f'Approved output {table}.{column} is missing from the SQL result.')
    return issues
