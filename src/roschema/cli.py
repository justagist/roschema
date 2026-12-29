"""roschema command-line interface."""

from __future__ import annotations

import difflib
import json
import os
import posixpath
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markdown import Markdown

from . import __version__
from .config import (
    LEVEL_BUNDLES,
    ConfigError,
    finalize_findings,
    finalize_lint,
    lint_severity,
    load_config,
)
from .deep import transitive_findings
from .differ import diff_interfaces
from .discovery import (
    DiscoveredPackage,
    Resolution,
    apply_exclude,
    resolve_ament,
    resolve_bag,
    resolve_baseline,
    resolve_target,
)
from .formatter import format_text
from .freeze import build_lock
from .ir import InterfaceFile
from .loader import load_cmake_listed, load_interfaces
from .mcap_fs import McapTypeFS
from .parser import ParseError
from .report import (
    Coverage,
    build_github,
    build_json,
    build_markdown,
    coverage,
    render_lint,
    render_text,
)
from .report.changes import Change, additions, by_location, suppressed_changes
from .rules import Finding, all_lint_rules, all_rules, evaluate, lint_interfaces
from .rules.gendocs import docs_url, find_rule, render_rule
from .suppressions import unused_suppressions
from .vfs import GitTreeFS, RealFS, VfsError, git_toplevel

app = typer.Typer(
    help="Breaking-change detection, linting and formatting for ROS 2 interfaces.",
    no_args_is_help=True,
    add_completion=False,
)
# Soft wrapping leaves line breaks to the terminal, so CI logs and pipes (where
# Rich assumes 80 columns) keep paths and messages on one line.
console = Console(soft_wrap=True)
err_console = Console(stderr=True, soft_wrap=True)


@dataclass(frozen=True)
class _Result:
    """What a check or bag check found, for reporting.

    Args:
        findings: Finalized findings, including suppressed ones.
        new_source: Description of the target side.
        old_source: Description of the baseline side.
        coverage: Interface counts across both sides.
        changes: Changes that are not findings: additions, and findings dropped
            for their level or because their rule is off.
        interface_files: Each current interface's source file, by interface key.
        display_prefix: Repo-root-relative prefix for annotation paths.
    """

    findings: list[Finding]
    new_source: str
    old_source: str
    coverage: Coverage
    changes: list[Change]
    interface_files: dict[str, str]
    display_prefix: str = ""


# A bag check asks whether current code can still decode the recording, which is
# a wire question; constant and other source-level changes do not affect it.
BAG_DEFAULT_LEVEL = "wire"


def _version_callback(value: bool) -> None:
    """Print the package version and exit before validating command arguments."""
    if value:
        typer.echo(f"roschema version {__version__}")
        raise typer.Exit()


@app.callback()
def _main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-v",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit.",
        ),
    ] = False,
) -> None:
    """roschema: keep ROS 2 interface changes honest."""


