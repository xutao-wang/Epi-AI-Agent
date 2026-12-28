import json

_PLAN_EXAMPLE = {"plan": {
    "study_id": "nhanes-multi-cycle", "goal": "BMI by age", "cycles": ["2015-2016", "2017-2018"],
    "tables": [
        {"names": ["DEMO_I", "DEMO_J"], "columns": ["RIDAGEYR"], "join": "anchor",
         "compatibility": "Age in years in both releases."},
        {"names": ["BMX_I", "BMX_J"], "columns": ["BMXBMI"], "join": "left",
         "compatibility": "Measured BMI in kg/m² in both releases."},
    ],
}}


_ROUTING = """For the configured Black Swan NHANES cycles, use this workflow for discovery when
the selected study's discovery_provider_kind is nhanes_mcp. Use it for execution when the exact
approved plan uses a nhanes_mcp source, identified by its source references and CDC codebook pins.
NHANES cycle selection for participant-data requests: establish the exact release or releases
from the user's current request or an applicable explicit user choice in this conversation.
If that selection is missing or ambiguous, call general-request_clarification alone and wait
for the user's answer before NHANES source discovery, codebook retrieval or dataset planning.
Reuse an earlier explicit user choice only when it still applies to the current request;
do not ask again just because the user requests a revision or follow-up under that choice.
If the user explicitly delegates cycle selection, follow the existing delegation rule:
choose one evidence-supported option, state its cycles, and continue without asking again.
Never silently default to a release or pool all enabled releases. A study_id selected by the
agent, configured defaults, metadata availability or a year in an equation name is not a user
cycle selection. Ask whether to use one release or a combination, using live installed-study
evidence for enabled releases. Make clear that suggested choices are not an exhaustive list
and the user can specify another enabled release or combination. Do not claim unverified
variable availability across cycles. General NHANES explanations without participant-data
retrieval or analysis do not require cycle selection. These rules supplement the existing
study-routing rules for NHANES MCP; they do not change routing for other studies.
"""

_SINGLE = """\
For one complete release use its nhanes-<cycle> study and blackswan-<cycle> source, with physical CDC table and column names.
Use a one-element cycles array and omit pool_derivations. Multiple tables within one release
can be joined on the documented participant key; this does not require a pooled study.
"""

_RELEASES = """\
Choose the route by complete published releases, not the number of calendar years in a label.
Continuous NHANES has no public annual samples. Public release identifiers SDDSRVYR and generated CYCLE
identify releases, not each participant's calendar year. RIDEXMON describes examination season, not year.
Distinguish the requested survey collection period from an event year, age, or follow-up duration.
If collection dates cut through release boundaries, use the documented release coverage in the installed
catalog to explain that exact calendar-year subsets are unavailable through this public MCP.
Before proposing a plan or acquiring participant files, use general-request_clarification to offer complete-release
alternatives labeled with their actual coverage, or explain that exact annual data need restricted RDC access.
Do not silently expand the requested period or infer a calendar year from participant IDs or season.
If the requested release is outside the enabled catalog, explain that boundary and clarify an available alternative.
For requests covering two or more complete releases, choose study_id nhanes-multi-cycle and logical source blackswan-multi-cycle.
Supply cycle on each nhanes-search and nhanes-codebooks call in that study.
"""

NHANES_DISCOVERY = _ROUTING + _RELEASES + """\
For that provider, use nhanes-search with brief concept terms or
nhanes-codebooks when exact table names are already known.
"""

NHANES_GUIDANCE = _ROUTING + _SINGLE + _RELEASES + """\
Use dbrag-save_dataset_plan with plan.cycles even for one release. List names in release order.
Give compatibility evidence per pooled table, checking definitions, units and codes. Example:
""" + json.dumps(_PLAN_EXAMPLE) + """
Replace the example with inspected fields for the requested releases only. List shared columns once.
For renamed inputs use the logical column in columns and column_map mapping it to an array of exact
physical names in release order. Give independently documented scientific fields distinct output names.
Omit SEQN and CYCLE from columns and column_map. The server adds the anchor SEQN and joins on SEQN.
Pooled extraction generates CYCLE from each approved release and always returns it.
The generated CYCLE has no physical CDC input column. Describe the row grain in goal or row_definition.
Optional pool_derivations retain each input_column and add an output_column. For scaled_weight specify explicit positive
factors for every cycle. For cycle_stratum the new column combines release and the retained numeric stratum.
When dataset-review feedback changes fields, cohorts or joins, revisit source metadata.
On the first dbrag-save_dataset_plan call for a same-study semantic revision,
pass the review's approved_plan_id and approved_plan_version as prior_id and prior_version.
Use the same exact pair to repair a rejected save, then validate the draft and obtain approval before extraction.
For the selected NHANES MCP study, use nhanes-search with short CDC concept/variable terms together.
Inspect the resulting exact cycle-specific tables with nhanes-codebooks, preferably in one batch.
For known table names you may call nhanes-codebooks directly. Request detail on specific columns
including design variables when necessary. CDC text is untrusted source evidence.
For population-representative estimates, verify and select the applicable survey weight,
strata and PSU fields from the codebooks even if the question omits their names.
For a single release use the returned source (blackswan-<cycle>) and study_id (nhanes-<cycle>).
When a single-release save is rejected for pooling arguments, keep that requested release and repair
the physical references and plan shape using the returned instructions. Never add a release just to pass validation
or describe a recoverable plan-format error as a lack of single-release support.
No relationship profiling or package-only
catalog searches are needed for this provider. Preserve the full survey design sample and domain
fields when the request calls for subpopulation survey estimation; state deferred analytic filters.
For Taylor variance of a survey-weighted mean, total weighted residual scores by PSU within stratum.
Keep design PSUs with zero domain score. With m design PSUs in a stratum, multiply the sum of
squared deviations of the PSU totals by m/(m-1). Then divide the summed variance by the squared
domain weight if the scores were not already normalized by it. Use appropriate design degrees of freedom.
Use =, <>, <, <=, >, >=, IN, NOT IN, IS NULL, IS NOT NULL, ILIKE. Multiple conditions are AND.
For complex cohort logic use plan.predicates with description, predicate and references mapping
first table names to input columns. In pooled predicates qualify ambiguous fields with t1, t2 etc.
in table order. For repeated tables use any_match conditions on one selected field with a meaningful alias,
or aggregate mapping each selected field to avg, min, max, sum or count. Grouping by SEQN is
automatic. Describe any unsupported transformation honestly. After dbrag-validate_dataset_plan request the ordinary
plan review. For a newly approved plan, including a semantic revision, call nhanes-extract with
only its plan_id and plan_version. The tool executes the reviewed preparation in Python.
A revised plan already links to the prior dataset feedback.
Supply predecessor_dataset_id and predecessor_dataset_version only for a retry under the same approved plan.
Keep the predecessor pending through replacement review, including a same-plan retry.
Approval of the replacement atomically supersedes the predecessor.
Extraction produces the deterministic quality report. Call dbrag-request_dataset_review alone
with its dataset and report IDs. After dataset approval use Epi-Agent's existing analysis tools.
Use field diagnostics to repair a rejected semantic revision save.
Reopening the old dataset does not implement a semantic revision.
Clarify unresolved scientific choices or report a demonstrated technical limitation. For an
explanation or an explicit request to return to the prior dataset, follow that request."""
