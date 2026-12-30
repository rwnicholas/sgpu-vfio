"""Console presentation helpers using rich when available, with clean ANSI fallback."""

from __future__ import annotations

import sys
from typing import Iterable

try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table
    from rich.syntax import Syntax

    HAS_RICH = True
except ImportError:
    HAS_RICH = False

from .models import CheckResult, Severity


class UI:
    def __init__(self, no_color: bool = False) -> None:
        self.no_color = no_color
        self._console = Console(no_color=no_color) if HAS_RICH else None

    def banner(self, title: str, subtitle: str = "") -> None:
        if self._console:
            text = f"[bold cyan]{title}[/bold cyan]"
            if subtitle:
                text += f"\n[dim]{subtitle}[/dim]"
            self._console.print(Panel(text, border_style="cyan", expand=False))
        else:
            print(f"=== {title} ===")
            if subtitle:
                print(subtitle)
            print()

    def section(self, title: str) -> None:
        if self._console:
            self._console.print(f"\n[bold blue]▸ {title}[/bold blue]")
        else:
            print(f"\n>> {title}")

    def info(self, message: str) -> None:
        if self._console:
            self._console.print(f"[cyan]ℹ[/cyan] {message}")
        else:
            print(f"[INFO] {message}")

    def success(self, message: str) -> None:
        if self._console:
            self._console.print(f"[bold green]✔[/bold green] {message}")
        else:
            print(f"[OK] {message}")

    def warn(self, message: str) -> None:
        if self._console:
            self._console.print(f"[bold yellow]⚠[/bold yellow] {message}")
        else:
            print(f"[WARN] {message}")

    def error(self, message: str) -> None:
        if self._console:
            self._console.print(f"[bold red]✖[/bold red] {message}")
        else:
            print(f"[ERROR] {message}", file=sys.stderr)

    def kv_table(self, title: str, rows: Iterable[tuple[str, str]]) -> None:
        rows_list = list(rows)
        if self._console:
            table = Table(title=title, show_header=False, box=None, padding=(0, 2))
            table.add_column("Key", style="bold")
            table.add_column("Value")
            for k, v in rows_list:
                table.add_row(k, v)
            self._console.print(table)
        else:
            print(f"\n--- {title} ---")
            width = max((len(k) for k, _ in rows_list), default=10)
            for k, v in rows_list:
                print(f"  {k:<{width}} : {v}")

    def table(self, title: str, headers: list[str], rows: list[list[str]]) -> None:
        if self._console:
            t = Table(title=title, header_style="bold cyan")
            for h in headers:
                t.add_column(h)
            for r in rows:
                t.add_row(*r)
            self._console.print(t)
        else:
            print(f"\n--- {title} ---")
            print(" | ".join(headers))
            print("-" * 60)
            for r in rows:
                print(" | ".join(r))

    def checks_table(self, results: list[CheckResult]) -> None:
        if self._console:
            t = Table(title="Single-GPU Passthrough Preflight Checks", header_style="bold cyan")
            t.add_column("Status", width=8)
            t.add_column("Check", style="bold")
            t.add_column("Details")
            style_map = {
                Severity.PASS: "[bold green]PASS[/bold green]",
                Severity.WARN: "[bold yellow]WARN[/bold yellow]",
                Severity.FAIL: "[bold red]FAIL[/bold red]",
                Severity.INFO: "[cyan]INFO[/cyan]",
            }
            for r in results:
                detail = r.detail
                if r.remediation:
                    detail += f"\n[dim]Fix: {r.remediation}[/dim]"
                t.add_row(style_map[r.severity], r.title, detail)
            self._console.print(t)
        else:
            print("\n--- Preflight Checks ---")
            for r in results:
                print(f"[{r.severity.value.upper():4}] {r.title}: {r.detail}")
                if r.remediation:
                    print(f"       Fix: {r.remediation}")

    def code_block(self, content: str, lexer: str = "bash", title: str = "") -> None:
        if self._console:
            syn = Syntax(content, lexer, theme="monokai", line_numbers=False, word_wrap=True)
            self._console.print(Panel(syn, title=title or None, border_style="dim"))
        else:
            if title:
                print(f"\n--- {title} ---")
            print(content)

    def prompt(self, question: str, default: str = "") -> str:
        suffix = f" [{default}]" if default else ""
        ans = input(f"{question}{suffix}: ").strip()
        return ans if ans else default

    def confirm(self, question: str, default: bool = False) -> bool:
        hint = "Y/n" if default else "y/N"
        ans = input(f"{question} [{hint}]: ").strip().lower()
        if not ans:
            return default
        return ans in {"y", "yes", "s", "sim"}
