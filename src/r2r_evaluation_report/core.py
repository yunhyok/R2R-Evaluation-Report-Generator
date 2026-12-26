"""Dependency-light parsing, preflight, and evaluation for R2R datasets.

This module intentionally keeps data parsing separate from the Qt user interface and
workbook writer.  It is consequently also the authoritative place for the fixed
26 x 38 input contract.
"""

from __future__ import annotations

import csv
import hashlib
import math
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import cached_property
from pathlib import Path
from statistics import fmean
from typing import Any, Literal

import numpy as np
from openpyxl import load_workbook

DatasetKind = Literal["measurement", "prediction", "label"]
Coordinate = tuple[int, int]
RecordKey = tuple[str, int, int]
GRID_ROWS = 26
GRID_NODES = 38
GRID_SIZE = GRID_ROWS * GRID_NODES
TARGET_CLASSES = ("Normal", "Open", "Short")


@dataclass(frozen=True)
class Grid:
    """Printed array geometry.  Every sample must supply exactly ``rows * nodes`` devices."""

    rows: int = GRID_ROWS
    nodes: int = GRID_NODES

    def __post_init__(self) -> None:
        if self.rows < 1 or self.nodes < 1:
            raise ValueError("grid rows and nodes must be positive integers")

    @property
    def size(self) -> int:
        return self.rows * self.nodes

    def contains(self, row: int, node: int) -> bool:
        return 1 <= row <= self.rows and 1 <= node <= self.nodes


DEFAULT_GRID = Grid()


class DataContractError(ValueError):
    """Raised when an input source does not satisfy the R2R data contract."""


def _normalise(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value)).casefold()
    # Text without an ASCII letter or digit (e.g. Korean labels and sample names) keeps
    # its own letters: an empty key would make all such labels one and the same.
    return re.sub(r"[^a-z0-9]+", "", text) or re.sub(r"[\W_]+", "", text)


_NAME_ALIASES = ("name", "sample name", "sample", "device name", "id")
_ROW_ALIASES = ("row", "r")
_NODE_ALIASES = ("node", "column", "col", "n")
_STATUS_ALIASES = ("status", "measurement status", "result", "measurement result")
_PREDICTION_ALIASES = ("prediction", "predicted class", "predicted", "pred", "class")
# Generic label sources: ImageMarker CSV exports ``label``; Printed-Device-AI-Inspector
# exports ``verdict``.  Measurement/prediction spellings remain accepted.
_LABEL_ALIASES = ("label", "verdict", *_STATUS_ALIASES, *_PREDICTION_ALIASES)
_HEADERS: dict[DatasetKind, dict[str, tuple[str, ...]]] = {
    "measurement": {
        "name": _NAME_ALIASES,
        "row": _ROW_ALIASES,
        "node": _NODE_ALIASES,
        "status": _STATUS_ALIASES,
    },
    "prediction": {
        "name": _NAME_ALIASES,
        "row": _ROW_ALIASES,
        "node": _NODE_ALIASES,
        "prediction": _PREDICTION_ALIASES,
    },
    "label": {
        "name": _NAME_ALIASES,
        "row": _ROW_ALIASES,
        "node": _NODE_ALIASES,
        "label": _LABEL_ALIASES,
    },
}
_VALUE_FIELD: dict[DatasetKind, str] = {
    "measurement": "status",
    "prediction": "prediction",
    "label": "label",
}
MISSING_LABEL = "(missing)"
"""Reserved label for a device whose source has no usable verdict (e.g. a failed LLM call).

It belongs to every scheme, is dropped from every comparison (counted as excluded)
and is drawn as 'Missing' on the maps, so one failed task never disqualifies a
whole 26 x 38 array.
"""
_NO_VERDICT_VALUES = frozenset(
    {
        "",
        "none",
        "null",
        "nan",
        "failed",
        "retryablefailed",
        "terminalfailed",
        "interrupted",
        "unknownoutcome",
        "skipped",
        "cancelled",
        "pending",
        "running",
        "error",
        "timeout",
    }
)
IMAGE_PATH_HEADER = "image_path"
_IMAGE_PATH_KEY = "imagepath"  # ``_normalise(IMAGE_PATH_HEADER)``
_IMAGE_NAME_PATTERN = re.compile(r"^(?P<name>.+)_rgb_(?P<row>\d+)_(?P<node>\d+)\.png$", re.I)
_OPTIONAL_HEADERS = {
    "confidence": ("confidence", "confidence score", "score", "probability"),
    "review_required": ("review required", "review_required", "review", "requires review"),
    "prob_Normal": ("prob normal", "prob_normal", "normal probability", "p normal"),
    "prob_Open": ("prob open", "prob_open", "open probability", "p open"),
    "prob_Short": ("prob short", "prob_short", "short probability", "p short"),
    "provenance": ("provenance", "origin", "traceability"),
    "source": ("source", "source file", "input source"),
}
_PROB_PREFIX = "prob_"
_PROB_HEADER = re.compile(r"^prob[\s_]+(?P<class>.+)$", re.I)
_LEGACY_PROB_CLASSES = frozenset({"normal", "open", "short"})


def probability_columns(headers: Iterable[object]) -> dict[str, str]:
    """``class name -> header`` for every ``prob_<class>`` column, in header order.

    R2R-Machine-Learning writes one such column per trained class, so the set of
    class names identifies the label scheme the model was trained on
    (``prob_Normal/prob_Open/prob_Short`` for the electrical schemes,
    ``prob_Good/prob_Bad/prob_Open`` for the visual-inspection scheme) even when
    the ``prediction`` column happens to use only some of the classes.
    """
    found: dict[str, str] = {}
    for header in headers:
        if header is None:
            continue
        text = str(header).strip()
        match = _PROB_HEADER.match(text)
        if match:
            found.setdefault(match.group("class").strip(), text)
    return found


def prediction_classes(headers: Iterable[object]) -> tuple[str, ...]:
    """Class names of an R2R-Machine-Learning export's ``prob_<class>`` columns (may be empty)."""
    return tuple(probability_columns(headers))


_SWEEP_HEADER = re.compile(r"^I_(?P<voltage>[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)V$", re.I)


def sweep_columns(headers: Iterable[object]) -> tuple[tuple[str, float], ...]:
    """``(header key, gate voltage)`` for the current-sweep columns of a converter export.

    R2R-TXT-Converter writes one current column per gate voltage: the
    ``_merged.csv`` / dataAnalyzerV4 layout names it by the voltage itself
    (``-20.00000``), the ``_raw.csv`` layout as ``I_<voltage>V``.  The columns count
    as a sweep only as a set of two or more with a strictly monotonic voltage
    axis; a lone numeric header or a non-monotonic axis is not a sweep and is
    ignored.  The returned key is the header spelling used for row lookups.
    """
    found: list[tuple[str, float]] = []
    for header in headers:
        if header is None or isinstance(header, bool):
            continue
        if isinstance(header, int | float):
            voltage = float(header)
        else:
            text = str(header).strip()
            match = _SWEEP_HEADER.match(text)
            try:
                voltage = float(match.group("voltage") if match else text)
            except ValueError:
                continue
        if math.isfinite(voltage):
            found.append((str(header), voltage))
    if len(found) < 2:
        return ()
    steps = [right - left for (_h, left), (_k, right) in zip(found, found[1:], strict=False)]
    if not (all(step > 0 for step in steps) or all(step < 0 for step in steps)):
        return ()
    return tuple(found)


def _sweep_value(value: Any) -> float:
    """One current cell as a float; anything unreadable is NaN (never an error)."""
    if value is None or isinstance(value, bool):
        return math.nan
    try:
        number = float(str(value).strip()) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        return math.nan
    return number if math.isfinite(number) else math.nan


@dataclass(frozen=True, eq=False)
class SweepTable:
    """Measured current sweeps of one worksheet, aligned with ``R2RRecord.sweep_index``.

    ``currents`` is a ``(records, points)`` float32 array; a cell that was blank
    or not numeric in the source is NaN.  The table is shared by every sample
    sheet split from the worksheet, so a record reaches its trace through
    ``table.trace(record.sweep_index)``.
    """

    voltages: tuple[float, ...]
    currents: Any
    headers: tuple[str, ...]

    @property
    def points(self) -> int:
        return len(self.voltages)

    def trace(self, index: int | None) -> Any | None:
        """The float32 trace of one record, or ``None`` for a record without a sweep."""
        if index is None or not 0 <= index < len(self.currents):
            return None
        return self.currents[index]

    def same_data(self, other: SweepTable) -> bool:
        """True when both tables carry the same axis and the same currents (NaN-equal)."""
        return self.voltages == other.voltages and np.array_equal(
            self.currents, other.currents, equal_nan=True
        )