@app.command()
def check(
    target: Annotated[
        str | None,
        typer.Argument(help="Path, package name, or omit for the current workspace."),
    ] = None,
    against: Annotated[
        str,
        typer.Option(
            "--against",
            help="Baseline: git ref, directory, MCAP bag (.mcap) or lockfile (.lock).",
        ),
    ] = ...,  # type: ignore[assignment]
    fmt: Annotated[
        str, typer.Option("--format", help="Output format: text, json or github.")
    ] = "text",
    level: Annotated[
        str | None,
        typer.Option("--level", help="Reporting level: wire, introspection, source, behavior."),
    ] = None,
    config_path: Annotated[
        Path | None,
        typer.Option("--config", help="Explicit config file (roschema.toml or pyproject.toml)."),
    ] = None,
    deep: Annotated[
        bool | None,
        typer.Option(
            "--deep/--no-deep", help="Resolve nested types and flag transitive breakage (RS110)."
        ),
    ] = None,
    exit_zero: Annotated[
        bool, typer.Option("--exit-zero", help="Exit 0 even when findings exist.")
    ] = False,
    warnings_as_errors: Annotated[
        bool,
        typer.Option("--warnings-as-errors", help="Exit 1 on warnings as well as errors."),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            help="Also list changes that are not reported (added, below the level, rule off "
            "or suppressed) and why.",
        ),
    ] = False,
    summary_path: Annotated[
        Path | None,
        typer.Option(
            "--summary",
            help="Also append a Markdown report to this file, e.g. $GITHUB_STEP_SUMMARY.",
        ),
    ] = None,
    allow_empty: Annotated[
        bool,
        typer.Option(
            "--allow-empty",
            help="Pass when the baseline has no interfaces (e.g. before any exist).",
        ),
    ] = False,
    exclude: Annotated[
        list[str] | None,
        typer.Option("--exclude", help="Glob of packages/interfaces to skip."),
    ] = None,
) -> None:
    """Check interface changes against a baseline for breaking changes."""
    if fmt not in ("text", "json", "github"):
        err_console.print(f"[red]error:[/red] unknown format {fmt!r}")
        raise typer.Exit(code=2)
    if level is not None and level not in LEVEL_BUNDLES:
        err_console.print(f"[red]error:[/red] unknown level {level!r}")
        raise typer.Exit(code=2)

    try:
        result = _compute(
            target, lambda root: resolve_baseline(against, root), level, config_path, exclude, deep
        )
    except (VfsError, ParseError, ConfigError) as exc:
        err_console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    if result.old_source.startswith("git:") and Path(against).is_dir():
        err_console.print(
            f"[dim]note: {against!r} matched a git ref; "
            f"use './{against}' to compare against the directory instead.[/dim]"
        )
    if not allow_empty:
        _require_baseline(
            result.coverage,
            f"the baseline ({result.old_source})",
            "pass --allow-empty if that is expected",
        )
    _emit(result, fmt, verbose)
    if summary_path is not None:
        _write_summary(result, summary_path)
    _exit_for(result.findings, exit_zero, warnings_as_errors)


@app.command(name="bag-check")
def bag_check(
    bag: Annotated[str, typer.Argument(help="Recorded MCAP bag to check against.")],
    targets: Annotated[
        list[str] | None,
        typer.Argument(
            help="Paths/package names to compare against; default is the current "
            "environment (ament index)."
        ),
    ] = None,
    fmt: Annotated[
        str, typer.Option("--format", help="Output format: text, json or github.")
    ] = "text",
    level: Annotated[
        str | None,
        typer.Option(
            "--level",
            help="Reporting level: wire (default for bags), introspection, source, behavior.",
        ),
    ] = None,
    config_path: Annotated[
        Path | None,
        typer.Option("--config", help="Explicit config file (roschema.toml or pyproject.toml)."),
    ] = None,
    exit_zero: Annotated[
        bool, typer.Option("--exit-zero", help="Exit 0 even when findings exist.")
    ] = False,
    warnings_as_errors: Annotated[
        bool,
        typer.Option("--warnings-as-errors", help="Exit 1 on warnings as well as errors."),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            help="Also list changes that are not reported (added, below the level, rule off "
            "or suppressed) and why.",
        ),
    ] = False,
    summary_path: Annotated[
        Path | None,
        typer.Option(
            "--summary",
            help="Also append a Markdown report to this file, e.g. $GITHUB_STEP_SUMMARY.",
        ),
    ] = None,
    exclude: Annotated[
        list[str] | None,
        typer.Option("--exclude", help="Glob of packages/interfaces to skip."),
    ] = None,
) -> None:
    """Check a recorded MCAP bag against the current environment.

    By default the bag's types are compared against the interfaces available in
    the current ROS environment (the ament index). Supplying TARGETS (paths or
    package names) overlays those definitions on top, so a package you are
    actively editing can be checked from source instead of its installed copy.
    """
    if fmt not in ("text", "json", "github"):
        err_console.print(f"[red]error:[/red] unknown format {fmt!r}")
        raise typer.Exit(code=2)
    if level is not None and level not in LEVEL_BUNDLES:
        err_console.print(f"[red]error:[/red] unknown level {level!r}")
        raise typer.Exit(code=2)
    if not bag.endswith(".mcap"):
        err_console.print(f"[red]error:[/red] expected a .mcap bag, got {bag!r}")
        raise typer.Exit(code=2)

    excludes = exclude or []
    try:
        old_res = resolve_bag(bag)
        _note_skipped_schemas(old_res)
        old_ifaces = load_interfaces(old_res.vfs, apply_exclude(old_res.packages, excludes))
        new_ifaces, new_source, target_packages = _resolve_current(
            old_ifaces, targets or [], excludes
        )
        config = load_config(Path.cwd(), target_packages, config_path)
    except (VfsError, ParseError, ConfigError) as exc:
        err_console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    events = diff_interfaces(old_ifaces, new_ifaces)
    dropped: list[tuple[Finding, str]] = []
    result = _Result(
        findings=finalize_findings(evaluate(events), config, level, BAG_DEFAULT_LEVEL, dropped),
        new_source=new_source,
        old_source=old_res.source,
        coverage=coverage(old_ifaces, new_ifaces),
        changes=additions(events) + [Change.from_finding(f, why) for f, why in dropped],
        interface_files={key: iface.source_file for key, iface in new_ifaces.items()},
    )
    _require_baseline(result.coverage, "the bag", "check the --exclude patterns")
    _emit(result, fmt, verbose)
    if summary_path is not None:
        _write_summary(result, summary_path)
    _exit_for(result.findings, exit_zero, warnings_as_errors)


