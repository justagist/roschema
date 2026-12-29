"""Parse discovered interfaces from a VFS into an IR map keyed by interface."""

from __future__ import annotations

from pathlib import Path

from .discovery import DiscoveredPackage
from .ir import InterfaceFile
from .parser import parse_text
from .vfs import VFS


def load_interfaces(vfs: VFS, packages: tuple[DiscoveredPackage, ...]) -> dict[str, InterfaceFile]:
    """Read and parse every discovered interface.

    Args:
        vfs: Backend the interface paths are read from.
        packages: Discovered packages whose interfaces to parse.

    Returns:
        Map of ``package/kind/name`` to the parsed interface.

    Raises:
        ParseError: If any interface is malformed.
    """
    result: dict[str, InterfaceFile] = {}
    for pkg in packages:
        for ref in pkg.interfaces:
            text = vfs.read_text(ref.path)
            iface = parse_text(text, ref.path, ref.package, ref.name, ref.kind)
            result[iface.key] = iface
    return result


def load_cmake(root: Path, packages: tuple[DiscoveredPackage, ...]) -> dict[str, str]:
    """Read the ``CMakeLists.txt`` that belongs to each discovered interface.

    Args:
        root: Directory the package paths are relative to.
        packages: Discovered packages whose build files to read.

    Returns:
        Map of ``package/kind/name`` to the text of the owning package's
        ``CMakeLists.txt``, without the packages that have none.
    """
    result: dict[str, str] = {}
    for pkg in packages:
        path = root / pkg.path / "CMakeLists.txt"
        if path.is_file():
            # CMake does not require UTF-8, and only ASCII names are looked up.
            text = path.read_text(encoding="utf-8", errors="replace")
            result.update((ref.key, text) for ref in pkg.interfaces)
    return result
