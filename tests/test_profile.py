"""Label-scheme registry, association statistics and profile-driven evaluation."""

from __future__ import annotations

import csv
import math
from pathlib import Path

import pytest

from r2r_evaluation_report import association as assoc
from r2r_evaluation_report import core, profile, schemes

GRID = [(row, node) for row in range(1, 27) for node in range(1, 39)]
LEGACY = ("Pass", "No Active", "None", "Open", "Short", "No Gate Effect")
E5 = ("E-Normal", "E-NoActive", "E-Open", "E-Short", "E-Invalid")
OPTICAL = ("GOOD", "BAD", "OPEN")


def _csv(path: Path, rows: list[dict[str, object]]) -> Path:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    return path


def _rows(name: str, column: str, values, extra=None) -> list[dict[str, object]]:
    return [
        {"Name": name, "Row": row, "Node": node, column: values(index, row, node), **(extra or {})}
        for index, (row, node) in enumerate(GRID)
    ]


# ------------------------------------------------------------------------- schemes


def test_bundled_registry_reproduces_legacy_hardcoded_rules() -> None:
    registry = schemes.load_registry(user_path="/nonexistent/label_schemes.json")
    legacy = registry.scheme("legacy_electrical").labels
    for preset_id, reference in (
        ("legacy_to_3class", core._DEFAULT_STATUS_RULES),
        ("legacy_to_binary", core._DEFAULT_BINARY_STATUS_RULES),
        ("legacy_to_expanded_normal", core._DEFAULT_EXPANDED_NORMAL_STATUS_RULES),
    ):
        resolved = registry.preset(preset_id).resolved_rules(legacy)
        assert {core._normalise(k): v for k, v in resolved.items()} == dict(reference)
    assert registry.identify(["e-open", "E-Normal"]) == ("electrical_e5",)
    assert registry.identify(["Pass", "GOOD"]) == ()
    assert registry.preset("e5_to_binary").map("E-Invalid") == schemes.EXCLUDE
    assert registry.preset("e5_to_binary").map("E-Short") == "Fail"
    assert registry.preset("e5_to_binary").map("E-Normal") == "Pass"


def test_user_registry_overlays_bundled_and_rejects_bad_targets(tmp_path: Path) -> None:
    user = tmp_path / "label_schemes.json"
    user.write_text(
        '{"schema_version": 1, "schemes": {"custom": {"labels": ["A", "B"]}},'
        ' "presets": {"custom_bin": {"source": "custom", "targets": ["Pass", "Fail"],'
        ' "rules": {"A": "Pass", "*": "Fail"}}}}',
        encoding="utf-8",
    )
    registry = schemes.load_registry(user_path=user)
    assert "legacy_electrical" in registry.schemes and "custom" in registry.schemes
    assert registry.preset("custom_bin").map("b") == "Fail"
    saved = schemes.save_registry(registry, tmp_path / "out" / "r.json")
    assert schemes.load_registry_file(saved).presets.keys() == registry.presets.keys()
    with pytest.raises(schemes.SchemeError):
        schemes.MappingPreset("bad", ("Pass",), {"A": "Nope"})
    with pytest.raises(schemes.SchemeError):
        schemes.LabelScheme("dup", ("A", "a"))


# --------------------------------------------------------------------- association


def test_association_matches_agresti_physicians_health_study() -> None:
    # Agresti (2013) Table 2.3: placebo 189/10845, aspirin 104/10933 (MI yes/no).
    table = assoc.ContingencyTable(
        ("placebo", "aspirin"), ("MI", "no MI"), ((189, 10845), (104, 10933))
    )
    chi = assoc.chi_square(table)
    assert chi.statistic == pytest.approx(25.01, abs=0.01)
    assert chi.dof == 1 and chi.p_value < 1e-6 and not chi.cochran_warning
    assert chi.cramers_v == pytest.approx(math.sqrt(25.01 / table.total), abs=1e-4)
    assert 0 < chi.cramers_v_corrected <= chi.cramers_v
    cell = assoc.collapse(table, ["placebo"], ["MI"], "placebo x MI")
    assert cell.odds_ratio == pytest.approx(1.832, abs=0.001)
    assert cell.odds_ratio_ci95[0] == pytest.approx(1.44, abs=0.01)
    assert cell.odds_ratio_ci95[1] == pytest.approx(2.33, abs=0.01)
    assert cell.relative_risk == pytest.approx(1.818, abs=0.001)
    assert cell.phi == pytest.approx(chi.cramers_v, abs=1e-6)
    assert not cell.corrected and cell.fisher_p < 1e-6
    residuals = assoc.adjusted_residuals(table)
    assert residuals[0][0] == pytest.approx(5.0, abs=0.01)
    assert residuals[0][0] == pytest.approx(-residuals[0][1], abs=1e-9)
    theil = assoc.theil_u(table)
    assert 0 < theil.u_b_given_a < 0.01 and 0 < theil.u_a_given_b < 0.01


def test_agreement_kappa_pa_na_mcc_and_majority_baseline() -> None:
    table = assoc.ContingencyTable(("Pass", "Fail"), ("Pass", "Fail"), ((20, 5), (10, 15)))
    result = assoc.agreement(table, positive="Fail")
    assert result.observed_agreement == pytest.approx(0.7)
    assert result.expected_agreement == pytest.approx(0.5)
    assert result.kappa == pytest.approx(0.4)
    assert result.positive_agreement == pytest.approx(2 * 15 / (2 * 15 + 5 + 10))
    assert result.negative_agreement == pytest.approx(2 * 20 / (2 * 20 + 5 + 10))
    assert result.mcc == pytest.approx(0.40824829)
    assert result.majority_baseline == pytest.approx(0.5)
    # Cicchetti–Feinstein paradox: very high agreement, tiny kappa, PA exposes it.
    skewed = assoc.ContingencyTable(("N", "P"), ("N", "P"), ((950, 20), (25, 5)))
    paradox = assoc.agreement(skewed, positive="P")
    assert paradox.observed_agreement > 0.95 and paradox.kappa < 0.2
    assert paradox.positive_agreement < 0.25 and paradox.negative_agreement > 0.97
    with pytest.raises(ValueError):
        assoc.agreement(assoc.ContingencyTable(("a",), ("b",), ((1,),)))


def test_two_by_two_zero_cell_uses_haldane_correction_and_holm_orders() -> None:
    cell = assoc.two_by_two("zero", 0, 10, 10, 10)
    assert cell.corrected and cell.odds_ratio == pytest.approx((0.5 * 10.5) / (10.5 * 10.5))
    assert cell.relative_risk == 0.0 and cell.yule_q == -1.0
    assert assoc.holm([0.01, 0.04, 0.03, None]) == (0.03, 0.06, 0.06, None)
    empty = assoc.chi_square(assoc.ContingencyTable(("a",), ("b",), ((3,),)))
    assert empty.statistic is None and empty.cramers_v is None