def _resolve_current(
    bag_ifaces: dict[str, InterfaceFile], targets: list[str], excludes: list[str]
) -> tuple[dict[str, InterfaceFile], str, tuple[DiscoveredPackage, ...]]:
    """Build the current-side interfaces for a bag check.

    Starts from the ament index (for the packages the bag references), then
    overlays any explicit targets so they take precedence. Also returns the
    target packages with paths relative to the working directory, so their
    package configuration can be loaded.
    """
    current: dict[str, InterfaceFile] = {}
    target_packages: list[DiscoveredPackage] = []
    for package in sorted({key.split("/", 1)[0] for key in bag_ifaces}):
        res = resolve_ament(package)
        if res is not None:
            current.update(load_interfaces(res.vfs, apply_exclude(res.packages, excludes)))
    for target in targets:
        res = _resolve_target(target, include_empty=True)
        replaced = {pkg.name for pkg in res.packages}
        current = {key: iface for key, iface in current.items() if iface.package not in replaced}
        current.update(load_interfaces(res.vfs, apply_exclude(res.packages, excludes)))
        target_packages = [pkg for pkg in target_packages if pkg.name not in replaced]
        if isinstance(res.vfs, RealFS):
            target_packages += [
                replace(pkg, path=os.path.relpath(res.vfs.root / pkg.path, Path.cwd()))
                for pkg in res.packages
            ]
    source = "targets+environment" if targets else "environment (ament index)"
    return current, source, tuple(target_packages)


def _resolve_target(
    target: str | None, *, allow_empty_glob: bool = False, include_empty: bool = False
) -> Resolution:
    """Resolve a CLI target, warning when a package name resolves to an installed copy."""
    res = resolve_target(target, allow_empty_glob=allow_empty_glob, include_empty=include_empty)
    if res.source.startswith("ament:"):
        err_console.print(
            f"[yellow]warning:[/yellow] {target!r} is not a source package under the "
            f"working directory; using the installed copy from {res.source[len('ament:') :]}"
        )
    return res


