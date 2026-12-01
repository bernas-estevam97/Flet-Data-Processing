import os
import re
import sys
import time
import traceback
import datetime
import warnings
import pandas as pd
import numpy as np
from scipy.signal import savgol_filter
from scipy.stats import theilslopes
import rustpy_xlsxwriter
import multiprocessing
import concurrent.futures
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from process_manager import can_spawn_processes, worker_count

# Reconfigure stdout to utf-8 and line buffering
try:
    if sys.stdout.encoding is not None and sys.stdout.encoding.lower() != 'utf-8':
        sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
    else:
        sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

# Suppress pandas concatenation warnings for all-NA columns
warnings.filterwarnings("ignore", category=FutureWarning, module="pandas.core.reshape.concat")

# --- GLOBALS ---
CHOICE_MAP = {
    "0": '/Feature/Tail/Tip_X',
    "1": '/Feature/Tail/Center_X',
    "2": '/Feature/Tail/Base_X',
    "3": ['/Feature/Paw/Hind/Left_X', '/Feature/Paw/Hind/Right_X']
}

SUBTRACTION_MAP = {
    ("0", "groundwalk", "old"): 0.522,
    ("1", "groundwalk", "old"): 0.525,
    ("0", "groundwalk", "new"): 0.502,
    ("1", "groundwalk", "new"): 0.519,
    ("0", "beamwalk", "old"): 0.445,
    ("1", "beamwalk", "old"): 0.445,
    ("0", "beamwalk", "new"): 0.43,
    ("1", "beamwalk", "new"): 0.44,
    ("0", "gridwalk", "old"): 0.496,
    ("0", "gridwalk", "new"): 0.483,
    ("1", "gridwalk", "old"): 0.504,
    ("1", "gridwalk", "new"): 0.498,
    ("0", "swimming", "old"): 0.566,
    ("0", "swimming", "new"): 0.568,
}

OFFSET_MAP = {
    ("0", "groundwalk", "old"): 0,
    ("1", "groundwalk", "old"): 0,
    ("0", "groundwalk", "new"): 0,
    ("0", "beamwalk", "old"): 0,
    ("1", "beamwalk", "old"): 0,
    ("0", "beamwalk", "new"): 0,
    ("0", "gridwalk", "old"): 0,
    ("0", "gridwalk", "new"): 0,
    ("1", "gridwalk", "old"): 0,
    ("0", "swimming", "old"): 0.029,
    ("0", "swimming", "new"): 0.036,
}

# --- v2 SETTINGS --- (values and their reasons live in filter_settings.py, shared with the Filtering tab)
from filter_settings import (SWING_SPEED_DEFAULT, FLOOR_PCT, FROZEN_MIN_REPEATS, NOSE_EXIT_TOL, NOSE_HOLD_FRAMES,
                             NOSE_EXIT_ZONE, MAX_JUMP_M, START_MOVE_TOL, HIND_AHEAD_TOL, BODY_LENGTH_RANGE,
                             MAX_BAD_FRACTION, SPIKE_MAX_M, MIN_TRACKED_PCT, HEIGHT_CUTOFF_X,
                             BEAM_STILL_M, BEAM_STILL_RETRY_M, BEAM_MIN_FRAMES, BEAM_SLOPE_RANGE, BEAM_SLOPE_DEFAULT, BEAM_LEVEL_RANGE,
                             default_swing_speed, max_jump)

# --- Kinematics rebuilt from 'Positions (used)' ---
# The calculations_*.py scripts run remove_outliers() (median/MAD z-score) on every metric before saving the
# Kinematics sheet. Paws rest for most frames, so the median is the resting value and every swing peak gets
# flagged and spline-filled: paw speeds come out ~10x too low and toe-clearance / step-length peaks are cut.
# 'Positions (used)' holds the smoothed positions those metrics came from, untouched by that step, so v2
# recomputes each metric from it with the same formulas. Columns with no formula here are kept from the sheet.
_P = '/Feature/'
Y_METRICS = {  # column: (marker, take abs)
    'Toe Clearance Forepaw (Right)': ('Paw/Tao/Front/Right', True), 'Toe Clearance Hindpaw (Right)': ('Paw/Tao/Hind/Right', True),
    'Toe Clearance Forepaw (Left)': ('Paw/Tao/Front/Left', False), 'Toe Clearance Hindpaw (Left)': ('Paw/Tao/Hind/Left', False),
    'Iliac Crest Height (Right)': ('PSIS/Right', True), 'Iliac Crest Height (Left)': ('PSIS/Left', False),
    'Hip Height (Right)': ('Hip/Right', True), 'Hip Height (Left)': ('Hip/Left', False),
    'Tail Base Height (Right)': ('Tail/Base/RightView', True), 'Tail Base Height (Left)': ('Tail/Base/LeftView', False),
    # Saved sheets are mixed (most use RightView, some LeftView: e.g. Footprint weeks 36-40, ~55% of Beam).
    # v2 always uses LeftView, as the calculations scripts do, so every session measures the same thing.
    'Nose Height': ('Head/Nose/LeftView', True), 'Tail Tip Height': ('Tail/Tip/LeftView', True),
    'Shoulder Height (Right)': ('Shoulder/Upper/Right', False), 'Shoulder Height (Left)': ('Shoulder/Upper/Left', False),
    'Front Paw Drag (Right)': ('Paw/Tao/Front/Right', True), 'Front Paw Drag (Left)': ('Paw/Tao/Front/Left', True),
    'Hind Paw Drag (Right)': ('Paw/Tao/Hind/Right', True), 'Hind Paw Drag (Left)': ('Paw/Tao/Hind/Left', True),
    'Head Rotation': ('Head/Jaw', False),
}
DIST_METRICS = {
    'Step Width (Hind)': ('Paw/Hind/Left', 'Paw/Hind/Right'), 'Step Width (Front)': ('Paw/Front/Left', 'Paw/Front/Right'),
    'Step Length (Left)': ('Paw/Front/Left', 'Paw/Hind/Left'), 'Step Length (Right)': ('Paw/Front/Right', 'Paw/Hind/Right'),
    'Protraction/Retraction (Right)': ('Paw/Tao/Hind/Right', 'PSIS/Right'),
    'Protraction/Retraction (Left)': ('Paw/Tao/Hind/Left', 'PSIS/Left'),
}
ANGLE_METRICS = {  # angle at the middle marker
    **{f'Hip Angle ({s})': ('PSIS/' + s, 'Hip/' + s, 'Knee/' + s) for s in ('Right', 'Left')},
    **{f'Knee Angle ({s})': ('Hip/' + s, 'Knee/' + s, 'Ankle/' + s) for s in ('Right', 'Left')},
    **{f'Ankle Angle ({s})': ('Knee/' + s, 'Ankle/' + s, f'Paw/Tao/Hind/{s}') for s in ('Right', 'Left')},
    **{f'Shoulder Angle ({s})': (f'Shoulder/Upper/{s}', f'Shoulder/Lower/{s}', 'Elbow/' + s) for s in ('Right', 'Left')},
    **{f'Elbow Angle ({s})': (f'Shoulder/Lower/{s}', 'Elbow/' + s, 'Wrist/' + s) for s in ('Right', 'Left')},
    **{f'Wrist Angle ({s})': ('Elbow/' + s, 'Wrist/' + s, f'Paw/Tao/Front/{s}') for s in ('Right', 'Left')},
    'Tail Angle (Side View)': ('Tail/Base/LeftView', 'Tail/Center/LeftView', 'Tail/Tip/LeftView'),
}
PAW_KIN = re.compile(r'^(Front|Hind) (Left|Right)(?: Paw)? (Vx|Vy|Speed|Ax|Ay|\|Acc\|) \(')


