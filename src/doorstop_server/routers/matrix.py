"""POST /matrix and POST /matrix/check (spec 038): filtered items across past commits.

A matrix cell picks rows with a filter (spec 022 grammar), columns with git
(tags, merge commits, every commit, named hashes) and shows one field of each
row item as it was at each column's commit, marked valid or invalid by the
``validity`` filter. Past commits are read with ``git archive`` into a temp
folder and loaded as a real Doorstop tree (constitution I, II): the working
copy, index and branch are never touched. Trees are cached per commit SHA.

``/matrix/check`` only parses the cell; it runs outside the request lock while
the user types (lock.py, constitution I). Syntax:
specs/038-test-report-matrix/contracts/matrix-cell.md; responses: matrix-api.md.
"""

import datetime
import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections import OrderedDict
from typing import Dict, List, NamedTuple, Optional, Tuple

import doorstop
import yaml
from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from doorstop_server.errors import DoorstopApiError
from doorstop_server.routers.batch import compile_edit, load_cell
from doorstop_server.routers.filters import Leaf, Predicate, _compare, _compile, _Index, _value, index_tree
from doorstop_server.schemas import (
    MatrixCell,
    MatrixCheckResponse,
    MatrixColumn,
    MatrixError,
    MatrixHeader,
    MatrixRequest,
    MatrixResponse,
    MatrixRow,
)

router = APIRouter()

TOP_KEYS = ("preset", "scope", "filter", "columns", "validity", "show", "edit")
SCOPE_KEYS = ("at",)
COLUMN_KEYS = ("tags", "merges", "commits", "hashes", "last")

_FIELD = re.compile(r"[A-Za-z_][\w-]*")
# Refs and tag patterns from cell text go to git as arguments: never an option (leading -).
_REF = re.compile(r"[\w./@^~{}*-]+")
_HASH = re.compile(r"[0-9a-fA-F]{4,40}")
_DATE_ISO = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_DATE_DMY = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")
_VERSION = re.compile(r"\d+(?:\.\d+)+")
_NUMBER = re.compile(r"\d+(?:\.\d+)*")
_TEXT_MAX = 60
_GIT_TIMEOUT = 120
CACHE_SIZE = 32


class Matrix(NamedTuple):
    at: str
    filter: Optional[Predicate]
    validity: Optional[Predicate]
    leaves: List[Leaf]
    tags: List[str]
    merges: bool
    commits: bool
    hashes: List[str]
    last: Optional[int]
    show: str
    editable: bool


# --- Conditions: dates, versions and `suspect` (research R6, R7) ---------------


def _as_date(value) -> Optional[datetime.date]:
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if match := _DATE_ISO.fullmatch(text):
        year, month, day = map(int, match.groups())
    elif match := _DATE_DMY.fullmatch(text):
        day, month, year = map(int, match.groups())
    else:
        return None
    try:
        return datetime.date(year, month, day)
    except ValueError:
        return None


def _version(text: str) -> Tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def matrix_compare(op, value, literal) -> bool:
    """Like the filter's comparison, plus quoted dates as dates and dotted numbers as versions."""
    if isinstance(literal, str):
        literal_date = _as_date(literal)
        if literal_date is not None:
            value_date = _as_date(value)
            return value_date is not None and op(value_date, literal_date)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            value = str(value)  # hw_rev: 1.0 written unquoted in the item
        # The literal decides: a dotted one makes "10" or 10 a version too (10 > "9.0").
        if isinstance(value, str) and _NUMBER.fullmatch(value) and _VERSION.fullmatch(literal):
            return op(_version(value), _version(literal))
    return _compare(op, value, literal)


def _suspect_links(item, index: _Index) -> List[str]:
    """UIDs of the item's links whose stamp no longer matches the parent (missing parents count)."""
    found = []
    for uid in item.links:
        parent = index.items.get(str(uid))
        if parent is None or uid.stamp != parent.stamp():
            found.append(str(uid))
    return found


EXTRA = {"suspect": lambda item, index: bool(_suspect_links(item, index))}


