"""POST /matrix and POST /matrix/check (spec 038), against a real Doorstop project in a real git repository."""

import asyncio
import datetime
import io
import operator
import tarfile
import time
from pathlib import Path

import doorstop
import httpx
import pytest
from fastapi.testclient import TestClient

from doorstop_server import deps
from doorstop_server.app import create_app
from doorstop_server.config import Settings
from doorstop_server.routers.matrix import _safe_members, matrix_compare

from .conftest import GitProject, add_document, add_item, link, set_item_text
from .test_timing import parse_server_timing

# Keep in sync with the matrix cell of NEW_NOTEBOOK_CELLS in src/filterNotebook.ts (research R14).
EXAMPLE_CELL = """\
# Matrix: every active item over the last 5 commits; green = no suspect link
filter: active == true
columns:
  commits: true
  last: 5
validity: suspect == false
show: reviewed
"""


def set_fields(project_root: Path, uid: str, **fields) -> None:
    tree = doorstop.build(cwd=str(project_root), root=str(project_root), request_next_number=None)
    item = tree.find_item(uid)
    for name, value in fields.items():
        item.set(name, value)


def clear_suspect(project_root: Path, uid: str) -> None:
    tree = doorstop.build(cwd=str(project_root), root=str(project_root), request_next_number=None)
    tree.find_item(uid).clear()


@pytest.fixture
def releases(client, git_project, project_root):
    """Three tagged releases.

    release/1.0: REQ-001; TST-001 (links REQ-001, stamped, no result yet)
    release/1.1: TST-001 result "pass", run_date 2025-03-01, hw_rev "1.10"; TST-002 added (no result)
    release/1.2: REQ-001 text changed -> TST-001's link is suspect
    """
    add_document(client, project_root, "REQ", parent=None)
    add_document(client, project_root, "TST")
    add_item(client, text="Users log in")
    add_item(client, "TST", text="Login test " + "x" * 80 + "\nsecond line")
    link(client, "TST-001", "REQ-001")
    clear_suspect(project_root, "TST-001")
    shas = {"1.0": git_project.commit("init")}
    git_project.tag("release/1.0")

    set_fields(project_root, "TST-001", result="pass", run_date=datetime.date(2025, 3, 1), hw_rev="1.10")
    add_item(client, "TST", text="Second test")
    shas["1.1"] = git_project.commit("results")
    git_project.tag("release/1.1")

    set_item_text(project_root, "REQ-001", "Users log in with a password")
    shas["1.2"] = git_project.commit("req change")
    git_project.tag("release/1.2")
    return shas


def run(client, query: str, presets=None) -> dict:
    response = client.post("/matrix", json={"query": query, "presets": presets or {}})
    assert response.status_code == 200, response.text
    return response.json()


def check(client, query: str, presets=None) -> list:
    response = client.post("/matrix/check", json={"query": query, "presets": presets or {}})
    assert response.status_code == 200, response.text
    return response.json()["errors"]


def row(body: dict, uid: str) -> dict:
    return next(r for r in body["rows"] if r["uid"] == uid)


def states(body: dict, uid: str) -> list:
    return [cell["state"] for cell in row(body, uid)["cells"]]


def values(body: dict, uid: str) -> list:
    return [cell["value"] for cell in row(body, uid)["cells"]]


TAGGED = 'filter: document == "TST"\ncolumns:\n  tags: "release/*"\nshow: result\n'

# --- US1 -----------------------------------------------------------------------


# Spec 038 FR-002, FR-003, FR-011, FR-012
def test_rows_header_and_text(client, releases, project_root, git_project):
    body = run(client, TAGGED)

    assert [r["uid"] for r in body["rows"]] == ["TST-001", "TST-002"]
    first = row(body, "TST-001")
    assert first["text"] == ("Login test " + "x" * 80)[:59] + "…"
    assert len(first["text"]) == 60
    assert Path(first["path"]).resolve() == (project_root / "reqs" / "TST" / "TST-001.yml").resolve()
    header = body["header"]
    assert header["at"] == git_project.git("rev-parse", "HEAD")
    assert header["axes"] == ["tags release/*"]
    assert (header["rowCount"], header["columnCount"]) == (2, 3)
    assert datetime.datetime.fromisoformat(header["evaluatedAt"]).tzinfo is not None
    assert [c["label"] for c in body["columns"]] == ["release/1.0", "release/1.1", "release/1.2"]


# Spec 038 FR-006, FR-007
def test_each_cell_shows_the_field_as_at_its_commit(client, releases):
    assert values(run(client, TAGGED), "TST-001") == ["", "pass", "pass"]
    dates = values(run(client, TAGGED.replace("show: result", "show: run_date")), "TST-001")
    assert dates == ["", "2025-03-01", "2025-03-01"]