def _sweep_table(
    sweep_headers: Sequence[tuple[str, float]], rows: list[list[float]] | None
) -> SweepTable | None:
    if not sweep_headers or rows is None:
        return None
    currents = np.asarray(rows, dtype=np.float32).reshape(len(rows), len(sweep_headers))
    return SweepTable(
        tuple(voltage for _key, voltage in sweep_headers),
        currents,
        tuple(key for key, _voltage in sweep_headers),
    )


_DEFAULT_STATUS_RULES = {
    "pass": "Normal",
    "noactive": "Normal",
    "none": "Normal",
    "open": "Open",
    "short": "Short",
    "nogateeffect": "Exclude",
}
_DEFAULT_BINARY_STATUS_RULES = {
    "pass": "Pass",
    "noactive": "Fail",
    "none": "Fail",
    "open": "Fail",
    "short": "Fail",
    "nogateeffect": "Fail",
}
_DEFAULT_EXPANDED_NORMAL_STATUS_RULES = {
    "pass": "Normal",
    "noactive": "Normal",
    "none": "Normal",
    "open": "Open",
    "short": "Short",
    "nogateeffect": "Normal",
}
_PREDICTION_CLASSES = {_normalise(label): label for label in TARGET_CLASSES}


@dataclass(frozen=True)
class SourceMetadata:
    path: str
    sha256: str
    size: int
    mtime_ns: int
    encoding: str | None = None
    worksheet: str | None = None


@dataclass(frozen=True)
class WorksheetInfo:
    title: str
    header_row: int
    headers: tuple[str, ...]


@dataclass(frozen=True)
class R2RRecord:
    name: str
    row: int
    node: int
    value: str
    confidence: float | None = None
    review_required: bool | None = None
    prob_normal: float | None = None
    prob_open: float | None = None
    prob_short: float | None = None
    provenance: str | None = None
    source: str | None = None
    input_row: int | None = None
    occurrence: int = 0
    """0-based repeat index when the same Name re-uses coordinates within one worksheet."""
    class_probabilities: tuple[tuple[str, float], ...] | None = None
    """``(class, probability)`` per ``prob_<class>`` column of the source, in column order.

    Set for every export that carries probability columns; the ``prob_normal`` /
    ``prob_open`` / ``prob_short`` fields above are filled only when those columns
    are exactly the Normal / Open / Short trio of the electrical ML schemes.
    """
    sweep_index: int | None = None
    """Row of this record in its worksheet's :class:`SweepTable` (``None``: no sweep columns)."""

    @property
    def coordinate(self) -> Coordinate:
        return (self.row, self.node)

    @property
    def key(self) -> RecordKey:
        return (_normalise(self.name), self.row, self.node)


@dataclass(frozen=True)
class ParsedSheet:
    kind: DatasetKind
    source: SourceMetadata
    records: tuple[R2RRecord, ...]
    header_map: Mapping[str, str]
    sample_name: str | None = None
    sweeps: SweepTable | None = field(default=None, compare=False, repr=False)
    """Measured current sweeps of the source worksheet (converter exports); else ``None``."""

    @property
    def title(self) -> str:
        return self.sample_name or self.source.worksheet or "CSV"

    @property
    def unique_coordinates(self) -> int:
        """Distinct coordinates present; less than the grid size for a partial block."""
        return len({record.coordinate for record in self.records})


@dataclass(frozen=True)
class ParsedDataset:
    kind: DatasetKind
    path: str
    sheets: tuple[ParsedSheet, ...]
    grid: Grid = DEFAULT_GRID

    @cached_property
    def raw_labels(self) -> tuple[str, ...]:
        """Distinct raw labels (case/spacing-insensitive) in first-seen spelling and order."""
        return tuple(self.canonical_map.values())

    @cached_property
    def canonical_map(self) -> dict[str, str]:
        """``_normalise(label)`` -> first-seen spelling (computed once; records are immutable)."""
        seen: dict[str, str] = {}
        for sheet in self.sheets:
            for record in sheet.records:
                key = _normalise(record.value)
                if key not in seen:
                    seen[key] = record.value
        return seen

    def canonical(self, raw: str) -> str:
        """First-seen spelling of ``raw`` so ``Pass``/``PASS``/``pass`` count as one label."""
        return self.canonical_map.get(_normalise(raw), raw)


@dataclass(frozen=True)
class SampleCandidate:
    """One ``(worksheet, Name, occurrence)`` block found in a source before selection.

    A merged converter CSV can repeat a sample Name (the same array measured
    twice, or two source sheets sharing a Name) and can carry incomplete arrays.
    Candidates let the operator decide which blocks become samples instead of
    the parser rejecting the whole file.
    """

    worksheet: str
    name: str
    occurrence: int
    first_row: int
    last_row: int
    row_count: int
    unique_coordinates: int
    grid_size: int
    label_counts: Mapping[str, int]
    content_digest: str = ""
    """SHA-1 of the sorted ``(row, node, label)`` triples: equal digests mean identical blocks."""

    @property
    def key(self) -> str:
        return f"{self.worksheet}::{self.name}::{self.occurrence}"

    @property
    def complete(self) -> bool:
        return self.unique_coordinates == self.grid_size

    @property
    def default_title(self) -> str:
        return self.name if self.occurrence == 0 else f"{self.name} #{self.occurrence + 1}"


def default_sample_selection(
    candidates: Iterable[SampleCandidate], *, include_partial: bool = False
) -> dict[str, str]:
    """Every complete candidate under its default title; partial blocks only when asked."""
    return {item.key: item.default_title for item in candidates if item.complete or include_partial}


def selection_needed(candidates: Iterable[SampleCandidate]) -> bool:
    """True when a Name repeats or any block is incomplete, i.e. the operator must choose."""
    seen: set[tuple[str, str]] = set()
    for item in candidates:
        if not item.complete:
            return True
        key = (item.worksheet, _normalise(item.name))
        if key in seen:
            return True
        seen.add(key)
    return False


@dataclass(frozen=True)
class MappingProposal:
    measurement_sheet: str
    prediction_sheet: str
    method: Literal["exact", "signature", "heuristic"]
    requires_confirmation: bool
    signature: tuple[str, ...] = ()


@dataclass(frozen=True)
class MappingAudit:
    proposals: tuple[MappingProposal, ...]
    unmatched_measurement_sheets: tuple[str, ...]
    unmatched_prediction_sheets: tuple[str, ...]
    prediction_only_sheets: tuple[str, ...]


@dataclass(frozen=True)
class JoinedRecord:
    measurement: R2RRecord | None
    prediction: R2RRecord | None
    sheet_name: str

    @property
    def key(self) -> RecordKey | None:
        item = self.measurement or self.prediction
        return item.key if item else None


@dataclass(frozen=True)
class ClassMetrics:
    label: str
    precision: float | None
    recall: float | None
    f1: float | None
    support: int
    specificity: float | None
    false_positive_rate: float | None
    false_negative_rate: float | None
    recall_ci95: tuple[float, float] | None


@dataclass(frozen=True)
class Metrics:
    labels: tuple[str, ...]
    matrix: tuple[tuple[int, ...], ...]
    accuracy: float | None
    accuracy_ci95: tuple[float, float] | None
    balanced_accuracy: float | None
    macro_f1: float | None
    weighted_f1: float | None
    per_class: tuple[ClassMetrics, ...]
    total: int


@dataclass(frozen=True)
class ConfidenceReviewStats:
    confidence_count: int
    confidence_mean: float | None
    review_required_count: int
    review_required_rate: float | None
    probability_count: int


@dataclass(frozen=True)
class YieldStats:
    """Operational pass yields from complete measurement/prediction record pairs."""

    total: int
    measurement_pass_count: int
    measurement_pass_rate: float | None
    measurement_pass_ci95: tuple[float, float] | None
    prediction_pass_count: int
    prediction_pass_rate: float | None
    prediction_pass_ci95: tuple[float, float] | None


@dataclass(frozen=True)
class SheetEvaluation:
    measurement_sheet: str
    prediction_sheet: str
    joined: tuple[JoinedRecord, ...]
    excluded: tuple[JoinedRecord, ...]
    raw_status_by_prediction: Mapping[str, Mapping[str, int]]
    mapped_three_class: Metrics | None
    operational_binary: Metrics | None
    confidence_review: ConfidenceReviewStats
    yield_stats: YieldStats | None = None
    expanded_normal: Metrics | None = None


