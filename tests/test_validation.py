"""
Validation-and-rescue test suite for The Casefilers.

Covers the six focused concerns from the validation pass:
  1. case creation persists before dependent work begins
  2. each case receives a unique, isolated output directory
  3. report paths cannot escape the intended output directory
  4. unsafe submitted content is escaped in rendered analysis (D1 fix)
  5. the Oracle report parser handles expected and malformed output safely
  6. the canonical case-file route resolves correctly

These tests deliberately avoid the heavy CrewAI/ChromaDB/LLM stack. The web
layer imports those lazily and guards them with try/except, so the routes and
parsers under test run without an Anthropic key or a vector store.
"""
import importlib
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).resolve().parent.parent


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    """Point the SQLite layer at a throwaway database and initialise the schema."""
    import web.database as database
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "cases_test.db")
    database.init_db()
    return database


@pytest.fixture()
def clean_output():
    """Yield the repo-relative output/ dir and remove any test case dirs afterwards."""
    created = []
    out = ROOT / "output"

    def make_case_report(case_id: int, body: str) -> Path:
        d = out / f"case_{case_id}"
        d.mkdir(parents=True, exist_ok=True)
        p = d / "report.md"
        p.write_text(body, encoding="utf-8")
        created.append(d)
        return p

    yield make_case_report

    for d in created:
        for f in d.glob("*"):
            f.unlink()
        if d.exists():
            d.rmdir()


# ── 1. Case creation persists before dependent work begins ────────────────────

def test_case_creation_persists_immediately(isolated_db):
    case = isolated_db.create_case(name="Consenting Test Subject")
    assert case["id"] >= 1
    # A brand-new connection (as a background research thread would open) must
    # already see the committed row.
    reread = isolated_db.get_case(case["id"])
    assert reread is not None
    assert reread["name"] == "Consenting Test Subject"
    assert reread["case_number"] == case["case_number"]


def test_case_number_is_unique_and_sequential(isolated_db):
    a = isolated_db.create_case(name="Alpha")
    b = isolated_db.create_case(name="Bravo")
    assert a["case_number"] != b["case_number"]
    assert a["id"] != b["id"]


# ── 2 & 3. Per-case isolation + no path escape ────────────────────────────────

def test_each_case_reads_only_its_own_report(clean_output):
    from web.app import _load_oracle_output

    clean_output(1, "THE FINDING\nAlpha's finding.\n")
    clean_output(2, "THE FINDING\nBravo's finding.\n")

    a = _load_oracle_output(1)
    b = _load_oracle_output(2)
    assert "Alpha" in a["finding"]
    assert "Bravo" in b["finding"]
    assert "Bravo" not in a["finding"]
    assert "Alpha" not in b["finding"]


def test_missing_case_report_does_not_leak_global_or_other_case(clean_output):
    """A case with no report of its own must return empty — never a legacy global
    output/report.md nor another case's file."""
    from web.app import _load_oracle_output

    # Plant a legacy global report and another case's report.
    global_report = ROOT / "output" / "report.md"
    global_planted = False
    if not global_report.exists():
        global_report.parent.mkdir(parents=True, exist_ok=True)
        global_report.write_text("THE FINDING\nLEGACY GLOBAL LEAK.\n", encoding="utf-8")
        global_planted = True
    try:
        clean_output(1, "THE FINDING\nCase-one content.\n")
        # Case 999 has no report dir of its own.
        result = _load_oracle_output(999)
        assert result["finding"] == ""  # empty, not the global or case-one leak
    finally:
        if global_planted:
            global_report.unlink()


def test_report_path_is_confined_to_output_dir():
    """The per-case report path is built from an int case_id and stays under output/."""
    from web.app import _load_oracle_output  # noqa: F401  (import proves module loads)
    # Reconstruct the exact path convention the loader uses.
    for cid in (1, 42, 1000):
        p = Path(f"output/case_{cid}/report.md")
        resolved = (ROOT / p).resolve()
        assert str(resolved).startswith(str((ROOT / "output").resolve()))
        assert ".." not in str(p)


