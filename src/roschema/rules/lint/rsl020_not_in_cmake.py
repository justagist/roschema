"""RSL020: interface file not listed in the package's CMakeLists.txt (off by default)."""

from __future__ import annotations

from collections.abc import Collection

from ...ir import InterfaceFile
from ..model import LintHit, LintRule, Severity


def _check(iface: InterfaceFile, listed: Collection[str]) -> list[LintHit]:
    path = f"{iface.kind}/{iface.name}.{iface.kind}"
    if path in listed:
        return []
    return [
        LintHit(
            section=None,
            target="",
            line=None,
            message=f"'{path}' is not listed in CMakeLists.txt, so it is not generated",
        )
    ]


RULE = LintRule(
    id="RSL020",
    title="Interface not listed in CMakeLists.txt",
    description=(
        "An interface file is not mentioned in its package's `CMakeLists.txt`. This is a text "
        "search, not a CMake evaluation: any mention outside a comment counts, even in a "
        "disabled `if()` branch or another command, and a file listed only in an included "
        "`.cmake` file is flagged by mistake. "
        "Packages are skipped if they have no `CMakeLists.txt`, do not call "
        "`rosidl_generate_interfaces()` in it, or compute interface file names, with "
        "`file(GLOB ...)` or from variables as in `msg/${name}.msg`."
    ),
    rationale=(
        "rosidl only generates the files passed to `rosidl_generate_interfaces()`. A new file "
        "that was never added is missing from the build, and removing an entry while keeping "
        "the file removes the interface for its users without `check` noticing."
    ),
    default_severity=Severity.OFF,
    check_cmake=_check,
    example_flagged='rosidl_generate_interfaces(${PROJECT_NAME} "msg/A.msg")  # msg/B.msg exists',
    example_preferred='rosidl_generate_interfaces(${PROJECT_NAME} "msg/A.msg" "msg/B.msg")',
)
