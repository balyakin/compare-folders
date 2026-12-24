"""Проверка путей, обход папок и чтение файлов без загрузки целиком.

Модуль не зависит от Tk, Windows или сети. Все пути внутри деревьев
хранятся строками с разделителем ``/``.
"""

import hashlib
import os
import stat
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path, PurePosixPath

BLOCK = 1024 * 1024


class Cancelled(Exception):
    """Проверка остановлена пользователем."""


class Changed(Exception):
    """Состав или метаданные деревьев изменились во время проверки."""


def checkpoint(stop):
    if stop.is_set():
        raise Cancelled()


def special(s):
    flags = getattr(s, "st_file_attributes", 0)
    return stat.S_ISLNK(s.st_mode) or bool(
        flags & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE)
    )


def directory(raw):
    if not raw:
        raise ValueError("Выберите папку")
    p = Path(raw)
    if not p.is_absolute() or ".." in p.parts:
        raise ValueError("Нужен абсолютный путь к локальной папке")
    if os.name == "nt":
        import ctypes

        if len(p.drive) != 2 or p.drive[1] != ":":
            raise ValueError("Выберите папку на локальном диске")
        if ctypes.windll.kernel32.GetDriveTypeW(p.anchor) not in (2, 3):
            raise ValueError("Требуется локальный или съёмный диск")
    for item in (*reversed(p.parents), p):
        s = item.lstat()
        if special(s) or not stat.S_ISDIR(s.st_mode):
            raise ValueError("Выберите обычную папку без ссылок в пути")
    return p.resolve(strict=True)


def contains(parent, child):
    return any(parent.samefile(p) for p in (child, *child.parents))


def roots_for(raw):
    if len(raw) != 3:
        raise ValueError("Выберите три папки")
    roots = tuple(directory(x) for x in raw)
    for left, right in combinations(roots, 2):
        if contains(left, right) or contains(right, left):
            raise ValueError("Папки совпадают или вложены друг в друга")
    return roots


def kind(rel):
    ext = PurePosixPath(rel).suffix.lower()
    return {".cr3": "RAW", ".jpg": "JPEG", ".jpeg": "JPEG"}.get(ext)


def stamp(s):
    return (
        s.st_dev,
        s.st_ino,
        s.st_size,
        s.st_mtime_ns,
        s.st_nlink,
        stat.S_IFMT(s.st_mode),
        special(s),
    )


@dataclass
class Listing:
    folders: dict[str, tuple] = field(default_factory=dict)
    files: dict[str, tuple | None] = field(default_factory=dict)
    issues: list[tuple[str, str]] = field(default_factory=list)
    ignored: int = 0


def inventory(root, source, stop):
    out = Listing()
    todo = [root]
    while todo:
        checkpoint(stop)
        folder = todo.pop()
        rel_dir = folder.relative_to(root).as_posix()
        names = []
        try:
            s = folder.lstat()
            if special(s) or not stat.S_ISDIR(s.st_mode):
                raise Changed()
            out.folders[rel_dir] = stamp(s)
            with os.scandir(folder) as entries:
                for entry in entries:
                    checkpoint(stop)
                    names.append(entry.name)
        except OSError:
            if folder == root:
                raise
            out.issues.append((rel_dir, "Не удалось полностью прочитать папку"))
        for name in sorted(names):
            checkpoint(stop)
            path = folder / name
            rel = path.relative_to(root).as_posix()
            try:
                s = path.lstat()
            except OSError:
                out.issues.append((rel, "Не удалось получить сведения"))
                if not source or kind(rel):
                    out.files[rel] = None
                continue
            if special(s):
                out.issues.append((rel, "Ссылка или недоступный локально объект"))
            elif stat.S_ISDIR(s.st_mode):
                todo.append(path)
                continue
            elif not stat.S_ISREG(s.st_mode):
                out.issues.append((rel, "Специальный объект пропущен"))
            elif source and not kind(rel):
                out.ignored += 1
                continue
            elif s.st_nlink != 1:
                out.issues.append((rel, "Не подтверждён отдельный файл"))
            else:
                out.files[rel] = stamp(s)
                continue
            if not source or kind(rel):
                out.files[rel] = None
    out.issues.sort()
    return out


Key = tuple[int, str]


def digest(path, expected, stop, advance):
    checkpoint(stop)
    before = path.lstat()
    if (
        stamp(before) != expected
        or special(before)
        or not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
    ):
        raise Changed()
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        if stamp(os.fstat(f.fileno())) != expected:
            raise Changed()
        while True:
            checkpoint(stop)
            chunk = f.read(BLOCK)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
            advance(len(chunk))
        if stamp(os.fstat(f.fileno())) != expected:
            raise Changed()
    if size != before.st_size or stamp(path.lstat()) != expected:
        raise Changed()
    return size, h.hexdigest()


@dataclass
class Catalog:
    files: dict[str, Key | None]
    issues: list[tuple[str, str]]
    ignored: int
    # mtime_ns успешно прочитанных файлов; нужен только для подсказки при
    # конфликте содержимого по старому пути.
    mtimes: dict[str, int] = field(default_factory=dict)


def read_catalog(root, listing, stop, advance):
    files = {}
    mtimes = {}
    issues = listing.issues.copy()
    for rel, expected in sorted(listing.files.items()):
        checkpoint(stop)
        files[rel] = None
        if expected is None:
            continue
        try:
            files[rel] = digest(root / rel, expected, stop, advance)
        except OSError:
            issues.append((rel, "Не удалось полностью прочитать файл"))
        else:
            mtimes[rel] = expected[3]
    return Catalog(files, sorted(issues), listing.ignored, mtimes)