def _xy(pos, marker):
    x, y = _P + marker + '_X', _P + marker + '_Y'
    return (pos[x], pos[y]) if x in pos and y in pos else (None, None)


def _savgol(s, deriv, dt):
    """Savitzky-Golay derivative (window 5, order 2, as the calculations scripts smooth); NaN stays NaN."""
    if s.notna().sum() < 5:
        return pd.Series(np.nan, index=s.index)
    filled = s.interpolate(limit_direction='both')
    return pd.Series(savgol_filter(filled, 5, 2, deriv=deriv, delta=dt), index=s.index).where(s.notna())


def kinematics_from_positions(pos, kin, signed_left=False):
    """Rebuild every Kinematics column that has a known formula from the position sheet (see note above).
    signed_left (beamwalk): no abs() on left-view markers (Nose Height, Tail Tip Height). Their Y sits around
    the beam (0), and abs() turned a tail hanging 5 cm below the beam into 5 cm above it.
    Returns (dataframe in the sheet's column order, list of columns kept from the sheet)."""
    out = pd.DataFrame({'Time': pos['Time']}, index=pos.index)
    dt = pos['Time'].diff().median()
    sheet = kin.set_index(kin['Time'].round(6)) if 'Time' in kin else None
    kept = []
    for col in kin.columns:
        if col == 'Time':
            continue
        val = None
        if col in Y_METRICS:
            marker, take_abs = Y_METRICS[col]
            x, y = _xy(pos, marker)
            take_abs = take_abs and not (signed_left and 'LeftView' in marker)
            val = None if y is None else (y.abs() if take_abs else y)
        elif col in DIST_METRICS:
            (x1, y1), (x2, y2) = (_xy(pos, m) for m in DIST_METRICS[col])
            val = None if x1 is None or x2 is None else np.hypot(x1 - x2, y1 - y2)
        elif col in ANGLE_METRICS:
            pts = [_xy(pos, m) for m in ANGLE_METRICS[col]]
            if all(p[0] is not None for p in pts):
                (x1, y1), (x2, y2), (x3, y3) = pts
                ax_, ay_, bx, by = x1 - x2, y1 - y2, x3 - x2, y3 - y2
                norm = np.hypot(ax_, ay_) * np.hypot(bx, by)
                cos = ((ax_ * bx + ay_ * by) / norm.where(norm > 1e-24)).clip(-1, 1)
                val = np.degrees(np.arccos(cos))
        elif (m := PAW_KIN.match(col)) and dt > 0:
            x, y = _xy(pos, f'Paw/{m[1]}/{m[2]}')
            if x is not None:
                kind = m[3]
                d = 2 if kind in ('Ax', 'Ay', '|Acc|') else 1
                gx, gy = _savgol(x, d, dt), _savgol(y, d, dt)
                val = {'Vx': gx, 'Ax': gx, 'Vy': gy, 'Ay': gy}.get(kind, np.hypot(gx, gy))
        if val is None:
            kept.append(col)
            val = sheet[col].reindex(pos['Time'].round(6)).to_numpy() if sheet is not None else np.nan
        out[col] = val
    return out, kept


def height_columns(df):
    """Height / clearance / drag columns split by view. Upside-down (right) view values are raw Y coordinates
    around 0.5 m; normal (left) view values are already near 0. Name-based, so column order does not matter."""
    cols = [c for c in df.columns if isinstance(c, str) and ('Height' in c or 'Clearance' in c or 'Drag' in c)]
    means = {c: df[c].mean() for c in cols}
    right = [c for c in cols if pd.notna(means[c]) and means[c] > 0.3]
    left = [c for c in cols if c not in right]
    return right, left


def session_floors(raw_win):
    """Floor Y of each side view from the hind toe while it is on the ground (it rests there for most of
    the stance phase). The right view is upside down: its floor is the LARGEST Y."""
    r, l = '/Feature/Paw/Tao/Hind/Right_Y', '/Feature/Paw/Tao/Hind/Left_Y'
    floor_r = raw_win[r].abs().quantile(1 - FLOOR_PCT / 100) if r in raw_win and raw_win[r].notna().any() else None
    floor_l = raw_win[l].quantile(FLOOR_PCT / 100) if l in raw_win and raw_win[l].notna().any() else None
    return floor_r, floor_l


def beam_lines(win, still_m=BEAM_STILL_M):
    """(beamwalk) Top of the beam in each side view as a line Y = a + b*X, fitted (Theil-Sen, robust to
    outliers) to the FRONT toe while it stands still. Returns ((b, a) right view, (b, a) left view, views where
    the default tilt was used); a line is None where there are fewer than BEAM_MIN_FRAMES standing frames.
    Why not the ground rule (low percentile of the hind toe), from 1405 beam sessions (old + new setup):
    - the beam is tilted in the image: its Y changes 2-18 mm per metre of X, i.e. up to ~10 mm along the walk;
    - its level moves between recording days (right view 421-449 mm in the old setup), so no constant fits;
    - the hind toes spend long stretches 10-15 mm below the beam, which pulls any hind toe percentile down to
      the slip level;
    - the front toe while standing sits on the line within +-2-3 mm, and sessions recorded the same day agree
      within ~1 mm.
    A slope outside BEAM_SLOPE_RANGE (animal barely moves, or stands with a front paw lifted) is replaced by
    BEAM_SLOPE_DEFAULT and only the intercept is fitted.
    A view with fewer than BEAM_MIN_FRAMES standing frames is fitted again with the looser BEAM_STILL_RETRY_M
    limit (the right view jitters more); the fourth value returned lists the views where that retry was used."""
    lines, defaulted = [], []
    for side in ('Right', 'Left'):
        x, y = _xy(win, f'Paw/Tao/Front/{side}')
        line = None
        if x is not None:
            y = y.abs() if side == 'Right' else y
            still = (np.hypot(x.diff(), y.diff()) < still_m) & x.notna() & y.notna()
            if still.sum() >= BEAM_MIN_FRAMES:
                b, a = theilslopes(y[still], x[still])[:2]
                lo, hi = BEAM_SLOPE_RANGE[side]
                if not lo <= b <= hi:
                    b = BEAM_SLOPE_DEFAULT[side]
                    a = (y[still] - b * x[still]).median()
                    defaulted.append(side)
                line = (b, a)
        lines.append(line)
    retried = []
    if still_m < BEAM_STILL_RETRY_M and (lines[0] is None or lines[1] is None):
        r2, l2, d2, _ = beam_lines(win, still_m=BEAM_STILL_RETRY_M)
        for i, (side, new) in enumerate((('Right', r2), ('Left', l2))):
            if lines[i] is None and new is not None:
                lines[i] = new
                retried.append(side)
                defaulted += [s for s in d2 if s == side]
    return lines[0], lines[1], defaulted, retried


