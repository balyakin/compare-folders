"""Единое текстовое представление результата для окна и HTML, сохранение отчёта."""

import os
import unicodedata
from datetime import datetime
from html import escape
from itertools import combinations, count
from pathlib import Path
from tempfile import NamedTemporaryFile

from compare import attention, complete, headline, totals
from scan import contains, directory, roots_for

ROLES = ("Источник", "Копия 1", "Копия 2")
PARTS = ("RAW", "JPEG")
CELL_TITLES = (
    "Копия 1 · RAW",
    "Копия 1 · JPEG",
    "Копия 2 · RAW",
    "Копия 2 · JPEG",
)
TABLE_HEADERS = ("Исходный кадр и файлы", *CELL_TITLES)

MEDIA_WARNING = (
    "Папки могут находиться на одном носителе. Программа сравнивает содержимое файлов. "
    "Открываются ли снимки, нужно проверить отдельно"
)
REPORT_WARNING = (
    "Отчёт содержит имена папок, файлов и относительные пути. Проверьте их перед передачей"
)
SCOPE_LIMITATION = (
    "Проверяются только CR3, JPG и JPEG в источнике. MOV, XMP, другие RAW "
    "и остальные форматы не проверяются."
)
METHOD_TEXT = (
    "Совпадением считается совпадение длины и SHA-256 всех байтов непустого исходного "
    "файла и файла в выбранной папке. Одинаковое время, размер, имя и первые блоки файла "
    "сами по себе совпадение не подтверждают. Файлы читаются блоками по 1 МиБ; исходный "
    "файл читается один раз за запуск. Программа не декодирует RAW, не проверяет EXIF, "
    "сохранность правок и целостность самой фотографии."
)
FINISHED_NOTE = (
    "Файл описывает завершённый запуск. Новые изменения в папках он не отслеживает."
)


def visible(text):
    return "".join(
        f"\\u{{{ord(ch):04X}}}"
        if unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} or ch == "\\"
        else ch
        for ch in text
    )


def _local_datetime(ns):
    try:
        return datetime.fromtimestamp(ns / 1_000_000_000).astimezone()
    except (OverflowError, OSError, ValueError):
        return None


def format_mtime(ns):
    """Локальное время изменения файла с явным смещением UTC."""
    if ns is None:
        return "нет данных"
    moment = _local_datetime(ns)
    if moment is None:
        return "недоступно"
    zone = moment.strftime("%z")
    if zone:
        zone = f" UTC{zone[:3]}:{zone[3:]}"
    return moment.strftime("%d.%m.%Y %H:%M:%S") + zone


def format_mtime_short(ns):
    """Компактная запись для строки таблицы; полная дата есть в подробностях."""
    if ns is None:
        return "—"
    moment = _local_datetime(ns)
    if moment is None:
        return "—"
    return moment.strftime("%d.%m %H:%M")


def conflict_time_line(cell):
    if cell.at_path != "different":
        return None
    if cell.source_mtime_ns is None and cell.old_mtime_ns is None:
        return None
    return (
        "Время изменения (локальное): источник "
        f"{format_mtime(cell.source_mtime_ns)} → по старому пути "
        f"{format_mtime(cell.old_mtime_ns)}"
    )


def _with_conflict_times(text, cell):
    if cell.at_path != "different":
        return text
    if cell.source_mtime_ns is None and cell.old_mtime_ns is None:
        return text
    return (
        f"{text} · {format_mtime_short(cell.source_mtime_ns)} → "
        f"{format_mtime_short(cell.old_mtime_ns)}"
    )


def cell_lines(cell, partial=False):
    labels = {
        "found": "Найдено",
        "missing": "Нет точной копии",
        "unknown": "Не проверено",
        "source": "Проблема в источнике",
    }
    lines = [labels[cell.state]]
    if cell.reason:
        lines.append(cell.reason)
    if cell.at_path == "different":
        lines.append("По исходному пути другое содержимое")
        time_line = conflict_time_line(cell)
        if time_line:
            lines.append(time_line)
    elif cell.at_path == "unknown":
        lines.append("Исходный путь не проверен")
    if partial:
        lines.append("Обход копии неполный: известных путей может быть меньше реального")
    if len(cell.hits) > 1:
        lines.append(f"Найдено путей — {len(cell.hits)}")
    lines.extend(visible(p) for p in cell.hits)
    return lines


def html_cell(cell, partial=False):
    return "<td>" + "<br>".join(escape(s) for s in cell_lines(cell, partial=partial)) + "</td>"


