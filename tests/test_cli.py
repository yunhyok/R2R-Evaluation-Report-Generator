from __future__ import annotations

from pathlib import Path

from r2r_evaluation_report import cli


def test_synthetic_export_and_self_test(tmp_path: Path, capsys) -> None:
    output = tmp_path / "synthetic.xlsx"
    assert cli.main(["--synthetic-export", str(output)]) == 0
    assert output.is_file()
    assert cli.SYNTHETIC_EXPORT_MARKER in capsys.readouterr().out

    assert cli.run_self_test() == 0
    assert cli.SELF_TEST_MARKER in capsys.readouterr().out


def test_profile_cli_generates_next_to_profile(tmp_path: Path, capsys) -> None:
    import csv

    from r2r_evaluation_report.core import build_synthetic_evaluation
    from r2r_evaluation_report.profile import legacy_profile

    sheet = build_synthetic_evaluation().sheet_evaluations[0]
    paths = {}
    for kind, column in (("measurement", "Status"), ("prediction", "prediction")):
        path = tmp_path / f"{kind}.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["Name", "Row", "Node", column])
            for row in sheet.joined:
                record = getattr(row, kind)
                writer.writerow([record.name, record.row, record.node, record.value])
        paths[kind] = path
    profile_path = tmp_path / "run.json"
    legacy_profile(str(paths["measurement"]), str(paths["prediction"])).save(profile_path)
    assert cli.main(["--profile", str(profile_path)]) == 0
    out = capsys.readouterr().out
    assert cli.PROFILE_EXPORT_MARKER in out and "[100%]" in out
    assert (tmp_path / "run.xlsx").is_file() and (tmp_path / "run-color-only.xlsx").is_file()
    assert (tmp_path / "run.profile.json").is_file()
    custom = tmp_path / "custom" / "report.xlsx"
    assert cli.main(["--profile", str(profile_path), "--output", str(custom)]) == 0
    assert custom.is_file()


def test_profile_cli_never_replaces_an_input_workbook(tmp_path: Path) -> None:
    import pytest
    from openpyxl import Workbook

    from r2r_evaluation_report.core import DataContractError
    from r2r_evaluation_report.profile import DatasetSpec, ReportProfile

    def source(path: Path) -> bytes:
        workbook = Workbook()
        workbook.active.append(["Name", "Row", "Node", "Status"])
        for row in range(1, 27):
            for node in range(1, 39):
                workbook.active.append(["S1", row, node, "Pass"])
        workbook.save(path)
        return path.read_bytes()

    # "measure.json" next to "measure.xlsx": the default destination is the input itself.
    measure = tmp_path / "measure.xlsx"
    original = source(measure)
    ReportProfile((DatasetSpec("m", str(measure)),)).save(tmp_path / "measure.json")
    with pytest.raises(DataContractError, match="입력 파일"):
        cli.main(["--profile", str(tmp_path / "measure.json")])
    assert measure.read_bytes() == original

    # The colour-only sibling of the requested output is an input.
    sibling = tmp_path / "run-color-only.xlsx"
    original = source(sibling)
    ReportProfile((DatasetSpec("m", str(sibling)),)).save(tmp_path / "profile.json")
    output = tmp_path / "run.xlsx"
    with pytest.raises(DataContractError, match="입력 파일"):
        cli.main(["--profile", str(tmp_path / "profile.json"), "--output", str(output)])
    assert sibling.read_bytes() == original and not output.exists()