def beam_y(pos, col, line):
    """Beam top under the marker of a height column, frame by frame (at the marker's own X). Columns with no
    known marker use the nose X (where the body is)."""
    b, a = line
    x = _xy(pos, Y_METRICS[col][0])[0] if col in Y_METRICS else None
    if x is None:
        x = pos.get('/Feature/Head/Nose_X', pd.Series(np.nan, index=pos.index))
    return a + b * x


def measured_markers():
    """Markers used by at least one rebuilt measurement (only these are reported in the placeholder warning)."""
    used = {m for m, _ in Y_METRICS.values()}
    used |= {m for pair in DIST_METRICS.values() for m in pair}
    used |= {m for trio in ANGLE_METRICS.values() for m in trio}
    used |= {f'Paw/{fh}/{side}' for fh in ('Front', 'Hind') for side in ('Left', 'Right')}
    return used


def mask_placeholders(pos, min_repeats=FROZEN_MIN_REPEATS):
    """(v2) Tracker placeholders -> NaN. When a marker is lost, its position is held at the last value (or at a
    fixed value before it was first seen), so X and Y repeat exactly. Every repeated frame is set to NaN; the
    first frame of a hold is the last real position and is kept, unless the hold starts at frame 0.
    Returns (masked copy, {marker: boolean Series of masked frames})."""
    out = pos.copy()
    held_by_marker = {}
    for x in [c for c in pos.columns if isinstance(c, str) and c.endswith('_X')]:
        y = x[:-2] + '_Y'
        if y not in pos.columns:
            continue
        same = (pos[x].diff().abs() <= 1e-12) & (pos[y].diff().abs() <= 1e-12)
        run_id = (~same).cumsum()                                # a real frame followed by its repeats
        run_len = same.groupby(run_id).transform('sum')         # number of repeats in that hold
        held = same & (run_len >= min_repeats)
        if len(pos) > 1 and run_len.iloc[0] >= min_repeats:     # held from the first frame: nothing real
            held |= run_id == run_id.iloc[0]
        if held.any():
            out.loc[held, [x, y]] = np.nan
            held_by_marker[x[len(_P):-2]] = held
    return out, held_by_marker


def walking_direction(pos, last_index):
    """+1 or -1: direction of travel along X, from the mean of the four ventral paws (more robust than the nose,
    whose track can be broken)."""
    cols = [f'{_P}Paw/{fh}/{sd}_X' for fh in ('Front', 'Hind') for sd in ('Left', 'Right')]
    cols = [c for c in cols if c in pos.columns]
    if not cols:
        return 1.0
    mean_x = pos[cols].iloc[:last_index + 1].mean(axis=1).dropna()
    if len(mean_x) < 2 or mean_x.iloc[-1] == mean_x.iloc[0]:
        return 1.0
    return float(np.sign(mean_x.iloc[-1] - mean_x.iloc[0]))


def mask_implausible(pos, last_index, max_jump=MAX_JUMP_M):
    """(v2) Positions a walking mouse cannot produce -> NaN (run after mask_placeholders).
    1. Body checks in the ventral view -> the WHOLE frame (we cannot tell which marker is wrong):
       nose behind a hind paw; hind paw more than HIND_AHEAD_TOL ahead of the front paw on the same side;
       nose-tail base length outside BODY_LENGTH_RANGE x the session median.
    2. Jump: a measured marker moving more than max_jump (per species, MAX_JUMP_BY_SPECIES) in one frame
       -> that marker, that frame.
    3. Spike: a measured marker that leaves the midpoint of its neighbouring frames by more than SPIKE_MAX_M and
       comes straight back (tracking jitter, frequent on the beam) -> that marker, that frame. Tail markers are
       excluded because the tail can genuinely whip that fast.
    A check is skipped in frames where its markers are missing.
    Returns (masked copy, bad frames, {marker: jumps}, {marker: spikes})."""
    out = pos.copy()
    bad = pd.Series(False, index=pos.index)
    nx, ny = _xy(pos, 'Head/Nose')
    if nx is not None:
        direction = walking_direction(pos, last_index)
        for side in ('Left', 'Right'):
            hx, fx = _xy(pos, 'Paw/Hind/' + side)[0], _xy(pos, 'Paw/Front/' + side)[0]
            if hx is not None:
                bad |= direction * (hx - nx) > 0                    # nose behind a hind paw
                if fx is not None:
                    bad |= direction * (hx - fx) > HIND_AHEAD_TOL   # hind paw well ahead of the front paw
        bx, by = _xy(pos, 'Tail/Base')
        if bx is not None:
            length = np.hypot(nx - bx, ny - by)
            med = length.iloc[:last_index + 1].median()
            if pd.notna(med) and med > 0:
                bad |= (length < BODY_LENGTH_RANGE[0] * med) | (length > BODY_LENGTH_RANGE[1] * med)
    marker_cols = [c for c in out.columns if isinstance(c, str) and c.startswith(_P) and c[-2:] in ('_X', '_Y')]
    out.loc[bad, marker_cols] = np.nan
    jumps = {}  # after the body checks, so a jump does not hide the frame from them
    for m in sorted(measured_markers() | {'Head/Nose', 'Tail/Base'}):
        x, y = _xy(pos, m)
        if x is None:
            continue
        jump = (np.hypot(x.diff(), y.diff()) > max_jump) & ~bad
        if jump.any():
            out.loc[jump, [_P + m + '_X', _P + m + '_Y']] = np.nan
            jumps[m] = jump
    spikes = {}  # on what is left after the checks above; not on the tail, which can really whip this fast
    for m in sorted(measured_markers() | {'Head/Nose'}):
        xc, yc = _P + m + '_X', _P + m + '_Y'
        if m.startswith('Tail/') or xc not in out.columns or yc not in out.columns:
            continue
        x, y = out[xc], out[yc]
        dev = np.hypot(x - (x.shift(1) + x.shift(-1)) / 2, y - (y.shift(1) + y.shift(-1)) / 2)
        out_and_back = ((x - x.shift(1)) * (x.shift(-1) - x) + (y - y.shift(1)) * (y.shift(-1) - y)) < 0
        spike = (dev > SPIKE_MAX_M) & out_and_back
        if spike.any():
            out.loc[spike, [xc, yc]] = np.nan
            spikes[m] = spike
    return out, bad, jumps, spikes


