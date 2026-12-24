"""Решение по частям кадра и сводка по завершённой проверке."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from scan import (
    Catalog,
    Changed,
    checkpoint,
    inventory,
    kind,
    read_catalog,
    roots_for,
)


@dataclass(frozen=True)
class Cell:
    state: str
    hits: tuple[str, ...] = ()
    at_path: str = "na"
    reason: str = ""
    # Заполняются только при at_path == "different": время изменения
    # исходника и файла, занимающего старый путь в копии.
    source_mtime_ns: int | None = None
    old_mtime_ns: int | None = None


@dataclass(frozen=True)
class Frame:
    name: str
    raw: tuple[str, ...]
    jpeg: tuple[str, ...]
    cells: tuple[Cell, Cell, Cell, Cell]


@dataclass(frozen=True)
class Result:
    roots: tuple[Path, ...]
    catalogs: tuple[Catalog, ...]
    rows: tuple[Frame, ...]
    finished: str
    devices: tuple[int, ...]


def index_of(catalog, stop):
    groups = defaultdict(list)
    for rel, key in catalog.files.items():
        checkpoint(stop)
        if key is not None and key[0] > 0:
            groups[key].append(rel)
    return {key: tuple(sorted(paths)) for key, paths in groups.items()}


def decide(paths, src, counts, dst, index):
    if not paths:
        if src.issues:
            return Cell("unknown", reason="Источник проверен не полностью")
        return Cell("source", reason="Нет части в источнике")
    if len(paths) > 1:
        return Cell("source", reason="Несколько вариантов в источнике")
    rel = paths[0]
    key = src.files[rel]
    if key is None:
        return Cell("unknown", reason="Исходный файл не прочитан")
    if key[0] == 0:
        return Cell("source", reason="Пустой исходный файл")
    if counts[key] > 1:
        return Cell("source", reason="Повтор содержимого в источнике")

    if rel not in dst.files:
        old = "unknown" if dst.issues else "absent"
    elif dst.files[rel] is None:
        old = "unknown"
    else:
        old = "same" if dst.files[rel] == key else "different"
    source_mtime = None
    old_mtime = None
    if old == "different":
        source_mtime = getattr(src, "mtimes", {}).get(rel)
        old_mtime = getattr(dst, "mtimes", {}).get(rel)
    hits = index.get(key, ())
    if hits:
        return Cell("found", hits, old, "", source_mtime, old_mtime)
    if dst.issues:
        return Cell(
            "unknown", (), old, "Копия проверена не полностью", source_mtime, old_mtime
        )
    return Cell("missing", (), old, "", source_mtime, old_mtime)


def frames(catalogs, stop):
    src, a, b = catalogs
    counts = Counter(k for k in src.files.values() if k is not None)
    destinations = ((a, index_of(a, stop)), (b, index_of(b, stop)))
    groups = defaultdict(lambda: {"RAW": [], "JPEG": []})
    for rel in sorted(src.files):
        checkpoint(stop)
        name = PurePosixPath(rel).with_suffix("").as_posix()
        groups[name][kind(rel)].append(rel)
    for name in sorted(groups):
        checkpoint(stop)
        raw = tuple(groups[name]["RAW"])
        jpg = tuple(groups[name]["JPEG"])
        cells = tuple(
            decide(part, src, counts, dst, idx)
            for dst, idx in destinations
            for part in (raw, jpg)
        )
        yield Frame(name, raw, jpg, cells)


def verify(raw, stop, advance=lambda n: None):
    checkpoint(stop)
    roots = roots_for(raw)
    before = tuple(inventory(root, i == 0, stop) for i, root in enumerate(roots))
    catalogs = tuple(
        read_catalog(root, items, stop, advance)
        for root, items in zip(roots, before, strict=True)
    )
    if roots_for(raw) != roots:
        raise Changed()
    for i, root in enumerate(roots):
        if inventory(root, i == 0, stop) != before[i]:
            raise Changed()
    rows = tuple(frames(catalogs, stop))
    checkpoint(stop)
    return Result(
        roots,
        catalogs,
        rows,
        datetime.now().astimezone().isoformat(timespec="seconds"),
        tuple(item.folders["."][0] for item in before),
    )


def complete(row):
    return all(c.state == "found" for c in row.cells)


def attention(row):
    return not complete(row) or any(
        c.at_path in ("different", "unknown") or len(c.hits) > 1 for c in row.cells
    )


def totals(result):
    by_state = Counter(c.state for row in result.rows for c in row.cells)
    return (
        len(result.rows),
        sum(map(complete, result.rows)),
        by_state["found"],
        by_state["missing"],
        by_state["unknown"],
        by_state["source"],
    )


def headline(result):
    if any(cat.issues for cat in result.catalogs):
        return "Проверка неполная"
    if not result.rows:
        return "В источнике нет CR3, JPG или JPEG"
    if any(not complete(row) for row in result.rows):
        return "Есть неподтверждённые части"
    if any(attention(row) for row in result.rows):
        return "Все части найдены, есть замечания"
    return "Все части найдены в обеих папках"