# ---------------------------------------------------------------- parsing adapters


def test_label_kind_reads_imagemarker_csv_and_custom_grid(tmp_path: Path) -> None:
    rows = [
        {"name": "sam1_x", "row": r, "node": n, "label": OPTICAL[(r + n) % 3]}
        for r in range(1, 3)
        for n in range(1, 5)
    ]
    source = _csv(tmp_path / "marker.csv", rows)
    dataset = core.parse_dataset(source, "label", grid=core.Grid(2, 4))
    assert dataset.grid.size == 8 and dataset.raw_labels == ("OPEN", "GOOD", "BAD")
    assert dataset.sheets[0].records[0].value == "OPEN"
    with pytest.raises(core.DataContractError, match="exactly 988"):
        core.parse_dataset(source, "label")


def test_label_kind_reads_inspector_matrix_and_long_exports(tmp_path: Path) -> None:
    matrix_rows = [
        {
            "image_path": f"C:/slices/20260731_7kgf_sam1_rgb_{r}_{n}.png",
            "image_sha256": "abc",
            "agreement": "full",
            "openai:gpt-x": OPTICAL[(r * n) % 3],
            "openai:gpt-x actual_model_id": "gpt-x-2026",
            "openai:gpt-x reason": "ok",
            "google:gemini-y": "GOOD",
            "google:gemini-y actual_model_id": "gemini-y",
            "google:gemini-y reason": "",
        }
        for r in range(1, 27)
        for n in range(1, 39)
    ]
    matrix = _csv(tmp_path / "matrix.csv", matrix_rows)
    headers = list(matrix_rows[0])
    assert core.inspector_model_columns(headers) == ("openai:gpt-x", "google:gemini-y")
    assert core.discover_worksheets(matrix, "label")[0].title == "CSV"
    with pytest.raises(core.DataContractError, match="choose the Inspector model column"):
        core.parse_dataset(matrix, "label")
    dataset = core.parse_dataset(matrix, "label", model_column="openai:gpt-x")
    assert dataset.sheets[0].title == "20260731_7kgf_sam1"
    assert set(dataset.raw_labels) == set(OPTICAL)
    other = core.parse_dataset(matrix, "label", model_column="google:gemini-y")
    assert other.raw_labels == ("GOOD",)
    with pytest.raises(core.DataContractError, match="kind='label'"):
        core.parse_dataset(matrix, "prediction", model_column="openai:gpt-x")

    long_rows = []
    for r, n in GRID:
        for provider, model in (("openai", "gpt-x"), ("google", "gemini-y")):
            long_rows.append(
                {
                    "task_id": f"{provider}-{r}-{n}",
                    "image_path": f"/data/20260731_7kgf_sam1_rgb_{r}_{n}.png",
                    "image_sha256": "abc",
                    "provider": provider,
                    "model_id": model,
                    "actual_model_id": model,
                    "agreement": "full",
                    "status": "succeeded" if provider == "openai" or (r, n) != (1, 1) else "failed",
                    "verdict": "BAD" if provider == "openai" else "GOOD",
                    "reason": "",
                }
            )
    long_csv = _csv(tmp_path / "long.csv", long_rows)
    assert core.inspector_model_columns(list(long_rows[0])) == ("verdict",)
    parsed = core.parse_dataset(long_csv, "label", model_column="openai:gpt-x")
    assert parsed.raw_labels == ("BAD",) and len(parsed.sheets[0].records) == 988
    # A failed task keeps its coordinate under the reserved missing label.
    google = core.parse_dataset(long_csv, "label", model_column="google:gemini-y")
    assert len(google.sheets[0].records) == 988
    assert google.raw_labels == (core.MISSING_LABEL, "GOOD")


def test_inspector_long_export_reads_the_verdict_column_whatever_its_case(tmp_path: Path) -> None:
    rows = [
        {
            "Image_Path": f"C:/slices/20260731_7kgf_sam1_rgb_{r}_{n}.png",
            "Provider": "gemini",
            "Model_ID": "g-flash",
            "Status": "succeeded",
            "Verdict": OPTICAL[index % 3],
        }
        for index, (r, n) in enumerate(GRID)
    ]
    dataset = core.parse_dataset(
        _csv(tmp_path / "long.csv", rows), "label", model_column="gemini:g-flash"
    )
    assert dataset.raw_labels == OPTICAL  # every verdict used to be read as (missing)


def test_inspector_matrix_maps_every_unfinished_task_status_to_missing(tmp_path: Path) -> None:
    # Printed-Device-AI-Inspector writes the task status into the matrix cell of every task
    # that did not succeed; these are all the values of its TaskStatus besides "succeeded".
    statuses = (
        "pending",
        "running",
        "retryable_failed",
        "terminal_failed",
        "unknown_outcome",
        "cancelled",
        "interrupted",
    )
    rows = [
        {
            "image_path": f"C:/slices/20260731_7kgf_sam1_rgb_{r}_{n}.png",
            "image_sha256": "abc",
            "agreement": "single",
            "gemini:g-flash": statuses[index] if index < len(statuses) else OPTICAL[index % 3],
            "gemini:g-flash actual_model_id": "g-flash",
            "gemini:g-flash reason": "",
        }
        for index, (r, n) in enumerate(GRID)
    ]
    matrix = _csv(tmp_path / "matrix.csv", rows)
    dataset = core.parse_dataset(matrix, "label", model_column="gemini:g-flash")
    values = [record.value for record in dataset.sheets[0].records]
    assert values[: len(statuses)] == [core.MISSING_LABEL] * len(statuses)
    assert set(dataset.raw_labels) == {*OPTICAL, core.MISSING_LABEL}


# ------------------------------------------------------------------------ profiles


@pytest.fixture
def legacy_files(tmp_path: Path) -> tuple[Path, Path]:
    def status(index, _r, _n):
        return LEGACY[index % 6]

    def prediction(index, _r, _n):
        mapped = core._DEFAULT_STATUS_RULES[core._normalise(LEGACY[index % 6])]
        predicted = "Normal" if mapped in {"Normal", "Exclude"} else mapped
        if index % 17 == 0:
            predicted = "Open" if predicted == "Normal" else "Normal"
        return predicted

    measurement = _csv(tmp_path / "measurement.csv", _rows("SAM 11", "Status", status))
    prediction_csv = _csv(tmp_path / "prediction.csv", _rows("SAM 11", "prediction", prediction))
    return measurement, prediction_csv


def _metrics_equal(left: core.Metrics, right: core.Metrics) -> None:
    assert left.labels == right.labels and left.matrix == right.matrix
    assert left.accuracy == right.accuracy and left.macro_f1 == right.macro_f1
    assert left.weighted_f1 == right.weighted_f1
    assert left.balanced_accuracy == right.balanced_accuracy
    assert left.per_class == right.per_class


