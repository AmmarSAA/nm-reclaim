"""nm-reclaim: reclaim disk space from node_modules and move projects to pnpm.

For every project (a folder with package.json and node_modules) under the given roots:

* ACTIVE projects (source changed within --active-days):
    pnpm import (pnpm-lock.yaml from package-lock.json / yarn.lock / npm-shrinkwrap.json),
    delete node_modules, then pnpm install into one shared content-addressed store.
* STALE projects: delete node_modules only. Any install brings it back later.

Source files, package.json and existing lockfiles are never modified.
Nothing changes unless you pass --apply.
"""
from __future__ import annotations

import argparse
import csv
import fnmatch
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, asdict
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None

__all__ = ["main"]

DEFAULT_SKIP = [
    "node_modules", ".git", ".hg", ".svn", ".next", ".nuxt", ".svelte-kit", ".turbo",
    ".output", "dist", "build", "out", "coverage", ".cache", ".parcel-cache",
    ".venv", "venv", "__pycache__", "vendor", ".pnpm-store", ".yarn", ".idea", ".vscode",
]
LOCKFILES = ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock")
CONFIG_NAMES = ("nm-reclaim.toml", ".nm-reclaim.toml")
IS_WINDOWS = os.name == "nt"


# --------------------------------------------------------------------------- config
@dataclass
class Config:
    roots: list[str] = field(default_factory=lambda: ["."])
    mode: str = "auto"              # auto | delete | convert
    active_days: int = 90
    min_size_mb: float = 0.0
    store_dir: str | None = None    # None = auto (same drive as each project on Windows)
    install: bool = True
    exclude: list[str] = field(default_factory=list)   # glob patterns on project path
    include: list[str] = field(default_factory=list)   # if set, only matching projects
    skip_dirs: list[str] = field(default_factory=lambda: list(DEFAULT_SKIP))
    skip_dirty_git: bool = False
    pnpm: str = "pnpm"
    log: str | None = None          # .csv or .json; default: ./nm-reclaim-<timestamp>.csv
    apply: bool = False
    yes: bool = False
    quiet: bool = False
    interactive: bool = False       # pick projects from a numbered list
    trash: bool = False             # move node_modules to the Recycle Bin / Trash instead of deleting
    jobs: int = 1                   # projects processed in parallel


def load_config_file(path: Path | None) -> dict:
    if path is None:
        for name in CONFIG_NAMES:
            if Path(name).is_file():
                path = Path(name)
                break
    if path is None:
        return {}
    if tomllib is None:
        sys.exit("Config files need Python 3.11+ (tomllib).")
    with open(path, "rb") as f:
        data = tomllib.load(f)
    data = data.get("nm-reclaim", data)
    return {k.replace("-", "_"): v for k, v in data.items()}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nm-reclaim",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    S = argparse.SUPPRESS  # unset flags fall back to the config file, then defaults
    p.add_argument("roots", nargs="*", default=S, help="folders to scan (default: current folder)")
    p.add_argument("-c", "--config", type=Path, default=None,
                   help=f"TOML config file (default: {CONFIG_NAMES[0]} in the current folder if present)")
    p.add_argument("--mode", choices=["auto", "delete", "convert"], default=S,
                   help="auto: convert active, delete stale (default); delete: only delete node_modules; "
                        "convert: convert every project")
    p.add_argument("--active-days", type=int, default=S, help="age cutoff for 'active' projects (default 90)")
    p.add_argument("--min-size", dest="min_size_mb", type=float, default=S,
                   help="skip node_modules smaller than this many MB")
    p.add_argument("--store-dir", default=S,
                   help="pnpm store location (default: <drive>:\\.pnpm-store on Windows so hard links work, "
                        "pnpm's own default elsewhere)")
    p.add_argument("--no-install", dest="install", action="store_false", default=S,
                   help="convert and delete, but don't run pnpm install")
    p.add_argument("--exclude", action="append", default=S, metavar="GLOB",
                   help="skip projects whose path matches (repeatable), e.g. '*/legacy/*'")
    p.add_argument("--include", action="append", default=S, metavar="GLOB",
                   help="only process projects whose path matches (repeatable)")
    p.add_argument("--skip-dirty-git", action="store_true", default=S,
                   help="don't convert projects with uncommitted git changes")
    p.add_argument("--pnpm", default=S, help="pnpm executable (default: pnpm)")
    p.add_argument("--log", default=S, help="write a report to this .csv or .json file")
    p.add_argument("--apply", action="store_true", default=S, help="actually make changes (default: dry run)")
    p.add_argument("-y", "--yes", action="store_true", default=S, help="don't ask for confirmation with --apply")
    p.add_argument("-q", "--quiet", action="store_true", default=S, help="only print the summary")
    p.add_argument("-i", "--interactive", action="store_true", default=S,
                   help="choose which projects to process from a numbered list")
    p.add_argument("--trash", action="store_true", default=S,
                   help="move node_modules to the Recycle Bin/Trash instead of deleting "
                        "(space is only freed once you empty it)")
    p.add_argument("-j", "--jobs", type=int, default=S, help="process N projects in parallel (default 1)")
    p.add_argument("--version", action="version", version="%(prog)s 1.1.0")
    return p


