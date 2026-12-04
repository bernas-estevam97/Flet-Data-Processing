import asyncio
import atexit
import os
import re
import signal
import subprocess
import sys
import threading
import traceback
from typing import Dict, List, Optional, Callable, Any

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
RUN_TASK_FLAG = "--run-task"


def can_spawn_processes() -> bool:
    """
    True when sys.executable can start Python child processes: a normal interpreter,
    or a PyInstaller exe (main.py dispatches --run-task / multiprocessing children).
    False inside `flet build` apps, where Python is embedded in the Flutter exe.
    """
    return getattr(sys, "frozen", False) or os.path.basename(sys.executable).lower().startswith("python")


def natural_key(s):
    """Sort key that orders embedded numbers by value (M2 before M10), ignoring case."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", str(s))]


def sort_by_ids(df, col: str = "Ids"):
    """
    Natural-sort rows by the ID column (M2 before M10). The sort is stable, so rows
    sharing an ID keep their previous order (trials, tags, source file).
    """
    if col not in df.columns:
        return df
    return df.iloc[sorted(range(len(df)), key=lambda i: natural_key(df[col].iat[i]))].reset_index(drop=True)


def week_to_timepoint(weeks, start_week=4, interval=4):
    """Map a week number to a timepoint: start_week -> 1, start_week + interval -> 2, ...

    Returns (timepoint, aligned). aligned is False when the week is not on the protocol schedule.
    """
    offset = weeks - start_week
    return offset // interval + 1, offset % interval == 0


def parse_file_id(file_name, user_tags=None, start_week=4, interval=4):
    """
    Build the IDs of one data file from its name (shared by both statistics scripts and their UI previews).

    original_id:  name up to _out_ (or without the extension and a trailing _filtered), dates removed.
    base_id:      original_id without the trial number (_1, _01, ...).
    pure_base_id: base_id without tags, week (44W) and timepoint (T1) parts.
    Tags match whole _-separated parts, ignoring case, and may contain _ themselves (e.g. Sh_ERCC6).
    The tag value is the code as the user typed it. off_week is a week not on the schedule, else None.
    """
    parts = file_name.split("_")
    if "out" in parts:
        original_id = "_".join(parts[:parts.index("out")])
    else:
        original_id = re.sub(r"_?filtered$", "", os.path.splitext(file_name)[0], flags=re.I)
    # Drop date parts (e.g. _09.07.26 or _09-07-2026) before the trial regex, which would otherwise match "_09."
    original_id = re.sub(r"_\d{1,4}[.-]\d{1,2}[.-]\d{1,4}(?=_|$)", "", original_id)
    base_id = re.sub(r"_\d{1,2}(?=_|\.|$)", "", original_id, count=1)

    # Longest tags first, so Sh_ERCC6 wins over Sh
    tags, rest = {}, base_id
    for code in sorted(user_tags or {}, key=len, reverse=True):
        rest, found = re.subn(rf"(?:^|_){re.escape(code)}(?=_|$)", "", rest, count=1, flags=re.I)
        if found:
            tags.setdefault(user_tags[code], code)

    timepoint, off_week, clean_parts = None, None, []
    for p in filter(None, rest.split("_")):
        t_match = re.fullmatch(r"T(\d+)", p, re.I)
        week_match = re.fullmatch(r"(\d+)W", p, re.I)
        if t_match and timepoint is None:
            timepoint = int(t_match.group(1))
        elif week_match and timepoint is None:
            timepoint, aligned = week_to_timepoint(int(week_match.group(1)), start_week, interval)
            off_week = None if aligned else int(week_match.group(1))
        else:
            clean_parts.append(p)

    return {"original_id": original_id, "base_id": base_id, "pure_base_id": "_".join(clean_parts),
            "tags": tags, "timepoint": timepoint, "off_week": off_week}


def parse_removals(text):
    """Comma-separated text to remove from IDs -> list of non-empty pieces."""
    return [t.strip() for t in (text or "").split(",") if t.strip()]


def strip_id_text(id_str, removals):
    """Remove each piece of text from an ID (literal, ignoring case) and tidy leftover underscores.
    An ID that would become empty is kept as it was."""
    out = id_str
    for text in removals:
        out = re.sub(re.escape(text), "", out, flags=re.I)
    return re.sub(r"_{2,}", "_", out).strip("_ ") or id_str


def preview_ids(folder, id_key, user_tags=None, removals=()):
    """Unique output IDs for the *filtered.xlsx files in folder, naturally sorted. Reads file names only."""
    names = [p for p in os.listdir(folder) if p.lower().endswith("filtered.xlsx") and not p.startswith("~$")]
    return sorted({strip_id_text(parse_file_id(n, user_tags)[id_key], removals) for n in names}, key=natural_key)


SEQUENTIAL_ENV = "MOTORATER_SEQUENTIAL"


def worker_count(n_tasks: int) -> int:
    """
    Workers for a file pool: 1 in sequential mode (set from the UI through an env var,
    so child processes inherit it), else the free cores, never more than there are files.
    """
    if os.environ.get(SEQUENTIAL_ENV) == "1":
        return 1
    if not can_spawn_processes():
        print("[INFO] This app build can't start worker processes: parallel mode runs files on threads, "
              "which Python runs almost one at a time. Use the 'flet pack' build for full parallel speed.", flush=True)
    cores = os.cpu_count() or 4
    return max(1, min(n_tasks, cores - (2 if cores > 4 else 1)))


def task_main(script: str) -> Callable:
    # Static imports so PyInstaller bundles the processing scripts.
    import ex_filtering, desc_analysis, desc_analysis_aio, merge_excel
    return {
        "ex_filtering": ex_filtering.main,
        "desc_analysis": desc_analysis.main,
        "desc_analysis_aio": desc_analysis_aio.main,
        "merge_excel": merge_excel.main,
    }[script]


class TaskStopped(BaseException):
    """Raised inside an in-process task when the user force stops it."""


class _StdoutRouter:
    """Sends print() output of each in-process task thread to that task's log."""
    def __init__(self, fallback):
        self.fallback = fallback
        self.sinks: Dict[int, Callable[[str], int]] = {}

    def write(self, s):
        sink = self.sinks.get(threading.get_ident())
        if sink is None and len(self.sinks) == 1:
            # ponytail: worker-pool threads of a lone task go to it; with 2+ tasks running they go to the fallback
            sink = next(iter(self.sinks.values()))
        if sink is not None:
            return sink(s)
        return self.fallback.write(s) if self.fallback else len(s)

    def flush(self):
        if self.fallback:
            self.fallback.flush()