def test_legacy_profile_reproduces_v04_evaluate(legacy_files: tuple[Path, Path]) -> None:
    measurement, prediction = legacy_files
    baseline = core.evaluate(
        core.parse_dataset(measurement, "measurement"),
        core.parse_dataset(prediction, "prediction"),
    )
    assert not baseline.blocked
    spec = profile.legacy_profile(str(measurement), str(prediction))
    result = profile.evaluate_profile(spec)
    assert not result.blocked, result.errors
    by_id = {item.spec.id: item for item in result.comparisons}
    _metrics_equal(by_id["three_class"].overall.metrics, baseline.overall_three_class)
    _metrics_equal(by_id["binary"].overall.metrics, baseline.overall_binary)
    _metrics_equal(by_id["expanded_normal"].overall.metrics, baseline.overall_expanded_normal)
    sheet = baseline.sheet_evaluations[0]
    _metrics_equal(by_id["three_class"].per_sample["SAM 11"].metrics, sheet.mapped_three_class)
    assert by_id["three_class"].overall.excluded == len(
        [item for item in sheet.excluded if item.measurement and item.prediction]
    )
    agreement = by_id["binary"].overall.agreement
    assert agreement.kappa is not None and agreement.majority_baseline is not None
    assert by_id["three_class"].overall.raw_table.labels_a == tuple(
        sorted(LEGACY, key=str.casefold)
    ) or set(by_id["three_class"].overall.raw_table.labels_a) == set(LEGACY)


def test_profile_round_trips_json_and_validates_ids(tmp_path: Path) -> None:
    spec = profile.legacy_profile("m.csv", "p.csv")
    spec = profile.ReportProfile(
        spec.datasets,
        (
            *spec.comparisons,
            profile.ComparisonSpec(
                "assoc",
                "association",
                "measurement",
                "prediction",
                cells=(profile.CellSpec("None x Open", ("None",), ("Open",)),),
            ),
        ),
        (profile.AlignmentSpec("SAM 11", {"measurement": "SAM 11", "prediction": "sam11"}),),
        profile.ProfileOptions(title="t", spatial_maps=False),
    )
    saved = spec.save(tmp_path / "profile.json")
    loaded = profile.ReportProfile.load(saved)
    assert loaded == spec
    assert loaded.comparisons[0].categories == ("Normal", "Open", "Short")
    with pytest.raises(profile.ProfileError):
        profile.ComparisonSpec("x", "reference", "a", "a")
    with pytest.raises(profile.ProfileError):
        profile.ReportProfile(
            spec.datasets, (profile.ComparisonSpec("x", "reference", "measurement", "ghost"),)
        )


def test_three_dataset_association_flags_unmapped_and_reports_cells(tmp_path: Path) -> None:
    def electrical(index, _r, _n):
        return E5[index % 5]

    def optical(index, _r, _n):
        # BAD co-occurs with E-Invalid and E-Short more often than chance.
        if E5[index % 5] in {"E-Invalid", "E-Short"}:
            return "BAD" if index % 3 else "GOOD"
        return "OPEN" if E5[index % 5] == "E-Open" and index % 2 else "GOOD"

    def ml(index, _r, _n):
        return {"E-Normal": "Normal", "E-NoActive": "Normal", "E-Open": "Open"}.get(
            E5[index % 5], "Short"
        )

    measurement = _csv(tmp_path / "e5.csv", _rows("20260731_7kgf_sam1", "Status", electrical))
    human = _csv(tmp_path / "human.csv", _rows("20260731_sam1_slices", "label", optical))
    model = _csv(tmp_path / "ml.csv", _rows("20260731_7kgf_sam1", "prediction", ml))
    registry = schemes.load_registry(user_path="/nonexistent")
    e5_labels = registry.scheme("electrical_e5").labels
    datasets = (
        profile.DatasetSpec("elec", str(measurement), "electrical_gt", "electrical_e5"),
        profile.DatasetSpec("human", str(human), "optical_human", "optical_3"),
        profile.DatasetSpec("ml", str(model), "electrical_ml", "ml_3class"),
    )
    comparisons = (
        profile.ComparisonSpec(
            "self",
            "reference",
            "elec",
            "ml",
            mapping_a=registry.preset("e5_to_3class").resolved_rules(e5_labels),
            mapping_b={label: label for label in ("Normal", "Open", "Short")},
            categories=("Normal", "Open", "Short"),
        ),
        profile.ComparisonSpec(
            "cross",
            "association",
            "elec",
            "human",
            cells=(
                profile.CellSpec("E-Invalid x BAD", ("E-Invalid",), ("BAD",)),
                profile.CellSpec("E-Short x BAD", ("E-Short",), ("BAD",)),
                profile.CellSpec("E-Open x OPEN", ("E-Open",), ("OPEN",)),
            ),
        ),
        profile.ComparisonSpec(
            "cross_binary",
            "association",
            "elec",
            "human",
            mapping_a=registry.preset("e5_to_binary").resolved_rules(e5_labels),
            mapping_b=registry.preset("optical_to_binary").resolved_rules(OPTICAL),
            positive="Fail",
        ),
    )
    # The human file shares date+sam tokens only (signature match), so auto alignment
    # (exact match only) leaves it out; a confirmed alignment must be supplied.
    spec = profile.ReportProfile(datasets, comparisons)
    loaded = profile.load_datasets(spec)
    proposals = profile.propose_alignments(spec, loaded)
    assert [item.dataset_id for item in proposals] == ["human", "ml"]
    assert proposals[0].proposals[0].requires_confirmation
    assert not proposals[1].proposals[0].requires_confirmation
    partial = profile.evaluate_profile(spec, loaded, registry=registry)
    assert not partial.blocked and partial.comparisons[1].overall.pairs == 0
    confirmed = profile.alignments_from_confirmed(
        spec,
        [
            ("human", "20260731_7kgf_sam1", "20260731_sam1_slices"),
            ("ml", "20260731_7kgf_sam1", "20260731_7kgf_sam1"),
        ],
    )
    result = profile.evaluate_profile(
        profile.ReportProfile(datasets, comparisons, confirmed), loaded, registry=registry
    )
    assert not result.blocked, result.errors
    by_id = {item.spec.id: item for item in result.comparisons}
    self_eval = by_id["self"].overall
    assert self_eval.pairs == 988 - 197 and self_eval.excluded == 197  # E-Invalid dropped
    assert self_eval.metrics.accuracy == 1.0 and self_eval.agreement.kappa == pytest.approx(1.0)
    cross = by_id["cross"].overall
    assert cross.table.labels_a == E5 and set(cross.table.labels_b) == set(OPTICAL)
    assert cross.excluded == 0 and cross.pairs == 988
    assert cross.chi.p_value < 1e-6 and cross.chi.cramers_v_corrected > 0.3
    invalid_bad = cross.cells[0]
    assert invalid_bad.name == "E-Invalid x BAD" and invalid_bad.odds_ratio > 1
    assert invalid_bad.holm_p is not None and invalid_bad.holm_p >= invalid_bad.fisher_p
    residual = cross.residuals[E5.index("E-Invalid")][cross.table.labels_b.index("BAD")]
    assert residual > 1.96
    assert cross.agreement is None  # different label sets: no kappa
    binary = by_id["cross_binary"].overall
    assert binary.table.labels_a == ("Pass", "Fail") == binary.table.labels_b
    assert binary.agreement is not None and binary.agreement.positive_agreement is not None
    assert binary.excluded == 197  # E-Invalid -> Exclude in the binary preset

    # Unmapped labels block instead of being scored silently.
    broken = profile.ComparisonSpec(
        "broken",
        "reference",
        "elec",
        "ml",
        mapping_a={"E-Normal": "Normal"},
        mapping_b={"Normal": "Normal"},
        categories=("Normal",),
    )
    blocked = profile.evaluate_profile(
        profile.ReportProfile(datasets, (broken,), confirmed), loaded, registry=registry
    )
    assert blocked.blocked and blocked.comparisons[0].overall is None
    assert "E-NoActive" in blocked.comparisons[0].unmapped_a
    wrong_scheme = profile.ReportProfile(
        (profile.DatasetSpec("elec", str(measurement), "electrical_gt", "legacy_electrical"),)
    )
    assert "E-Normal" in profile.evaluate_profile(wrong_scheme, registry=registry).errors[0]


