"""Tests for lint rules (rosidl-aligned naming) and lint finalization."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from _helpers import write_package
from roschema.cli import app
from roschema.cmake import listed_interfaces
from roschema.config import Config, finalize_lint
from roschema.parser import parse_text
from roschema.rules import lint_interfaces

runner = CliRunner()


def _lint(text, kind="msg", name="T"):
    iface = parse_text(text, f"p/{kind}/{name}.{kind}", "p", name, kind)
    return lint_interfaces({iface.key: iface})


def _ids(findings):
    return sorted({f.rule for f in findings})


def test_rsl001_field_snake_case():
    assert "RSL001" in _ids(_lint("int32 BadField\n"))
    assert "RSL001" in _ids(_lint("int32 trailing_\n"))
    assert "RSL001" not in _ids(_lint("int32 good_field\n"))


def test_rsl002_constant_upper_snake():
    assert "RSL002" in _ids(_lint("int32 badName=1\n"))
    assert "RSL002" not in _ids(_lint("int32 GOOD_NAME=1\n"))


def test_rsl003_interface_pascal_case():
    assert "RSL003" in _ids(_lint("int32 a\n", name="lower_name"))
    assert "RSL003" not in _ids(_lint("int32 a\n", name="GoodName"))


def test_rsl004_off_by_default():
    raw = _lint("int32 a\n")  # no trailing comment
    assert "RSL004" in _ids(raw)
    assert finalize_lint(raw, Config()) == []  # off -> dropped
    enabled = finalize_lint(raw, Config(lint_rules={"RSL004": "warn"}))
    assert "RSL004" in _ids(enabled)


def test_rsl005_discouraged_types():
    assert "RSL005" in _ids(_lint("char c\n"))
    assert "RSL005" in _ids(_lint("byte b\n"))
    assert "RSL005" not in _ids(_lint("byte[] data\n"))  # byte array is fine
    assert "RSL005" not in _ids(_lint("uint8 x\n"))


def test_rsl006_unbounded_off_by_default():
    raw = _lint("string s  # doc\n")  # unbounded string
    assert "RSL006" in _ids(raw)
    assert finalize_lint(raw, Config()) == []
    assert _ids(finalize_lint(raw, Config(lint_rules={"RSL006": "warn"}))) == ["RSL006"]
    assert "RSL006" not in _ids(_lint("string<=8 s  # doc\n"))


def test_rsl010_srv_request_response_shadow():
    assert "RSL010" in _ids(_lint("int32 value\n---\nint32 value\n", kind="srv"))
    assert "RSL010" not in _ids(_lint("int32 req\n---\nint32 resp\n", kind="srv"))


def test_lint_inline_suppression():
    raw = _lint("int32 BadField  # roschema: ignore=RSL001\n")
    out = finalize_lint(raw, Config())
    rsl001 = [f for f in out if f.rule == "RSL001"]
    assert rsl001 and rsl001[0].suppressed is True


def test_lint_severity_override_off():
    raw = _lint("int32 BadField\n")
    assert finalize_lint(raw, Config(lint_rules={"RSL001": "off"})) == []


def test_cli_lint_reports_and_exits_1(tmp_path):
    write_package(tmp_path, "p", msgs={"Bad": "int32 BadField  # doc\n"})
    result = runner.invoke(app, ["lint", str(tmp_path)])
    assert result.exit_code == 1
    assert "RSL001" in result.stdout


def test_cli_lint_clean_exits_0(tmp_path):
    write_package(tmp_path, "p", msgs={"Good": "int32 good_field  # doc\n"})
    result = runner.invoke(app, ["lint", str(tmp_path)])
    assert result.exit_code == 0
    assert "no lint issues" in result.stdout


def test_cli_lint_rules_enables_off_rule(tmp_path):
    # RSL004 (missing doc) is off by default; --rules enables it
    write_package(tmp_path, "p", msgs={"Good": "int32 good_field\n"})
    default = runner.invoke(app, ["lint", str(tmp_path)])
    assert default.exit_code == 0
    enabled = runner.invoke(app, ["lint", str(tmp_path), "--rules", "RSL004=error"])
    assert enabled.exit_code == 1
    assert "RSL004" in enabled.stdout


def test_cli_lint_rules_bare_means_warn(tmp_path):
    write_package(tmp_path, "p", msgs={"Good": "int32 good_field\n"})
    result = runner.invoke(app, ["lint", str(tmp_path), "--rules", "RSL004"])
    assert result.exit_code == 0  # warn does not fail
    assert "RSL004" in result.stdout


def test_cli_lint_warnings_as_errors(tmp_path):
    write_package(tmp_path, "p", msgs={"Good": "int32 good_field\n"})
    result = runner.invoke(
        app, ["lint", str(tmp_path), "--rules", "RSL004", "--warnings-as-errors"]
    )
    assert result.exit_code == 1


def test_cli_lint_rules_off_beats_config(tmp_path):
    (tmp_path / "roschema.toml").write_text('[lint.rules]\nRSL001 = "error"\n')
    write_package(tmp_path, "p", msgs={"Bad": "int32 BadField  # doc\n"})
    result = runner.invoke(app, ["lint", str(tmp_path), "--rules", "RSL001=off"])
    assert result.exit_code == 0  # CLI override beats config


def test_cli_lint_rules_rejects_bad_input(tmp_path):
    write_package(tmp_path, "p", msgs={"Good": "int32 good_field  # doc\n"})
    assert runner.invoke(app, ["lint", str(tmp_path), "--rules", "RSL999=warn"]).exit_code == 2
    assert runner.invoke(app, ["lint", str(tmp_path), "--rules", "RSL001=loud"]).exit_code == 2


@pytest.mark.parametrize(
    "package_severity,options,expected",
    [
        ("off", [], {"other": "warn"}),
        ("error", [], {"demo": "error", "other": "warn"}),
        ("error", ["--rules", "RSL001=off"], {}),
    ],
)
def test_package_lint_precedence(tmp_path, package_severity, options, expected):
    for package in ("demo", "other"):
        write_package(tmp_path, package, msgs={"T": "int32 BadField # doc\n"})
    (tmp_path / "roschema.toml").write_text('[lint.rules]\nRSL001 = "warn"\n')
    (tmp_path / "demo" / "roschema.toml").write_text(
        f'[lint.rules]\nRSL001 = "{package_severity}"\n'
    )
    result = runner.invoke(app, ["lint", str(tmp_path), "--format", "json", *options])
    assert result.exit_code == (1 if "error" in expected.values() else 0)
    findings = json.loads(result.stdout)["findings"]
    assert {f["package"]: f["severity"] for f in findings} == expected


def test_lint_json_has_no_semver_advice(tmp_path):
    write_package(tmp_path, "demo", msgs={"T": "int32 BadField\n"})
    result = runner.invoke(app, ["lint", str(tmp_path), "--format", "json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["summary"] == {
        "total": 1,
        "errors": 1,
        "warnings": 0,
        "suppressed": 0,
    }


@pytest.mark.parametrize(
    "field_type,unbounded",
    [
        ("string[4]", True),
        ("wstring[<=4]", True),
        ("string<=8[]", True),
        ("string<=8[4]", False),
        ("wstring<=8[<=4]", False),
        ("int32[4]", False),
    ],
)
def test_rsl006_checks_string_elements_independently(field_type, unbounded):
    findings = finalize_lint(
        _lint(f"{field_type} names # doc\n"), Config(lint_rules={"RSL006": "error"})
    )
    assert [(f.rule, f.severity) for f in findings] == ([("RSL006", "error")] if unbounded else [])


_CMAKE = "rosidl_generate_interfaces(${PROJECT_NAME}\n%s\n)\n"


@pytest.mark.parametrize(
    "cmake,flagged",
    [
        (_CMAKE % '"msg/A.msg" "msg/B.msg"', []),
        (_CMAKE % "msg/A.msg\nmsg/B.msg", []),
        ('set(files "msg/A.msg" "msg/B.msg")\n' + _CMAKE % "${files}", []),
        (_CMAKE % '"msg/A.msg"', ["B"]),
        (_CMAKE % '"msg/A.msg"\n# "msg/B.msg"', ["B"]),
        (_CMAKE % '"msg/A.msg"\n#[[\n"msg/B.msg"\n]]', ["B"]),
        (_CMAKE % '"msg/A.msg" "srv/B.srv" "msg/BB.msg" "other_msg/B.msg"', ["B"]),
        (_CMAKE % '"msg/A.msg"' + "install(FILES msg/B.msg.in)\n", ["B"]),
        (_CMAKE % '"${CMAKE_CURRENT_SOURCE_DIR}:msg/A.msg" "${PROJECT_SOURCE_DIR}/msg/B.msg"', []),
        (_CMAKE % '"msg/A.msg;msg/B.msg"', []),
        # File names are still visible when only their directory is computed.
        ('foreach(f A.msg)\nlist(APPEND i "msg/${f}")\nendforeach()\n' + _CMAKE % "${i}", ["B"]),
        ("set(dir msg)\n" + _CMAKE % '"${dir}/A.msg"', ["B"]),
        ('add_definitions(-DX=\\"a\\")\n' + _CMAKE % 'msg/A.msg # "msg/B.msg"', ["B"]),
        # A glob for something else.
        ("file(GLOB tests test/*.cpp)\n" + _CMAKE % "msg/A.msg", ["B"]),
        ('set(x "#") # "msg/A.msg"\n' + _CMAKE % '"msg/B.msg"', ["A"]),
        ('message("#") ' + _CMAKE % '"msg/A.msg" "msg/B.msg"', []),
        # Skipped: the file list cannot be read from the text.
        ("file(GLOB files msg/*.msg)\n" + _CMAKE % "${files}", []),
        (
            "foreach(n A B)\nlist(APPEND files msg/${n}.msg)\nendforeach()\n" + _CMAKE % "${files}",
            [],
        ),
        ("set(ext .msg)\n" + _CMAKE % '"msg/A${ext}"', []),
        ("set(files A.msg B.msg)\nlist(TRANSFORM files PREPEND msg/)\n" + _CMAKE % "${files}", []),
        ("set(names A)\nlist(TRANSFORM names APPEND .msg)\n" + _CMAKE % "${names}", []),
        ("include(interfaces.cmake)\n", []),
        ('message("call rosidl_generate_interfaces() yourself")\n', []),
        (None, []),
    ],
)
def test_rsl020_not_in_cmake(tmp_path, cmake, flagged):
    pkg = write_package(tmp_path, "p", msgs={"A": "int32 a\n", "B": "int32 b\n"})
    if cmake is not None:
        (pkg / "CMakeLists.txt").write_text(cmake)
    result = runner.invoke(
        app, ["lint", str(tmp_path), "--rules", "RSL020=error", "--format", "json"]
    )
    assert result.exit_code == (1 if flagged else 0)
    findings = json.loads(result.stdout)["findings"]
    assert [(f["rule"], f["interface"]) for f in findings] == [
        ("RSL020", f"p/msg/{name}") for name in flagged
    ]


def test_rsl020_off_by_default_and_reads_non_utf8_cmake(tmp_path):
    pkg = write_package(tmp_path, "p", msgs={"A": "int32 a\n"})
    (pkg / "CMakeLists.txt").write_bytes(b"# J\xfcrgen\nrosidl_generate_interfaces(p)\n")
    assert runner.invoke(app, ["lint", str(tmp_path)]).exit_code == 0
    assert runner.invoke(app, ["lint", str(tmp_path), "--rules", "RSL020=error"]).exit_code == 1


def test_rsl020_uses_each_packages_own_cmake(tmp_path):
    for name, listed in (("p", "msg/A.msg"), ("q", "msg/B.msg")):
        pkg = write_package(tmp_path, name, msgs={"A": "int32 a\n"})
        (pkg / "CMakeLists.txt").write_text(_CMAKE % listed)
    result = runner.invoke(app, ["lint", str(tmp_path), "--rules", "RSL020", "--format", "json"])
    assert [f["interface"] for f in json.loads(result.stdout)["findings"]] == ["q/msg/A"]


def test_rsl020_reads_cmake_only_where_enabled(tmp_path, monkeypatch):
    for name in ("p", "q"):
        pkg = write_package(tmp_path, name, msgs={"A": "int32 a\n", "B": "int32 b\n"})
        (pkg / "CMakeLists.txt").write_text(_CMAKE % f"# {name}")
    parsed = []

    def spy(text):
        parsed.append(text)
        return listed_interfaces(text)

    monkeypatch.setattr("roschema.loader.listed_interfaces", spy)
    runner.invoke(app, ["lint", str(tmp_path)])
    assert parsed == []
    (tmp_path / "q" / "roschema.toml").write_text('[lint.rules]\nRSL020 = "error"\n')
    assert runner.invoke(app, ["lint", str(tmp_path)]).exit_code == 1
    assert parsed == [_CMAKE % "# q"]  # once, not once per interface


def test_rsl020_unreadable_cmake_is_a_tool_error(tmp_path, monkeypatch):
    pkg = write_package(tmp_path, "p", msgs={"A": "int32 a\n"})
    (pkg / "CMakeLists.txt").write_text(_CMAKE % "msg/A.msg")
    read_text = Path.read_text

    def deny(path, *args, **kwargs):
        if path.name == "CMakeLists.txt":
            raise PermissionError("denied")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny)
    assert runner.invoke(app, ["lint", str(tmp_path)]).exit_code == 0
    result = runner.invoke(app, ["lint", str(tmp_path), "--rules", "RSL020"])
    assert result.exit_code == 2
    assert "cannot read" in result.output
