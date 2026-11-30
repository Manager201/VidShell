import json
import os
import re
import subprocess
import tempfile
import tkinter as tk
from tkinter import filedialog

import questionary
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table

from utils.logger import log_event, save_ffmpeg_job_log
from utils.ui import interactive_table_view, probe_media_basic, render_file_table, render_header, preview_in_mpv
console = Console()

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LUA_SCRIPT = os.path.join(ROOT_DIR, "utils", "vidshell_trim.lua")


def get_bin(name):
    exe_name = f"{name}.exe" if os.name == "nt" else name
    local = os.path.join(ROOT_DIR, "bin", exe_name)
    return local if os.path.exists(local) else name


FFMPEG = get_bin("ffmpeg")
FFPROBE = get_bin("ffprobe")
MPV = get_bin("mpv")


def fmt_time(sec):
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}"


def parse_time(t_str):
    """Parses HH:MM:SS.mmm, MM:SS, or raw seconds into float seconds."""
    t_str = t_str.strip()
    parts = t_str.split(":")
    try:
        if len(parts) == 3:
            return float(parts) * 3600 + float(parts) * 60 + float(parts)
        elif len(parts) == 2:
            return float(parts) * 60 + float(parts)
        return float(parts)
    except ValueError:
        return None


def get_duration(path):
    cmd = [
        FFPROBE, "-v", "quiet",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
        return float(res.stdout.strip())
    except Exception:
        return 0.0


def select_videos():
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    files = filedialog.askopenfilenames(
        title="VidShell - Select Video(s) to Trim / Cut",
        filetypes=[
            ("Video Files", "*.mp4 *.mkv *.mov *.avi *.mpg *.mpeg *.ts *.webm *.flv"),
            ("All Files", "*.*"),
        ],
    )
    root.destroy()
    return list(files)


def select_folder(initial_dir):
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    folder = filedialog.askdirectory(title="Select Output Folder", initialdir=initial_dir)
    root.destroy()
    return folder


def display_paginated_queue(queue_items):
    """Displays loaded files and assigned segments cleanly without flooding the terminal."""
    total = len(queue_items)
    configured = sum(1 for item in queue_items if item["segments"])

    table = Table(
        title=f"Trim Queue ({total} Total Files • {configured} Configured)",
        border_style="blue",
    )
    table.add_column("#", style="cyan", width=6)
    table.add_column("File Name", style="white")
    table.add_column("Assigned Cut Segments", style="green")

    def format_segs(segs):
        if not segs:
            return "[dim]None (Will be skipped)[/dim]"
        return ", ".join(f"{fmt_time(s['start'])}→{fmt_time(s['stop'])}" for s in segs)

    if total <= 14:
        for idx, item in enumerate(queue_items, start=1):
            table.add_row(str(idx), os.path.basename(item["path"]), format_segs(item["segments"]))
    else:
        for idx in range(5):
            item = queue_items[idx]
            table.add_row(str(idx + 1), os.path.basename(item["path"]), format_segs(item["segments"]))
        table.add_row("...", f"[bold yellow]... {total - 10} more files in queue ...[/bold yellow]", "...")
        for idx in range(total - 5, total):
            item = queue_items[idx]
            table.add_row(str(idx + 1), os.path.basename(item["path"]), format_segs(item["segments"]))

    console.print(table)


def launch_mpv_playlist_marker(target_files):
    """Opens a single compact 854x480 MPV window loaded with the selected playlist."""
    fd, temp_json = tempfile.mkstemp(prefix="vidshell_segs_", suffix=".json")
    os.close(fd)
    os.remove(temp_json)

    console.print("\n[bold cyan]Launching Visual MPV Marker Window (854x480)...[/bold cyan]")
    console.print("[dim]Controls inside MPV: [I] In  •  [O] Out  •  [Enter] Save Segment  •  [N/P] Next/Prev File  •  [Esc] Finish[/dim]\n")

    cmd = [
        MPV,
        "--geometry=854x480",
        "--no-keepaspect-window",
        "--keep-open=yes",
        "--force-window=yes",
        f"--script={LUA_SCRIPT}",
        f"--script-opts=vidshell-out={temp_json},vidshell-total={len(target_files)}",
    ] + target_files

    try:
        subprocess.run(cmd)
    except FileNotFoundError:
        console.print("[bold red]MPV not found![/bold red] Ensure mpv.exe is inside the 'bin' folder.")
        return {}

    result = {}
    if os.path.exists(temp_json):
        try:
            with open(temp_json, "r", encoding="utf-8") as f:
                raw = json.load(f)
            # Normalize Windows path slashes for reliable matching
            for k, v in raw.items():
                result[os.path.normpath(k)] = v
        except Exception:
            pass
        finally:
            try:
                os.remove(temp_json)
            except OSError:
                pass
    return result


def compute_inverted_segments(segments, duration):
    """Given segments to REMOVE, returns the complementary segments to KEEP."""
    sorted_segs = sorted(segments, key=lambda x: x["start"])
    keep = []
    cursor = 0.0
    for seg in sorted_segs:
        if seg["start"] > cursor + 0.05:
            keep.append({"start": cursor, "stop": seg["start"]})
        cursor = max(cursor, seg["stop"])
    if duration > cursor + 0.05:
        keep.append({"start": cursor, "stop": duration})
    return keep


def run_ffmpeg_job(cmd, in_path, out_path, total_dur, label):
    """Runs FFmpeg with responsive single-line progress and universal logger."""
    time_pattern = re.compile(r"time=(\d+):(\d+):(\d+\.\d+)")
    live_stat = "Initializing FFmpeg..."
    full_logs = []
    process = None

    short_label = label if len(label) <= 38 else label[:35] + "..."
    progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold blue]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeElapsedColumn(),
    )
    task = progress.add_task(short_label, total=total_dur if total_dur > 0 else 100)

    def build_display():
        max_w = max(console.width - 2, 40)
        stat_line = f"[cyan]{live_stat[:max_w]}[/cyan]"
        hint_line = "[dim]Press [bold white][Q][/bold white] or [bold white][Ctrl+C][/bold white] to cancel & cleanup[/dim]"
        return Group(progress, stat_line, hint_line)

    def cleanup_partial():
        if process and process.poll() is None:
            process.kill()
            process.wait()
        if os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass

    try:
        with Live(build_display(), console=console, refresh_per_second=8, vertical_overflow="crop") as live:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                universal_newlines=True,
                encoding="utf-8",
                errors="replace",
            )
            for line in process.stdout:
                clean = line.strip()
                if clean:
                    full_logs.append(clean)
                    if clean.startswith(("frame=", "size=")):
                        live_stat = clean

                if os.name == "nt":
                    import msvcrt
                    while msvcrt.kbhit():
                        if msvcrt.getch().decode("utf-8", errors="ignore").lower() == "q":
                            live.stop()
                            cleanup_partial()
                            save_ffmpeg_job_log("Trim", "CANCELLED_BY_USER", in_path, out_path, cmd, full_logs)
                            return "cancelled"

                if total_dur > 0:
                    m = time_pattern.search(clean)
                    if m:
                        hrs, mins, secs = map(float, m.groups())
                        progress.update(task, completed=min(hrs * 3600 + mins * 60 + secs, total_dur))

                live.update(build_display())

            process.wait()
            if process.returncode == 0:
                if total_dur > 0:
                    progress.update(task, completed=total_dur)
                live_stat = "Completed!"
                live.update(build_display())
                live.stop()
                log_path = save_ffmpeg_job_log("Trim", "SUCCESS", in_path, out_path, cmd, full_logs)
                return ("success", log_path)
            else:
                live.stop()
                cleanup_partial()
                log_path = save_ffmpeg_job_log("Trim", f"FAILED_{process.returncode}", in_path, out_path, cmd, full_logs)
                return ("error", log_path)

    except KeyboardInterrupt:
        cleanup_partial()
        save_ffmpeg_job_log("Trim", "CANCELLED_SIGINT", in_path, out_path, cmd, full_logs)
        return ("cancelled", "")