# Spec 038 FR-010
def test_absent_and_empty_cells(client, releases):
    body = run(client, TAGGED)
    assert states(body, "TST-002") == ["absent", "empty", "empty"]
    assert states(body, "TST-001")[0] == "empty"
    assert values(body, "TST-002") == ["", "", ""]


# Spec 038 FR-004
def test_scope_at_takes_rows_and_history_from_that_state(client, releases):
    body = run(client, TAGGED + "scope:\n  at: release/1.0\n")
    assert body["header"]["at"] == releases["1.0"]
    assert [r["uid"] for r in body["rows"]] == ["TST-001"]
    assert [c["label"] for c in body["columns"]] == ["release/1.0"]


# Spec 038 FR-002
def test_the_working_copy_is_never_touched(client, releases, project_root, git_project):
    (project_root / "notes.txt").write_text("uncommitted\n")
    def state():
        commands = (("status", "--porcelain"), ("rev-parse", "HEAD"), ("branch", "--show-current"))
        return [git_project.git(*args) for args in commands]

    before = state()

    run(client, TAGGED)
    run(client, TAGGED + "scope:\n  at: release/1.0\n")

    assert state() == before


# Spec 038 FR-003
def test_filter_supports_in_and_nested_groups(client, releases):
    cell = 'filter:\n  and:\n    - document == "TST"\n    - uid in ["TST-002", "TST-009"]\n'
    body = run(client, cell + 'columns: {tags: "release/*"}\nshow: result\n')
    assert [r["uid"] for r in body["rows"]] == ["TST-002"]


# Spec 038 FR-021
def test_the_new_notebook_example_runs_unedited(client, releases):
    assert check(client, EXAMPLE_CELL) == []
    body = run(client, EXAMPLE_CELL)
    assert body["errors"] == []
    assert body["header"]["columnCount"] == 3
    assert {r["uid"] for r in body["rows"]} == {"REQ-001", "TST-001", "TST-002"}


# --- US2 -----------------------------------------------------------------------


# Spec 038 FR-008, FR-009
def test_a_changed_parent_makes_the_result_invalid(client, releases):
    body = run(client, TAGGED + "validity: suspect == false\n")
    cells = row(body, "TST-001")["cells"]
    assert [c["state"] for c in cells] == ["empty", "valid", "invalid"]
    assert cells[2]["value"] == "pass"
    assert cells[2]["causes"] == ["suspect link to REQ-001"]


# Spec 038 FR-008
def test_dates_compare_as_dates(client, releases, project_root, git_project):
    for validity, expected in (
        ('run_date > "1.1.2025"', "valid"),
        ('run_date > "2025-01-01"', "valid"),
        ('run_date > "1.4.2025"', "invalid"),
    ):
        assert states(run(client, TAGGED + f"validity: {validity}\n"), "TST-001")[1] == expected, validity
    set_fields(project_root, "TST-001", run_date="1.3.2025")
    git_project.commit("date as text")
    git_project.tag("release/1.3")
    assert states(run(client, TAGGED + 'validity: run_date > "28.2.2025"\n'), "TST-001")[3] == "valid"
    set_fields(project_root, "TST-001", run_date="soon")
    git_project.commit("not a date")
    git_project.tag("release/1.4")
    last = row(run(client, TAGGED + 'validity: run_date > "1.1.2025"\n'), "TST-001")["cells"][4]
    assert last["state"] == "invalid"
    assert last["causes"] == ['run_date > "1.1.2025" (run_date: soon)']


# Spec 038 FR-008
def test_versions_compare_number_by_number(client, releases):
    assert states(run(client, TAGGED + 'validity: hw_rev > "1.9"\n'), "TST-001")[1] == "valid"
    assert states(run(client, TAGGED + 'validity: hw_rev != "1.10"\n'), "TST-001")[1] == "invalid"
    cell = row(run(client, TAGGED + 'validity: sw_rev >= "1.0"\n'), "TST-001")["cells"][1]
    assert (cell["state"], cell["causes"]) == ("invalid", ["sw_rev missing"])


# Spec 038 FR-008, FR-009
def test_nested_validity_and_all_causes(client, releases):
    nested = (
        'validity:\n  or:\n    - result == "fail"\n'
        '    - and:\n        - hw_rev >= "1.0"\n        - not:\n            - suspect == true\n'
    )
    assert states(run(client, TAGGED + nested), "TST-001") == ["empty", "valid", "invalid"]

    both = 'validity:\n  and:\n    - suspect == false\n    - result == "fail"\n'
    cell = row(run(client, TAGGED + both), "TST-001")["cells"][2]
    assert cell["state"] == "invalid"
    assert cell["causes"] == ["suspect link to REQ-001", 'result == "fail" (result: pass)']

    assert states(run(client, TAGGED), "TST-001") == ["empty", "valid", "valid"]  # no validity