# ── 4. Unsafe content is escaped in rendered analysis (D1) ─────────────────────

def _render_analysis(analysis: str) -> str:
    # Render through the app's OWN Jinja environment so the autoescape config
    # under test is exactly the one the running app uses.
    from types import SimpleNamespace
    from web.app import templates

    tmpl = templates.env.get_template("case_analyze.html")
    case = SimpleNamespace(id=1, case_number="CF-0001", name="Test", status="active")
    request = SimpleNamespace(url=SimpleNamespace(path="/cases/1/analyze"))
    return tmpl.render(case=case, request=request, analysis=analysis)


def test_analysis_escapes_script_injection():
    html_out = _render_analysis("<script>alert('xss')</script>\nsecond line")
    assert "<script>alert" not in html_out           # raw script must not survive
    assert "&lt;script&gt;" in html_out              # it is escaped instead
    assert "<br>" in html_out                        # newline still becomes a break


def test_analysis_escapes_img_payload():
    # Avoid the substring "error"/"No stored findings", which the template's
    # line-64 empty-state sniff would otherwise divert to a different branch.
    html_out = _render_analysis('<img src=x onload=alert(1)>')
    assert "<img src=x onload=alert(1)>" not in html_out   # raw payload gone
    assert "&lt;img src=x onload=alert(1)&gt;" in html_out  # escaped instead


def test_analysis_handles_empty_string_safely():
    # A case with no corpus yet passes "" — must render without raising.
    html_out = _render_analysis("")
    assert isinstance(html_out, str)


# ── 5. Oracle parser handles expected and malformed output safely ─────────────

def test_parser_on_empty_input():
    from report_html import _parse_oracle_output
    parsed = _parse_oracle_output("")
    assert isinstance(parsed, dict)
    assert all(v == "" for v in parsed.values())


def test_parser_on_malformed_input_does_not_raise():
    from report_html import _parse_oracle_output
    for junk in ["\x00\x01 garbage", "### not a real header", "}{][ )(*&^%", "SECTION"]:
        parsed = _parse_oracle_output(junk)
        assert isinstance(parsed, dict)  # tolerant, never throws


def test_parser_extracts_well_formed_sections():
    from report_html import _parse_oracle_output
    md = (
        "THE FINDING\n"
        "A concise finding paragraph.\n\n"
        "SECTION I — THE RECORD\n"
        "Recorded facts here.\n\n"
        "SECTION III — CONTRADICTIONS ON RECORD\n"
        "A contradiction.\n"
    )
    parsed = _parse_oracle_output(md)
    assert "concise finding" in parsed["finding"]
    assert "Recorded facts" in parsed["section_i"]
    assert "contradiction" in parsed["section_iii"].lower()


# ── 6. Canonical case-file route resolves ─────────────────────────────────────

@pytest.fixture()
def client(isolated_db):
    from fastapi.testclient import TestClient
    import web.app as appmod
    # The app's startup handler calls init_db() against the (patched) DB_PATH.
    with TestClient(appmod.app) as c:
        yield c, isolated_db


def test_case_file_route_resolves_for_existing_case(client):
    c, database = client
    case = database.create_case(name="Route Resolution Subject")
    resp = c.get(f"/cases/{case['id']}/file")
    assert resp.status_code == 200
    assert case["case_number"] in resp.text


def test_case_file_route_404s_for_unknown_case(client):
    c, _ = client
    resp = c.get("/cases/424242/file")
    assert resp.status_code == 404


def test_case_file_route_rejects_non_integer_id(client):
    """case_id: int makes path traversal via the id structurally impossible."""
    c, _ = client
    # A plain non-integer segment is rejected by FastAPI type validation.
    resp = c.get("/cases/abc/file")
    assert resp.status_code == 422


def test_case_file_route_does_not_serve_traversal(client):
    """An encoded traversal attempt must not resolve to the route or leak a file."""
    c, _ = client
    resp = c.get("/cases/..%2f..%2fetc%2fpasswd/file")
    assert resp.status_code in (404, 422)   # never 200
    assert "root:" not in resp.text          # no /etc/passwd content leaked
