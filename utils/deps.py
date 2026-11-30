"""
utils/deps.py - checks for ffmpeg, ffprobe and mpv, and installs them into bin/
(next to VidShell) on Windows. On Linux/macOS it only shows the install command.

Public functions:
    ensure_dependencies()  -> True if everything is ready, False if VidShell should exit
    manage_tools()         -> menu to see tool versions and re-download the latest
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

import questionary
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.table import Table

from utils.ui import ROOT_DIR, check_binary, get_bin, render_header

console = Console()

BIN_DIR = os.path.join(ROOT_DIR, "bin")
USER_AGENT = "VidShell-installer"

# ffmpeg: gyan.dev "full" release build (always the newest release)
FFMPEG_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-full.7z"
# Backup if gyan.dev is unreachable: gyan.dev's own GitHub mirror
FFMPEG_MIRROR_API = "https://api.github.com/repos/GyanD/codexffmpeg/releases/latest"

# mpv: newest Windows build. The file is found by name, so no hash is hard-coded.
MPV_RELEASE_APIS = [
    "https://api.github.com/repos/shinchiro/mpv-winbuild-cmake/releases/latest",
    "https://api.github.com/repos/zhongfly/mpv-winbuild/releases/latest",
]

TOOLS = {
    "ffmpeg": "Cutting, merging, re-encoding",
    "ffprobe": "Reading duration, FPS and codecs",
    "mpv": "Video preview and visual cut marking",
}
PACKAGE_OF = {"ffmpeg": "ffmpeg", "ffprobe": "ffmpeg", "mpv": "mpv"}


class InstallError(Exception):
    """Something went wrong while downloading or installing a tool."""


# --------------------------------------------------------------------------- #
# Checking
# --------------------------------------------------------------------------- #
def missing_tools():
    return [name for name in TOOLS if not check_binary(name)]


def verify_tool(name):
    """Actually runs the tool. Returns (works, first line of its version output)."""
    flag = "--version" if name == "mpv" else "-version"
    try:
        res = subprocess.run(
            [get_bin(name), flag],
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
            errors="replace",
        )
        lines = (res.stdout or res.stderr).strip().splitlines()
        return res.returncode == 0, (lines[0] if lines else "")
    except Exception as e:
        return False, str(e)


def status_table(names, check_run=True):
    table = Table(border_style="blue")
    table.add_column("Tool", style="bold white")
    table.add_column("Status", justify="center")
    table.add_column("Used for", style="dim")
    table.add_column("Version", style="cyan", no_wrap=True, overflow="ellipsis", max_width=46)
    for name in names:
        if not check_binary(name):
            table.add_row(name, "[bold red]✗ Missing[/bold red]", TOOLS[name], "")
            continue
        if check_run:
            ok, version = verify_tool(name)
            status = "[bold green]✓ Ready[/bold green]" if ok else "[bold red]✗ Won't start[/bold red]"
            table.add_row(name, status, TOOLS[name], escape(version))
        else:
            table.add_row(name, "[bold green]✓ Found[/bold green]", TOOLS[name], "")
    return table


# --------------------------------------------------------------------------- #
# Network helpers
# --------------------------------------------------------------------------- #
def _open(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(req, timeout=timeout)


def _get_json(url):
    with _open(url) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get_text(url):
    with _open(url) as resp:
        return resp.read().decode("utf-8", errors="replace")


def pick_mpv_asset(assets):
    """Picks the plain 64-bit mpv player archive (works on any CPU).

    Wanted:  mpv-x86_64-20261111-git-bcde6b93cc.7z
    Skipped: mpv-dev-... (libmpv), ...-v3-... (needs a newer CPU), lgpl, gcc, debug
    """
    for asset in assets:
        name = asset.get("name", "")
        low = name.lower()
        if (
            low.startswith("mpv-x86_64-")
            and low.endswith(".7z")
            and not any(bad in low for bad in ("dev", "v3", "lgpl", "gcc", "debug"))
        ):
            return asset
    return None


def resolve_mpv_url():
    last_error = None
    for api in MPV_RELEASE_APIS:
        try:
            data = _get_json(api)
        except Exception as e:
            last_error = e
            continue
        asset = pick_mpv_asset(data.get("assets", []))
        if asset:
            return asset["browser_download_url"]
    raise InstallError(
        "Could not find an mpv download on GitHub"
        + (f" ({last_error})" if last_error else "")
        + "."
    )


def resolve_ffmpeg_mirror_url():
    try:
        data = _get_json(FFMPEG_MIRROR_API)
    except Exception as e:
        raise InstallError(f"The GitHub mirror is not reachable either ({e}).") from e
    for asset in data.get("assets", []):
        if asset.get("name", "").endswith("-full_build.7z"):
            return asset["browser_download_url"]
    raise InstallError("The GitHub mirror has no full ffmpeg build.")


def download(url, dest, label):
    """Downloads with a progress bar (size, speed, time left)."""
    try:
        with _open(url) as resp, open(dest, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0) or None
            received = 0
            with Progress(
                TextColumn("[bold blue]{task.description}"),
                BarColumn(),
                DownloadColumn(),
                TransferSpeedColumn(),
                TimeRemainingColumn(),
                console=console,
            ) as progress:
                task = progress.add_task(label, total=total)
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    received += len(chunk)
                    progress.update(task, advance=len(chunk))
        if total and received < total:
            raise InstallError("The download ended early. Check your connection and try again.")
    except urllib.error.HTTPError as e:
        raise InstallError(f"The server refused the download (HTTP {e.code}).") from e
    except urllib.error.URLError as e:
        raise InstallError(f"No internet or the site is blocked ({e.reason}).") from e
    except OSError as e:
        raise InstallError(f"Download failed: {e}") from e


def verify_sha256(path, sha_url):
    """True = matches, False = corrupted, None = couldn't check (not an error)."""
    try:
        expected = _get_text(sha_url).split()[0].strip().lower()
    except Exception:
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        return None
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest() == expected


