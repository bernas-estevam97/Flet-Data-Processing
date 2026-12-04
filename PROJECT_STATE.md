# MotoRater Data Processing App - Project State & Cold Memory Checkpoint

> **Date Updated**: November 25, 2026
> **Status**: Fully operational
> **Environment**: Python 3.10+ managed by `uv` (`.venv`, `uv.lock`)
> **Framework**: Flet 1.0.4 (Desktop UI) | Pandas | SciPy | rustpy-xlsxwriter

---

## 1. Project Overview

The **MotoRater Data Processing & Analysis Application** is a modular desktop GUI app built with Python and Flet. It processes kinematic data output from MotoRater experimental hardware by bulk-filtering raw Excel workbooks, extracting descriptive statistical metrics (Mean, Std, Median, Min, Max, IQR, P5-P95 Range, Time Duration), supporting dynamic filename tag parsing, and merging multi-sheet Excel files.

---

## 2. Directory & File Structure

```
Flet-Data-Processing/
├── pyproject.toml              # Dependencies + [tool.flet] build config (app path = src, icon = assets/icon.ico)
├── uv.lock                     # Locked dependency versions (git-ignored)
├── requirements.txt            # pip-style dependency list
├── commands.txt                # Setup / run / build commands (git-ignored)
├── PROJECT_STATE.md            # This file
├── src/
│   ├── main.py                 # Entry point: layout, NavigationRail, sidebar controls, --run-task dispatch
│   ├── process_manager.py      # Task launching (subprocess or in-process thread), force stop, worker_count()
│   ├── filter_settings.py      # v2 filter constants + settings_rows() (no heavy imports; shared by ex_filtering and the UI)
│   ├── ex_filtering.py         # Raw data filtering v2 (kinematics rebuilt from positions, auto floor, swing threshold, QC columns)
│   ├── desc_analysis.py        # Descriptive statistics (subject trial grouping, metric calculations)
│   ├── desc_analysis_aio.py    # Tagged statistics (filename tag parser, Timepoint from week tags via configurable start week + interval)
│   ├── merge_excel.py          # Vertical merge of identically structured Excel files
│   ├── assets/                 # icon.ico, icon.png, splash_android.png (+ *_old / *_default variants)
│   ├── ui/
│   │   ├── theme.py            # AppColors semantic tokens, button_hover_style, create_card()
│   │   ├── terminal.py         # Live log terminal with text selection & Copy Logs button
│   │   └── views/
│   │       ├── tutorial_view.py  # In-app guide (Steps 1-4, Sidebar Controls, help card with website link)
│   │       ├── filtering_view.py # Filtering UI (Experiment Setup, Floor & Height + conditional Camera, Paw Swing, Output, read-only Advanced Filter Settings)
│   │       ├── stats_view.py     # Descriptive statistics UI (grouping switch)
│   │       ├── stats_aio_view.py # AIO statistics UI (column headers, tag dropdown, timepoint schedule)
│   │       └── merge_view.py     # Excel merger UI (selected files list with per-file remove)
│   └── legacy_v1/              # Archived monolithic V1 app, kept for reference
```

---

## 3. Key Features & Technical Solutions

### A. Modular Flet Architecture (Flet 1.0.4)
- All UI lives in `src/ui/views/`; `main.py` only builds the shell (NavigationRail, sidebar, theme).
- Upgrading to Flet 1.0.4 fixed a stray `flet` folder being created in the user's Documents folder.
- Keep `flet-cli`, `flet-desktop` and `flet-web` (dev group) on the same version as `flet`.

### B. Theme & UX
- Material 3 adaptive tokens in `AppColors` for contrast in Light and Dark themes.
- Pointer cursor on hover: reuse `button_hover_style` (`ft.ButtonStyle(mouse_cursor=ft.MouseCursor.CLICK)`) from `ui/theme.py` for any new button. NavigationRail destinations are wrapped in `ft.GestureDetector`.
- Reset buttons (`ft.Icons.RESTART_ALT`) beside path fields; merge view lists each selected file with an `[X]` remove button.
- Terminal logs are in `ft.SelectionArea`; Copy Logs uses `await ft.Clipboard().set(...)`.

