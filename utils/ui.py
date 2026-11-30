import json
import os
import shutil
import subprocess
import sys
from rich.markup import escape
import pyfiglet
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
import questionary
from concurrent.futures import ThreadPoolExecutor
from rich.console import Group
from rich.live import Live
import threading
console = Console()

if getattr(sys, "frozen", False):
    ROOT_DIR = os.path.dirname(sys.executable)
else:
    ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def get_bin(name):
    exe_name = f"{name}.exe" if os.name == "nt" else name
    local = os.path.join(ROOT_DIR, "bin", exe_name)
    return local if os.path.exists(local) else name

def safe_name(name, max_len):
    """Keeps table columns aligned: non-Latin characters become '?'."""
    cleaned = "".join(ch if ord(ch) < 0x250 else "?" for ch in name)
    return cleaned if len(cleaned) <= max_len else cleaned[:max_len - 3] + "..."

def check_binary(name):
    exe_name = f"{name}.exe" if os.name == "nt" else name
    local = os.path.join(ROOT_DIR, "bin", exe_name)
    return os.path.exists(local) or shutil.which(name) is not None

def format_duration(seconds):
    """Formats seconds into HH:MM:SS.mmm (e.g., 00:10:34.986)."""
    if not seconds or seconds <= 0:
        return "00:00:00.000"
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}"

def build_header(subtitle=None):
    banner = pyfiglet.figlet_format("VidShell", font="slant").rstrip("\n")
    ffmpeg_status = "[bold green]✓ FFmpeg[/bold green]" if check_binary("ffmpeg") else "[bold red]✗ FFmpeg[/bold red]"
    mpv_status = "[bold green]✓ MPV[/bold green]" if check_binary("mpv") else "[bold yellow]! MPV[/bold yellow]"

    footer_line = f"[white]Fast Terminal Video Utility[/white]   |   {ffmpeg_status}   {mpv_status}"
    if subtitle:
        footer_line += f"   |   [bold yellow]{subtitle}[/bold yellow]"

    return Panel.fit(
        f"[bold cyan]{banner}[/bold cyan]\n{footer_line}",
        border_style="cyan",
    )

