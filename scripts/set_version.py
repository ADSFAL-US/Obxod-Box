"""Записывает версию в pyproject.toml (секция [tool.briefcase]).

Регэксп по строке, а не полный парсинг TOML — чтобы не переформатировать файл.
version.py не трогает: его пишет mkbuild.ps1 в Windows-job.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"

_VERSION_RE = re.compile(r'^version\s*=\s*"[^"]*"', re.MULTILINE)


def set_version(version: str, path: Path = PYPROJECT) -> None:
    text = path.read_text(encoding="utf-8")
    section_start = text.find("[tool.briefcase]")
    if section_start < 0:
        raise SystemExit("[tool.briefcase] не найден в pyproject.toml")
    next_section = text.find("\n[", section_start + 1)
    if next_section < 0:
        next_section = len(text)
    head, body, tail = (
        text[:section_start],
        text[section_start:next_section],
        text[next_section:],
    )
    new_body, count = _VERSION_RE.subn(f'version = "{version}"', body, count=1)
    if count != 1:
        raise SystemExit('version = "..." не найден в [tool.briefcase]')
    path.write_text(head + new_body + tail, encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: set_version.py <version>", file=sys.stderr)
        return 2
    version = argv[1].lstrip("v")
    set_version(version)
    print(f"pyproject.toml: version = {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
