# nm-reclaim

Every JavaScript project keeps its own `node_modules`, so the same packages end up copied
dozens of times across your disk. `nm-reclaim` finds them all and frees that space:

- **Active projects** (changed recently) are moved to [pnpm](https://pnpm.io): your npm/Yarn
  lockfile is imported, `node_modules` is rebuilt from pnpm's shared store, and each package
  version is stored on disk only once.
- **Stale projects** just get `node_modules` deleted. `pnpm install` / `npm install` brings it
  back whenever you open the project again.

It never touches your source files, `package.json` or existing lockfiles, and it changes
nothing unless you pass `--apply`.

## Install

Needs Python 3.11+ and, for converting, [pnpm](https://pnpm.io/installation).

```bash
npx github:AmmarSAA/nm-reclaim --help    # no install; Node runs the bundled Python CLI
# or
pipx install git+https://github.com/AmmarSAA/nm-reclaim
# or, from a clone:
pip install .
# or run without installing:
python -m nm_reclaim --help        # from the src/ folder
```

## Usage

```bash
nm-reclaim ~/code                      # dry run: show what would happen
nm-reclaim ~/code --apply              # do it (asks for confirmation)
nm-reclaim ~/code --mode delete --apply -y        # just wipe node_modules, no prompt
nm-reclaim ~/code --active-days 30 --min-size 100 # tighter selection
nm-reclaim ~/code --exclude "*/clients/*" --skip-dirty-git
nm-reclaim ~/code -i --apply           # pick projects from a numbered list
nm-reclaim ~/code --trash --apply      # Recycle Bin / Trash instead of permanent delete
nm-reclaim ~/code --jobs 4 --apply     # 4 projects at a time
```

Example dry run:

```
[DRY RUN] mode=auto active<=90d roots=['F:/Dev Projects']
    3.55 GB  stale   delete           F:\Dev Projects\shop\storefront
    1.20 GB  stale   delete           F:\Dev Projects\lms\website
  573 MB     active  convert+install  F:\Dev Projects\portal\frontend
...
107 projects, 24.90 GB in node_modules (44 to convert, 63 to delete only).
Dry run: nothing was changed. Add --apply to do it.
```

Each run writes a report (`.csv` by default, or `.json` with `--log report.json`).

## Options

| Flag | Default | What it does |
|---|---|---|
| `roots` | `.` | Folders to scan |
| `--mode auto\|delete\|convert` | `auto` | `auto` converts active projects and deletes the rest |
| `--active-days N` | `90` | A project is active if any source file changed in the last N days |
| `--min-size MB` | `0` | Skip small `node_modules` |
| `--store-dir PATH` | auto | pnpm store. On Windows defaults to `<drive>:\.pnpm-store` so hard links work |
| `--no-install` | | Convert and delete, but don't run `pnpm install` |
| `--include GLOB` / `--exclude GLOB` | | Filter projects by path (repeatable) |
| `--skip-dirty-git` | off | Don't convert repos with uncommitted changes |
| `--pnpm PATH` | `pnpm` | pnpm executable |
| `--log FILE` | timestamped `.csv` | Report file (`.csv` or `.json`) |
| `--apply` | off | Actually make changes |
| `-y, --yes` | off | Skip the confirmation prompt |
| `-i, --interactive` | off | Choose projects from the numbered list (`1,3,5-8`, `all`) |
| `--trash` | off | Move `node_modules` to the Recycle Bin/Trash (space is freed when you empty it) |
| `-j, --jobs N` | `1` | Scan and process N projects in parallel |
| `-c, --config FILE` | `./nm-reclaim.toml` | Config file; flags override it |

All options can live in a config file. See [`nm-reclaim.example.toml`](nm-reclaim.example.toml).

## Good to know

- Converting adds a `pnpm-lock.yaml` to each active project. Your old lockfile stays, so
  teammates or CI still on npm keep working.
- pnpm is stricter than npm: a project that imports a package it never listed in
  `package.json` can fail after converting. Add the missing dependency and reinstall.
- Deleted `node_modules` skip the recycle bin unless you pass `--trash`. They're always
  reinstallable, but run a dry run first and read the list. `--trash` uses
  [send2trash](https://pypi.org/project/send2trash/) if installed, otherwise the Windows Recycle
  Bin or `gio trash` / `trash` on Linux.
- Windows long paths (deep `node_modules` trees) are handled.

## License

MIT
