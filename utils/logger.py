import os
import platform
import subprocess
import sys
import traceback
from datetime import datetime

import time


def cleanup_old_logs(log_dir, max_files=25, max_age_days=7):
    """Deletes logs older than max_age_days and keeps only the newest max_files."""
    try:
        now = time.time()
        cutoff = now - (max_age_days * 86400)
        files = [
            os.path.join(log_dir, f)
            for f in os.listdir(log_dir)
            if f.endswith(".log")
        ]

        # 1. Delete files older than 7 days
        remaining = []
        for fpath in files:
            if os.path.getmtime(fpath) < cutoff:
                os.remove(fpath)
            else:
                remaining.append(fpath)

        # 2. If still more than 25 logs, delete the oldest ones
        remaining.sort(key=os.path.getmtime, reverse=True)
        for old_file in remaining[max_files:]:
            os.remove(old_file)
    except OSError:
        pass

def get_log_dir():
    """Returns a writable, Store-safe log directory and auto-cleans old logs."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
    else:
        base = os.path.join(os.path.expanduser("~"), ".local", "share")
    log_dir = os.path.join(base, "VidShell", "logs")
    os.makedirs(log_dir, exist_ok=True)
    cleanup_old_logs(log_dir)
    return log_dir

# Global session log for general software events and unexpected Python bugs
SESSION_LOG_PATH = os.path.join(
    get_log_dir(), f"app_session_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
)


def log_event(level, module_name, message):
    """Logs general software events (INFO, WARNING, ERROR) to the session log."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] [{level.upper()}] [{module_name}] {message}\n"
    try:
        with open(SESSION_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def log_exception(module_name, exc):
    """Logs full Python tracebacks whenever an unexpected bug occurs."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    entry = (
        f"\n{'!' * 60}\n"
        f"[{timestamp}] [CRASH / BUG] in module: {module_name}\n"
        f"OS: {platform.system()} {platform.release()} | Python: {sys.version.split()}\n"
        f"{tb_text}"
        f"{'!' * 60}\n"
    )
    try:
        with open(SESSION_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(entry)
    except OSError:
        pass
    return SESSION_LOG_PATH


def save_ffmpeg_job_log(tool_name, status_label, in_path, out_path, cmd, ffmpeg_lines):
    """Saves a dedicated, detailed diagnostic log for an FFmpeg task."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_tool = tool_name.lower().replace(" ", "_")
    log_path = os.path.join(get_log_dir(), f"{safe_tool}_{timestamp}.log")
    cli_str = subprocess.list2cmdline(cmd)

    try:
        with open(log_path, "w", encoding="utf-8") as lf:
            lf.write("=== VidShell FFmpeg Diagnostic Log ===\n")
            lf.write(f"Timestamp : {datetime.now().isoformat()}\n")
            lf.write(f"Tool      : {tool_name}\n")
            lf.write(f"OS        : {platform.system()} {platform.release()}\n")
            lf.write(f"Status    : {status_label}\n")
            lf.write(f"Input     : {in_path}\n")
            lf.write(f"Output    : {out_path}\n")
            lf.write(f"CLI Cmd   : {cli_str}\n")
            lf.write(f"{'=' * 60}\n\n")
            lf.write("\n".join(ffmpeg_lines))
    except OSError:
        pass

    log_event("INFO", tool_name, f"Job finished with status={status_label} | Log: {log_path}")
    return log_path
