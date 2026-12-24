import errno
import hashlib
import os
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import scan
from app import finish_check, start_check
from compare import attention, complete, headline, totals, verify
from report import (
    cell_lines,
    detail_lines,
    filtered_rows,
    format_mtime,
    format_mtime_short,
    html_cell,
    render_html,
    row_summary,
    save_report,
    summary_lines,
)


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


def write_tree(root, files, mtime=None):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if mtime is not None:
            os.utime(path, (mtime, mtime))


def make_three(base, src, a, b, mtime=None):
    folder_names = ("Card", "Disk-A", "Disk-B")
    roots = []
    for name, files in zip(folder_names, (src, a, b)):
        root = Path(base) / name
        write_tree(root, files, mtime=mtime)
        roots.append(root)
    return tuple(roots)


def snapshot(root):
    root = Path(root)
    result = {".": ("dir", None, root.lstat().st_mtime_ns)}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        current = Path(dirpath)
        for name in dirnames:
            path = current / name
            result[path.relative_to(root).as_posix()] = (
                "dir",
                None,
                path.lstat().st_mtime_ns,
            )
        for name in filenames:
            path = current / name
            result[path.relative_to(root).as_posix()] = (
                "file",
                path.read_bytes(),
                path.lstat().st_mtime_ns,
            )
    return result


class PartialScandir:
    def __init__(self, names, error):
        self._names = list(names)
        self._index = 0
        self._error = error

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def __iter__(self):
        return self

    def __next__(self):
        if self._index < len(self._names):
            name = self._names[self._index]
            self._index += 1
            return SimpleNamespace(name=name)
        raise self._error


class ReferenceCase(unittest.TestCase):
    def test_both_runs(self):
        with TemporaryDirectory() as td:
            card, a, b, a2 = make_case(Path(td))
            first = verify((card, a, b), Event())
            self.assertEqual(totals(first), (3, 1, 9, 3, 0, 0))
            rows = {r.name: r for r in first.rows}
            self.assertEqual(rows["IMG_0001"].cells[2].hits, ("edit/portrait.CR3",))
            cells = rows["IMG_0002"].cells
            self.assertEqual(
                [x.state for x in cells], ["found", "missing", "missing", "found"]
            )
            self.assertEqual([len(x.hits) for x in cells], [2, 0, 0, 2])
            raw = rows["IMG_0003"].cells[0]
            self.assertEqual((raw.state, raw.at_path), ("missing", "different"))
            second = verify((card, a2, b), Event())
            self.assertEqual(totals(second), (3, 2, 10, 2, 0, 0))
            raw = next(r for r in second.rows if r.name == "IMG_0003").cells[0]
            self.assertEqual(
                (raw.state, raw.hits, raw.at_path),
                ("found", ("original.CR3",), "different"),
            )