def paw_kinematic_columns(df):
    """{'Front Right': [its Vx, Vy, Speed, Ax, Ay, |Acc| columns], ...}"""
    out = {}
    for c in df.columns:
        if isinstance(c, str) and c.endswith(" Speed (m/s)"):
            paw = c[:-len(" Speed (m/s)")]
            out[paw] = [k for k in df.columns if isinstance(k, str) and k.startswith(paw + " ") and "(m/s" in k]
    return out


def qc_values(raw_win, kin, swap_win=None):
    """Per-session tracking checks.
    - Tracked frames: % of window frames where all four paws have a position.
    - Step Length SD: ~0 means front and hind markers move as one (tracker locked both on one paw).
    - Hind ahead of front: % of frames where the hind paw is ahead of the front paw on the same side
      (label swaps; should be near 0)."""
    paws = [f'/Feature/Paw/{fh}/{side}_X' for fh in ('Front', 'Hind') for side in ('Left', 'Right')]
    qc = {}
    if all(p in raw_win for p in paws):
        qc['QC Tracked Frames (%)'] = 100 * raw_win[paws].notna().all(axis=1).mean()
        direction = walking_direction(raw_win, len(raw_win) - 1)
        sw = raw_win if swap_win is None else swap_win  # positions before the body checks removed the swaps
        lead = [direction * (sw[f'/Feature/Paw/Hind/{s}_X'] - sw[f'/Feature/Paw/Front/{s}_X'])
                for s in ('Left', 'Right')]
        ahead = [(d > 0)[d.notna()] for d in lead]  # only frames where both paws have a real position
        qc['QC Hind Ahead of Front (%)'] = 100 * pd.concat(ahead).mean()
    for side in ('Left', 'Right'):
        c = f'Step Length ({side})'
        if c in kin:
            qc[f'QC Step Length SD ({side}) (m)'] = kin[c].std()
    return qc


def records(df):
    """Rows as dicts for rustpy_xlsxwriter (~15x faster than DataFrame.to_excel). NaN cells stay empty."""
    return df.astype(object).where(df.notna(), None).to_dict('records')


# --- WORKER FUNCTION ---
def is_yes(value):
    return str(value).lower() in ["yes", "true", "1"]