def folder_label(root):
    """Только конечное имя папки; абсолютные пути в представление не попадают."""
    name = Path(root).name
    if name:
        return visible(name)
    anchor = Path(root).anchor
    return "корень диска" if anchor and anchor != "/" else "корень файловой системы"


def role_folders(result):
    return tuple((ROLES[i], folder_label(root)) for i, root in enumerate(result.roots))


def device_note(devices):
    pairs = []
    for i, j in combinations(range(len(devices)), 2):
        if devices[i] == devices[j]:
            left = ROLES[i] if i < len(ROLES) else f"Роль {i + 1}"
            right = ROLES[j] if j < len(ROLES) else f"Роль {j + 1}"
            pairs.append(f"{left} — {right}")
    if not pairs:
        return ""
    return (
        "Совпадает st_dev (роли могут относиться к одному тому): "
        + "; ".join(pairs)
        + "."
    )


def sorted_rows(result):
    return tuple(
        sorted(result.rows, key=lambda row: (complete(row), not attention(row), row.name))
    )


def filtered_rows(result, only_attention=False):
    rows = sorted_rows(result)
    if only_attention:
        return tuple(row for row in rows if attention(row))
    return rows


def issue_sections(result):
    sections = []
    for role, catalog in zip(ROLES, result.catalogs):
        entries = tuple((visible(rel), visible(reason)) for rel, reason in catalog.issues)
        sections.append((role, entries))
    return tuple(sections)


def issue_lines(result):
    lines = []
    for role, entries in issue_sections(result):
        if entries:
            lines.append(f"{role}:")
            lines.extend(f"{rel} — {reason}" for rel, reason in entries)
        else:
            lines.append(f"{role}: ошибок обхода и пропусков нет")
    lines.append(ignored_line(result))
    return lines


def issue_count(result):
    return sum(len(catalog.issues) for catalog in result.catalogs)


def ignored_line(result):
    return (
        "Посторонние файлы источника (вне CR3/JPG/JPEG): "
        f"{result.catalogs[0].ignored}"
    )


def empty_table_message(result):
    if any(cat.issues for cat in result.catalogs):
        return "Кадров для показа нет: проверка неполная, часть файлов или папок не прочитана."
    return "В источнике нет CR3, JPG или JPEG."


def summary_lines(result):
    frame_count, full_count, found, missing, unknown, source = totals(result)
    total_parts = 4 * frame_count
    incomplete = any(cat.issues for cat in result.catalogs)
    if incomplete:
        first = (
            f"Наблюдаемо (проверка неполная, без гарантии полноты): кадров {frame_count} · "
            f"полностью найдены {full_count} · совпадений {found} из {total_parts}"
        )
    else:
        first = (
            f"Кадров {frame_count} · Полностью найдены {full_count} · "
            f"Совпадений {found} из {total_parts}"
        )
    second = (
        f"Нет копии {missing} · Не проверено {unknown} · Проблемы источника {source}"
    )
    third = f"Проблемы обхода: {issue_count(result)} · {ignored_line(result)}"
    return first, second, third


def frame_sort_key(row):
    return complete(row), not attention(row), row.name


def source_paths_text(paths):
    if not paths:
        return "нет"
    return ", ".join(visible(path) for path in paths)


def _part_brief(cell, part):
    if cell.state == "found":
        if cell.at_path == "different":
            return 3, _with_conflict_times(f"{part} найден, старый путь занят", cell)
        if cell.at_path == "unknown":
            return 3, f"{part} найден · исходный путь не проверен"
        if len(cell.hits) > 1:
            return 4, f"{part} ×{len(cell.hits)}"
        if cell.at_path == "absent":
            return 5, f"{part} переименован"
        return 6, f"{part} есть"
    if cell.state == "missing":
        if cell.at_path == "different":
            return 0, _with_conflict_times(f"Нет {part} · старый путь занят", cell)
        if cell.at_path == "unknown":
            return 0, f"Нет {part} · исходный путь не проверен"
        return 0, f"Нет {part}"
    if cell.state == "unknown":
        if cell.at_path == "different":
            return 2, _with_conflict_times(
                f"{part} не проверено · старый путь занят", cell
            )
        if cell.at_path == "unknown":
            return 2, f"{part} не проверено · исходный путь не проверен"
        if cell.reason == "Источник проверен не полностью":
            return 2, f"{part} не проверено: источник обойдён не полностью"
        if cell.reason == "Исходный файл не прочитан":
            return 2, f"{part} не проверено: исходный файл не прочитан"
        return 2, f"{part} не проверено"
    if cell.reason == "Нет части в источнике":
        return 1, f"Нет {part} в источнике"
    if cell.reason == "Несколько вариантов в источнике":
        return 1, f"{part}: несколько вариантов в источнике"
    if cell.reason == "Пустой исходный файл":
        return 1, f"{part}: пустой исходный файл"
    if cell.reason == "Повтор содержимого в источнике":
        return 1, f"{part}: повтор содержимого в источнике"
    return 1, f"{part}: проблема в источнике"