def resolve_config(argv: list[str] | None) -> Config:
    args = vars(build_parser().parse_args(argv))
    cfg_path = args.pop("config")
    merged = {**load_config_file(cfg_path), **args}
    known = Config.__dataclass_fields__
    unknown = set(merged) - set(known)
    if unknown:
        sys.exit(f"Unknown config option(s): {', '.join(sorted(unknown))}")
    return Config(**merged)


# --------------------------------------------------------------------------- filesystem
def fs_path(p: Path) -> str:
    """Absolute path; on Windows with the \\\\?\\ prefix so deep node_modules trees work."""
    s = str(p.resolve())
    if IS_WINDOWS and not s.startswith("\\\\?\\"):
        s = "\\\\?\\UNC\\" + s[2:] if s.startswith("\\\\") else "\\\\?\\" + s
    return s


def dir_size(p: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(fs_path(p)):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def last_source_change(project: Path, skip: set[str]) -> float:
    newest = 0.0
    for root, dirs, files in os.walk(project):
        dirs[:] = [d for d in dirs if d not in skip]
        for f in files:
            try:
                newest = max(newest, os.stat(os.path.join(root, f)).st_mtime)
            except OSError:
                pass
    return newest


def find_projects(roots: list[str], skip: set[str]):
    seen: set[str] = set()
    for r in roots:
        for root, dirs, files in os.walk(r):
            if "package.json" in files and "node_modules" in dirs:
                key = os.path.normcase(os.path.abspath(root))
                if key not in seen:
                    seen.add(key)
                    yield Path(root)
            dirs[:] = [d for d in dirs if d not in skip]


def _on_rm_error(func, path, _exc):
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def remove_tree(p: Path) -> None:
    target = fs_path(p)
    if sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=_on_rm_error)
    else:  # pragma: no cover
        shutil.rmtree(target, onerror=_on_rm_error)
    if os.path.exists(target):
        raise OSError("some files could not be removed (in use?)")


def move_to_trash(p: Path) -> None:
    """Send a folder to the Recycle Bin (Windows) or Trash (macOS/Linux)."""
    try:
        from send2trash import send2trash  # optional dependency, works everywhere
        send2trash(str(p.resolve()))
        return
    except ImportError:
        pass
    if IS_WINDOWS:
        script = ("Add-Type -AssemblyName Microsoft.VisualBasic; "
                  "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory("
                  "$env:NMR_TARGET, 'OnlyErrorDialogs', 'SendToRecycleBin')")
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                           env={**os.environ, "NMR_TARGET": str(p.resolve())},
                           capture_output=True, text=True)
        if r.returncode != 0 or p.exists():
            raise OSError((r.stderr or "could not move to Recycle Bin").strip().splitlines()[-1])
        return
    tool = shutil.which("gio") or shutil.which("trash")
    if tool is None:
        raise OSError("no trash tool found; pip install send2trash")
    cmd = [tool, "trash", str(p)] if tool.endswith("gio") else [tool, str(p)]
    if subprocess.run(cmd, capture_output=True).returncode != 0 or p.exists():
        raise OSError("could not move to Trash")


