import os
import sys
import re
import json
import pandas as pd
import multiprocessing
from multiprocessing import Pool, freeze_support
from multiprocessing.pool import ThreadPool
from process_manager import can_spawn_processes, worker_count, sort_by_ids, week_to_timepoint, parse_file_id, parse_removals, strip_id_text, preview_ids
import numpy as np

# Reconfigure stdout to utf-8 and line buffering
try:
    if sys.stdout.encoding is not None and sys.stdout.encoding.lower() != 'utf-8':
        sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
    else:
        sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

def extract_data_from_excel(file_path, user_tags, start_week=4, interval=4):
    """
    WORKER FUNCTION (Runs in parallel)
    Opens a single Excel file, extracts rows, and parses tags dynamically.
    """
    file_id = os.path.basename(file_path)
    
    # Ignore temporary Excel lock files (e.g. ~$filename.xlsx)
    if file_id.startswith('~$') or not os.path.isfile(file_path):
        return {'error': None, 'skipped': True}

    if os.path.getsize(file_path) == 0:
        return {'error': f"[ERROR] File '{file_id}' is empty (0 bytes)."}

    df_filtered = None
    read_errors = []
    
    for engine_name in ['calamine', 'openpyxl', None]:
        try:
            if engine_name:
                df_filtered = pd.read_excel(file_path, sheet_name='Kinematics', header=None, engine=engine_name)
            else:
                df_filtered = pd.read_excel(file_path, sheet_name='Kinematics', header=None)
            break
        except Exception as err:
            read_errors.append(f"{engine_name or 'default'}: {err}")

    if df_filtered is None:
        return {'error': f"[ERROR] Error reading {file_id}: {'; '.join(read_errors)}"}

    # 1-2. IDs, tags and timepoint from the file name.
    # Tag meaning is the output column name, the tag code is the cell value (e.g. F -> Gender gives Gender = F).
    # Week parts (e.g. 44W) become Timepoint via the protocol schedule (default start 4W, every 4W: 44W -> 11).
    # Timepoint parts (e.g. T1) are already timepoints: T1 is the first timepoint week, T2 the next, ...
    ids = parse_file_id(file_id, user_tags, start_week, interval)
    if ids['off_week'] is not None:
        print(f"[WARNING] {file_id}: {ids['off_week']}W is not on the schedule (start {start_week}W, every {interval}W). Using Timepoint {ids['timepoint']}.", flush=True)

    # 3. Extract Header Row
    header_row_raw = df_filtered.iloc[0]
    header_stats = ["Ids"] + header_row_raw.iloc[1:].tolist()

    first_col = df_filtered.iloc[:, 0].astype(str).str.lower().str.strip()

    # 4. Extract Statistics
    stats_to_extract = {
        "mean": "Mean", 
        "std": "Std", 
        "median": "Median", 
        "min": "Min", 
        "max": "Max",
        "iqr": "IQR",
        "p5-p95 range": "P5-P95 Range"
    }
    extracted_stats = {}
    
    for search_term, sheet_name in stats_to_extract.items():
        mask = first_col == search_term
        found_rows = df_filtered[mask]

        if not found_rows.empty:
            stat_values = found_rows.iloc[-1]
            stat_data = stat_values.iloc[1:].tolist()
            extracted_stats[sheet_name] = stat_data

    # 5. Extract Time Duration
    duration_val = None
    mask_duration = first_col.str.contains("duration", na=False)
    found_duration_rows = df_filtered[mask_duration]
    
    if not found_duration_rows.empty:
        duration_values = found_duration_rows.iloc[-1]
        duration_val = duration_values.iloc[1]

    print(f"[EXTRACT] Read data from: {file_id}", flush=True)

    return {
        'error': None,
        'skipped': False,
        'file_path': file_path,
        'original_id': ids['original_id'],
        'pure_base_id': ids['pure_base_id'],
        'tags': ids['tags'],
        'timepoint': ids['timepoint'],
        'header_stats': header_stats,
        'extracted_stats': extracted_stats,
        'duration_val': duration_val
    }

def worker_wrapper(args):
    """Helper wrapper for pool.map to pass multiple arguments."""
    return extract_data_from_excel(*args)

def ask_id_removals(folder, id_key, user_tags=None):
    """Terminal loop: show the IDs the files will get and let the user remove unwanted text from them."""
    removals = []
    while True:
        ids = preview_ids(folder, id_key, user_tags, removals)
        print(f"\nDetected IDs ({len(ids)}): {', '.join(ids)}")
        print(f"Text removed so far: {', '.join(removals) or 'none'}")
        text = input("Text to remove from IDs (comma-separated, 'reset' to undo, Enter to accept): ").strip()
        if not text:
            return removals
        removals = [] if text.lower() == 'reset' else removals + parse_removals(text)


