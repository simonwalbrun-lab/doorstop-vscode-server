"""POST /filter (spec 022): evaluate an Obsidian-Bases-shaped filter over the tree.

A filter is YAML: one expression string, or a single-key mapping -
``and`` / ``or`` / ``not`` (a list of filters) or ``hasChild`` / ``hasParent``
(one filter). A cell may also wrap it Bases-style as ``filters:`` plus an
optional ``order:`` list naming the table's columns and an optional ``edit:``
section (spec 036, compiled by routers/batch.py). Expressions are parsed with ``ast`` and checked against a small
whitelist (one comparison, or one ``contains`` / ``startsWith`` / ``isEmpty``
call) - nothing is ever ``eval``'d. The whole filter is compiled before any
item is looked at, so a malformed filter fails even on an empty project.

Grammar and semantics: specs/022-filter-notebooks/contracts/filter-syntax.md.
"""

import ast
import operator
import re
from collections import defaultdict
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

import yaml
from doorstop.core.types import Level
from fastapi import APIRouter, Depends, Request

from doorstop_server.deps import get_tree_for_reading, load_items
from doorstop_server.errors import DoorstopApiError
from doorstop_server.routers.batch import Operation, compile_edit, load_cell
from doorstop_server.routers.items import is_protected_field
from doorstop_server.schemas import FilterItem, FilterRequest, FilterResponse, FilterVocabulary

router = APIRouter()


class _Index(NamedTuple):
    items: Dict[str, object]
    children: Dict[str, List[object]]


Predicate = Callable[[object, _Index], bool]
Compare = Callable[[Callable, object, object], bool]
# Virtual attributes (spec 038 `suspect`): name -> value of an item within its tree.
Extra = Dict[str, Callable[[object, _Index], object]]


class Leaf(NamedTuple):
    """One condition of a compiled filter, kept so a failed check can say which (spec 038 FR-009)."""

    source: str
    name: Optional[str]  # the attribute it reads; None for hasChild / hasParent
    predicate: Predicate
    negated: bool  # inside an odd number of not: groups - then *matching* is the failure
    # The and/or/not groups around it, each with its own `negated`: a leaf is a cause
    # only when every one of them failed too (an `or` with a passing branch did not).
    groups: Tuple[Tuple[Predicate, bool], ...] = ()

_COMPARE = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}
_METHOD_ARITY = {"contains": 1, "startsWith": 1, "isEmpty": 0, "isNotEmpty": 0}
# Bases/JS spelling of the literals, next to Python's True/False/None.
_LITERAL_NAMES = {"true": True, "false": False, "null": None}
_HINT = (
    "Use `attribute <op> value` (==, !=, <, <=, >, >=), `attribute in [value, ...]` or "
    "`attribute.contains(...)` / `.startsWith(...)` / `.isEmpty()` / `.isNotEmpty()`; "
    "combine and negate with and: / or: / not: groups (no !, &&, ||)."
)


def _text(value) -> str:
    return str(value) if value else ""


_STANDARD = {
    "uid": lambda item: str(item.uid),
    "document": lambda item: str(item.document.prefix),
    "level": lambda item: item.level,
    "header": lambda item: _text(item.header),
    "text": lambda item: _text(item.text),
    "ref": lambda item: _text(item.ref),
    "active": lambda item: item.active,
    "normative": lambda item: item.normative,
    "derived": lambda item: item.derived,
    "reviewed": lambda item: item.reviewed,
    "links": lambda item: [str(uid) for uid in item.links],
}


def _invalid(message: str) -> DoorstopApiError:
    return DoorstopApiError(400, "INVALID_FILTER", message)


def _value(item, name: str):
    getter = _STANDARD.get(name)
    if getter:
        return getter(item)
    # Custom attribute. Item.get falls back to real attributes, so a name like
    # `save` would hand back a bound method - that is not data.
    value = item.get(name)
    return None if callable(value) else value


def _compare(op, value, literal) -> bool:
    if value is None:
        return False
    try:
        if isinstance(value, Level):
            literal = Level(str(literal))
        return op(value, literal)
    except (TypeError, ValueError):
        return False


# Custom attribute names may be kebab-case (`invented-by`), which ast would read
# as a subtraction: the leading name is swapped for a placeholder before parsing.
_LEADING_NAME = re.compile(r"\s*([A-Za-z_][\w-]*)")
_PLACEHOLDER = "__attr__"

_MAX_SUGGESTED_VALUES = 50

