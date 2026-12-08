"""Собирает спрайт иконок студии из отдельных файлов Tabler Icons (studio/icons/*.svg, набор outline).

Запуск из корня репозитория: python studio/build_icons.py. Результат — src/duckbase/_studio/icons.svg.
Иконки берутся только из Tabler: github.com/tabler/tabler-icons (MIT).
"""

import re
from pathlib import Path

HERE = Path(__file__).parent
OUT = HERE.parent / "src" / "duckbase" / "_studio" / "icons.svg"
# лицензия MIT требует, чтобы уведомление шло вместе с копиями: строка в спрайте и полный текст рядом с ним
NOTICE = (
    "<!-- Tabler Icons, github.com/tabler/tabler-icons. MIT License, Copyright (c) 2020-2026 Paweł Kuna. "
    "Текст лицензии: LICENSE-tabler-icons.txt -->"
)


def build() -> str:
    symbols = []
    for path in sorted((HERE / "icons").glob("*.svg")):
        text = re.sub(r"<!--.*?-->", "", path.read_text(encoding="utf-8"), flags=re.S)
        inner = re.search(r"<svg[^>]*>(.*)</svg>", text, flags=re.S).group(1)
        symbols.append(f'<symbol id="{path.stem}" viewBox="0 0 24 24">{" ".join(inner.split())}</symbol>')
    return (
        f'{NOTICE}\n<svg xmlns="http://www.w3.org/2000/svg" style="display:none">\n' + "\n".join(symbols) + "\n</svg>\n"
    )


if __name__ == "__main__":
    OUT.write_text(build(), encoding="utf-8")
    print(f"{OUT.name}: {build().count('<symbol ')} иконок")