### C. Task Execution Model (`process_manager.py`)
- `start_task(script, args)` picks how to run a processing script:
  - **Dev run / `flet pack` exe**: spawns a child process. In a PyInstaller exe, `main.py` relaunches itself with `--run-task <script>` (`RUN_TASK_FLAG`) and dispatches to `task_main(script)`.
  - **`flet build` app**: Python is embedded in the Flutter exe and cannot spawn processes, so the script runs in a thread (`InProcessTask`) that mimics `asyncio.subprocess.Process`. Its pool falls back to `ThreadPoolExecutor`, which is much slower (about 5x on filtering).
- In `main.py`, `freeze_support()` and the `--run-task` dispatch run before `import flet` and the UI views, so exe child processes (task + pool workers) skip those imports. Keep them at the top.
- Packed exe: the first run after a build (or reboot) is much slower (measured 18 s vs 3.7 s wall for 20 files) because Windows Defender scans the new exe/DLLs and the disk cache is cold. Later runs are as fast as `flet run`.
- `can_spawn_processes()` detects which mode is possible.
- Windows children start with `BELOW_NORMAL_PRIORITY_CLASS` (inherited by pool workers) so the PC stays responsive.
- POSIX children start with `start_new_session=True`, so Force Stop's `os.killpg` kills the task tree and not the GUI (fixed Linux/macOS bug).
- Force Stop: Windows uses `taskkill /F /T /PID`; in-process tasks stop at their next print.

### D. Parallel / Sequential Mode
- Sidebar switch in `main.py` sets env var `MOTORATER_SEQUENTIAL` (`SEQUENTIAL_ENV`); child processes inherit it.
- `worker_count(n_tasks)` is used by `ex_filtering.py`, `desc_analysis.py` and `desc_analysis_aio.py`:
  - Sequential: 1 worker.
  - Parallel: `cores - 2` (or `cores - 1` when 4 cores or fewer), never more than the number of files.
- The setting applies to the next task started, not to a running task.
- This replaces the older `total_cores - 4` tuning for external drives.

### E. Fast Excel Writing in Filtering (`ex_filtering.py`)
- Output is written with `rustpy_xlsxwriter.write_worksheets(...)` (Rust-based) from row dicts built by `records(df)`. About 4-7x faster than `DataFrame.to_excel`.
- Output values match the old pandas writer, except tiny differences at the 17th significant digit.
- **Keep Positions Sheet** switch (`keep_positions` "yes"/"no", CLI argument 8): when off, the raw `Positions (used)` sheet is skipped, making filtering about 2x faster.
- `flet pack` needs `--pyinstaller-build-args="--copy-metadata=rustpy-xlsxwriter"`, otherwise the packed exe crashes on import (see `commands.txt`).
- Remaining floor: reading is about 0.5 s per file. Bigger gains would need a different output format (CSV/Parquet), which would change the downstream pipeline.
- Statistics scripts still write with pandas + `xlsxwriter`; merge uses `openpyxl`.