# --------------------------------------------------------------------------- #
# Unpacking
# --------------------------------------------------------------------------- #
def extract_archive(archive, out_dir, wanted_names):
    """Unpacks only the wanted files (by file name) from a .7z into out_dir."""
    wanted = {n.lower() for n in wanted_names}
    py7zr_error = None
    try:
        import py7zr

        with py7zr.SevenZipFile(archive) as z:
            targets = [n for n in z.getnames() if os.path.basename(n).lower() in wanted]
            if not targets:
                raise InstallError("The downloaded archive doesn't contain the expected files.")
            z.extract(path=out_dir, targets=targets)
        return
    except InstallError:
        raise
    except Exception as e:  # py7zr missing or can't read this archive
        py7zr_error = e

    # Fallback: a 7-Zip the user already has
    seven = (
        shutil.which("7z")
        or shutil.which("7za")
        or shutil.which("7zr")
        or next(
            (p for p in (r"C:\Program Files\7-Zip\7z.exe", r"C:\Program Files (x86)\7-Zip\7z.exe") if os.path.exists(p)),
            None,
        )
    )
    if seven:
        res = subprocess.run(
            [seven, "x", "-y", f"-o{out_dir}", archive],
            capture_output=True,
            text=True,
            errors="replace",
        )
        if res.returncode == 0:
            return
        raise InstallError(f"7-Zip could not unpack the archive: {res.stderr.strip()[:200]}")

    raise InstallError(
        f"Could not unpack the archive ({py7zr_error}). "
        "Install 7-Zip from 7-zip.org and try again."
    )


def find_file(root, name):
    for folder, _, files in os.walk(root):
        for f in files:
            if f.lower() == name.lower():
                return os.path.join(folder, f)
    return None


def install_file(src, dest_dir):
    """Copies to a .part file first, then swaps it in, so a failure never leaves half a file."""
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, os.path.basename(src))
    part = dest + ".part"
    shutil.copy2(src, part)
    os.replace(part, dest)


# --------------------------------------------------------------------------- #
# Installing (Windows)
# --------------------------------------------------------------------------- #
def install_ffmpeg():
    tmp = tempfile.mkdtemp(prefix="vidshell_ffmpeg_")
    try:
        archive = os.path.join(tmp, "ffmpeg.7z")
        try:
            download(FFMPEG_URL, archive, "FFmpeg (gyan.dev full build)")
            if verify_sha256(archive, FFMPEG_URL + ".sha256") is False:
                raise InstallError("The download is corrupted (checksum mismatch).")
        except InstallError as first_error:
            console.print(f"[yellow]{escape(str(first_error))} Trying the GitHub mirror...[/yellow]")
            download(resolve_ffmpeg_mirror_url(), archive, "FFmpeg (GitHub mirror)")

        out = os.path.join(tmp, "out")
        with console.status("[cyan]Unpacking FFmpeg (this can take a minute)...[/cyan]"):
            extract_archive(archive, out, ["ffmpeg.exe", "ffprobe.exe"])
        for exe in ("ffmpeg.exe", "ffprobe.exe"):
            src = find_file(out, exe)
            if not src:
                raise InstallError(f"{exe} was not found inside the download.")
            install_file(src, BIN_DIR)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def install_mpv():
    tmp = tempfile.mkdtemp(prefix="vidshell_mpv_")
    try:
        with console.status("[cyan]Looking up the latest mpv build...[/cyan]"):
            url = resolve_mpv_url()
        archive = os.path.join(tmp, "mpv.7z")
        download(url, archive, "mpv")

        out = os.path.join(tmp, "out")
        with console.status("[cyan]Unpacking mpv...[/cyan]"):
            extract_archive(archive, out, ["mpv.exe", "d3dcompiler_43.dll"])
        mpv_exe = find_file(out, "mpv.exe")
        if not mpv_exe:
            raise InstallError("mpv.exe was not found inside the download.")
        install_file(mpv_exe, BIN_DIR)
        dll = find_file(out, "d3dcompiler_43.dll")  # only present in some builds
        if dll:
            install_file(dll, BIN_DIR)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


INSTALLERS = {"ffmpeg": install_ffmpeg, "mpv": install_mpv}


