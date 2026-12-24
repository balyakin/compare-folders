import errno
import hashlib
import os
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import scan
from compare import verify


def put(root, rel, data=b"data", mtime=None):
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class PartialScandir:
    """Контекстный итератор: отдаёт часть имён и затем падает."""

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


class RootChecks(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.foto = self.base / "Фото"
        self.foto2 = self.base / "Фото2"
        self.other = self.base / "Другое"
        for path in (self.foto, self.foto2, self.other):
            path.mkdir()
        (self.foto / "inner").mkdir()

    def test_empty_relative_parent_file_and_non_directory(self):
        with self.assertRaises(ValueError):
            scan.directory("")
        self.assertTrue(scan.directory.__name__ == "directory")
        with self.assertRaises(ValueError):
            scan.directory("relative/path")
        with self.assertRaises(ValueError):
            scan.directory(str(self.foto / ".." / "Фото2"))
        file_path = put(self.base, "file.txt")
        with self.assertRaises(ValueError):
            scan.directory(str(file_path))
        # Пустая строка не превращается в Path("") и текущую папку.
        cwd = Path.cwd()
        self.assertNotEqual(scan.directory(str(self.foto)), cwd)

    def test_adjacent_prefix_is_allowed_and_nested_is_rejected(self):
        roots = scan.roots_for((str(self.foto), str(self.foto2), str(self.other)))
        self.assertEqual(roots, (self.foto.resolve(), self.foto2.resolve(), self.other.resolve()))

        inner = self.foto / "inner"
        inner.mkdir(exist_ok=True)
        deeper = inner / "deeper"
        deeper.mkdir()
        for triple in (
            (str(self.foto), str(inner), str(self.other)),
            (str(inner), str(self.foto), str(self.other)),
            (str(self.foto), str(self.foto), str(self.other)),
            (str(self.foto), str(deeper), str(inner)),
        ):
            with self.subTest(triple=triple):
                with self.assertRaises(ValueError):
                    scan.roots_for(triple)

    def test_wrong_number_of_roots(self):
        for raw in ((), (str(self.foto),), (str(self.foto), str(self.foto2)), (str(self.foto),) * 4):
            with self.assertRaises(ValueError):
                scan.roots_for(raw)

    def test_path_through_symlink_is_rejected(self):
        link = self.base / "link"
        try:
            os.symlink(self.foto, link, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"символические ссылки недоступны: {exc}")
        with self.assertRaises(ValueError):
            scan.directory(str(link))
        with self.assertRaises(ValueError):
            scan.directory(str(link / "inner" if (link / "inner").exists() else link))
        with self.assertRaises(ValueError):
            scan.roots_for((str(link), str(self.foto2), str(self.other)))

    def test_rejected_roots_read_no_files_for_comparison(self):
        put(self.foto, "IMG_1.CR3", b"raw")
        put(self.foto2, "IMG_1.CR3", b"raw")
        with patch("scan.digest", side_effect=AssertionError("файлы не должны читаться")):
            with self.assertRaises(ValueError):
                scan.roots_for((str(self.foto), str(self.foto / "inner"), str(self.other)))
            with self.assertRaises(ValueError):
                verify((str(self.foto), str(self.foto), str(self.foto2)), Event())


class InventoryChecks(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.card = self.base / "Card"
        self.copy = self.base / "Copy"
        self.card.mkdir()
        self.copy.mkdir()

    def test_hidden_nested_same_names_and_ignored_formats(self):
        put(self.card, ".hidden.CR3", b"h")
        put(self.card, "100/IMG_7.CR3", b"r100")
        put(self.card, "101/IMG_7.JPG", b"j101")
        put(self.card, "100/dup/IMG_7.jpeg", b"j100")
        put(self.card, "clip.MOV", b"m")
        put(self.card, "sidecar.XMP", b"x")
        put(self.card, "other.CR2", b"2")
        put(self.card, "README", b"t")
        put(self.copy, ".hidden.CR3", b"h")
        put(self.copy, "100/IMG_7.CR3", b"r100")
        put(self.copy, "101/IMG_7.JPG", b"j101")
        put(self.copy, "100/dup/IMG_7.jpeg", b"j100")
        put(self.copy, "no-extension", b"e")
        put(self.copy, "anything.bin", b"b")
        put(self.copy, "100/secret.dat", b"s")

        source = scan.inventory(self.card, True, Event())
        self.assertEqual(source.issues, [])
        self.assertEqual(
            sorted(source.files),
            [
                ".hidden.CR3",
                "100/IMG_7.CR3",
                "100/dup/IMG_7.jpeg",
                "101/IMG_7.JPG",
            ],
        )
        self.assertEqual(source.ignored, 4)
        self.assertEqual(sorted(source.folders), [".", "100", "100/dup", "101"])
        self.assertIn("100/IMG_7.CR3", source.files)
        self.assertIn("101/IMG_7.JPG", source.files)

        copy = scan.inventory(self.copy, False, Event())
        self.assertEqual(copy.issues, [])
        self.assertEqual(copy.ignored, 0)
        self.assertEqual(
            sorted(copy.files),
            [
                ".hidden.CR3",
                "100/IMG_7.CR3",
                "100/dup/IMG_7.jpeg",
                "100/secret.dat",
                "101/IMG_7.JPG",
                "anything.bin",
                "no-extension",
            ],
        )
        self.assertEqual(scan.kind("100/IMG_7.CR3"), "RAW")
        self.assertEqual(scan.kind("a.b.JPEG"), "JPEG")
        self.assertIsNone(scan.kind("a.b"))

    def test_special_flags_and_hard_links(self):
        fake_offline = SimpleNamespace(
            st_mode=stat.S_IFREG | 0o644,
            st_file_attributes=stat.FILE_ATTRIBUTE_OFFLINE,
        )
        fake_reparse = SimpleNamespace(
            st_mode=stat.S_IFREG | 0o644,
            st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
        )
        self.assertTrue(scan.special(fake_offline))
        self.assertTrue(scan.special(fake_reparse))
        self.assertFalse(
            scan.special(SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_file_attributes=0))
        )

        put(self.card, "orig.CR3", b"raw")
        try:
            os.link(self.card / "orig.CR3", self.card / "hard.CR3")
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"жёсткие ссылки недоступны: {exc}")
        listing = scan.inventory(self.card, True, Event())
        self.assertEqual(
            listing.files, {"orig.CR3": None, "hard.CR3": None}
        )
        self.assertEqual(
            listing.issues,
            [
                ("hard.CR3", "Не подтверждён отдельный файл"),
                ("orig.CR3", "Не подтверждён отдельный файл"),
            ],
        )
        with patch("scan.digest", side_effect=AssertionError("не читать")):
            catalog = scan.read_catalog(self.card, listing, Event(), lambda n: None)
        self.assertEqual(catalog.files, {"orig.CR3": None, "hard.CR3": None})
        self.assertEqual(len(catalog.issues), 2)

        # В копии правило st_nlink != 1 распространяется на любой обычный файл.
        put(self.copy, "a.bin", b"bin")
        try:
            os.link(self.copy / "a.bin", self.copy / "b.bin")
        except OSError as exc:
            self.skipTest(f"жёсткие ссылки недоступны: {exc}")
        copy_listing = scan.inventory(self.copy, False, Event())
        self.assertEqual(copy_listing.files, {"a.bin": None, "b.bin": None})
        self.assertEqual(len(copy_listing.issues), 2)

    def test_symlinks_are_not_followed_or_read(self):
        real = self.copy / "real"
        real.mkdir()
        put(real, "inside.CR3", b"inside")
        try:
            os.symlink(self.copy, self.copy / "loop", target_is_directory=True)
            os.symlink(real, self.copy / "alias", target_is_directory=True)
            os.symlink(real / "inside.CR3", self.copy / "filelink.CR3")
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"символические ссылки недоступны: {exc}")
        listing = scan.inventory(self.copy, False, Event())
        self.assertEqual(
            sorted(rel for rel, stamp in listing.files.items() if stamp is not None),
            ["real/inside.CR3"],
        )
        self.assertEqual(sorted(listing.folders), [".", "real"])
        reasons = dict(listing.issues)
        for rel in ("alias", "filelink.CR3", "loop"):
            self.assertIn(rel, reasons)
            self.assertIn("Ссылка", reasons[rel])
            self.assertIsNone(listing.files[rel])
        self.assertNotIn("loop/real/inside.CR3", listing.files)
        self.assertNotIn("alias/inside.CR3", listing.files)

        source_listing = scan.inventory(self.copy, True, Event())
        self.assertIsNone(source_listing.files["filelink.CR3"])
        self.assertEqual(source_listing.ignored, 0)

    def test_special_file_is_skipped(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("mkfifo недоступен")
        try:
            os.mkfifo(self.copy / "pipe")
        except OSError as exc:
            self.skipTest(f"FIFO недоступен: {exc}")
        listing = scan.inventory(self.copy, False, Event())
        self.assertEqual(listing.files, {"pipe": None})
        self.assertEqual(listing.issues, [("pipe", "Специальный объект пропущен")])

    def test_partial_scandir_keeps_received_names_and_marks_issue(self):
        sub = self.copy / "sub"
        put(sub, "IMG_2.CR3", b"raw2")
        put(sub, "IMG_2.JPG", b"jpg2")
        real_scandir = os.scandir

        class Failing:
            def __init__(self, path):
                self.path = Path(path)
                self.count = 0

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def __iter__(self):
                return self

            def __next__(self):
                if self.count == 0:
                    self.count = 1
                    return SimpleNamespace(name="IMG_2.CR3")
                raise PermissionError(errno.EACCES, "отказ", str(self.path))

        def fake_scandir(path):
            if Path(path) == sub:
                return Failing(path)
            return real_scandir(path)

        with patch("scan.os.scandir", side_effect=fake_scandir):
            listing = scan.inventory(self.copy, False, Event())
        self.assertEqual(list(listing.files), ["sub/IMG_2.CR3"])
        self.assertEqual(
            listing.issues, [("sub", "Не удалось полностью прочитать папку")]
        )

    def test_root_scandir_failure_is_raised(self):
        def fake_scandir(path):
            raise PermissionError(errno.EACCES, "нет доступа", str(path))

        with patch("scan.os.scandir", side_effect=fake_scandir):
            with self.assertRaises(PermissionError):
                scan.inventory(self.copy, False, Event())


class DigestChecks(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)

    def _listing_one(self, path, source=True):
        listing = scan.inventory(self.base, source, Event())
        rel = path.relative_to(self.base).as_posix()
        expected = listing.files[rel]
        return rel, expected

    def test_digest_reads_fixed_blocks_and_hashes_all_bytes(self):
        data = b"A" * (2 * scan.BLOCK) + b"tail"
        path = put(self.base, "big.CR3", data)
        rel, expected = self._listing_one(path)
        sizes = []
        advances = []
        original_open = Path.open

        class Proxy:
            def __init__(self, inner):
                self.inner = inner

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return self.inner.__exit__(exc_type, exc, tb)

            def fileno(self):
                return self.inner.fileno()

            def read(self, n=-1):
                sizes.append(n)
                return self.inner.read(n)

        def fake_open(target, mode="r", *args, **kwargs):
            return Proxy(original_open(target, mode, *args, **kwargs))

        with patch.object(Path, "open", new=fake_open):
            result = scan.digest(path, expected, Event(), advances.append)
        self.assertEqual(result, (len(data), hashlib.sha256(data).hexdigest()))
        self.assertEqual(sizes, [scan.BLOCK, scan.BLOCK, scan.BLOCK, scan.BLOCK])
        self.assertEqual(advances, [scan.BLOCK, scan.BLOCK, 4])
        self.assertTrue(all(0 < n <= scan.BLOCK for n in advances))

    def test_digest_empty_file_never_calls_advance(self):
        path = put(self.base, "empty.CR3", b"")
        rel, expected = self._listing_one(path)
        advances = []
        self.assertEqual(
            scan.digest(path, expected, Event(), advances.append),
            (0, hashlib.sha256(b"").hexdigest()),
        )
        self.assertEqual(advances, [])

    def test_digest_read_error_after_first_block_propagates(self):
        data = b"B" * (scan.BLOCK + 100)
        path = put(self.base, "big.CR3", data)
        rel, expected = self._listing_one(path)
        advances = []
        original_open = Path.open

        class FailingProxy:
            def __init__(self, inner):
                self.inner = inner
                self.calls = 0

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return self.inner.__exit__(exc_type, exc, tb)

            def fileno(self):
                return self.inner.fileno()

            def read(self, n=-1):
                self.calls += 1
                if self.calls >= 2:
                    raise OSError(errno.EIO, "сбой чтения")
                return self.inner.read(n)

        def fake_open(target, mode="r", *args, **kwargs):
            return FailingProxy(original_open(target, mode, *args, **kwargs))

        with patch.object(Path, "open", new=fake_open):
            with self.assertRaises(OSError):
                scan.digest(path, expected, Event(), advances.append)
        self.assertEqual(advances, [scan.BLOCK])

    def test_digest_rejects_changed_metadata_and_reads_no_changed_file(self):
        path = put(self.base, "a.CR3", b"first", mtime=1770000000)
        rel, expected = self._listing_one(path)
        path.write_bytes(b"other")
        with self.assertRaises(scan.Changed):
            scan.digest(path, expected, Event(), lambda n: None)

        # Ожидание от другой идентичности также не открывает файл.
        listing_before = scan.inventory(self.base, True, Event())
        path2 = put(self.base, "b.CR3", b"second")
        expected2 = listing_before.files.get("b.CR3")
        self.assertIsNone(expected2)

    def test_digest_hard_link_expected_is_rejected(self):
        path = put(self.base, "a.CR3", b"data")
        listing = scan.inventory(self.base, True, Event())
        expected = listing.files["a.CR3"]
        try:
            os.link(path, self.base / "b.CR3")
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"жёсткие ссылки недоступны: {exc}")
        with self.assertRaises(scan.Changed):
            scan.digest(path, expected, Event(), lambda n: None)

    def test_read_catalog_keeps_oserror_as_issue_but_propagates_changed(self):
        put(self.base, "a.CR3", b"aaa")
        put(self.base, "b.JPG", b"bbb")
        listing = scan.inventory(self.base, True, Event())
        real_digest = scan.digest

        def one_fails(path, expected, stop, advance):
            if path.name == "a.CR3":
                raise PermissionError(errno.EACCES, "нет доступа", str(path))
            return real_digest(path, expected, stop, advance)

        with patch("scan.digest", side_effect=one_fails):
            catalog = scan.read_catalog(self.base, listing, Event(), lambda n: None)
        self.assertIsNone(catalog.files["a.CR3"])
        self.assertIsNotNone(catalog.files["b.JPG"])
        self.assertEqual(
            catalog.issues, [("a.CR3", "Не удалось полностью прочитать файл")]
        )

        def changed(path, expected, stop, advance):
            raise scan.Changed()

        with patch("scan.digest", side_effect=changed):
            with self.assertRaises(scan.Changed):
                scan.read_catalog(self.base, listing, Event(), lambda n: None)

        stop = Event()
        stop.set()
        with self.assertRaises(scan.Cancelled):
            scan.read_catalog(self.base, listing, stop, lambda n: None)

    def test_read_catalog_remembers_mtime_only_for_read_files(self):
        p1 = put(self.base, "a.CR3", b"aaa")
        p2 = put(self.base, "b.JPG", b"bbb")
        ns = 1770000123456789000
        os.utime(p1, ns=(ns, ns))
        expected_ns = os.stat(p1).st_mtime_ns
        listing = scan.inventory(self.base, True, Event())
        self.assertEqual(listing.files["a.CR3"][3], expected_ns)
        real_digest = scan.digest

        def one_fails(path, expected, stop, advance):
            if path.name == "b.JPG":
                raise PermissionError(errno.EACCES, "нет доступа", str(path))
            return real_digest(path, expected, stop, advance)

        with patch("scan.digest", side_effect=one_fails):
            catalog = scan.read_catalog(self.base, listing, Event(), lambda n: None)
        self.assertEqual(catalog.mtimes, {"a.CR3": expected_ns})
        self.assertNotIn("b.JPG", catalog.mtimes)
        self.assertIsNone(catalog.files["b.JPG"])
        self.assertEqual(
            catalog.issues, [("b.JPG", "Не удалось полностью прочитать файл")]
        )


if __name__ == "__main__":
    unittest.main()