DEFAULT_COLUMNS = ["document", "level", "header"]
_MAX_CELL = 80


def _call(method: str, value, literal) -> bool:
    if method == "isEmpty":
        return value is None or value == "" or value == []
    if method == "isNotEmpty":
        return not _call("isEmpty", value, literal)
    try:
        if method == "contains":
            return isinstance(value, (str, list)) and literal in value
        return isinstance(value, str) and value.startswith(literal)
    except TypeError:
        return False


def _literal(node: ast.AST, expr: str):
    if isinstance(node, ast.Constant) and (
        node.value is None or isinstance(node.value, (str, int, float, bool))
    ):
        return node.value
    if isinstance(node, ast.Name) and node.id in _LITERAL_NAMES:
        return _LITERAL_NAMES[node.id]
    raise _invalid(f"Expected a literal value in `{expr}`. {_HINT}")


def _compile_expression(expr: str, compare: Compare = _compare, extra: Optional[Extra] = None) -> Tuple[str, Predicate]:
    """(attribute name, predicate) of one expression."""
    source, hyphenated = expr.strip(), None
    match = _LEADING_NAME.match(source)
    if match and "-" in match.group(1):
        hyphenated, source = match.group(1), _PLACEHOLDER + source[match.end():]

    def attribute(name: str) -> str:
        return hyphenated if hyphenated and name == _PLACEHOLDER else name

    def getter(name: str) -> Callable[[object, _Index], object]:
        virtual = (extra or {}).get(name)
        return virtual if virtual else lambda item, _index: _value(item, name)

    try:
        node = ast.parse(source, mode="eval").body
    except SyntaxError:
        raise _invalid(f"Cannot parse `{expr}`. {_HINT}") from None

    if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.left, ast.Name):
        name = attribute(node.left.id)
        get = getter(name)
        if type(node.ops[0]) in _COMPARE:
            op = _COMPARE[type(node.ops[0])]
            literal = _literal(node.comparators[0], expr)
            return name, lambda item, index: compare(op, get(item, index), literal)
        if isinstance(node.ops[0], ast.In) and isinstance(node.comparators[0], ast.List):
            options = [_literal(element, expr) for element in node.comparators[0].elts]
            return name, lambda item, index: any(compare(operator.eq, get(item, index), o) for o in options)

    if (  # pylint: disable=too-many-boolean-expressions  # one AST shape, read top to bottom
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.attr in _METHOD_ARITY
        and len(node.args) == _METHOD_ARITY[node.func.attr]
        and not node.keywords
    ):
        name, method = attribute(node.func.value.id), node.func.attr
        literal = _literal(node.args[0], expr) if node.args else None
        get = getter(name)
        return name, lambda item, index: _call(method, get(item, index), literal)

    raise _invalid(f"Unsupported expression `{expr}`. {_HINT}")


def _compile(  # pylint: disable=too-many-arguments,too-many-positional-arguments  # recursion carries its context
    node,
    compare: Compare = _compare,
    extra: Optional[Extra] = None,
    leaves: Optional[List[Leaf]] = None,
    negated: bool = False,
) -> Predicate:
    """The predicate of a filter; ``leaves`` (if given) collects its conditions (spec 038)."""

    def leaf(source: str, name: Optional[str], predicate: Predicate) -> Predicate:
        if leaves is not None:
            leaves.append(Leaf(source, name, predicate, negated))
        return predicate

    if isinstance(node, str):
        name, predicate = _compile_expression(node, compare, extra)
        return leaf(node.strip(), name, predicate)
    if not isinstance(node, dict):
        raise _invalid(f"Not a filter: {node!r}. {_HINT}")
    if len(node) != 1:
        raise _invalid(
            f"A filter mapping needs exactly one key, got {', '.join(map(str, node))}. "
            "Wrap several conditions in and: / or:."
        )
    ((key, value),) = node.items()

    if key in ("and", "or", "not"):
        if not isinstance(value, list) or not value:
            raise _invalid(f"`{key}:` needs a non-empty list of filters.")
        inner_negated = negated != (key == "not")
        inner: Optional[List[Leaf]] = None if leaves is None else []
        parts = [_compile(part, compare, extra, inner, inner_negated) for part in value]
        def group(item, index) -> bool:
            matches = (p(item, index) for p in parts)
            if key == "and":
                return all(matches)
            return any(matches) if key == "or" else not any(matches)

        if leaves is not None and inner is not None:
            leaves.extend(found._replace(groups=((group, negated),) + found.groups) for found in inner)
        return group

    if key == "hasChild":
        inner = _compile(value, compare, extra)
        return leaf(
            f"hasChild: {value}",
            None,
            lambda item, index: any(inner(child, index) for child in index.children.get(str(item.uid), ())),
        )

    if key == "hasParent":
        inner = _compile(value, compare, extra)
        # Links to unknown UIDs are skipped, not an error.
        return leaf(
            f"hasParent: {value}",
            None,
            lambda item, index: any(
                inner(index.items[str(uid)], index) for uid in item.links if str(uid) in index.items
            ),
        )

    raise _invalid(f"Unknown key `{key}:`. Use and, or, not, hasChild or hasParent.")


