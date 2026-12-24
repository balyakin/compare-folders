import errno
import os
import time
import unittest
from pathlib import Path
from queue import Empty, SimpleQueue
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import app
import report
import scan
from app import (
    can_save,
    can_start,
    check_error_text,
    finish_check,
    finish_save,
    format_mib,
    role_for_error,
    save_error_text,
    save_worker,
    start_check,
    start_save,
    worker,
)
from compare import totals, verify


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


class DeadThread:
    def __init__(self):
        self.joined = False

    def is_alive(self):
        return False

    def join(self, timeout=None):
        self.joined = True


class AliveThread:
    def is_alive(self):
        return True


class WorkerAndPolling(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.card, self.a, self.b, self.a2 = make_case(self.base)
        self.paths = (self.card, self.a, self.b)

    def test_worker_ready_and_progress_mib(self):
        progress = app.Queue(maxsize=1)
        done = SimpleQueue()
        worker(self.paths, Event(), progress, done)
        kind, result = done.get_nowait()
        self.assertEqual(kind, "ready")
        self.assertEqual(totals(result), (3, 1, 9, 3, 0, 0))
        latest = None
        while True:
            try:
                latest = progress.get_nowait()
            except Empty:
                break
        self.assertIsNotNone(latest)
        self.assertGreater(latest, 0)
        self.assertLessEqual(latest, 288)
        self.assertEqual(format_mib(0), "0.0 МиБ")
        self.assertEqual(format_mib(1024 * 1024), "1.0 МиБ")

    def test_finish_check_waits_cancel_wins_and_unexpected(self):
        answer = ("ready", object())
        done = SimpleQueue()
        done.put(answer)
        self.assertIsNone(finish_check(AliveThread(), Event(), done))
        self.assertEqual(done.get_nowait(), answer)
        done.put(answer)
        stop = Event()
        stop.set()
        dead = DeadThread()
        self.assertEqual(finish_check(dead, stop, done), ("cancelled", None))
        self.assertEqual(finish_check(DeadThread(), Event(), SimpleQueue()), ("unexpected", None))
        done2 = SimpleQueue()
        done2.put(answer)
        self.assertEqual(finish_check(DeadThread(), Event(), done2), answer)

    def test_cancel_before_first_read_does_not_touch_digest(self):
        stop = Event()
        stop.set()
        progress = app.Queue(maxsize=1)
        done = SimpleQueue()
        with patch("scan.digest", side_effect=AssertionError("чтение не должно начаться")):
            worker(self.paths, stop, progress, done)
        self.assertEqual(done.get_nowait(), ("cancelled", None))

    def test_cancel_during_final_inventory(self):
        real_inventory = scan.inventory
        calls = {"count": 0}

        def stop_on_final_pass(root, source, stop):
            calls["count"] += 1
            if calls["count"] == 4:
                stop.set()
            return real_inventory(root, source, stop)

        with patch("compare.inventory", side_effect=stop_on_final_pass):
            thread, stop, progress, done = start_check(self.paths)
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(calls["count"], 4)
            self.assertEqual(finish_check(thread, stop, done), ("cancelled", None))

    def test_cancelled_answer_not_ready_when_stop_after_worker_finishes(self):
        done = SimpleQueue()
        done.put(("ready", "stale"))
        stop = Event()
        stop.set()
        self.assertEqual(finish_check(DeadThread(), stop, done), ("cancelled", None))

    def test_new_run_after_error_succeeds_without_stale_answer(self):
        bad = ("", str(self.a), str(self.b))
        thread1, stop1, progress1, done1 = start_check(bad)
        thread1.join(timeout=10)
        kind, exc = finish_check(thread1, stop1, done1)
        self.assertEqual(kind, "error")
        self.assertIsInstance(exc, ValueError)

        thread2, stop2, progress2, done2 = start_check(self.paths)
        thread2.join(timeout=10)
        kind2, result2 = finish_check(thread2, stop2, done2)
        self.assertEqual(kind2, "ready")
        self.assertEqual(totals(result2), (3, 1, 9, 3, 0, 0))

    def test_worker_changed_error_and_unexpected(self):
        def change(n):
            (self.b / "late.bin").touch()

        progress = app.Queue(maxsize=1)
        done = SimpleQueue()
        # Changed через настоящий verify с колбэком, меняющим дерево.
        real_verify = app.verify
        with patch("app.verify", side_effect=lambda p, s, a: real_verify(p, s, change)):
            worker(self.paths, Event(), progress, done)
        self.assertEqual(done.get_nowait(), ("changed", None))

        with patch("app.verify", side_effect=OSError(errno.EACCES, "нет доступа", str(self.a))):
            worker(self.paths, Event(), progress, done)
        kind, exc = done.get_nowait()
        self.assertEqual(kind, "error")
        self.assertIsInstance(exc, OSError)

        with patch("app.verify", side_effect=RuntimeError("boom")):
            worker(self.paths, Event(), progress, done)
        self.assertEqual(done.get_nowait(), ("unexpected", None))

    def test_can_start_and_can_save_guards(self):
        self.assertTrue(can_start(self.paths, False, False, False))
        self.assertFalse(can_start(self.paths, True, False, False))
        self.assertFalse(can_start(self.paths, False, True, False))
        self.assertFalse(can_start(self.paths, False, False, True))
        self.assertFalse(can_start((self.card, "", self.b), False, False, False))
        self.assertFalse(can_start((self.card, "  ", self.b), False, False, False))
        self.assertFalse(can_start((self.card, self.a), False, False, False))
        self.assertFalse(can_save(False, False, False, False))
        self.assertTrue(can_save(True, False, False, False))
        self.assertFalse(can_save(True, True, False, False))
        self.assertFalse(can_save(True, False, True, False))
        self.assertFalse(can_save(True, False, False, True))


class SaveWorker(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.card, self.a, self.b, _a2 = make_case(self.base)
        self.result = verify((self.card, self.a, self.b), Event())
        self.dest = self.base / "reports"
        self.dest.mkdir()

    def test_start_save_success_writes_snapshot_html(self):
        thread, done = start_save(self.dest, self.result)
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        kind, target = finish_save(thread, done)
        self.assertEqual(kind, "saved")
        self.assertEqual(target.parent, self.dest)
        self.assertEqual(target.read_text(encoding="utf-8"), report.render_html(self.result))
        self.assertEqual(totals(self.result), (3, 1, 9, 3, 0, 0))
        self.assertEqual([p.name for p in self.dest.iterdir()], ["two-copies.html"])

    def test_save_invalid_location_and_oserror_keep_snapshot(self):
        bad = self.a / "dup"
        thread, done = start_save(bad, self.result)
        thread.join(timeout=10)
        kind, exc = finish_save(thread, done)
        self.assertEqual(kind, "invalid")
        self.assertIsInstance(exc, ValueError)

        with patch("report.save_report", side_effect=OSError(errno.EIO, "disk error")):
            thread, done = start_save(self.dest, self.result)
            thread.join(timeout=10)
            kind, exc = finish_save(thread, done)
        self.assertEqual(kind, "oserror")
        self.assertIsInstance(exc, OSError)
        self.assertEqual(set(self.dest.iterdir()), set())

        with patch("report.render_html", side_effect=RuntimeError("boom")):
            thread, done = start_save(self.dest, self.result)
            thread.join(timeout=10)
            self.assertEqual(finish_save(thread, done), ("unexpected", None))

    def test_finish_save_states(self):
        self.assertIsNone(finish_save(AliveThread(), SimpleQueue()))
        self.assertEqual(finish_save(DeadThread(), SimpleQueue()), ("unexpected", None))
        done = SimpleQueue()
        done.put(("saved", Path("two-copies.html")))
        self.assertEqual(finish_save(DeadThread(), done), ("saved", Path("two-copies.html")))


class Messages(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.roots = (self.base / "Card", self.base / "A", self.base / "B")
        for root in self.roots:
            root.mkdir()

    def test_role_for_error_and_check_messages(self):
        string_roots = tuple(str(root) for root in self.roots)
        for index, root in enumerate(self.roots):
            for exc in (
                PermissionError(
                    errno.EACCES, "нет доступа", str(root / "sub" / "file.bin")
                ),
                PermissionError(errno.EACCES, "нет доступа", str(root)),
            ):
                self.assertEqual(role_for_error(exc, self.roots), index)
                self.assertEqual(role_for_error(exc, string_roots), index)
                text = check_error_text("error", exc, self.roots)
                self.assertIn(report.ROLES[index], text)
                self.assertIn("доступ", text)
                self.assertIn("подключение", text)
                # Окно передаёт пути из полей как строки — роль всё равно должна определиться.
                text_from_fields = check_error_text("error", exc, string_roots)
                self.assertIn(report.ROLES[index], text_from_fields)
                self.assertNotIn("ко всем трём", text_from_fields)
        self.assertIsNone(role_for_error(OSError("без файла"), self.roots))
        unknown = check_error_text("error", OSError("без файла"), self.roots)
        self.assertIn("всем трём", unknown)
        self.assertIn("подключение", unknown)
        self.assertIn("доступ", unknown)
        self.assertEqual(
            check_error_text("changed", None, self.roots),
            "Во время проверки файлы изменились. Дождитесь окончания копирования и повторите",
        )
        self.assertEqual(
            check_error_text("unexpected", None, self.roots),
            "Проверку завершить не удалось. Результат сброшен",
        )
        self.assertIn("Выберите три папки", check_error_text("error", ValueError("Выберите три папки"), self.roots))
        self.assertIn("Повторите", check_error_text("error", RuntimeError("сбой"), self.roots))

    def test_save_error_messages(self):
        inside = ValueError("Сохраните отчёт вне трёх проверяемых папок")
        text = save_error_text(inside, self.roots)
        self.assertIn("вне трёх проверяемых папок", text)
        self.assertIn("Просмотр сохранён", text)
        detached = OSError(errno.ENODEV, "нет устройства", str(self.roots[0]))
        text2 = save_error_text(detached, self.roots)
        self.assertIn("Источник", text2)
        self.assertIn("Просмотр сохранён", text2)
        self.assertIn("подключение", text2)
        self.assertIn("доступ", text2)
        generic = save_error_text(None, self.roots)
        self.assertIn("Просмотр сохранён", generic)
        self.assertIn("другую папку", generic)


class FakeDialog:
    def __init__(self):
        self.results = []
        self.calls = []

    def askdirectory(self, **kwargs):
        self.calls.append(kwargs)
        if self.results:
            return self.results.pop(0)
        return ""


def pump_window(root, predicate, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            root.update()
        except Exception:
            return predicate()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def window_alive(root):
    try:
        return bool(root.winfo_exists())
    except Exception:
        return False


@unittest.skipUnless(
    os.environ.get("DISPLAY") or os.name == "nt",
    "для проверки окна Tk нужен графический дисплей",
)
class WindowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.card, self.a, self.b, self.a2 = make_case(self.base)
        self.dest = self.base / "reports"
        self.dest.mkdir()
        try:
            import tkinter as tk
            from tkinter import font as tkfont, ttk

            self.root = tk.Tk()
        except Exception as exc:
            self.skipTest(f"Tk или дисплей недоступны: {exc}")
        self.tk = tk
        self.ttk = ttk
        self.tkfont = tkfont
        self.dialog = FakeDialog()
        self.win = app.TwoCopiesWindow(self.root, tk, ttk, self.dialog, tkfont)
        self.addCleanup(self._cleanup)
        self.root.update()

    def _cleanup(self):
        try:
            self.root.destroy()
        except Exception:
            pass

    def _choose_all(self, *paths):
        self.dialog.results.extend(str(path) for path in paths)
        for button in self.win.choose_buttons:
            button.invoke()
        self.root.update()

    def _wait_ready(self):
        self.assertTrue(
            pump_window(
                self.root,
                lambda: self.win.task is None
                and self.win.result is not None
                and self.win._chunk_after_id is None,
            ),
            self.win.status_label.cget("text"),
        )
        self.root.update()

    def _wait_save(self):
        self.assertTrue(pump_window(self.root, lambda: self.win.save_task is None))
        self.root.update()

    def test_window_reference_filter_details_save_and_choose(self):
        win = self.win
        self.assertTrue(win.start_button.instate(["disabled"]))
        self.assertTrue(win.save_button.instate(["disabled"]))
        self.assertTrue(win.filter_check.instate(["disabled"]))
        self.assertEqual(win.media_label.cget("text"), report.MEDIA_WARNING)

        self._choose_all(self.card, self.a, self.b)
        self.assertTrue(win.start_button.instate(["!disabled"]))
        self.assertEqual(win.start_button.cget("text"), "Проверить обе копии")
        win.start_button.invoke()
        self._wait_ready()
        self.assertEqual(totals(win.result), (3, 1, 9, 3, 0, 0))
        conflict = next(r for r in win.result.rows if r.name == "IMG_0003").cells[0]
        conflict_suffix = (
            f" · {report.format_mtime_short(conflict.source_mtime_ns)} → "
            f"{report.format_mtime_short(conflict.old_mtime_ns)}"
        )
        self.assertEqual(conflict.source_mtime_ns, 1770000000 * 1_000_000_000)
        self.assertEqual(conflict.old_mtime_ns, 1770000000 * 1_000_000_000)
        self.assertEqual(
            [win.tree.item(iid, "values") for iid in win.tree.get_children()],
            [
                ("IMG_0002", "Нет JPEG · RAW ×2", "Нет RAW · JPEG ×2"),
                (
                    "IMG_0003",
                    "Нет RAW · старый путь занят" + conflict_suffix,
                    "Обе части есть",
                ),
                ("IMG_0001", "Обе части есть", "RAW переименован · JPEG есть"),
            ],
        )
        self.assertEqual(win.tree.selection(), ("row-0",))
        detail = win.detail_text.get("1.0", "end")
        self.assertIn("IMG_0002", detail)
        self.assertIn("Копия 1 · RAW: Найдено", detail)
        self.assertIn("dup/IMG_0002.CR3", detail)
        self.assertIn("Найдено путей — 2", detail)
        self.assertEqual(
            [label.cget("text") for label in win.summary_labels],
            [
                "Кадров 3 · Полностью найдены 1 · Совпадений 9 из 12",
                "Нет копии 3 · Не проверено 0 · Проблемы источника 0",
                "Проблемы обхода: 0 · Посторонние файлы источника (вне CR3/JPG/JPEG): 0",
            ],
        )
        self.assertEqual(win.visible_label.cget("text"), "Показано 3 из 3 кадров")
        self.assertEqual(win.status_label.cget("text"), "Проверка завершена.")
        self.assertIn(win.result.finished, win.time_label.cget("text"))
        self.assertIn(report.MEDIA_WARNING, win.media_label.cget("text"))
        self.assertIn("Совпадает st_dev", win.media_label.cget("text"))
        issues = win.issues_text.get("1.0", "end")
        for role in report.ROLES:
            self.assertIn(role, issues)
        self.assertTrue(win.save_button.instate(["!disabled"]))
        self.assertTrue(win.filter_check.instate(["!disabled"]))
        self.assertEqual(win.start_button.cget("text"), "Проверить заново")

        # Клавиша Enter на выбранной строке обновляет панель подробностей.
        win.tree.selection_set("row-2")
        win.tree.focus("row-2")
        win._on_tree_activate()
        self.root.update()
        detail = win.detail_text.get("1.0", "end")
        self.assertIn("IMG_0001", detail)
        self.assertIn("edit/portrait.CR3", detail)

        # Фильтр скрывает строки только в таблице; сводка остаётся по всему запуску.
        win.filter_check.invoke()
        self.assertTrue(pump_window(self.root, lambda: win._chunk_after_id is None))
        self.root.update()
        self.assertEqual(
            [win.tree.item(iid, "values")[0] for iid in win.tree.get_children()],
            ["IMG_0002", "IMG_0003"],
        )
        self.assertEqual(
            win.visible_label.cget("text"),
            "Показано 2 из 3 кадров (только с замечаниями)",
        )
        self.assertIn("9 из 12", win.summary_labels[0].cget("text"))

        # Сохранение при включённом фильтре: в HTML всё равно все три кадра.
        self.dialog.results.append(str(self.dest))
        win.save_button.invoke()
        self._wait_save()
        self.assertEqual(win.status_label.cget("text"), "Отчёт сохранён: two-copies.html")
        saved = self.dest / "two-copies.html"
        html = saved.read_text(encoding="utf-8")
        self.assertEqual(html.count("<td>"), 15)
        for name in ("IMG_0001", "IMG_0002", "IMG_0003"):
            self.assertIn(name, html)
        self.assertIn("другое содержимое", html)

        # Отказ от диалога сохранения оставляет результат, фильтр и файлы.
        files_before = set(self.dest.iterdir())
        self.dialog.results.clear()
        win.save_button.invoke()
        self.root.update()
        self.assertEqual(set(self.dest.iterdir()), files_before)
        self.assertIsNotNone(win.result)
        self.assertEqual(len(win.tree.get_children()), 2)
        self.assertTrue(win.filter_var.get())

        # Отказ от выбора папки сохраняет текущий просмотр.
        win.choose_buttons[0].invoke()
        self.root.update()
        self.assertIsNotNone(win.result)
        self.assertEqual(len(win.tree.get_children()), 2)

        # Смена пути сразу очищает старые данные, затем второй запуск заменяет первый.
        self.dialog.results.append(str(self.a2))
        win.choose_buttons[1].invoke()
        self.root.update()
        self.assertIsNone(win.result)
        self.assertEqual(win.tree.get_children(), ())
        self.assertFalse(win.filter_var.get())
        self.assertTrue(win.save_button.instate(["disabled"]))
        self.assertTrue(win.filter_check.instate(["disabled"]))
        self.assertEqual(win.start_button.cget("text"), "Проверить обе копии")
        self.assertEqual(win.start_button.instate(["!disabled"]), True)
        self.assertEqual(win.status_label.cget("text"), "Папки выбраны. Нажмите «Проверить обе копии».")

        win.start_button.invoke()
        self._wait_ready()
        self.assertEqual(totals(win.result), (3, 2, 10, 2, 0, 0))
        self.assertEqual(len(win.tree.get_children()), 3)
        second_values = [win.tree.item(iid, "values") for iid in win.tree.get_children()]
        self.assertEqual(second_values[0][0], "IMG_0002")
        self.assertEqual(second_values[1][0], "IMG_0003")
        conflict2 = next(r for r in win.result.rows if r.name == "IMG_0003").cells[0]
        conflict2_suffix = (
            f" · {report.format_mtime_short(conflict2.source_mtime_ns)} → "
            f"{report.format_mtime_short(conflict2.old_mtime_ns)}"
        )
        self.assertEqual(
            second_values[1][1],
            "RAW найден, старый путь занят" + conflict2_suffix,
        )
        win.tree.selection_set("row-1")
        win.tree.focus("row-1")
        win._on_tree_activate()
        self.root.update()
        second_detail = win.detail_text.get("1.0", "end")
        self.assertIn("original.CR3", second_detail)
        self.assertIn("По исходному пути другое содержимое", second_detail)
        self.assertIn("Время изменения (локальное)", second_detail)
        self.assertIn(report.format_mtime(conflict2.source_mtime_ns), second_detail)
        self.assertIn(report.format_mtime(conflict2.old_mtime_ns), second_detail)
        self.assertIn("→ по старому пути", second_detail)
        self.assertIn("10 из 12", win.summary_labels[0].cget("text"))
        self.assertNotIn("9 из 12", win.summary_labels[0].cget("text"))

    def test_cancel_double_start_and_close_wait_without_blocking(self):
        win = self.win
        self._choose_all(self.card, self.a, self.b)

        def slow(paths, stop, advance):
            advance(scan.BLOCK)
            while not stop.is_set():
                time.sleep(0.01)
            raise scan.Cancelled()

        with patch("app.verify", side_effect=slow):
            win.start_button.invoke()
            self.root.update()
            first_task = win.task
            self.assertIsNotNone(first_task)
            self.assertTrue(win.start_button.instate(["disabled"]))
            self.assertTrue(win.save_button.instate(["disabled"]))
            for button in win.choose_buttons:
                self.assertTrue(button.instate(["disabled"]))
            self.assertTrue(win.cancel_button.instate(["!disabled"]))
            self.assertEqual(win.status_label.cget("text"), "Идёт проверка…")
            self.assertTrue(win.progress_frame.winfo_ismapped())
            # Повторный старт игнорируется, поток остаётся тем же.
            win._on_start()
            win._shortcut_start()
            self.assertIs(win.task, first_task)
            self.assertEqual(win.start_button.instate(["disabled"]), True)

            win.cancel_button.invoke()
            self.root.update()
            self.assertTrue(first_task[1].is_set())
            self.assertEqual(win.status_label.cget("text"), "Остановка после текущей операции диска")
            self.assertEqual(win.progress_label.cget("text"), "Остановка…")
            self.assertIsNone(win.result)
            self.assertTrue(win.start_button.instate(["disabled"]))
            self.assertTrue(win.save_button.instate(["disabled"]))
            self.assertTrue(
                pump_window(self.root, lambda: win.task is None),
                "рабочий поток не завершился после отмены",
            )
            self.root.update()
            self.assertIn("Проверка отменена", win.status_label.cget("text"))
            self.assertFalse(win.progress_frame.winfo_ismapped())
            self.assertTrue(win.start_button.instate(["!disabled"]))
            self.assertTrue(win.save_button.instate(["disabled"]))
            self.assertEqual(win.tree.get_children(), ())

        # Закрытие во время проверки не блокирует цикл Tk и ждёт выхода потока.
        with patch("app.verify", side_effect=slow):
            win.start_button.invoke()
            self.root.update()
            second_task = win.task
            self.assertIsNotNone(second_task)
            win._on_close()
            self.assertTrue(win._closing)
            self.assertTrue(second_task[1].is_set())
            self.assertTrue(window_alive(self.root))
            self.assertEqual(win.status_label.cget("text"), "Остановка после текущей операции диска…")
            self.assertTrue(pump_window(self.root, lambda: not window_alive(self.root)))
            self.assertFalse(window_alive(self.root))

    def test_close_during_save_waits_without_blocking_tk(self):
        win = self.win
        self._choose_all(self.card, self.a, self.b)
        win.start_button.invoke()
        self._wait_ready()
        started = Event()
        release = Event()
        real_save = report.save_report

        def slow_save(folder, result, html):
            started.set()
            release.wait(5)
            return real_save(folder, result, html)

        with patch("report.save_report", side_effect=slow_save):
            self.dialog.results.append(str(self.dest))
            win.save_button.invoke()
            self.assertTrue(pump_window(self.root, started.is_set, timeout=5))
            self.root.update()
            self.assertIsNotNone(win.save_task)
            win._on_close()
            self.assertTrue(win._closing)
            self.assertTrue(window_alive(self.root))
            self.assertIn("Окно закроется после завершения записи", win.status_label.cget("text"))
            # Цикл Tk продолжает обрабатывать события, пока идёт запись.
            self.assertFalse(pump_window(self.root, lambda: False, timeout=0.15))
            self.assertTrue(window_alive(self.root))
            self.assertFalse((self.dest / "two-copies.html").exists())
            release.set()
            self.assertTrue(pump_window(self.root, lambda: not window_alive(self.root)))
            self.assertFalse(window_alive(self.root))
        self.assertTrue((self.dest / "two-copies.html").exists())

    def test_error_new_run_and_late_cancel_discards_queued_ready(self):
        win = self.win
        self._choose_all(self.card, self.base / "missing", self.b)
        self.assertTrue(win.start_button.instate(["!disabled"]))
        win.start_button.invoke()
        self.assertTrue(
            pump_window(
                self.root,
                lambda: win.task is None
                and win.result is None
                and "Ошибка доступа" in win.status_label.cget("text"),
            )
        )
        self.root.update()
        self.assertIsNone(win.result)
        self.assertEqual(win.headline_label.cget("text"), "Проверка не выполнена")
        self.assertIn("доступ", win.status_label.cget("text"))
        self.assertIn("подключение", win.status_label.cget("text"))
        self.assertEqual(win.tree.get_children(), ())
        self.assertTrue(win.save_button.instate(["disabled"]))
        self.assertTrue(win.start_button.instate(["!disabled"]))

        # Исправленный выбор позволяет повторить запуск без старых строк.
        self.dialog.results.append(str(self.a))
        win.choose_buttons[1].invoke()
        self.root.update()
        self.assertIn("Папки выбраны", win.status_label.cget("text"))
        win.start_button.invoke()
        queued_task = win.task
        self.assertIsNotNone(queued_task)
        queued_task[0].join(timeout=10)
        self.assertFalse(queued_task[0].is_alive())
        self.assertFalse(queued_task[3].empty())
        # Отмена приходит до опроса окна: готовый ответ в очереди не принимается.
        win._on_cancel()
        self.root.update()
        self.assertTrue(queued_task[1].is_set())
        self.assertEqual(win.status_label.cget("text"), "Остановка после текущей операции диска")
        self.assertTrue(pump_window(self.root, lambda: win.task is None))
        self.root.update()
        self.assertIsNone(win.result)
        self.assertEqual(win.tree.get_children(), ())
        self.assertTrue(win.save_button.instate(["disabled"]))
        self.assertIn("Проверка отменена", win.status_label.cget("text"))

    def test_save_errors_keep_view_and_retry_succeeds(self):
        win = self.win
        self._choose_all(self.card, self.a, self.b)
        win.start_button.invoke()
        self._wait_ready()
        rows = [win.tree.item(iid, "values") for iid in win.tree.get_children()]

        # Внутри проверяемого дерева сохранять нельзя.
        dup_before = set((self.a / "dup").iterdir())
        self.dialog.results.append(str(self.a / "dup"))
        win.save_button.invoke()
        self._wait_save()
        self.assertIn("вне трёх проверяемых папок", win.status_label.cget("text"))
        self.assertIn("Просмотр сохранён", win.status_label.cget("text"))
        self.assertIsNotNone(win.result)
        self.assertEqual([win.tree.item(iid, "values") for iid in win.tree.get_children()], rows)
        self.assertTrue(win.save_button.instate(["!disabled"]))
        self.assertEqual(set((self.a / "dup").iterdir()), dup_before)

        # Сбой записи (fsync) не трогает просмотр и не оставляет файлов.
        with patch("report.os.fsync", side_effect=OSError(errno.EIO, "fsync failed")):
            self.dialog.results.append(str(self.dest))
            win.save_button.invoke()
            self._wait_save()
        self.assertIn("Не удалось сохранить отчёт", win.status_label.cget("text"))
        self.assertIn("Просмотр сохранён", win.status_label.cget("text"))
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertIsNotNone(win.result)
        self.assertEqual(len(win.tree.get_children()), 3)
        self.assertTrue(win.save_button.instate(["!disabled"]))

        # Успешный повтор в другую папку.
        self.dialog.results.append(str(self.dest))
        win.save_button.invoke()
        self._wait_save()
        self.assertEqual(win.status_label.cget("text"), "Отчёт сохранён: two-copies.html")
        self.assertEqual((self.dest / "two-copies.html").exists(), True)
        self.assertEqual(totals(win.result), (3, 1, 9, 3, 0, 0))


    def test_oserror_role_uses_selected_string_paths(self):
        win = self.win
        self._choose_all(self.card, self.a, self.b)
        error = PermissionError(
            errno.EACCES, "нет доступа", str(self.a / "IMG_0001.CR3")
        )
        with patch("app.verify", side_effect=error):
            win.start_button.invoke()
            self.assertTrue(
                pump_window(
                    self.root,
                    lambda: win.task is None
                    and "Ошибка доступа" in win.status_label.cget("text"),
                )
            )
            self.root.update()
        self.assertIsNone(win.result)
        self.assertIn("Копия 1", win.status_label.cget("text"))
        self.assertIn("подключение", win.status_label.cget("text"))
        self.assertIn("доступ", win.status_label.cget("text"))
        self.assertNotIn("ко всем трём", win.status_label.cget("text"))
        self.assertTrue(win.start_button.instate(["!disabled"]))

    def test_thread_start_failures_unlock_controls(self):
        win = self.win
        self._choose_all(self.card, self.a, self.b)
        with patch("app.start_check", side_effect=RuntimeError("поток не создан")):
            win.start_button.invoke()
            self.root.update()
        self.assertIsNone(win.task)
        self.assertIsNone(win.result)
        self.assertIn("Не удалось выполнить проверку", win.status_label.cget("text"))
        self.assertTrue(win.start_button.instate(["!disabled"]))
        for button in win.choose_buttons:
            self.assertTrue(button.instate(["!disabled"]))
        self.assertTrue(win.save_button.instate(["disabled"]))
        self.assertFalse(win.progress_frame.winfo_ismapped())

        win.start_button.invoke()
        self._wait_ready()
        with patch("app.start_save", side_effect=RuntimeError("поток не создан")):
            self.dialog.results.append(str(self.dest))
            win.save_button.invoke()
            self.root.update()
        self.assertIsNone(win.save_task)
        self.assertIn("Не удалось сохранить отчёт", win.status_label.cget("text"))
        self.assertIn("Просмотр сохранён", win.status_label.cget("text"))
        self.assertIsNotNone(win.result)
        self.assertEqual(len(win.tree.get_children()), 3)
        self.assertTrue(win.save_button.instate(["!disabled"]))
        self.assertTrue(win.start_button.instate(["!disabled"]))
        for button in win.choose_buttons:
            self.assertTrue(button.instate(["!disabled"]))


if __name__ == "__main__":
    unittest.main()