# ------------------------------------------------------- review regressions (2026-09-30)


def test_map_value_wildcard_blank_and_reference_axis_guard() -> None:
    rules = {"Pass": "Pass", "*": "Fail"}
    assert profile._map_value("Open", rules, ()) == ("Fail", False)
    assert profile._map_value("pass", rules, ()) == ("Pass", False)
    assert profile._map_value("--", rules, ()) == (None, False)  # blank key never matches "*"
    assert profile._map_value("Open", {}, ("open",)) == (None, True)
    assert profile._map_value("Open", {"Open": schemes.EXCLUDE}, ()) == (None, True)


def _grid_csv(path: Path, name: str, column: str, values) -> Path:
    return _csv(path, _rows(name, column, values))


def test_spelling_variants_are_one_label_everywhere(tmp_path: Path) -> None:
    spellings = ("Pass", "PASS", "pass", "Open", "Short")
    a = _grid_csv(tmp_path / "a.csv", "s1", "Status", lambda i, _r, _n: spellings[i % 5])
    b = _grid_csv(tmp_path / "b.csv", "s1", "label", lambda i, _r, _n: ("GOOD", "BAD")[i % 2])
    spec = profile.ReportProfile(
        (profile.DatasetSpec("a", str(a)), profile.DatasetSpec("b", str(b))),
        (
            profile.ComparisonSpec(
                "cross",
                "association",
                "a",
                "b",
                cells=(profile.CellSpec("pass x bad", ("PASS",), ("bad",)),),
            ),
        ),
    )
    result = profile.evaluate_profile(spec, registry=schemes.load_registry(user_path="/none"))
    assert not result.blocked, result.errors
    table = result.comparisons[0].overall.table
    assert table.labels_a == ("Pass", "Open", "Short")
    assert table.row_totals[0] == sum(1 for i in range(988) if i % 5 in (0, 1, 2))
    assert result.samples[0].records[1].value("a") == "Pass"  # canonical spelling at join time
    cell = result.comparisons[0].overall.cells[0]
    assert cell.a + cell.b == table.row_totals[0]  # case-insensitive cell match
    from r2r_evaluation_report.workbook import generate_workbook

    generate_workbook(tmp_path / "out.xlsx", result)  # palette lookup no longer raises


def test_reference_category_outside_axis_blocks_instead_of_raising(tmp_path: Path) -> None:
    a = _grid_csv(tmp_path / "a.csv", "s1", "Status", lambda i, _r, _n: LEGACY[i % 6])
    b = _grid_csv(tmp_path / "b.csv", "s1", "prediction", lambda i, _r, _n: "Normal")
    spec = profile.ReportProfile(
        (profile.DatasetSpec("a", str(a)), profile.DatasetSpec("b", str(b))),
        (
            profile.ComparisonSpec(
                "ref",
                "reference",
                "a",
                "b",
                mapping_a={"Pass": "Pass", "*": "Fail"},
                mapping_b={"Normal": "Normal"},
                categories=("Pass", "Fail"),
            ),
        ),
    )
    result = profile.evaluate_profile(spec, registry=schemes.load_registry(user_path="/none"))
    assert result.blocked and result.comparisons[0].unmapped_b == ("Normal",)


def test_profile_rejects_duplicate_alignments_and_unknown_cell_labels(tmp_path: Path) -> None:
    datasets = (profile.DatasetSpec("a", "a.csv"), profile.DatasetSpec("b", "b.csv"))
    twice = profile.AlignmentSpec("s1", {"a": "s1", "b": "s1"})
    with pytest.raises(profile.ProfileError, match="aligned twice"):
        profile.ReportProfile(datasets, (), (twice, twice))
    with pytest.raises(profile.ProfileError, match="two samples"):
        profile.ReportProfile(
            datasets,
            (),
            (twice, profile.AlignmentSpec("s2", {"a": "s2", "b": "s1"})),
        )
    a = _grid_csv(tmp_path / "a.csv", "s1", "Status", lambda i, _r, _n: LEGACY[i % 6])
    b = _grid_csv(tmp_path / "b.csv", "s1", "label", lambda i, _r, _n: ("GOOD", "BAD")[i % 2])
    spec = profile.ReportProfile(
        (profile.DatasetSpec("a", str(a)), profile.DatasetSpec("b", str(b))),
        (
            profile.ComparisonSpec(
                "cross",
                "association",
                "a",
                "b",
                cells=(profile.CellSpec("typo", ("Nope",), ("BAD",)),),
            ),
        ),
    )
    result = profile.evaluate_profile(spec, registry=schemes.load_registry(user_path="/none"))
    assert result.blocked and "not on the axis" in result.errors[0]


# ------------------------------------------------ repeated Names / incomplete blocks