def filter_excel_by_column(file_info_tuple, choice, animal_choice, experiment, old_or_new, output_folder, height_cutoff="no",
                           keep_positions="yes", floor_mode="auto", swing_speed=SWING_SPEED_DEFAULT):
    index, file_path, total_files = file_info_tuple
    file_name = os.path.basename(file_path)
    captured_warnings = []

    column_targets = CHOICE_MAP.get(choice)
    if not column_targets:
        return (False, file_name, f"[ERROR] Invalid choice '{choice}'.", [], False)

    # --- 1. Determine Output Path and Check if it Exists ---
    output_file = os.path.join(output_folder, os.path.splitext(file_name)[0] + '_filtered.xlsx')

    if os.path.exists(output_file):
        return (True, file_name, f"Skipped file {index + 1} of {total_files}: {file_name} (Already exists)", [], True)

    try:
        with warnings.catch_warnings(record=True) as w_log:
            warnings.simplefilter("always") 
            
            # Attempt reading with calamine engine, fallback to openpyxl if engine error occurs
            try:
                with pd.ExcelFile(file_path, engine='calamine') as xls:
                    df_raw = pd.read_excel(xls, sheet_name='Positions (used)')
                    df_kin = pd.read_excel(xls, sheet_name='Kinematics')
            except Exception:
                df_raw = pd.read_excel(file_path, sheet_name='Positions (used)')
                df_kin = pd.read_excel(file_path, sheet_name='Kinematics')

            # --- 2. Find Start/End Indices ---
            threshold = 0.00001
            df_raw_clean = df_raw.dropna(how='all').reset_index(drop=True)
            df_kin_clean = df_kin.dropna(how='all').reset_index(drop=True)

            if isinstance(column_targets, list):
                first_vals = df_raw_clean[column_targets].iloc[0]
                change_mask = ((df_raw_clean[column_targets] - first_vals).abs() > START_MOVE_TOL).any(axis=1)
                movement_indices = df_raw_clean.index[change_mask]
            else:
                first_val = df_raw_clean[column_targets].iloc[0]
                movement_indices = df_raw_clean.index[(df_raw_clean[column_targets] - first_val).abs() > START_MOVE_TOL]
            
            start_index = movement_indices[0] if not movement_indices.empty else 0

            nose_col = '/Feature/Head/Nose_X'
            if nose_col in df_raw_clean.columns:
                final_static_val = df_raw_clean[nose_col].iloc[-1]
                # (v2) A glitch in the last few frames, after the nose's final freeze at the exit, must not move
                #      the exit position: use the frozen value instead.
                nx_ = df_raw_clean[nose_col]
                ny_ = df_raw_clean['/Feature/Head/Nose_Y'] if '/Feature/Head/Nose_Y' in df_raw_clean.columns else nx_
                same_ = (nx_.diff().abs() <= 1e-12) & (ny_.diff().abs() <= 1e-12)
                len_ = same_.groupby((~same_).cumsum()).transform('sum')
                holds_ = df_raw_clean.index[~same_ & (len_ >= NOSE_HOLD_FRAMES)]
                if len(holds_):
                    h_ = holds_[-1]
                    trailing = len(df_raw_clean) - 1 - (h_ + int(len_[h_]))
                    if 0 < trailing <= 3:
                        final_static_val = nx_[h_]
                end_movement_indices = df_raw_clean.index[(df_raw_clean[nose_col] - final_static_val).abs() > threshold]
                last_index = end_movement_indices[-1] if not end_movement_indices.empty else len(df_raw_clean) - 1
            else:
                last_index = len(df_raw_clean) - 1

            # (v2) End = FIRST frame the nose reaches its exit position OR stops being tracked (its X and Y freeze),
            #      whichever comes first. After the nose leaves the frame the tracker can keep inventing nose
            #      positions, which the "last change" rule above counts as movement.
            if nose_col in df_raw_clean.columns:
                nose_x = df_raw_clean[nose_col]
                nose_y = df_raw_clean['/Feature/Head/Nose_Y'] if '/Feature/Head/Nose_Y' in df_raw_clean.columns else nose_x
                at_exit = df_raw_clean.index[((nose_x - final_static_val).abs() <= NOSE_EXIT_TOL)
                                             & (df_raw_clean.index >= start_index)]
                same = (nose_x.diff().abs() <= 1e-12) & (nose_y.diff().abs() <= 1e-12)
                hold_len = same.groupby((~same).cumsum()).transform('sum')   # repeats following each real frame
                hold_start = df_raw_clean.index[~same & (hold_len >= NOSE_HOLD_FRAMES)
                                                & ((nose_x - final_static_val).abs() <= NOSE_EXIT_ZONE)
                                                & (df_raw_clean.index >= start_index)]
                candidates = [idx[0] for idx in (at_exit, hold_start) if not idx.empty]
                exit_index = min(candidates) if candidates else None
                if exit_index is not None and exit_index < last_index:
                    t_exit, t_last = df_raw_clean.loc[exit_index, 'Time'], df_raw_clean.loc[last_index, 'Time']
                    if t_last - t_exit > 0.05:
                        captured_warnings.append(
                            f"Nose left the frame or stopped being tracked at {t_exit:.2f}s but kept 'moving' until "
                            f"{t_last:.2f}s (tracking after the nose left): window ends at {t_exit:.2f}s.")
                    last_index = exit_index

            # 3. Kinematics rebuilt from positions, then cut to the movement window
            for col in df_kin_clean.columns:
                if col != 'Time':
                    df_kin_clean[col] = pd.to_numeric(df_kin_clean[col], errors='coerce').astype(float)
            raw_win = df_raw_clean.iloc[start_index : last_index + 1]
            # (v2) Placeholder positions -> NaN for every measurement, floor and QC. Start/end and height cutoff
            #      detection keep the raw values (the start rule relies on the tail tip's placeholder).
            pos_holds, held = mask_placeholders(df_raw_clean)
            pos_real, implausible, jumps, spikes = mask_implausible(
                pos_holds, last_index, max_jump(animal_choice))
            raw_win_real = pos_real.iloc[start_index : last_index + 1]
            df_kin_full, kept = kinematics_from_positions(pos_real, df_kin_clean, signed_left=experiment == "beamwalk")
            if kept:
                captured_warnings.append(f"Kept from Kinematics sheet (no formula / markers missing): {', '.join(kept)}")
            df_kin_filtered = df_kin_full.iloc[start_index : last_index + 1].copy()

            # Height cutoff time: heights are only kept before the hind paw reaches this X
            hind_timestamp = None
            if is_yes(height_cutoff):
                hind_paw_col = '/Feature/Paw/Tao/Hind/Right_X'
                if hind_paw_col in df_raw_clean.columns and 'Time' in df_raw_clean.columns:
                    hind_reach = df_raw_clean[df_raw_clean[hind_paw_col] >= HEIGHT_CUTOFF_X]
                    if not hind_reach.empty:
                        hind_timestamp = df_raw_clean.loc[hind_reach.index[0], "Time"]
            
            # 3b. (v2) Start marker appeared only AFTER the height cutoff (e.g. tail tip came into view after the
            #     hind paw passed the cutoff X): no frame of the window is before the cutoff. Height columns only
            #     need paw/hip/PSIS markers, so they are taken from the frames between the hind paws' first
            #     movement and the cutoff. Time duration and every other column keep the start-marker window.
            height_start = start_index
            if hind_timestamp is not None and 'Time' in df_raw_clean.columns \
                    and hind_timestamp < df_raw_clean.loc[start_index, 'Time']:
                paws = CHOICE_MAP["3"]
                paw_start = 0
                if all(p in df_raw_clean.columns for p in paws):
                    moved = ((df_raw_clean[paws] - df_raw_clean[paws].iloc[0]).abs() > START_MOVE_TOL).any(axis=1)
                    paw_start = df_raw_clean.index[moved][0] if moved.any() else 0
                if paw_start < start_index:
                    height_start = paw_start
                    df_kin_filtered = df_kin_full.iloc[height_start : last_index + 1].copy()
                    captured_warnings.append(
                        f"Start marker appeared at {df_raw_clean.loc[start_index, 'Time']:.2f}s, after the height cutoff "
                        f"({hind_timestamp:.2f}s): heights taken from hind paw movement start "
                        f"({df_raw_clean.loc[height_start, 'Time']:.2f}s) to the cutoff; other columns and "
                        f"Time Duration still use the start-marker window.")

            # (v2) Report placeholders inside the frames that are measured (markers used by a measurement only)
            first_frame = min(start_index, height_start)
            used = measured_markers()
            in_win = {m: h.iloc[first_frame : last_index + 1] for m, h in held.items() if m in used}
            in_win = {m: h for m, h in in_win.items() if h.any()}
            if in_win:
                captured_warnings.append("Placeholder (frozen) positions removed from measurements: " + "; ".join(
                    f"{m} {int(h.sum())} frames, first at {df_raw_clean.loc[h.idxmax(), 'Time']:.2f}s"
                    for m, h in sorted(in_win.items())))
            bad_win = implausible.iloc[first_frame : last_index + 1]
            jumps_win = {m: j.iloc[first_frame : last_index + 1] for m, j in jumps.items()}
            jumps_win = {m: j for m, j in jumps_win.items() if j.any()}
            spikes_win = {m: k.iloc[first_frame : last_index + 1] for m, k in spikes.items()}
            spikes_win = {m: k for m, k in spikes_win.items() if k.any()}
            if bad_win.any() or jumps_win or spikes_win:
                parts = []
                if bad_win.any():
                    parts.append(f"{int(bad_win.sum())} frames failed the body checks (whole frame removed), first at "
                                 f"{df_raw_clean.loc[bad_win.idxmax(), 'Time']:.2f}s")
                parts += [f"{m} jump in {int(j.sum())} frames, first at {df_raw_clean.loc[j.idxmax(), 'Time']:.2f}s"
                          for m, j in sorted(jumps_win.items())]
                if spikes_win:
                    parts.append("jitter spikes in " + str(int(sum(k.sum() for k in spikes_win.values()))) + " marker frames")
                captured_warnings.append("Implausible positions removed from measurements: " + "; ".join(parts))
            if nose_col in df_raw_clean.columns:
                nose_start = df_raw_clean[nose_col].iloc[start_index]
                if pd.notna(nose_start) and walking_direction(df_raw_clean, last_index) * (final_static_val - nose_start) < 0:
                    captured_warnings.append(
                        "CHECK THIS VIDEO: the nose ends behind where it started while the paws move forward. The nose "
                        "track is broken; it sets the end of the window, so Time Duration and the measurements are "
                        "not reliable.")
            bad_main = implausible.iloc[start_index : last_index + 1]
            if len(bad_main) and bad_main.mean() > MAX_BAD_FRACTION:
                captured_warnings.append(
                    f"CHECK THIS VIDEO: {100 * bad_main.mean():.0f}% of the window failed the body checks. The nose is "
                    f"probably mis-tracked in this session; it also sets the end of the window, so Time Duration and "
                    f"the measurements are not reliable.")

            # 4. Heights relative to the floor (columns picked by NAME, not position)
            info = []
            right_cols, left_cols = height_columns(df_kin_filtered)
            if height_start < start_index:  # rows before the window start carry heights only (see 3b)
                other_cols = [c for c in df_kin_filtered.columns if c != 'Time' and c not in right_cols + left_cols]
                df_kin_filtered.loc[df_kin_filtered.index < start_index, other_cols] = np.nan
                info.append(f"heights from {df_raw_clean.loc[height_start, 'Time']:.2f}s")
            raw_heights = pos_real.iloc[height_start : last_index + 1]
            if floor_mode == "auto":
                # Floor from the same frames the heights are kept for (before the height cutoff)
                height_win = raw_heights if hind_timestamp is None else raw_heights[raw_heights['Time'] <= hind_timestamp]
                beam = experiment == "beamwalk"
                if beam:
                    # Beam: tilted line from the standing front toe over the WHOLE walk (see beam_lines); heights
                    # are relative to the beam under each marker, so a paw below the beam is negative.
                    floor_r, floor_l, defaulted, retried = beam_lines(raw_win_real)
                    if retried:
                        captured_warnings.append(
                            f"Beam line in the {' and '.join(retried)} view fitted with the looser standing limit "
                            f"({BEAM_STILL_RETRY_M * 1000:.1f} mm/frame): too few frames below {BEAM_STILL_M * 1000:.1f} mm/frame.")
                    if defaulted:
                        captured_warnings.append(
                            f"Beam tilt could not be fitted in the {' and '.join(defaulted)} view (front toe standing "
                            f"over too short a stretch, or lifted): typical tilt used, only the beam level was fitted.")
                    ranges = BEAM_LEVEL_RANGE.get(old_or_new, {})
                    off = [f"{side} view {line[1]:.4f} m (expected {lo}-{hi})"
                           for side, line in (('Right', floor_r), ('Left', floor_l)) if line is not None
                           for lo, hi in [ranges.get(side, (-np.inf, np.inf))] if not lo <= line[1] <= hi]
                    if off:
                        captured_warnings.append(
                            f"CHECK THIS VIDEO: beam level outside the range seen for the {old_or_new} setup ("
                            + "; ".join(off) + "). The front toes were probably not on the beam (animal hanging or "
                            "turning), so heights in this session are not reliable.")
                    pos_h = pos_real.loc[df_kin_filtered.index]
                    for c in (right_cols if floor_r is not None else []):
                        df_kin_filtered[c] = beam_y(pos_h, c, floor_r) - df_kin_filtered[c]
                    for c in (left_cols if floor_l is not None else []):
                        df_kin_filtered[c] = df_kin_filtered[c] - beam_y(pos_h, c, floor_l)
                else:
                    floor_r, floor_l = session_floors(height_win)
                    if right_cols and floor_r is not None:
                        df_kin_filtered[right_cols] = floor_r - df_kin_filtered[right_cols]
                    if left_cols and floor_l is not None:
                        df_kin_filtered[left_cols] = df_kin_filtered[left_cols] - floor_l
                if (right_cols and floor_r is None) or (left_cols and floor_l is None):
                    toe_cols = ('/Feature/Paw/Tao/Hind/Right_Y', '/Feature/Paw/Tao/Hind/Left_Y')
                    if beam:
                        reason = (f"fewer than {BEAM_MIN_FRAMES} frames with a front toe standing on the beam, "
                                  f"or front toe columns missing")
                    elif not all(c in raw_win for c in toe_cols):
                        reason = "hind toe columns missing"
                    elif height_win.empty and hind_timestamp is not None and not raw_win.empty:
                        reason = (f"height cutoff ({hind_timestamp:.2f}s) is before the movement window starts "
                                  f"({raw_win['Time'].iloc[0]:.2f}s), so no frames are left for the floor and all "
                                  f"height columns are blanked; check the tracking of the start marker")
                    elif height_win.empty:
                        reason = "movement window is empty"
                    else:
                        reason = "hind toe has no tracked positions in the window"
                    # Raw camera coordinates are not heights: blank the columns of the view(s) without a floor so
                    # a failure shows as a gap in the merged data instead of an impossible value.
                    no_floor = (right_cols if floor_r is None else []) + (left_cols if floor_l is None else [])
                    df_kin_filtered[no_floor] = np.nan
                    captured_warnings.append(f"Floor not estimated ({reason}); heights of that view blanked (NaN): "
                                             f"{', '.join(no_floor)}.")
                def fmt(f):  # beam line (slope, intercept) or floor value
                    return None if f is None else (f"{f[1]:.4f}{f[0]:+.4f}*X" if isinstance(f, tuple) else round(f, 4))
                info.append(f"{'beam' if beam else 'floor'} R={fmt(floor_r)} L={fmt(floor_l)}")
            else:  # fixed: SUBTRACTION_MAP / OFFSET_MAP constants
                combo = (animal_choice, experiment, old_or_new)
                value_to_subtract, value_to_add_offset = SUBTRACTION_MAP.get(combo), OFFSET_MAP.get(combo)
                if value_to_add_offset:
                    df_kin_filtered[right_cols + left_cols] += value_to_add_offset
                if value_to_subtract is not None and right_cols:
                    df_kin_filtered[right_cols] = value_to_subtract - df_kin_filtered[right_cols]
                elif value_to_subtract is None:
                    captured_warnings.append(f"No fixed floor constant for {combo}; heights left as is.")
            info.append(f"upside-down view columns: {len(right_cols)}")

            # 5a. Paw speed / acceleration: keep swing frames only (explicit speed threshold)
            for paw, cols in paw_kinematic_columns(df_kin_filtered).items():
                all_zero = [c for c in cols if (df_kin_filtered[c].fillna(0) == 0).all()]
                if all_zero:  # columns zeroed by the old outlier filter carry no data
                    df_kin_filtered[all_zero] = np.nan
                    captured_warnings.append(f"{paw}: no data in {', '.join(all_zero)}")
                if swing_speed > 0:
                    stance = ~(df_kin_filtered[f"{paw} Speed (m/s)"] > swing_speed)
                    df_kin_filtered.loc[stance, cols] = np.nan

            # 5b. Hind paw height cutoff (height columns only, by name)
            if hind_timestamp is not None:
                mask_time = df_kin_filtered['Time'] > hind_timestamp
                df_kin_filtered.loc[mask_time, right_cols + left_cols] = np.nan

            # 5c. Quality-control columns (constant per session, so they reach the merged file as measurements)
            qc = qc_values(raw_win_real, df_kin_filtered, pos_holds.iloc[start_index : last_index + 1])
            for name, value in qc.items():
                df_kin_filtered[name] = value
            tracked = qc.get('QC Tracked Frames (%)')
            if tracked is not None and pd.notna(tracked) and tracked < MIN_TRACKED_PCT:
                captured_warnings.append(
                    f"Low tracking: all four paws are tracked in only {tracked:.0f}% of the window; paw-based results "
                    f"rest on fewer frames than usual.")

            # 6. Statistics and Saving
            time_series = raw_win['Time'].dropna() if 'Time' in raw_win.columns else pd.Series(dtype=float)
            time_duration = (time_series.iloc[-1] - time_series.iloc[0]) if not time_series.empty else 0
            # Height Window: first and last time (s) of the frames the height columns were taken from
            height_times = df_raw_clean['Time'].iloc[height_start : last_index + 1] if 'Time' in df_raw_clean.columns else pd.Series(dtype=float)
            if hind_timestamp is not None:
                height_times = height_times[height_times <= hind_timestamp]
            height_window = (height_times.iloc[0], height_times.iloc[-1]) if not height_times.empty else (np.nan, np.nan)
            stats_cols = [col for col in df_kin_filtered.columns if col != 'Time']
            
            # IQR and P5-P95 Range replace Max_Normalized_Mean and CV: both divided by the max/mean, which is
            # meaningless for signed or near-zero data (floor-referenced heights, Vx/Vy, Ax/Ay, head rotation).
            # Percentile spreads are in the column's units and, unlike Max - Min, do not grow with trial length.
            cols = df_kin_filtered[stats_cols]
            q = cols.quantile([0.05, 0.25, 0.75, 0.95])
            stats_block = cols.agg(['mean', 'std', 'median', 'min', 'max'])
            stats_block.index = [str(i).title() for i in stats_block.index]
            stats_block.loc['IQR'] = q.loc[0.75] - q.loc[0.25]
            stats_block.loc['P5-P95 Range'] = q.loc[0.95] - q.loc[0.05]

            stats_output = stats_block.reset_index()
            stats_output.columns = [df_kin_filtered.columns[0]] + list(stats_cols)

            row_data = [np.nan] * len(df_kin_filtered.columns)
            row_data[0] = 'Time Duration'
            if len(row_data) > 1:
                row_data[1] = time_duration
            duration_df = pd.DataFrame([row_data], columns=df_kin_filtered.columns)

            hw_row = [np.nan] * len(df_kin_filtered.columns)
            hw_row[0] = 'Height Window (start, end s)'
            if len(hw_row) > 2:
                hw_row[1], hw_row[2] = height_window
            height_window_df = pd.DataFrame([hw_row], columns=df_kin_filtered.columns)

            temp_output_file = os.path.join(output_folder, f"~${os.path.basename(output_file)}")
            # Kinematics sheet: filtered rows, one empty row, then duration and stats rows
            kin_records = records(df_kin_filtered) + [dict.fromkeys(df_kin_filtered.columns)] + records(duration_df) + records(stats_output) + records(height_window_df)
            sheets = [('Positions (used)', records(df_raw))] if is_yes(keep_positions) else []
            sheets.append(('Kinematics', kin_records))
            rustpy_xlsxwriter.write_worksheets(sheets, temp_output_file, bold_headers=True)

            if os.path.exists(temp_output_file):
                os.replace(temp_output_file, output_file)

            for w in w_log:
                captured_warnings.append(f"{w.category.__name__}: {str(w.message)}")

        return (True, file_name, f"Processed file {index + 1} of {total_files}: {file_name} (" + "; ".join(info) + ")", captured_warnings, False)

    except Exception as e:
        temp_output_file = os.path.join(output_folder, f"~${os.path.basename(output_file)}")
        if os.path.exists(temp_output_file):
            try:
                os.remove(temp_output_file)
            except Exception:
                pass
        error_msg = f"{e}\n{traceback.format_exc()}"
        return (False, file_name, error_msg, [], False)