def _compute(
    target: str | None,
    resolve_old: Callable[[Path], Resolution],
    level: str | None,
    config_path: Path | None,
    exclude: list[str] | None,
    deep: bool | None = None,
) -> _Result:
    """Resolve both sides, diff and finalize; the shared check pipeline."""
    new_res = _resolve_target(target, allow_empty_glob=True)
    if not isinstance(new_res.vfs, RealFS):
        raise VfsError("target must be a directory or workspace")
    old_res = resolve_old(new_res.vfs.root)
    _note_skipped_schemas(old_res)
    if isinstance(old_res.vfs, GitTreeFS):
        for path in old_res.vfs.missing_submodules:
            err_console.print(
                f"[yellow]warning:[/yellow] the baseline commit of submodule {path!r} is "
                "not available locally, so its packages are not compared"
            )
    config = load_config(new_res.vfs.root, new_res.packages, config_path)
    excludes = exclude or []
    new_ifaces = load_interfaces(new_res.vfs, apply_exclude(new_res.packages, excludes))
    old_packages = old_res.packages
    prefix = _display_prefix(new_res.vfs.root)
    if new_res.glob_pattern is not None:
        if old_res.source.startswith(("mcap:", "lock:")):
            raise VfsError(
                "path glob targets require a Git or directory baseline; "
                "use a workspace target for lockfile or MCAP baselines"
            )
        pattern = new_res.glob_pattern
        if isinstance(old_res.vfs, GitTreeFS):
            pattern = posixpath.join(prefix, pattern)
        manifests = set(old_res.vfs.glob(pattern.rstrip("/") + "/**/package.xml"))
        scope = {p.name for p in new_res.packages} | {
            p.name for p in old_packages if posixpath.join(p.path, "package.xml") in manifests
        }
        if not scope:
            raise VfsError(f"target glob {target!r} matched no interface packages on either side")
        old_packages = tuple(p for p in old_packages if p.name in scope)
    old_ifaces = load_interfaces(old_res.vfs, apply_exclude(old_packages, excludes))
    events = diff_interfaces(old_ifaces, new_ifaces)
    dropped: list[tuple[Finding, str]] = []
    raw = evaluate(events)
    findings = finalize_findings(raw, config, level, dropped=dropped)
    deep_packages = {p.name for p in new_res.packages if config.effective_deep(p.name, deep)}
    if deep_packages:
        transitive = [
            f for f in transitive_findings(new_ifaces, findings) if f.package in deep_packages
        ]
        raw += transitive
        findings += finalize_findings(transitive, config, level, dropped=dropped)
    checked = {*old_ifaces, *new_ifaces}
    discovered = {ref.key for pkg in (*old_packages, *new_res.packages) for ref in pkg.interfaces}
    unused = unused_suppressions(raw, config, new_ifaces, checked, discovered - checked)
    findings += finalize_findings(unused, config, level, dropped=dropped)
    return _Result(
        findings=findings,
        new_source=new_res.source,
        old_source=old_res.source,
        coverage=coverage(old_ifaces, new_ifaces),
        changes=additions(events) + [Change.from_finding(f, why) for f, why in dropped],
        interface_files={key: iface.source_file for key, iface in new_ifaces.items()},
        display_prefix=prefix,
    )


def _note_skipped_schemas(res: Resolution) -> None:
    """Name the bag schemas recorded without a definition, which are not checked."""
    if isinstance(res.vfs, McapTypeFS) and res.vfs.skipped:
        err_console.print(
            f"[dim]note: {len(res.vfs.skipped)} bag schema(s) have no recorded definition "
            f"and are not checked: {', '.join(res.vfs.skipped)}[/dim]"
        )


def _display_prefix(target_dir: Path) -> str:
    """Repo-root-relative prefix for a real-filesystem target, or ``""``."""
    top = git_toplevel(target_dir)
    if top is None:
        return ""
    rel = os.path.relpath(target_dir, top)
    return "" if rel == "." else rel


def _require_baseline(cov: Coverage, baseline: str, hint: str) -> None:
    """Exit 2 when the baseline is empty, naming ``baseline`` and how to resolve it.

    With no baseline interfaces every current one looks added, which is never a
    finding, so the check would pass without comparing anything.
    """
    if cov.baseline_empty:
        err_console.print(
            f"[red]error:[/red] {baseline} has no interfaces, so nothing was compared; {hint}"
        )
        raise typer.Exit(code=2)


def _exit_for(findings: list[Finding], exit_zero: bool, warnings_as_errors: bool) -> None:
    """Exit 1 if an unsuppressed finding fails the check, else 0."""
    if exit_zero:
        raise typer.Exit(code=0)
    failing = {"error", "warn"} if warnings_as_errors else {"error"}
    has_failure = any(f.severity in failing and not f.suppressed for f in findings)
    raise typer.Exit(code=1 if has_failure else 0)


def _write_summary(result: _Result, path: Path) -> None:
    """Append the Markdown report to ``path``; GitHub collects step summaries this way."""
    report = build_markdown(
        result.findings, result.new_source, result.old_source, result.coverage, result.changes
    )
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(report)
    except OSError as exc:
        err_console.print(f"[red]error:[/red] cannot write the summary to {str(path)!r}: {exc}")
        raise typer.Exit(code=2) from exc


def _emit(result: _Result, fmt: str, verbose: bool) -> None:
    findings, cov, changes = result.findings, result.coverage, result.changes
    if fmt == "json":
        doc = build_json(findings, coverage=cov, changes=changes, verbose=verbose)
        typer.echo(json.dumps(doc, indent=2))
    elif fmt == "github":
        typer.echo(cov.describe())
        if verbose:
            for change in by_location([*changes, *suppressed_changes(findings)]):
                rule = f"{change.rule} " if change.rule else ""
                line = f"{rule}{change.qualified_target}: {change.message} ({change.reason})"
                # A line break (e.g. in an allowlist reason) could start a
                # workflow command; commands are only read at line starts.
                typer.echo("not reported: " + " ".join(line.splitlines()))
        for line in build_github(findings, result.display_prefix, result.interface_files):
            typer.echo(line)
    else:
        render_text(findings, console, result.new_source, result.old_source, cov, changes, verbose)