class FailureCases(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.card, self.a, self.b, self.a2 = make_case(self.base)
        self.paths = (self.card, self.a, self.b)

    def test_denied_read_in_a(self):
        original = scan.digest

        def read(path, expected, stop, advance):
            if path == self.a / "IMG_0003.CR3":
                raise PermissionError()
            return original(path, expected, stop, advance)

        with patch("scan.digest", side_effect=read):
            r = verify(self.paths, Event())
        self.assertEqual(totals(r), (3, 1, 9, 1, 2, 0))
        self.assertEqual(headline(r), "Проверка неполная")
        self.assertEqual(r.rows[2].cells[0].at_path, "unknown")
        self.assertEqual(r.rows[1].cells[2].state, "missing")
        self.assertEqual(len(r.catalogs[1].issues), 1)

    def test_change_during_read(self):
        def add_file(n):
            (self.b / "new.bin").touch()

        with self.assertRaises(scan.Changed):
            verify(self.paths, Event(), add_file)

    def test_cancel_during_read(self):
        stop = Event()
        with self.assertRaises(scan.Cancelled):
            verify(self.paths, stop, lambda n: stop.set())

    def test_cancel_before_window_accepts_result(self):
        thread, stop, progress, done = start_check(self.paths)
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertFalse(done.empty())
        stop.set()
        self.assertEqual(finish_check(thread, stop, done), ("cancelled", None))

    def test_warning_survives_match(self):
        r = verify((self.card, self.a2, self.b), Event())
        self.assertTrue(attention(r.rows[2]))
        html = html_cell(r.rows[2].cells[0])
        self.assertIn("original.CR3", html)
        self.assertIn("другое содержимое", html)

    def test_save_outside_only_and_never_replace(self):
        r = verify(self.paths, Event())
        dest = self.base / "Отчёты"
        dest.mkdir()
        old = dest / "two-copies.html"
        old.write_bytes(b"keep")
        with self.assertRaises(ValueError):
            save_report(self.a / "dup", r, "test")
        new = save_report(dest, r, "кадр")
        self.assertEqual(old.read_bytes(), b"keep")
        self.assertEqual(new.name, "two-copies-2.html")
        self.assertEqual(new.read_text(encoding="utf-8"), "кадр")
        with patch("report.os.fsync", side_effect=OSError()):
            with self.assertRaises(OSError):
                save_report(dest, r, "test")
        self.assertEqual(set(dest.iterdir()), {old, new})


class OracleAndBasicCases(unittest.TestCase):
    def test_independent_oracle_and_no_whole_file_read(self):
        src = {
            "one.CR3": b"raw-one",
            "one.JPG": b"jpg-one",
            "sub/three.jpeg": b"jpeg-three",
            "sub/three.CR3": b"raw-three",
        }
        a = {
            "renamed/raw-copy.bin": src["one.CR3"],
            "raw-second.dat": src["one.CR3"],
            "jpg-one": src["one.JPG"],
            "x/three-copy(1)": src["sub/three.jpeg"],
            "noext": src["sub/three.CR3"],
            "extra.bin": b"other",
        }
        b = {
            "e/one-raw": src["one.CR3"],
            "one.JPG": src["one.JPG"],
            "sub/three.CR3": src["sub/three.CR3"],
            "sub/three.jpeg": src["sub/three.jpeg"],
        }
        with TemporaryDirectory() as td:
            card, dest_a, dest_b = make_three(Path(td), src, a, b)
            # Независимый эталон: прямое сравнение read_bytes() в тесте.
            dest_maps = []
            for root in (dest_a, dest_b):
                all_files = {}
                for dirpath, _dirs, names in os.walk(root):
                    for name in names:
                        path = Path(dirpath) / name
                        all_files[path.relative_to(root).as_posix()] = path.read_bytes()
                dest_maps.append(all_files)
            expected = []
            for rel in sorted(src):
                data = src[rel]
                hits = []
                if data:
                    for dest in dest_maps:
                        hits.append(
                            tuple(
                                sorted(
                                    name
                                    for name, other in dest.items()
                                    if len(other) == len(data) and other == data
                                )
                            )
                        )
                expected.append((rel, hits))

            with patch.object(
                Path,
                "read_bytes",
                side_effect=AssertionError("рабочий код не должен читать файл целиком"),
            ):
                result = verify((card, dest_a, dest_b), Event())

            self.assertEqual(totals(result), (2, 2, 8, 0, 0, 0))
            by_rel = {}
            for row in result.rows:
                for rel in row.raw + row.jpeg:
                    by_rel[rel] = row
            for rel, oracle_hits in expected:
                row = by_rel[rel]
                for copy_index, dest in enumerate((dest_a, dest_b)):
                    cell = row.cells[copy_index * 2 + (0 if scan.kind(rel) == "RAW" else 1)]
                    self.assertEqual(cell.state, "found")
                    self.assertEqual(cell.hits, oracle_hits[copy_index])
                    data = src[rel]
                    at_path = "same" if dest in (dest_a, dest_b) and rel in {
                        k for k, v in (a if dest == dest_a else b).items() if v == data
                    } else ("different" if rel in (a if dest == dest_a else b) else "absent")
                    self.assertEqual(cell.at_path, at_path)

    def test_ideal_case_and_remarks_filter(self):
        with TemporaryDirectory() as td:
            src = {"IMG_1.CR3": b"raw", "IMG_1.JPG": b"jpg"}
            card, a, b = make_three(Path(td), src, src.copy(), src.copy())
            r = verify((card, a, b), Event())
            self.assertEqual(totals(r), (1, 1, 4, 0, 0, 0))
            self.assertEqual(headline(r), "Все части найдены в обеих папках")
            self.assertFalse(attention(r.rows[0]))
            self.assertEqual(filtered_rows(r, True), ())
            self.assertEqual(row_summary(r.rows[0], 0), "Обе части есть")
            self.assertEqual(row_summary(r.rows[0], 1), "Обе части есть")

    def test_empty_source_mov_xmp_and_missing_copies(self):
        with TemporaryDirectory() as td:
            base = Path(td)

            card = base / "empty-card"
            a = base / "empty-a"
            b = base / "empty-b"
            for root in (card, a, b):
                root.mkdir()
            r = verify((card, a, b), Event())
            self.assertEqual(totals(r), (0, 0, 0, 0, 0, 0))
            self.assertEqual(headline(r), "В источнике нет CR3, JPG или JPEG")
            self.assertEqual(r.catalogs[0].ignored, 0)
            self.assertEqual(r.rows, ())

            card2 = base / "mov-card"
            a2 = base / "mov-a"
            b2 = base / "mov-b"
            write_tree(card2, {"clip.MOV": b"mov", "sidecar.XMP": b"xmp"})
            write_tree(a2, {})
            write_tree(b2, {})
            r2 = verify((card2, a2, b2), Event())
            self.assertEqual(totals(r2), (0, 0, 0, 0, 0, 0))
            self.assertEqual(r2.catalogs[0].ignored, 2)
            self.assertEqual(headline(r2), "В источнике нет CR3, JPG или JPEG")
            self.assertNotIn("найдены", headline(r2).lower())

            card3 = base / "one-card"
            a3 = base / "one-a"
            b3 = base / "one-b"
            write_tree(card3, {"IMG_1.CR3": b"raw", "IMG_1.JPG": b"jpg"})
            write_tree(a3, {})
            write_tree(b3, {})
            r3 = verify((card3, a3, b3), Event())
            self.assertEqual(totals(r3), (1, 0, 0, 4, 0, 0))
            self.assertEqual([c.state for c in r3.rows[0].cells], ["missing"] * 4)
            self.assertEqual([c.at_path for c in r3.rows[0].cells], ["absent"] * 4)
            self.assertEqual(headline(r3), "Есть неподтверждённые части")

    def test_names_case_dots_cyrillic_spaces_and_extensions(self):
        src = {
            "100/IMG_1.CR3": b"r100",
            "100/IMG_1.JPG": b"j100",
            "101/IMG_1.CR3": b"r101",
            "101/IMG_1.jpeg": b"j101",
            "папка с пробелом/Кадр.с.точками.Cr3": b"rcyr",
            "папка с пробелом/Кадр.с.точками.JPEG": b"jcyr",
            "A.CR3": b"rA",
            "a.JPG": b"ja",
        }
        with TemporaryDirectory() as td:
            card, a, b = make_three(Path(td), src, src.copy(), src.copy())
            r = verify((card, a, b), Event())
            self.assertEqual(
                [row.name for row in r.rows],
                [
                    "100/IMG_1",
                    "101/IMG_1",
                    "A",
                    "a",
                    "папка с пробелом/Кадр.с.точками",
                ],
            )
            self.assertEqual(totals(r), (5, 3, 16, 0, 0, 4))
            rows = {row.name: row for row in r.rows}
            self.assertEqual(rows["100/IMG_1"].raw, ("100/IMG_1.CR3",))
            self.assertEqual(rows["100/IMG_1"].jpeg, ("100/IMG_1.JPG",))
            self.assertEqual(rows["101/IMG_1"].jpeg, ("101/IMG_1.jpeg",))
            self.assertEqual(
                rows["папка с пробелом/Кадр.с.точками"].raw,
                ("папка с пробелом/Кадр.с.точками.Cr3",),
            )
            self.assertEqual(
                rows["папка с пробелом/Кадр.с.точками"].jpeg,
                ("папка с пробелом/Кадр.с.точками.JPEG",),
            )
            # A.CR3 и a.JPG не склеиваются в один кадр.
            self.assertEqual(rows["A"].raw, ("A.CR3",))
            self.assertEqual(rows["A"].jpeg, ())
            self.assertEqual(rows["a"].raw, ())
            self.assertEqual(rows["a"].jpeg, ("a.JPG",))
            self.assertTrue(complete(rows["100/IMG_1"]))
            self.assertTrue(complete(rows["101/IMG_1"]))
            self.assertTrue(complete(rows["папка с пробелом/Кадр.с.точками"]))
            self.assertFalse(complete(rows["A"]))
            self.assertFalse(complete(rows["a"]))

    def test_incomplete_pair_source_lacks_jpeg(self):
        with TemporaryDirectory() as td:
            src = {"IMG_1.CR3": b"raw"}
            card, a, b = make_three(Path(td), src, src.copy(), src.copy())
            r = verify((card, a, b), Event())
            self.assertEqual(totals(r), (1, 0, 2, 0, 0, 2))
            cells = r.rows[0].cells
            self.assertEqual([c.state for c in cells], ["found", "source", "found", "source"])
            self.assertEqual(cells[1].reason, "Нет части в источнике")
            self.assertEqual(cells[3].reason, "Нет части в источнике")
            self.assertEqual(cells[1].hits, ())
            self.assertTrue(attention(r.rows[0]))
            self.assertFalse(complete(r.rows[0]))
            self.assertEqual(row_summary(r.rows[0], 0), "Нет JPEG в источнике")
            self.assertEqual(row_summary(r.rows[0], 1), "Нет JPEG в источнике")


class AmbiguityAndDuplicates(unittest.TestCase):
    def test_ambiguous_jpeg_keeps_raw_independent(self):
        with TemporaryDirectory() as td:
            src = {
                "IMG_1.CR3": b"raw",
                "IMG_1.JPG": b"jpg-one",
                "IMG_1.jpeg": b"jpg-two",
            }
            card, a, b = make_three(Path(td), src, src.copy(), src.copy())
            r = verify((card, a, b), Event())
            row = r.rows[0]
            self.assertEqual(row.raw, ("IMG_1.CR3",))
            self.assertEqual(row.jpeg, ("IMG_1.JPG", "IMG_1.jpeg"))
            self.assertEqual([c.state for c in row.cells], ["found", "source", "found", "source"])
            self.assertEqual(row.cells[1].reason, "Несколько вариантов в источнике")
            self.assertEqual(row.cells[3].reason, "Несколько вариантов в источнике")
            self.assertEqual(row.cells[0].hits, ("IMG_1.CR3",))
            self.assertEqual(row.cells[2].hits, ("IMG_1.CR3",))
            self.assertEqual(totals(r), (1, 0, 2, 0, 0, 2))
            detail = "\n".join(detail_lines(row, r))
            self.assertIn("IMG_1.JPG", detail)
            self.assertIn("IMG_1.jpeg", detail)

    def test_empty_source_file_and_independent_jpeg(self):
        with TemporaryDirectory() as td:
            src = {"IMG_1.CR3": b"", "IMG_1.JPG": b"valid-jpg"}
            card, a, b = make_three(Path(td), src, src.copy(), src.copy())
            r = verify((card, a, b), Event())
            cells = r.rows[0].cells
            self.assertEqual(totals(r), (1, 0, 2, 0, 0, 2))
            self.assertEqual(cells[0].state, "source")
            self.assertEqual(cells[2].state, "source")
            self.assertEqual(cells[0].reason, "Пустой исходный файл")
            self.assertEqual(cells[0].hits, ())
            self.assertEqual(cells[2].hits, ())
            self.assertEqual(cells[1].state, "found")
            self.assertEqual(cells[3].state, "found")
            self.assertEqual(cells[1].hits, ("IMG_1.JPG",))

    def test_duplicate_nonempty_source_content_unresolved(self):
        with TemporaryDirectory() as td:
            same = b"same-raw"
            src = {"a.CR3": same, "a.JPG": b"ja", "b.CR3": same, "b.JPG": b"jb"}
            card, a, b = make_three(Path(td), src, src.copy(), src.copy())
            r = verify((card, a, b), Event())
            self.assertEqual(totals(r), (2, 0, 4, 0, 0, 4))
            for row in r.rows:
                raw = row.cells[0]
                self.assertEqual((raw.state, raw.reason, raw.hits), ("source", "Повтор содержимого в источнике", ()))
                self.assertEqual(row.cells[2].state, "source")
                self.assertEqual(row.cells[2].reason, "Повтор содержимого в источнике")
                self.assertEqual(row.cells[1].state, "found")
                self.assertEqual(row.cells[3].state, "found")
                self.assertIn("Повтор содержимого в источнике", "\n".join(detail_lines(row, r)))

    def test_duplicates_in_one_copy_do_not_close_gap_in_other(self):
        with TemporaryDirectory() as td:
            src = {
                "one.CR3": b"r1",
                "one.JPG": b"j1",
                "two.CR3": b"r2",
                "two.JPG": b"j2",
            }
            a = {
                "one.CR3": b"r1",
                "alt/raw-copy.bin": b"r1",
                "two.CR3": b"r2",
                "one.JPG": b"j1",
                "two.JPG": b"j2",
            }
            b = {
                "other/one.CR3": b"different-content",
                "two.CR3": b"r2",
                "one.JPG": b"j1",
                "two.JPG": b"j2",
            }
            card, dest_a, dest_b = make_three(Path(td), src, a, b)
            r = verify((card, dest_a, dest_b), Event())
            rows = {row.name: row for row in r.rows}
            one = rows["one"]
            self.assertEqual(totals(r), (2, 1, 7, 1, 0, 0))
            self.assertEqual(one.cells[0].state, "found")
            self.assertEqual(one.cells[0].hits, ("alt/raw-copy.bin", "one.CR3"))
            self.assertEqual(one.cells[2].state, "missing")
            self.assertEqual(one.cells[2].hits, ())
            self.assertEqual(one.cells[2].at_path, "absent")
            # Одно точное совпадение JPEG даёт независимый ответ found в каждой папке.
            self.assertEqual(one.cells[1].state, "found")
            self.assertEqual(one.cells[1].hits, ("one.JPG",))
            self.assertEqual(one.cells[3].state, "found")
            self.assertEqual(one.cells[3].hits, ("one.JPG",))
            self.assertTrue(complete(rows["two"]))

    def test_other_path_empty_then_exact_and_no_reuse(self):
        with TemporaryDirectory() as td:
            raw = b"source-raw"
            jpg = b"source-jpg"
            src = {"IMG_1.CR3": raw, "IMG_1.JPG": jpg}
            a = {"renamed_no_ext": raw, "IMG_1.CR3": b"", "IMG_1.JPG": jpg}
            b = src.copy()
            card, dest_a, dest_b = make_three(Path(td), src, a, b)
            first = verify((card, dest_a, dest_b), Event())
            row = first.rows[0]
            raw_cell = row.cells[0]
            self.assertEqual(raw_cell.state, "found")
            self.assertEqual(raw_cell.hits, ("renamed_no_ext",))
            self.assertEqual(raw_cell.at_path, "different")
            self.assertTrue(complete(row))
            self.assertTrue(attention(row))
            self.assertEqual(headline(first), "Все части найдены, есть замечания")
            self.assertEqual(filtered_rows(first, True), (row,))
            self.assertIn("старый путь занят", row_summary(row, 0))
            self.assertIn("renamed_no_ext", html_cell(raw_cell))
            self.assertIn("другое содержимое", html_cell(raw_cell))

            (dest_a / "IMG_1.CR3").write_bytes(raw)
            second = verify((card, dest_a, dest_b), Event())
            raw2 = second.rows[0].cells[0]
            self.assertEqual(raw2.state, "found")
            self.assertEqual(raw2.hits, ("IMG_1.CR3", "renamed_no_ext"))
            self.assertEqual(raw2.at_path, "same")
            self.assertEqual(first.rows[0].cells[0].hits, ("renamed_no_ext",))
            self.assertEqual(first.rows[0].cells[0].at_path, "different")


class ConflictMtimeTests(unittest.TestCase):
    def test_times_shown_only_when_old_path_hash_differs(self):
        with TemporaryDirectory() as td:
            source_ns = 1770000100 * 1_000_000_000
            old_ns = 1770000200 * 1_000_000_000
            other_copy_ns = 1770000300 * 1_000_000_000
            src = {"IMG_1.CR3": b"raw-source", "IMG_1.JPG": b"jpg-source"}
            a = {
                "IMG_1.CR3": b"wrong-bytes-at-old-path",
                "IMG_1.JPG": b"jpg-source",
                "found/raw.bin": b"raw-source",
            }
            b = src.copy()
            card, dest_a, dest_b = make_three(Path(td), src, a, b)
            os.utime(card / "IMG_1.CR3", ns=(source_ns, source_ns))
            os.utime(dest_a / "IMG_1.CR3", ns=(old_ns, old_ns))
            # Та же байтовая копия с другим mtime: совпадение и никаких времён.
            os.utime(dest_b / "IMG_1.CR3", ns=(other_copy_ns, other_copy_ns))
            r = verify((card, dest_a, dest_b), Event())
            row = r.rows[0]
            conflict = row.cells[0]
            same = row.cells[2]
            self.assertEqual(totals(r), (1, 1, 4, 0, 0, 0))
            self.assertEqual(
                (conflict.state, conflict.hits, conflict.at_path),
                ("found", ("found/raw.bin",), "different"),
            )
            self.assertEqual(conflict.source_mtime_ns, source_ns)
            self.assertEqual(conflict.old_mtime_ns, old_ns)
            self.assertEqual(
                (same.state, same.hits, same.at_path),
                ("found", ("IMG_1.CR3",), "same"),
            )
            self.assertIsNone(same.source_mtime_ns)
            self.assertIsNone(same.old_mtime_ns)
            for cell in (row.cells[1], row.cells[3]):
                self.assertEqual(cell.at_path, "same")
                self.assertIsNone(cell.source_mtime_ns)
                self.assertIsNone(cell.old_mtime_ns)
            self.assertTrue(complete(row))
            self.assertTrue(attention(row))

            lines = cell_lines(conflict)
            self.assertIn("По исходному пути другое содержимое", lines)
            self.assertIn("Время изменения (локальное)", "\n".join(lines))
            self.assertIn(format_mtime(source_ns), "\n".join(lines))
            self.assertIn(format_mtime(old_ns), "\n".join(lines))
            self.assertNotIn("Время изменения", "\n".join(cell_lines(same)))

            summary_a = row_summary(row, 0)
            self.assertIn("RAW найден, старый путь занят", summary_a)
            self.assertIn(
                f"{format_mtime_short(source_ns)} → {format_mtime_short(old_ns)}",
                summary_a,
            )
            self.assertEqual(row_summary(row, 1), "Обе части есть")
            detail = "\n".join(detail_lines(row, r))
            self.assertIn("Время изменения (локальное)", detail)
            self.assertIn(format_mtime(old_ns), detail)
            html = render_html(r)
            self.assertIn("Время изменения (локальное)", html)
            self.assertIn(format_mtime(source_ns), html)
            self.assertIn(format_mtime(old_ns), html)

    def test_missing_part_gets_times_for_conflict_but_not_for_absent_path(self):
        with TemporaryDirectory() as td:
            source_ns = 1770001100 * 1_000_000_000
            old_ns = 1770001200 * 1_000_000_000
            src = {"IMG_2.CR3": b"raw-source", "IMG_2.JPG": b"jpg-source"}
            a = {"IMG_2.CR3": b"old-conflicting-raw", "IMG_2.JPG": b"jpg-source"}
            b = {"IMG_2.JPG": b"jpg-source"}
            card, dest_a, dest_b = make_three(Path(td), src, a, b)
            os.utime(card / "IMG_2.CR3", ns=(source_ns, source_ns))
            os.utime(dest_a / "IMG_2.CR3", ns=(old_ns, old_ns))
            r = verify((card, dest_a, dest_b), Event())
            row = r.rows[0]
            conflict = row.cells[0]
            absent = row.cells[2]
            self.assertEqual(
                (conflict.state, conflict.at_path), ("missing", "different")
            )
            self.assertEqual(
                (conflict.source_mtime_ns, conflict.old_mtime_ns),
                (source_ns, old_ns),
            )
            self.assertEqual((absent.state, absent.at_path), ("missing", "absent"))
            self.assertIsNone(absent.source_mtime_ns)
            self.assertIsNone(absent.old_mtime_ns)
            summary = row_summary(row, 0)
            self.assertIn("Нет RAW · старый путь занят", summary)
            self.assertIn(
                f"{format_mtime_short(source_ns)} → {format_mtime_short(old_ns)}",
                summary,
            )
            self.assertNotIn("→", row_summary(row, 1))


class SizeBlockAndVolume(unittest.TestCase):
    def test_last_byte_and_mtime_do_not_confirm(self):
        with TemporaryDirectory() as td:
            base = Path(td)
            head = b"x" * (2 * scan.BLOCK + 7)
            src_raw = head + b"A"
            other_raw = head + b"B"
            src = {"BIG.CR3": src_raw, "BIG.JPG": b"same-jpeg"}
            a = {"BIG.CR3": other_raw, "BIG.JPG": b"same-jpeg"}
            b = src.copy()
            card, dest_a, dest_b = make_three(base, src, a, b, mtime=1770000000)
            # Разное время изменения у идентичного по содержимому файла.
            os.utime(dest_b / "BIG.CR3", (1770001234, 1770001234))
            os.utime(dest_a / "BIG.CR3", (1770000000, 1770000000))
            self.assertEqual(
                (dest_a / "BIG.CR3").stat().st_size, (dest_b / "BIG.CR3").stat().st_size
            )
            self.assertNotEqual(
                (dest_a / "BIG.CR3").stat().st_mtime_ns,
                (dest_b / "BIG.CR3").stat().st_mtime_ns,
            )
            r = verify((card, dest_a, dest_b), Event())
            cells = r.rows[0].cells
            self.assertEqual(totals(r), (1, 0, 3, 1, 0, 0))
            self.assertEqual(
                (cells[0].state, cells[0].hits, cells[0].at_path),
                ("missing", (), "different"),
            )
            self.assertEqual(
                (cells[2].state, cells[2].hits, cells[2].at_path),
                ("found", ("BIG.CR3",), "same"),
            )
            self.assertEqual(cells[1].state, "found")
            self.assertEqual(cells[3].state, "found")

    def test_exact_block_and_block_plus_one(self):
        with TemporaryDirectory() as td:
            src = {
                "same.CR3": b"c" * scan.BLOCK,
                "same.JPG": b"j" * (scan.BLOCK + 1),
            }
            a = src.copy()
            b = {
                "same.CR3": b"c" * scan.BLOCK,
                "same.JPG": b"j" * scan.BLOCK + b"K",
            }
            card, dest_a, dest_b = make_three(Path(td), src, a, b, mtime=1770000000)
            chunks = []
            r = verify((card, dest_a, dest_b), Event(), chunks.append)
            self.assertEqual(totals(r), (1, 0, 3, 1, 0, 0))
            self.assertEqual(r.rows[0].cells[3].at_path, "different")
            self.assertTrue(all(0 < n <= scan.BLOCK for n in chunks))
            self.assertEqual(sum(chunks), 3 * (2 * scan.BLOCK + 1))

    def test_read_volume_both_reference_runs(self):
        with TemporaryDirectory() as td:
            card, a, b, a2 = make_case(Path(td))
            chunks1 = []
            first = verify((card, a, b), Event(), chunks1.append)
            self.assertEqual(totals(first), (3, 1, 9, 3, 0, 0))
            self.assertEqual(sum(chunks1), 288)
            self.assertTrue(all(1 <= n <= scan.BLOCK for n in chunks1))
            self.assertGreater(len(chunks1), 0)
            chunks2 = []
            second = verify((card, a2, b), Event(), chunks2.append)
            self.assertEqual(totals(second), (3, 2, 10, 2, 0, 0))
            self.assertEqual(sum(chunks2), 304)
            self.assertTrue(all(1 <= n <= scan.BLOCK for n in chunks2))

    def test_error_after_first_block_gives_no_prefix_hash(self):
        with TemporaryDirectory() as td:
            data = b"Z" * (scan.BLOCK + 50)
            src = {"BIG.CR3": data}
            card, a, b = make_three(Path(td), src, {}, {})
            total = 0
            chunks = []

            def advance(n):
                nonlocal total
                total += n
                chunks.append(n)
                if total > scan.BLOCK:
                    raise OSError(errno.EIO, "сбой после первого блока")

            r = verify((card, a, b), Event(), advance)
            self.assertEqual(total, scan.BLOCK + 50)
            self.assertEqual(chunks, [scan.BLOCK, 50])
            self.assertIsNone(r.catalogs[0].files["BIG.CR3"])
            self.assertIn(
                ("BIG.CR3", "Не удалось полностью прочитать файл"),
                r.catalogs[0].issues,
            )
            self.assertEqual(totals(r), (1, 0, 0, 0, 4, 0))
            self.assertEqual(r.rows[0].cells[0].state, "unknown")
            self.assertEqual(r.rows[0].cells[0].reason, "Исходный файл не прочитан")
            self.assertEqual(headline(r), "Проверка неполная")


class SourceAndCopyFailures(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def test_source_read_error_marks_both_copies_unknown(self):
        src = {"IMG_1.CR3": b"raw", "IMG_1.JPG": b"jpg"}
        card, a, b = make_three(self.base, src, src.copy(), src.copy())
        original = scan.digest

        def deny(path, expected, stop, advance):
            if path == card / "IMG_1.CR3":
                raise PermissionError(errno.EACCES, "нет доступа", str(path))
            return original(path, expected, stop, advance)

        with patch("scan.digest", side_effect=deny):
            r = verify((card, a, b), Event())
        cells = r.rows[0].cells
        self.assertEqual(totals(r), (1, 0, 2, 0, 2, 0))
        self.assertEqual([c.state for c in cells], ["unknown", "found", "unknown", "found"])
        self.assertEqual(cells[0].reason, "Исходный файл не прочитан")
        self.assertEqual(cells[2].reason, "Исходный файл не прочитан")
        self.assertEqual(cells[0].hits, ())
        self.assertEqual(cells[2].hits, ())
        self.assertEqual(
            r.catalogs[0].issues,
            [("IMG_1.CR3", "Не удалось полностью прочитать файл")],
        )
        self.assertEqual(headline(r), "Проверка неполная")

    def test_source_subdir_error_visible_even_if_accessible_parts_match(self):
        src = {
            "IMG_1.CR3": b"root-r",
            "IMG_1.JPG": b"root-j",
            "sub/IMG_2.CR3": b"sub-r",
            "sub/IMG_2.JPG": b"sub-j",
        }
        card, a, b = make_three(self.base, src, src.copy(), src.copy())
        real_scandir = os.scandir

        def fake_scandir(path):
            if Path(path) == card / "sub":
                raise PermissionError(errno.EACCES, "нет доступа", str(path))
            return real_scandir(path)

        with patch("scan.os.scandir", side_effect=fake_scandir):
            r = verify((card, a, b), Event())
        self.assertEqual(r.catalogs[0].issues, [("sub", "Не удалось полностью прочитать папку")])
        self.assertEqual([row.name for row in r.rows], ["IMG_1"])
        self.assertEqual(totals(r), (1, 1, 4, 0, 0, 0))
        self.assertEqual(headline(r), "Проверка неполная")
        self.assertIn("Наблюдаемо", summary_lines(r)[0])

    def test_source_partial_subdir_yields_unknown_for_missing_jpeg_path(self):
        src = {
            "IMG_1.CR3": b"root-r",
            "IMG_1.JPG": b"root-j",
            "sub/IMG_2.CR3": b"sub-r",
            "sub/IMG_2.JPG": b"sub-j",
        }
        card, a, b = make_three(self.base, src, src.copy(), src.copy())
        real_scandir = os.scandir

        def fake_scandir(path):
            if Path(path) == card / "sub":
                return PartialScandir(
                    ["IMG_2.CR3"],
                    PermissionError(errno.EACCES, "обрыв итерации", str(path)),
                )
            return real_scandir(path)

        with patch("scan.os.scandir", side_effect=fake_scandir):
            r = verify((card, a, b), Event())
        rows = {row.name: row for row in r.rows}
        self.assertEqual(sorted(rows), ["IMG_1", "sub/IMG_2"])
        self.assertEqual(totals(r), (2, 1, 6, 0, 2, 0))
        self.assertTrue(complete(rows["IMG_1"]))
        sub = rows["sub/IMG_2"]
        self.assertEqual([c.state for c in sub.cells], ["found", "unknown", "found", "unknown"])
        self.assertEqual(sub.cells[1].reason, "Источник проверен не полностью")
        self.assertEqual(sub.cells[3].reason, "Источник проверен не полностью")
        self.assertEqual(r.catalogs[0].issues, [("sub", "Не удалось полностью прочитать папку")])
        self.assertEqual(headline(r), "Проверка неполная")

    def test_copy_subdir_entry_error_only_affects_that_copy(self):
        src = {
            "IMG_1.CR3": b"r1",
            "IMG_1.JPG": b"j1",
            "sub/IMG_2.CR3": b"r2",
            "sub/IMG_2.JPG": b"j2",
        }
        card, a, b = make_three(self.base, src, src.copy(), src.copy())
        real_scandir = os.scandir

        def fake_scandir(path):
            if Path(path) == a / "sub":
                raise PermissionError(errno.EACCES, "нет доступа", str(path))
            return real_scandir(path)

        with patch("scan.os.scandir", side_effect=fake_scandir):
            r = verify((card, a, b), Event())
        rows = {row.name: row for row in r.rows}
        self.assertEqual(totals(r), (2, 1, 6, 0, 2, 0))
        self.assertTrue(complete(rows["IMG_1"]))
        sub = rows["sub/IMG_2"]
        self.assertEqual([c.state for c in sub.cells], ["unknown", "unknown", "found", "found"])
        self.assertEqual(sub.cells[0].reason, "Копия проверена не полностью")
        self.assertEqual(sub.cells[0].at_path, "unknown")
        self.assertEqual(sub.cells[1].at_path, "unknown")
        self.assertEqual(r.catalogs[1].issues, [("sub", "Не удалось полностью прочитать папку")])
        self.assertEqual(r.catalogs[2].issues, [])
        self.assertEqual(headline(r), "Проверка неполная")

    def test_copy_partial_scandir_keeps_confirmed_hits_and_unknown_rest(self):
        src = {"sub/IMG_2.CR3": b"r2", "sub/IMG_2.JPG": b"j2"}
        card, a, b = make_three(self.base, src, src.copy(), src.copy())
        real_scandir = os.scandir

        def fake_scandir(path):
            if Path(path) == a / "sub":
                return PartialScandir(
                    ["IMG_2.CR3"],
                    PermissionError(errno.EACCES, "обрыв итерации", str(path)),
                )
            return real_scandir(path)

        with patch("scan.os.scandir", side_effect=fake_scandir):
            r = verify((card, a, b), Event())
        cells = r.rows[0].cells
        self.assertEqual(totals(r), (1, 0, 3, 0, 1, 0))
        self.assertEqual(cells[0].state, "found")
        self.assertEqual(cells[0].hits, ("sub/IMG_2.CR3",))
        self.assertEqual(cells[1].state, "unknown")
        self.assertEqual(cells[1].reason, "Копия проверена не полностью")
        self.assertEqual(cells[2].state, "found")
        self.assertEqual(cells[3].state, "found")
        self.assertEqual(r.catalogs[1].issues, [("sub", "Не удалось полностью прочитать папку")])
        self.assertIn("sub/IMG_2.CR3", detail_lines(r.rows[0], r)[0] + "\n".join(cell_lines(cells[0], partial=True)))

    def test_copy_file_open_error_and_confirmed_duplicate_hit(self):
        src = {
            "one.CR3": b"r1",
            "one.JPG": b"j1",
            "two.CR3": b"r2",
            "two.JPG": b"j2",
        }
        a = {
            "one.CR3": b"r1",
            "dupe/one-raw.bin": b"r1",
            "one.JPG": b"j1",
            "two.CR3": b"r2",
            "two.JPG": b"j2",
        }
        b = src.copy()
        card, dest_a, dest_b = make_three(self.base, src, a, b)
        original = scan.digest

        def deny(path, expected, stop, advance):
            if path in (dest_a / "one.CR3", dest_a / "two.CR3"):
                raise PermissionError(errno.EACCES, "нет доступа", str(path))
            return original(path, expected, stop, advance)

        with patch("scan.digest", side_effect=deny):
            r = verify((card, dest_a, dest_b), Event())
        rows = {row.name: row for row in r.rows}
        self.assertEqual(totals(r), (2, 1, 7, 0, 1, 0))
        one = rows["one"]
        self.assertEqual(
            (one.cells[0].state, one.cells[0].hits, one.cells[0].at_path),
            ("found", ("dupe/one-raw.bin",), "unknown"),
        )
        self.assertTrue(complete(one))
        self.assertTrue(attention(one))
        two = rows["two"]
        self.assertEqual(two.cells[0].state, "unknown")
        self.assertEqual(two.cells[0].reason, "Копия проверена не полностью")
        self.assertEqual(two.cells[0].at_path, "unknown")
        self.assertEqual(two.cells[0].hits, ())
        self.assertEqual([c.state for c in two.cells[1:]], ["found", "found", "found"])
        self.assertEqual([c.state for c in one.cells], ["found", "found", "found", "found"])
        self.assertEqual(
            r.catalogs[1].issues,
            [
                ("one.CR3", "Не удалось полностью прочитать файл"),
                ("two.CR3", "Не удалось полностью прочитать файл"),
            ],
        )
        self.assertEqual(r.catalogs[2].issues, [])
        self.assertEqual(headline(r), "Проверка неполная")

    def test_unavailable_root_aborts(self):
        src = {"IMG_1.CR3": b"raw", "IMG_1.JPG": b"jpg"}
        card, a, b = make_three(self.base, src, src.copy(), src.copy())
        shutil.rmtree(a)
        with self.assertRaises(OSError):
            verify((card, a, b), Event())

        card2, a2, b2 = make_three(self.base / "second", src, src.copy(), src.copy())
        real_scandir = os.scandir

        def fake_scandir(path):
            if Path(path) == b2:
                raise PermissionError(errno.EACCES, "нет доступа", str(path))
            return real_scandir(path)

        with patch("scan.os.scandir", side_effect=fake_scandir):
            with self.assertRaises(PermissionError):
                verify((card2, a2, b2), Event())


class ChangesDuringCheck(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.card, self.a, self.b, self.a2 = make_case(self.base)
        self.paths = (self.card, self.a, self.b)

    def test_delete_during_read(self):
        done = False

        def advance(n):
            nonlocal done
            if not done:
                done = True
                (self.b / "IMG_0002.JPG").unlink()

        with self.assertRaises(scan.Changed):
            verify(self.paths, Event(), advance)

    def test_replace_path_during_read(self):
        done = False

        def advance(n):
            nonlocal done
            if done:
                return
            done = True
            target = self.b / "IMG_0002.JPG"
            stat_before = target.stat()
            replacement = self.b / "replacement.tmp"
            replacement.write_bytes(b"X" * stat_before.st_size)
            os.utime(
                replacement,
                ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns),
            )
            os.replace(replacement, target)

        with self.assertRaises(scan.Changed):
            verify(self.paths, Event(), advance)

    def test_growth_after_first_block(self):
        base = self.base / "growth"
        data = b"G" * (scan.BLOCK + 100)
        src = {"BIG.CR3": data, "BIG.JPG": b"jpg"}
        card, a, b = make_three(base, src, src.copy(), src.copy())
        done = False

        def advance(n):
            nonlocal done
            if not done:
                done = True
                with (card / "BIG.CR3").open("ab") as out:
                    out.write(b"extra")

        with self.assertRaises(scan.Changed):
            verify((card, a, b), Event(), advance)

    def test_change_between_two_inventories(self):
        real_inventory = scan.inventory
        calls = {"count": 0}

        def mutate_on_second_pass(root, source, stop):
            calls["count"] += 1
            if calls["count"] == 4:
                (self.card / "late.CR3").write_bytes(b"late")
            return real_inventory(root, source, stop)

        with patch("compare.inventory", side_effect=mutate_on_second_pass):
            with self.assertRaises(scan.Changed):
                verify(self.paths, Event())
        self.assertEqual(calls["count"], 4)


class LinksAndReadOnly(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)

    def test_symlink_to_loop_and_external_folder_not_followed(self):
        src = {"IMG_1.CR3": b"raw-1", "IMG_1.JPG": b"jpg-1"}
        card, a, b = make_three(self.base, src, {}, src.copy())
        external = self.base / "external"
        write_tree(external, src)
        try:
            os.symlink(a, a / "loop", target_is_directory=True)
            os.symlink(external, a / "external", target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"символические ссылки недоступны: {exc}")
        real_digest = scan.digest
        called = []

        def recording(path, expected, stop, advance):
            called.append(Path(path))
            return real_digest(path, expected, stop, advance)

        with patch("scan.digest", side_effect=recording):
            r = verify((card, a, b), Event())
        self.assertEqual(totals(r), (1, 0, 2, 0, 2, 0))
        self.assertEqual(
            [c.state for c in r.rows[0].cells], ["unknown", "unknown", "found", "found"]
        )
        self.assertEqual(r.rows[0].cells[0].hits, ())
        self.assertEqual(r.rows[0].cells[1].hits, ())
        self.assertEqual(r.catalogs[1].issues, [
            ("external", "Ссылка или недоступный локально объект"),
            ("loop", "Ссылка или недоступный локально объект"),
        ])
        self.assertEqual(headline(r), "Проверка неполная")
        self.assertFalse(any(external in path.parents for path in called))
        self.assertTrue(all(not str(path).startswith(str(a)) for path in called))

    @unittest.skipUnless(os.name == "nt", "junction проверяется только на Windows")
    def test_windows_junction_is_issue_and_not_traversed(self):
        import _winapi

        src = {"IMG_1.CR3": b"raw-1", "IMG_1.JPG": b"jpg-1"}
        card, a, b = make_three(self.base, src, {}, src.copy())
        external = self.base / "external-junction-target"
        write_tree(external, src)
        junction = a / "junction"
        _winapi.CreateJunction(str(external), str(junction))
        r = verify((card, a, b), Event())
        self.assertEqual(totals(r), (1, 0, 2, 0, 2, 0))
        self.assertEqual(
            [c.state for c in r.rows[0].cells], ["unknown", "unknown", "found", "found"]
        )
        self.assertEqual(r.rows[0].cells[0].hits, ())
        self.assertIn(
            ("junction", "Ссылка или недоступный локально объект"),
            r.catalogs[1].issues,
        )
        self.assertEqual(headline(r), "Проверка неполная")

    def test_hard_link_to_source_in_copy_is_not_confirmed(self):
        raw = b"raw-source"
        jpg = b"jpg-source"
        src = {"IMG_1.CR3": raw, "IMG_1.JPG": jpg}
        card, a, b = make_three(
            self.base,
            src,
            {"IMG_1.JPG": jpg},
            src.copy(),
        )
        try:
            os.link(card / "IMG_1.CR3", a / "linked.CR3")
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"жёсткие ссылки недоступны: {exc}")
        real_digest = scan.digest
        called = []

        def recording(path, expected, stop, advance):
            called.append(Path(path))
            return real_digest(path, expected, stop, advance)

        with patch("scan.digest", side_effect=recording):
            r = verify((card, a, b), Event())
        self.assertEqual(totals(r), (1, 0, 2, 0, 2, 0))
        cells = r.rows[0].cells
        self.assertEqual([c.state for c in cells], ["unknown", "found", "unknown", "found"])
        self.assertEqual(cells[0].hits, ())
        self.assertEqual(cells[2].hits, ())
        self.assertEqual(cells[0].reason, "Исходный файл не прочитан")
        self.assertEqual(cells[2].reason, "Исходный файл не прочитан")
        self.assertIn(("IMG_1.CR3", "Не подтверждён отдельный файл"), r.catalogs[0].issues)
        self.assertIn(("linked.CR3", "Не подтверждён отдельный файл"), r.catalogs[1].issues)
        self.assertNotIn(card / "IMG_1.CR3", called)
        self.assertNotIn(a / "linked.CR3", called)
        self.assertEqual(headline(r), "Проверка неполная")

    def test_read_only_check_cancel_and_refused_save(self):
        src = {"IMG_1.CR3": b"raw", "sub/IMG_1.JPG": b"jpg"}
        card, a, b = make_three(
            self.base,
            src,
            {"dup/other": b"other"},
            {"IMG_1.CR3": b"raw", "sub/IMG_1.JPG": b"jpg"},
        )
        before = tuple(snapshot(root) for root in (card, a, b))
        r = verify((card, a, b), Event())
        self.assertEqual(before, tuple(snapshot(root) for root in (card, a, b)))

        stop = Event()
        with self.assertRaises(scan.Cancelled):
            verify((card, a, b), stop, lambda n: stop.set())
        self.assertEqual(before, tuple(snapshot(root) for root in (card, a, b)))

        with self.assertRaises(ValueError):
            save_report(a / "dup", r, "test")
        self.assertEqual(before, tuple(snapshot(root) for root in (card, a, b)))
        # В проверяемых папках нет ни готового отчёта, ни временных файлов.
        for root in (card, a, b):
            for dirpath, _dirs, files in os.walk(root):
                for name in files:
                    self.assertFalse(name.startswith(".two-copies-"))
                    self.assertFalse(name.endswith(".html"))


class LoadCase(unittest.TestCase):
    def test_5000_full_pairs(self):
        with TemporaryDirectory() as td:
            base = Path(td)
            card = base / "Card"
            a = base / "Disk-A"
            b = base / "Disk-B"
            count = 5000
            for root in (card, a, b):
                root.mkdir()
            for i in range(count):
                group = f"{i // 100:02d}"
                for ext in ("CR3", "JPG"):
                    rel = f"{group}/IMG_{i:05d}.{ext}"
                    data = f"{i:05d}-{ext}\n".encode("ascii")
                    for root in (card, a, b):
                        path = root / rel
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(data)
            r = verify((card, a, b), Event())
            self.assertEqual(totals(r), (count, count, 4 * count, 0, 0, 0))
            self.assertEqual(headline(r), "Все части найдены в обеих папках")
            self.assertEqual(len(r.rows), count)
            self.assertEqual(filtered_rows(r, True), ())
            html = render_html(r)
            self.assertEqual(html.count("<tr>"), count + 1)
            self.assertEqual(html.count("<td>"), 5 * count)


if __name__ == "__main__":
    unittest.main()
