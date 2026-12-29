"""RSL020: interface file not listed in the package's CMakeLists.txt (off by default)."""

from __future__ import annotations

import re

from ...ir import InterfaceFile
from ..model import LintHit, LintRule, Severity

# Quoted strings are matched first so that a '#' inside one is not a comment.
_STRING_OR_COMMENT = re.compile(r'"(?:\\.|[^"\\])*"|#\[(=*)\[.*?\]\1\]|#[^\n]*', re.DOTALL)
_GENERATE = re.compile(r"\brosidl_generate_interfaces\s*\(", re.IGNORECASE)
# File names that only CMake can work out: globs and names like "msg/${name}.msg".
_COMPUTED = re.compile(r"\bfile\s*\(\s*GLOB|\}\.(?:msg|srv|action)\b", re.IGNORECASE)


def _check(iface: InterfaceFile, cmake: str) -> list[LintHit]:
    code = _STRING_OR_COMMENT.sub(lambda m: m[0] if m[0].startswith('"') else " ", cmake)
    if not _GENERATE.search(code) or _COMPUTED.search(code):
        return []
    path = f"{iface.kind}/{iface.name}.{iface.kind}"
    if re.search(rf"\b{re.escape(path)}\b", code):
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
        "search, not a CMake evaluation: a file listed only in a disabled `if()` branch is not "
        "flagged, and one listed only in an included `.cmake` file is flagged by mistake. "
        "Packages are skipped if they have no `CMakeLists.txt`, do not call "
        "`rosidl_generate_interfaces()` in it, use `file(GLOB ...)`, or build interface file "
        "names from variables."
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