### E2. Filtering Logic v2 (`ex_filtering.py`, ported from `optimized_excel_filtering_v2.py`)
- `kinematics_from_positions()` rebuilds every Kinematics column with a known formula (`Y_METRICS`, `DIST_METRICS`, `ANGLE_METRICS`, paw `Vx/Vy/Speed/Ax/Ay/|Acc|` via Savitzky-Golay window 5 order 2) from `Positions (used)`. The source sheet's MAD outlier filter cuts swing peaks. Columns without a formula are kept from the sheet and listed as a warning.
- Height/Clearance/Drag columns are found by name (`height_columns()`); upside-down (right) view = column mean > 0.3.
- Floor: `auto` = 10th percentile of left hind toe Y (90th of |right|) inside the movement window (before the height cutoff); `fixed` = `SUBTRACTION_MAP` / `OFFSET_MAP`.
- Swing threshold: paw kinematic values are blanked where that paw's speed <= threshold. Defaults `SWING_SPEED_BY_EXPERIMENT` (groundwalk/gridwalk 0.1, beamwalk 0.03, else 0.1). All v2 constants (swing defaults, jump/spike/body-check limits, nose exit rules, floor percentile, warning thresholds, `HEIGHT_CUTOFF_X`) live in `filter_settings.py`, imported by both `ex_filtering.py` and the UI, so they cannot drift. `settings_rows(animal)` feeds the Advanced Filter Settings panel and the Tutorial table.
- Stats rows: Mean, Std, Median, Min, Max, `IQR`, `P5-P95 Range` (replaced Max_Normalized_Mean and CV on Nov 25, 2026: ratio stats are invalid for signed/near-zero data). `desc_analysis*.py` read rows by name (`iqr`, `p5-p95 range`).
- UI: Camera Settings sits in the Floor card and is visible only when floor = fixed (it only selects `SUBTRACTION_MAP` / `OFFSET_MAP` keys). Height cutoff: right hind toe (`/Feature/Paw/Tao/Hind/Right_X`) X >= `HEIGHT_CUTOFF_X` (-0.020 m), same for both cameras (Nov 25, 2026; was left toe, -0.016 old / 0 new). Species and Experiment stay in Experiment Setup (they set the jump limit and swing default in auto mode too).
- v2.1 beam fixes (Dec 1, 2026): `beam_lines` retries a view with < `BEAM_MIN_FRAMES` standing frames at `BEAM_STILL_RETRY_M` (1 mm/frame) and returns `(right, left, defaulted, retried)`; when a view has no floor/beam line its height columns are blanked (NaN) instead of left as raw coordinates. Stats rows kept as IQR/P5-P95 (the standalone script still has the old Max_Normalized_Mean/CV).
- QC columns per file: `QC Tracked Frames (%)`, `QC Hind Ahead of Front (%)`, `QC Step Length SD (Left/Right) (m)`.
- CLI args: `input choice animal experiment old/new output height_cutoff keep_positions floor_mode(auto/fixed) swing_speed` (last two optional; empty swing = experiment default).
- Original standalone `optimized_excel_filtering_v2.py` (repo root, untracked) gives identical Kinematics output; verified on 6 SCA2-Q129 beam/footprint files.

### F. Excel Reading & Lock Files
- Readers try engines in order `calamine` ➔ `openpyxl` ➔ default.
- Excel lock files (`~$...xlsx`) are excluded when listing files and skipped in the per-file extractors.
- Already filtered files (`_filtered.xlsx`) are skipped by filtering.

