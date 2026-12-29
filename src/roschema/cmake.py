"""Find the interface files named in a ``CMakeLists.txt`` without running CMake."""

from __future__ import annotations

import re

# An escaped quote outside a string does not open one. Unterminated strings and
# bracket comments run to the end of the file, which also keeps matching linear
# in the file size.
_STRING_OR_COMMENT = re.compile(
    r'\\.|"(?:\\.|[^"\\])*(?:"|\Z)|#\[(=*)\[.*?(?:\]\1\]|\Z)|#[^\n]*', re.DOTALL
)
_GENERATE = re.compile(r"\brosidl_generate_interfaces\s*\(", re.IGNORECASE)
# Commands that produce interface file names which do not appear in the text.
_COMPUTES_NAMES = re.compile(
    r"\bfile\s*\(\s*GLOB[^()]*(?<![a-z])(?:msg|srv|action)"
    r"|\blist\s*\(\s*TRANSFORM\s+\S+\s+APPEND\b",
    re.IGNORECASE,
)
_VARIABLE = re.compile(r"\$\{\w+\}")
_KINDS = ("msg", "srv", "action")


def listed_interfaces(text: str) -> frozenset[str] | None:
    """Collect the interface files that a ``CMakeLists.txt`` mentions.

    A mention anywhere outside a comment counts, because the list is often kept
    in a variable rather than passed to ``rosidl_generate_interfaces()`` directly.
    So does a bare ``State.msg``, whose directory is often added in a loop.

    Args:
        text: Contents of the ``CMakeLists.txt``.

    Returns:
        Paths such as ``msg/State.msg``, or ``None`` when the text cannot tell:
        it does not call ``rosidl_generate_interfaces()``, or it computes
        interface file names with a glob or from variables.
    """
    if not _GENERATE.search(_STRING_OR_COMMENT.sub(" ", text)):
        return None
    code = _STRING_OR_COMMENT.sub(lambda m: m[0] if m[0][0] != "#" else " ", text)
    if _COMPUTES_NAMES.search(code):
        return None
    listed: set[str] = set()
    for token in re.split(r'[\s"();]+', code):
        # Absolute paths are written "<base>:msg/State.msg".
        parent, _, name = "/".join(re.split("[/:]", token)[-2:]).rpartition("/")
        extension = name.rpartition(".")[2]
        if "$" in name:
            # "msg/${file}" is fine: the file names appear where the variable is set.
            if (parent in _KINDS or extension in _KINDS) and not _VARIABLE.fullmatch(name):
                return None
        elif extension in _KINDS and (parent in ("", extension) or "$" in parent):
            listed.add(f"{extension}/{name}")
    return frozenset(listed)
