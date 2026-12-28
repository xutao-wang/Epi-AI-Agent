"""Review labels and explanations derived from the approved provider's CDC codebooks."""
from epi_agent.protocol import require_context_study


LINKAGE_LABEL = "CDC codebook participant key"


def review_context(plan, context, source):
    from . import cycles

    warnings = cycles.pooling_warnings(plan) if plan.cycle_mappings else []
    releases = [mapping.cycle for mapping in plan.cycle_mappings] or [source.cycle]
    if not plan.source_codebooks:
        return {}, releases, "", warnings
    _, resolved = cycles.bind(plan, context, source)
    descriptions = _field_descriptions(source.source_id, resolved)
    details = review_details(plan, context, source=source, books=resolved[0][3])
    return descriptions, releases, details, warnings


def _field_descriptions(source_id, resolved):
    by_field = {}
    for cycle, _, _, books in resolved:
        for table, book in books.items():
            for column, entry in book["fields"].items():
                label = (entry.get("label") or "").strip()
                question = (entry.get("question") or "").strip()
                description = label or (question if len(question) <= 180 else "")
                by_field.setdefault((source_id, table, column), []).append((cycle, description))

    descriptions = {}
    for field, entries in by_field.items():
        label = entries[0][1]
        if len(entries) == len(resolved) and all(text == label for _, text in entries):
            descriptions[field] = label
        else:
            descriptions[field] = " · ".join(f"{cycle}: {text}" for cycle, text in entries if text)
    return descriptions


def review_details(plan, context, *, source=None, books=None):
    if not plan.source_codebooks:
        return ""
    from epi_agent.nhanes_mcp.transform import filters_sql

    if books is None:
        from epi_agent.nhanes_mcp.workflow import bind_codebooks, require_source

        source = require_source(require_context_study(context, plan.study_id))
        _, books = bind_codebooks(plan, context, source)
    lines = [f"CDC NHANES {source.cycle} via Black Swan MCP. One row per participant."]
    if plan.cycle_mappings:
        from epi_agent.nhanes_mcp.cycles import pooling_warnings
        lines = ["Stack the following releases after preparing each independently. Output grain is CYCLE and the selected participant ID."]
        for mapping in plan.cycle_mappings:
            for logical, physical in mapping.tables.items():
                names = ", ".join(f"{name} = {field}" for name, field in physical.columns.items())
                lines.append(f"{mapping.cycle} {logical} uses {physical.table} ({names}). {physical.compatibility}")
        for d in plan.pool_derivations:
            if d.kind == "scaled_weight":
                lines.append(f"Retain {d.input_column} and calculate {d.output_column} using release multipliers {d.factors}.")
            else:
                lines.append(f"Retain {d.input_column} and form {d.output_column} from CYCLE and the original stratum.")
        lines.extend(pooling_warnings(plan))
    for op in plan.operations:
        if op.name.lower() == "join":
            if op.join_type == "left":
                lines.append(f"Keep all rows from {op.left_table} when linking {op.right_table} by SEQN.")
            else:
                lines.append(f"Require matching SEQN in {op.left_table} and {op.right_table}.")
    for reduction in plan.reductions:
        if reduction.strategy == "any_match":
            condition, _ = filters_sql(reduction.filters, source.source_id, books)
            lines.append(f"{reduction.table}: mark 1 when any record matches {condition}; mark 0 when records exist but none match. A missing comparison that does not evaluate true adds no match. A participant kept by a left join with no source record has a missing indicator.")
        else:
            for agg in reduction.aggregates:
                lines.append(f"Use the per-participant {agg.function} of {agg.field.table}.{agg.field.column}.")
    if plan.filters:
        condition, _ = filters_sql(plan.filters, source.source_id, books)
        lines.append(f"Include participants meeting {condition}.")
    return "\n" + " ".join(lines)