def process_single_file(item, settings):
    """Executes Fast Stream Copy or Precise Filtergraph Trim for one video."""
    in_path = item["path"]
    dur = item["duration"]
    raw_segs = item["segments"]
    if not raw_segs:
        return None

    # Handle Keep vs Remove
    if settings["action_mode"] == "Remove Selected Segments":
        if dur <= 0:
            dur = get_duration(in_path)
        segs = compute_inverted_segments(raw_segs, dur)
    else:
        segs = raw_segs

    if not segs:
        return None

    base_name = os.path.splitext(os.path.basename(in_path))
    out_dir = settings["output_dir"] or os.path.dirname(in_path)
    is_fast = settings["cut_engine"].startswith("Fast")
    merge_segs = settings["output_style"].startswith("Merge")

    # Case 1: Single segment OR Separate Clips -> run per segment cleanly
    if len(segs) == 1 or not merge_segs:
        outputs = []
        for idx, seg in enumerate(segs, start=1):
            suffix = "_trimmed.mp4" if len(segs) == 1 else f"_part{idx:02d}.mp4"
            out_path = os.path.join(out_dir, f"{base_name}{suffix}")
            seg_dur = max(0.1, seg["stop"] - seg["start"])
            if is_fast:
                cmd = [
                    FFMPEG, "-y",
                    "-ss", f"{seg['start']:.3f}",
                    "-to", f"{seg['stop']:.3f}",
                    "-i", in_path,
                    "-c", "copy",
                    "-avoid_negative_ts", "make_zero",
                    out_path,
                ]
            else:
                cmd = [
                    FFMPEG, "-y",
                    "-ss", f"{seg['start']:.3f}",
                    "-to", f"{seg['stop']:.3f}",
                    "-i", in_path,
                    "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart",
                    out_path,
                ]
            res = run_ffmpeg_job(cmd, in_path, out_path, seg_dur, f"Trimming {os.path.basename(in_path)}")
            if res == "cancelled":
                return "cancelled"
            if isinstance(res, tuple) and res == "success":
                outputs.append((out_path, res))
        return outputs

    # Case 2: Multiple segments merged into 1 single file
    out_path = os.path.join(out_dir, f"{base_name}_trimmed.mp4")
    total_target_dur = sum(max(0.1, s["stop"] - s["start"]) for s in segs)

    if is_fast:
        # Fast Multi-Cut via temporary segment files + concat demuxer
        temp_parts = []
        list_fd, list_path = tempfile.mkstemp(prefix="vidshell_concat_", suffix=".txt")
        os.close(list_fd)
        try:
            for idx, seg in enumerate(segs):
                p_fd, p_path = tempfile.mkstemp(prefix=f"vidshell_p{idx}_", suffix=".mp4")
                os.close(p_fd)
                temp_parts.append(p_path)
                sub_cmd = [
                    FFMPEG, "-y",
                    "-ss", f"{seg['start']:.3f}",
                    "-to", f"{seg['stop']:.3f}",
                    "-i", in_path,
                    "-c", "copy",
                    "-avoid_negative_ts", "make_zero",
                    p_path,
                ]
                subprocess.run(sub_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            with open(list_path, "w", encoding="utf-8") as lf:
                for p in temp_parts:
                    safe_p = p.replace("\\", "/")
                    lf.write(f"file '{safe_p}'\n")

            cmd = [
                FFMPEG, "-y",
                "-f", "concat", "-safe", "0",
                "-i", list_path,
                "-c", "copy",
                "-movflags", "+faststart",
                out_path,
            ]
            res = run_ffmpeg_job(cmd, in_path, out_path, total_target_dur, f"Merging cuts: {os.path.basename(in_path)}")
            if res == "cancelled":
                return "cancelled"
            if isinstance(res, tuple) and res == "success":
                return [(out_path, res)]
            return []
        finally:
            for p in temp_parts + [list_path]:
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
    else:
        # Precise Frame-Accurate Multi-Cut via FFmpeg trim + atrim + concat filtergraph
        filter_parts = []
        concat_inputs = []
        for idx, seg in enumerate(segs):
            filter_parts.append(
                f"[0:v]trim=start={seg['start']:.3f}:end={seg['stop']:.3f},setpts=PTS-STARTPTS[v{idx}];"
                f"[0:a]atrim=start={seg['start']:.3f}:end={seg['stop']:.3f},asetpts=PTS-STARTPTS[a{idx}];"
            )
            concat_inputs.append(f"[v{idx}][a{idx}]")

        filter_complex = "".join(filter_parts) + f"{''.join(concat_inputs)}concat=n={len(segs)}:v=1:a=1[outv][outa]"
        cmd = [
            FFMPEG, "-y",
            "-i", in_path,
            "-filter_complex", filter_complex,
            "-map", "[outv]", "-map", "[outa]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            out_path,
        ]
        res = run_ffmpeg_job(cmd, in_path, out_path, total_target_dur, f"Precise Trim: {os.path.basename(in_path)}")
        if res == "cancelled":
            return "cancelled"
        if isinstance(res, tuple) and res == "success":
            return [(out_path, res)]
        return []

def run():
    render_header("Tool 1: Batch & Visual Trim / Cut")
    console.print("[cyan]Opening file picker...[/cyan]")
    files = select_videos()
    if not files:
        console.print("[yellow]No files selected. Returning to main menu.[/yellow]")
        input("Press Enter...")
        return

    queue_items = [{"path": os.path.normpath(f), "duration": 0.0, "segments": []} for f in files]

    # Open the interactive paginated table IMMEDIATELY on file load (probes 12 items/page in ~0.3s)
    interactive_table_view(
        queue_items,
        header_subtitle="Files Queue Table",
        mode="preview",
        page_size=12,
        mpv_preview_fn=preview_in_mpv,
    )

    settings = {
        "action_mode": "Keep Selected Segments",
        "output_style": "Merge into 1 single video",
        "cut_engine": "Fast Multi-Cut (Lossless Stream Copy)",
        "output_dir": None,
    }

    while True:
        render_header("Tool 1: Batch & Visual Trim / Cut")
        has_segs = any(x["segments"] for x in queue_items)
        render_file_table(
            queue_items,
            title="Trim Queue",
            extra_col_name="Assigned Cut Segments" if has_segs else None,
            extra_col_fn=(
                lambda item: ", ".join(f"{fmt_time(s['start'])}→{fmt_time(s['stop'])}" for s in item["segments"])
                if item["segments"] else "[dim]Skipped[/dim]"
            ) if has_segs else None,
        )

        summary = (
            f"[bold]Action:[/bold]       {settings['action_mode']}\n"
            f"[bold]Output Style:[/bold] {settings['output_style']}\n"
            f"[bold]Cut Engine:[/bold]   {settings['cut_engine']}\n"
            f"[bold]Output Dir:[/bold]   {settings['output_dir'] or 'Same folder as original (_trimmed.mp4)'}"
        )
        console.print(Panel(summary, title="Trim Configuration", border_style="cyan"))

        configured_count = sum(1 for item in queue_items if item["segments"])

        if configured_count == 0:
            menu_choices = [
                "👁 Visual Mark in MPV (Single 854x480 Playlist Window)",
                "⚡ Apply Global Batch Rule (For 10 to 2,000+ Files at Once)",
                "⌨ Manual Timestamp Entry (Pick File & Type Times)",
                "📂 Re-Open Interactive Queue Table",
                "⚙ Edit Advanced Settings (Keep/Remove, Merge/Split, Fast/Precise, Folder)",
                "✖ Cancel & Return to Main Menu",
            ]
        else:
            menu_choices = [
                f"▶ Start Trimming ({configured_count} File(s) Ready)",
                "✏️ Add / Re-Mark Cut Segments (MPV, Batch Rule, or Manual)",
                "📂 Re-Open Interactive Queue Table",
                "⚙ Edit Advanced Settings (Keep/Remove, Merge/Split, Fast/Precise, Folder)",
                "✖ Cancel & Return to Main Menu",
            ]

        choice = questionary.select("What would you like to do next?", choices=menu_choices).ask()

        if not choice or choice.startswith("✖"):
            break

        if choice.startswith("📂 Re-Open"):
            interactive_table_view(
                queue_items,
                header_subtitle="Tool 1: Interactive Queue Table",
                mode="preview",
                page_size=12,
                mpv_preview_fn=preview_in_mpv,
            )
            continue

        # If user clicked 'Add / Re-Mark Cut Segments', let them pick which marking method
        if choice.startswith("✏️ Add / Re-Mark"):
            choice = questionary.select(
                "Choose how to update cut segments:",
                choices=[
                    "👁 Visual Mark in MPV (Single 854x480 Playlist Window)",
                    "⚡ Apply Global Batch Rule (For 10 to 2,000+ Files at Once)",
                    "⌨ Manual Timestamp Entry (Pick File & Type Times)",
                    "🔙 Back",
                ],
            ).ask()
            if not choice or choice.startswith("🔙"):
                continue

        if choice.startswith("👁 Visual Mark in MPV"):
            if len(queue_items) <= 25:
                target_items = queue_items
            else:
                sub_mode = questionary.select(
                    f"You have {len(queue_items)} files loaded. Which ones to open in MPV?",
                    choices=[
                        "First 25 files in queue",
                        "Pick specific files from list",
                    ],
                ).ask()
                if sub_mode.startswith("First"):
                    target_items = queue_items[:25]
                else:
                    picked = questionary.checkbox(
                        "Select files to inspect in MPV (Space to select, Enter to launch):",
                        choices=[f"{i+1}. {os.path.basename(x['path'])}" for i, x in enumerate(queue_items[:100])],
                    ).ask()
                    indices = [int(p.split(".")) - 1 for p in picked]
                    target_items = [queue_items[i] for i in indices]

            if target_items:
                marked_map = launch_mpv_playlist_marker([x["path"] for x in target_items])
                for item in target_items:
                    if item["path"] in marked_map and marked_map[item["path"]]:
                        item["segments"] = marked_map[item["path"]]

        elif choice.startswith("⚡ Apply Global Batch Rule"):
            rule_type = questionary.select(
                "Choose Batch Rule to apply to ALL loaded files:",
                choices=[
                    "Trim Intro & Outro (Remove first X sec and last Y sec)",
                    "Keep Fixed Range (e.g., 00:00:30 to 00:05:00 on every file)",
                ],
            ).ask()

            if rule_type.startswith("Trim Intro"):
                head_s = float(questionary.text("Seconds to cut from START (e.g., 5):", default="0").ask() or 0)
                tail_s = float(questionary.text("Seconds to cut from END (e.g., 10):", default="0").ask() or 0)
                with console.status("[cyan]Reading video durations...[/cyan]"):
                    for item in queue_items:
                        if item["duration"] is None:
                            item["duration"] = get_duration(item["path"])
                        if item["duration"] > (head_s + tail_s + 0.5):
                            item["segments"] = [{"start": head_s, "stop": round(item["duration"] - tail_s, 3)}]
                settings["action_mode"] = "Keep Selected Segments"
            else:
                s_in = parse_time(questionary.text("Start timestamp (HH:MM:SS or seconds):", default="00:00:00").ask() or "0")
                s_out = parse_time(questionary.text("End timestamp (HH:MM:SS or seconds):", default="00:01:00").ask() or "60")
                if s_in is not None and s_out is not None and s_out > s_in:
                    for item in queue_items:
                        item["segments"] = [{"start": s_in, "stop": s_out}]

        # elif choice.startswith("⌨ Manual Timestamp Entry"):
        #     idx = interactive_file_browser(
        #         queue_items,
        #         header_subtitle="Tool 1: Pick File for Manual Timestamps",
        #         purpose="select_one",
        #         page_size=12,
        #     )
        #     if idx is not None:
        #         raw_txt = questionary.text(
        #             f"Enter segments for {os.path.basename(queue_items[idx]['path'])} (e.g. 00:02:00-00:03:00, 00:05:00-00:06:30):"
        #         ).ask()
        #         if raw_txt:
        #             parsed = []
        #             for chunk in raw_txt.split(","):
        #                 if "-" in chunk:
        #                     a, b = chunk.split("-", 1)
        #                     t1, t2 = parse_time(a), parse_time(b)
        #                     if t1 is not None and t2 is not None and t2 > t1:
        #                         parsed.append({"start": t1, "stop": t2})
        #             if parsed:
        #                 queue_items[idx]["segments"] = parsed

        elif choice.startswith("⚙ Edit Advanced Settings"):
            settings["action_mode"] = questionary.select(
                "What should happen to the marked segments?",
                choices=["Keep Selected Segments", "Remove Selected Segments"],
            ).ask()
            settings["output_style"] = questionary.select(
                "Output structure for multiple segments:",
                choices=["Merge into 1 single video", "Export as separate clips"],
            ).ask()
            settings["cut_engine"] = questionary.select(
                "Cutting Engine:",
                choices=[
                    "Fast Multi-Cut (Lossless Stream Copy)",
                    "Precise Trim (Frame-Accurate Re-Encode)",
                ],
            ).ask()
            if questionary.confirm("Choose a custom output folder?", default=False).ask():
                folder = select_folder(os.path.dirname(queue_items["path"]))
                if folder:
                    settings["output_dir"] = folder

        elif choice.startswith("▶ Start Trimming"):
            active_items = [x for x in queue_items if x["segments"]]
            completed_files = []
            last_log = ""
            for item in active_items:
                res = process_single_file(item, settings)
                if res == "cancelled":
                    console.print("[bold red]Batch trim cancelled by user.[/bold red]")
                    break
                elif res:
                    for out_f, log_f in res:
                        completed_files.append(out_f)
                        last_log = log_f

            if completed_files:
                console.print(f"\n[bold green]✓ Completed {len(completed_files)} trimmed file(s)![/bold green]")
                if last_log:
                    console.print(f"[dim]Latest log saved at: {last_log}[/dim]")

            input("\nPress Enter to return to Main Menu...")
            break