def parse_selection(text: str, n: int) -> list[int]:
    """'1,3,5-7' / 'all' / '' -> sorted 0-based indices within range."""
    text = text.strip().lower()
    if text in ("all", "a", "*"):
        return list(range(n))
    picked: set[int] = set()
    for part in text.replace(" ", ",").split(","):
        if not part:
            continue
        lo, _, hi = part.partition("-")
        try:
            a, b = int(lo), int(hi or lo)
        except ValueError:
            raise ValueError(f"not a number or range: {part!r}") from None
        picked.update(i - 1 for i in range(min(a, b), max(a, b) + 1) if 1 <= i <= n)
    return sorted(picked)


def default_store_for(project: Path) -> str | None:
    if not IS_WINDOWS:
        return None
    drive = project.resolve().drive
    return f"{drive}\\.pnpm-store" if drive else None


def run(cmd: list[str], cwd: Path) -> tuple[bool, str]:
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", shell=IS_WINDOWS)
    except FileNotFoundError:
        return False, f"{cmd[0]} not found"
    tail = (r.stdout + r.stderr).strip().splitlines()[-3:]
    return r.returncode == 0, " | ".join(tail)


def git_dirty(project: Path) -> bool:
    ok, out = run(["git", "status", "--porcelain"], project)
    return ok and bool(out.strip())


def matches(path: Path, patterns: list[str]) -> bool:
    s = path.as_posix()
    return any(fnmatch.fnmatch(s, pat.replace("\\", "/")) for pat in patterns)


# --------------------------------------------------------------------------- main
@dataclass
class Row:
    project: str
    node_modules_mb: float
    age: str
    action: str
    status: str = "planned"
    note: str = ""


def plan_action(cfg: Config, active: bool) -> str:
    convert = cfg.mode == "convert" or (cfg.mode == "auto" and active)
    if not convert:
        return "delete"
    return "convert" if not cfg.install else "convert+install"


def process(cfg: Config, proj: Path, row: Row) -> int:
    """Apply the plan to one project. Returns bytes freed."""
    nm = proj / "node_modules"
    converting = row.action.startswith("convert")
    store = cfg.store_dir or default_store_for(proj)
    store_args = ["--store-dir", store] if store else []

    if converting and cfg.skip_dirty_git and git_dirty(proj):
        row.status, row.note = "skipped", "uncommitted git changes"
        return 0
    if converting and not (proj / "pnpm-lock.yaml").exists() and any((proj / f).exists() for f in LOCKFILES):
        ok, row.note = run([cfg.pnpm, "import"], proj)  # `pnpm import` takes no --store-dir
        if not ok:
            row.status = "import failed, node_modules kept"
            return 0
    try:
        move_to_trash(nm) if cfg.trash else remove_tree(nm)
    except OSError as e:
        row.status = f"delete failed: {e}"
        return 0
    row.status = "node_modules moved to trash" if cfg.trash else "node_modules deleted"
    freed = int(row.node_modules_mb * 1024 * 1024)
    if converting and cfg.install:
        ok, row.note = run([cfg.pnpm, "install", *store_args], proj)
        row.status += "; pnpm install " + ("ok" if ok else "FAILED")
    return freed


