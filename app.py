"""Окно «Две копии», фоновые операции и опрос их состояния.

Tk импортируется только в ``main``. Импорт модуля не создаёт окно, потоки
или файлы, поэтому рабочие функции можно проверять без дисплея.
"""

import os
from pathlib import Path
from queue import Empty, Full, Queue, SimpleQueue
from threading import Event, Thread
from time import monotonic

import report
from compare import verify
from scan import Cancelled, Changed

POLL_MS = 75
CHUNK_SIZE = 100


def worker(paths, stop, progress, done):
    total = 0
    last = 0.0

    def advance(n):
        nonlocal total, last
        total += n
        now = monotonic()
        if now - last >= 0.1:
            last = now
            try:
                progress.put_nowait(total)
            except Full:
                pass

    try:
        answer = ("ready", verify(paths, stop, advance))
    except Cancelled:
        answer = ("cancelled", None)
    except Changed:
        answer = ("changed", None)
    except (ValueError, OSError) as exc:
        answer = ("error", exc)
    except Exception:
        answer = ("unexpected", None)
    done.put(answer)


def start_check(paths):
    stop = Event()
    progress = Queue(maxsize=1)
    done = SimpleQueue()
    thread = Thread(target=worker, args=(tuple(paths), stop, progress, done))
    thread.start()
    return thread, stop, progress, done


def finish_check(thread, stop, done):
    if thread.is_alive():
        return None
    if stop.is_set():
        return ("cancelled", None)
    try:
        return done.get_nowait()
    except Empty:
        return ("unexpected", None)


def save_worker(folder, result, done):
    try:
        html = report.render_html(result)
        target = report.save_report(folder, result, html)
        answer = ("saved", target)
    except ValueError as exc:
        answer = ("invalid", exc)
    except OSError as exc:
        answer = ("oserror", exc)
    except Exception:
        answer = ("unexpected", None)
    done.put(answer)


def start_save(folder, result):
    done = SimpleQueue()
    thread = Thread(target=save_worker, args=(str(folder), result, done))
    thread.start()
    return thread, done


def finish_save(thread, done):
    if thread.is_alive():
        return None
    try:
        return done.get_nowait()
    except Empty:
        return ("unexpected", None)


def format_mib(total_bytes):
    return f"{total_bytes / (1024 * 1024):.1f} МиБ"


def can_start(paths, checking, saving, closing):
    return (
        not checking
        and not saving
        and not closing
        and len(paths) == 3
        and all(bool(str(value).strip()) for value in paths)
    )


def can_save(has_result, checking, saving, closing):
    return bool(has_result) and not checking and not saving and not closing


def _as_path(value):
    try:
        return value if isinstance(value, Path) else Path(os.fsdecode(value))
    except (TypeError, ValueError):
        return None


def role_for_error(exc, roots):
    """Определить роль по exc.filename, не обращаясь повторно к деревьям."""
    filename = getattr(exc, "filename", None)
    if filename is None:
        filename = getattr(exc, "filename2", None)
    if filename is None:
        return None
    path = _as_path(filename)
    if path is None or not path.is_absolute():
        return None
    for index, root in enumerate(roots):
        root_path = _as_path(root)
        if root_path is None or not root_path.is_absolute():
            continue
        try:
            if path == root_path or root_path in path.parents:
                return index
        except (TypeError, ValueError):
            continue
    return None


def _error_detail(exc):
    text = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
    return str(text)


def check_error_text(kind, exc, roots):
    if kind == "changed":
        return (
            "Во время проверки файлы изменились. "
            "Дождитесь окончания копирования и повторите"
        )
    if kind == "unexpected":
        return "Проверку завершить не удалось. Результат сброшен"
    if kind == "cancelled":
        return "Проверка отменена."
    if isinstance(exc, OSError):
        role = role_for_error(exc, roots)
        detail = _error_detail(exc)
        if role is not None:
            role_name = report.ROLES[role] if role < len(report.ROLES) else f"роль {role + 1}"
            return (
                f"Ошибка доступа к папке «{role_name}»: {detail}. "
                "Проверьте подключение носителя и доступ к папке, затем повторите проверку."
            )
        return (
            f"Ошибка доступа: {detail}. Проверьте подключение и доступ ко всем трём "
            "выбранным папкам, затем повторите проверку."
        )
    if isinstance(exc, ValueError):
        text = str(exc).strip() or "Некорректные параметры проверки"
        return f"{text}. Исправьте выбор папок и повторите проверку."
    detail = _error_detail(exc) if exc is not None else "неизвестная ошибка"
    return f"Не удалось выполнить проверку: {detail}. Повторите попытку."


