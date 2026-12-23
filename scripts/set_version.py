"""Записывает версию приложения в pyproject.toml и version.py.

Регэксп по строке, а не полный парсинг TOML — чтобы не переформатировать файл.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"
VERSION_PY = ROOT / "version.py"

_VERSION_RE = re.compile(r'^version\s*=\s*"[^"]*"', re.MULTILINE)
_APP_VERSION_RE = re.compile(
    r'^__version__\s*=\s*["\'][^"\']*["\']', re.MULTILINE
)


def set_version(
    version: str,
    path: Path = PYPROJECT,
    version_path: Path | None = None,
) -> None:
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

    if version_path is None:
        version_path = VERSION_PY if path == PYPROJECT else path.with_name("version.py")
    app_version_text = version_path.read_text(encoding="utf-8")
    new_app_version_text, count = _APP_VERSION_RE.subn(
        f'__version__ = "{version}"', app_version_text, count=1
    )
    if count != 1:
        raise SystemExit(f'__version__ = "..." не найден в {version_path}')

    path.write_text(head + new_body + tail, encoding="utf-8")
    version_path.write_text(new_app_version_text, encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: set_version.py <version>", file=sys.stderr)
        return 2
    version = argv[1].lstrip("v")
    set_version(version)
    print(f"pyproject.toml and version.py: version = {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