### G. AIO Tagging (`desc_analysis_aio.py`)
- UI flow (`stats_aio_view.py`): user first creates column headers (chips, deletable; "Ids"/"Timepoint" reserved), then adds tags found in file names and assigns each to a header via dropdown. Deleting a header deletes its tags.
- Each tag maps a filename code to a column (e.g. `WT` ➔ `Experimental Group`, `F` ➔ `Gender`). Tags are sent as JSON ordered by header creation order, which sets output column order.
- Week parts like `44W` become a `Timepoint` column via `week_to_timepoint(weeks, start_week, interval)`: `(weeks - start_week) // interval + 1`. Defaults start 4W, every 4W (`44W` ➔ `11`, same as the old weeks / 4). Off-schedule weeks print a `[WARNING]`.
- Timepoint parts like `T1` map straight to the timepoint number (`T1` = first timepoint week = `1`), checked before week parts.
- Terminal editions at repo root (untracked): `descriptive_statistics.py` mirrors `desc_analysis.py`, `descriptive_stats_AIO.py` mirrors `desc_analysis_aio.py`. Same parsing and output, prompts only, no `process_manager` import (ID helpers inlined as copies of the `process_manager` ones).
- ID parsing lives in `process_manager.parse_file_id()` (shared by both stats scripts and the UI previews): cut at `_out_` if present, else drop the extension and a trailing `_filtered`; strip dates; `base_id` drops the trial number; `pure_base_id` also drops tags, `nnW` and `Tn`. Tags match whole `_`-bounded text, ignoring case, longest first, so tags with `_` (e.g. `Sh_ERCC6`) work. The cell value is the code as typed (the AIO view no longer uppercases codes).
- ID text removal: `strip_id_text()` deletes comma-separated text (literal, ignoring case) from the final Id after tag parsing, tidies `_`, and keeps the original if the result is empty. UI: "Text to remove from IDs" field with a live preview (`preview_ids()`, file names only, no Excel reads); passed as `desc_analysis.py` argv[6] / `desc_analysis_aio.py` argv[9]. Terminal: `ask_id_removals()` loop before extraction (`reset` undoes, Enter accepts). Self-checks: `desc_analysis_aio.py --selftest`.
- Both `desc_analysis.py` and `desc_analysis_aio.py` strip date parts (`_\d{1,4}[.-]\d{1,2}[.-]\d{1,4}`, e.g. `_09.07.26`) from the Id before the trial-number regex, which would otherwise remove `_09` from the date.
- Schedule comes from the "Timepoint Schedule" card (first week, weeks between timepoints) with a live mapping preview.
- CLI args: `input output experiment tags_json group(y/n) start_week interval file_name` (last three optional, default 4 4 and default name). `python desc_analysis_aio.py --selftest` checks the timepoint mapping.
- Optional grouping averages trials sharing Id, tags and timepoint.

### H. Tutorial Page
- `tutorial_view.py` must be updated whenever a user-facing feature is added or changed.
- The help card links to https://bernas-estevam97.github.io/ (OutlinedButton with `url=`).

---

## 4. Execution & Build Reference Commands

Run from the project root. Full details in `commands.txt`.

```powershell
uv sync                          # setup
uv run flet run src              # run in development

# Windows app folder (in-process thread mode, slower parallel processing)
uv run flet build windows --project MotoRater_Data_Processing --compile-app --compile-packages

# PyInstaller build (full multiprocessing); -D for one-folder output
uv run flet pack src/main.py -D --name MotoRater_Data_Processing --icon src/assets/icon.ico --add-data "src/assets;assets" --pyinstaller-build-args="--copy-metadata=rustpy-xlsxwriter"
```

Update dependencies with `uv add` (not by hand) so `pyproject.toml` and `uv.lock` stay in sync.

---

## 5. Notes for Future Agents / Continuation
- Entry point: `src/main.py`. Processing scripts live directly in `src/` and expose `main(argv)`; register new ones in `task_main()` with a static import so PyInstaller bundles them.
- New pool-based scripts should use `worker_count()` and fall back to `ThreadPoolExecutor` when `can_spawn_processes()` is False.
- Output file name: both stats views have an optional "Output file name" field. `desc_analysis.py` takes it as argv[5], `desc_analysis_aio.py` as argv[8]. Forbidden Windows characters and a typed `.xlsx` are stripped; empty falls back to `<EXPERIMENT>_descriptive_statistics.xlsx` / `<EXPERIMENT>_AIO_descriptive_statistics.xlsx`.
- ID ordering: `process_manager.sort_by_ids()` natural-sorts rows by `Ids` (stable, so rows with the same ID keep their order). Used on every sheet in `desc_analysis.py` and `desc_analysis_aio.py`, and on each merged sheet in `merge_excel.py` (sheets without `Ids` stay unsorted).
- `ex_filtering.py`, `desc_analysis.py` and `desc_analysis_aio.py` also run standalone with interactive prompts when no arguments are given.
- Keep the tutorial page and this file in sync with feature changes.