def save_error_text(exc, roots):
    if isinstance(exc, ValueError):
        text = str(exc).strip() or "Папка для отчёта не подходит"
        return f"{text}. Просмотр сохранён."
    if isinstance(exc, OSError):
        role = role_for_error(exc, roots)
        detail = _error_detail(exc)
        where = ""
        if role is not None and role < len(report.ROLES):
            where = f" (проверка папки «{report.ROLES[role]}»)"
        return (
            f"Не удалось сохранить отчёт{where}: {detail}. Просмотр сохранён. "
            "Проверьте подключение накопителей и доступ к папке для отчёта, "
            "затем повторите сохранение."
        )
    return (
        "Не удалось сохранить отчёт. Просмотр сохранён. "
        "Повторите сохранение в другую папку."
    )


class TwoCopiesWindow:
    """Главное окно. Все обращения к Tk выполняются только из главного потока."""

    def __init__(self, root, tk, ttk, filedialog, tkfont):
        self.root = root
        self.tk = tk
        self.ttk = ttk
        self.filedialog = filedialog
        self.tkfont = tkfont

        self.path_vars = [tk.StringVar(master=root, value="") for _ in range(3)]
        self.filter_var = tk.BooleanVar(master=root, value=False)
        self.result = None
        self.task = None  # (thread, stop, progress, done)
        self.save_task = None  # (thread, done)
        self._closing = False
        self._ever_ready = False
        self._poll_after_id = None
        self._chunk_after_id = None
        self._chunk_generation = 0
        self._chunk_pos = 0
        self._render_rows = ()
        self._row_by_iid = {}
        self._select_first_pending = False
        self._last_wrap = 0
        self._last_tree_width = 0
        self._wrap_labels = []

        self._setup_styles()
        self._build_ui()
        self._bind_keys()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._update_controls()

    # ---------- построение окна ----------

    def _derive_font(self, base, delta=0, weight=None):
        font = base.copy()
        size = int(base.cget("size"))
        if delta:
            if size > 0:
                new_size = max(6, size + delta)
            else:
                new_size = min(-6, size - delta)
            font.configure(size=new_size)
        if weight is not None:
            font.configure(weight=weight)
        return font

    def _setup_styles(self):
        root = self.root
        ttk = self.ttk
        tkfont = self.tkfont
        style = ttk.Style(root)
        if os.name == "nt":
            for theme in ("vista", "winnative", "clam"):
                if theme in style.theme_names():
                    try:
                        style.theme_use(theme)
                    except self.tk.TclError:
                        pass
                    break
        base = tkfont.nametofont("TkDefaultFont")
        self.fonts = {
            "body": base,
            "title": self._derive_font(base, 8, "bold"),
            "heading": self._derive_font(base, 1, "bold"),
            "headline": self._derive_font(base, 2, "bold"),
            "small": self._derive_font(base, -1),
        }
        style.configure("Title.TLabel", font=self.fonts["title"])
        style.configure("Subtitle.TLabel", font=self.fonts["body"])
        style.configure("Section.TLabel", font=self.fonts["heading"])
        style.configure("Headline.TLabel", font=self.fonts["headline"])
        style.configure("Small.TLabel", font=self.fonts["small"])
        style.configure("Warning.TLabel", font=self.fonts["body"], padding=(8, 6))
        style.configure("TButton", padding=(8, 4))
        try:
            row_height = base.metrics("linespace") + max(8, base.metrics("linespace") // 2)
        except Exception:
            row_height = 28
        style.configure("Treeview", font=base, rowheight=row_height)
        style.configure("Treeview.Heading", font=self.fonts["heading"])
        style.map(
            "Treeview",
            background=[("selected", "#0b5cad")],
            foreground=[("selected", "#ffffff")],
        )
        try:
            style.map("TEntry", fieldbackground=[("readonly", "#f4f6f9")])
        except Exception:
            pass

    def _build_ui(self):
        root = self.root
        tk = self.tk
        ttk = self.ttk
        body = self.fonts["body"]

        root.title("Две копии")
        try:
            screen_w = root.winfo_screenwidth()
            screen_h = root.winfo_screenheight()
            try:
                scaling = float(root.tk.call("tk", "scaling"))
            except Exception:
                scaling = 96.0 / 72.0
            # Tk scaling 1.333 соответствует 100 %; при 150 % окно и шрифты
            # должны занимать больше физических пикселей.
            factor = max(1.0, min(2.0, scaling / (96.0 / 72.0)))
            desired_w = int(1180 * factor)
            desired_h = int(800 * factor)
            width = min(desired_w, max(820, screen_w - 60))
            height = min(desired_h, max(640, screen_h - 100))
            x = max(0, (screen_w - width) // 2)
            y = max(0, (screen_h - height) // 2)
            root.geometry(f"{width}x{height}+{x}+{y}")
            min_factor = min(factor, 1.5)
            min_w = min(int(720 * min_factor), max(700, screen_w - 40))
            min_h = min(int(540 * min_factor), max(520, screen_h - 80))
            root.minsize(min_w, min_h)
        except Exception:
            root.geometry("1120x780")
            root.minsize(720, 540)
        root.rowconfigure(0, weight=1)
        root.columnconfigure(0, weight=1)

        main = ttk.Frame(root, padding=(14, 10, 14, 10))
        main.grid(row=0, column=0, sticky="nsew")
        main.columnconfigure(0, weight=1)
        wrap = 900

        row = 0
        title = ttk.Label(main, text="Две копии", style="Title.TLabel")
        title.grid(row=row, column=0, sticky="w")
        row += 1
        subtitle = ttk.Label(
            main,
            text="Сравниваем CR3 и JPEG с двумя папками по содержимому.",
            style="Subtitle.TLabel",
            justify="left",
            anchor="w",
        )
        subtitle.grid(row=row, column=0, sticky="ew", pady=(0, 6))
        row += 1

        folders = ttk.Frame(main)
        folders.grid(row=row, column=0, sticky="ew", pady=(0, 4))
        folders.columnconfigure(1, weight=1)
        self.choose_buttons = []
        button_texts = ("Выбрать источник…", "Выбрать копию 1…", "Выбрать копию 2…")
        for index, (role, button_text) in enumerate(zip(report.ROLES, button_texts)):
            ttk.Label(folders, text=role, width=9).grid(
                row=index, column=0, sticky="w", padx=(0, 8), pady=2
            )
            entry = ttk.Entry(
                folders,
                textvariable=self.path_vars[index],
                state="readonly",
                takefocus=True,
            )
            entry.grid(row=index, column=1, sticky="ew", padx=(0, 8), pady=2)
            button = ttk.Button(
                folders,
                text=button_text,
                command=lambda i=index: self._on_choose(i),
                takefocus=True,
            )
            button.grid(row=index, column=2, sticky="e", pady=2)
            self._bind_enter(button)
            self.choose_buttons.append(button)
        row += 1

        scope_label = ttk.Label(
            main,
            text=report.SCOPE_LIMITATION,
            style="Small.TLabel",
            wraplength=wrap,
            justify="left",
            anchor="w",
        )
        scope_label.grid(row=row, column=0, sticky="ew", pady=(0, 6))
        self._wrap_labels.append(scope_label)
        row += 1

        actions = ttk.Frame(main)
        actions.grid(row=row, column=0, sticky="ew", pady=(0, 4))
        actions.columnconfigure(2, weight=1)
        self.start_button = ttk.Button(
            actions,
            text="Проверить обе копии",
            command=self._on_start,
            takefocus=True,
        )
        self.start_button.grid(row=0, column=0, sticky="w", padx=(0, 8))
        self._bind_enter(self.start_button)
        self.save_button = ttk.Button(
            actions,
            text="Сохранить HTML…",
            command=self._on_save,
            takefocus=True,
        )
        self.save_button.grid(row=0, column=1, sticky="w")
        self._bind_enter(self.save_button)
        row += 1

        hint_label = ttk.Label(
            main,
            text=(
                f"{report.REPORT_WARNING}. Клавиатура: Tab — переход, Enter — подробности кадра "
                "или нажатие кнопки, F5 или Ctrl+Enter — проверка, Esc — отмена, "
                "Ctrl+S — сохранить, Alt+1/2/3 — выбрать папку."
            ),
            style="Small.TLabel",
            wraplength=wrap,
            justify="left",
            anchor="w",
        )
        hint_label.grid(row=row, column=0, sticky="ew", pady=(0, 4))
        self._wrap_labels.append(hint_label)
        row += 1

        filter_frame = ttk.Frame(main)
        filter_frame.grid(row=row, column=0, sticky="ew", pady=(0, 4))
        filter_frame.columnconfigure(1, weight=1)
        self.filter_check = ttk.Checkbutton(
            filter_frame,
            text="Только с замечаниями",
            variable=self.filter_var,
            command=self._on_filter_changed,
            takefocus=True,
        )
        self.filter_check.grid(row=0, column=0, sticky="w", padx=(0, 12))
        self._bind_enter(self.filter_check)
        self.visible_label = ttk.Label(
            filter_frame,
            text="",
            style="Small.TLabel",
            anchor="e",
            justify="right",
        )
        self.visible_label.grid(row=0, column=1, sticky="e")
        row += 1

        summary = ttk.Frame(main)
        summary.grid(row=row, column=0, sticky="ew", pady=(0, 4))
        summary.columnconfigure(0, weight=1)
        self.headline_label = ttk.Label(
            summary,
            text="",
            style="Headline.TLabel",
            wraplength=wrap,
            justify="left",
            anchor="w",
        )
        self.headline_label.grid(row=0, column=0, sticky="w", padx=(0, 12))
        self.time_label = ttk.Label(
            summary,
            text="",
            style="Small.TLabel",
            anchor="e",
            justify="right",
        )
        self.time_label.grid(row=0, column=1, sticky="e")
        self.summary_labels = []
        for line_index in range(3):
            label = ttk.Label(
                summary,
                text="",
                wraplength=wrap,
                justify="left",
                anchor="w",
            )
            label.grid(row=line_index + 1, column=0, columnspan=2, sticky="ew")
            self.summary_labels.append(label)
            self._wrap_labels.append(label)
        self._wrap_labels.extend([self.headline_label, subtitle])
        row += 1

        self.status_label = ttk.Label(
            main,
            text="Выберите три папки и нажмите «Проверить обе копии».",
            wraplength=wrap,
            justify="left",
            anchor="w",
        )
        self.status_label.grid(row=row, column=0, sticky="ew", pady=(0, 4))
        self._wrap_labels.append(self.status_label)
        row += 1

        self.progress_frame = ttk.Frame(main)
        self.progress_frame.grid(row=row, column=0, sticky="ew", pady=(0, 4))
        self.progress_frame.columnconfigure(1, weight=1)
        self.progressbar = ttk.Progressbar(
            self.progress_frame,
            mode="indeterminate",
            length=180,
            takefocus=False,
        )
        self.progressbar.grid(row=0, column=0, sticky="w", padx=(0, 10))
        self.progress_label = ttk.Label(self.progress_frame, text="Прочитано: 0.0 МиБ")
        self.progress_label.grid(row=0, column=1, sticky="w", padx=(0, 10))
        self.cancel_button = ttk.Button(
            self.progress_frame,
            text="Отменить",
            command=self._on_cancel,
            takefocus=True,
        )
        self.cancel_button.grid(row=0, column=2, sticky="e")
        self._bind_enter(self.cancel_button)
        self.progress_frame.grid_remove()
        row += 1

        table_row = row
        self.table_frame = ttk.Frame(main)
        self.table_frame.grid(row=table_row, column=0, sticky="nsew", pady=(0, 6))
        self.table_frame.rowconfigure(0, weight=1)
        self.table_frame.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            self.table_frame,
            columns=("frame", "copy1", "copy2"),
            show="headings",
            selectmode="browse",
            height=9,
            takefocus=True,
        )
        self.tree.heading("frame", text="Кадр", anchor="w")
        self.tree.heading("copy1", text="Копия 1", anchor="w")
        self.tree.heading("copy2", text="Копия 2", anchor="w")
        for column, width, minimum in (
            ("frame", 250, 110),
            ("copy1", 390, 150),
            ("copy2", 390, 150),
        ):
            self.tree.column(column, width=width, minwidth=minimum, anchor="w", stretch=True)
        tree_scroll = ttk.Scrollbar(
            self.table_frame, orient="vertical", command=self.tree.yview
        )
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        tree_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<Return>", self._on_tree_activate)
        self.tree.bind("<KP_Enter>", self._on_tree_activate)
        self.tree.bind("<Double-1>", self._on_tree_activate)
        self.tree.bind("<Configure>", self._on_tree_configure)
        row += 1

        lower = ttk.Panedwindow(main, orient="horizontal")
        lower.grid(row=row, column=0, sticky="nsew")
        self.lower = lower
        details_frame = ttk.Frame(lower, padding=(0, 0, 6, 0))
        issues_frame = ttk.Frame(lower, padding=(6, 0, 0, 0))
        for frame in (details_frame, issues_frame):
            frame.rowconfigure(1, weight=1)
            frame.columnconfigure(0, weight=1)
        ttk.Label(
            details_frame, text="Подробности выбранного кадра", style="Section.TLabel"
        ).grid(row=0, column=0, sticky="w", pady=(0, 2))
        self.detail_text = self._make_text_widget(details_frame, height=8)
        self.detail_text.grid(row=1, column=0, sticky="nsew")
        detail_scroll = ttk.Scrollbar(
            details_frame, orient="vertical", command=self.detail_text.yview
        )
        self.detail_text.configure(yscrollcommand=detail_scroll.set)
        detail_scroll.grid(row=1, column=1, sticky="ns")

        ttk.Label(
            issues_frame,
            text="Ошибки обхода и пропуски по ролям",
            style="Section.TLabel",
        ).grid(row=0, column=0, sticky="w", pady=(0, 2))
        self.issues_text = self._make_text_widget(issues_frame, height=8)
        self.issues_text.grid(row=1, column=0, sticky="nsew")
        issue_scroll = ttk.Scrollbar(
            issues_frame, orient="vertical", command=self.issues_text.yview
        )
        self.issues_text.configure(yscrollcommand=issue_scroll.set)
        issue_scroll.grid(row=1, column=1, sticky="ns")

        lower.add(details_frame, weight=3)
        lower.add(issues_frame, weight=2)
        main.rowconfigure(table_row, weight=3)
        main.rowconfigure(row, weight=2)
        row += 1

        self.media_label = ttk.Label(
            main,
            text=report.MEDIA_WARNING,
            style="Warning.TLabel",
            wraplength=wrap,
            justify="left",
            anchor="w",
        )
        self.media_label.grid(row=row, column=0, sticky="ew", pady=(6, 0))
        self._wrap_labels.append(self.media_label)

        for widget in (self.detail_text, self.issues_text):
            widget.configure(state="disabled")
        self._set_readonly_text(self.detail_text, "Выберите кадр в таблице, чтобы увидеть подробности.")
        self._set_readonly_text(
            self.issues_text, "Ошибки обхода и пропуски появятся после проверки."
        )

        root.bind("<Configure>", self._on_root_configure, add="+")

    def _make_text_widget(self, parent, height):
        return self.tk.Text(
            parent,
            wrap="word",
            height=height,
            width=36,
            font=self.fonts["body"],
            padx=8,
            pady=6,
            borderwidth=1,
            relief="solid",
            highlightthickness=1,
            highlightbackground="#8b95a5",
            highlightcolor="#0b5cad",
            takefocus=True,
        )

    def _bind_enter(self, widget):
        widget.bind("<Return>", self._activate_on_enter)
        widget.bind("<KP_Enter>", self._activate_on_enter)

    def _activate_on_enter(self, event):
        event.widget.invoke()
        return "break"

    def _bind_keys(self):
        self.root.bind("<Control-Return>", self._shortcut_start)
        self.root.bind("<Control-KP_Enter>", self._shortcut_start)
        self.root.bind("<F5>", self._shortcut_start)
        self.root.bind("<Control-s>", self._shortcut_save)
        self.root.bind("<Control-S>", self._shortcut_save)
        self.root.bind("<Escape>", self._shortcut_cancel)
        for index in range(3):
            self.root.bind(
                f"<Alt-Key-{index + 1}>",
                lambda event, i=index: self._shortcut_choose(i),
            )

    # ---------- отображение и опрос ----------

    def _on_root_configure(self, event):
        if event.widget is not self.root:
            return
        width = max(360, int(event.width) - 48)
        if abs(width - self._last_wrap) < 4:
            return
        self._last_wrap = width
        for label in self._wrap_labels:
            label.configure(wraplength=width)

    def _on_tree_configure(self, event):
        width = int(event.width)
        if width < 200 or abs(width - self._last_tree_width) < 8:
            return
        self._last_tree_width = width
        frame_width = max(110, int(width * 0.24))
        copy_width = max(150, (width - frame_width - 4) // 2)
        self.tree.column("frame", width=frame_width)
        self.tree.column("copy1", width=copy_width)
        self.tree.column("copy2", width=copy_width)

    def _paths(self):
        return tuple(self.path_vars[index].get() for index in range(3))

    def _is_checking(self):
        return self.task is not None

    def _is_saving(self):
        return self.save_task is not None

    def _busy(self):
        return self._is_checking() or self._is_saving() or self._closing

    def _update_controls(self):
        busy = self._busy()
        folder_state = ["disabled"] if busy else ["!disabled"]
        for button in self.choose_buttons:
            button.state(folder_state)
        start_allowed = can_start(
            self._paths(), self._is_checking(), self._is_saving(), self._closing
        )
        self.start_button.state(["!disabled"] if start_allowed else ["disabled"])
        self.start_button.configure(
            text="Проверить заново" if self._ever_ready else "Проверить обе копии"
        )
        save_allowed = can_save(
            self.result is not None,
            self._is_checking(),
            self._is_saving(),
            self._closing,
        )
        self.save_button.state(["!disabled"] if save_allowed else ["disabled"])
        filter_state = ["!disabled"] if (self.result is not None and not busy) else ["disabled"]
        self.filter_check.state(filter_state)

    def _set_readonly_text(self, widget, text):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")
        widget.yview_moveto(0)

    def _set_detail_placeholder(self, text):
        self._set_readonly_text(self.detail_text, text)

    def _fill_issues(self, result):
        if result is None:
            self._set_readonly_text(
                self.issues_text, "Ошибки обхода и пропуски появятся после проверки."
            )
        else:
            self._set_readonly_text(self.issues_text, "\n".join(report.issue_lines(result)))

    def _cancel_chunk(self):
        self._chunk_generation += 1
        if self._chunk_after_id is not None:
            try:
                self.root.after_cancel(self._chunk_after_id)
            except Exception:
                pass
            self._chunk_after_id = None
        self._render_rows = ()
        self._chunk_pos = 0
        self._select_first_pending = False

    def _clear_result_data(self):
        """Убрать старый результат и всё, что с ним связано, из окна."""
        self._cancel_chunk()
        self.result = None
        self._row_by_iid.clear()
        try:
            children = self.tree.get_children()
            if children:
                self.tree.delete(*children)
        except Exception:
            pass
        self.filter_var.set(False)
        self.headline_label.configure(text="")
        self.time_label.configure(text="")
        for label in self.summary_labels:
            label.configure(text="")
        self.visible_label.configure(text="")
        self.media_label.configure(text=report.MEDIA_WARNING)
        self._set_detail_placeholder("Выберите кадр в таблице, чтобы увидеть подробности.")
        self._fill_issues(None)

    def _show_result(self, result):
        self.headline_label.configure(text=report.headline(result))
        for label, line in zip(self.summary_labels, report.summary_lines(result)):
            label.configure(text=line)
        self.time_label.configure(text=f"Время завершения: {result.finished}")
        self.media_label.configure(text=report.MEDIA_WARNING)
        note = report.device_note(result.devices)
        if note:
            self.media_label.configure(text=f"{report.MEDIA_WARNING}\n{note}")
        self._fill_issues(result)
        self._render_table()

    def _render_table(self):
        self._cancel_chunk()
        self._row_by_iid.clear()
        children = self.tree.get_children()
        if children:
            self.tree.delete(*children)
        self.result_rows = ()
        if self.result is None:
            self.visible_label.configure(text="")
            self._set_detail_placeholder("Выберите кадр в таблице, чтобы увидеть подробности.")
            return
        self._render_rows = report.filtered_rows(self.result, bool(self.filter_var.get()))
        total = len(self.result.rows)
        if not self._render_rows:
            if total == 0:
                text = report.empty_table_message(self.result)
            elif self.filter_var.get():
                text = "Среди кадров нет строк с замечаниями."
            else:
                text = "Подходящих кадров нет."
            self._set_detail_placeholder(text)
            self.visible_label.configure(
                text=f"Показано 0 из {total} кадров"
                + (" (только с замечаниями)" if self.filter_var.get() else "")
            )
            return
        self._chunk_generation += 1
        generation = self._chunk_generation
        self._chunk_pos = 0
        self._select_first_pending = True
        self._insert_chunk(generation)

    def _update_visible_count(self, shown, done):
        if self.result is None:
            return
        total = len(self.result.rows)
        matched = len(self._render_rows)
        if self.filter_var.get():
            if done:
                text = f"Показано {matched} из {total} кадров (только с замечаниями)"
            else:
                text = f"Загрузка строк: {shown} из {total} кадров (подходит {matched})"
        else:
            if done:
                text = f"Показано {shown} из {total} кадров"
            else:
                text = f"Загрузка строк: {shown} из {total} кадров"
        self.visible_label.configure(text=text)

    def _insert_chunk(self, generation):
        self._chunk_after_id = None
        if generation != self._chunk_generation or self.result is None:
            return
        rows = self._render_rows
        begin = self._chunk_pos
        end = min(begin + CHUNK_SIZE, len(rows))
        for position in range(begin, end):
            row = rows[position]
            iid = f"row-{position}"
            self.tree.insert(
                "",
                "end",
                iid=iid,
                values=(
                    report.visible(row.name),
                    report.row_summary(row, 0),
                    report.row_summary(row, 1),
                ),
            )
            self._row_by_iid[iid] = row
        self._chunk_pos = end
        done = end >= len(rows)
        self._update_visible_count(end, done)
        if not done:
            self._chunk_after_id = self.root.after_idle(
                lambda gen=generation: self._insert_chunk(gen)
            )
            return
        if self._select_first_pending:
            self._select_first_pending = False
            first = self.tree.get_children()
            if first:
                self.tree.selection_set(first[0])
                self.tree.focus(first[0])
                self._show_selected()

    def _on_tree_select(self, event=None):
        if self.tree.selection():
            self._select_first_pending = False
        self._show_selected()

    def _on_tree_activate(self, event=None):
        self._show_selected()
        return "break"

    def _show_selected(self):
        if self.result is None:
            return
        selection = self.tree.selection()
        if not selection:
            return
        row = self._row_by_iid.get(selection[0])
        if row is None:
            return
        self._set_readonly_text(self.detail_text, "\n".join(report.detail_lines(row, self.result)))

    # ---------- выбор папок ----------

    def _on_choose(self, index):
        if self._busy():
            return
        title = f"Выберите папку: {report.ROLES[index]}"
        options = {"parent": self.root, "mustexist": True, "title": title}
        current = self.path_vars[index].get()
        if current:
            try:
                if Path(current).is_dir():
                    options["initialdir"] = current
            except OSError:
                pass
        chosen = self.filedialog.askdirectory(**options)
        if not chosen:
            return
        if chosen == current:
            return
        self.path_vars[index].set(chosen)
        self._clear_result_data()
        self._ever_ready = False
        self.headline_label.configure(text="")
        if all(value.strip() for value in self._paths()):
            self.status_label.configure(
                text="Папки выбраны. Нажмите «Проверить обе копии»."
            )
        else:
            self.status_label.configure(
                text="Выберите три папки и нажмите «Проверить обе копии»."
            )
        self._update_controls()

    # ---------- проверка ----------

    def _on_start(self):
        paths = self._paths()
        if not can_start(paths, self._is_checking(), self._is_saving(), self._closing):
            return
        self._clear_result_data()
        self.status_label.configure(text="Идёт проверка…")
        self.time_label.configure(text="")
        self.headline_label.configure(text="")
        self.progress_label.configure(text="Прочитано: 0.0 МиБ")
        self.cancel_button.state(["!disabled"])
        self.progress_frame.grid()
        self.progressbar.start(12)
        try:
            thread, stop, progress, done = start_check(paths)
        except Exception as exc:
            self.progressbar.stop()
            self.progress_frame.grid_remove()
            self.headline_label.configure(text="Проверка не выполнена")
            self.status_label.configure(text=check_error_text("error", exc, paths))
            self._update_controls()
            self._focus_if_possible(self.start_button)
            return
        self.task = (thread, stop, progress, done)
        self._update_controls()
        self._focus_if_possible(self.cancel_button)
        self._schedule_poll()

    def _drain_progress(self):
        if self.task is None or self.task[1].is_set():
            return
        progress = self.task[2]
        latest = None
        while True:
            try:
                latest = progress.get_nowait()
            except Empty:
                break
        if latest is not None:
            self.progress_label.configure(text=f"Прочитано: {format_mib(latest)}")

    def _handle_check_answer(self, answer):
        kind, payload = answer
        self.progressbar.stop()
        self.progress_frame.grid_remove()
        if kind == "ready":
            self.result = payload
            self._ever_ready = True
            self._show_result(payload)
            self.status_label.configure(text="Проверка завершена.")
            self._update_controls()
            self._focus_if_possible(self.tree)
            return
        self._clear_result_data()
        if kind == "cancelled":
            self.status_label.configure(
                text="Проверка отменена. Можно запустить её заново."
            )
        elif kind == "changed":
            self.headline_label.configure(text="Проверка не выполнена")
            self.status_label.configure(
                text=check_error_text("changed", None, self._paths())
            )
        elif kind == "error":
            self.headline_label.configure(text="Проверка не выполнена")
            self.status_label.configure(
                text=check_error_text("error", payload, self._paths())
            )
        else:
            self.headline_label.configure(text="Проверка не выполнена")
            self.status_label.configure(
                text=check_error_text("unexpected", None, self._paths())
            )
        self._update_controls()
        self._focus_if_possible(self.start_button)

    def _on_cancel(self):
        if self.task is None or self._closing:
            return
        thread, stop, progress, done = self.task
        if stop.is_set():
            return
        stop.set()
        self._clear_result_data()
        self.progressbar.stop()
        self.progress_label.configure(text="Остановка…")
        self.cancel_button.state(["disabled"])
        self.status_label.configure(text="Остановка после текущей операции диска")
        self._update_controls()

    def _schedule_poll(self):
        if self._poll_after_id is None:
            self._poll_after_id = self.root.after(POLL_MS, self._poll)

    def _poll(self):
        self._poll_after_id = None
        if self._closing:
            self._poll_closing()
            return
        if self.task is not None:
            self._drain_progress()
            thread, stop, progress, done = self.task
            answer = finish_check(thread, stop, done)
            if answer is None:
                self._schedule_poll()
                return
            self.task = None
            self._handle_check_answer(answer)
        if self.save_task is not None:
            thread, done = self.save_task
            answer = finish_save(thread, done)
            if answer is None:
                self._schedule_poll()
                return
            self.save_task = None
            self._handle_save_answer(answer)
        if self.task is not None or self.save_task is not None:
            self._schedule_poll()

    def _poll_closing(self):
        if self.task is not None:
            thread, stop, progress, done = self.task
            answer = finish_check(thread, stop, done)
            if answer is None:
                self._schedule_poll()
                return
            self.task = None
        if self.save_task is not None:
            thread, done = self.save_task
            answer = finish_save(thread, done)
            if answer is None:
                self._schedule_poll()
                return
            self.save_task = None
        self._destroy()

    # ---------- сохранение ----------

    def _on_save(self):
        if not can_save(
            self.result is not None,
            self._is_checking(),
            self._is_saving(),
            self._closing,
        ):
            return
        result = self.result
        chosen = self.filedialog.askdirectory(
            parent=self.root,
            mustexist=True,
            title="Выберите папку для отчёта",
        )
        if not chosen:
            return
        self._begin_save(result, chosen)

    def _begin_save(self, result, folder):
        self.status_label.configure(text="Сохранение отчёта…")
        try:
            thread, done = start_save(folder, result)
        except Exception as exc:
            self.status_label.configure(text=save_error_text(exc, result.roots))
            self._update_controls()
            self._focus_if_possible(self.save_button)
            return
        self.save_task = (thread, done)
        self._update_controls()
        self._schedule_poll()

    def _handle_save_answer(self, answer):
        kind, payload = answer
        if kind == "saved":
            self.status_label.configure(text=f"Отчёт сохранён: {payload.name}")
        elif kind == "invalid":
            self.status_label.configure(text=save_error_text(payload, self._current_roots()))
        elif kind == "oserror":
            self.status_label.configure(text=save_error_text(payload, self._current_roots()))
        else:
            self.status_label.configure(text=save_error_text(None, self._current_roots()))
        self._update_controls()
        self._focus_if_possible(self.save_button)

    def _current_roots(self):
        if self.result is not None:
            return self.result.roots
        return ()

    # ---------- фильтр ----------

    def _on_filter_changed(self):
        if self.result is None or self._busy():
            if self.result is None:
                self.filter_var.set(False)
            return
        self._render_table()
        self._focus_if_possible(self.tree)

    # ---------- клавиатура ----------

    def _shortcut_start(self, event=None):
        if can_start(self._paths(), self._is_checking(), self._is_saving(), self._closing):
            self._on_start()
        return "break"

    def _shortcut_save(self, event=None):
        if can_save(
            self.result is not None,
            self._is_checking(),
            self._is_saving(),
            self._closing,
        ):
            self._on_save()
        return "break"

    def _shortcut_cancel(self, event=None):
        if self.task is not None and not self._closing:
            self._on_cancel()
        return "break"

    def _shortcut_choose(self, index, event=None):
        if not self._busy():
            self._on_choose(index)
        return "break"

    def _focus_if_possible(self, widget):
        try:
            if widget.winfo_exists() and widget.instate(["!disabled"]):
                widget.focus_set()
        except Exception:
            pass

    # ---------- закрытие ----------

    def _on_close(self):
        if self._closing:
            return
        self._closing = True
        self._cancel_chunk()
        for button in self.choose_buttons:
            button.state(["disabled"])
        self.start_button.state(["disabled"])
        self.save_button.state(["disabled"])
        self.filter_check.state(["disabled"])
        self.cancel_button.state(["disabled"])
        if self.task is not None:
            self.task[1].set()
            self.status_label.configure(text="Остановка после текущей операции диска…")
            self._schedule_poll()
        elif self.save_task is not None:
            self.status_label.configure(
                text="Сохранение отчёта… Окно закроется после завершения записи."
            )
            self._schedule_poll()
        else:
            self._destroy()

    def _destroy(self):
        self._cancel_chunk()
        try:
            self.root.destroy()
        except Exception:
            pass


def main():
    import tkinter as tk
    from tkinter import filedialog, font as tkfont, ttk

    root = tk.Tk()
    TwoCopiesWindow(root, tk, ttk, filedialog, tkfont)
    root.mainloop()


if __name__ == "__main__":
    main()
