import errno
import os
import re
import shutil
import unittest
from concurrent.futures import ThreadPoolExecutor
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import patch

from compare import Cell, Frame, Result, attention, headline, totals, verify
from report import (
    MEDIA_WARNING,
    REPORT_WARNING,
    SCOPE_LIMITATION,
    TABLE_HEADERS,
    cell_lines,
    conflict_time_line,
    detail_lines,
    device_note,
    empty_table_message,
    filtered_rows,
    format_mtime,
    format_mtime_short,
    frame_sort_key,
    html_cell,
    issue_lines,
    render_html,
    role_folders,
    row_summary,
    save_report,
    sorted_rows,
    summary_lines,
    visible,
)
from scan import Catalog, contains, roots_for


def make_case(base):
    src = {
        f"IMG_{i:04d}.{ext}": f"FAKE-DATA-{i}-{ext}\n".encode("ascii")
        for i in (1, 2, 3)
        for ext in ("CR3", "JPG")
    }
    a = src.copy()
    del a["IMG_0002.JPG"]
    a["dup/IMG_0002.CR3"] = src["IMG_0002.CR3"]
    a["IMG_0003.CR3"] = b"FAKE-DATA-9-CR3\n"
    b = src.copy()
    del b["IMG_0002.CR3"]
    b["dup/IMG_0002.JPG"] = src["IMG_0002.JPG"]
    b["edit/portrait.CR3"] = b.pop("IMG_0001.CR3")
    a2 = {**a, "original.CR3": src["IMG_0003.CR3"]}
    folders = []
    for name, files in (("Card", src), ("Disk-A", a), ("Disk-B", b), ("Disk-A2", a2)):
        folder = base / name
        folders.append(folder)
        for rel, data in files.items():
            p = folder / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
            os.utime(p, (1770000000, 1770000000))
    return folders