def preview_in_mpv(path):
    """Opens one fixed-size mpv window for a quick preview."""
    cmd = [
        get_bin("mpv"),
        "--geometry=854x480",        # fixed window size
        "--no-keepaspect-window",    # don't reshape the window to match the video
        "--keep-open=yes",
        "--force-window=immediate",
        "--no-terminal",
        "--really-quiet",
        path,
    ]
    subprocess.run(cmd, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def render_header(subtitle=None):
    """Still used by the other tools."""
    os.system("cls" if os.name == "nt" else "clear")
    console.print(build_header(subtitle))

def probe_media_basic(path):
    """Probes duration, FPS, video/audio codecs, subtitle presence, and interlacing."""
    ffprobe = get_bin("ffprobe")
    info = {
        "duration": 0.0,
        "duration_str": "00:00:00.000",
        "fps_display": "Unknown",
        "numeric_fps": 30.0,
        "codec_summary": "Unknown",
        "is_vfr": False,
        "is_interlaced": False,
        "issue": "Ready / Stream Check",
    }
    cmd = [
        ffprobe, "-v", "quiet",
        "-print_format", "json",
        "-show_format", "-show_streams",
        path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
        data = json.loads(res.stdout)

        if "format" in data and "duration" in data["format"]:
            dur = float(data["format"]["duration"])
            info["duration"] = dur
            info["duration_str"] = format_duration(dur)

        v_codec, a_codec, has_sub = None, None, False
        v_stream = None

        for s in data.get("streams", []):
            stype = s.get("codec_type")
            cname = s.get("codec_name", "").upper()
            if stype == "video" and not v_stream:
                v_stream = s
                v_codec = cname
            elif stype == "audio" and not a_codec:
                a_codec = cname
            elif stype == "subtitle":
                has_sub = True

        # Format short codec + subtitle badge (e.g., "H264/AAC +Sub" or "HEVC/OPUS")
        parts = [p for p in (v_codec, a_codec) if p]
        codec_str = "/".join(parts) if parts else "Unknown"
        if has_sub:
            codec_str += " +Sub"
        info["codec_summary"] = codec_str

        if v_stream:
            r_rate = v_stream.get("r_frame_rate", "30/1")
            avg_rate = v_stream.get("avg_frame_rate", "30/1")
            field_order = v_stream.get("field_order", "progressive")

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
                issues.append("Interlaced")
            if info["is_vfr"]:
                issues.append("VFR Drift")
            info["issue"] = " + ".join(issues) if issues else "Ready"
    except Exception:
        pass

    return info


def render_file_table(items, title="Loaded Videos", extra_col_name=None, extra_col_fn=None):
    """
    Universal table across all tools:
    # | File Name | Size | FPS | Duration | Codecs/Sub | [Optional Tool Column]
    """
    total = len(items)
    table = Table(title=f"{title} ({total} File{'s' if total != 1 else ''})", border_style="blue")
    table.add_column("#", style="cyan", width=3)
    table.add_column("File Name", style="white", width=32, no_wrap=True)
    table.add_column("Size", justify="right", style="green", width=9)
    table.add_column("FPS", justify="center", style="yellow", width=10)
    table.add_column("Duration", justify="center", style="cyan", width=13)
    table.add_column("Codecs", justify="center", style="bright_blue", width=12)

    if extra_col_name:
        table.add_column(extra_col_name, style="magenta", min_width=24, no_wrap=True)   

    def build_row(idx_label, item):
        fpath = item["path"]
        meta = item.get("meta", item)
        size_mb = round(os.path.getsize(fpath) / (1024 * 1024), 2)
        fps_str = meta.get("fps_display", "-")
        dur_str = meta.get("duration_str", "00:00:00.000")
        codec_str = meta.get("codec_summary", "-")

        raw_name = os.path.basename(fpath)
        short_name = safe_name(os.path.basename(item["path"]), 34)

        row = [idx_label, short_name, f"{size_mb} MB", fps_str, dur_str, codec_str]
        if extra_col_name and extra_col_fn:
            row.append(extra_col_fn(item))
        return row

    if total <= 12:
        for i, item in enumerate(items, start=1):
            table.add_row(*build_row(str(i), item))
    else:
        for i in range(5):
            table.add_row(*build_row(str(i + 1), items[i]))
        ellipsis_row = ["...", f"[bold yellow]... {total - 10} more files ...[/bold yellow]", "...", "...", "...", "..."]
        if extra_col_name:
            ellipsis_row.append("...")
        table.add_row(*ellipsis_row)
        for i in range(total - 5, total):
            table.add_row(*build_row(str(i + 1), items[i]))

    console.print(table)

def probe_page_items(page_items):
    """Probes only the items visible on the current page in parallel (~0.3s)."""
    to_probe = [x for x in page_items if not x.get("_probed")]
    if not to_probe:
        return

    def worker(item):
        meta = probe_media_basic(item["path"])
        item["meta"] = meta
        item["duration"] = meta["duration"]
        item["_probed"] = True

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, to_probe))

def probe_visible_items(items):
    """Probes only the visible summary rows in parallel (~1s even for 2,000+ files)."""
    targets = items if len(items) <= 12 else (items[:5] + items[-5:])
    probe_page_items(targets)
def flush_keys():
    """Throw away any keys typed into the console while mpv was open."""
    if os.name == "nt":
        import msvcrt
        while msvcrt.kbhit():
            msvcrt.getch()
def read_nav_key():
    """Reads single navigation keys (Up, Down, Left, Right, Enter, Space, Esc, chars) cleanly."""
    if os.name == "nt":
        import msvcrt
        ch = msvcrt.getch()
        if ch in (b"\x00", b"\xe0"):  # Special arrow keys on Windows
            code = msvcrt.getch()
            return {b"H": "UP", b"P": "DOWN", b"K": "LEFT", b"M": "RIGHT"}.get(code, "")
        if ch == b"\r":
            return "ENTER"
        if ch == b"\x1b":
            return "ESC"
        if ch == b" ":
            return "SPACE"
        return ch.decode("utf-8", errors="ignore").lower()
    else:
        import tty, termios
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            ch = sys.stdin.read(1)
            if ch == "\x1b":
                seq = sys.stdin.read(2)
                return {"[A": "UP", "[B": "DOWN", "[D": "LEFT", "[C": "RIGHT"}.get(seq, "ESC")
            if ch in ("\r", "\n"):
                return "ENTER"
            if ch == " ":
                return "SPACE"
            return ch.lower()
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)

