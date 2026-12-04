import os
import sys
import re
import pandas as pd
import multiprocessing
from multiprocessing import Pool, freeze_support
from multiprocessing.pool import ThreadPool
from process_manager import can_spawn_processes, worker_count, sort_by_ids, parse_file_id, parse_removals, strip_id_text, preview_ids

# Reconfigure stdout to utf-8 and line buffering
try:
    if sys.stdout.encoding is not None and sys.stdout.encoding.lower() != 'utf-8':
        sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
    else:
        sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

def extract_data_from_excel(file_path):
    """
    WORKER FUNCTION (Runs in parallel)
    Opens a single Excel file, extracts the needed rows, and returns a dictionary.
    """
    file_name = os.path.basename(file_path)
    
    # Ignore temporary Excel lock files (e.g. ~$filename.xlsx)
    if file_name.startswith('~$') or not os.path.isfile(file_path):
        return {'error': None, 'skipped': True}

    if os.path.getsize(file_path) == 0:
        return {'error': f"[ERROR] File '{file_name}' is empty (0 bytes)."}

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
        return {'error': f"[ERROR] Error reading {file_name}: {'; '.join(read_errors)}"}

    ids = parse_file_id(file_name)

    # 1. Extract Header Row
    header_row_raw = df_filtered.iloc[0]
    header_stats = ["Ids"] + header_row_raw.iloc[1:].tolist()

    first_col = df_filtered.iloc[:, 0].astype(str).str.lower().str.strip()

    # 2. Extract Statistics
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

    # 3. Extract Time Duration
    duration_val = None
    mask_duration = first_col.str.contains("duration", na=False)
    found_duration_rows = df_filtered[mask_duration]
    
    if not found_duration_rows.empty:
        duration_values = found_duration_rows.iloc[-1]
        duration_val = duration_values.iloc[1]

    print(f"[EXTRACT] Read data from: {file_name}", flush=True)

    return {
        'error': None,
        'skipped': False,
        'file_path': file_path,
        'original_id': ids['original_id'],
        'base_id': ids['base_id'],
        'header_stats': header_stats,
        'extracted_stats': extracted_stats,
        'duration_val': duration_val
    }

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
    file_name = ""
    removals = []
    
    # --- 1. Catch variables from Flet via argv ---
    if len(argv) > 1:
        folder_input = argv[1]
        folder_output = argv[2].strip() if len(argv) > 2 and argv[2].strip() else folder_input
        experiment_name = argv[3].strip() if len(argv) > 3 else "experiment"
        
        if len(argv) > 4:
            should_group = str(argv[4]).strip().lower() in ['y', 'yes', 'true', '1']
        if len(argv) > 5:
            file_name = argv[5]
        if len(argv) > 6:
            removals = parse_removals(argv[6])

        print(f"[START] Running Data Compilation...")
        print(f"[PATH] Input Folder: {folder_input}")
        print(f"[PATH] Output Folder: {folder_output}")
        print(f"[CONFIG] Experiment: {experiment_name.upper()}")
        print(f"[CONFIG] Trial Grouping: {'Enabled (Mean per Subject)' if should_group else 'Disabled (Keep All Trials)'}")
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
        
        print("\n--- GROUPING CONFIGURATION ---")
        print("WARNING: To successfully group trials into a mean, your data files MUST have the exact same base name followed by different trial numbers.")
        group_choice = input("Do you want to group the means according to the detected IDs? (y/n): ").strip().lower()
        should_group = group_choice in ['y', 'yes']
        file_name = input('Output file name (leave empty for default): ')
        removals = ask_id_removals(folder_input, 'base_id' if should_group else 'original_id')

    # --- 3. GET FILES ---
    file_paths = sorted([
        os.path.join(folder_input, p) for p in os.listdir(folder_input) 
        if p.lower().endswith('filtered.xlsx') and not p.startswith('~$')
    ])
    if not file_paths:
        print(f"[WARNING] No '*filtered.xlsx' files found in '{folder_input}'.")
        return
    
    total_files = len(file_paths)
    print(f"[INFO] Found {total_files} files. Starting data extraction...")

    # --- PHASE 1: READ MULTIPLE FILES IN PARALLEL ---
    num_cores = worker_count(total_files)
    print(f"[INFO] Using {num_cores} worker(s){' (sequential mode)' if num_cores == 1 else ''}.", flush=True)

    # A single worker runs in a thread: no point paying for a new process
    pool_class = Pool if can_spawn_processes() and num_cores > 1 else ThreadPool
    with pool_class(processes=num_cores) as pool:
        results = pool.map(extract_data_from_excel, file_paths)

    if should_group:
        print("Data extraction complete! Grouping trials and calculating means...\n", flush=True)
    else:
        print("Data extraction complete! Compiling data without grouping...\n", flush=True)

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
            master_header = res['header_stats']

        current_id = strip_id_text(res['base_id'] if should_group else res['original_id'], removals)

        for sheet_name, row_data in res['extracted_stats'].items():
            if sheet_name in compiled_stats:
                compiled_stats[sheet_name].append([current_id] + row_data)

        if res['duration_val'] is not None:
            compiled_durations.append([current_id, res['duration_val']])

    # Drop characters Windows forbids in file names and any typed .xlsx extension
    file_name = re.sub(r'\.xlsx$', '', re.sub(r'[\\/:*?"<>|]', '', file_name).strip(), flags=re.I)
    output_filename = f'{file_name or experiment_name.upper() + "_descriptive_statistics"}.xlsx'
    output_path = os.path.join(folder_output, output_filename)
    temp_path = os.path.join(folder_output, f"~${os.path.basename(output_path)}")

    try:
        with pd.ExcelWriter(temp_path, engine='xlsxwriter') as writer:
            for sheet_name, rows in compiled_stats.items():
                if rows: 
                    df = pd.DataFrame(rows, columns=master_header)
                    numeric_cols = df.columns.drop('Ids')
                    
                    df[numeric_cols] = df[numeric_cols].apply(pd.to_numeric, errors='coerce')
                    
                    if should_group:
                        df_final = df.groupby('Ids', as_index=False)[numeric_cols].mean()
                    else:
                        df_final = df
                        
                    sort_by_ids(df_final).to_excel(writer, sheet_name=sheet_name, index=False)

            if compiled_durations:
                df_duration = pd.DataFrame(compiled_durations, columns=["Ids", "Time Duration"])
                df_duration['Time Duration'] = pd.to_numeric(df_duration['Time Duration'], errors='coerce')
                
                if should_group:
                    df_duration_final = df_duration.groupby('Ids', as_index=False).mean()
                else:
                    df_duration_final = df_duration
                    
                sort_by_ids(df_duration_final).to_excel(writer, sheet_name="Time Duration", index=False)

        if os.path.exists(temp_path):
            os.replace(temp_path, output_path)

        print(f"[SUCCESS] Data saved to: {output_path}", flush=True)

    except Exception as e:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except Exception:
                pass
        raise e

if __name__ == '__main__':
    freeze_support()
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('\n[INFO] Program stopped.', flush=True)
        sys.exit(0)