class InProcessTask:
    """
    Runs a script's main() in a thread, mimicking asyncio.subprocess.Process
    (stdout.readline, wait, returncode, kill) so the views treat both the same.
    Used when child processes can't be spawned (`flet build` apps).
    Force stop takes effect at the task's next print (after the current file).
    """
    pid = None

    def __init__(self, script: str, args: List[str]):
        if not isinstance(sys.stdout, _StdoutRouter):
            sys.stdout = sys.stderr = _StdoutRouter(sys.stdout)
        self.returncode: Optional[int] = None
        self.stdout = self
        self._stopped = False
        self._thread_id = None
        self._buffer = ""
        self._loop = asyncio.get_running_loop()
        self._lines: asyncio.Queue = asyncio.Queue()
        self._done = asyncio.Event()
        threading.Thread(target=self._run, args=(script, args), daemon=True).start()

    def _emit(self, text: str) -> None:
        self._loop.call_soon_threadsafe(self._lines.put_nowait, text.encode("utf-8"))

    def _write(self, s: str) -> int:
        # Only the task's own thread aborts: raising in a pool worker would hang pool.map()
        if self._stopped and threading.get_ident() == self._thread_id:
            raise TaskStopped()
        self._buffer += s
        *lines, self._buffer = self._buffer.split("\n")
        for line in lines:
            self._emit(line + "\n")
        return len(s)

    def _run(self, script: str, args: List[str]) -> None:
        self._thread_id = threading.get_ident()
        sys.stdout.sinks[self._thread_id] = self._write
        code = 1
        try:
            code = task_main(script)([script, *args]) or 0
        except TaskStopped:
            pass
        except BaseException:
            self._emit(traceback.format_exc())
        finally:
            sys.stdout.sinks.pop(self._thread_id, None)
            if self._buffer:
                self._emit(self._buffer)
            self._loop.call_soon_threadsafe(self._finish, code)

    def _finish(self, code: int) -> None:
        self.returncode = code
        self._lines.put_nowait(b"")
        self._done.set()

    async def readline(self) -> bytes:
        return await self._lines.get()

    async def wait(self) -> int:
        await self._done.wait()
        return self.returncode

    def kill(self) -> None:
        self._stopped = True


async def start_task(script: str, args: List[str]):
    """Start a processing script (e.g. "ex_filtering") and return a process-like object."""
    if getattr(sys, "frozen", False):
        command = [sys.executable, RUN_TASK_FLAG, script, *args]
    elif can_spawn_processes():
        command = [sys.executable, "-u", os.path.join(SRC_DIR, f"{script}.py"), *args]
    else:
        return InProcessTask(script, args)
    # Windows: below-normal priority (inherited by pool workers) keeps the PC responsive while a task runs.
    # POSIX: own process group, so kill_process_tree's killpg hits the task's tree and not the GUI.
    if sys.platform == "win32":
        platform_kwargs = {"creationflags": subprocess.BELOW_NORMAL_PRIORITY_CLASS}
    else:
        platform_kwargs = {"start_new_session": True}
    return await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        **platform_kwargs
    )