def main(argv=None):
    argv = sys.argv if argv is None else argv
    should_group = False
    user_tags = {}
    start_week, interval = 4, 4
    file_name = ""
    removals = []

    # --- 1. Catch variables from Flet via argv ---
    if len(argv) > 1:
        folder_input = argv[1]
        folder_output = argv[2].strip() if len(argv) > 2 and argv[2].strip() else folder_input
        experiment_name = argv[3].strip() if len(argv) > 3 else "experiment"
        
        if len(argv) > 4:
            try:
                user_tags = json.loads(argv[4])
            except Exception:
                user_tags = {}

        if len(argv) > 5:
            should_group = str(argv[5]).strip().lower() in ['y', 'yes', 'true', '1']

        try:
            if len(argv) > 6 and argv[6].strip():
                start_week = int(argv[6])
            if len(argv) > 7 and argv[7].strip():
                interval = int(argv[7])
            if len(argv) > 8:
                file_name = argv[8]
            if len(argv) > 9:
                removals = parse_removals(argv[9])
        except ValueError:
            print("[ERROR] First timepoint and interval must be whole numbers of weeks.")
            return 1

        print(f"[START] Running AIO Data Compilation...")
        print(f"[PATH] Input Folder: {folder_input}")
        print(f"[PATH] Output Folder: {folder_output}")
        print(f"[CONFIG] Tags Registered: {user_tags}")
        print(f"[CONFIG] Trial Grouping: {'Enabled (Group Subject ID & Tags)' if should_group else 'Disabled (Keep All Trials)'}")
        print(f"[CONFIG] Timepoints: start {start_week}W, every {interval}W")
        print(f"[CONFIG] Text removed from IDs: {', '.join(removals) or 'none'}\n")

        if not os.path.isdir(folder_input):
            print(f"[ERROR] The provided input path is not a valid directory: {folder_input}")
            return 1
            
        os.makedirs(folder_output, exist_ok=True)

    # --- 2. Fallback to terminal inputs if run manually ---
    else:
        folder_input = input('Which folder has your filtered xlsx files? ').strip()
        if not os.path.isdir(folder_input):
            print('[ERROR] Invalid path input.')
            return
        
        folder_output = input('In which folder do you want your excel file to be at: ').strip()
        if folder_output == "":
            print("No input. Saving to same folder as your filtered excel files.")
            folder_output = folder_input
        elif not os.path.isdir(folder_output):
            print('[ERROR] Invalid path input.')
            return
            
        experiment_name = input('What experiment are these files from (footprint, beam, swimming, gridwalk)? ').strip()
        
        print("\n--- DYNAMIC TAG CONFIGURATION ---")
        print("Enter filename tags and their meanings (e.g. Code: F -> Meaning: Female). Enter 'done' when finished.")
        while True:
            code = input("Tag Code (or 'done'): ").strip()
            if code.lower() == 'done':
                break
            meaning = input(f"Meaning for tag '{code}': ").strip()
            if code and meaning:
                user_tags[code] = meaning

        print("\n--- GROUPING CONFIGURATION ---")
        group_choice = input("Do you want to group the means according to Detected IDs & Tags? (y/n): ").strip().lower()
        should_group = group_choice in ['y', 'yes']

        print("\n--- TIMEPOINT CONFIGURATION ---")
        try:
            start_week = int(input("First timepoint week (default 4): ").strip() or 4)
            interval = int(input("Weeks between timepoints (default 4): ").strip() or 4)
        except ValueError:
            print('[ERROR] Weeks must be whole numbers.')
            return
        file_name = input('Output file name (leave empty for default): ')
        removals = ask_id_removals(folder_input, 'pure_base_id' if should_group else 'original_id', user_tags)

    if interval < 1:
        print("[ERROR] Interval between timepoints must be at least 1 week.")
        return 1

    # --- 3. GET FILES ---
    file_paths = sorted([
        os.path.join(folder_input, p) for p in os.listdir(folder_input) 
        if p.lower().endswith('filtered.xlsx') and not p.startswith('~$')
    ])
    if not file_paths:
        print(f"[WARNING] No '*filtered.xlsx' files found in '{folder_input}'.")
        return
    
    total_files = len(file_paths)
    print(f"[INFO] Found {total_files} files. Starting AIO data extraction...")

    # Combine arguments for pool worker
    tasks = [(fp, user_tags, start_week, interval) for fp in file_paths]

    # --- PHASE 1: READ MULTIPLE FILES IN PARALLEL ---
    num_cores = worker_count(total_files)
    print(f"[INFO] Using {num_cores} worker(s){' (sequential mode)' if num_cores == 1 else ''}.", flush=True)

    # A single worker runs in a thread: no point paying for a new process
    pool_class = Pool if can_spawn_processes() and num_cores > 1 else ThreadPool
    with pool_class(processes=num_cores) as pool:
        results = pool.map(worker_wrapper, tasks)

    if should_group:
        print("Data extraction complete! Grouping trials by Subject ID and Identified Tags...\n", flush=True)
    else:
        print("Data extraction complete! Compiling data without grouping...\n", flush=True)

    # Determine dynamic tag column headers
    tag_headers = list(dict.fromkeys(user_tags.values())) if user_tags else []
    if any(r.get('timepoint') is not None for r in results):
        tag_headers.append("Timepoint")

    # --- PHASE 2: WRITE SEQUENTIALLY TO ONE EXCEL FILE ---
    compiled_stats = {sheet: [] for sheet in ["Mean", "Std", "Median", "Min", "Max", "IQR", "P5-P95 Range"]}
    compiled_durations = []
    master_header = None

    for res in results:
        if res.get('skipped'):
            continue
        if res.get('error'):
            print(res['error'], flush=True)
            continue
        
        if master_header is None and res.get('header_stats'):
            base_stat_headers = res['header_stats'][1:] 
            master_header = ["Ids"] + tag_headers + base_stat_headers

        current_id = strip_id_text(res['pure_base_id'] if should_group else res['original_id'], removals)
        current_tags = {**res['tags'], "Timepoint": res['timepoint']}

        # Align tag values to match master tag_headers
        tag_values_row = [current_tags.get(th, np.nan) for th in tag_headers]

        for sheet_name, row_data in res['extracted_stats'].items():
            if sheet_name in compiled_stats:
                compiled_stats[sheet_name].append([current_id] + tag_values_row + row_data)

        if res['duration_val'] is not None:
            compiled_durations.append([current_id] + tag_values_row + [res['duration_val']])

    # Drop characters Windows forbids in file names and any typed .xlsx extension
    file_name = re.sub(r'\.xlsx$', '', re.sub(r'[\\/:*?"<>|]', '', file_name).strip(), flags=re.I)
    output_filename = f'{file_name or experiment_name.upper() + "_AIO_descriptive_statistics"}.xlsx'
    output_path = os.path.join(folder_output, output_filename)
    temp_path = os.path.join(folder_output, f"~${os.path.basename(output_path)}")

    try:
        with pd.ExcelWriter(temp_path, engine='xlsxwriter') as writer:
            group_cols = ["Ids"] + tag_headers if should_group else None

            for sheet_name, rows in compiled_stats.items():
                if rows: 
                    df = pd.DataFrame(rows, columns=master_header)
                    numeric_cols = [c for c in df.columns if c not in ["Ids"] + tag_headers]
                    
                    df[numeric_cols] = df[numeric_cols].apply(pd.to_numeric, errors='coerce')
                    
                    if should_group and group_cols:
                        df_final = df.groupby(group_cols, as_index=False, dropna=False)[numeric_cols].mean()
                    else:
                        df_final = df
                        
                    sort_by_ids(df_final).to_excel(writer, sheet_name=sheet_name, index=False)

            if compiled_durations:
                duration_headers = ["Ids"] + tag_headers + ["Time Duration"]
                df_duration = pd.DataFrame(compiled_durations, columns=duration_headers)
                df_duration['Time Duration'] = pd.to_numeric(df_duration['Time Duration'], errors='coerce')
                
                if should_group and group_cols:
                    df_duration_final = df_duration.groupby(group_cols, as_index=False, dropna=False).mean()
                else:
                    df_duration_final = df_duration
                    
                sort_by_ids(df_duration_final).to_excel(writer, sheet_name="Time Duration", index=False)

        if os.path.exists(temp_path):
            os.replace(temp_path, output_path)

        print(f"[SUCCESS] AIO Data saved to: {output_path}", flush=True)

    except Exception as e:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except Exception:
                pass
        raise e

