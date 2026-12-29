"""Parse discovered interfaces from a VFS into an IR map keyed by interface."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from pathlib import Path

from .cmake import listed_interfaces
from .discovery import DiscoveredPackage
from .ir import InterfaceFile
from .parser import parse_text
from .vfs import VFS, VfsError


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


def load_cmake_listed(
    root: Path, packages: Iterable[DiscoveredPackage]
) -> dict[str, Collection[str]]:
    """Read which interface files each package's ``CMakeLists.txt`` lists.

    Args:
        root: Directory the package paths are relative to.
        packages: Discovered packages whose build files to read.

    Returns:
        Map of package name to its listed interface files, without the packages
        that have no ``CMakeLists.txt`` or whose list cannot be read from its text.

    Raises:
        VfsError: If a ``CMakeLists.txt`` exists but cannot be read.
    """
    result: dict[str, Collection[str]] = {}
    for pkg in packages:
        path = root / pkg.path / "CMakeLists.txt"
        if not path.is_file():
            continue
        try:
            # CMake does not require UTF-8, and only ASCII names are looked up.
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise VfsError(f"cannot read {path}: {exc}") from exc
        listed = listed_interfaces(text)
        if listed is not None:
            result[pkg.name] = listed
    return result
