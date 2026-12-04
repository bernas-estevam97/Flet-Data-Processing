import flet as ft
from ui.theme import AppColors, create_card, button_hover_style, primary_button_style, danger_button_style
from ui.terminal import TerminalWindow
from process_manager import process_manager, start_task, preview_ids, parse_removals

def build_stats_view(page: ft.Page) -> ft.Control:
    status_text = ft.Text("System Ready", color=AppColors.TEXT_MUTED, size=14)

    input_folder_path = ""
    output_folder_path = ""

    selected_input_txt = ft.Text("No folder selected", color=AppColors.PATH_TEXT, italic=True, overflow=ft.TextOverflow.ELLIPSIS, max_lines=1)
    selected_output_txt = ft.Text("Defaults to input folder", color=AppColors.PATH_TEXT, italic=True, overflow=ft.TextOverflow.ELLIPSIS, max_lines=1)

    async def invoke_input_picker(e):
        nonlocal input_folder_path
        folder_path = await ft.FilePicker().get_directory_path(dialog_title="Select Filtered Data Folder")
        if folder_path:
            input_folder_path = folder_path
            selected_input_txt.value = folder_path
            update_id_preview()
            page.update()

    async def invoke_output_picker(e):
        nonlocal output_folder_path
        folder_path = await ft.FilePicker().get_directory_path(dialog_title="Select Output Folder")
        if folder_path:
            output_folder_path = folder_path
            selected_output_txt.value = folder_path
            page.update()

    def reset_input_folder(e):
        nonlocal input_folder_path
        input_folder_path = ""
        selected_input_txt.value = "No folder selected"
        status_text.value = "Filtered data folder reset."
        update_id_preview()
        status_text.color = AppColors.TEXT_MUTED
        page.update()

    def reset_output_folder(e):
        nonlocal output_folder_path
        output_folder_path = ""
        selected_output_txt.value = "Defaults to input folder"
        status_text.value = "Output folder reset."
        status_text.color = AppColors.TEXT_MUTED
        page.update()

    btn_select_input = ft.Button(
        "Select Filtered Folder",
        icon=ft.Icons.FOLDER_OPEN,
        style=button_hover_style,
        on_click=invoke_input_picker
    )

    btn_reset_input = ft.IconButton(
        icon=ft.Icons.RESTART_ALT,
        icon_color=AppColors.ERROR,
        tooltip="Reset Filtered Data Folder",
        style=button_hover_style,
        on_click=reset_input_folder
    )

    btn_select_output = ft.Button(
        "Select Output Folder",
        icon=ft.Icons.CREATE_NEW_FOLDER,
        style=button_hover_style,
        on_click=invoke_output_picker
    )

    btn_reset_output = ft.IconButton(
        icon=ft.Icons.RESTART_ALT,
        icon_color=AppColors.ERROR,
        tooltip="Reset Output Folder",
        style=button_hover_style,
        on_click=reset_output_folder
    )

    experiment_dropdown = ft.Dropdown(
        label="Experiment Type", value="footprint",
        options=[
            ft.dropdown.Option(key="footprint", text="Footprint"),
            ft.dropdown.Option(key="beam", text="Beam"),
            ft.dropdown.Option(key="swimming", text="Swimming"),
            ft.dropdown.Option(key="gridwalk", text="Gridwalk"),
        ], expand=True
    )

    group_trials_switch = ft.Switch(
        label="Group Trials by Base ID (Calculate Means)",
        value=True,
        active_color=AppColors.PRIMARY,
        tooltip="Averages trial files (_1, _2, etc.) sharing the same base subject ID"
    )

    file_name_input = ft.TextField(
        label="Output file name (optional)", hint_text="Default: EXPERIMENT_descriptive_statistics", suffix=".xlsx", expand=True,
        tooltip="Name of the Excel file to create. Leave empty for the default name.\nCharacters \\ / : * ? \" < > | are removed."
    )

    id_removal_input = ft.TextField(
        label="Text to remove from IDs (optional)", hint_text="e.g. CSB_XPC, _filtered", expand=True,
        tooltip="Comma-separated pieces of text to delete from every ID, ignoring case.\nCheck the preview below before running."
    )
    id_preview = ft.Text(size=12, color=AppColors.TEXT_MUTED, selectable=True)

    def update_id_preview(e=None):
        """Show the IDs the output will have, from the file names in the input folder."""
        if not input_folder_path:
            id_preview.value = "Select a filtered data folder to preview the IDs."
        else:
            try:
                ids = preview_ids(input_folder_path, "base_id" if group_trials_switch.value else "original_id",
                                  removals=parse_removals(id_removal_input.value))
                shown = ", ".join(ids[:40]) + (f", ... (+{len(ids) - 40} more)" if len(ids) > 40 else "")
                id_preview.value = f"IDs preview ({len(ids)}): {shown}" if ids else "No '*filtered.xlsx' files in this folder."
            except OSError as err:
                id_preview.value = f"Can't read folder: {err}"
        if e is not None:
            page.update()

    id_removal_input.on_change = update_id_preview
    group_trials_switch.on_change = update_id_preview
    update_id_preview()

    TASK_ID = "stats"

    terminal = TerminalWindow(page)
    progress_bar = ft.ProgressBar(visible=False, color=AppColors.PRIMARY)
    run_btn = ft.Button("Run Descriptive Statistics", icon=ft.Icons.ANALYTICS, style=primary_button_style())
    stop_btn = ft.Button(
        "Force Stop",
        icon=ft.Icons.STOP_CIRCLE,
        style=danger_button_style(),
        disabled=True,
        tooltip="Force stop running processes"
    )

    async def stop_stats(e):
        stop_btn.disabled = True
        status_text.value = "Stopping processes..."
        status_text.color = AppColors.WARNING
        terminal.append_line("[WARN] Stopping processes requested by user...")
        page.update()
        count = await process_manager.kill_all()
        page.snack_bar = ft.SnackBar(
            content=ft.Text(f"⏹️ Force stopped {count} running process(es)."),
            bgcolor=ft.Colors.AMBER_800
        )
        page.snack_bar.open = True
        page.update()

    stop_btn.on_click = stop_stats

    async def run_stats(e):
        if not input_folder_path:
            status_text.value = "Please select a filtered data folder first!"
            status_text.color = AppColors.ERROR
            page.update()
            return

        out_path = output_folder_path if output_folder_path else input_folder_path
        experiment = experiment_dropdown.value
        should_group = "y" if group_trials_switch.value else "n"

        status_text.value = "Generating statistics..."
        status_text.color = AppColors.WARNING
        
        terminal.clear()
        terminal.append_line("Starting descriptive statistics script...")
        
        run_btn.disabled = True
        stop_btn.disabled = False
        progress_bar.visible = True
        page.update()

        try:
            process = await start_task("desc_analysis", [input_folder_path, out_path, experiment, should_group, file_name_input.value or "", id_removal_input.value or ""])
            process_manager.register(TASK_ID, "Descriptive Statistics", process)

            line_count = 0
            while True:
                line = await process.stdout.readline()
                if not line:
                    break 
                
                decoded_line = line.decode('utf-8', errors='replace').strip()
                if decoded_line:
                    line_count += 1
                    terminal.append_line(decoded_line)
                    if line_count % 5 == 0:
                        page.update()

            await process.wait()

            if process_manager.was_stopped_by_user(TASK_ID):
                status_text.value = "Process forcefully stopped by user."
                status_text.color = AppColors.WARNING
                terminal.append_line("[STOPPED] Descriptive statistics script terminated by user.")
            elif process.returncode == 0:
                status_text.value = "Descriptive statistics generated successfully!"
                status_text.color = AppColors.SUCCESS
                page.snack_bar = ft.SnackBar(content=ft.Text("✅ Statistics compilation completed!"), bgcolor=ft.Colors.GREEN_800)
                page.snack_bar.open = True
            else:
                status_text.value = f"Script failed with exit code {process.returncode}"
                status_text.color = AppColors.ERROR

        except Exception as err:
            if process_manager.was_stopped_by_user(TASK_ID):
                status_text.value = "Process forcefully stopped by user."
                status_text.color = AppColors.WARNING
                terminal.append_line("[STOPPED] Descriptive statistics script terminated by user.")
            else:
                status_text.value = f"Error: {err}"
                status_text.color = AppColors.ERROR
                terminal.append_line(f"[ERROR] {err}")
            
        finally:
            process_manager.unregister(TASK_ID)
            run_btn.disabled = False
            stop_btn.disabled = True
            progress_bar.visible = False
            page.update()

    run_btn.on_click = run_stats

    folder_card = create_card(
        ft.Column([
            ft.Row([btn_select_input, btn_reset_input, selected_input_txt], alignment=ft.MainAxisAlignment.START, spacing=10),
            ft.Row([btn_select_output, btn_reset_output, selected_output_txt], alignment=ft.MainAxisAlignment.START, spacing=10),
            ft.Row([file_name_input]),
        ], spacing=10),
        title="Directory Configuration",
        icon=ft.Icons.FOLDER
    )

    params_card = create_card(
        ft.Column([
            ft.Row([experiment_dropdown], spacing=15),
            ft.Row([group_trials_switch], spacing=15),
            ft.Row([id_removal_input]),
            id_preview,
        ], spacing=15),
        title="Analysis Configuration",
        icon=ft.Icons.SETTINGS
    )

    return ft.ListView([
        ft.Text("Descriptive Statistics", size=22, weight=ft.FontWeight.BOLD, color=AppColors.TEXT_MAIN),
        status_text,
        ft.Container(height=10),
        folder_card,
        params_card,
        ft.Row([run_btn, stop_btn], spacing=10),
        progress_bar,
        terminal.get_control()
    ], spacing=15, padding=20)