def row_summary(row, copy_index):
    """Краткая строка для одной копии; предупреждения не скрываются."""
    cells = row.cells[copy_index * 2 : copy_index * 2 + 2]
    if all(
        cell.state == "found" and cell.at_path == "same" and len(cell.hits) == 1
        for cell in cells
    ):
        return "Обе части есть"
    has_problem = any(
        cell.state != "found" or cell.at_path in ("different", "unknown")
        for cell in cells
    )
    briefs = [_part_brief(cell, part) for cell, part in zip(cells, PARTS)]
    briefs.sort(key=lambda item: item[0])
    if has_problem:
        selected = [text for priority, text in briefs if priority < 6]
    else:
        selected = [text for _, text in briefs]
    return " · ".join(selected) if selected else "Обе части есть"


def detail_lines(row, result):
    lines = [
        f"Кадр: {visible(row.name)}",
        "Исходные файлы:",
        f"  RAW: {source_paths_text(row.raw)}",
        f"  JPEG: {source_paths_text(row.jpeg)}",
    ]
    for index, cell in enumerate(row.cells):
        catalog_index = 1 if index < 2 else 2
        partial = bool(result.catalogs[catalog_index].issues)
        cell_text = cell_lines(cell, partial=partial)
        lines.append("")
        lines.append(f"{CELL_TITLES[index]}: {cell_text[0]}")
        lines.extend(f"  {line}" for line in cell_text[1:])
    return tuple(lines)


def _source_cell_html(row):
    parts = [
        f"<strong>{escape(visible(row.name))}</strong>",
        f"RAW: {escape(source_paths_text(row.raw))}",
        f"JPEG: {escape(source_paths_text(row.jpeg))}",
    ]
    return "<td>" + "<br>".join(parts) + "</td>"


def render_html(result):
    """Автономный HTML завершённого запуска; имена файлов остаются текстом."""
    title = "Две копии — отчёт о проверке"
    head = headline(result)
    summary = summary_lines(result)
    folders = role_folders(result)
    devices_text = device_note(result.devices)
    rows = sorted_rows(result)

    styles = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { margin: 0; padding: 24px; background: #ffffff; color: #1b1f24;
  font-family: system-ui, -apple-system, "Segoe UI", Arial, sans-serif; line-height: 1.45; }
