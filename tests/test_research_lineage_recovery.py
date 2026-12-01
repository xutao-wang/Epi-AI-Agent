"""Regress the SQL shapes that blocked Yaoan's medication extraction."""
from types import SimpleNamespace

import duckdb
import pytest
import sqlglot

from db_rag.catalog import SchemaCatalog
from db_rag.service.output_validation import approved_output_issues
from epi_agent.db_rag.persistence import persist_sql_subset_artifact
from graph.state import MetaKeys
from utils.dataset_artifacts import load_dataset_artifact
from epi_agent.db_rag.persistence import _reconcile_output_columns
import pandas as pd


SOURCE = "nhanes-2017-2018"
FIELDS = [
    {"source": SOURCE, "table": table, "column": column, "output_column": alias}
    for table, column, alias in (
        ("DEMO_J", "SEQN", "participant_id"),
        ("TCHOL_J", "LBXTC", "total_cholesterol_mg_dl"),
        ("RXQ_RX_J", "RXDDRUG", "generic_drug_name"),
        ("DEMO_J", "RIDAGEYR", "age_years"),
        ("DEMO_J", "RIAGENDR", "sex"),
    )
]
OUTER = """
SELECT d.SEQN AS participant_id, t.LBXTC AS total_cholesterol_mg_dl,
       {drug} AS generic_drug_name, d.RIDAGEYR AS age_years, d.RIAGENDR AS sex
FROM DEMO_J d JOIN TCHOL_J t ON d.SEQN=t.SEQN
LEFT JOIN {medications} ON d.SEQN=m.SEQN
WHERE d.RIDAGEYR >= 20
"""
HISTORICAL_SQL = [
    """WITH medication_summary AS (
      SELECT SEQN, MAX(CASE WHEN lower(trim(RXDDRUG))='atorvastatin'
                           THEN 1 ELSE 0 END) AS any_atorvastatin
      FROM RXQ_RX_J GROUP BY SEQN
    )""" + OUTER.format(
        drug="CASE WHEN COALESCE(m.any_atorvastatin,0)=1 THEN 'atorvastatin' ELSE NULL END",
        medications="medication_summary m",
    ),
    """WITH medication_summary AS (
      SELECT SEQN, MAX(CASE WHEN lower(trim(RXDDRUG))='atorvastatin'
                           THEN RXDDRUG ELSE NULL END) AS RXDDRUG
      FROM RXQ_RX_J GROUP BY SEQN
    )""" + OUTER.format(drug="m.RXDDRUG", medications="medication_summary m"),
    OUTER.format(
        drug="MAX(CASE WHEN lower(trim(m.RXDDRUG))='atorvastatin' THEN m.RXDDRUG ELSE NULL END)",
        medications="RXQ_RX_J m",
    ) + " GROUP BY d.SEQN,t.LBXTC,d.RIDAGEYR,d.RIAGENDR",
    """WITH atorvastatin_records AS (
      SELECT SEQN,RXDDRUG,ROW_NUMBER() OVER (
        PARTITION BY SEQN ORDER BY RXDDRUG NULLS LAST
      ) AS record_rank FROM RXQ_RX_J
      WHERE lower(trim(RXDDRUG))='atorvastatin'
    )""" + OUTER.format(
        drug="m.RXDDRUG", medications="atorvastatin_records m",
    ).replace("WHERE d.RIDAGEYR", "AND m.record_rank=1 WHERE d.RIDAGEYR"),
]


@pytest.mark.parametrize("sql", HISTORICAL_SQL, ids=["derived-cte", "renamed-cte", "repeated-case-source", "windowed-cte"])
def test_approved_medication_output_persists_with_one_exact_source(tmp_path, sql):
    with duckdb.connect() as db:
        db.execute("CREATE TABLE DEMO_J(SEQN INT,RIDAGEYR INT,RIAGENDR INT)")
        db.execute("INSERT INTO DEMO_J VALUES (1,45,1),(2,60,2),(3,70,1)")
        db.execute("CREATE TABLE TCHOL_J(SEQN INT,LBXTC INT)")
        db.execute("INSERT INTO TCHOL_J VALUES (1,170),(2,190),(3,200)")
        db.execute("CREATE TABLE RXQ_RX_J(SEQN INT,RXDDRUG VARCHAR)")
        db.execute("INSERT INTO RXQ_RX_J VALUES (1,'ATORVASTATIN'),(1,'OTHER'),(2,'OTHER')")
        dataframe = db.execute(sql).fetchdf()
    reference_columns = [*FIELDS, *[
        {"source": SOURCE, "table": table, "column": "SEQN"}
        for table in ("TCHOL_J", "RXQ_RX_J")
    ]]
    assert approved_output_issues(
        sqlglot.parse_one(sql, dialect="duckdb"),
        reference_columns=reference_columns, output_columns=FIELDS,
    ) == []
    catalog = SchemaCatalog(
        {"columns": [{**field, "description": field["column"]} for field in reference_columns]},
        default_source_id=SOURCE,
    )
    candidate = SimpleNamespace(sql=sql, tables=["DEMO_J", "TCHOL_J", "RXQ_RX_J"], columns=FIELDS,
                                source_question="Compare recorded atorvastatin use", goal_text="Compare cholesterol")
    execution = SimpleNamespace(dataframe=dataframe, sql=sql, source_tables=candidate.tables)
    _, artifact, _ = persist_sql_subset_artifact(
        {"artifacts": {}, "meta": {MetaKeys.THREAD_ID: "recovery-test"}}, candidate,
        {"tables": candidate.tables, "columns": FIELDS}, execution,
        schema_catalog=catalog, study_id=SOURCE, selection_artifact_id="plan-1",
        sql_candidate_artifact_id="sql-1", dataset_id="recovered", dataset_name="Medication cohort", runtime_root=tmp_path,
    )
    persisted, schema = load_dataset_artifact(artifact, runtime_root=tmp_path)
    assert len(persisted) == persisted.participant_id.nunique() == 3
    assert schema["generic_drug_name"]["description"]
    assert artifact["provenance"]["output_column_sources"]["generic_drug_name"]["source_fields"] == [
        {"source": SOURCE, "table": "RXQ_RX_J", "column": "RXDDRUG"}
    ]


def test_unqualified_unique_join_column_uses_complete_catalog_schema():
    fields = [
        {"source": "source", "table": "participants", "column": name}
        for name in ("id", "age")
    ]
    references = [*fields, {"source": "source", "table": "demographics", "column": "id"}]
    sql = "SELECT p.id,age FROM participants p JOIN demographics d ON p.id=d.id"
    assert approved_output_issues(sqlglot.parse_one(sql), reference_columns=references, output_columns=fields) == []
    catalog = SchemaCatalog({"columns": [{**field, "description": field["column"]} for field in references]}, default_source_id="source")
    result = _reconcile_output_columns(pd.DataFrame({"id": [1], "age": [45]}), fields, schema_catalog=catalog, sql=sql)
    assert result["output_column_sources"]["age"]["source_fields"] == [fields[1]]