def _causes(leaves: List[Leaf], item, index: _Index) -> List[str]:
    """Every condition that made the cell invalid, in words."""
    causes = []
    for leaf in leaves:
        failed = bool(leaf.predicate(item, index)) == leaf.negated
        if not failed or any(bool(group(item, index)) != negated for group, negated in leaf.groups):
            continue
        links = _suspect_links(item, index) if leaf.name == "suspect" else []
        value = _value(item, leaf.name) if leaf.name and leaf.name != "suspect" else None
        if links:
            causes.append(f"suspect link to {', '.join(links)}")
        elif leaf.name and leaf.name != "suspect" and value in (None, "", []):
            causes.append(f"{leaf.name} missing")
        elif value is not None:
            causes.append(f"{leaf.source} ({leaf.name}: {value})")
        else:
            causes.append(leaf.source)
    return causes


# --- Cell syntax --------------------------------------------------------------


def _is_ref(value, pattern: bool = False) -> bool:
    return (
        isinstance(value, str)
        and bool(_REF.fullmatch(value))
        and not value.startswith("-")
        and (pattern or "*" not in value)
    )


def _line(root, path: Tuple[str, ...]) -> Optional[int]:
    """1-based line of the deepest key of ``path`` written in the cell; None when the first is not."""
    line, node = None, root
    for key in path:
        if not isinstance(node, yaml.MappingNode):
            break
        match = next(((k, v) for k, v in node.value if getattr(k, "value", None) == key), None)
        if match is None:
            break
        line, node = match[0].start_mark.line + 1, match[1]
    return line


def compile_matrix(text: str, presets: dict) -> Tuple[Optional[Matrix], List[MatrixError]]:  # noqa: C901
    """The checked cell, or every error with its line. No git, no tree: safe outside the lock."""
    # pylint: disable=too-many-locals,too-many-branches,too-many-statements  # one pass over the cell's sections
    try:
        node = load_cell(text) if text.strip() else None
        root = yaml.compose(text, Loader=yaml.SafeLoader) if text.strip() else None
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        problem = getattr(exc, "problem", None) or str(exc)
        return None, [
            MatrixError(
                message=f"Invalid YAML: {problem}. Check indentation and quotes on that line.",
                line=mark.line + 1 if mark else None,
            )
        ]
    if not isinstance(node, dict):
        return None, [
            MatrixError(
                message='A matrix cell is a mapping with at least columns: and show:, e.g. '
                'columns: {tags: "release/*"} and show: result on the next line.',
                line=1,
            )
        ]

    found: List[Tuple[str, Tuple[str, ...]]] = []

    def fail(message: str, *path: str) -> None:
        found.append((message, path))

    sections = {key: value for key, value in node.items() if key != "preset"}
    if "preset" in node:
        name = node["preset"]
        if not isinstance(name, str) or name not in presets:
            available = ", ".join(sorted(presets)) or "none yet - add one to the doorstop.matrix.presets setting"
            fail(f"Unknown preset `{name}`. Available presets: {available}.", "preset")
        elif not isinstance(presets[name], dict):
            fail(f"Preset `{name}` is not a mapping of cell sections; fix it in doorstop.matrix.presets.", "preset")
        else:
            sections = {**presets[name], **sections}

    for key in sections:
        if key not in TOP_KEYS:
            fail(f"Unknown key `{key}:`. Use {', '.join(TOP_KEYS)}.", str(key))

    at = "HEAD"
    if "scope" in sections:
        scope = sections["scope"]
        if not isinstance(scope, dict):
            fail("`scope:` needs `at:`, e.g. scope: {at: release/1.0}.", "scope")
        else:
            for key in scope:
                if key not in SCOPE_KEYS:
                    fail(f"Unknown key `{key}:` in scope. Use at.", "scope", str(key))
            if "at" in scope:
                if _is_ref(scope["at"]):
                    at = str(scope["at"])
                else:
                    message = f"`at:` must be a tag, branch or commit hash, e.g. at: HEAD; got {scope['at']!r}."
                    fail(message, "scope", "at")

    tags: List[str] = []
    merges = commits = False
    hashes: List[str] = []
    last: Optional[int] = None
    columns = sections.get("columns")
    if columns is None:
        fail(
            "`columns:` is missing. Add at least one of tags, merges, commits or hashes, "
            'e.g. columns: {tags: "release/*"}.'
        )
    elif not isinstance(columns, dict):
        fail('`columns:` must be a mapping, e.g. columns: {tags: "release/*"}.', "columns")
    else:
        before = len(found)
        for key in columns:
            if key not in COLUMN_KEYS:
                fail(f"Unknown key `{key}:` in columns. Use {', '.join(COLUMN_KEYS)}.", "columns", str(key))
        if "tags" in columns:
            raw = columns["tags"] if isinstance(columns["tags"], list) else [columns["tags"]]
            if raw and all(_is_ref(tag, pattern=True) for tag in raw):
                tags = [str(tag) for tag in raw]
            else:
                fail('`tags:` must be a tag pattern or a list of them, e.g. tags: "release/*".', "columns", "tags")
        for flag in ("merges", "commits"):
            if flag in columns and not isinstance(columns[flag], bool):
                fail(f"`{flag}:` must be true or false.", "columns", flag)
        merges, commits = columns.get("merges") is True, columns.get("commits") is True
        if "hashes" in columns:
            raw = columns["hashes"]
            if isinstance(raw, list) and raw and all(isinstance(h, str) and _HASH.fullmatch(h) for h in raw):
                hashes = [str(h) for h in raw]
            else:
                message = '`hashes:` must be a list of commit hashes in double quotes, e.g. hashes: ["3f2a9c1"].'
                fail(message, "columns", "hashes")
        if "last" in columns:
            raw = columns["last"]
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                last = raw
            else:
                fail("`last:` must be a whole number of at least 1, e.g. last: 8.", "columns", "last")
        if len(found) == before and not (tags or merges or commits or hashes):
            fail("`columns:` selects no repository state. Set tags, merges: true, commits: true or hashes.", "columns")

    show = sections.get("show")
    if show is None:
        fail("`show:` is missing. Name the field each cell shows, e.g. show: result.")
    elif not (isinstance(show, str) and _FIELD.fullmatch(show)):
        fail(f"`show:` must be one field name, e.g. show: result; got {show!r}.", "show")

    predicate = validity = None
    leaves: List[Leaf] = []
    if "filter" in sections:
        try:
            predicate = _compile(sections["filter"], matrix_compare, EXTRA)
        except DoorstopApiError as error:
            fail(f"filter: {error.message}", "filter")
    if "validity" in sections:
        try:
            validity = _compile(sections["validity"], matrix_compare, EXTRA, leaves)
        except DoorstopApiError as error:
            fail(f"validity: {error.message}", "validity")
    if "edit" in sections:
        try:
            compile_edit(sections["edit"])
        except DoorstopApiError as error:
            fail(f"edit: {error.message}", "edit")

    errors = [MatrixError(message=message, line=_line(root, path)) for message, path in found]
    if errors:
        return None, errors
    matrix = Matrix(at, predicate, validity, leaves, tags, merges, commits, hashes, last, str(show), "edit" in sections)
    return matrix, []