def interactive_table_view(
    items,
    header_subtitle="Queue Browser",
    mode="preview",          # "preview" | "select_one" | "multi_select"
    page_size=12,
    extra_col_name=None,
    extra_col_fn=None,
    mpv_preview_fn= None,
):
    """
    Zero-lag, zero-flicker interactive Rich table:
    - Renders pages instantly (0ms) with Size & File Name
    - Background threads scan FPS/Duration/Codecs and fill cells live as they arrive
    - Arrow keys never block or lag
    """
    filtered_indices = list(range(len(items)))
    active_filter = ""
    search_buffer = None          # None = not searching, a string = typing a search
    saved_filter = ([], "")       # filter to restore if you cancel with Esc
    page = 0
    cursor_in_page = 0
    selected_set = set()
    stop_bg = threading.Event()
    ui_lock = threading.Lock()

    def get_slice():
        total_filtered = len(filtered_indices)
        total_pages = max(1, (total_filtered + page_size - 1) // page_size)
        p = max(0, min(page, total_pages - 1))
        start_idx = p * page_size
        end_idx = min(start_idx + page_size, total_filtered)
        return p, total_pages, total_filtered, filtered_indices[start_idx:end_idx]
    def clear_filter():
        nonlocal filtered_indices, active_filter, page, cursor_in_page
        filtered_indices = list(range(len(items)))
        active_filter = ""
        page = 0
        cursor_in_page = 0
    def apply_search(q):
        nonlocal filtered_indices, active_filter, page, cursor_in_page
        q = q.strip().lower()
        if not q or q.isdigit():
            filtered_indices = list(range(len(items)))
            active_filter = ""
        else:
            filtered_indices = [
                i for i, x in enumerate(items)
                if q in os.path.basename(x["path"]).lower()
            ]
            active_filter = q
        page = 0
        cursor_in_page = 0
    def build_table_view():
        nonlocal page, cursor_in_page
        page, total_pages, total_filtered, slice_indices = get_slice()
        cursor_in_page = max(0, min(cursor_in_page, max(0, len(slice_indices) - 1)))

        filter_label = f"  🔍 \"{active_filter}\"" if active_filter else ""
        table = Table(
            title=f"Queue Browser — Page {page + 1} / {total_pages} ({total_filtered} Files){filter_label}",
            border_style="blue",
        )
        table.add_column("#", style="cyan", width=5)
        table.add_column("File Name", width=36, no_wrap=True)
        table.add_column("Size", justify="right", style="green", width=9)
        table.add_column("FPS", justify="center", style="yellow", width=10)
        table.add_column("Duration", justify="center", style="cyan", width=13)
        table.add_column("Codecs", justify="center", style="bright_blue", width=12)
        if extra_col_name:
            table.add_column(extra_col_name, style="magenta", min_width=22, no_wrap=True)

        for row_pos, orig_idx in enumerate(slice_indices):
            item = items[orig_idx]
            meta = item.get("meta")
            raw_name = os.path.basename(item["path"])
            short_name = safe_name(os.path.basename(item["path"]), 34)

            is_focused = (row_pos == cursor_in_page)
            is_checked = (orig_idx in selected_set)

            idx_cell = f"{'✓' if is_checked else ' '}{orig_idx + 1}"
            if is_focused:
                name_cell = f"[bold black on bright_white] {short_name.ljust(34)} [/bold black on bright_white]"
            else:
                name_cell = f"[white] {short_name}[/white]"

            # Show live values once probed, or clean subtle placeholder while scanning
            fps_val = meta["fps_display"] if meta else "[dim]...[/dim]"
            dur_val = meta["duration_str"] if meta else "[dim]--:--:--[/dim]"
            cod_val = meta["codec_summary"] if meta else "[dim]...[/dim]"

            row = [
                idx_cell,
                name_cell,
                f"{round(os.path.getsize(item['path']) / (1024 * 1024), 2)} MB",
                fps_val,
                dur_val,
                cod_val,
            ]
            if extra_col_name and extra_col_fn:
                row.append(extra_col_fn(item))
            table.add_row(*row)

        action_hint = r"\[Enter] Preview in MPV" if mode == "preview" else (
            r"\[Space] Toggle  \[Enter] Confirm" if mode == "multi_select" else r"\[Enter] Select File"
        )
        clear_hint = r"[bold white]\[C/Esc][/bold white] Clear filter   " if active_filter else ""
        legend = (
            f"[dim]Controls: [bold white]\[↑/↓][/bold white] Move   "
            f"[bold white]\[←/→][/bold white] Page ({page + 1}/{total_pages})   "
            f"[bold white]{action_hint}[/bold white]   "
            f"[bold white]\[/][/bold white] Search   "
            f"{clear_hint}"
            f"[bold white]\[Esc][/bold white] Continue[/dim]"
        )
        if search_buffer is not None:
            legend = (
                f"[bold yellow]Search:[/bold yellow] {escape(search_buffer)}▌   "
                r"[dim]\[Enter] Apply   \[Esc] Cancel   (type a number to jump to that file)[/dim]"
            )
        return Group(build_header(header_subtitle), table, legend)

    with Live(build_table_view(), console=console, auto_refresh=False, screen=True) as live:

        def background_prober():
            """Continuously probes unprobed files, prioritizing the currently visible page first."""
            while not stop_bg.is_set():
                with ui_lock:
                    _, _, _, visible_idxs = get_slice()
                    visible_unprobed = [
                        i for i in visible_idxs
                        if not items[i].get("_probed") and not items[i].get("_probing")
                    ]
                    if visible_unprobed:
                        target_idx = visible_unprobed[0]
                    else:
                        rest = [
                            i for i in range(len(items))
                            if not items[i].get("_probed") and not items[i].get("_probing")
                        ]
                        if not rest:
                            break
                        target_idx = rest[0]
                    items[target_idx]["_probing"] = True

                item = items[target_idx]
                meta = probe_media_basic(item["path"])
                item["meta"] = meta
                item["duration"] = meta["duration"]
                item["_probed"] = True

                with ui_lock:
                    _, _, _, now_visible = get_slice()
                    if target_idx in now_visible and not stop_bg.is_set():
                        live.update(build_table_view(), refresh=True)

        # Launch 4 lightweight background threads so rows populate rapidly without blocking UI
        workers = [threading.Thread(target=background_prober, daemon=True) for _ in range(4)]
        for w in workers:
            w.start()

        try:
            while True:
                key = read_nav_key()
                with ui_lock:
                    _, total_pages, _, slice_indices = get_slice()
                    if search_buffer is not None:
                        if key == "ESC":                       # cancel, restore old filter
                            filtered_indices, active_filter = saved_filter
                            search_buffer = None
                            page = 0
                            cursor_in_page = 0
                        elif key == "ENTER":
                            q = search_buffer.strip()
                            search_buffer = None
                            if q.isdigit():                    # jump to file number
                                num = int(q) - 1
                                if 0 <= num < len(items):
                                    clear_filter()
                                    page = num // page_size
                                    cursor_in_page = num % page_size
                            elif q and not filtered_indices:   # no matches, keep old view
                                filtered_indices, active_filter = saved_filter
                                page = 0
                                cursor_in_page = 0
                        else:
                            if key in ("\x08", "\x7f"):        # backspace (Windows / Linux)
                                search_buffer = search_buffer[:-1]
                            elif key == "SPACE":
                                search_buffer += " "
                            elif len(key) == 1 and key.isprintable():
                                search_buffer += key
                            if search_buffer is not None:
                                apply_search(search_buffer)
                        live.update(build_table_view(), refresh=True)
                        continue
                    if key == "UP":
                        if cursor_in_page > 0:
                            cursor_in_page -= 1
                        elif page > 0:
                            page -= 1
                            cursor_in_page = page_size - 1
                    elif key == "DOWN":
                        if cursor_in_page + 1 < len(slice_indices):
                            cursor_in_page += 1
                        elif page + 1 < total_pages:
                            page += 1
                            cursor_in_page = 0
                    elif key == "LEFT" and page > 0:
                        page -= 1
                        cursor_in_page = 0
                    elif key == "RIGHT" and page + 1 < total_pages:
                        page += 1
                        cursor_in_page = 0
                    elif key == "SPACE" and mode == "multi_select" and slice_indices:
                        target = slice_indices[cursor_in_page]
                        if target in selected_set:
                            selected_set.remove(target)
                        else:
                            selected_set.add(target)
                    elif key == "ENTER" and slice_indices:
                        target = slice_indices[cursor_in_page]
                        if mode == "preview" and mpv_preview_fn:
                            mpv_preview_fn(items[target]["path"])   # no live.stop() / live.start()
                            flush_keys()                            # drop keys pressed while mpv was open
                        elif mode == "multi_select":
                            return sorted(list(selected_set)) if selected_set else [target]
                        else:
                            return target
                    elif key == "/":
                        saved_filter = (list(filtered_indices), active_filter)
                        search_buffer = ""
                    elif key == "c" and active_filter:
                        clear_filter()
                    elif key == "ESC":
                        if active_filter:
                            clear_filter()
                        else:
                            return None
                    elif key == "q":
                        return None

                    live.update(build_table_view(), refresh=True)
        finally:
            stop_bg.set()