# --- US3 -----------------------------------------------------------------------


@pytest.fixture
def history(client, git_project, project_root):
    """main: c1 (tag v1) - merge(feature: f1) - c2 (tag v2) - merge(feature2: f2) - c3; and an unmerged side branch."""
    add_document(client, project_root, "REQ", parent=None)
    add_item(client, text="One")
    shas = {"c1": git_project.commit("c1")}
    git_project.tag("v1")
    for n in (1, 2):
        git_project.branch(f"feature{n}")
        shas[f"f{n}"] = git_project.commit(f"f{n}")
        git_project.checkout("main")
        shas[f"m{n}"] = git_project.merge(f"feature{n}")
        if n == 1:
            shas["c2"] = git_project.commit("c2")
            git_project.tag("v2")
    shas["c3"] = git_project.commit("c3")
    git_project.branch("side")
    shas["s1"] = git_project.commit("s1")
    git_project.checkout("main")
    return shas


def labels(client, columns: str) -> list:
    return [c["label"] for c in run(client, f"columns:\n{columns}show: text\n")["columns"]]


# Spec 038 FR-005
def test_each_axis(client, history):
    assert labels(client, "  merges: true\n") == [history["m1"][:7], history["m2"][:7]]
    assert len(labels(client, "  commits: true\n")) == 7  # c1 f1 m1 c2 f2 m2 c3; not s1
    named = f'  hashes: ["{history["s1"][:7]}", "{history["c1"]}"]\n'
    assert labels(client, named) == [history["c1"][:7], history["s1"][:7]]
    assert labels(client, '  tags: ["v1", "v*"]\n') == ["v1", "v2"]


# Spec 038 FR-005
def test_union_labels_and_last(client, history, git_project):
    git_project.git("tag", "merged", history["m1"])
    assert labels(client, '  tags: "merged"\n  merges: true\n') == ["merged", history["m2"][:7]]
    assert labels(client, "  commits: true\n  last: 2\n") == [history["m2"][:7], history["c3"][:7]]
    assert labels(client, '  tags: "v*"\n  merges: false\n  commits: false\n') == ["v1", "v2"]


# Spec 038 FR-005, FR-020
def test_bad_refs_and_no_match(client, history):
    unknown = client.post("/matrix", json={"query": 'columns: {hashes: ["deadbeef"]}\nshow: text\n'})
    assert unknown.status_code == 400
    assert unknown.json()["error"]["code"] == "UNKNOWN_REF"
    assert "deadbeef" in unknown.json()["error"]["message"]

    option = check(client, 'columns: {tags: "--output=x"}\nshow: text\n')
    assert option and "tag pattern" in option[0]["message"]
    assert check(client, 'scope: {at: "-x"}\ncolumns: {merges: true}\nshow: text\n')[0]["line"] == 1

    assert run(client, 'columns: {tags: "nope*"}\nshow: text\n')["columns"] == []