@dataclass(frozen=True)
class StatusMappingProfile:
    three_class: Mapping[str, str]
    binary: Mapping[str, str]
    expanded_normal: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class EvaluationResult:
    blocked: bool
    unresolved_measurement_statuses: tuple[str, ...]
    unknown_predictions: tuple[str, ...]
    mappings: MappingAudit
    sheet_evaluations: tuple[SheetEvaluation, ...] = ()
    overall_three_class: Metrics | None = None
    overall_binary: Metrics | None = None
    measurement_sources: tuple[SourceMetadata, ...] = ()
    prediction_sources: tuple[SourceMetadata, ...] = ()
    status_mapping: StatusMappingProfile | None = None
    overall_yield: YieldStats | None = None
    mapping_errors: tuple[str, ...] = ()
    overall_expanded_normal: Metrics | None = None
    report_mode: Literal["comparison", "measurement", "prediction"] = "comparison"


def describe_dataset(dataset: ParsedDataset) -> EvaluationResult:
    """Retain one source's labels and coordinates without manufacturing comparisons."""
    if dataset.kind not in ("measurement", "prediction") or not dataset.sheets:
        raise DataContractError("a non-empty measurement or prediction dataset is required")
    unknown = tuple(
        sorted(
            {
                record.value
                for sheet in dataset.sheets
                for record in sheet.records
                if dataset.kind == "prediction"
                and _normalise(record.value) not in _PREDICTION_CLASSES
            }
        )
    )
    samples = []
    for sheet in dataset.sheets:
        joined = tuple(
            JoinedRecord(
                record if dataset.kind == "measurement" else None,
                record if dataset.kind == "prediction" else None,
                sheet.title,
            )
            for record in sheet.records
        )
        samples.append(
            SheetEvaluation(
                measurement_sheet=sheet.title if dataset.kind == "measurement" else "",
                prediction_sheet=sheet.title if dataset.kind == "prediction" else "",
                joined=joined,
                excluded=(),
                raw_status_by_prediction={},
                mapped_three_class=None,
                operational_binary=None,
                confidence_review=_confidence_stats(joined),
            )
        )
    sources = tuple(sheet.source for sheet in dataset.sheets)
    return EvaluationResult(
        blocked=bool(unknown),
        unresolved_measurement_statuses=(),
        unknown_predictions=unknown,
        mappings=MappingAudit((), (), (), ()),
        sheet_evaluations=tuple(samples),
        measurement_sources=sources if dataset.kind == "measurement" else (),
        prediction_sources=sources if dataset.kind == "prediction" else (),
        report_mode=dataset.kind,
    )


def _source_metadata(
    path: Path, *, encoding: str | None = None, worksheet: str | None = None
) -> SourceMetadata:
    stat = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return SourceMetadata(
        str(path),
        digest.hexdigest(),
        stat.st_size,
        stat.st_mtime_ns,
        encoding,
        worksheet,
    )


def _header_map(headers: Iterable[object], kind: DatasetKind) -> dict[str, str] | None:
    original = [str(h).strip() for h in headers if h is not None and str(h).strip()]
    lookup: dict[str, str] = {}
    for header in original:
        lookup.setdefault(_normalise(header), header)
    result: dict[str, str] = {}
    for field_name, aliases in _HEADERS[kind].items():
        found = next(
            (lookup[_normalise(alias)] for alias in aliases if _normalise(alias) in lookup), None
        )
        if not found:
            return None
        result[field_name] = found
    for field_name, aliases in _OPTIONAL_HEADERS.items():
        found = next(
            (lookup[_normalise(alias)] for alias in aliases if _normalise(alias) in lookup), None
        )
        if found:
            result[field_name] = found
    # Probability columns are kept per class in header order, whatever class set the
    # export carries (prob_Normal/prob_Open/prob_Short for an electrical model,
    # prob_Good/prob_Bad/prob_Open for the visual-label model).  Alias spellings of the
    # historical trio ("normal probability", "p open") stay recognised.
    probability: dict[str, str] = {
        f"{_PROB_PREFIX}{class_name}": header
        for class_name, header in probability_columns(original).items()
    }
    for key in ("prob_Normal", "prob_Open", "prob_Short"):
        header = result.pop(key, None)
        if header is not None and header not in probability.values():
            probability[key] = header
    result.update(probability)
    return result


def _infer_kind(headers: Iterable[object]) -> DatasetKind | None:
    matches = [kind for kind in ("measurement", "prediction") if _header_map(headers, kind)]
    return matches[0] if len(matches) == 1 else None


def _has_header(headers: Iterable[object], name: str) -> bool:
    return any(_normalise(header) == _normalise(name) for header in headers if header is not None)


def inspector_model_columns(headers: Iterable[object]) -> tuple[str, ...]:
    """Verdict columns of a Printed-Device-AI-Inspector export.

    The *matrix* CSV carries one ``provider:model_id`` column per model (plus
    ``... actual_model_id`` / ``... reason`` companions); the *long* CSV carries a
    single ``verdict`` column with ``provider``/``model_id`` rows.  The returned
    names are what :func:`parse_dataset` accepts as ``model_column``.
    """
    names = [str(header).strip() for header in headers if header is not None]
    if not any(_normalise(name) == _IMAGE_PATH_KEY for name in names):
        return ()
    if not any(_normalise(name) in {"verdict", "imagesha256", "agreement"} for name in names):
        return ()  # image_path alone (e.g. a slice manifest) is not an Inspector export
    if any(_normalise(name) == "verdict" for name in names):
        return ("verdict",)
    reserved = {_IMAGE_PATH_KEY, "imagesha256", "agreement"}
    return tuple(
        name
        for name in names
        if ":" in name
        and _normalise(name) not in reserved
        and not name.endswith(" actual_model_id")
        and not name.endswith(" reason")
    )


