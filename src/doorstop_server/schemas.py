from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: Literal["ok"]
    projectRoot: str


class CreateDocumentRequest(BaseModel):
    prefix: str
    path: str
    parentPrefix: Optional[str] = None
    itemFormat: Optional[Literal["yaml", "markdown"]] = None
    digits: Optional[int] = None
    separator: Optional[str] = None


class DocumentResponse(BaseModel):
    prefix: str
    path: str


class AddItemRequest(BaseModel):
    level: Optional[str] = None
    # UID of an item of the same document to insert after (spec 019): the new
    # level is derived from it by Doorstop's own append rule. Exclusive with level.
    after: Optional[str] = None
    # Insert before the document's current first item (spec 019): the new item
    # takes that item's level and Doorstop shifts it and its followers down.
    # Exclusive with after and level.
    first: Optional[bool] = None
    header: Optional[str] = None
    text: Optional[str] = None


class UpdateItemRequest(BaseModel):
    """Partial update of an item's editable prose (spec 019). At least one field."""

    header: Optional[str] = None
    text: Optional[str] = None
    # Extended header attributes (spec 030); protected names are rejected by the route.
    fields: Optional[Dict[str, str]] = None


class ItemResponse(BaseModel):
    uid: str
    path: str
    level: str


class ReviewClearRequest(BaseModel):
    scope: Literal["item", "document", "all"]
    target: Optional[str] = None
    parents: Optional[List[str]] = None


class LinkRequest(BaseModel):
    parentUid: str


class LinkResponse(BaseModel):
    child: str
    parent: str


class ReorderRequest(BaseModel):
    mode: Literal["auto", "manual"]


class ReorderResponse(BaseModel):
    prefix: str
    mode: Literal["auto", "manual"]


class ReorderIndexResponse(BaseModel):
    prefix: str
    indexPath: str


class ImportRequest(BaseModel):
    sourcePath: str


class ExportRequest(BaseModel):
    format: Literal["yaml", "csv", "tsv", "xlsx"]
    destinationPath: str


class ExportResponse(BaseModel):
    path: str


class PublishRequest(BaseModel):
    format: Literal["markdown", "html", "latex"]
    destinationPath: str
    # Name of a template in the document's ``template`` folder (spec 020 US3).
    template: Optional[str] = None
    # Borrow another document's ``template`` folder for the duration of the
    # request when this document has none (spec 024 US1).
    sharedTemplate: bool = False
    # False = Doorstop's --no-child-links.
    childLinks: bool = True


class PublishResponse(BaseModel):
    path: str


class LinkInfo(BaseModel):
    uid: str
    suspect: bool


class ItemNode(BaseModel):
    uid: str
    path: str
    level: str
    header: Optional[str] = None
    text: Optional[str] = None
    ref: Optional[str] = None
    active: bool
    normative: bool
    derived: bool
    reviewed: bool
    cleared: bool
    links: List[LinkInfo]
    # Only the attributes requested with GET /tree?fields=... that the item has (spec 030).
    fields: Optional[Dict[str, str]] = None


class DocumentNode(BaseModel):
    prefix: str
    markerPath: str
    parentPrefix: Optional[str] = None
    digits: Optional[int] = None
    separator: Optional[str] = None
    itemFormat: Optional[str] = None
    items: List[ItemNode]


class SkippedDocument(BaseModel):
    prefix: str
    markerPath: str


class TreeResponse(BaseModel):
    documents: List[DocumentNode]
    skippedDocuments: List[SkippedDocument] = []


class SkipDocumentRequest(BaseModel):
    markerPath: str
    skip: bool


class SkipDocumentResponse(BaseModel):
    markerPath: str
    skipped: bool
    affected: List[str] = []


FieldAnchor = Literal[
    "document", "level", "text", "reviewed", "links", "link_entry", "derived", "ref"
]


class ValidationIssue(BaseModel):
    """One problem Doorstop reports, classified and anchored.

    ``uids`` carries the fan-out: a problem naming several items (a duplicate
    level, say) is ONE record listing them all, not one record each.
    """

    severity: Literal["error", "warning", "info"]
    check: str
    message: str
    documentPrefix: str
    uids: List[str]
    relatedUid: Optional[str] = None
    field: Optional[FieldAnchor] = None


class ValidationResponse(BaseModel):
    issues: List[ValidationIssue]


class FilterRequest(BaseModel):
    query: str


class FilterItem(BaseModel):
    uid: str
    documentPrefix: str
    level: str
    header: Optional[str] = None
    text: Optional[str] = None
    path: str
    # One display value per FilterResponse.columns entry, already formatted.
    values: List[str]


class FilterResponse(BaseModel):
    # Table columns after UID: the cell's `order:` or the default columns.
    columns: List[str]
    items: List[FilterItem]
    # The cell has a valid `edit:` section (spec 036): the table offers "Apply to selected".
    editable: bool = False


class FilterVocabulary(BaseModel):
    # Custom attribute name -> its distinct scalar values (filter autocomplete, spec 022 FR-016).
    attributes: Dict[str, List[str]]


class BatchRequest(BaseModel):
    # The filter cell text as it was run; its `edit:` section is applied (spec 036).
    query: str
    uids: List[str]
    # Report what would happen without writing (confirmation counts, FR-010).
    dryRun: bool = False


class BatchItemResult(BaseModel):
    # The ticked item; for generateChildren the parent.
    uid: str
    status: Literal["changed", "created", "overwritten", "skipped", "failed"]
    reason: Optional[str] = None
    # generateChildren: the child's UID.
    created: Optional[str] = None


class BatchResponse(BaseModel):
    results: List[BatchItemResult]
    # The edit's operations in words ("set testrun"), for the confirmation (FR-010).
    operations: List[str]


class MatrixRequest(BaseModel):
    # The matrix cell text (spec 038, contracts/matrix-cell.md).
    query: str
    # doorstop.matrix.presets: name -> cell sections; the cell picks one with `preset:`.
    presets: Dict[str, Any] = {}


class MatrixError(BaseModel):
    message: str
    # 1-based line within the cell; None when the error has no place (e.g. comes from a preset).
    line: Optional[int] = None


class MatrixCheckResponse(BaseModel):
    errors: List[MatrixError]


class MatrixColumn(BaseModel):
    sha: str
    label: str
    date: str


class MatrixCell(BaseModel):
    state: Literal["absent", "empty", "valid", "invalid"]
    value: str = ""
    causes: List[str] = []


class MatrixRow(BaseModel):
    uid: str
    # The same item's file in the working copy (the UID link opens it).
    path: str
    text: str
    cells: List[MatrixCell]


class MatrixHeader(BaseModel):
    at: str
    axes: List[str]
    rowCount: int
    columnCount: int
    evaluatedAt: str


class MatrixResponse(BaseModel):
    header: Optional[MatrixHeader] = None
    columns: List[MatrixColumn] = []
    rows: List[MatrixRow] = []
    editable: bool = False
    errors: List[MatrixError] = []