def _merged_converter_csv(path: Path) -> Path:
    """Mimic a merged R2R-TXT-Converter export: sam5 twice (different), sam1 twice
    (identical), sam19 as a 190-row partial followed by a full block, sam7 clean."""
    rows: list[dict[str, object]] = []

    def block(name, values, coords=GRID):
        for index, (row, node) in enumerate(coords):
            rows.append({"name": name, "row": row, "node": node, "status": values(index)})

    block("x_sam5", lambda i: E5[i % 5])
    block("x_sam1", lambda i: E5[(i // 3) % 5])
    block("x_sam7", lambda i: E5[(i // 7) % 5])
    block("x_sam5", lambda i: E5[(i + 1) % 5])  # re-measurement, different labels
    block("x_sam1", lambda i: E5[(i // 3) % 5])  # duplicated sheet, identical content
    block("x_sam19", lambda i: "E-Invalid", GRID[:190])  # aborted partial
    block("x_sam19", lambda i: E5[i % 5])
    return _csv(path, rows)


def test_inspect_samples_splits_occurrences_and_flags_incomplete(tmp_path: Path) -> None:
    source = _merged_converter_csv(tmp_path / "merged.csv")
    with pytest.raises(core.DataContractError, match="duplicate coordinate"):
        core.parse_dataset(source, "label")  # strict contract unchanged
    candidates = core.inspect_samples(source, "label")
    assert [(c.name, c.occurrence, c.complete) for c in candidates] == [
        ("x_sam5", 0, True),
        ("x_sam1", 0, True),
        ("x_sam7", 0, True),
        ("x_sam5", 1, True),
        ("x_sam1", 1, True),
        ("x_sam19", 0, False),
        ("x_sam19", 1, True),
    ]
    assert core.selection_needed(candidates)
    by_key = {c.key: c for c in candidates}
    assert by_key["CSV::x_sam1::0"].content_digest == by_key["CSV::x_sam1::1"].content_digest
    assert by_key["CSV::x_sam5::0"].content_digest != by_key["CSV::x_sam5::1"].content_digest
    partial = by_key["CSV::x_sam19::0"]
    assert (partial.first_row, partial.last_row, partial.unique_coordinates) == (
        2 + 5 * 988,
        2 + 5 * 988 + 189,
        190,
    )
    assert (
        partial.default_title == "x_sam19"
        and by_key["CSV::x_sam19::1"].default_title == "x_sam19 #2"
    )
    default = core.default_sample_selection(candidates)
    assert "CSV::x_sam19::0" not in default and len(default) == 6
    dataset = core.parse_dataset(source, "label", samples=default)
    assert [sheet.title for sheet in dataset.sheets] == [
        "x_sam5",
        "x_sam1",
        "x_sam7",
        "x_sam5 #2",
        "x_sam1 #2",
        "x_sam19 #2",
    ]
    assert all(len(sheet.records) == 988 for sheet in dataset.sheets)
    # Keep only the second sam5 under the plain name and drop the duplicated sam1 sheet.
    chosen = {
        "CSV::x_sam5::1": "x_sam5",
        "CSV::x_sam1::0": "x_sam1",
        "CSV::x_sam7::0": "x_sam7",
        "CSV::x_sam19::1": "x_sam19",
    }
    trimmed = core.parse_dataset(source, "label", samples=chosen)
    # Sheets keep file order: the chosen sam5 block is the one after sam7.
    assert [sheet.title for sheet in trimmed.sheets] == ["x_sam1", "x_sam7", "x_sam5", "x_sam19"]
    assert trimmed.sheets[2].records[0].value == E5[1]
    with pytest.raises(core.DataContractError, match="exactly 988"):
        core.parse_dataset(source, "label", samples={"CSV::x_sam19::0": "partial"})
    with pytest.raises(core.DataContractError, match="used twice"):
        core.parse_dataset(source, "label", samples={"CSV::x_sam5::0": "a", "CSV::x_sam5::1": "A"})
    clean = _csv(tmp_path / "clean.csv", _rows("only", "Status", lambda i, _r, _n: E5[i % 5]))
    assert not core.selection_needed(core.inspect_samples(clean, "label"))


def test_profile_persists_sample_selection(tmp_path: Path) -> None:
    source = _merged_converter_csv(tmp_path / "merged.csv")
    selection = {"CSV::x_sam5::1": "x_sam5 (re)", "CSV::x_sam7::0": "x_sam7"}
    spec = profile.ReportProfile((profile.DatasetSpec("a", str(source), samples=selection),))
    reloaded = profile.ReportProfile.from_dict(spec.to_dict())
    assert reloaded.datasets[0].samples == selection
    datasets = profile.load_datasets(reloaded)
    assert [sheet.title for sheet in datasets["a"].sheets] == ["x_sam7", "x_sam5 (re)"]
    result = profile.evaluate_profile(reloaded, datasets, registry=schemes.load_registry("/none"))
    assert not result.blocked and [s.sample for s in result.samples] == ["x_sam7", "x_sam5 (re)"]


# ------------------------------------------- Inspector .xlsx export + missing verdicts


def _inspector_xlsx(path: Path) -> Path:
    """Mimic Printed-Device-AI-Inspector ``export_excel``: Run / Results / Matrix / Attempts."""
    from openpyxl import Workbook

    wb = Workbook()
    run = wb.active
    run.title = "Run"
    run.append(["field", "value"])
    run.append(["created_at", "2026-09-29T21:45:49+00:00"])
    results = wb.create_sheet("Results")
    results.append(
        [
            "task_id",
            "image_id",
            "image_path",
            "image_sha256",
            "provider",
            "model_id",
            "actual_model_id",
            "status",
            "verdict",
            "reason",
            "latency_ms",
        ]
    )
    matrix = wb.create_sheet("Matrix")
    matrix.append(
        [
            "image_path",
            "image_sha256",
            "agreement",
            "gemini:g-flash",
            "gemini:g-flash actual_model_id",
            "gemini:g-flash reason",
        ]
    )
    for index, (row, node) in enumerate(GRID):
        verdict = OPTICAL[index % 3]
        status = "succeeded"
        if index == 7:  # one failed LLM call
            verdict, status = None, "unknown_outcome"
        image = (
            f"V:\\samples\\260619 p3meemt 7kgf 100mm, SAM 3_slices\\"
            f"260619 p3meemt 7kgf 100mm, SAM 3_rgb_{row:02d}_{node:02d}.png"
        )
        results.append(
            [
                f"t{index}",
                f"i{index}",
                image,
                f"sha{index}",
                "gemini",
                "g-flash",
                "g-flash",
                status,
                verdict,
                "reason",
                100,
            ]
        )
        matrix.append(
            [
                image,
                f"sha{index}",
                "single",
                verdict if status == "succeeded" else status,
                "g-flash",
                "reason",
            ]
        )
    wb.create_sheet("Attempts").append(["id", "task_id", "status"])
    wb.save(path)
    return path


def test_inspector_xlsx_export_is_read_from_matrix_with_missing_verdict(tmp_path: Path) -> None:
    from r2r_evaluation_report.wizard_backend import inspect_source

    source = _inspector_xlsx(tmp_path / "inspector.xlsx")
    assert [i.title for i in core.discover_worksheets(source, "label")] == ["Results", "Matrix"]
    info = inspect_source(source)
    assert info.inspector_models == ("gemini:g-flash",) and info.is_inspector
    dataset = core.parse_dataset(source, "label", model_column="gemini:g-flash")
    assert [s.title for s in dataset.sheets] == ["260619 p3meemt 7kgf 100mm, SAM 3"]
    assert len(dataset.sheets[0].records) == 988 and dataset.sheets[0].source.worksheet == "Matrix"
    assert set(dataset.raw_labels) == {"GOOD", "BAD", "OPEN", core.MISSING_LABEL}
    assert dataset.sheets[0].records[7].value == core.MISSING_LABEL
    via_results = core.parse_dataset(source, "label", "Results", model_column="gemini:g-flash")
    assert [r.value for r in via_results.sheets[0].records] == [
        r.value for r in dataset.sheets[0].records
    ]
    registry = schemes.load_registry(user_path="/none")
    assert registry.identify(dataset.raw_labels) == ("optical_3",)
    assert registry.scheme("optical_3").canonical(core.MISSING_LABEL) == schemes.MISSING
    # The missing coordinate is excluded from comparisons and drawn as Missing on maps.
    elec = _csv(
        tmp_path / "elec.csv",
        _rows("260619 p3meemt 7kgf 100mm, SAM 3", "Status", lambda i, _r, _n: E5[i % 5]),
    )
    spec = profile.ReportProfile(
        (
            profile.DatasetSpec("elec", str(elec), "electrical_gt", "electrical_e5"),
            profile.DatasetSpec(
                "vlm", str(source), "optical_vlm", "optical_3", model_column="gemini:g-flash"
            ),
        ),
        (
            profile.ComparisonSpec(
                "cross",
                "association",
                "elec",
                "vlm",
                cells=(profile.CellSpec("inv x bad", ("E-Invalid",), ("BAD",)),),
            ),
            profile.ComparisonSpec(
                "ref",
                "reference",
                "vlm",
                "elec",
                mapping_a=registry.preset("optical_to_3class").resolved_rules(OPTICAL),
                mapping_b=registry.preset("e5_to_3class").resolved_rules(E5),
                categories=("Normal", "Open", "Short"),
            ),
        ),
    )
    result = profile.evaluate_profile(spec, registry=registry)
    assert not result.blocked, result.errors
    cross, ref = result.comparisons
    assert cross.overall.pairs == 987 and cross.overall.excluded == 1
    assert cross.overall.table.labels_b == ("GOOD", "BAD", "OPEN")  # (missing) not an axis
    assert ref.overall.pairs + ref.overall.excluded == 988
    assert result.labels("vlm")[-1] == core.MISSING_LABEL
    from openpyxl import load_workbook

    from r2r_evaluation_report.workbook import generate_workbook

    wb = load_workbook(generate_workbook(tmp_path / "vlm.xlsx", result))
    maps = wb["S01"]
    # second map block (vlm raw labels) starts at row 8 + 36; row 1 node 8 is the missing one
    assert maps.cell(8 + 36 + 1, 3 + 8).value == "-"


def test_canonical_map_is_cached_not_rescanned() -> None:
    from time import perf_counter

    records = tuple(
        core.R2RRecord("s", row, node, "Pass" if (row + node) % 2 else "PASS") for row, node in GRID
    )
    dataset = core.ParsedDataset(
        "label", "x", (core.ParsedSheet("label", core.SourceMetadata("x", "", 0, 0), records, {}),)
    )
    start = perf_counter()
    for record in records:
        assert dataset.canonical(record.value) == "PASS"  # first-seen spelling: (1, 1) is even
    assert perf_counter() - start < 0.5  # was O(n^2): ~20 s for one 988-record sheet


def test_primary_samples_without_partner_keep_their_maps(tmp_path: Path) -> None:
    a = _csv(
        tmp_path / "a.csv",
        _rows("s1", "Status", lambda i, _r, _n: E5[i % 5])
        + _rows("s2", "Status", lambda i, _r, _n: E5[(i + 1) % 5]),
    )
    b = _grid_csv(tmp_path / "b.csv", "s1", "label", lambda i, _r, _n: OPTICAL[i % 3])
    datasets = (profile.DatasetSpec("a", str(a)), profile.DatasetSpec("b", str(b)))
    spec = profile.ReportProfile(
        datasets,
        (profile.ComparisonSpec("x", "association", "a", "b"),),
    )
    result = profile.evaluate_profile(spec, registry=schemes.load_registry("/none"))
    assert [s.sample for s in result.samples] == ["s1", "s2"]
    assert result.samples[1].members == {"a": "s2"}
    assert result.comparisons[0].overall.pairs == 988
    assert list(result.comparisons[0].per_sample) == ["s1"]
    confirmed = profile.alignments_from_confirmed(spec, [("b", "s1", "s1")], ["s1", "s2"])
    assert [(x.sample, dict(x.members)) for x in confirmed] == [
        ("s1", {"a": "s1", "b": "s1"}),
        ("s2", {"a": "s2"}),
    ]


# ------------------------------------------------ visual-label ML predictions (v0.7.0)

VISUAL_ML_PROBABILITIES = {
    "Good": (0.9, 0.05, 0.05),
    "Bad": (0.05, 0.9, 0.05),
    "Open": (0.05, 0.05, 0.9),
}


def _visual_ml_csv(path: Path, name: str, verdicts) -> Path:
    """R2R-Machine-Learning ``visual_3class`` export: lower-case verdicts, prob_Good/Bad/Open."""
    rows = []
    for index, (row, node) in enumerate(GRID):
        verdict = verdicts(index)
        rows.append(
            {
                "image_path": f"C:/slices/{name}_rgb_{row}_{node}.png",
                "name": name,
                "row": row,
                "node": node,
                "sha256": "abc",
                "prediction": verdict,
                "confidence": 0.9,
                "review_required": "false",
                "prob_Good": VISUAL_ML_PROBABILITIES[verdict][0],
                "prob_Bad": VISUAL_ML_PROBABILITIES[verdict][1],
                "prob_Open": VISUAL_ML_PROBABILITIES[verdict][2],
            }
        )
    return _csv(path, rows)


def test_ml_role_is_suggested_from_probability_columns() -> None:
    assert profile.ml_role_for_classes(("Good", "Bad", "Open")) == "optical_ml"
    assert profile.ml_role_for_classes(("good", "BAD", " open ")) == "optical_ml"
    assert profile.ml_role_for_classes(("Normal", "Open", "Short")) == "electrical_ml"
    assert profile.ml_role_for_classes(E5) == "electrical_ml"
    assert profile.ml_role_for_classes(("Alpha", "Beta")) is None  # custom scheme: operator decides
    assert profile.ml_role_for_classes(()) is None
    assert profile.suggest_role(False, None, ("Good", "Bad", "Open")) == "optical_ml"
    assert profile.suggest_role(False, None) is None
    # An Inspector column keeps its provider-based suggestion whatever else is passed.
    assert profile.suggest_role(True, "lmstudio:x", ("Good", "Bad", "Open")) == "optical_vlm_local"
    assert profile.role_title("optical_ml").startswith("광학 ML 예측")
    assert "optical_ml" in profile.ROLES and set(profile.ROLES) == set(profile.ROLE_TITLES)


def test_visual_label_ml_predictions_join_the_optical_vocabulary(tmp_path: Path) -> None:
    """Human GOOD/BAD/OPEN against an ML model's Good/Bad/Open is one three-class comparison."""
    registry = schemes.load_registry(user_path="/none")

    def ml_verdict(index: int) -> str:
        return ("Good", "Bad", "Open")[(index + (index % 11 == 0)) % 3]

    human = _grid_csv(tmp_path / "human.csv", "s1", "label", lambda i, _r, _n: OPTICAL[i % 3])
    ml = _visual_ml_csv(tmp_path / "ml.csv", "s1", ml_verdict)
    datasets_spec = (
        profile.DatasetSpec("h", str(human), "optical_human", "optical_3", title="Human"),
        profile.DatasetSpec("m", str(ml), "optical_ml", "optical_3", title="Visual ML"),
    )
    base = profile.ReportProfile(datasets_spec)
    datasets = profile.load_datasets(base)
    assert set(datasets["m"].raw_labels) == {"Good", "Bad", "Open"}  # first-seen order
    assert registry.identify(datasets["m"].raw_labels) == ("optical_3",)
    orders = profile.label_orders(base, datasets, registry)
    assert orders == {"h": OPTICAL, "m": OPTICAL}  # scheme spelling, not the file's

    identity = {label: label for label in orders["m"]}
    reference = profile.ComparisonSpec(
        "ref", "reference", "h", "m", mapping_a=identity, mapping_b=identity
    )
    result = profile.evaluate_profile(
        profile.ReportProfile(datasets_spec, (reference,)), datasets, registry=registry
    )
    assert not result.blocked, result.errors
    comparison = result.comparisons[0]
    assert comparison.spec.categories == OPTICAL
    assert comparison.labels_a == comparison.labels_b == OPTICAL
    joined = result.samples[0].records
    assert joined[0].value("m") == "BAD" and joined[3].value("m") == "GOOD"  # scheme spelling
    assert {record.value("m") for record in joined} == set(OPTICAL)
    errors = sum(1 for index in range(988) if index % 11 == 0)
    assert comparison.overall.metrics.accuracy == pytest.approx((988 - errors) / 988)
    assert comparison.overall.pairs == 988

    # Mixed spellings inside one comparison (hand-written or pre-0.7 profile) are one
    # category set instead of a silent six-category matrix with accuracy 0.
    mixed = profile.ComparisonSpec(
        "mixed",
        "reference",
        "h",
        "m",
        mapping_a={label: label for label in OPTICAL},
        mapping_b={"Good": "Good", "Bad": "Bad", "Open": "Open"},
        positive="good",
    )
    assert mixed.categories == OPTICAL
    assert mixed.mapping_b == {"Good": "GOOD", "Bad": "BAD", "Open": "OPEN"}
    assert mixed.positive == "GOOD"
    assert mixed.to_dict()["categories"] == list(OPTICAL)
    excluded = profile.ComparisonSpec(
        "excl", "reference", "h", "m", mapping_a={"GOOD": "Pass", "*": schemes.EXCLUDE}
    )
    assert excluded.mapping_a["*"] == schemes.EXCLUDE and excluded.categories == ("Pass",)

    # The optical_3 presets apply to the ML side unchanged.
    assert registry.preset("optical_to_binary").resolved_rules(orders["m"]) == {
        "GOOD": "Pass",
        "BAD": "Fail",
        "OPEN": "Fail",
    }

    # Workbook: Label_Audit reports the scheme spelling next to the file's spelling,
    # with counts intact, and the summary names the visual-label ML group.
    from openpyxl import load_workbook

    from r2r_evaluation_report.workbook import generate_workbook

    output = tmp_path / "visual.xlsx"
    generate_workbook(output, result)
    wb = load_workbook(output)
    audit = [[cell.value for cell in row] for row in wb["Label_Audit"].iter_rows(min_row=3)]
    header = audit[0]
    ml_rows = [row for row in audit[1:] if row[0] == "Visual ML"]
    assert [row[header.index("Label")] for row in ml_rows] == list(OPTICAL)
    good = next(row for row in ml_rows if row[header.index("Label")] == "GOOD")
    assert good[header.index("Observed spellings")] == "Good"
    assert good[header.index("In scheme")] == "yes"
    assert good[header.index("Count")] == sum(1 for i in range(988) if ml_verdict(i) == "Good")
    assert sum(row[header.index("Count")] for row in ml_rows) == 988
    summary = [[cell.value for cell in row] for row in wb["Overall Summary"].iter_rows()]
    assert any(
        isinstance(row[0], str) and row[0].startswith("Visual-label ML group:") for row in summary
    )
    groups = [row for row in summary if row and row[0] == profile.role_title("optical_ml")]
    assert groups and groups[0][1] == "Visual ML" and groups[0][4] == "optical_3"
    distribution = [row for row in summary if row and row[0] == "Visual ML"]
    assert [row[1] for row in distribution] == list(OPTICAL)
    assert sum(row[2] for row in distribution) == 988


# ------------------------------------------------------------- partial blocks (v0.8.0)


def _partial_csv(
    path: Path, name: str, column: str, values, rows: int = 20, nodes: int = 24
) -> Path:
    """One block covering only a ``rows x nodes`` corner of the 26 x 38 grid."""
    corner = [(row, node) for row in range(1, rows + 1) for node in range(1, nodes + 1)]
    return _csv(
        path,
        [
            {"Name": name, "Row": row, "Node": node, column: values(index)}
            for index, (row, node) in enumerate(corner)
        ],
    )


def test_partial_blocks_are_opt_in_and_reported(tmp_path: Path) -> None:
    """A 20 x 24 block inside the 26 x 38 grid is admitted only with allow_partial, scored on
    the covered coordinates, and its reduced coverage is visible everywhere in the workbook."""
    registry = schemes.load_registry(user_path="/none")
    full = _grid_csv(tmp_path / "elec.csv", "s1", "Status", lambda i, _r, _n: E5[i % 5])
    part = _partial_csv(tmp_path / "optical.csv", "s1", "label", lambda i: OPTICAL[i % 3])
    candidates = core.inspect_samples(part, "label")
    assert len(candidates) == 1 and not candidates[0].complete
    assert candidates[0].unique_coordinates == 480 and core.selection_needed(candidates)
    assert core.default_sample_selection(candidates) == {}
    selection = core.default_sample_selection(candidates, include_partial=True)
    assert selection == {"CSV::s1::0": "s1"}
    with pytest.raises(core.DataContractError, match="exactly 988"):
        core.parse_dataset(part, "label", samples=selection)
    with pytest.raises(core.DataContractError, match="exactly 988"):
        core.parse_dataset(part, "label")  # strict contract untouched
    dataset = core.parse_dataset(part, "label", samples=selection, allow_partial=True)
    assert dataset.sheets[0].unique_coordinates == 480 and len(dataset.sheets[0].records) == 480

    spec = profile.DatasetSpec(
        "o", str(part), "optical_human", "optical_3", samples=selection, allow_partial=True
    )
    reloaded = profile.DatasetSpec.from_dict(spec.to_dict())
    assert reloaded.allow_partial and reloaded.to_dict()["allow_partial"] is True
    assert "allow_partial" not in profile.DatasetSpec("x", "x.csv").to_dict()

    e5 = registry.scheme("electrical_e5").labels
    report = profile.ReportProfile(
        (
            profile.DatasetSpec(
                "e", str(full), "electrical_gt", "electrical_e5", title="Electrical"
            ),
            spec,
        ),
        (
            profile.ComparisonSpec(
                "ref",
                "reference",
                "e",
                "o",
                "E vs optical (binary)",
                mapping_a=registry.preset("e5_to_binary").resolved_rules(e5),
                mapping_b=registry.preset("optical_to_binary").resolved_rules(OPTICAL),
                categories=("Pass", "Fail"),
                positive="Fail",
                strict_macro=False,
            ),
            profile.ComparisonSpec(
                "assoc",
                "association",
                "e",
                "o",
                cells=(profile.CellSpec("E-Short x BAD", ("E-Short",), ("BAD",)),),
            ),
        ),
    )
    datasets = profile.load_datasets(report)
    assert profile.coverage(datasets) == {"e": {"s1": (988, 988)}, "o": {"s1": (480, 988)}}
    result = profile.evaluate_profile(report, datasets, registry=registry)
    assert not result.blocked, result.errors
    assert result.warnings == (
        "dataset 'o' sample 's1': 480/988 coordinates (partial block; comparisons score only "
        "coordinates present on both sides)",
    )
    assert len(result.samples[0].records) == 988  # union of both sides' coordinates
    reference, association = result.comparisons
    covered = [(row, node) for row in range(1, 21) for node in range(1, 25)]
    index = {key: position for position, key in enumerate(GRID)}
    excluded = sum(1 for key in covered if E5[index[key] % 5] == "E-Invalid")
    assert reference.overall.pairs == 480 - excluded and reference.overall.excluded == excluded
    assert reference.overall.unpaired == 988 - 480
    assert reference.per_sample["s1"].unpaired == 508
    assert association.overall.pairs == 480 and association.overall.unpaired == 508

    from openpyxl import load_workbook

    from r2r_evaluation_report.profile_workbook import verify_profile_workbook
    from r2r_evaluation_report.workbook import generate_workbook

    output = tmp_path / "partial.xlsx"
    generate_workbook(output, result)
    wb = load_workbook(output)
    verify_profile_workbook(wb)  # every map cell is filled although the block is partial
    readme = [[c.value for c in r] for r in wb["README"].iter_rows()]
    header = next(r for r in readme if r[0] == "Id" and "Partial blocks" in r)
    assert next(r for r in readme if r[0] == "o")[header.index("Partial blocks")] == "allowed"
    assert not next(r for r in readme if r[0] == "e")[header.index("Partial blocks")]
    assert any(
        isinstance(r[0], str) and r[0].startswith("dataset 'o' sample 's1': 480/988")
        for r in readme
    )
    alignment = [[c.value for c in r] for r in wb["Alignment"].iter_rows(min_row=3, max_row=4)]
    columns = {name: position for position, name in enumerate(alignment[0]) if name}
    assert alignment[1][columns["Electrical coverage"]] == "988/988"
    assert alignment[1][columns["o coverage"]] == "480/988"
    assert alignment[1][columns["o"]] == "s1"
    sheet = wb["S01"]
    titles = [
        cell.value
        for row in sheet.iter_rows(min_col=3, max_col=3)
        for cell in row
        if isinstance(cell.value, str) and "raw labels" in cell.value
    ]
    assert titles == ["Electrical — raw labels", "o — raw labels (480/988 coordinates)"]
    assert any(cell.value == "(no data)" for row in sheet.iter_rows() for cell in row)
    comparison = [[c.value for c in r] for r in wb["C01"].iter_rows()]
    values = {r[0]: r[1] for r in comparison if r and isinstance(r[0], str)}
    assert values["Unpaired coordinates"] == 508 and values["Pairs scored"] == 480 - excluded
    summary = [[c.value for c in r] for r in wb["Overall Summary"].iter_rows()]
    roles = {profile.role_title("electrical_gt"), profile.role_title("optical_human")}
    groups = {r[1]: r for r in summary if r and r[0] in roles}
    assert groups["Electrical"][7] == "complete"
    assert groups["o"][7] == "partial: 1 of 1 samples, min 480/988"


def test_labels_and_names_without_ascii_letters_stay_distinct(tmp_path: Path) -> None:
    # "양품"/"불량" contain no ASCII letter or digit; an empty key made them one label.
    from r2r_evaluation_report import workbook

    for normalise in (core._normalise, schemes.normalise, assoc._key, workbook._norm):
        assert normalise("양품") != normalise("불량") and normalise(" 양품 ") == normalise("양품")
        assert normalise("No-Gate Effect") == "nogateeffect" and normalise(" - ") == ""

    def half(index, _r, _n):
        return "양품" if index % 2 else "불량"

    def quarter(index, _r, _n):
        return "양품" if index % 4 else "불량"

    side_a = _csv(tmp_path / "a.csv", _rows("s1", "label", half))
    side_b = _csv(tmp_path / "b.csv", _rows("s1", "label", quarter))
    assert core.parse_dataset(side_a, "label").raw_labels == ("불량", "양품")
    identity = {"양품": "양품", "불량": "불량"}
    spec = profile.ReportProfile(
        (profile.DatasetSpec("a", str(side_a)), profile.DatasetSpec("b", str(side_b))),
        (
            profile.ComparisonSpec(
                "ref",
                "reference",
                "a",
                "b",
                mapping_a=identity,
                mapping_b=identity,
                categories=("양품", "불량"),
            ),
        ),
    )
    result = profile.evaluate_profile(spec)
    assert not result.blocked, result.errors
    assert set(result.labels("a")) == {"양품", "불량"}
    metrics = result.comparisons[0].overall.metrics
    assert metrics.labels == ("양품", "불량") and metrics.matrix == ((494, 0), (247, 247))

    names = _csv(
        tmp_path / "names.csv",
        [*_rows("상부", "Status", lambda *_: "Pass"), *_rows("하부", "Status", lambda *_: "Pass")],
    )
    assert [s.title for s in core.parse_dataset(names, "measurement").sheets] == ["상부", "하부"]
