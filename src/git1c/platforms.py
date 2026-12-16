"""Поиск программ платформы 1С точной версии.

``GIT1C_PLATFORMS_DIR`` указывает каталог, в котором лежат каталоги версий. Поддерживаются
раскладки установки платформы:

- Linux: ``/opt/1cv8/x86_64/8.3.27.1936/ibcmd`` (``GIT1C_PLATFORMS_DIR=/opt/1cv8``);
- Windows: ``C:\\Program Files\\1cv8\\8.3.27.1936\\bin\\ibcmd.exe``
  (``GIT1C_PLATFORMS_DIR=C:\\Program Files\\1cv8``);
- произвольный каталог с подкаталогами версий: ``<каталог>/8.3.27.1936/ibcmd``.
"""

from __future__ import annotations

import sys
from pathlib import Path

from .model import Git1cError

PROGRAMS = ("ibcmd", "1cv8")


def find_program(root: Path | None, version: str, program: str) -> Path:
    if root is None:
        raise Git1cError("не задан каталог платформ 1С (GIT1C_PLATFORMS_DIR)")
    name = f"{program}.exe" if sys.platform == "win32" else program
    candidates = [
        root / version / name,
        root / version / "bin" / name,
        root / "x86_64" / version / name,
        root / "x86_64" / version / "bin" / name,
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise Git1cError(
        f"платформа {version}: не найдена программа {name} в {root} "
        f"(проверено: {', '.join(str(p.relative_to(root)) for p in candidates)})"
    )


def installed_versions(root: Path | None) -> set[str]:
    """Версии платформы в каталоге платформ: ``<версия>/`` и ``x86_64/<версия>/``."""
    import re

    found: set[str] = set()
    if root is None:
        return found
    for base in (root, root / "x86_64"):
        if base.is_dir():
            found |= {p.name for p in base.iterdir() if p.is_dir() and re.fullmatch(r"\d+(\.\d+){3}", p.name)}
    return found