@app.command()
def lint(
    target: Annotated[
        str | None,
        typer.Argument(help="Path, package name, or omit for the current workspace."),
    ] = None,
    fmt: Annotated[
        str, typer.Option("--format", help="Output format: text, json or github.")
    ] = "text",
    config_path: Annotated[
        Path | None, typer.Option("--config", help="Explicit config file.")
    ] = None,
    rules: Annotated[
        list[str] | None,
        typer.Option(
            "--rules",
            help="Rule severity override(s), e.g. RSL004=warn or RSL001=off "
            "(bare RSL### means =warn). Repeatable; beats config.",
        ),
    ] = None,
    exit_zero: Annotated[
        bool, typer.Option("--exit-zero", help="Exit 0 even when findings exist.")
    ] = False,
    warnings_as_errors: Annotated[
        bool,
        typer.Option("--warnings-as-errors", help="Exit 1 on warnings as well as errors."),
    ] = False,
    exclude: Annotated[
        list[str] | None,
        typer.Option("--exclude", help="Glob of packages/interfaces to skip."),
    ] = None,
) -> None:
    """Lint interface definitions in a single tree (no baseline)."""
    if fmt not in ("text", "json", "github"):
        err_console.print(f"[red]error:[/red] unknown format {fmt!r}")
        raise typer.Exit(code=2)

    try:
        overrides = _parse_rule_overrides(rules or [])
        res = _resolve_target(target)
        if not isinstance(res.vfs, RealFS):
            raise VfsError("lint target must be a directory or workspace")
        config = load_config(res.vfs.root, res.packages, config_path)
        packages = apply_exclude(res.packages, exclude or [])
        interfaces = load_interfaces(res.vfs, packages)
        cmake_rules = [rule for rule in all_lint_rules() if rule.check_cmake]
        cmake_listed = load_cmake_listed(
            res.vfs.root,
            [
                pkg
                for pkg in packages
                if any(
                    lint_severity(r.id, pkg.name, r.default_severity.value, config, overrides)
                    != "off"
                    for r in cmake_rules
                )
            ],
        )
    except (VfsError, ParseError, ConfigError) as exc:
        err_console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    findings = finalize_lint(
        lint_interfaces(interfaces, cmake_listed=cmake_listed), config, overrides
    )
    if fmt == "json":
        typer.echo(json.dumps(build_json(findings, advisories=False), indent=2))
    elif fmt == "github":
        for line in build_github(findings, _display_prefix(res.vfs.root)):
            typer.echo(line)
    else:
        render_lint(findings, console, res.source)

    _exit_for(findings, exit_zero, warnings_as_errors)


def _parse_rule_overrides(items: list[str]) -> dict[str, str]:
    """Parse ``--rules RSL004=warn`` items (bare ``RSL###`` means ``=warn``)."""
    valid = {rule.id for rule in all_lint_rules()}
    out: dict[str, str] = {}
    for item in items:
        rule_id, _, severity = item.partition("=")
        rule_id = rule_id.strip()
        severity = severity.strip() or "warn"
        if rule_id not in valid:
            raise ConfigError(f"--rules: unknown lint rule {rule_id!r}")
        if severity not in ("off", "warn", "error"):
            raise ConfigError(f"--rules: invalid severity {severity!r} for {rule_id}")
        out[rule_id] = severity
    return out