def write_log(path: Path, rows: list[Row]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".json":
        path.write_text(json.dumps([asdict(r) for r in rows], indent=2), encoding="utf-8")
    else:
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(Row.__dataclass_fields__.keys())
            w.writerows([list(asdict(r).values()) for r in rows])


def human(mb: float) -> str:
    return f"{mb / 1024:.2f} GB" if mb >= 1024 else f"{mb:.0f} MB"


def main(argv: list[str] | None = None) -> int:
    cfg = resolve_config(argv)
    say = (lambda *a, **k: None) if cfg.quiet else print
    skip = set(cfg.skip_dirs)
    cutoff = time.time() - cfg.active_days * 86400
    missing = [r for r in cfg.roots if not os.path.isdir(r)]
    if missing:
        sys.exit(f"Not a folder: {', '.join(missing)}")
    if cfg.apply and cfg.mode != "delete" and shutil.which(cfg.pnpm) is None:
        sys.exit(f"'{cfg.pnpm}' was not found. Install pnpm (npm i -g pnpm) or use --mode delete.")

    if cfg.jobs < 1:
        sys.exit("--jobs must be 1 or more")

    say(f"[{'APPLY' if cfg.apply else 'DRY RUN'}] mode={cfg.mode} active<={cfg.active_days}d "
        f"jobs={cfg.jobs} roots={cfg.roots}")
    candidates = [p for p in find_projects(cfg.roots, skip)
                  if not (cfg.include and not matches(p, cfg.include))
                  and not (cfg.exclude and matches(p, cfg.exclude))]

    def measure(proj: Path) -> tuple[Path, Row] | None:
        mb = dir_size(proj / "node_modules") / (1024 * 1024)
        if mb < cfg.min_size_mb:
            return None
        active = last_source_change(proj, skip) >= cutoff
        return proj, Row(str(proj), round(mb, 1), "active" if active else "stale", plan_action(cfg, active))

    with ThreadPoolExecutor(max_workers=cfg.jobs) as pool:
        rows = [r for r in pool.map(measure, candidates) if r]

    rows.sort(key=lambda t: t[1].node_modules_mb, reverse=True)
    for i, (_, r) in enumerate(rows, 1):
        say(f"  {i:>4}. {human(r.node_modules_mb):>9}  {r.age:<6}  {r.action:<16} {r.project}")

    if cfg.interactive and rows:
        while True:
            ans = input("\nWhich projects? (e.g. 1,3,5-8, 'all', or Enter for none) ")
            try:
                keep = parse_selection(ans, len(rows))
                break
            except ValueError as e:
                print(e)
        rows = [rows[i] for i in keep]
        if not rows:
            print("Nothing selected. Nothing was changed.")
            return 1

    total_mb = sum(r.node_modules_mb for _, r in rows)
    n_conv = sum(r.action.startswith("convert") for _, r in rows)
    say(f"\n{len(rows)} projects, {human(total_mb)} in node_modules "
        f"({n_conv} to convert, {len(rows) - n_conv} to delete only).")

    if cfg.apply and rows:
        if not cfg.yes:
            verb = "Move to the Recycle Bin/Trash" if cfg.trash else "Permanently delete"
            ans = input(f"{verb} {len(rows)} node_modules folders ({human(total_mb)})? [y/N] ")
            if ans.strip().lower() not in ("y", "yes"):
                print("Cancelled. Nothing was changed.")
                return 1
        lock, done, freed = threading.Lock(), 0, 0

        def work(item: tuple[Path, Row]) -> None:
            nonlocal done, freed
            proj, r = item
            got = process(cfg, proj, r)
            with lock:
                done += 1
                freed += got
                note = f" - {r.note}" if r.note and "ok" not in r.status else ""
                say(f"  [{done}/{len(rows)}] {r.status}{note}  {r.project}")

        with ThreadPoolExecutor(max_workers=cfg.jobs) as pool:
            list(pool.map(work, rows))
        failed = [r for _, r in rows if "fail" in r.status.lower()]
        where = " (empty the Recycle Bin/Trash to get the space back)" if cfg.trash else ""
        print(f"\nFreed about {human(freed / (1024 * 1024))}{where}. {len(failed)} problem(s).")
    elif not cfg.apply:
        print("Dry run: nothing was changed. Add --apply to do it.")

    log = Path(cfg.log) if cfg.log else Path(f"nm-reclaim-{time.strftime('%Y%m%d-%H%M%S')}.csv")
    write_log(log, [r for _, r in rows])
    say(f"Report: {log.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