# Spec 038 FR-020
def test_not_a_git_repository(client, project_root):
    add_document(client, project_root, "REQ", parent=None)
    response = client.post("/matrix", json={"query": "columns: {commits: true}\nshow: text\n"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "NOT_A_GIT_REPOSITORY"
    assert "git init" in response.json()["error"]["message"]


# --- US5 -----------------------------------------------------------------------


# Spec 038 FR-019, FR-020
def test_check_reports_every_error_with_its_line(client):
    errors = check(client, 'columns:\n  tag: 5\n  last: "x"\nvalidity: status === "x"\nfoo: 1\n')
    by_line = {e["line"]: e["message"] for e in errors}
    assert "Unknown key `tag:` in columns" in by_line[2] and "tags" in by_line[2]
    assert "`last:`" in by_line[3]
    assert "Cannot parse" in by_line[4]
    assert "Unknown key `foo:`" in by_line[5]
    assert any("`show:` is missing" in e["message"] for e in errors)

    assert "`columns:` is missing" in check(client, "show: result\n")[0]["message"]
    syntax = check(client, "columns:\n  tags: [\n")
    assert syntax[0]["message"].startswith("Invalid YAML") and syntax[0]["line"]
    assert all("Traceback" not in e["message"] for e in errors + syntax)


# Spec 038 FR-019
def test_check_never_waits_for_the_lock(tmp_path: Path, monkeypatch):
    real_fingerprint = deps.fingerprint

    def slow_fingerprint(root):
        time.sleep(0.05)
        return real_fingerprint(root)

    app = create_app(Settings(project_root=str(tmp_path), host="127.0.0.1", port=0))

    async def scenario() -> list:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
            created = await http.post("/documents", json={"prefix": "REQ", "path": str(tmp_path / "reqs" / "REQ")})
            assert created.status_code == 200
            monkeypatch.setattr(deps, "fingerprint", slow_fingerprint)
            return await asyncio.gather(
                http.post("/documents/REQ/items", json={}),
                http.post("/documents/REQ/items", json={}),
                http.post("/matrix/check", json={"query": "columns: {commits: true}\nshow: text\n"}),
            )

    *adds, checked = asyncio.run(scenario())
    assert checked.status_code == 200 and checked.json()["errors"] == []
    assert parse_server_timing(checked.headers["server-timing"])["wait"] == 0
    assert max(parse_server_timing(a.headers["server-timing"])["wait"] for a in adds) >= 40


# Spec 038 FR-016
def test_presets(client, releases):
    presets = {"rel": {"columns": {"tags": "release/*"}, "show": "result", "filter": 'document == "TST"'}}
    body = run(client, "preset: rel\n", presets)
    assert [c["label"] for c in body["columns"]] == ["release/1.0", "release/1.1", "release/1.2"]
    assert values(body, "TST-001") == ["", "pass", "pass"]

    texts = values(run(client, "preset: rel\nshow: text\n", presets), "TST-002")
    assert texts == ["", "Second test", "Second test"]

    unknown = check(client, "preset: nope\n", presets)
    assert "Unknown preset `nope`" in unknown[0]["message"] and "rel" in unknown[0]["message"]
    assert unknown[0]["line"] == 1


# Spec 038 FR-009
def test_causes_leave_out_groups_that_passed(client, releases):
    cell = (
        'validity:\n  and:\n    - suspect == false\n'
        '    - or:\n        - result == "pass"\n        - result == "skip"\n'
    )
    invalid = row(run(client, TAGGED + cell), "TST-001")["cells"][2]
    assert (invalid["state"], invalid["causes"]) == ("invalid", ["suspect link to REQ-001"])

    negated = row(run(client, TAGGED + "validity:\n  not:\n    - suspect == true\n"), "TST-001")["cells"][2]
    assert negated["causes"] == ["suspect link to REQ-001"]


# Spec 038 FR-008
def test_whole_numbers_compare_as_versions_against_a_dotted_literal():
    assert matrix_compare(operator.ge, 10, "9.0")
    assert matrix_compare(operator.ge, "10", "9.0")
    assert not matrix_compare(operator.gt, 10, "10.1")
    assert matrix_compare(operator.eq, "10", "10")  # no dot in the literal: plain text comparison


def _tar(*members: tarfile.TarInfo) -> tarfile.TarFile:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for member in members:
            archive.addfile(member, io.BytesIO(b"x" * member.size) if member.isfile() else None)
    buffer.seek(0)
    return tarfile.open(fileobj=buffer)


def _member(name: str, kind=tarfile.REGTYPE, link: str = "") -> tarfile.TarInfo:
    member = tarfile.TarInfo(name)
    member.type, member.linkname = kind, link
    member.size = 1 if kind == tarfile.REGTYPE else 0
    return member


# Spec 038 FR-002 (constitution IX: a past commit is unpacked only inside its temp folder)
def test_archive_members_stay_inside_the_folder():
    archive = _tar(
        _member("reqs/REQ/REQ-001.yml"),
        _member("reqs", tarfile.DIRTYPE),
        _member("\\rooted.yml"),
        _member("link", tarfile.SYMTYPE, "/etc/passwd"),
        _member("hard", tarfile.LNKTYPE, "reqs/REQ/REQ-001.yml"),
        _member("../escape.yml"),
        _member("/abs.yml"),
        _member("C:/drive.yml"),
    )
    assert [member.name for member in _safe_members(archive)] == ["reqs/REQ/REQ-001.yml", "reqs"]


# Spec 038 FR-002, FR-004
def test_a_project_in_a_subfolder_of_the_repository(tmp_path: Path):
    repo = GitProject(tmp_path)
    repo.git("init", "-q")
    for key, value in {"user.name": "Test", "user.email": "test@example.invalid", "commit.gpgsign": "false"}.items():
        repo.git("config", key, value)
    project = tmp_path / "req"
    tree = doorstop.build(cwd=str(tmp_path), root=str(project), request_next_number=None)
    tree.create_document(str(project / "tst"), "TST", sep="-").add_item().set("result", "pass")
    repo.commit("init")
    repo.tag("release/1.0")
    app = create_app(Settings(project_root=str(project), host="127.0.0.1", port=0))
    client = TestClient(app, base_url="http://127.0.0.1")

    body = run(client, 'columns: {tags: "release/*"}\nshow: result\n')

    assert [(r["uid"], values(body, r["uid"])) for r in body["rows"]] == [("TST-001", ["pass"])]
    assert Path(body["rows"][0]["path"]).resolve() == (project / "tst" / "TST-001.yml").resolve()