def install_packages(packages):
    """Installs the given packages ('ffmpeg', 'mpv'). Returns True if all tools then run."""
    try:
        for pkg in packages:
            console.print(f"\n[bold cyan]Installing {pkg}...[/bold cyan]")
            INSTALLERS[pkg]()
    except InstallError as e:
        console.print(Panel(f"[bold red]{escape(str(e))}[/bold red]", title="Install failed", border_style="red"))
        return False
    except KeyboardInterrupt:
        console.print("\n[yellow]Cancelled. Nothing was half-installed.[/yellow]")
        return False
    except Exception as e:
        console.print(Panel(f"[bold red]Unexpected error: {escape(str(e))}[/bold red]", title="Install failed", border_style="red"))
        return False

    names = [n for n in TOOLS if PACKAGE_OF[n] in packages]
    with console.status("[cyan]Checking that the tools start...[/cyan]"):
        results = {n: verify_tool(n)[0] for n in names}
    console.print(status_table(names))
    if not all(results.values()):
        console.print("[bold red]A tool was installed but won't start.[/bold red] "
                      "Antivirus may have blocked it, or the download was damaged.")
        return False
    return True


# --------------------------------------------------------------------------- #
# Linux / macOS: show the command only
# --------------------------------------------------------------------------- #
def install_hint():
    if sys.platform == "darwin":
        return "brew install ffmpeg mpv"
    ids = set()
    try:
        with open("/etc/os-release", encoding="utf-8") as f:
            for line in f:
                if line.startswith(("ID=", "ID_LIKE=")):
                    ids.update(line.split("=", 1)[1].strip().strip('"').lower().split())
    except OSError:
        pass
    if ids & {"debian", "ubuntu", "linuxmint", "pop", "zorin", "raspbian"}:
        return "sudo apt install ffmpeg mpv"
    if ids & {"fedora", "rhel", "centos"}:
        return "sudo dnf install ffmpeg mpv   (Fedora may need the RPM Fusion repo for ffmpeg)"
    if ids & {"arch", "manjaro", "endeavouros"}:
        return "sudo pacman -S ffmpeg mpv"
    if ids & {"opensuse", "suse"}:
        return "sudo zypper install ffmpeg mpv"
    if "alpine" in ids:
        return "sudo apk add ffmpeg mpv"
    return "Install ffmpeg and mpv with your package manager."


# --------------------------------------------------------------------------- #
# Screens
# --------------------------------------------------------------------------- #
def ensure_dependencies():
    """Call once at startup. Returns True when ffmpeg, ffprobe and mpv are all available."""
    while True:
        missing = missing_tools()
        if not missing:
            return True

        render_header("Setup")
        console.print(Panel(
            "[bold yellow]Some required tools were not found.[/bold yellow]\n"
            "VidShell needs them to preview, cut and convert videos.",
            border_style="yellow",
        ))
        console.print(status_table(TOOLS, check_run=False))

        # ---- Linux / macOS: show the command, never download ----
        if os.name != "nt":
            console.print(Panel(
                f"Install them with:\n\n  [bold white]{escape(install_hint())}[/bold white]",
                title="How to install",
                border_style="cyan",
            ))
            choice = questionary.select(
                "After installing, what next?",
                choices=["Check again", "Exit VidShell"],
            ).ask()
            if choice != "Check again":
                return False
            continue

        # ---- Windows: download into bin/ next to VidShell ----
        console.print(f"[dim]They will be saved in: {escape(BIN_DIR)}[/dim]\n")
        agree = questionary.confirm("Download and install the missing tools now?", default=True).ask()
        if not agree:
            console.print(Panel(
                "[bold red]VidShell can't process videos without these tools.[/bold red]\n"
                "Start VidShell again whenever you're ready to install them.",
                border_style="red",
            ))
            input("\nPress Enter to exit...")
            return False

        packages = sorted({PACKAGE_OF[n] for n in missing})
        if install_packages(packages):
            input("\nAll set. Press Enter to continue...")
            continue  # loop re-checks and returns True

        choice = questionary.select("What now?", choices=["Try again", "Exit VidShell"]).ask()
        if choice != "Try again":
            return False


def manage_tools():
    """Menu entry: 'Check / update tools'."""
    while True:
        render_header("Tools")
        with console.status("[cyan]Checking tools...[/cyan]"):
            table = status_table(TOOLS)
        console.print(table)

        if os.name != "nt":
            console.print(Panel(
                f"On this system the package manager keeps them up to date:\n\n"
                f"  [bold white]{escape(install_hint())}[/bold white]",
                border_style="cyan",
            ))
            input("\nPress Enter to go back...")
            return

        console.print(f"[dim]Location: {escape(BIN_DIR)}[/dim]\n")
        choice = questionary.select(
            "What would you like to do?",
            choices=[
                "Re-download latest FFmpeg (+ ffprobe)",
                "Re-download latest mpv",
                "Back",
            ],
        ).ask()
        if not choice or choice == "Back":
            return
        package = "ffmpeg" if "FFmpeg" in choice else "mpv"
        install_packages([package])
        input("\nPress Enter to continue...")