import json
import os
import re
import subprocess
import tkinter as tk
from tkinter import filedialog

import questionary
from rich.console import Console
from rich.console import Group
from rich.live import Live
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table
from utils.logger import log_event, log_exception, save_ffmpeg_job_log
from utils.ui import probe_media_basic, render_file_table, render_header

console = Console()

# Locate binaries in ../bin/ or fall back to system PATH
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_bin(name):
    exe_name = f"{name}.exe" if os.name == "nt" else name
    local = os.path.join(ROOT_DIR, "bin", exe_name)
    return local if os.path.exists(local) else name


FFMPEG = get_bin("ffmpeg")
FFPROBE = get_bin("ffprobe")
MPV = get_bin("mpv")


def select_videos():
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    files = filedialog.askopenfilenames(
        title="VidShell - Select Video(s) to Repair",
        filetypes=[
            ("Video Files", "*.mp4 *.mkv *.mov *.avi *.mpg *.mpeg *.ts *.vob *.wmv *.webm *.flv"),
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


def preview_in_mpv(video_path):
    console.print(f"\n[yellow]Launching MPV:[/yellow] {os.path.basename(video_path)}")
    console.print("[dim]Tip: Press '.' and ',' in MPV to step frame-by-frame.[/dim]\n")
    try:
        subprocess.run([MPV, "--keep-open=yes", video_path])
    except FileNotFoundError:
        console.print("[bold red]MPV not found![/bold red] Put mpv.exe inside the 'bin' folder.\n")


def probe_video(path):
    """Scans video using ffprobe to detect VFR, Interlacing, and Duration."""
    info = {
        "duration": 0.0,
        "fps_display": "Unknown",
        "numeric_fps": 30.0,
        "is_vfr": False,
        "is_interlaced": False,
        "issue": "Standard Check",
    }

    cmd = [
        FFPROBE,
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        "-select_streams", "v:0",
        path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        data = json.loads(res.stdout)

        if "format" in data and "duration" in data["format"]:
            info["duration"] = float(data["format"]["duration"])

        if data.get("streams"):
            stream = data["streams"][0]
            r_rate = stream.get("r_frame_rate", "30/1")
            avg_rate = stream.get("avg_frame_rate", "30/1")
            field_order = stream.get("field_order", "progressive")

            def parse_rate(rate_str):
                if "/" in rate_str:
                    num, den = rate_str.split("/")
                    return round(float(num) / float(den), 2) if float(den) != 0 else 0.0
                return float(rate_str)

            r_val = parse_rate(r_rate)
            avg_val = parse_rate(avg_rate)
            info["numeric_fps"] = r_val if r_val > 0 else 30.0

            if r_val > 0 and avg_val > 0 and abs(r_val - avg_val) > 0.5:
                info["is_vfr"] = True
                info["fps_display"] = f"VFR (~{avg_val})"
            else:
                info["fps_display"] = f"{r_val} CFR"

            if field_order in ("tt", "bb", "tb", "bt"):
                info["is_interlaced"] = True

            issues = []
            if info["is_interlaced"]:
                issues.append("Interlaced (DVD/TV)")
            if info["is_vfr"]:
                issues.append("VFR Drift Risk")
            info["issue"] = " + ".join(issues) if issues else "Ready / Stream Check"

    except Exception as e:
        info["issue"] = f"FFprobe Error: {type(e).__name__}"

    return info

def run_ffmpeg_with_progress(cmd, in_path, out_path, duration, label):
    """Runs FFmpeg with a clean progress bar, single-line live stats, and universal logger."""
    time_pattern = re.compile(r"time=(\d+):(\d+):(\d+\.\d+)")
    live_stat = "Initializing FFmpeg..."
    full_logs = []
    process = None

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold blue]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeElapsedColumn(),
    )
    # Shorten long filenames in the progress bar so it never wraps on narrow windows
    short_label = label if len(label) <= 38 else label[:35] + "..."
    task = progress.add_task(short_label, total=duration if duration > 0 else 100)

    def build_display():
        max_w = max(console.width - 2, 40)
        trimmed_stat = live_stat[:max_w]
        stat_line = f"[cyan]{trimmed_stat}[/cyan]"
        hint_line = "[dim]Press [bold white][Q][/bold white] or [bold white][Ctrl+C][/bold white] to cancel & cleanup[/dim]"
        return Group(progress, stat_line, hint_line)

    def cleanup_partial():
        if process and process.poll() is None:
            process.kill()
            process.wait()
        if os.path.exists(out_path):
            try:
                os.remove(out_path)
                console.print(f"[yellow]Removed incomplete leftover file:[/yellow] {os.path.basename(out_path)}")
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
                clean_line = line.strip()
                if clean_line:
                    full_logs.append(clean_line)
                    if clean_line.startswith(("frame=", "size=")):
                        live_stat = clean_line

                if os.name == "nt":
                    import msvcrt
                    while msvcrt.kbhit():
                        key = msvcrt.getch().decode("utf-8", errors="ignore").lower()
                        if key == "q":
                            live.stop()
                            console.print("\n[bold red]Cancelled by user (Q pressed). Terminating FFmpeg...[/bold red]")
                            cleanup_partial()
                            log_path = save_ffmpeg_job_log("Repair", "CANCELLED_BY_USER", in_path, out_path, cmd, full_logs)
                            console.print(f"[dim]Log saved to: {log_path}[/dim]")
                            return "cancelled"

                if duration > 0:
                    match = time_pattern.search(clean_line)
                    if match:
                        hrs, mins, secs = map(float, match.groups())
                        current_sec = hrs * 3600 + mins * 60 + secs
                        progress.update(task, completed=min(current_sec, duration))

                live.update(build_display())

            process.wait()
            if process.returncode == 0:
                if duration > 0:
                    progress.update(task, completed=duration)
                live_stat = "Completed successfully!"
                live.update(build_display())
                live.stop()
                log_path = save_ffmpeg_job_log("Repair", "SUCCESS", in_path, out_path, cmd, full_logs)
                console.print(f"[dim]Log saved to: {log_path}[/dim]")
                return "success"
            else:
                live.stop()
                cleanup_partial()
                log_path = save_ffmpeg_job_log("Repair", f"FAILED_CODE_{process.returncode}", in_path, out_path, cmd, full_logs)
                console.print(f"\n[bold red]FFmpeg encountered an error (Exit Code {process.returncode}).[/bold red]")
                console.print(f"[yellow]Full diagnostic log saved at:[/yellow] [underline]{log_path}[/underline]")
                return "error"

    except KeyboardInterrupt:
        console.print("\n[bold red]Force-cancelled (Ctrl+C). Terminating FFmpeg...[/bold red]")
        cleanup_partial()
        log_path = save_ffmpeg_job_log("Repair", "CANCELLED_SIGINT", in_path, out_path, cmd, full_logs)
        console.print(f"[dim]Log saved to: {log_path}[/dim]")
        return "cancelled"

def build_ffmpeg_command(item, settings):
    in_path = item["path"]
    meta = item["meta"]
    base_name = os.path.splitext(os.path.basename(in_path))[0]
    out_dir = settings["output_dir"] or os.path.dirname(in_path)
    out_path = os.path.join(out_dir, f"{base_name}_repaired.mp4")

    if settings["strategy"] == "fast":
        cmd = [
            FFMPEG, "-y",
            "-fflags", "+genpts+igndts",
            "-err_detect", "ignore_err",
            "-i", in_path,
            "-c", "copy",
            "-movflags", "+faststart",
            out_path,
        ]
        return cmd, out_path

    vf_filters = []
    deint = settings["deinterlace"]
    if deint == "Auto-Detect" and meta["is_interlaced"]:
        vf_filters.append("bwdif=mode=0:parity=-1:deint=0")
    elif deint == "Force On (bwdif - Smooth)":
        vf_filters.append("bwdif=mode=0:parity=-1:deint=0")
    elif deint == "Force On (yadif - Fast)":
        vf_filters.append("yadif=0:-1:0")

    target_fps = settings["target_fps"]
    if target_fps == "Auto (Match Source)":
        fps_val = str(round(meta["numeric_fps"])) if meta["numeric_fps"] > 0 else "30"
    else:
        fps_val = target_fps.split(" ")[0]

    crf_map = {
        "High (CRF 18)": "18",
        "Balanced (CRF 21)": "21",
        "Smaller File (CRF 25)": "25",
    }
    crf_val = crf_map[settings["crf"]]

    cmd = [
        FFMPEG, "-y",
        "-fflags", "+genpts+igndts",
        "-err_detect", "ignore_err",
        "-i", in_path,
    ]

    if vf_filters:
        cmd.extend(["-vf", ",".join(vf_filters)])

    cmd.extend([
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", crf_val,
        "-pix_fmt", "yuv420p",
        "-fps_mode", "cfr",
        "-r", fps_val,
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "48000",
        "-af", "aresample=async=1:first_pts=0",
        "-movflags", "+faststart",
        out_path,
    ])
    return cmd, out_path


def run():
    console.print("\n[bold cyan]=== Tool 6: Full Re-Encode & Damaged Recording Repair ===[/bold cyan]")
    console.print("[cyan]Opening file picker...[/cyan]")

    files = select_videos()
    if not files:
        console.print("[yellow]No files selected. Returning to main menu.[/yellow]")
        input("Press Enter...")
        return

    with console.status("[cyan]Scanning video metadata...[/cyan]"):
        interactive_table_view(
            video_items,
            header_subtitle="Tool 6: Interactive Queue Table",
            mode="preview",
            page_size=12,
            mpv_preview_fn=preview_in_mpv,
        )

    render_header("Tool 6: Repair & Universal Re-Encode")
    render_file_table(
        video_items,
        title="Repair Queue",
        extra_col_fn=lambda item: f"{item['meta'].get('fps_display', '')} • {item['meta'].get('issue', '')}",
    )

    strategy_choice = questionary.select(
        "Select Repair Strategy:",
        choices=[
            "1. ⚡ Fast Container & Timestamp Repair (No Re-encode • Seconds)",
            "2. 🛠️ Full Repair & Universal Safe Re-Encode (Recommended for Glitches)",
            "🔙 Back to Main Menu",
        ],
    ).ask()

    if not strategy_choice or strategy_choice.startswith("🔙"):
        return

    is_fast = strategy_choice.startswith("1.")

    settings = {
        "strategy": "fast" if is_fast else "full",
        "target_fps": "Auto (Match Source)",
        "deinterlace": "Auto-Detect",
        "crf": "Balanced (CRF 21)",
        "output_dir": None,
    }

    while True:
        if is_fast:
            summary = (
                "[bold]Strategy:[/bold] Fast Container & Timestamp Repair (Lossless Stream Copy)\n"
                "[bold]Actions:[/bold]  Rebuild PTS/DTS timestamps (genpts+igndts) & remux to clean MP4\n"
                f"[bold]Output:[/bold]   {settings['output_dir'] or 'Same folder as original (_repaired.mp4)'}"
            )
        else:
            summary = (
                "[bold]Strategy:[/bold]    Full Repair & Universal Safe Re-Encode (H.264 + AAC MP4)\n"
                "[bold]Stream Sync:[/bold] Rebuild timestamps + audio async lock (aresample)\n"
                f"[bold]Frame Rate:[/bold]  Lock to CFR -> {settings['target_fps']}\n"
                f"[bold]Deinterlace:[/bold] {settings['deinterlace']}\n"
                f"[bold]Quality:[/bold]     {settings['crf']}\n"
                f"[bold]Output:[/bold]      {settings['output_dir'] or 'Same folder as original (_repaired.mp4)'}"
            )

        console.print(Panel(summary, title="Repair Configuration", border_style="cyan"))

        menu_choices = [
            "▶ Start Repair",
            "👁 Preview Video in MPV",
        ]
        if not is_fast:
            menu_choices.append("⚙ Edit Advanced Settings (FPS, Deinterlace, Quality, Folder)")
        else:
            menu_choices.append("📁 Change Output Folder")
        menu_choices.append("✖ Cancel")

        action = questionary.select("What would you like to do next?", choices=menu_choices).ask()

        if action == "💻 Preview / Toggle FFmpeg CLI Command":
            sample_cmd, _ = build_ffmpeg_command(video_items[0], settings)
            console.print(
                Panel(
                    f"[bold yellow]{subprocess.list2cmdline(sample_cmd)}[/bold yellow]",
                    title="Generated FFmpeg CLI Command (First File)",
                    border_style="yellow",
                )
            )
            settings["show_cli"] = questionary.confirm(
                "Always print the live FFmpeg CLI command when running?",
                default=settings["show_cli"],
            ).ask()

        elif action == "👁 Preview Video in MPV":
            if len(video_items) == 1:
                preview_in_mpv(video_items[0]["path"])
            else:
                pick = questionary.select(
                    "Select video to preview:",
                    choices=[os.path.basename(v["path"]) for v in video_items],
                ).ask()
                chosen = next(v["path"] for v in video_items if os.path.basename(v["path"]) == pick)
                preview_in_mpv(chosen)

        elif action and action.startswith("⚙ Edit Advanced Settings"):
            settings["target_fps"] = questionary.select(
                "Target Constant Frame Rate (CFR):",
                choices=["Auto (Match Source)", "24 FPS", "30 FPS", "60 FPS"],
            ).ask()
            settings["deinterlace"] = questionary.select(
                "Deinterlace Mode (For DVD / Old TV):",
                choices=[
                    "Auto-Detect",
                    "Force On (bwdif - Smooth)",
                    "Force On (yadif - Fast)",
                    "Off",
                ],
            ).ask()
            settings["crf"] = questionary.select(
                "Encoding Quality (CRF):",
                choices=["High (CRF 18)", "Balanced (CRF 21)", "Smaller File (CRF 25)"],
            ).ask()
            if questionary.confirm("Choose a custom output folder?", default=False).ask():
                folder = select_folder(os.path.dirname(video_items[0]["path"]))
                if folder:
                    settings["output_dir"] = folder

        elif action == "📁 Change Output Folder":
            folder = select_folder(os.path.dirname(video_items[0]["path"]))
            if folder:
                settings["output_dir"] = folder
        elif action == "▶ Start Repair":
            repaired_outputs = []
            for item in video_items:
                fname = os.path.basename(item["path"])
                cmd, out_path = build_ffmpeg_command(item, settings)
                status = run_ffmpeg_with_progress(
                    cmd, item["path"], out_path, item["meta"]["duration"], f"Repairing {fname}"
                )
                if status == "success" and os.path.exists(out_path):
                    repaired_outputs.append((item["path"], out_path))
                elif status == "cancelled":
                    break
                else:
                    console.print(f"[bold red]Failed to repair:[/bold red] {fname}")

            if repaired_outputs:
                res_table = Table(title="Repair Complete", border_style="green")
                res_table.add_column("Repaired File", style="white")
                res_table.add_column("Original Size", justify="right", style="yellow")
                res_table.add_column("New Size", justify="right", style="green")

                for orig, new in repaired_outputs:
                    orig_mb = round(os.path.getsize(orig) / (1024 * 1024), 2)
                    new_mb = round(os.path.getsize(new) / (1024 * 1024), 2)
                    res_table.add_row(os.path.basename(new), f"{orig_mb} MB", f"{new_mb} MB")

                console.print(res_table)

                if questionary.confirm("Preview repaired video in MPV now?", default=False).ask():
                    if len(repaired_outputs) == 1:
                        preview_in_mpv(repaired_outputs)
                    else:
                        pick = questionary.select(
                            "Select repaired video to preview:",
                            choices=[os.path.basename(new) for _, new in repaired_outputs],
                        ).ask()
                        chosen = next(new for _, new in repaired_outputs if os.path.basename(new) == pick)
                        preview_in_mpv(chosen)

            input("\nPress Enter to return to Main Menu...")
            break

        else:
            break