def _inspector_rows(
    headers: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    model_column: str | None,
    context: str,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Rewrite an Inspector export into ``Name/Row/Node/label`` rows.

    Identity comes from the image file name (``<prefix>_rgb_<row>_<node>.png``,
    the ImageMarker/Inspector slice contract).  For the long CSV every
    ``(provider, model_id)`` is a separate label source, so ``model_column`` must
    name one as ``provider:model_id``; for the matrix CSV it names the column.
    """
    candidates = inspector_model_columns(headers)
    if not candidates:
        raise DataContractError(f"{context}: no Inspector verdict column was found")
    if model_column is None:
        if len(candidates) == 1 and candidates[0] != "verdict":
            model_column = candidates[0]
        else:
            raise DataContractError(
                f"{context}: choose the Inspector model column; candidates: "
                + ", ".join(candidates)
            )
    image_header = next(h for h in headers if _normalise(h) == _IMAGE_PATH_KEY)
    long_format = candidates == ("verdict",)
    if long_format:
        provider_header = next((h for h in headers if _normalise(h) == "provider"), None)
        model_header = next((h for h in headers if _normalise(h) == "modelid"), None)
        status_header = next((h for h in headers if _normalise(h) == "status"), None)
        verdict_header = next(h for h in headers if _normalise(h) == "verdict")
        if not provider_header or not model_header:
            raise DataContractError(f"{context}: long export needs provider and model_id")
    elif model_column not in headers:
        raise DataContractError(f"{context}: model column {model_column!r} is not in the file")
    passthrough = [
        h
        for h in headers
        if _normalise(h) in {"imagesha256", "agreement", "reason", "confidence"}
        or h == f"{model_column} reason"
    ]
    out_headers = ["Name", "Row", "Node", "label", "image_path", *passthrough]
    out_rows: list[dict[str, Any]] = []
    for row in rows:
        image_path = str(row.get(image_header) or "").strip()
        if not image_path:
            continue
        if long_format:
            key = f"{row.get(provider_header, '')}:{row.get(model_header, '')}"
            if key != model_column:
                continue
            value = row.get(verdict_header)
            if status_header and _normalise(row.get(status_header)) not in {"", "succeeded"}:
                value = None
        else:
            value = row.get(model_column)
        # A task without a verdict (failed, skipped, unknown outcome) keeps its coordinate
        # under the reserved MISSING label so the array stays complete.
        if value is None or _normalise(value) in _NO_VERDICT_VALUES:
            value = MISSING_LABEL
        base = image_path.replace("\\", "/").rsplit("/", 1)[-1]
        match = _IMAGE_NAME_PATTERN.match(base)
        if not match:
            raise DataContractError(
                f"{context}: image file {base!r} does not follow <name>_rgb_<row>_<node>.png"
            )
        out_rows.append(
            {
                "Name": match.group("name"),
                "Row": int(match.group("row")),
                "Node": int(match.group("node")),
                "label": value,
                "image_path": image_path,
                **{h: row.get(h) for h in passthrough},
            }
        )
    return out_headers, out_rows


def discover_worksheets(
    path: str | Path, kind: DatasetKind | None = None
) -> tuple[WorksheetInfo, ...]:
    """Return all XLSX sheets containing a valid header row (first 50 rows).

    CSV has one virtual worksheet named ``CSV``.  Legacy ``.xls`` is rejected
    deliberately because openpyxl does not provide a reliable reader for it.
    """
    source = Path(path)
    suffix = source.suffix.casefold()
    if suffix == ".xls":
        raise DataContractError(".xls is unsupported; save the source as .xlsx or .csv")
    if suffix == ".csv":
        headers, _rows, _encoding = _read_csv(source)
        if _has_header(headers, IMAGE_PATH_HEADER) and inspector_model_columns(headers):
            return (WorksheetInfo("CSV", 1, tuple(headers)),)
        if (kind and not _header_map(headers, kind)) or (not kind and not _infer_kind(headers)):
            return ()
        return (WorksheetInfo("CSV", 1, tuple(headers)),)
    if suffix != ".xlsx":
        raise DataContractError("only .csv and .xlsx sources are supported")
    workbook = load_workbook(source, read_only=True, data_only=True)
    try:
        found: list[WorksheetInfo] = []
        for worksheet in workbook.worksheets:
            for row_number, row in enumerate(
                worksheet.iter_rows(min_row=1, max_row=50, values_only=True), start=1
            ):
                is_contract_header = _header_map(row, kind) if kind else _infer_kind(row)
                if not is_contract_header and kind == "label" and inspector_model_columns(row):
                    is_contract_header = True
                if is_contract_header:
                    found.append(
                        WorksheetInfo(
                            worksheet.title,
                            row_number,
                            tuple("" if value is None else str(value) for value in row),
                        )
                    )
                    break
        return tuple(found)
    finally:
        workbook.close()


def _read_csv(path: Path) -> tuple[list[str], list[dict[str, str]], str]:
    last_error: UnicodeDecodeError | None = None
    for encoding in ("utf-8-sig", "utf-8", "cp949"):
        try:
            with path.open("r", encoding=encoding, newline="") as handle:
                reader = csv.DictReader(handle)
                if not reader.fieldnames:
                    raise DataContractError("CSV has no header row")
                # Header matching strips the names, so the row keys must be stripped too.
                reader.fieldnames = [name.strip() for name in reader.fieldnames]
                return list(reader.fieldnames), list(reader), encoding
        except UnicodeDecodeError as error:
            last_error = error
    raise DataContractError(f"cannot decode CSV with UTF-8-SIG, UTF-8, or CP949: {last_error}")


def _int_coordinate(value: Any, field: str, context: str) -> int:
    if isinstance(value, bool):
        raise DataContractError(f"{context}: {field} must be an integer")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise DataContractError(f"{context}: {field} must be an integer, got {value!r}")
        return int(value)
    text = str(value).strip()
    if not re.fullmatch(r"[+-]?\d+", text):
        raise DataContractError(f"{context}: {field} must be an integer, got {value!r}")
    return int(text)


def _optional_float(value: Any, field: str, context: str) -> float | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise DataContractError(f"{context}: {field} must be numeric") from error
    if not math.isfinite(number):
        raise DataContractError(f"{context}: {field} must be finite")
    return number


def _optional_bool(value: Any, context: str) -> bool | None:
    if value is None or str(value).strip() == "":
        return None
    normal = _normalise(value)
    if normal in {"true", "yes", "y", "1"}:
        return True
    if normal in {"false", "no", "n", "0"}:
        return False
    raise DataContractError(f"{context}: review_required must be true/false")


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _class_probabilities(
    source_row: Mapping[str, Any],
    header_map: Mapping[str, str],
    prob_fields: Sequence[str],
    context: str,
) -> tuple[tuple[str, float], ...] | None:
    """Read every ``prob_<class>`` cell of one row; ``None`` when the row carries none.

    Whatever class set the export carries, the probabilities must be supplied
    together, lie in ``[0, 1]`` and (for two or more classes) sum to 1 within 1e-5 —
    the same contract the Normal/Open/Short trio always had.
    """
    if not prob_fields:
        return None
    values = [
        (
            field[len(_PROB_PREFIX) :],
            _optional_float(source_row.get(header_map[field]), field, context),
        )
        for field in prob_fields
    ]
    if all(value is None for _name, value in values):
        return None
    if any(value is None for _name, value in values):
        raise DataContractError(f"{context}: {', '.join(prob_fields)} must be supplied together")
    if any(not 0 <= value <= 1 for _name, value in values):
        raise DataContractError(f"{context}: probabilities must be in [0, 1]")
    if len(values) >= 2 and abs(sum(value for _name, value in values) - 1.0) > 1e-5:
        raise DataContractError(f"{context}: probabilities must sum to 1 within 1e-5")
    return tuple((name, float(value)) for name, value in values)  # type: ignore[arg-type]


def _parse_rows(
    rows: Iterable[tuple[int, Mapping[str, Any]]],
    header_map: Mapping[str, str],
    kind: DatasetKind,
    metadata: SourceMetadata,
    grid: Grid = DEFAULT_GRID,
    strict: bool = True,
    sweep_headers: Sequence[tuple[str, float]] = (),
    sweep_rows: list[list[float]] | None = None,
) -> tuple[R2RRecord, ...]:
    """Parse rows into records.

    ``strict`` (the historical contract) rejects a repeated coordinate and any Name
    without exactly ``grid.size`` unique coordinates.  With ``strict=False`` a
    repeated coordinate starts a new *occurrence* of that Name instead, and size
    checks are deferred to sample selection (:func:`inspect_samples`).

    With ``sweep_headers`` (see :func:`sweep_columns`) and a ``sweep_rows`` list,
    every record's current sweep is appended to the list (NaN for an unreadable
    cell) and the record's ``sweep_index`` points at it.
    """
    records: list[R2RRecord] = []
    seen_by_name: dict[str, set[Coordinate]] = defaultdict(set)
    occurrence_by_name: dict[str, int] = defaultdict(int)
    value_field = _VALUE_FIELD[kind]
    value_name = {"status": "Status", "prediction": "prediction", "label": "label"}[value_field]
    prob_fields = tuple(field for field in header_map if field.startswith(_PROB_PREFIX))
    legacy_trio = {
        _normalise(field[len(_PROB_PREFIX) :]) for field in prob_fields
    } == _LEGACY_PROB_CLASSES
    for row_number, source_row in rows:
        # Completely blank tail rows are not records; partially blank rows remain errors.
        if not any(value is not None and str(value).strip() for value in source_row.values()):
            continue
        context = f"{metadata.path} [{metadata.worksheet or 'CSV'}] row {row_number}"
        name = _as_text(source_row.get(header_map["name"]))
        value = _as_text(source_row.get(header_map[value_field]))
        if not name or not value:
            raise DataContractError(f"{context}: Name and {value_name} are required")
        row = _int_coordinate(source_row.get(header_map["row"]), "Row", context)
        node = _int_coordinate(source_row.get(header_map["node"]), "Node", context)
        if not grid.contains(row, node):
            raise DataContractError(
                f"{context}: coordinate ({row}, {node}) is outside "
                f"Row 1..{grid.rows} / Node 1..{grid.nodes}"
            )
        coordinate = (row, node)
        normalised_name = _normalise(name)
        if coordinate in seen_by_name[normalised_name]:
            if strict:
                raise DataContractError(
                    f"{context}: duplicate coordinate ({row}, {node}) for Name {name!r}"
                )
            occurrence_by_name[normalised_name] += 1
            seen_by_name[normalised_name] = set()
        seen_by_name[normalised_name].add(coordinate)
        confidence = (
            _optional_float(source_row.get(header_map.get("confidence")), "confidence", context)
            if "confidence" in header_map
            else None
        )
        if confidence is not None and not 0 <= confidence <= 1:
            raise DataContractError(f"{context}: confidence must be in [0, 1]")
        class_probabilities = _class_probabilities(source_row, header_map, prob_fields, context)
        probabilities: tuple[float | None, float | None, float | None] = (None, None, None)
        if class_probabilities is not None and legacy_trio:
            by_class = {_normalise(name): value for name, value in class_probabilities}
            probabilities = (by_class["normal"], by_class["open"], by_class["short"])
        sweep_index: int | None = None
        if sweep_headers and sweep_rows is not None:
            sweep_index = len(sweep_rows)
            sweep_rows.append([_sweep_value(source_row.get(key)) for key, _v in sweep_headers])
        records.append(
            R2RRecord(
                name,
                row,
                node,
                value,
                confidence,
                _optional_bool(source_row.get(header_map["review_required"]), context)
                if "review_required" in header_map
                else None,
                *probabilities,
                _as_text(source_row.get(header_map["provenance"]))
                if "provenance" in header_map
                else None,
                _as_text(source_row.get(header_map["source"])) if "source" in header_map else None,
                row_number,
                occurrence_by_name[normalised_name],
                class_probabilities,
                sweep_index=sweep_index,
            )
        )
    if not seen_by_name:
        location = f"{metadata.path} [{metadata.worksheet or 'CSV'}]"
        raise DataContractError(
            f"{location}: expected at least one Name with exactly {grid.size} unique coordinates"
        )
    if not strict:
        return tuple(records)
    for normalised_name, coordinates in seen_by_name.items():
        if len(coordinates) != grid.size:
            missing = grid.size - len(coordinates)
            location = f"{metadata.path} [{metadata.worksheet or 'CSV'}]"
            raise DataContractError(
                f"{location}: Name {normalised_name!r} expected exactly {grid.size} "
                f"unique coordinates; found {len(coordinates)} ({missing:+d} vs expected)"
            )
    return tuple(records)


def _blocks(
    records: Iterable[R2RRecord],
) -> dict[tuple[str, int], list[R2RRecord]]:
    """Group records by ``(normalised Name, occurrence)`` in first-seen order."""
    grouped: dict[tuple[str, int], list[R2RRecord]] = defaultdict(list)
    for record in records:
        grouped[(_normalise(record.name), record.occurrence)].append(record)
    return grouped


def _candidates(
    metadata: SourceMetadata, records: Iterable[R2RRecord], grid: Grid
) -> tuple[SampleCandidate, ...]:
    result: list[SampleCandidate] = []
    for (_key, occurrence), group in _blocks(records).items():
        rows = [item.input_row for item in group if item.input_row is not None]
        result.append(
            SampleCandidate(
                metadata.worksheet or "CSV",
                group[0].name,
                occurrence,
                min(rows) if rows else 0,
                max(rows) if rows else 0,
                len(group),
                len({item.coordinate for item in group}),
                grid.size,
                dict(Counter(item.value for item in group)),
                hashlib.sha1(
                    repr(sorted((item.row, item.node, item.value) for item in group)).encode()
                ).hexdigest()[:12],
            )
        )
    return tuple(result)


def _sample_sheets(
    kind: DatasetKind,
    metadata: SourceMetadata,
    records: tuple[R2RRecord, ...],
    header_map: Mapping[str, str],
    grid: Grid = DEFAULT_GRID,
    samples: Mapping[str, str] | None = None,
    allow_partial: bool = False,
    sweeps: SweepTable | None = None,
) -> tuple[ParsedSheet, ...]:
    """Split a worksheet into sample units.

    Without ``samples`` every ``(Name, occurrence)`` block becomes a sheet titled by
    its Name (the strict parser guarantees one complete block per Name).  With
    ``samples`` (candidate key -> title) only the chosen blocks are kept and titles
    must be unique; a chosen block must be complete unless ``allow_partial`` lets a
    block with fewer coordinates than the grid stand as a partial sample.
    """
    sheets: list[ParsedSheet] = []
    worksheet = metadata.worksheet or "CSV"
    seen_titles: dict[str, str] = {}
    for (_key, occurrence), group in _blocks(records).items():
        name = group[0].name
        if samples is None:
            title = name
        else:
            title = samples.get(f"{worksheet}::{name}::{occurrence}")
            if title is None:
                continue
            title = title.strip() or name
            unique = len({item.coordinate for item in group})
            if unique != grid.size and not allow_partial:
                raise DataContractError(
                    f"{metadata.path} [{worksheet}]: selected block {name!r} #{occurrence + 1} "
                    f"has {unique} unique coordinates; exactly {grid.size} are required "
                    "(enable partial blocks to include it)"
                )
            previous = seen_titles.get(_normalise(title))
            if previous is not None:
                raise DataContractError(
                    f"{metadata.path} [{worksheet}]: sample title {title!r} is used twice"
                )
            seen_titles[_normalise(title)] = title
        sheets.append(ParsedSheet(kind, metadata, tuple(group), header_map, title, sweeps))
    return tuple(sheets)


def _ensure_unique_samples(sheets: Sequence[ParsedSheet]) -> None:
    """Reject a sample Name repeated in separate source worksheets."""
    source_by_name: dict[str, str | None] = {}
    for sheet in sheets:
        normalised_name = _normalise(sheet.title)
        previous_worksheet = source_by_name.get(normalised_name)
        if previous_worksheet is not None and previous_worksheet != sheet.source.worksheet:
            raise DataContractError(
                f"duplicate equivalent Name {sheet.title!r} across worksheets "
                f"{previous_worksheet!r} and {sheet.source.worksheet!r}"
            )
        source_by_name[normalised_name] = sheet.source.worksheet


def parse_dataset(
    path: str | Path,
    kind: DatasetKind,
    worksheets: str | Sequence[str] | None = None,
    *,
    grid: Grid = DEFAULT_GRID,
    model_column: str | None = None,
    samples: Mapping[str, str] | None = None,
    allow_partial: bool = False,
) -> ParsedDataset:
    """Parse every selected contract-bearing worksheet into immutable records.

    ``kind="label"`` accepts any of the measurement/prediction value headers plus
    ImageMarker ``label`` and Inspector ``verdict`` columns, and additionally reads
    Inspector ``image_path`` exports (``model_column`` selects the model).  ``grid``
    sets the per-sample geometry; the default is the 26 x 38 contract.

    ``samples`` (candidate key -> sample title, see :func:`inspect_samples`) turns on
    lenient parsing: repeated Names and incomplete blocks no longer reject the file;
    only the listed complete blocks become samples.  Without it the historical
    strict contract applies.  ``allow_partial`` (with ``samples``) additionally
    accepts a chosen block that covers only part of the grid: its records are kept
    as they are, the missing coordinates simply have no value in that sample, and
    every comparison scores only the coordinates present on both sides.
    """
    return _parse(
        path,
        kind,
        worksheets,
        grid,
        model_column,
        samples,
        inspect=False,
        allow_partial=allow_partial,
    )


def inspect_samples(
    path: str | Path,
    kind: DatasetKind,
    worksheets: str | Sequence[str] | None = None,
    *,
    grid: Grid = DEFAULT_GRID,
    model_column: str | None = None,
) -> tuple[SampleCandidate, ...]:
    """List every ``(worksheet, Name, occurrence)`` block with its completeness."""
    return _parse(path, kind, worksheets, grid, model_column, None, inspect=True)


def _parse(
    path: str | Path,
    kind: DatasetKind,
    worksheets: str | Sequence[str] | None,
    grid: Grid,
    model_column: str | None,
    samples: Mapping[str, str] | None,
    *,
    inspect: bool,
    allow_partial: bool = False,
) -> Any:
    strict = samples is None and not inspect
    found: list[SampleCandidate] = []
    source = Path(path)
    suffix = source.suffix.casefold()
    if suffix == ".xls":
        raise DataContractError(".xls is unsupported; save the source as .xlsx or .csv")
    if suffix == ".csv":
        if worksheets not in (None, "CSV", ("CSV",)):
            raise DataContractError("CSV exposes only the virtual worksheet 'CSV'")
        headers, rows, encoding = _read_csv(source)
        if _has_header(headers, IMAGE_PATH_HEADER) and not _header_map(headers, kind):
            if kind != "label":
                raise DataContractError(
                    f"{source}: Inspector image_path exports are read as kind='label'"
                )
            headers, rows = _inspector_rows(headers, rows, model_column, str(source))
        header_map = _header_map(headers, kind)
        if not header_map:
            raise DataContractError(f"CSV is missing required {kind} headers")
        metadata = _source_metadata(source, encoding=encoding, worksheet="CSV")
        sweep_headers = () if inspect else sweep_columns(headers)
        sweep_rows: list[list[float]] | None = [] if sweep_headers else None
        records = _parse_rows(
            enumerate(rows, start=2),
            header_map,
            kind,
            metadata,
            grid,
            strict,
            sweep_headers,
            sweep_rows,
        )
        if inspect:
            return _candidates(metadata, records, grid)
        parsed = _sample_sheets(
            kind,
            metadata,
            records,
            header_map,
            grid,
            samples,
            allow_partial,
            _sweep_table(sweep_headers, sweep_rows),
        )
        if not parsed:
            raise DataContractError(f"{source}: no sample block was selected")
        return ParsedDataset(kind, str(source), parsed, grid)
    if suffix != ".xlsx":
        raise DataContractError("only .csv and .xlsx sources are supported")
    candidates = discover_worksheets(source, kind)
    names = {worksheets} if isinstance(worksheets, str) else set(worksheets or ())
    selected = tuple(info for info in candidates if not names or info.title in names)
    if not names and kind == "label":
        # An Inspector .xlsx export carries the same verdicts on 'Matrix' (one row per
        # image) and 'Results' (one row per task): reading both would duplicate every
        # coordinate, so default to Matrix, then Results.
        inspector = [info for info in selected if inspector_model_columns(info.headers)]
        if inspector:
            preferred = sorted(
                inspector,
                key=lambda info: {"matrix": 0, "results": 1}.get(_normalise(info.title), 2),
            )
            selected = (preferred[0],)
    missing_names = names - {item.title for item in candidates}
    if missing_names:
        raise DataContractError(
            f"selected worksheet(s) have no valid {kind} header: {sorted(missing_names)}"
        )
    if not selected:
        raise DataContractError(f"no {kind} worksheets were discovered")
    workbook = load_workbook(source, read_only=True, data_only=True)
    try:
        parsed: list[ParsedSheet] = []
        base_metadata = _source_metadata(source)
        for info in selected:
            worksheet = workbook[info.title]
            header_values = next(
                worksheet.iter_rows(
                    min_row=info.header_row, max_row=info.header_row, values_only=True
                )
            )
            # Header matching strips the names, so the row keys must be stripped too.
            header_values = tuple(
                header.strip() if isinstance(header, str) else header for header in header_values
            )
            metadata = SourceMetadata(
                base_metadata.path,
                base_metadata.sha256,
                base_metadata.size,
                base_metadata.mtime_ns,
                worksheet=info.title,
            )
            rows: Iterable[tuple[int, Mapping[str, Any]]] = (
                (
                    row_number,
                    {
                        str(header): value
                        for header, value in zip(header_values, values, strict=False)
                        if header is not None
                    },
                )
                for row_number, values in enumerate(
                    worksheet.iter_rows(min_row=info.header_row + 1, values_only=True),
                    start=info.header_row + 1,
                )
            )
            header_map = _header_map(header_values, kind)
            if header_map is None and kind == "label" and inspector_model_columns(header_values):
                header_names = [str(h) for h in header_values if h is not None]
                inspector_headers, inspector_rows = _inspector_rows(
                    header_names,
                    [row for _number, row in rows],
                    model_column,
                    f"{source} [{info.title}]",
                )
                header_map = _header_map(inspector_headers, kind)
                rows = enumerate(inspector_rows, start=info.header_row + 1)
            assert header_map is not None
            sweep_headers = () if inspect else sweep_columns(header_values)
            sweep_rows: list[list[float]] | None = [] if sweep_headers else None
            records = _parse_rows(
                rows, header_map, kind, metadata, grid, strict, sweep_headers, sweep_rows
            )
            if inspect:
                found.extend(_candidates(metadata, records, grid))
                continue
            parsed.extend(
                _sample_sheets(
                    kind,
                    metadata,
                    records,
                    header_map,
                    grid,
                    samples,
                    allow_partial,
                    _sweep_table(sweep_headers, sweep_rows),
                )
            )
        if inspect:
            return tuple(found)
        if samples is None:
            _ensure_unique_samples(parsed)
        else:
            titles = [_normalise(sheet.title) for sheet in parsed]
            if len(titles) != len(set(titles)):
                raise DataContractError(f"{source}: sample titles must be unique across sheets")
            if not parsed:
                raise DataContractError(f"{source}: no sample block was selected")
        return ParsedDataset(kind, str(source), tuple(parsed), grid)
    finally:
        workbook.close()


def _sheet_name(value: ParsedSheet | str) -> str:
    return value.title if isinstance(value, ParsedSheet) else str(value)


def _signature(title: str) -> tuple[str, ...]:
    normal = unicodedata.normalize("NFKC", title).casefold()
    date = re.search(r"(?<!\d)(?:(20\d{2})|(\d{2}))(\d{2})(\d{2})(?!\d)", normal)
    # Underscores are word characters to the regex engine but are separators in
    # the real sample names (for example ``_7kgf_100_sam1``).  Use explicit
    # alphanumeric boundaries so CSV Name values and human-readable titles share
    # the same token contract.
    kg = re.search(r"(?<![a-z0-9])(\d+(?:\.\d+)?)\s*kgf?(?![a-z0-9])", normal)
    sam = re.search(r"(?<![a-z0-9])sam\s*[-_ ]?0*(\d+)(?!\d)", normal)
    values: list[str] = []
    if date:
        year = date.group(1)[2:] if date.group(1) else date.group(2)
        values.append(f"date:{year}{date.group(3)}{date.group(4)}")
    if kg:
        values.append(f"kg:{float(kg.group(1)):g}")
    if sam:
        values.append(f"sam:{int(sam.group(1))}")
    return tuple(values)


def _mapping_signature(sheet: ParsedSheet) -> tuple[str, ...]:
    return _signature(f"{sheet.title} {sheet.source.worksheet or ''}")


def _signature_matches(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    left_parts = dict(part.split(":", maxsplit=1) for part in left)
    right_parts = dict(part.split(":", maxsplit=1) for part in right)
    if not {"date", "sam"} <= left_parts.keys() & right_parts.keys():
        return False
    if left_parts["date"] != right_parts["date"] or left_parts["sam"] != right_parts["sam"]:
        return False
    return not (
        "kg" in left_parts and "kg" in right_parts and left_parts["kg"] != right_parts["kg"]
    )


def propose_mappings(
    measurement_sheets: Sequence[ParsedSheet], prediction_sheets: Sequence[ParsedSheet]
) -> MappingAudit:
    """Pair sheets deterministically; heuristic suggestions are never auto-approved."""
    remaining_measurements = list(measurement_sheets)
    remaining_predictions = list(prediction_sheets)
    proposals: list[MappingProposal] = []
    for measurement in tuple(remaining_measurements):
        matches = [
            prediction
            for prediction in remaining_predictions
            if _normalise(prediction.title) == _normalise(measurement.title)
        ]
        if len(matches) == 1:
            prediction = matches[0]
            proposals.append(MappingProposal(measurement.title, prediction.title, "exact", False))
            remaining_measurements.remove(measurement)
            remaining_predictions.remove(prediction)
    signature_candidates: list[tuple[ParsedSheet, ParsedSheet, tuple[str, ...]]] = []
    for measurement in tuple(remaining_measurements):
        signature = _mapping_signature(measurement)
        matches = [
            prediction
            for prediction in remaining_predictions
            if _signature_matches(signature, _mapping_signature(prediction))
        ]
        if len(matches) == 1:
            signature_candidates.append((measurement, matches[0], signature))
    prediction_candidate_counts = Counter(
        prediction.title for _measurement, prediction, _signature_value in signature_candidates
    )
    reserved_measurements: set[str] = set()
    reserved_predictions: set[str] = set()
    for measurement, prediction, signature in signature_candidates:
        # A candidate is only safe to present independently when the reverse side
        # is unique as well.  This prevents two checkboxes from reserving the same
        # prediction sample.
        if prediction_candidate_counts[prediction.title] == 1:
            proposals.append(
                MappingProposal(measurement.title, prediction.title, "signature", True, signature)
            )
            reserved_measurements.add(measurement.title)
            reserved_predictions.add(prediction.title)
    # A deterministic best-name candidate is useful UI guidance but is deliberately not an approval.
    heuristic_scores = sorted(
        (
            (
                SequenceMatcher(
                    None, _normalise(measurement.title), _normalise(prediction.title)
                ).ratio(),
                measurement,
                prediction,
            )
            for measurement in remaining_measurements
            if measurement.title not in reserved_measurements
            for prediction in remaining_predictions
            if prediction.title not in reserved_predictions
        ),
        key=lambda item: (
            -item[0],
            _normalise(item[1].title),
            _normalise(item[2].title),
        ),
    )
    for score, measurement, prediction in heuristic_scores:
        if score < 0.45:
            break
        if (
            measurement.title not in reserved_measurements
            and prediction.title not in reserved_predictions
        ):
            proposals.append(
                MappingProposal(measurement.title, prediction.title, "heuristic", True)
            )
            reserved_measurements.add(measurement.title)
            reserved_predictions.add(prediction.title)
    auto_approved_measurements = {
        item.measurement_sheet for item in proposals if not item.requires_confirmation
    }
    auto_approved_predictions = {
        item.prediction_sheet for item in proposals if not item.requires_confirmation
    }
    suggested_predictions = {item.prediction_sheet for item in proposals}
    return MappingAudit(
        tuple(proposals),
        tuple(
            item.title
            for item in measurement_sheets
            if item.title not in auto_approved_measurements
        ),
        tuple(
            item.title for item in prediction_sheets if item.title not in auto_approved_predictions
        ),
        tuple(item.title for item in prediction_sheets if item.title not in suggested_predictions),
    )


def preflight(measurements: ParsedDataset, predictions: ParsedDataset) -> MappingAudit:
    if measurements.kind != "measurement" or predictions.kind != "prediction":
        raise DataContractError("preflight requires a measurement dataset and a prediction dataset")
    return propose_mappings(measurements.sheets, predictions.sheets)


def join_records(measurement: ParsedSheet, prediction: ParsedSheet) -> tuple[JoinedRecord, ...]:
    # Sheet mapping already establishes sample identity.  The raw ``Name`` values
    # intentionally differ between measurement and prediction sources, so joining
    # on the full source key would turn every valid mapping into 1,976 one-sided
    # rows.  Coordinates are the canonical identity within an approved sample pair.
    measured = {record.coordinate: record for record in measurement.records}
    predicted = {record.coordinate: record for record in prediction.records}
    keys = sorted(set(measured) | set(predicted))
    return tuple(
        JoinedRecord(measured.get(key), predicted.get(key), measurement.title) for key in keys
    )


def _wilson(successes: int, total: int) -> tuple[float, float] | None:
    if total == 0:
        return None
    z = 1.959963984540054
    proportion = successes / total
    denominator = 1 + z * z / total
    centre = (proportion + z * z / (2 * total)) / denominator
    spread = (
        z * math.sqrt((proportion * (1 - proportion) + z * z / (4 * total)) / total) / denominator
    )
    return (max(0.0, centre - spread), min(1.0, centre + spread))


def _safe_divide(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _metrics(
    labels: Sequence[str],
    actual_predicted: Sequence[tuple[str, str]],
    *,
    strict_macro: bool = False,
) -> Metrics:
    labels = tuple(labels)
    index = {label: position for position, label in enumerate(labels)}
    cells = [[0 for _ in labels] for _ in labels]
    for actual, predicted in actual_predicted:
        cells[index[actual]][index[predicted]] += 1
    total = len(actual_predicted)
    correct = sum(cells[position][position] for position in range(len(labels)))
    class_metrics: list[ClassMetrics] = []
    f1s: list[float] = []
    weighted_numerator = 0.0
    recalls: list[float] = []
    supports: list[int] = []
    for position, label in enumerate(labels):
        tp = cells[position][position]
        fn = sum(cells[position]) - tp
        fp = sum(row[position] for row in cells) - tp
        tn = total - tp - fn - fp
        support = tp + fn
        precision = _safe_divide(tp, tp + fp)
        recall = _safe_divide(tp, support)
        f1 = None if support == 0 else _safe_divide(2 * tp, 2 * tp + fp + fn)
        specificity = _safe_divide(tn, tn + fp)
        class_metrics.append(
            ClassMetrics(
                label,
                precision,
                recall,
                f1,
                support,
                specificity,
                None if specificity is None else 1 - specificity,
                _safe_divide(fn, fn + tp),
                _wilson(tp, support),
            )
        )
        if recall is not None:
            recalls.append(recall)
        if f1 is not None:
            f1s.append(f1)
            weighted_numerator += f1 * support
        supports.append(support)
    macro = (
        None
        if strict_macro and any(support == 0 for support in supports)
        else (fmean(f1s) if f1s else None)
    )
    return Metrics(
        labels,
        tuple(tuple(row) for row in cells),
        _safe_divide(correct, total),
        _wilson(correct, total),
        fmean(recalls) if recalls else None,
        macro,
        weighted_numerator / total if total else None,
        tuple(class_metrics),
        total,
    )


def _raw_table(rows: Sequence[JoinedRecord]) -> dict[str, dict[str, int]]:
    table: dict[str, Counter[str]] = defaultdict(Counter)
    for joined in rows:
        if joined.measurement and joined.prediction:
            table[joined.measurement.value][joined.prediction.value] += 1
    return {
        status: dict(sorted(predictions.items())) for status, predictions in sorted(table.items())
    }


def _yield_stats(rows: Sequence[JoinedRecord]) -> YieldStats:
    """Calculate operational yields from rows eligible for evaluation."""
    eligible = [row for row in rows if row.measurement and row.prediction]
    measurement_passes = sum(
        _normalise(row.measurement.value) == "pass" for row in eligible if row.measurement
    )
    prediction_passes = sum(
        _normalise(row.prediction.value) == "normal" for row in eligible if row.prediction
    )
    total = len(eligible)
    return YieldStats(
        total,
        measurement_passes,
        _safe_divide(measurement_passes, total),
        _wilson(measurement_passes, total),
        prediction_passes,
        _safe_divide(prediction_passes, total),
        _wilson(prediction_passes, total),
    )


def _confidence_stats(rows: Sequence[JoinedRecord]) -> ConfidenceReviewStats:
    predictions = [row.prediction for row in rows if row.prediction]
    confidence = [item.confidence for item in predictions if item and item.confidence is not None]
    required = sum(bool(item.review_required) for item in predictions if item)
    probability_count = sum(item.prob_normal is not None for item in predictions if item)
    return ConfidenceReviewStats(
        len(confidence),
        fmean(confidence) if confidence else None,
        required,
        required / len(predictions) if predictions else None,
        probability_count,
    )


def _mapping_for(status: str, rules: Mapping[str, str]) -> str | None:
    return rules.get(_normalise(status))


def evaluate(
    measurements: ParsedDataset,
    predictions: ParsedDataset,
    mappings: Sequence[MappingProposal] | None = None,
    *,
    status_rules: Mapping[str, str] | None = None,
    binary_status_rules: Mapping[str, str] | None = None,
    expanded_normal_status_rules: Mapping[str, str] | None = None,
) -> EvaluationResult:
    """Evaluate approved mappings without silently scoring unknown labels.

    Unknown measurement statuses and predictions are reported in the result and
    make it ``blocked``.  A non-default measurement status needs explicit
    three-class, binary, and Expanded Normal rules; prediction labels are fixed to
    Normal/Open/Short.
    """
    audit = preflight(measurements, predictions)
    approved = (
        tuple(mappings)
        if mappings is not None
        else tuple(item for item in audit.proposals if not item.requires_confirmation)
    )
    measurement_by_title = {sheet.title: sheet for sheet in measurements.sheets}
    prediction_by_title = {sheet.title: sheet for sheet in predictions.sheets}
    rules = dict(_DEFAULT_STATUS_RULES)
    binary_rules = dict(_DEFAULT_BINARY_STATUS_RULES)
    expanded_rules = dict(_DEFAULT_EXPANDED_NORMAL_STATUS_RULES)
    if status_rules:
        allowed_targets = {_normalise(value): value for value in (*TARGET_CLASSES, "Exclude")}
        resolved_rules: dict[str, str] = {}
        for key, value in status_rules.items():
            target = allowed_targets.get(_normalise(value))
            if target is None:
                raise DataContractError(
                    "status rule targets must be Normal, Open, Short, or Exclude"
                )
            resolved_rules[_normalise(key)] = target
        rules.update(resolved_rules)
    if binary_status_rules:
        resolved_binary_rules: dict[str, str] = {}
        for key, value in binary_status_rules.items():
            target = {"pass": "Pass", "fail": "Fail"}.get(_normalise(value))
            if target is None:
                raise DataContractError("binary status rule targets must be Pass or Fail")
            resolved_binary_rules[_normalise(key)] = target
        binary_rules.update(resolved_binary_rules)
    if expanded_normal_status_rules:
        allowed_targets = {_normalise(value): value for value in (*TARGET_CLASSES, "Exclude")}
        resolved_expanded_rules: dict[str, str] = {}
        for key, value in expanded_normal_status_rules.items():
            target = allowed_targets.get(_normalise(value))
            if target is None:
                raise DataContractError(
                    "expanded-normal status rule targets must be Normal, Open, Short, or Exclude"
                )
            resolved_expanded_rules[_normalise(key)] = target
        expanded_rules.update(resolved_expanded_rules)
    profile = StatusMappingProfile(dict(rules), dict(binary_rules), dict(expanded_rules))
    joined_by_sheet: list[tuple[MappingProposal, tuple[JoinedRecord, ...]]] = []
    # Validate selected sources before pair-specific scoring.  This prevents an
    # unknown label from being hidden simply because its sheet is unmatched.
    unresolved = {
        record.value
        for sheet in measurements.sheets
        for record in sheet.records
        if (
            _mapping_for(record.value, rules) is None
            or _mapping_for(record.value, binary_rules) is None
            or _mapping_for(record.value, expanded_rules) is None
        )
    }
    unknown_predictions = {
        record.value
        for sheet in predictions.sheets
        for record in sheet.records
        if _normalise(record.value) not in _PREDICTION_CLASSES
    }
    mapping_errors: list[str] = []
    paired_measurements: set[str] = set()
    paired_predictions: set[str] = set()
    for proposal in approved:
        if proposal.requires_confirmation:
            mapping_name = f"{proposal.measurement_sheet!r} -> {proposal.prediction_sheet!r}"
            mapping_errors.append(f"{mapping_name} requires confirmation")
            continue
        measurement = measurement_by_title.get(proposal.measurement_sheet)
        prediction = prediction_by_title.get(proposal.prediction_sheet)
        if not measurement or not prediction:
            mapping_errors.append("a selected mapping references an unknown sample")
            continue
        if measurement.title in paired_measurements or prediction.title in paired_predictions:
            mapping_errors.append("approved mappings must be one-to-one")
            continue
        paired_measurements.add(measurement.title)
        paired_predictions.add(prediction.title)
        joined = join_records(measurement, prediction)
        joined_by_sheet.append((proposal, joined))
    missing_measurements = set(measurement_by_title) - paired_measurements
    unpaired_predictions = set(prediction_by_title) - paired_predictions
    final_audit = MappingAudit(
        tuple(proposal for proposal, _joined in joined_by_sheet),
        tuple(sorted(missing_measurements)),
        tuple(sorted(unpaired_predictions)),
        tuple(sorted(unpaired_predictions)),
    )
    if missing_measurements:
        mapping_errors.append(
            f"unmatched measurement samples: {', '.join(sorted(missing_measurements))}"
        )
    if unresolved or unknown_predictions or mapping_errors:
        return EvaluationResult(
            True,
            tuple(sorted(unresolved)),
            tuple(sorted(unknown_predictions)),
            final_audit,
            measurement_sources=tuple(sheet.source for sheet in measurements.sheets),
            prediction_sources=tuple(sheet.source for sheet in predictions.sheets),
            status_mapping=profile,
            mapping_errors=tuple(mapping_errors),
        )
    evaluations: list[SheetEvaluation] = []
    all_three: list[tuple[str, str]] = []
    all_binary: list[tuple[str, str]] = []
    all_expanded: list[tuple[str, str]] = []
    all_complete: list[JoinedRecord] = []
    for proposal, joined in joined_by_sheet:
        included: list[JoinedRecord] = []
        excluded: list[JoinedRecord] = []
        three: list[tuple[str, str]] = []
        binary: list[tuple[str, str]] = []
        expanded: list[tuple[str, str]] = []
        for item in joined:
            if not item.measurement or not item.prediction:
                excluded.append(item)
                continue
            mapped = _mapping_for(item.measurement.value, rules)
            binary_actual = _mapping_for(item.measurement.value, binary_rules)
            expanded_actual = _mapping_for(item.measurement.value, expanded_rules)
            assert mapped is not None
            assert binary_actual is not None
            assert expanded_actual is not None
            predicted = _PREDICTION_CLASSES[_normalise(item.prediction.value)]
            binary.append((binary_actual, "Pass" if predicted == "Normal" else "Fail"))
            all_complete.append(item)
            if expanded_actual != "Exclude":
                expanded.append((expanded_actual, predicted))
                all_expanded.append((expanded_actual, predicted))
            if mapped == "Exclude":
                excluded.append(item)
                continue
            included.append(item)
            three.append((mapped, predicted))
        all_three.extend(three)
        all_binary.extend(binary)
        evaluations.append(
            SheetEvaluation(
                proposal.measurement_sheet,
                proposal.prediction_sheet,
                tuple(joined),
                tuple(excluded),
                _raw_table(joined),
                _metrics(TARGET_CLASSES, three, strict_macro=True),
                _metrics(("Pass", "Fail"), binary),
                _confidence_stats(joined),
                _yield_stats(joined),
                _metrics(TARGET_CLASSES, expanded, strict_macro=True),
            )
        )
    return EvaluationResult(
        blocked=False,
        unresolved_measurement_statuses=(),
        unknown_predictions=(),
        mappings=final_audit,
        sheet_evaluations=tuple(evaluations),
        overall_three_class=_metrics(TARGET_CLASSES, all_three, strict_macro=True),
        overall_binary=_metrics(("Pass", "Fail"), all_binary),
        measurement_sources=tuple(sheet.source for sheet in measurements.sheets),
        prediction_sources=tuple(sheet.source for sheet in predictions.sheets),
        status_mapping=profile,
        overall_yield=_yield_stats(all_complete),
        overall_expanded_normal=_metrics(TARGET_CLASSES, all_expanded, strict_macro=True),
    )


def build_synthetic_evaluation(kind: DatasetKind | None = None) -> EvaluationResult:
    """Build a deterministic, contract-complete evaluation for installer smoke tests.

    It never reads a user file.  The generated records include every default
    measurement rule, all three prediction classes, a controlled error pattern,
    confidence/probability fields, and auditable ``No Gate Effect`` exclusions.
    """
    digest = hashlib.sha256(b"r2r-evaluation-report synthetic v1").hexdigest()
    title = "Synthetic SAM 11"
    measurement_source = SourceMetadata("<synthetic-measurement>", digest, 0, 0, "synthetic", title)
    prediction_source = SourceMetadata("<synthetic-prediction>", digest, 0, 0, "synthetic", title)
    statuses = ("Pass", "No Active", "None", "Open", "Short", "No Gate Effect")
    measurements: list[R2RRecord] = []
    predictions: list[R2RRecord] = []
    for index, (row, node) in enumerate(
        (row, node) for row in range(1, 27) for node in range(1, 39)
    ):
        status = statuses[index % len(statuses)]
        mapped = _DEFAULT_STATUS_RULES[_normalise(status)]
        predicted = "Normal" if mapped in {"Normal", "Exclude"} else mapped
        if index % 17 == 0:
            predicted = "Open" if predicted == "Normal" else "Normal"
        probabilities = {
            "Normal": (0.9, 0.05, 0.05),
            "Open": (0.05, 0.9, 0.05),
            "Short": (0.05, 0.05, 0.9),
        }[predicted]
        measurements.append(R2RRecord("Synthetic", row, node, status, input_row=index + 2))
        predictions.append(
            R2RRecord(
                "Synthetic",
                row,
                node,
                predicted,
                0.9,
                index % 23 == 0,
                *probabilities,
                "synthetic-v1",
                "generated",
                index + 2,
            )
        )
    measured = ParsedDataset(
        "measurement",
        measurement_source.path,
        (ParsedSheet("measurement", measurement_source, tuple(measurements), {}),),
    )
    predicted = ParsedDataset(
        "prediction",
        prediction_source.path,
        (ParsedSheet("prediction", prediction_source, tuple(predictions), {}),),
    )
    if kind is not None:
        if kind not in ("measurement", "prediction"):
            raise DataContractError("unknown synthetic dataset kind")
        return describe_dataset(measured if kind == "measurement" else predicted)
    return evaluate(measured, predicted)
