import os
import sys
import questionary
from rich.console import Console

from tools import repair, trim
from utils.logger import log_event, log_exception
from utils.ui import render_header

console = Console()


def set_window_size(cols=120, lines=36):
    if os.name == "nt":
        os.system(f"mode con: cols={cols} lines={lines}")
    else:
        sys.stdout.write(f"\x1b[8;{lines};{cols}t")
        sys.stdout.flush()


def main():
    set_window_size()
    while True:
        render_header()

        choice = questionary.select(
            "Select a Video Tool: (Use arrow keys or press 1-7)",
            choices=[
                "1. Trim / Cut",
                "2. Smart Merge (Coming Soon)",
                "3. Compress (Coming Soon)",
                "4. Rotate / Flip (Coming Soon)",
                "5. Audio Tools (Coming Soon)",
                "6. Full Re-Encode & Damaged Recording Repair",
                "Exit",
            ],
            use_shortcuts=True,
        ).ask()

        if not choice or choice == "Exit":
            console.print("[cyan]Goodbye![/cyan]")
            break

        if choice.startswith("1."):
            trim.run()
        elif choice.startswith("6."):
            repair.run()
        else:
            console.print("\n[yellow]This module hasn't been wired up yet.[/yellow]")
            input("Press Enter to return to menu...")


if __name__ == "__main__":
    log_event("INFO", "main", "VidShell started.")
    try:
        main()
    except Exception as e:
        crash_file = log_exception("main", e)
        console.print(f"\n[bold red]An unexpected software error occurred:[/bold red] {e}")
        console.print(f"[yellow]Full bug report saved to:[/yellow] [underline]{crash_file}[/underline]")
        input("Press Enter to exit...")