def kill_process_tree(pid: int) -> None:
    """
    Forcefully terminates a process and all its child / worker processes.
    On Windows, uses 'taskkill /F /T /PID <pid>' to cleanly wipe out the entire tree.
    On POSIX, uses process group signals or SIGKILL.
    """
    if not pid or pid <= 0:
        return

    if sys.platform == "win32":
        try:
            # CREATE_NO_WINDOW prevents command prompt window from popping up
            flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                check=False,
                creationflags=flags
            )
        except Exception:
            pass
    else:
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, signal.SIGKILL)
        except Exception:
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass


class ManagedProcess:
    def __init__(
        self,
        task_id: str,
        name: str,
        process: asyncio.subprocess.Process,
        on_stopped: Optional[Callable[[], Any]] = None
    ):
        self.task_id = task_id
        self.name = name
        self.process = process
        self.pid = process.pid if process else None
        self.on_stopped = on_stopped
        self.stopped_by_user = False


class ProcessManager:
    """
    Centralized process supervisor for tracking, coordinating,
    and safely terminating background tasks and their worker pools.
    """
    def __init__(self):
        self._processes: Dict[str, ManagedProcess] = {}
        self._listeners: List[Callable[[], None]] = []

    def add_listener(self, listener: Callable[[], None]) -> None:
        """Register a callback invoked whenever processes start, stop, or are unregistered."""
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[], None]) -> None:
        """Unregister a listener callback."""
        if listener in self._listeners:
            self._listeners.remove(listener)

    def _notify_listeners(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:
                pass

    def register(
        self,
        task_id: str,
        name: str,
        process: asyncio.subprocess.Process,
        on_stopped: Optional[Callable[[], Any]] = None
    ) -> ManagedProcess:
        """Register a new active background task."""
        managed = ManagedProcess(task_id, name, process, on_stopped)
        self._processes[task_id] = managed
        self._notify_listeners()
        return managed

    def unregister(self, task_id: str) -> None:
        """Remove a task from registry upon natural completion or post-stop cleanup."""
        if task_id in self._processes:
            del self._processes[task_id]
            self._notify_listeners()

    def is_running(self, task_id: str) -> bool:
        """Check if a specific task process is currently active."""
        managed = self._processes.get(task_id)
        if not managed or not managed.process:
            return False
        return managed.process.returncode is None

    def was_stopped_by_user(self, task_id: str) -> bool:
        """Check if a task was flagged as intentionally terminated by user force stop."""
        managed = self._processes.get(task_id)
        return managed.stopped_by_user if managed else False

    def get_running_count(self) -> int:
        """Return the count of active processes."""
        return sum(1 for mp in self._processes.values() if mp.process and mp.process.returncode is None)

    def get_running_names(self) -> List[str]:
        """Return list of human-readable names of currently running tasks."""
        return [mp.name for mp in self._processes.values() if mp.process and mp.process.returncode is None]

    async def kill_process(self, task_id: str) -> bool:
        """
        Forcefully terminate a single process and its entire worker tree.
        """
        managed = self._processes.get(task_id)
        if not managed:
            return False

        managed.stopped_by_user = True

        if managed.pid:
            kill_process_tree(managed.pid)

        if managed.process:
            try:
                managed.process.kill()
            except ProcessLookupError:
                pass
            except Exception:
                pass

        if managed.on_stopped:
            try:
                if asyncio.iscoroutinefunction(managed.on_stopped):
                    await managed.on_stopped()
                else:
                    managed.on_stopped()
            except Exception:
                pass

        self._notify_listeners()
        return True

    async def kill_all(self) -> int:
        """
        Forcefully terminate ALL registered running processes and their worker trees.
        Returns the number of processes killed.
        """
        active_tasks = [
            mp for mp in list(self._processes.values())
            if mp.process and mp.process.returncode is None
        ]

        if not active_tasks:
            return 0

        # Mark all as stopped by user
        for mp in active_tasks:
            mp.stopped_by_user = True

        # Kill process trees in parallel
        for mp in active_tasks:
            if mp.pid:
                kill_process_tree(mp.pid)

            if mp.process:
                try:
                    mp.process.kill()
                except ProcessLookupError:
                    pass
                except Exception:
                    pass

            if mp.on_stopped:
                try:
                    if asyncio.iscoroutinefunction(mp.on_stopped):
                        await mp.on_stopped()
                    else:
                        mp.on_stopped()
                except Exception:
                    pass

        self._notify_listeners()
        return len(active_tasks)

    def kill_all_sync(self) -> int:
        """
        Synchronous kill-all used during application shutdown or atexit cleanup.
        """
        active_tasks = [
            mp for mp in list(self._processes.values())
            if mp.process and mp.process.returncode is None
        ]

        for mp in active_tasks:
            mp.stopped_by_user = True
            if mp.pid:
                kill_process_tree(mp.pid)
            if mp.process:
                try:
                    mp.process.kill()
                except Exception:
                    pass

        return len(active_tasks)


# Global singleton instance
process_manager = ProcessManager()

# Ensure all child worker trees are killed when Python process exits
atexit.register(process_manager.kill_all_sync)
