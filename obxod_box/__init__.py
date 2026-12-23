"""Точка входа для Briefcase (Android).

Briefcase запускает пакет с именем `module_name` и сам вызывает
`main().main_loop()`, поэтому App здесь не создаётся на импорте.
"""

from main import main as _main


def main():
    return _main()