def unique_log_path(input_folder, output_folder):
    """Log file named after the input folder and the start time, e.g.
    error_log_Beam_2026-11-25_14-03-12.txt, so batches written to the same output folder never overwrite
    each other's logs. A number is added if a log with that name already exists."""
    name = os.path.basename(os.path.normpath(os.path.abspath(input_folder))) or 'input'
    name = re.sub(r'[^A-Za-z0-9._-]+', '_', name).strip('_') or 'input'
    stamp = datetime.datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
    base = os.path.join(output_folder, f"error_log_{name}_{stamp}")
    path, n = base + '.txt', 2
    while os.path.exists(path):
        path, n = f"{base}_{n}.txt", n + 1
    return path


# --- MAIN EXECUTION ---
def main(argv=None):
    argv = sys.argv if argv is None else argv
    if len(argv) > 1:
        folder_input = argv[1]
        choice = argv[2] if len(argv) > 2 else "0"
        animal_choice = argv[3] if len(argv) > 3 else "0"
        experiment = argv[4] if len(argv) > 4 else "groundwalk"
        old_or_new = argv[5] if len(argv) > 5 else "old"
        output_folder = argv[6] if len(argv) > 6 and argv[6].strip() else folder_input
        height_cutoff = argv[7] if len(argv) > 7 else "no"
        keep_positions = argv[8] if len(argv) > 8 else "yes"
        floor_mode = argv[9] if len(argv) > 9 and argv[9] in ("auto", "fixed") else "auto"
        swing_arg = argv[10].strip() if len(argv) > 10 else ""
        try:
            swing_speed = float(swing_arg) if swing_arg else default_swing_speed(animal_choice, experiment)
        except ValueError:
            print(f"[ERROR] Invalid swing speed threshold: {swing_arg}")
            return 1
        if swing_speed < 0:
            print(f"[ERROR] Swing speed threshold must be >= 0, got {swing_speed}")
            return 1

        os.makedirs(output_folder, exist_ok=True)

        print(f"[START] Running excel filtering...")
        print(f"[PATH] Input Folder: {folder_input}")
        print(f"[PATH] Output Folder: {output_folder}")
        print(f"[CONFIG] Settings: Cutoff({choice}) | Animal({animal_choice}) | {experiment} | {old_or_new} | Height Cutoff: {height_cutoff} | Keep Positions: {keep_positions} | Floor: {floor_mode} | Swing: {swing_speed} m/s")

        if not os.path.isdir(folder_input):
            print(f"[ERROR] The provided input path is not a valid directory: {folder_input}")
            return 1

    else:
        # Interactive Mode
        while True:
            folder_input = input('\nWhich folder has your .xlsx files? ').strip()
            folder_output = input('\nWhich folder you wish to place your filtered files (if empty it will be the same as the input folder)? ').strip()
            
            if not folder_output:
                folder_output = folder_input
                
            if os.path.isdir(folder_input) and os.path.isdir(folder_output):
                print(f'\nInput folder: {os.path.basename(os.path.normpath(folder_input))}          Output folder: {os.path.basename(os.path.normpath(folder_output))}')
                break
                
            print("\n[!] Invalid folder path. Check your input and output folder paths and please try again.")
            
        def get_valid_input(prompt, valid_options, error_msg):
            while True:
                val = input(prompt).strip().lower()
                if val in valid_options:
                    return val
                print(f"[!] {error_msg}")

        print("\n0 - Tail Tip | 1 - Tail Center | 2 - Tail Base | 3 - Both Paws")
        choice = get_valid_input("Cutoff starts where (0-3)? ", ["0", "1", "2", "3"], "Choose 0, 1, 2, or 3.")
        animal_choice = get_valid_input("Animal species (0: Mus, 1: Acomys): ", ["0", "1"], "Choose 0 or 1.")
        experiment = get_valid_input("Experiment type: ", ["groundwalk", "gridwalk", "beamwalk", "swimming"], "Invalid experiment.")
        old_or_new = get_valid_input("Old or New settings? ", ["old", "new"], "Choose 'old' or 'new'.")
        height_cutoff = get_valid_input("Apply hind paw height cutoff? (yes/no): ", ["yes", "no"], "Choose 'yes' or 'no'.")
        keep_positions = get_valid_input("Keep the 'Positions (used)' sheet in filtered files? (yes/no): ", ["yes", "no"], "Choose 'yes' or 'no'.")
        floor_mode = get_valid_input("Floor reference - auto (measured per session, Enter) or fixed (old/new constants)? ",
                                     ["", "auto", "fixed"], "Choose 'auto' or 'fixed'.") or "auto"
        default_swing = default_swing_speed(animal_choice, experiment)
        while True:
            sw = input(f"Paw swing speed threshold in m/s (Enter = {default_swing} for {experiment}, 0 = keep stance frames): ").strip()
            try:
                swing_speed = float(sw) if sw else default_swing
                if swing_speed >= 0:
                    break
            except ValueError:
                pass
            print("[!] Enter a number >= 0.")
        output_folder = folder_output

    file_paths = [os.path.join(folder_input, f) for f in os.listdir(folder_input) 
                  if f.lower().endswith('.xlsx') and not f.startswith('~$') and not f.endswith('_filtered.xlsx')]
    
    if not file_paths:
        print("[!] No valid Excel files found to process.")
        return
        
    total_files = len(file_paths)
    indexed_files = [(i, f, total_files) for i, f in enumerate(file_paths)]

    # Dynamic CPU Core Allocation - leaving cores for OS & UI responsiveness
    num_processes = worker_count(total_files)
    
    log_file_path = unique_log_path(folder_input, output_folder)
    print(f"\n[INFO] Checking {total_files} files using {num_processes} worker(s){' (sequential mode)' if num_processes == 1 else ''}... Logging to: {log_file_path}", flush=True)
    
    start_time = time.perf_counter()
    failed_files, files_with_warnings, skipped_files = [], [], []

    def handle_result_tuple(res_tuple, log_file):
        success, fname, message, warnings_list, is_skipped = res_tuple
        if success:
            if is_skipped:
                print(message, flush=True)
                log_file.write(f"[SKIPPED] {fname}\n")
                skipped_files.append(fname)
            elif warnings_list:
                print(f"[WARN] {fname}: Processed with warnings.", flush=True)
                log_file.write(f"[WARNING] {fname}\n")
                for w in warnings_list:
                    log_file.write(f"    - {w}\n")
                files_with_warnings.append(fname)
            else:
                print(message, flush=True)
                log_file.write(f"[SUCCESS] {fname}\n")
        else:
            error_short = message.split('\n')[0]
            print(f"[ERROR] File '{fname}': {error_short}", flush=True)
            log_file.write(f"\n[ERROR] File: {fname}\n{message}\n{'-'*30}\n")
            failed_files.append((fname, error_short))

    with open(log_file_path, 'w', encoding='utf-8') as log_file:
        log_file.write(f"--- Processing Started at {datetime.datetime.now()} ---\n")
        log_file.write(f"Input folder:  {os.path.abspath(folder_input)}\n")
        log_file.write(f"Output folder: {os.path.abspath(output_folder)}\n")
        log_file.write(f"Parameters: Choice={choice}, Animal={animal_choice}, Exp={experiment}, Set={old_or_new}, HeightCutoff={height_cutoff}, KeepPositions={keep_positions}, Floor={floor_mode}, Swing={swing_speed} m/s\n")
        log_file.write("-" * 50 + "\n")

        pool_broken = False
        executor = None
        try:
            # A single worker runs in a thread: no point paying for a new process
            pool_class = ProcessPoolExecutor if can_spawn_processes() and num_processes > 1 else ThreadPoolExecutor
            executor = pool_class(max_workers=num_processes)
            futures = [
                executor.submit(filter_excel_by_column, item, choice, animal_choice, experiment, old_or_new, output_folder, height_cutoff, keep_positions, floor_mode, swing_speed)
                for item in indexed_files
            ]
            
            for future in as_completed(futures):
                try:
                    res = future.result()
                    handle_result_tuple(res, log_file)
                except (concurrent.futures.process.BrokenProcessPool, Exception) as exc:
                    pool_broken = True
                    print(f"[WARN] Process pool interrupted ({exc}). Switching to safe execution mode...", flush=True)
                    log_file.write(f"[WARNING] Process pool interrupted: {exc}\n")
                    try:
                        executor.shutdown(wait=False, cancel_futures=True)
                    except Exception:
                        pass
                    break

        except (concurrent.futures.process.BrokenProcessPool, Exception) as pool_err:
            pool_broken = True
            print(f"[WARN] Multiprocessing pool exception ({pool_err}). Switching to safe execution mode...", flush=True)
            log_file.write(f"[WARNING] Multiprocessing pool failed: {pool_err}\n")
        finally:
            if executor is not None:
                try:
                    executor.shutdown(wait=False, cancel_futures=True)
                except Exception:
                    pass

        # Fallback processing if ProcessPool fails or breaks on external drive
        if pool_broken:
            print("\n[INFO] Running remaining files in safe sequential mode...")
            for item in indexed_files:
                file_path = item[1]
                fname = os.path.basename(file_path)
                out_file = os.path.join(output_folder, os.path.splitext(fname)[0] + '_filtered.xlsx')
                if os.path.exists(out_file) or fname in skipped_files or any(f[0] == fname for f in failed_files) or fname in [f for f in files_with_warnings]:
                    continue
                try:
                    res = filter_excel_by_column(item, choice, animal_choice, experiment, old_or_new, output_folder, height_cutoff, keep_positions, floor_mode, swing_speed)
                    handle_result_tuple(res, log_file)
                except Exception as exc:
                    error_str = str(exc) or exc.__class__.__name__
                    print(f"[ERROR] File '{fname}': {error_str}")
                    log_file.write(f"\n[ERROR] File: {fname}: {error_str}\n{'-'*30}\n")
                    failed_files.append((fname, error_str))

        duration = round(time.perf_counter() - start_time, 2)
        end_msg = f"\n[DONE] Finished in {duration} seconds.\n"
        
        summary_msg = f"\nTotal Files Checked: {total_files}\n"
        summary_msg += f"Processed Successfully: {total_files - len(skipped_files) - len(failed_files)}\n"
        summary_msg += f"Skipped (Already Existed): {len(skipped_files)}\n"

        if failed_files:
            summary_msg += f"\n[FAIL] {len(failed_files)} files FAILED:\n" + "".join([f"   - {f}: {err}\n" for f, err in failed_files])
        
        if files_with_warnings:
            summary_msg += f"\n[WARN] {len(files_with_warnings)} files had WARNINGS (check log):\n" + "".join([f"   - {f}\n" for f in files_with_warnings])

        if not failed_files and not files_with_warnings:
            summary_msg += "\n[OK] Processing completed without errors or warnings.\n"
        
        summary_msg += f"\nFull details saved to: '{os.path.basename(log_file_path)}'\n"

        print(end_msg + summary_msg)
        log_file.write(end_msg + summary_msg)


if __name__ == '__main__':
    multiprocessing.freeze_support()
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n[INFO] Program stopped.", flush=True)