main { max-width: 1440px; margin: 0 auto; }
h1 { margin: 0 0 8px; font-size: 1.75rem; line-height: 1.2; }
h2 { margin: 24px 0 8px; font-size: 1.2rem; }
h3 { margin: 12px 0 4px; font-size: 1rem; }
p { margin: 6px 0; overflow-wrap: anywhere; }
.headline { font-size: 1.15rem; font-weight: 700; }
.finished { color: #4a5260; }
.roles, .issues { margin: 6px 0; padding-left: 22px; }
.roles li, .issues li { overflow-wrap: anywhere; }
.table-wrap { width: 100%; overflow-x: auto; }
table { width: 100%; border-collapse: collapse; table-layout: fixed; margin-top: 8px; }
th, td { border: 1px solid #7a8494; padding: 7px 8px; text-align: left;
  vertical-align: top; overflow-wrap: anywhere; word-break: break-word; white-space: normal; }
th { background: #eef2f7; font-weight: 700; }
th:nth-child(1), td:nth-child(1) { width: 24%; }
th:nth-child(n+2), td:nth-child(n+2) { width: 19%; }
.tbody-note { color: #4a5260; font-size: 0.92rem; overflow-wrap: anywhere; }
.warning { border-left: 4px solid #687386; padding: 8px 12px; background: #f6f8fb; }
.empty { font-weight: 700; }
@media print {
  body { padding: 0; font-size: 9.5pt; }
  main { max-width: none; }
  h2 { margin-top: 14px; }
  thead { display: table-header-group; }
  tr { break-inside: avoid; page-break-inside: avoid; }
  .table-wrap { overflow: visible; }
}
""".strip()

    out = [
        "<!doctype html>",
        '<html lang="ru">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{escape(title)}</title>",
        "<style>",
        styles,
        "</style>",
        "</head>",
        "<body>",
        "<main>",
        "<header>",
        f"<h1>{escape(title)}</h1>",
        f'<p class="headline">{escape(head)}</p>',
        '<p>Проверка завершена: <span class="finished">'
        f"{escape(visible(result.finished))}</span>.</p>",
        "<p>Порядок ролей: Источник → Копия 1 → Копия 2.</p>",
        "</header>",
        "<section>",
        "<h2>Выбранные папки</h2>",
        '<ul class="roles">',
    ]
    for role, name in folders:
        out.append(f"<li><strong>{escape(role)}:</strong> {escape(name)}</li>")
    out.extend(
        [
            "</ul>",
            f"<p>{escape(SCOPE_LIMITATION)}</p>",
            "</section>",
            "<section>",
            "<h2>Сводка</h2>",
        ]
    )
    for line in summary:
        out.append(f"<p>{escape(line)}</p>")
    out.extend(
        [
            "</section>",
            "<section>",
            "<h2>Как сравнивались файлы</h2>",
            f"<p>{escape(METHOD_TEXT)}</p>",
            "</section>",
            "<section>",
            "<h2>Ошибки обхода и пропуски</h2>",
        ]
    )
    for role, entries in issue_sections(result):
        out.append(f"<h3>{escape(role)}</h3>")
        if entries:
            out.append('<ul class="issues">')
            for rel, reason in entries:
                out.append(f"<li>{escape(rel)} — {escape(reason)}</li>")
            out.append("</ul>")
        else:
            out.append("<p>Ошибок обхода и пропусков нет.</p>")
    out.append(f"<p>{escape(ignored_line(result))}.</p>")
    out.extend(
        [
            "</section>",
            "<section>",
            "<h2>Кадры</h2>",
            "<p>В отчёте все кадры запуска; фильтр окна на состав отчёта не влияет. "
            "Строки с неподтверждёнными частями идут первыми, затем полные кадры "
            "с замечаниями, затем остальные.</p>",
        ]
    )
    if not rows:
        out.append(f'<p class="empty">{escape(empty_table_message(result))}</p>')
    out.extend(
        [
            '<div class="table-wrap">',
            '<table id="frames">',
            "<thead>",
            "<tr>",
        ]
    )
    for column in TABLE_HEADERS:
        out.append(f'<th scope="col">{escape(column)}</th>')
    out.extend(["</tr>", "</thead>", "<tbody>"])
    for row in rows:
        out.append("<tr>")
        out.append(_source_cell_html(row))
        for index, cell in enumerate(row.cells):
            catalog_index = 1 if index < 2 else 2
            out.append(
                html_cell(cell, partial=bool(result.catalogs[catalog_index].issues))
            )
        out.append("</tr>")
    out.extend(
        [
            "</tbody>",
            "</table>",
            "</div>",
            "</section>",
            "<section>",
            "<h2>Ограничения и предупреждения</h2>",
            f'<p class="warning">{escape(MEDIA_WARNING)}.</p>',
        ]
    )
    if devices_text:
        out.append(f'<p class="warning">{escape(devices_text)}</p>')
    out.extend(
        [
            f"<p>{escape(FINISHED_NOTE)}</p>",
            f"<p>{escape(REPORT_WARNING)}.</p>",
            "</section>",
            "</main>",
            "</body>",
            "</html>",
            "",
        ]
    )
    return "\n".join(out)


def save_report(folder, result, html):
    dest = directory(folder)
    roots = roots_for(result.roots)
    if any(contains(root, dest) for root in roots):
        raise ValueError("Сохраните отчёт вне трёх проверяемых папок")
    data = html.encode("utf-8")
    tmp = None
    try:
        with NamedTemporaryFile(
            dir=dest,
            prefix=".two-copies-",
            suffix=".tmp",
            delete=False,
        ) as out:
            tmp = Path(out.name)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        for n in count(1):
            name = "two-copies.html" if n == 1 else f"two-copies-{n}.html"
            target = dest / name
            try:
                if os.name == "nt":
                    os.rename(tmp, target)
                    tmp = None
                else:
                    os.link(tmp, target)
            except FileExistsError:
                continue
            return target
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