class FrameTableParser(HTMLParser):
    """Разбирает HTML без выполнения скриптов и собирает таблицу кадров."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = []
        self.attrs = []
        self.table_rows = []
        self.tbody_rows = 0
        self._in_table = False
        self._in_tbody = False
        self._row = None
        self._cell = None
        self._cell_tag = None

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        self.tags.append(tag)
        self.attrs.append((tag, attr_map))
        if tag == "table" and attr_map.get("id") == "frames":
            self._in_table = True
            return
        if not self._in_table:
            return
        if tag == "tbody":
            self._in_tbody = True
        elif tag == "tr":
            self._row = []
            if self._in_tbody:
                self.tbody_rows += 1
        elif tag in ("td", "th"):
            self._cell = []
            self._cell_tag = tag
        elif tag == "br" and self._cell is not None:
            self._cell.append("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if not self._in_table:
            return
        if tag in ("td", "th") and self._cell is not None:
            self._row.append((self._cell_tag, "".join(self._cell)))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.table_rows.append(self._row)
            self._row = None
        elif tag == "tbody":
            self._in_tbody = False
        elif tag == "table":
            self._in_table = False

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


class VisibleAndCells(unittest.TestCase):
    def test_visible_encodes_controls_bidi_backslash_and_keeps_text(self):
        self.assertEqual(
            visible("a\nb\tc\u202ed\\e\x00f\u2028g"),
            "a\\u{000A}b\\u{0009}c\\u{202E}d\\u{005C}e\\u{0000}f\\u{2028}g",
        )
        self.assertEqual(visible("Кадр 001 — ёлка.jpg"), "Кадр 001 — ёлка.jpg")

    def test_cell_lines_all_warnings_and_partial_note(self):
        cell = Cell("found", ("a.CR3", "b.CR3"), "different")
        self.assertEqual(
            cell_lines(cell),
            [
                "Найдено",
                "По исходному пути другое содержимое",
                "Найдено путей — 2",
                "a.CR3",
                "b.CR3",
            ],
        )
        self.assertIn("Исходный путь не проверен", cell_lines(Cell("unknown", (), "unknown")))
        partial = cell_lines(Cell("found", ("x",), "same"), partial=True)
        self.assertIn("известных путей может быть меньше реального", "\n".join(partial))
        source = Cell("source", reason="Несколько вариантов в источнике")
        self.assertEqual(
            cell_lines(source),
            ["Проблема в источнике", "Несколько вариантов в источнике"],
        )

    def test_conflict_times_only_on_hash_mismatch(self):
        source_ns = 1770002100 * 1_000_000_000
        old_ns = 1770002200 * 1_000_000_000
        conflict = Cell(
            "found",
            ("found.bin",),
            "different",
            source_mtime_ns=source_ns,
            old_mtime_ns=old_ns,
        )
        expected_line = (
            "Время изменения (локальное): источник "
            f"{format_mtime(source_ns)} → по старому пути {format_mtime(old_ns)}"
        )
        self.assertEqual(conflict_time_line(conflict), expected_line)
        lines = cell_lines(conflict)
        self.assertEqual(
            lines,
            [
                "Найдено",
                "По исходному пути другое содержимое",
                expected_line,
                "found.bin",
            ],
        )
        self.assertIn(expected_line, html_cell(conflict))
        self.assertIn(html_cell(conflict), render_html(
            Result(
                roots=(Path("/secret/Card"), Path("/secret/A"), Path("/secret/B")),
                catalogs=(Catalog({}, [], 0), Catalog({}, [], 0), Catalog({}, [], 0)),
                rows=(Frame("F", ("F.CR3",), ("F.JPG",), (conflict,
                                                            Cell("found", ("x",), "same"),
                                                            Cell("missing", (), "absent"),
                                                            Cell("found", ("y",), "same"))),),
                finished="2026-12-22T10:00:00+00:00",
                devices=(1, 2, 3),
            )
        ))

        # Время не выводится, если хеши совпали или старого пути нет.
        same = Cell(
            "found", ("x",), "same", source_mtime_ns=source_ns, old_mtime_ns=old_ns
        )
        absent = Cell(
            "missing", (), "absent", source_mtime_ns=source_ns, old_mtime_ns=old_ns
        )
        self.assertIsNone(conflict_time_line(same))
        self.assertIsNone(conflict_time_line(absent))
        self.assertNotIn("Время изменения", "\n".join(cell_lines(same)))
        self.assertNotIn("Время изменения", "\n".join(cell_lines(absent)))
        clean_copy = row_summary(
            Frame("F", ("F.CR3",), ("F.JPG",), (conflict, Cell("found", ("x",), "same"),
                                                Cell("found", ("a",), "same"),
                                                Cell("found", ("b",), "same"))),
            1,
        )
        self.assertEqual(clean_copy, "Обе части есть")

        # Непроверенная ячейка с конфликтом старого пути тоже получает времена.
        unknown = Cell(
            "unknown", (), "different", "Копия проверена не полностью",
            source_mtime_ns=source_ns, old_mtime_ns=old_ns,
        )
        self.assertIn(expected_line, cell_lines(unknown))
        conflict_row = Frame(
            "F", ("F.CR3",), ("F.JPG",),
            (conflict, Cell("missing", (), "absent"), unknown, Cell("missing", (), "absent")),
        )
        self.assertIn(
            f"{format_mtime_short(source_ns)} → {format_mtime_short(old_ns)}",
            row_summary(conflict_row, 1),
        )
        self.assertEqual(format_mtime(None), "нет данных")
        self.assertEqual(format_mtime_short(None), "—")
        self.assertEqual(format_mtime(10**30), "недоступно")
        self.assertEqual(format_mtime_short(10**30), "—")

    def test_html_cell_escapes_names_and_encodes_controls(self):
        cell = Cell("found", ('<x>&"\n\u202e',), "same")
        html = html_cell(cell)
        self.assertTrue(html.startswith("<td>") and html.endswith("</td>"))
        self.assertNotIn("<x>", html)
        self.assertIn("&lt;x&gt;&amp;&quot;", html)
        self.assertIn("\\u{000A}", html)
        self.assertIn("\\u{202E}", html)
        self.assertNotIn("\u202e", html)

    def test_device_note_uses_pairwise_devices(self):
        self.assertEqual(device_note((1, 2, 3)), "")
        note = device_note((5, 5, 9))
        self.assertIn("Источник — Копия 1", note)
        self.assertNotIn("Копия 2", note)
        all_same = device_note((4, 4, 4))
        self.assertIn("Источник — Копия 1", all_same)
        self.assertIn("Источник — Копия 2", all_same)
        self.assertIn("Копия 1 — Копия 2", all_same)


class ReferenceHtml(unittest.TestCase):
    def test_html_both_runs_structure_and_no_leaks(self):
        with TemporaryDirectory() as td:
            base = Path(td)
            card, a, b, a2 = make_case(base)
            first = verify((card, a, b), Event())
            html = render_html(first)
            self.assertTrue(html.startswith("<!doctype html>"))
            self.assertIn('<html lang="ru">', html)
            self.assertIn('<meta charset="utf-8">', html)
            self.assertEqual(html.encode("utf-8").decode("utf-8"), html)
            self.assertNotIn(str(base), html)
            self.assertNotIn(str(card), html)
            self.assertNotIn("tmp", html.lower())
            self.assertNotIn("http://", html.lower())
            self.assertNotIn("https://", html.lower())
            self.assertNotRegex(html, r"\b[0-9a-fA-F]{64}\b")
            self.assertNotIn("<script", html.lower())
            self.assertNotIn("<img", html.lower())
            self.assertNotIn("<link", html.lower())
            self.assertNotIn("<a ", html.lower())
            self.assertIn(MEDIA_WARNING, html)
            self.assertIn(SCOPE_LIMITATION, html)
            self.assertIn(REPORT_WARNING, html)
            self.assertIn("Порядок ролей: Источник → Копия 1 → Копия 2.", html)
            self.assertIn("Проверка завершена:", html)
            self.assertIn(first.finished, html)
            self.assertIn(headline(first), html)
            for line in summary_lines(first):
                self.assertIn(line, html)
            for role, name in role_folders(first):
                self.assertIn(f"<strong>{role}:</strong> {name}", html)
            self.assertIn("SHA-256", html)
            self.assertIn("декодирует RAW", html)

            parser = FrameTableParser()
            parser.feed(html)
            parser.close()
            self.assertEqual(parser.tbody_rows, 3)
            self.assertEqual(len(parser.table_rows), 4)
            self.assertEqual(
                [text for tag, text in parser.table_rows[0]],
                list(TABLE_HEADERS),
            )
            self.assertTrue(all(tag == "th" for tag, _ in parser.table_rows[0]))
            scope_values = [
                attrs.get("scope")
                for tag, attrs in parser.attrs
                if tag == "th" and attrs.get("scope") == "col"
            ]
            self.assertEqual(len(scope_values), 5)
            for row in parser.table_rows[1:]:
                self.assertEqual(len(row), 5)
                self.assertTrue(all(tag == "td" for tag, _ in row))

            forbidden = {
                "script",
                "iframe",
                "img",
                "link",
                "a",
                "form",
                "input",
                "object",
                "embed",
                "video",
                "audio",
                "source",
                "base",
                "button",
            }
            self.assertFalse(forbidden.intersection(parser.tags))
            allowed_attrs = {"lang", "charset", "name", "content", "id", "scope", "class"}
            for tag, attrs in parser.attrs:
                self.assertFalse(attrs.keys() - allowed_attrs, (tag, attrs))
                for name in attrs:
                    self.assertFalse(name.lower().startswith("on"), name)

            rows = parser.table_rows[1:]
            # Первая строка — разорванная пара 0002.
            self.assertIn("IMG_0002", rows[0][0][1])
            self.assertIn("RAW: IMG_0002.CR3", rows[0][0][1])
            self.assertIn("JPEG: IMG_0002.JPG", rows[0][0][1])
            self.assertIn("Найдено", rows[0][1][1])
            self.assertIn("IMG_0002.CR3", rows[0][1][1])
            self.assertIn("dup/IMG_0002.CR3", rows[0][1][1])
            self.assertIn("Найдено путей — 2", rows[0][1][1])
            self.assertIn("Нет точной копии", rows[0][2][1])
            self.assertIn("Нет точной копии", rows[0][3][1])
            self.assertIn("dup/IMG_0002.JPG", rows[0][4][1])
            # Вторая — 0003: и найденный original, и предупреждение о старом пути.
            self.assertIn("IMG_0003", rows[1][0][1])
            self.assertIn("Нет точной копии", rows[1][1][1])
            self.assertIn("По исходному пути другое содержимое", rows[1][1][1])
            conflict = next(r for r in first.rows if r.name == "IMG_0003").cells[0]
            self.assertIn(format_mtime(conflict.source_mtime_ns), rows[1][1][1])
            self.assertIn(format_mtime(conflict.old_mtime_ns), rows[1][1][1])
            self.assertIn("→ по старому пути", rows[1][1][1])
            self.assertIn("Найдено", rows[1][2][1])
            self.assertNotIn("Время изменения", rows[1][2][1])
            # Третья — 0001: переименованный RAW во второй копии.
            self.assertIn("IMG_0001", rows[2][0][1])
            self.assertIn("edit/portrait.CR3", rows[2][3][1])
            self.assertNotIn("По исходному пути другое содержимое", rows[2][3][1])
            self.assertNotIn("Время изменения", rows[2][3][1])

            second = verify((card, a2, b), Event())
            html2 = render_html(second)
            parser2 = FrameTableParser()
            parser2.feed(html2)
            parser2.close()
            self.assertEqual(parser2.tbody_rows, 3)
            rows2 = parser2.table_rows[1:]
            self.assertIn("IMG_0003", rows2[1][0][1])
            self.assertIn("original.CR3", rows2[1][1][1])
            self.assertIn("По исходному пути другое содержимое", rows2[1][1][1])
            conflict2 = next(r for r in second.rows if r.name == "IMG_0003").cells[0]
            self.assertIn(format_mtime(conflict2.source_mtime_ns), rows2[1][1][1])
            self.assertIn(format_mtime(conflict2.old_mtime_ns), rows2[1][1][1])
            self.assertIn("→ по старому пути", rows2[1][1][1])
            self.assertIn("Найдено", rows2[1][1][1])
            self.assertIn("edit/portrait.CR3", html2)
            self.assertIn("Есть неподтверждённые части", html2)
            self.assertIn("Кадров 3 · Полностью найдены 2 · Совпадений 10 из 12", html2)

    def test_summary_and_sort_filter_match_report(self):
        with TemporaryDirectory() as td:
            card, a, b, a2 = make_case(Path(td))
            first = verify((card, a, b), Event())
            self.assertEqual(
                summary_lines(first),
                (
                    "Кадров 3 · Полностью найдены 1 · Совпадений 9 из 12",
                    "Нет копии 3 · Не проверено 0 · Проблемы источника 0",
                    "Проблемы обхода: 0 · Посторонние файлы источника (вне CR3/JPG/JPEG): 0",
                ),
            )
            self.assertEqual(
                [row.name for row in filtered_rows(first)],
                ["IMG_0002", "IMG_0003", "IMG_0001"],
            )
            self.assertEqual(
                [row.name for row in filtered_rows(first, True)],
                ["IMG_0002", "IMG_0003"],
            )
            rows = {row.name: row for row in first.rows}
            self.assertEqual(row_summary(rows["IMG_0001"], 0), "Обе части есть")
            self.assertEqual(row_summary(rows["IMG_0001"], 1), "RAW переименован · JPEG есть")
            self.assertEqual(row_summary(rows["IMG_0002"], 0), "Нет JPEG · RAW ×2")
            self.assertEqual(row_summary(rows["IMG_0002"], 1), "Нет RAW · JPEG ×2")
            conflict = rows["IMG_0003"].cells[0]
            self.assertEqual(conflict.at_path, "different")
            conflict_suffix = (
                f" · {format_mtime_short(conflict.source_mtime_ns)} → "
                f"{format_mtime_short(conflict.old_mtime_ns)}"
            )
            self.assertEqual(
                row_summary(rows["IMG_0003"], 0),
                "Нет RAW · старый путь занят" + conflict_suffix,
            )
            self.assertEqual(row_summary(rows["IMG_0003"], 1), "Обе части есть")
            self.assertTrue(all(attention(row) == (row.name != "IMG_0001") for row in first.rows))
            self.assertEqual(
                [frame_sort_key(row) for row in sorted_rows(first)],
                [
                    (False, False, "IMG_0002"),
                    (False, False, "IMG_0003"),
                    (True, True, "IMG_0001"),
                ],
            )
            self.assertEqual(tuple(sorted_rows(first)), filtered_rows(first))

            second = verify((card, a2, b), Event())
            self.assertEqual(
                summary_lines(second),
                (
                    "Кадров 3 · Полностью найдены 2 · Совпадений 10 из 12",
                    "Нет копии 2 · Не проверено 0 · Проблемы источника 0",
                    "Проблемы обхода: 0 · Посторонние файлы источника (вне CR3/JPG/JPEG): 0",
                ),
            )
            self.assertEqual(
                [row.name for row in filtered_rows(second, True)],
                ["IMG_0002", "IMG_0003"],
            )
            rows2 = {row.name: row for row in second.rows}
            conflict2 = rows2["IMG_0003"].cells[0]
            self.assertEqual(conflict2.at_path, "different")
            conflict2_suffix = (
                f" · {format_mtime_short(conflict2.source_mtime_ns)} → "
                f"{format_mtime_short(conflict2.old_mtime_ns)}"
            )
            self.assertEqual(
                row_summary(rows2["IMG_0003"], 0),
                "RAW найден, старый путь занят" + conflict2_suffix,
            )
            self.assertEqual(headline(second), "Есть неподтверждённые части")

    def test_brief_summary_never_hides_unknown_or_old_path_warning(self):
        row = Frame(
            "X",
            ("X.CR3",),
            ("X.JPG",),
            (
                Cell("found", ("renamed",), "unknown"),
                Cell("missing", (), "different"),
                Cell("unknown", (), "different"),
                Cell("unknown", (), "unknown", "Копия проверена не полностью"),
            ),
        )
        first = row_summary(row, 0)
        second = row_summary(row, 1)
        self.assertIn("исходный путь не проверен", first)
        self.assertIn("старый путь занят", first)
        self.assertIn("старый путь занят", second)
        self.assertIn("исходный путь не проверен", second)


class SyntheticHtml(unittest.TestCase):
    def _dangerous_result(self):
        name = 'кадр<script>alert("x&y")</script>\n\u202e\\end'
        raw = name + ".CR3"
        jpg = "jpeg&<script>.JPG\n\u202e"
        hit = "hit<&\"'>\n\u202e\\"
        issue_rel = "issue<&>\n\u202e"
        cells = (
            Cell("found", (hit,), "different"),
            Cell("missing"),
            Cell("unknown", (), "different", "Копия проверена не полностью"),
            Cell("source", (), reason="Повтор содержимого в источнике"),
        )
        row = Frame(name, (raw,), (jpg,), cells)
        roots = (
            Path("/secret") / 'Папка <script>&"1"',
            Path("/secret") / 'Копия <&"2"',
            Path("/secret") / 'Копия <&"2"',
        )
        catalogs = (
            Catalog({"x": None}, [(issue_rel, "Сбой <&>\n\u202e")], 3),
            Catalog({}, [], 0),
            Catalog({}, [], 0),
        )
        return Result(
            roots=roots,
            catalogs=catalogs,
            rows=(row,),
            finished="2026-12-22T23:59:59+03:00",
            devices=(7, 7, 9),
        )

    def test_dangerous_names_stay_text_controls_visible_and_no_absolute_paths(self):
        result = self._dangerous_result()
        row = result.rows[0]
        with patch("os.scandir", side_effect=AssertionError("render_html не обращается к деревьям")):
            html = render_html(result)
        parser = FrameTableParser()
        parser.feed(html)
        parser.close()

        self.assertEqual(parser.tbody_rows, 1)
        self.assertEqual(len(parser.table_rows), 2)
        header, data = parser.table_rows
        self.assertEqual([text for _, text in header], list(TABLE_HEADERS))
        self.assertEqual(len(data), 5)
        self.assertTrue(all(tag == "td" for tag, _ in data))

        self.assertNotIn("<script", html.lower())
        self.assertNotIn("</script", html.lower())
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("&amp;", html)
        self.assertIn("&quot;", html)
        self.assertNotIn("\u202e", html)
        self.assertIn("\\u{000A}", data[0][1])
        self.assertIn("\\u{202E}", data[0][1])
        self.assertIn("\\u{005C}", data[0][1])
        self.assertNotIn("secret", html.lower())
        self.assertNotIn("/secret", html)
        self.assertIn("Папка &lt;script&gt;&amp;&quot;1&quot;", html)
        self.assertIn("Совпадает st_dev", html)
        self.assertIn("Источник — Копия 1", html)
        self.assertNotIn("Источник — Копия 2", html)
        self.assertNotIn("Копия 1 — Копия 2", html)
        self.assertIn("Посторонние файлы источника (вне CR3/JPG/JPEG): 3", html)
        self.assertIn("Проблемы обхода: 1", html)
        self.assertIn("Наблюдаемо", summary_lines(result)[0])

        for index, cell in enumerate(row.cells):
            expected = "\n".join(cell_lines(cell))
            self.assertEqual(data[index + 1][1], expected)
        # В путях совпадения перевода строки, RLO и обратная косая черта видны.
        self.assertIn("\\u{000A}", data[1][1])
        self.assertIn("\\u{202E}", data[1][1])
        self.assertIn("\\u{005C}", data[1][1])
        self.assertIn("<script>alert(\"x&y\")</script>", data[0][1])
        self.assertIn("\\u{000A}", data[0][1])
        self.assertIn("RAW: " + visible(row.raw[0]), data[0][1])
        self.assertIn("JPEG: " + visible(row.jpeg[0]), data[0][1])
        self.assertIn(escape(visible("issue<&>\n\u202e")), html)
        self.assertIn(escape(visible("Сбой <&>\n\u202e")), html)

        allowed_tags = {
            "html",
            "head",
            "meta",
            "title",
            "style",
            "body",
            "main",
            "header",
            "h1",
            "h2",
            "h3",
            "p",
            "span",
            "section",
            "ul",
            "li",
            "strong",
            "div",
            "table",
            "thead",
            "tbody",
            "tr",
            "th",
            "td",
            "br",
        }
        self.assertTrue(set(parser.tags) <= allowed_tags, set(parser.tags) - allowed_tags)
        allowed_attrs = {"lang", "charset", "name", "content", "id", "scope", "class"}
        for tag, attrs in parser.attrs:
            self.assertFalse(attrs.keys() - allowed_attrs, (tag, attrs))

    def test_empty_source_html_still_has_summary_errors_and_warning(self):
        result = Result(
            roots=(Path("/secret/Card"), Path("/secret/A"), Path("/secret/B")),
            catalogs=(Catalog({}, [], 2), Catalog({}, [], 0), Catalog({}, [], 0)),
            rows=(),
            finished="2026-12-22T10:00:00+00:00",
            devices=(1, 2, 3),
        )
        html = render_html(result)
        parser = FrameTableParser()
        parser.feed(html)
        parser.close()
        self.assertEqual(parser.tbody_rows, 0)
        self.assertEqual(len(parser.table_rows), 1)
        self.assertIn("В источнике нет CR3, JPG или JPEG", html)
        self.assertIn(MEDIA_WARNING, html)
        self.assertIn("Ошибок обхода и пропусков нет.", html)
        self.assertNotIn("Совпадает st_dev", html)
        self.assertIn("Посторонние файлы источника (вне CR3/JPG/JPEG): 2", html)
        self.assertNotIn("/secret", html)

    def test_incomplete_empty_result_does_not_claim_source_has_no_files(self):
        result = Result(
            roots=(Path("/secret/Card"), Path("/secret/A"), Path("/secret/B")),
            catalogs=(
                Catalog({}, [("sub", "Не удалось полностью прочитать папку")], 1),
                Catalog({}, [], 0),
                Catalog({}, [], 0),
            ),
            rows=(),
            finished="2026-12-22T10:00:00+00:00",
            devices=(1, 2, 3),
        )
        html = render_html(result)
        self.assertNotIn("В источнике нет CR3, JPG или JPEG", html)
        self.assertIn("проверка неполная", html.lower())
        self.assertIn("sub — Не удалось полностью прочитать папку", html)
        self.assertIn("Наблюдаемо", html)
        self.assertEqual(headline(result), "Проверка неполная")
        self.assertIn("неполная", empty_table_message(result).lower())
        clean = Result(
            roots=result.roots,
            catalogs=(Catalog({}, [], 1), Catalog({}, [], 0), Catalog({}, [], 0)),
            rows=(),
            finished=result.finished,
            devices=result.devices,
        )
        self.assertEqual(empty_table_message(clean), "В источнике нет CR3, JPG или JPEG.")

    def test_partial_copy_detail_and_html_explain_lower_bound(self):
        row = Frame(
            "F",
            ("F.CR3",),
            ("F.JPG",),
            (
                Cell("found", ("copy/F.CR3",), "same"),
                Cell("unknown", (), "unknown", "Копия проверена не полностью"),
                Cell("found", ("F.CR3",), "same"),
                Cell("found", ("F.JPG",), "same"),
            ),
        )
        result = Result(
            roots=(Path("/secret/Card"), Path("/secret/A"), Path("/secret/B")),
            catalogs=(
                Catalog({}, [], 0),
                Catalog({}, [("sub", "Не удалось полностью прочитать папку")], 0),
                Catalog({}, [], 0),
            ),
            rows=(row,),
            finished="2026-12-22T10:00:00+00:00",
            devices=(1, 2, 3),
        )
        detail = "\n".join(detail_lines(row, result))
        self.assertIn("Копия 1 · RAW: Найдено", detail)
        self.assertIn("известных путей может быть меньше реального", detail)
        self.assertIn("copy/F.CR3", detail)
        self.assertIn("Копия 1 · JPEG: Не проверено", detail)
        self.assertIn("sub — Не удалось полностью прочитать папку", "\n".join(issue_lines(result)))
        self.assertIn("Посторонние файлы источника (вне CR3/JPG/JPEG): 0", "\n".join(issue_lines(result)))
        self.assertIn("Наблюдаемо", summary_lines(result)[0])
        html = render_html(result)
        parser = FrameTableParser()
        parser.feed(html)
        parser.close()
        data = parser.table_rows[1]
        self.assertIn("известных путей может быть меньше реального", data[1][1])
        self.assertIn("copy/F.CR3", data[1][1])
        self.assertIn("sub — Не удалось полностью прочитать папку", html)

        # Без ошибок в копии 1 та же ячейка не получает оговорку о неполноте.
        clean = Result(
            roots=result.roots,
            catalogs=(Catalog({}, [], 0), Catalog({}, [], 0), Catalog({}, [], 0)),
            rows=(row,),
            finished=result.finished,
            devices=result.devices,
        )
        self.assertNotIn(
            "известных путей может быть меньше реального",
            "\n".join(detail_lines(row, clean)),
        )


class SaveReportTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        card, a, b, _a2 = make_case(self.base)
        self.result = verify((card, a, b), Event())
        self.dest = self.base / "Отчёты"
        self.dest.mkdir()

    def test_outside_only_and_never_replace(self):
        old = self.dest / "two-copies.html"
        old.write_bytes(b"keep")
        with self.assertRaises(ValueError):
            save_report(self.result.roots[1] / "dup", self.result, "test")
        target = save_report(self.dest, self.result, "кадр")
        self.assertEqual(old.read_bytes(), b"keep")
        self.assertEqual(target.name, "two-copies-2.html")
        self.assertEqual(target.read_text(encoding="utf-8"), "кадр")
        self.assertEqual(set(self.dest.iterdir()), {old, target})

    def test_same_folder_and_parent_folder_are_allowed_but_inside_not(self):
        for root in self.result.roots:
            inside = root / "inside-for-save-test"
            inside.mkdir(exist_ok=True)
            with self.assertRaises(ValueError):
                save_report(root, self.result, "x")
            with self.assertRaises(ValueError):
                save_report(inside, self.result, "x")
        self.assertEqual(set(self.dest.iterdir()), set())
        parent = save_report(self.base, self.result, "parent")
        self.assertEqual(parent.parent, self.base)

    def test_concurrent_writes_get_distinct_complete_files(self):
        payloads = ["Первый " * 20000, "Второй " * 17000]
        barrier = Barrier(2)

        def run(payload):
            barrier.wait(timeout=10)
            return save_report(self.dest, self.result, payload)

        with ThreadPoolExecutor(max_workers=2) as pool:
            targets = list(pool.map(run, payloads))
        self.assertEqual(len({path.name for path in targets}), 2)
        self.assertEqual({path.name for path in targets}, {"two-copies.html", "two-copies-2.html"})
        self.assertEqual({path.read_text(encoding="utf-8") for path in targets}, set(payloads))
        self.assertEqual(set(self.dest.iterdir()), set(targets))

    def test_fsync_failure_keeps_existing_and_foreign_temp(self):
        old = self.dest / "two-copies.html"
        old.write_bytes(b"keep")
        foreign = self.dest / ".two-copies-foreign.tmp"
        foreign.write_bytes(b"foreign")
        with patch("report.os.fsync", side_effect=OSError(errno.EIO, "fsync failed")):
            with self.assertRaises(OSError):
                save_report(self.dest, self.result, "new")
        self.assertEqual(old.read_bytes(), b"keep")
        self.assertEqual(foreign.read_bytes(), b"foreign")
        self.assertEqual(set(self.dest.iterdir()), {old, foreign})
        target = save_report(self.dest, self.result, "new")
        self.assertEqual(target.name, "two-copies-2.html")
        self.assertEqual(target.read_text(encoding="utf-8"), "new")
        self.assertEqual(foreign.read_bytes(), b"foreign")

    def test_publication_failure_keeps_existing_and_cleans_only_own_temp(self):
        old = self.dest / "two-copies.html"
        old.write_bytes(b"keep")
        foreign = self.dest / ".two-copies-foreign.tmp"
        foreign.write_bytes(b"foreign")
        target_name = "report.os.rename" if os.name == "nt" else "report.os.link"
        with patch(target_name, side_effect=OSError(errno.EACCES, "publish failed")):
            with self.assertRaises(OSError):
                save_report(self.dest, self.result, "new")
        self.assertEqual(old.read_bytes(), b"keep")
        self.assertEqual(foreign.read_bytes(), b"foreign")
        self.assertEqual(set(self.dest.iterdir()), {old, foreign})

    def test_detached_root_refuses_save_and_keeps_view_data(self):
        shutil.rmtree(self.result.roots[0])
        with self.assertRaises(OSError):
            save_report(self.dest, self.result, "report")
        self.assertEqual(set(self.dest.iterdir()), set())
        self.assertEqual(totals(self.result), (3, 1, 9, 3, 0, 0))


if __name__ == "__main__":
    unittest.main()