if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--selftest':
        assert week_to_timepoint(44) == (11, True)       # legacy default: 44W -> 11
        assert week_to_timepoint(4) == (1, True)
        assert week_to_timepoint(2, 2, 3) == (1, True)   # start 2W, every 3W
        assert week_to_timepoint(8, 2, 3) == (3, True)
        assert week_to_timepoint(9, 2, 3) == (3, False)  # off schedule
        assert week_to_timepoint(0, 3, 4) == (0, False)  # before first timepoint
        ids = parse_file_id("CSB_XPC_3005L_T1_01_09.07.26_F_Sh_ERCC6_filtered.xlsx", {"F": "Gender", "SH_ERCC6": "Group", "Sh": "X"})
        assert ids["original_id"] == "CSB_XPC_3005L_T1_01_F_Sh_ERCC6", ids        # no _out_: extension and _filtered dropped
        assert ids["pure_base_id"] == "CSB_XPC_3005L", ids                         # underscore tag matched, ignoring case
        assert ids["tags"] == {"Gender": "F", "Group": "SH_ERCC6"} and ids["timepoint"] == 1, ids
        assert parse_file_id("M2_44W_1_DLC_out_x_filtered.xlsx")["original_id"] == "M2_44W_1_DLC"   # _out_ logic kept
        assert strip_id_text("CSB_XPC_3005L", parse_removals("csb_xpc, ")) == "3005L"
        assert strip_id_text("ABC", ["abc"]) == "ABC"                              # never empty
        print("selftest ok")
        sys.exit(0)
    freeze_support()
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('\n[INFO] Program stopped.', flush=True)
        sys.exit(0)
