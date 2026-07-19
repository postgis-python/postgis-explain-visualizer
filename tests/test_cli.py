"""Tests for the command line interface, including exit codes and CI gating."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from spatial_explain import cli

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """Invoke the CLI and return ``(exit_code, stdout, unwrapped_stderr)``.

    Rich hard-wraps stderr to the console width, so error text is unwrapped
    before assertions to keep them independent of the terminal size.
    """
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, " ".join(captured.err.split())


def test_reads_a_file_and_reports_findings(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = run(capsys, str(EXAMPLES / "missing_gist_index.json"))
    assert code == 0
    assert err == ""
    assert "missing-gist-index" in out
    assert "CREATE INDEX CONCURRENTLY parcels_noidx_geom_idx" in out


def test_reads_from_stdin_by_default(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    monkeypatch.setattr(
        "sys.stdin", io.StringIO((EXAMPLES / "bitmap_recheck.txt").read_text(encoding="utf-8"))
    )
    code, out, _ = run(capsys)
    assert code == 0
    assert "loose-bbox-prefilter" in out


def test_json_output_is_machine_readable(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, str(EXAMPLES / "knn_sort.json"), "--format", "json")
    assert code == 0
    document = json.loads(out)
    assert document["summary"]["worst_severity"] == "warning"
    assert any(f["id"] == "knn-without-index" for f in document["findings"])


def test_markdown_output(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, str(EXAMPLES / "area_filter.txt"), "--format", "markdown")
    assert code == 0
    assert "# Spatial EXPLAIN analysis" in out
    assert "### 1." in out


def test_no_tree_suppresses_the_plan_section(capsys: pytest.CaptureFixture[str]) -> None:
    _, with_tree, _ = run(capsys, str(EXAMPLES / "area_filter.txt"), "--format", "markdown")
    _, without_tree, _ = run(
        capsys, str(EXAMPLES / "area_filter.txt"), "--format", "markdown", "--no-tree"
    )
    assert "## Plan" in with_tree
    assert "## Plan" not in without_tree


@pytest.mark.parametrize(
    "example, fail_on, expected",
    [
        ("missing_gist_index.json", "critical", cli.EXIT_FINDINGS),
        ("missing_gist_index.json", "warning", cli.EXIT_FINDINGS),
        ("area_filter.txt", "critical", 0),
        ("area_filter.txt", "warning", 0),
        ("area_filter.txt", "info", cli.EXIT_FINDINGS),
        ("bitmap_recheck.txt", "critical", 0),
        ("bitmap_recheck.txt", "warning", cli.EXIT_FINDINGS),
        ("healthy_dwithin.json", "info", 0),
    ],
)
def test_fail_on_gates_the_exit_code(
    capsys: pytest.CaptureFixture[str], example: str, fail_on: str, expected: int
) -> None:
    code, _, _ = run(capsys, str(EXAMPLES / example), "--fail-on", fail_on, "--no-tree")
    assert code == expected


def test_fail_on_is_off_by_default(capsys: pytest.CaptureFixture[str]) -> None:
    code, _, _ = run(capsys, str(EXAMPLES / "missing_gist_index.json"))
    assert code == 0


def test_disable_skips_named_rules(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(
        capsys,
        str(EXAMPLES / "missing_gist_index.json"),
        "--format",
        "json",
        "--disable",
        "missing-gist-index",
        "--disable",
        "cold-cache-reads",
    )
    assert code == 0
    assert json.loads(out)["findings"] == []


def test_thresholds_are_configurable(capsys: pytest.CaptureFixture[str]) -> None:
    path = str(EXAMPLES / "distance_join.txt")
    _, default, _ = run(capsys, path, "--format", "json")
    _, tuned, _ = run(capsys, path, "--format", "json", "--nested-loop-rows", "100000")
    assert any(f["id"] == "spatial-nested-loop" for f in json.loads(default)["findings"])
    assert not any(f["id"] == "spatial-nested-loop" for f in json.loads(tuned)["findings"])


def test_input_format_can_be_forced(capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(
        capsys, str(EXAMPLES / "healthy_dwithin.json"), "--input-format", "text"
    )
    assert code == cli.EXIT_INPUT_ERROR
    assert "no plan nodes found" in err


def test_list_rules_prints_the_registry(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "--list-rules")
    assert code == 0
    assert "missing-gist-index" in out
    assert "(critical)" in out
    assert len([line for line in out.splitlines() if line.strip()]) >= 10


def test_missing_file_is_a_clear_error(capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, "/nonexistent/plan.json")
    assert code == cli.EXIT_INPUT_ERROR
    assert "no such plan file" in err


def test_directory_argument_is_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, str(EXAMPLES))
    assert code == cli.EXIT_INPUT_ERROR
    assert "is a directory" in err


def test_unparsable_input_is_a_clear_error(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("[{oops}]", encoding="utf-8")
    code, _, err = run(capsys, str(broken))
    assert code == cli.EXIT_INPUT_ERROR
    assert "error:" in err


def test_read_input_rejects_non_utf8(tmp_path: Path) -> None:
    from spatial_explain.model import PlanParseError

    binary = tmp_path / "plan.bin"
    binary.write_bytes(b"\xff\xfe\x00 Seq Scan")
    with pytest.raises(PlanParseError, match="not UTF-8"):
        cli.read_input(str(binary))


def test_version_flag_exits_cleanly(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--version"])
    assert exit_info.value.code == 0
    assert "spatial-explain" in capsys.readouterr().out


def test_thresholds_from_arguments() -> None:
    args = cli.build_parser().parse_args(
        ["--misestimation-factor", "3", "--recheck-ratio", "0.9", "--shared-read-blocks", "10"]
    )
    thresholds = cli.thresholds_from(args)
    assert thresholds.misestimation_factor == 3.0
    assert thresholds.recheck_ratio == 0.9
    assert thresholds.shared_read_min_blocks == 10
