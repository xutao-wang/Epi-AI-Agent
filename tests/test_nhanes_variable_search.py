import pandas as pd
import pytest



@pytest.fixture
def search(monkeypatch, tmp_path):
    monkeypatch.setenv("NHANES_MCP_CACHE", str(tmp_path))
    from epi_agent.nhanes_mcp import server

    records = [
        ("WHD010", "Weight one year ago"), ("BMXWT", "Body weight"),
        ("WTSA2YR", "Fasting subsample MEC weight"), ("WTINT2YR", "Interviewed sample persons"),
        ("WTMEC2YR", "Both interviewed and MEC examined sample persons"),
        ("SDMVSTRA", "Masked variance pseudo-stratum"), ("SDMVPSU", "Masked variance pseudo-PSU"),
        ("BMXWAIST", "Waist circumference"), ("WTMEC", "Exact only"),
    ]
    monkeypatch.setattr(server.catalog, "COMPONENTS", ["Demographics"])
    monkeypatch.setattr(server, "variable_list", lambda *a, **kw: pd.DataFrame([
        dict(file="DEMO_C", variable=c, description=d, file_description="Demographics")
        for c,d in records]))
    def run(query):
        return [hit["column"] for hit in server.search_variables("2003-2004", [query], 10)["hits"][query]]
    return run


def test_partial_ids_and_exact_priority(search):
    assert search("wtmec")[:2] == ["WTMEC", "WTMEC2YR"]
    assert search("bmxwai") == ["BMXWAIST"]
    assert not search("WT")
    assert not search("WTMECPRP")


def test_survey_synonyms_and_specificity(search):
    for q in ["MEC weight", "exam weights", "examination sample weight"]:
        assert search(q)[0] == "WTMEC2YR"
    assert search("interview weight")[0] == "WTINT2YR"
    assert set(search("survey weights")[:2]) == {"WTMEC2YR", "WTINT2YR"}
    assert search("body weight")[0] == "BMXWT"
    assert search("fasting weight")[0] == "WTSA2YR"
    assert search("strata")[0] == "SDMVSTRA"
    assert search("primary sampling unit")[0] == "SDMVPSU"
    assert search("wtSA2yr")[0] == "WTSA2YR"


def test_older_listing_distinguishes_measured_weight_and_survey_weight(search, monkeypatch):
    from epi_agent.nhanes_mcp import server
    rows = [("BMXBMI", "Body mass index"), ("BMXWT", "Weight (kg)"),
            ("WTMEC2YR", "Both interviewed and MEC examined sample persons")]
    monkeypatch.setattr(server, "variable_list", lambda *a, **kw: pd.DataFrame([
        dict(file="BMX_C", variable=c, description=d, file_description="Body Measures") for c,d in rows]))
    assert search("body weight")[0] == "BMXWT"
    assert search("survey weight")[0] == "WTMEC2YR"


def test_combined_survey_probes_keep_all_matching_design_fields(search):
    assert set(search("MEC examination weight strata PSU")[:3]) == {"WTMEC2YR", "SDMVSTRA", "SDMVPSU"}
    assert set(search("interview survey weight strata PSU")[:3]) == {"WTINT2YR", "SDMVSTRA", "SDMVPSU"}
    assert set(search("age sex survey weights strata PSU")[:4]) == {"WTMEC2YR", "WTINT2YR", "SDMVSTRA", "SDMVPSU"}


def test_search_smoke_batches_fit_the_public_tool_contract():
    from scripts.smoke_nhanes_variable_search_real import batches
    from epi_agent.nhanes_mcp.workflow import Search

    probes = [f"probe{i}" for i in range(8)]
    calls = [Search.model_validate(batch) for batch in batches("2003-2004", probes)]
    assert [q for call in calls for q in call.queries] == probes