# --- Git ----------------------------------------------------------------------


def _run(root: str, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(  # nosec B603 - fixed executable, argument list, refs validated
            ["git", "-C", root, *args], capture_output=True, check=False, timeout=_GIT_TIMEOUT
        )
    except FileNotFoundError:
        raise DoorstopApiError(
            409,
            "GIT_NOT_FOUND",
            "git was not found. Install git and make it available on PATH, then run the cell again.",
        ) from None
    except subprocess.TimeoutExpired:
        raise DoorstopApiError(
            504,
            "GIT_FAILED",
            f"git {args[0]} took longer than {_GIT_TIMEOUT} s. Limit the columns with last: and run again.",
        ) from None


def _git(root: str, *args: str) -> str:
    result = _run(root, *args)
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip().splitlines()
        raise DoorstopApiError(
            409,
            "GIT_FAILED",
            f"git {args[0]} failed: {detail[0] if detail else 'no message'}. Check the repository with git status.",
        )
    return result.stdout.decode(errors="replace")


def project_prefix(root: str) -> str:
    """The project folder relative to the repository root ('' or 'sub/dir/')."""
    result = _run(root, "rev-parse", "--show-prefix")
    if result.returncode != 0:
        raise DoorstopApiError(
            409,
            "NOT_A_GIT_REPOSITORY",
            f"{root} is not inside a git repository. Open a folder inside a git repository "
            "(or run git init and commit) to compare repository states.",
        )
    return result.stdout.decode().strip()


def resolve(root: str, ref: str) -> str:
    """Full SHA of a tag, branch or hash."""
    result = _run(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}")
    if result.returncode == 0:
        return result.stdout.decode().strip()
    if _run(root, "rev-parse", "--is-shallow-repository").stdout.decode().strip() == "true":
        raise DoorstopApiError(
            409,
            "SHALLOW_HISTORY",
            f"`{ref}` is not in this shallow clone. Fetch the full history (git fetch --unshallow).",
        )
    hint = " The repository has no commits yet; commit first." if ref == "HEAD" else ""
    raise DoorstopApiError(
        400, "UNKNOWN_REF", f"`{ref}` is not a commit here. Use HEAD, a tag (see git tag) or a commit hash.{hint}"
    )


def resolve_columns(root: str, matrix: Matrix, at_sha: str) -> Tuple[List[MatrixColumn], List[str]]:
    """The column states, oldest first, cut to `last`; and the axes for the header (research R4)."""
    # pylint: disable=too-many-locals  # one pass over the four axes
    log = _git(root, "log", "--topo-order", "--reverse", "--format=%H %ct %cI", at_sha)
    history = [line.split(" ", 2) for line in log.splitlines()]
    known = {sha: (int(time), position, date) for position, (sha, time, date) in enumerate(history)}
    labels: Dict[str, str] = {}  # sha -> label; the first axis to pick a commit names it
    axes = []
    if matrix.tags:
        axes.append(f"tags {', '.join(matrix.tags)}")
        names = [n for pattern in matrix.tags for n in _git(root, "tag", "--list", "--merged", at_sha, pattern).split()]
        if names:
            for name, sha in zip(names, _git(root, "rev-parse", *[f"{name}^{{commit}}" for name in names]).split()):
                labels.setdefault(sha, name)
    if matrix.merges:
        axes.append("merges")
        for sha in _git(root, "rev-list", "--merges", at_sha).split():
            labels.setdefault(sha, sha[:7])
    if matrix.commits:
        axes.append("commits")
        for sha, _, _ in history:
            labels.setdefault(sha, sha[:7])
    if matrix.hashes:
        axes.append(f"hashes {', '.join(matrix.hashes)}")
        for ref in matrix.hashes:
            sha = resolve(root, ref)
            labels.setdefault(sha, sha[:7])
    outside = [sha for sha in labels if sha not in known]  # named hashes on other branches
    if outside:
        for line in _git(root, "log", "--no-walk", "--format=%H %ct %cI", *outside).splitlines():
            sha, time, date = line.split(" ", 2)
            known[sha] = (int(time), len(history), date)
    ordered = sorted(labels, key=lambda sha: known[sha][:2])
    if matrix.last is not None:
        ordered = ordered[-matrix.last:]
    return [MatrixColumn(sha=sha, label=labels[sha], date=known[sha][2]) for sha in ordered], axes


# --- Past states --------------------------------------------------------------


def _safe_members(archive: tarfile.TarFile) -> List[tarfile.TarInfo]:
    """Plain files and folders inside the target only: no links, absolute paths or `..` (constitution IX)."""
    members = []
    for member in archive.getmembers():
        parts = member.name.replace("\\", "/").split("/")
        # parts[0] == "": a rooted path ("/x"), which os.path.isabs misses on Windows; ":" a drive.
        inside = parts[0] != "" and ".." not in parts and ":" not in parts[0]
        if (member.isfile() or member.isdir()) and inside:
            members.append(member)
    return members


class TreeCache:
    """Doorstop trees of past commits, one temp folder each; least recently used dropped first."""

    def __init__(self, size: int = CACHE_SIZE):
        # shortcut: fixed size 32, make it a setting if matrices with more columns get rebuilt on every run.
        self.size = size
        self._trees: "OrderedDict[Tuple[str, str], Tuple[object, str, str]]" = OrderedDict()

    def get(self, root: str, prefix: str, sha: str) -> Tuple[object, str]:
        """(loaded tree, folder the project sits in) as at commit ``sha``."""
        key = (root, sha)
        if key in self._trees:
            self._trees.move_to_end(key)
            tree, project, _ = self._trees[key]
            return tree, project
        folder = tempfile.mkdtemp(prefix="doorstop-matrix-")
        try:
            project = folder
            # `<sha>:<prefix>` is the project's own tree, so paths come without the prefix. git archive
            # run inside a subfolder only archives that subfolder's part of it, so it runs from the top.
            # shortcut: the archive is held in memory; stream it if projects with large binaries appear.
            top = os.path.join(root, *[".."] * prefix.count("/"))
            result = _run(top, "archive", "--format=tar", f"{sha}:{prefix}" if prefix else sha)
            if result.returncode == 0:  # else the project folder did not exist yet at that commit
                with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
                    extra = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
                    archive.extractall(folder, members=_safe_members(archive), **extra)  # nosec B202 - members checked
            os.makedirs(project, exist_ok=True)
            tree = doorstop.build(cwd=project, root=project, request_next_number=None)
            tree.load()
        except DoorstopApiError:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        except Exception as error:  # pylint: disable=broad-except  # any Doorstop failure on old files
            shutil.rmtree(folder, ignore_errors=True)
            raise DoorstopApiError(
                409,
                "STATE_UNREADABLE",
                f"The project at commit {sha[:7]} cannot be read: {error}. "
                "Leave that commit out (e.g. with last: or hashes:).",
            ) from None
        self._trees[key] = (tree, project, folder)
        while len(self._trees) > self.size:
            _, (_, _, old) = self._trees.popitem(last=False)
            shutil.rmtree(old, ignore_errors=True)
        return tree, project

    def clear(self) -> None:
        for _, _, folder in self._trees.values():
            shutil.rmtree(folder, ignore_errors=True)
        self._trees.clear()


# --- Evaluation ---------------------------------------------------------------


def _first_line(item) -> str:
    lines = str(item.text).strip().splitlines() if item.text else []
    text = lines[0].strip() if lines else ""
    return text if len(text) <= _TEXT_MAX else text[: _TEXT_MAX - 1] + "…"


def _cell(matrix: Matrix, index: _Index, uid: str) -> MatrixCell:
    item = index.items.get(uid)
    if item is None:
        return MatrixCell(state="absent")
    value = _value(item, matrix.show)
    if value is None or value == "" or value == []:
        return MatrixCell(state="empty")
    text = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
    if matrix.validity is None or matrix.validity(item, index):
        return MatrixCell(state="valid", value=text)
    return MatrixCell(state="invalid", value=text, causes=_causes(matrix.leaves, item, index))


def _rows(matrix: Matrix, root: str, tree, project: str, columns: List[_Index]) -> List[MatrixRow]:
    ordered, index = index_tree(tree)
    return [
        MatrixRow(
            uid=str(item.uid),
            path=os.path.join(root, os.path.relpath(item.path, project)),
            text=_first_line(item),
            cells=[_cell(matrix, column, str(item.uid)) for column in columns],
        )
        for item in ordered
        if matrix.filter is None or matrix.filter(item, index)
    ]


@router.post("/matrix/check", response_model=MatrixCheckResponse)
def check_matrix(body: MatrixRequest) -> MatrixCheckResponse:
    """Errors of a cell, for squiggles while typing; reads no shared state (unlocked)."""
    return MatrixCheckResponse(errors=compile_matrix(body.query, body.presets)[1])


@router.post("/matrix", response_model=MatrixResponse)
async def run_matrix(body: MatrixRequest, request: Request) -> MatrixResponse:
    # pylint: disable=too-many-locals  # the run's steps, each awaited off the event loop
    matrix, errors = compile_matrix(body.query, body.presets)
    if matrix is None:
        return MatrixResponse(errors=errors)
    root = request.app.state.settings.project_root
    cache: TreeCache = request.app.state.matrix_trees
    prefix = await run_in_threadpool(project_prefix, root)
    at_sha = await run_in_threadpool(resolve, root, matrix.at)
    columns, axes = await run_in_threadpool(resolve_columns, root, matrix, at_sha)
    tree, project = await run_in_threadpool(cache.get, root, prefix, at_sha)
    states = []
    for column in columns:
        # The one cancellation point: the notebook's interrupt closes the request (research R13).
        if await request.is_disconnected():
            raise DoorstopApiError(499, "cancelled", "The matrix run was cancelled.")
        column_tree, _ = await run_in_threadpool(cache.get, root, prefix, column.sha)
        states.append(await run_in_threadpool(lambda t=column_tree: index_tree(t)[1]))
    rows = await run_in_threadpool(_rows, matrix, root, tree, project, states)
    header = MatrixHeader(
        at=at_sha,
        axes=axes,
        rowCount=len(rows),
        columnCount=len(columns),
        evaluatedAt=datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
    )
    return MatrixResponse(header=header, columns=columns, rows=rows, editable=matrix.editable)