def _cell(item, name: str, default_columns: bool) -> str:
    value = _value(item, name)
    if name == "header" and default_columns and not value:
        value = _text(item.text)
    if value is None:
        return ""
    text = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
    return text[:_MAX_CELL]


def compile_filter(query: str) -> Tuple[Predicate, Optional[List[str]], Optional[List[Operation]]]:
    """The cell's predicate, its `order:` columns (after UID) and its `edit:` operations.

    Columns and operations are None when the cell has no `order:` / `edit:`.
    """
    try:
        node = load_cell(query) if query.strip() else None
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark else ""
        problem = getattr(exc, "problem", None) or str(exc)
        raise _invalid(f"Invalid YAML{where}: {problem}") from None
    if node is None:
        raise _invalid("Filter is empty.")
    if isinstance(node, dict) and "filters" in node and set(node) <= {"filters", "order", "edit"}:
        order = node.get("order", [])
        if not isinstance(order, list) or not all(isinstance(name, str) for name in order):
            raise _invalid("`order:` must be a list of attribute names, e.g. order: [status, header].")
        columns = [name for name in order if name != "uid"] if "order" in node else None
        edit = compile_edit(node["edit"]) if "edit" in node else None
        return _compile(node["filters"]), columns, edit
    return _compile(node), None, None


def index_tree(tree) -> Tuple[List[object], _Index]:
    """Every item of a loaded tree in GET /tree order (Doorstop's Item.__lt__: level, then UID;
    inactive items included), and the lookup filters evaluate against."""
    ordered = [item for document in tree for item in sorted(document)]
    children: Dict[str, List[object]] = defaultdict(list)
    for item in ordered:
        for uid in item.links:
            children[str(uid)].append(item)
    return ordered, _Index({str(item.uid): item for item in ordered}, children)


@router.post("/filter", response_model=FilterResponse)
async def filter_items(body: FilterRequest, tree=Depends(get_tree_for_reading)) -> FilterResponse:
    predicate, columns, edit = compile_filter(body.query)
    default_columns = columns is None
    columns = DEFAULT_COLUMNS if columns is None else columns
    load_items(tree)
    ordered, index = index_tree(tree)

    return FilterResponse(
        columns=columns,
        items=[
            FilterItem(
                uid=str(item.uid),
                documentPrefix=str(item.document.prefix),
                level=str(item.level),
                header=str(item.header) if item.header else None,
                text=str(item.text) if item.text else None,
                path=item.path,
                values=[_cell(item, name, default_columns) for name in columns],
            )
            for item in ordered
            if predicate(item, index)
        ],
        editable=edit is not None,
    )


@router.get("/filter/vocabulary", response_model=FilterVocabulary)
async def filter_vocabulary(
    request: Request, tree=Depends(get_tree_for_reading)
) -> FilterVocabulary:
    """Custom attribute names and their values, for autocomplete in filter cells (FR-016)."""
    state = request.app.state
    cached = state.filter_vocabulary
    if cached and cached[0] == state.tree_version:
        return cached[1]
    load_items(tree)
    values: Dict[str, set] = {}
    for document in tree:
        for item in document:
            for name, value in item.data.items():
                if name in _STANDARD or is_protected_field(item, name):
                    continue
                # A dict-valued attribute is still a name to suggest, without values; a list
                # suggests its entries (appendEntry / removeEntry, spec 036 FR-017).
                found = values.setdefault(name, set())
                for entry in value if isinstance(value, list) else [value]:
                    if isinstance(entry, (str, int, float, bool)) and str(entry) != "":
                        found.add(str(entry))
    response = FilterVocabulary(
        attributes={
            name: sorted(found)[:_MAX_SUGGESTED_VALUES] for name, found in sorted(values.items())
        }
    )
    state.filter_vocabulary = (state.tree_version, response)
    return response