@app.command()
def fmt(
    target: Annotated[
        str | None,
        typer.Argument(help="Path, package name, or omit for the current workspace."),
    ] = None,
    check_only: Annotated[
        bool, typer.Option("--check", help="Report files that need formatting; do not write.")
    ] = False,
    exclude: Annotated[
        list[str] | None,
        typer.Option("--exclude", help="Glob of packages/interfaces to skip."),
    ] = None,
) -> None:
    """Canonically format interface files (idempotent, comment-preserving)."""
    try:
        res = _resolve_target(target)
        if not isinstance(res.vfs, RealFS):
            raise VfsError("fmt target must be a directory or workspace")
        packages = apply_exclude(res.packages, exclude or [])
        changed: list[str] = []
        for pkg in packages:
            for ref in pkg.interfaces:
                original = res.vfs.read_text(ref.path)
                formatted = format_text(original, ref.path)
                if formatted != original:
                    changed.append(ref.path)
                    if not check_only:
                        (res.vfs.root / ref.path).write_text(formatted, encoding="utf-8")
    except (VfsError, ParseError) as exc:
        err_console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    verb = "would reformat" if check_only else "reformatted"
    for path in changed:
        console.print(f"{verb} {path}")
    if check_only:
        if changed:
            console.print(f"[yellow]{len(changed)} file(s) need formatting[/yellow]")
            raise typer.Exit(code=1)
        console.print("[green]all files formatted[/green]")
        raise typer.Exit(code=0)
    console.print(f"{len(changed)} file(s) reformatted")
    raise typer.Exit(code=0)


@app.command()
def freeze(
    target: Annotated[
        str | None,
        typer.Argument(help="Path, package name, or omit for the current workspace."),
    ] = None,
    output: Annotated[Path, typer.Option("-o", "--output", help="Lockfile path to write.")] = Path(
        "roschema.lock"
    ),
    exclude: Annotated[
        list[str] | None,
        typer.Option("--exclude", help="Glob of packages/interfaces to skip."),
    ] = None,
) -> None:
    """Write a roschema.lock baseline (canonical text + sha256 per interface)."""
    try:
        res = _resolve_target(target)
        interfaces = load_interfaces(res.vfs, apply_exclude(res.packages, exclude or []))
    except (VfsError, ParseError) as exc:
        err_console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    output.write_text(build_lock(interfaces, __version__), encoding="utf-8")
    console.print(f"wrote {len(interfaces)} interface(s) to {output}")


@app.command()
def explain(
    rule_id: Annotated[str, typer.Argument(metavar="RULE", help="Rule ID, e.g. RS003.")],
) -> None:
    """Describe a rule: what it reports, its levels, rationale and an example."""
    rule = find_rule(rule_id)
    if rule is None:
        ids = [r.id for r in all_rules()] + [r.id for r in all_lint_rules()]
        close = difflib.get_close_matches(rule_id.upper(), ids, n=1)
        hint = f"; did you mean {close[0]}?" if close else ""
        err_console.print(f"[red]error:[/red] unknown rule {rule_id!r}{hint}")
        raise typer.Exit(code=2)
    console.print(Markdown(render_rule(rule)))
    console.print(f"\n{docs_url(rule.id)}")


@app.command()
def ls(
    target: Annotated[
        str | None,
        typer.Argument(help="Path, package name, or omit for the current workspace."),
    ] = None,
    json_out: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
    exclude: Annotated[
        list[str] | None,
        typer.Option("--exclude", help="Glob of packages/interfaces to skip."),
    ] = None,
) -> None:
    """List discovered interface packages and the source they came from."""
    try:
        resolution = _resolve_target(target)
    except VfsError as exc:
        err_console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    packages = apply_exclude(resolution.packages, exclude or [])
    resolution = Resolution(vfs=resolution.vfs, packages=packages, source=resolution.source)

    if json_out:
        typer.echo(json.dumps(_to_json(resolution), indent=2))
        return
    _print_text(resolution)


def _to_json(resolution: Resolution) -> dict[str, object]:
    return {
        "source": resolution.source,
        "packages": [
            {
                "name": pkg.name,
                "path": pkg.path,
                "interfaces": [
                    {"kind": ref.kind, "name": ref.name, "path": ref.path} for ref in pkg.interfaces
                ],
            }
            for pkg in resolution.packages
        ],
    }


def _print_text(resolution: Resolution) -> None:
    console.print(f"[bold]source:[/bold] {resolution.source}")
    if not resolution.packages:
        console.print("[yellow]no interface packages found[/yellow]")
        return
    total = 0
    for pkg in resolution.packages:
        console.print(f"\n[bold cyan]{pkg.name}[/bold cyan]  [dim]{pkg.path}[/dim]")
        for ref in pkg.interfaces:
            console.print(f"  {ref.kind:<7} {ref.name}  [dim]{ref.path}[/dim]")
            total += 1
    plural = "interface" if total == 1 else "interfaces"
    console.print(f"\n[dim]{len(resolution.packages)} package(s), {total} {plural}[/dim]")


if __name__ == "__main__":  # pragma: no cover
    app()
