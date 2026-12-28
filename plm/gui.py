"""Tkinter interface for PlayStation Library Manager."""
from __future__ import annotations

import os
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Callable

from .config import (
    format_size,
    get_storage_dir,
    imported_ps3_catalog_path,
    load_config,
    ps3_license_dir,
    resolve_ps3_catalog_path,
    save_config,
    to_portable_path_str,
)
from .ps3_catalog import (
    PS3GameEntry,
    filter_ps3_catalog,
    find_ps3_entry,
    load_ps3_catalog,
    refresh_catalog_from_url,
    replace_catalog_from_file,
)
from .ps3_pkg import (
    PkgArchive,
    PkgInstallError,
    download_and_install_ps3_game,
    discover_local_pkgs_for_title,
    extract_and_install_ps3_game,
    install_ps3_dlc,
)
from .ps3_updates import (
    PS3UpdatePackage,
    download_ps3_base_game,
    download_ps3_updates,
    import_rap_license,
    ps3_dirs,
    query_ps3_updates,
    read_pkg_content_id,
    resolve_rap_alongside_pkg,
)
from .rap_repo import has_configured_rap_repo, normalize_content_id, obtain_rap_for_pkg

MAX_TABLE_ROWS = 1500


def _with_tooltip(widget: tk.Widget, text: str | Callable[[], str]) -> tk.Widget:
    timer: str | None = None
    tip: tk.Toplevel | None = None

    def hide(_event=None) -> None:
        nonlocal timer, tip
        if timer is not None:
            widget.after_cancel(timer)
            timer = None
        if tip is not None:
            if tip.winfo_exists():
                tip.destroy()
            tip = None

    def show() -> None:
        nonlocal timer, tip
        timer = None
        if not widget.winfo_viewable():
            return
        tip = tk.Toplevel(widget.winfo_toplevel())
        tip.withdraw()
        tip.overrideredirect(True)
        tip.attributes("-topmost", True)
        tk.Label(
            tip, text=text() if callable(text) else text, justify=tk.LEFT,
            background="#fff8dc", foreground="#202020", relief=tk.SOLID,
            borderwidth=1, padx=8, pady=5, wraplength=300,
        ).pack()
        tip.update_idletasks()
        width, height = tip.winfo_reqwidth(), tip.winfo_reqheight()
        x = widget.winfo_rootx() + (widget.winfo_width() - width) // 2
        x = max(0, min(x, widget.winfo_screenwidth() - width))
        y = widget.winfo_rooty() - height - 6
        if y < 0:
            y = widget.winfo_rooty() + widget.winfo_height() + 6
        tip.geometry(f"+{x}+{y}")
        tip.deiconify()

    def schedule(_event) -> None:
        nonlocal timer
        hide()
        timer = widget.after(450, show)

    widget.bind("<Enter>", schedule, add="+")
    for event in ("<Leave>", "<ButtonPress>", "<KeyPress>", "<Unmap>", "<Destroy>"):
        widget.bind(event, hide, add="+")
    return widget


class PlayStationLibraryApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("PlayStation Library Manager")
        self.root.geometry("1120x760")
        self.root.minsize(940, 640)

        self.cfg = load_config()
        self.ui_queue: queue.Queue = queue.Queue()
        self.worker_thread: threading.Thread | None = None
        self.cancel_flag = threading.Event()

        # In-memory state
        self.ps3_catalog: list[PS3GameEntry] = []
        self.ps3_dlc_catalog: list[PS3GameEntry] = []
        self.ps3_filtered: list[PS3GameEntry] = []
        self.ps3_updates_current: list[PS3UpdatePackage] = []
        self.ps3_imported_base: dict[str, Path] = {}
        self.ps3_imported_updates: dict[str, list[Path]] = {}
        self.ps3_imported_dlcs: dict[str, Path] = {}

        self._build_ui()
        self._load_ps3_catalogs()
        self._poll_queue()

    # ------------------------------------------------------------------ Interface layout
    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")

        notebook = ttk.Notebook(self.root)
        notebook.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)
        main_pad = ttk.Frame(notebook, padding=6)
        help_panel = ttk.Frame(notebook, padding=8)
        notebook.add(main_pad, text="PS3 Library")
        notebook.add(help_panel, text="How It Works")
        notebook.enable_traversal()
        self._build_help_panel(help_panel)

        # Storage toolbar
        dest_frame = ttk.LabelFrame(main_pad, text="Storage", padding=6)
        dest_frame.pack(fill=tk.X, pady=(0, 6))

        self.storage_var = tk.StringVar(value=str(get_storage_dir(self.cfg)))
        ttk.Label(dest_frame, text="Folder:").pack(side=tk.LEFT, padx=(0, 6))
        dest_entry = ttk.Entry(dest_frame, textvariable=self.storage_var, state="readonly")
        dest_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        _with_tooltip(dest_entry, self.storage_var.get)
        _with_tooltip(
            ttk.Button(dest_frame, text="Select Folder...", command=self._choose_storage_dir),
            "Choose where PLM saves downloads, installed games, and licenses.",
        ).pack(side=tk.LEFT, padx=(0, 4))
        _with_tooltip(
            ttk.Button(dest_frame, text="Open in File Explorer", command=self._open_storage_dir),
            "Open the current library folder in File Explorer.",
        ).pack(side=tk.LEFT)

        ps3_panel = ttk.Frame(main_pad, padding=6)
        ps3_panel.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        self._build_ps3_panel(ps3_panel)

        # Progress bar
        prog_frame = ttk.Frame(main_pad)
        prog_frame.pack(fill=tk.X, pady=(0, 6))

        self.status_var = tk.StringVar(value="Ready.")
        ttk.Label(prog_frame, textvariable=self.status_var, width=52, anchor="w").pack(side=tk.LEFT, padx=(0, 8))

        self.progress_var = tk.DoubleVar(value=0.0)
        self.progressbar = ttk.Progressbar(prog_frame, variable=self.progress_var, maximum=100.0)
        self.progressbar.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

        self.btn_cancel = ttk.Button(prog_frame, text="Cancel", command=self._cancel_task, state=tk.DISABLED)
        _with_tooltip(self.btn_cancel, "Request cancellation of the current operation.")
        self.btn_cancel.pack(side=tk.LEFT)

        # Operation Log
        log_frame = ttk.LabelFrame(main_pad, text="Operation Log", padding=4)
        log_frame.pack(fill=tk.BOTH, expand=False)

        log_top = ttk.Frame(log_frame)
        log_top.pack(fill=tk.X)
        _with_tooltip(
            ttk.Button(log_top, text="Clear Log", command=self._clear_log),
            "Clear the messages shown in the operation log.",
        ).pack(side=tk.RIGHT, pady=(0, 2))

        self.log_text = ScrolledText(log_frame, height=7, state=tk.DISABLED, font=("Consolas", 9))
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _build_help_panel(self, parent: ttk.Frame) -> None:
        guide = ScrolledText(parent, wrap=tk.WORD, font=("Segoe UI", 11), padx=18, pady=14)
        guide.pack(fill=tk.BOTH, expand=True)
        guide.tag_configure("title", font=("Segoe UI", 18, "bold"), spacing3=8)
        guide.tag_configure("heading", font=("Segoe UI", 12, "bold"), spacing1=14, spacing3=4)
        guide.tag_configure("path", font=("Consolas", 10), spacing3=4)
        guide.insert(tk.END, "How PLM Works\n", "title")
        guide.insert(tk.END, "Choose a storage folder, find a game or DLC, and decide whether to download the PKG or install it as well.\n")

        guide.insert(tk.END, "Where the Files Come From\n", "heading")
        guide.insert(tk.END, (
            "The ZIP includes PS3_GAMES.tsv and PS3_DLCS.tsv in NoPayStation format. "
            "Use Import PS3 Catalog to add your own TSV files. PLM stores them in data/imported next to the executable.\n\n"
            "A game or DLC PKG comes from the PKG direct link field in the active catalog. "
            "PLM can reuse a valid PKG already in your library.\n\n"
            "PLM looks up official updates through the PlayStation Network manifest for the game's Title ID. "
            "The manifest provides the patch versions, download links, sizes, and SHA-1 hashes when available.\n\n"
            "The ZIP ships with catalog metadata. When an imported catalog contains an authorized RAP, "
            "PLM matches it by Content ID and writes a 16-byte file alongside the PKG. "
            "You can also import your own RAP file or set up a personal license repository.\n"
        ))

        guide.insert(tk.END, "Download, Install, or Use Local Files\n", "heading")
        guide.insert(tk.END, (
            "Use Download Game or Download DLC to get the files. Download and Install Updated Game obtains or reuses "
            "the base game, verifies and applies patches in order, and checks the final version. DLC installation extracts the add-on to a separate folder.\n\n"
            "Import Local Files registers PKGs you already have and copies your RAP files into the library. "
            "Use Extract PKG and Apply Patches or Extract Local DLC with packages already on disk. "
            "Use Save RAP for Local PKG to look up and save the license for a package already on disk.\n"
        ))

        guide.insert(tk.END, "Where PLM Saves Files\n", "heading")
        guide.insert(tk.END, "The paths below are relative to the folder set with Select Folder. The default is Library next to the executable.\n\n")
        for item in (
            r"Base PKG and RAP       PS3\Downloads\<Title ID>",
            r"Patches                PS3\Downloads\<Title ID>\Updates",
            r"DLC PKG and RAP        PS3\Downloads\<Title ID>\DLCs",
            r"Installed game         PS3\Installed Games\<Title ID>",
            r"Installed DLC          PS3\Installed DLCs\<Title ID>\<Content ID>",
            r"Imported RAP           PS3\Licenses",
        ):
            guide.insert(tk.END, f"{item}\n", "path")
        guide.insert(tk.END, (
            "\nExisting libraries and imported catalogs keep their original folder names. "
            "The operation log shows the active catalog, the license source, and the result of each operation.\n"
        ))
        guide.configure(state=tk.DISABLED)

    # ------------------------------------------------------------------ PS3 panel
    def _build_ps3_panel(self, parent: ttk.Frame) -> None:
        # Search and region filters
        filter_bar = ttk.Frame(parent)
        filter_bar.pack(fill=tk.X, pady=(0, 6))

        self.ps3_kind_var = tk.StringVar(value="Games")
        kind = ttk.Combobox(filter_bar, textvariable=self.ps3_kind_var, state="readonly", width=7,
                            values=("Games", "DLCs"))
        kind.pack(side=tk.LEFT, padx=(0, 6))
        _with_tooltip(kind, "Switch between the game and DLC catalogs.")
        kind.bind("<<ComboboxSelected>>", lambda _e: self._update_ps3_catalog_view())
        ttk.Label(filter_bar, text="Search:").pack(side=tk.LEFT, padx=(0, 4))
        self.ps3_search_var = tk.StringVar()
        ps3_search_entry = ttk.Entry(filter_bar, textvariable=self.ps3_search_var, width=24)
        ps3_search_entry.pack(side=tk.LEFT, padx=(0, 8))
        _with_tooltip(ps3_search_entry, "Filter by name, Title ID, or Content ID.")
        ps3_search_entry.bind("<Return>", lambda _e: self._apply_ps3_filter())
        ps3_search_entry.bind("<KeyRelease>", lambda _e: self._apply_ps3_filter())

        ttk.Label(filter_bar, text="Region:").pack(side=tk.LEFT, padx=(0, 4))
        self.ps3_region_var = tk.StringVar(value="All")
        self.ps3_region_cb = ttk.Combobox(
            filter_bar, textvariable=self.ps3_region_var, state="readonly", width=12, values=["All"]
        )
        self.ps3_region_cb.pack(side=tk.LEFT, padx=(0, 8))
        _with_tooltip(self.ps3_region_cb, "Show entries from the selected region.")
        self.ps3_region_cb.bind("<<ComboboxSelected>>", lambda _e: self._apply_ps3_filter())

        _with_tooltip(
            ttk.Button(filter_bar, text="Clear Filters", command=self._reset_ps3_filter),
            "Clear the search and show all regions.",
        ).pack(side=tk.LEFT, padx=(0, 8))

        self.ps3_count_var = tk.StringVar(value="0 games")
        ttk.Label(filter_bar, textvariable=self.ps3_count_var).pack(side=tk.LEFT, padx=(4, 8))

        _with_tooltip(
            ttk.Button(filter_bar, text="Import PS3 Catalog...", command=self._replace_ps3_catalog_file),
            "Import a game or DLC catalog and keep the RAP data from the original file.",
        ).pack(side=tk.RIGHT, padx=(4, 0))
        _with_tooltip(
            ttk.Button(filter_bar, text="Refresh Catalog (URL)...", command=self._refresh_ps3_catalog_url),
            "Refresh the active catalog from a URL and keep any licenses already imported.",
        ).pack(side=tk.RIGHT, padx=(4, 0))
        _with_tooltip(
            ttk.Button(filter_bar, text="RAP Repository...", command=self._open_rap_repo_dialog),
            "Configure an optional source for your RAP licenses.",
        ).pack(side=tk.RIGHT)

        catalog_bar = ttk.Frame(parent)
        catalog_bar.pack(fill=tk.X, pady=(0, 6))
        self.ps3_catalog_status = tk.StringVar()
        ttk.Label(catalog_bar, textvariable=self.ps3_catalog_status).pack(side=tk.LEFT)
        self.ps3_save_rap_button = ttk.Button(catalog_bar, text="Save RAP for Local PKG...",
                                             command=self._cmd_ps3_save_local_rap)
        _with_tooltip(self.ps3_save_rap_button, "Look up the license by Content ID and save the RAP alongside a local PKG.")
        self.ps3_save_rap_button.pack(side=tk.RIGHT)

        # Split pane for catalog entries and updates
        paned = ttk.PanedWindow(parent, orient=tk.VERTICAL)
        paned.pack(fill=tk.BOTH, expand=True, pady=(0, 6))

        # PS3 catalog table
        games_box = ttk.Frame(paned)
        cols = ("title_id", "region", "name", "size", "license", "source")
        self.ps3_tree = ttk.Treeview(games_box, columns=cols, show="headings", selectmode="browse", height=11)
        self.ps3_tree.heading("title_id", text="Title ID")
        self.ps3_tree.heading("region", text="Region")
        self.ps3_tree.heading("name", text="Name")
        self.ps3_tree.heading("size", text="Size")
        self.ps3_tree.heading("license", text="License")
        self.ps3_tree.heading("source", text="PKG Link")

        self.ps3_tree.column("title_id", width=95, anchor="center", stretch=False)
        self.ps3_tree.column("region", width=70, anchor="center", stretch=False)
        self.ps3_tree.column("name", width=470, anchor="w")
        self.ps3_tree.column("size", width=95, anchor="e", stretch=False)
        self.ps3_tree.column("license", width=115, anchor="center", stretch=False)
        self.ps3_tree.column("source", width=105, anchor="center", stretch=False)

        g_scroll = ttk.Scrollbar(games_box, orient=tk.VERTICAL, command=self.ps3_tree.yview)
        self.ps3_tree.configure(yscrollcommand=g_scroll.set)
        self.ps3_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        g_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.ps3_tree.bind("<<TreeviewSelect>>", self._on_ps3_game_selected)
        paned.add(games_box, weight=3)

        # PS3 updates table
        upd_box = ttk.LabelFrame(paned, text="Available Updates (PSN / Local) — Select updates to download, or leave the list unselected to download all", padding=4)
        ucols = ("version", "size", "sys_ver", "sha1", "filename")
        self.ps3_upd_tree = ttk.Treeview(upd_box, columns=ucols, show="headings", selectmode="extended", height=4)
        self.ps3_upd_tree.heading("version", text="Version")
        self.ps3_upd_tree.heading("size", text="Size")
        self.ps3_upd_tree.heading("sys_ver", text="PS3 FW")
        self.ps3_upd_tree.heading("sha1", text="SHA-1")
        self.ps3_upd_tree.heading("filename", text="PKG File")

        self.ps3_upd_tree.column("version", width=75, anchor="center", stretch=False)
        self.ps3_upd_tree.column("size", width=95, anchor="e", stretch=False)
        self.ps3_upd_tree.column("sys_ver", width=80, anchor="center", stretch=False)
        self.ps3_upd_tree.column("sha1", width=150, anchor="center", stretch=False)
        self.ps3_upd_tree.column("filename", width=500, anchor="w")

        u_scroll = ttk.Scrollbar(upd_box, orient=tk.VERTICAL, command=self.ps3_upd_tree.yview)
        self.ps3_upd_tree.configure(yscrollcommand=u_scroll.set)
        self.ps3_upd_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        u_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        paned.add(upd_box, weight=1)

        # PS3 action buttons
        btn_row = ttk.Frame(parent)
        btn_row.pack(fill=tk.X)

        self.ps3_action_buttons: list[ttk.Button] = []
        specs = [
            ("Download Game", self._cmd_ps3_download_base,
             "Download the selected PKG and save its RAP alongside it when a license is available."),
            ("Check for Updates", self._cmd_ps3_check_updates,
             "List official patches for the selected game."),
            ("Download Updates", self._cmd_ps3_download_updates,
             "Download the selected patches. Leave the list unselected to download all available updates."),
            ("Import Local Files...", self._cmd_ps3_import_local,
             "Register local PKGs and copy your RAP files to the library's license folder."),
            ("Extract PKG and Apply Patches", self._cmd_ps3_extract_and_patch,
             lambda: (
                 "Extract DLC from a local PKG." if self.ps3_kind_var.get() == "DLCs"
                 else "Extract the base game and apply patches already on your computer."
             )),
            ("Download and Install Updated Game", self._cmd_ps3_full_auto_install,
             lambda: (
                 "Download or reuse the DLC PKG and extract it into the library."
                 if self.ps3_kind_var.get() == "DLCs"
                 else "Download or reuse the game and apply official patches in order."
             )),
        ]
        for label, cmd, hint in specs:
            b = ttk.Button(btn_row, text=label, command=cmd)
            _with_tooltip(b, hint)
            b.pack(side=tk.LEFT, padx=(0, 6), pady=2)
            self.ps3_action_buttons.append(b)

    # ------------------------------------------------------------------ Background tasks and logging
    def log(self, msg: str) -> None:
        self.ui_queue.put(("log", msg))

    def _append_log_ui(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, f"[{ts}] {msg}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _set_busy(self, busy: bool, status_msg: str = "") -> None:
        state = tk.DISABLED if busy else tk.NORMAL
        for b in self.ps3_action_buttons:
            b.configure(state=state)
        self.ps3_save_rap_button.configure(state=state)
        if not busy and self.ps3_kind_var.get() == "DLCs":
            for b in self.ps3_action_buttons[1:3]:
                b.configure(state=tk.DISABLED)
        self.btn_cancel.configure(state=tk.NORMAL if busy else tk.DISABLED)
        if status_msg:
            self.status_var.set(status_msg)
        if not busy:
            self.cancel_flag.clear()

    def _cancel_task(self) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            self.cancel_flag.set()
            self.status_var.set("Canceling operation...")
            self.log("Cancellation requested...")

    def _run_in_background(self, label: str, fn: Callable[[], None]) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            messagebox.showwarning("Operation in progress", "Wait for the current operation to finish or cancel it first.")
            return
        self.cancel_flag.clear()
        self.progress_var.set(0.0)
        self._set_busy(True, label)

        def _wrapper():
            try:
                fn()
            except Exception as exc:
                self.ui_queue.put(("error", str(exc)))
            finally:
                self.ui_queue.put(("done", None))

        self.worker_thread = threading.Thread(target=_wrapper, daemon=True)
        self.worker_thread.start()

    def _progress_cb(self, done: int, total: int) -> None:
        pct = (done * 100.0 / total) if total > 0 else 0.0
        self.ui_queue.put(("progress", (min(100.0, pct), f"{pct:.1f}% ({format_size(done)} / {format_size(total)})")))

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "log":
                    self._append_log_ui(str(payload))
                elif kind == "progress":
                    pct, txt = payload
                    self.progress_var.set(pct)
                    self.status_var.set(txt)
                elif kind == "ps3_updates":
                    self._populate_ps3_updates_ui(payload)
                elif kind == "reload_catalogs":
                    self._load_ps3_catalogs()
                elif kind == "info":
                    title, text = payload
                    messagebox.showinfo(title, text)
                elif kind == "warn":
                    title, text = payload
                    messagebox.showwarning(title, text)
                elif kind == "error":
                    msg = str(payload)
                    self._append_log_ui(f"ERROR: {msg}")
                    self.status_var.set("Operation failed.")
                    messagebox.showerror("Error", msg)
                elif kind == "done":
                    self._set_busy(False)
                    if "Canceling" in self.status_var.get():
                        self.status_var.set("Operation canceled.")
                    elif self.status_var.get() != "Operation failed.":
                        self.status_var.set("Ready.")
        except queue.Empty:
            pass
        self.root.after(80, self._poll_queue)

    # ------------------------------------------------------------------ Storage and catalogs
    def _current_storage(self) -> Path:
        p = get_storage_dir(self.cfg)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _choose_storage_dir(self) -> None:
        chosen = filedialog.askdirectory(
            title="Select the library folder",
            initialdir=str(get_storage_dir(self.cfg)),
        )
        if not chosen:
            return
        self.cfg["storage_dir"] = to_portable_path_str(chosen)
        save_config(self.cfg)
        resolved = get_storage_dir(self.cfg)
        self.storage_var.set(str(resolved))
        self._append_log_ui(f"Storage folder set to {resolved}")

    def _open_storage_dir(self) -> None:
        p = self._current_storage()
        if hasattr(os, "startfile"):
            os.startfile(str(p))

    def _load_ps3_catalogs(self) -> None:
        games_path = resolve_ps3_catalog_path(self.cfg, "ps3_catalog")
        dlcs_path = resolve_ps3_catalog_path(self.cfg, "ps3_dlc_catalog")
        self.ps3_catalog = load_ps3_catalog(games_path)
        self.ps3_dlc_catalog = load_ps3_catalog(dlcs_path, is_dlc=True)
        self._update_ps3_catalog_view()
        for label, path, entries in (("games", games_path, self.ps3_catalog), ("DLCs", dlcs_path, self.ps3_dlc_catalog)):
            with_rap = sum(e.rap_data is not None for e in entries)
            self._append_log_ui(f"PS3 {label} catalog at {path} ({len(entries)} entries, {with_rap} with a valid RAP).")

    # ------------------------------------------------------------------ PS3 filters and selection
    def _current_ps3_catalog_key(self) -> str:
        return "ps3_dlc_catalog" if self.ps3_kind_var.get() == "DLCs" else "ps3_catalog"

    def _update_ps3_catalog_view(self) -> None:
        is_dlc = self.ps3_kind_var.get() == "DLCs"
        entries = self.ps3_dlc_catalog if is_dlc else self.ps3_catalog
        with_rap = sum(e.rap_data is not None for e in entries)
        self.ps3_catalog_status.set(
            f"Active catalog with {with_rap} valid RAP entries" if with_rap
            else "The active catalog has no RAP data. Import the original TSV with your authorized licenses."
        )
        regions = ["All", *sorted({e.region for e in entries if e.region})]
        self.ps3_region_cb.configure(values=regions)
        if self.ps3_region_var.get() not in regions:
            self.ps3_region_var.set("All")
        self.ps3_action_buttons[0].configure(text="Download DLC" if is_dlc else "Download Game")
        self.ps3_action_buttons[4].configure(text="Extract Local DLC" if is_dlc else "Extract PKG and Apply Patches")
        self.ps3_action_buttons[5].configure(text="Download and Install DLC" if is_dlc else "Download and Install Updated Game")
        if not self.worker_thread or not self.worker_thread.is_alive():
            for b in self.ps3_action_buttons[1:3]:
                b.configure(state=tk.DISABLED if is_dlc else tk.NORMAL)
        self._on_ps3_game_selected()
        self._apply_ps3_filter()

    def _reset_ps3_filter(self) -> None:
        self.ps3_search_var.set("")
        self.ps3_region_var.set("All")
        self._apply_ps3_filter()

    def _apply_ps3_filter(self) -> None:
        is_dlc = self.ps3_kind_var.get() == "DLCs"
        self.ps3_filtered = filter_ps3_catalog(
            self.ps3_dlc_catalog if is_dlc else self.ps3_catalog,
            query=self.ps3_search_var.get(),
            region=self.ps3_region_var.get(),
        )
        self.ps3_tree.delete(*self.ps3_tree.get_children())
        shown = self.ps3_filtered[:MAX_TABLE_ROWS]
        for idx, e in enumerate(shown):
            src_txt = "Available" if e.has_valid_url else "Local only"
            self.ps3_tree.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(e.title_id, e.region, e.name, e.size_formatted, e.license_label, src_txt),
            )
        total = len(self.ps3_filtered)
        kind = "DLCs" if is_dlc else "games"
        if total > MAX_TABLE_ROWS:
            self.ps3_count_var.set(f"Showing {MAX_TABLE_ROWS} of {total} {kind}")
        else:
            self.ps3_count_var.set(f"{total} {kind}")

    def _selected_ps3_entry(self) -> PS3GameEntry | None:
        sel = self.ps3_tree.selection()
        if not sel:
            return None
        idx = int(sel[0])
        if 0 <= idx < len(self.ps3_filtered):
            return self.ps3_filtered[idx]
        return None

    def _on_ps3_game_selected(self, _event=None) -> None:
        self.ps3_updates_current = []
        self.ps3_upd_tree.delete(*self.ps3_upd_tree.get_children())

    def _populate_ps3_updates_ui(self, updates: list[PS3UpdatePackage]) -> None:
        self.ps3_updates_current = updates
        self.ps3_upd_tree.delete(*self.ps3_upd_tree.get_children())
        for idx, u in enumerate(updates):
            self.ps3_upd_tree.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(u.version, u.size_formatted, u.ps3_system_ver or "—", u.sha1sum[:16] + "...", u.filename),
            )

    def _replace_ps3_catalog_file(self) -> None:
        kind = self.ps3_kind_var.get()
        files = filedialog.askopenfilenames(
            title=f"Select original PS3 catalogs (current type: {kind})",
            filetypes=[("Catalogs (TSV/CSV/JSON)", "*.tsv *.csv *.json *.txt"), ("All files", "*.*")],
        )
        if not files:
            return
        try:
            for fp in files:
                self._import_ps3_catalog(Path(fp))
            messagebox.showinfo("PS3 Catalog Updated", "Import complete. Check the log for the active catalogs.")
        except Exception as e:
            messagebox.showerror("Catalog import failed", str(e))

    def _import_ps3_catalog(self, path: Path) -> int:
        key = self._current_ps3_catalog_key()
        stem = path.stem.upper()
        if stem.startswith("PS3_DLCS"):
            key = "ps3_dlc_catalog"
        elif stem.startswith("PS3_GAMES"):
            key = "ps3_catalog"
        dest = imported_ps3_catalog_path(key)
        count = replace_catalog_from_file(path, dest)
        cfg = {**self.cfg, key: to_portable_path_str(dest)}
        save_config(cfg)
        self.cfg = cfg
        self.ps3_kind_var.set("DLCs" if key == "ps3_dlc_catalog" else "Games")
        self._load_ps3_catalogs()
        return count

    def _refresh_ps3_catalog_url(self) -> None:
        url = simpledialog.askstring(
            "Refresh PS3 Catalog",
            "Enter the URL of an authorized PS3 catalog (TSV, CSV, or JSON).",
            parent=self.root,
        )
        if not url or not url.strip():
            return
        dest = resolve_ps3_catalog_path(self.cfg, self._current_ps3_catalog_key())

        def _work():
            self.log(f"Downloading the PS3 catalog from {url.strip()}...")
            n = refresh_catalog_from_url(url.strip(), dest)
            self.log(f"PS3 catalog updated ({n} entries).")
            self.ui_queue.put(("reload_catalogs", None))

        self._run_in_background("Refreshing the PS3 catalog...", _work)

    def _open_rap_repo_dialog(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title("Configure PS3 RAP License Repository")
        dlg.geometry("650x330")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()

        frm = ttk.Frame(dlg, padding=12)
        frm.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            frm,
            text="Choose where PLM should look for your own RAP licenses as it downloads games.",
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w", pady=(0, 8))

        # Local folder or file
        ttk.Label(frm, text="Local folder, synced Google Drive folder, ZIP, or index file").pack(anchor="w")
        loc_row = ttk.Frame(frm)
        loc_row.pack(fill=tk.X, pady=(2, 8))
        loc_var = tk.StringVar(value=self.cfg.get("rap_local_dir", ""))
        _with_tooltip(
            ttk.Entry(loc_row, textvariable=loc_var),
            "Enter a path to a folder, ZIP, or index that contains your RAP licenses.",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))

        def _pick_dir():
            d = filedialog.askdirectory(title="Select a local RAP license folder", parent=dlg)
            if d:
                loc_var.set(to_portable_path_str(d))

        def _pick_file():
            f = filedialog.askopenfilename(
                title="Select a ZIP or index (JSON/TSV/CSV) containing RAP licenses",
                filetypes=[("ZIP or Index", "*.zip *.json *.tsv *.csv"), ("All", "*.*")],
                parent=dlg,
            )
            if f:
                loc_var.set(to_portable_path_str(f))

        _with_tooltip(
            ttk.Button(loc_row, text="Folder...", command=_pick_dir),
            "Select a local folder containing RAP files.",
        ).pack(side=tk.LEFT, padx=(0, 4))
        _with_tooltip(
            ttk.Button(loc_row, text="ZIP/Index...", command=_pick_file),
            "Select a ZIP or a JSON, TSV, or CSV license index.",
        ).pack(side=tk.LEFT)

        # Remote source
        ttk.Label(
            frm,
            text="Private Google Drive repository or an HTTP/HTTPS URL",
        ).pack(anchor="w")
        rem_var = tk.StringVar(value=self.cfg.get("rap_remote_source", ""))
        _with_tooltip(
            ttk.Entry(frm, textvariable=rem_var),
            "Enter the URL of your private RAP license repository.",
        ).pack(fill=tk.X, pady=(2, 2))
        ttk.Label(
            frm,
            text="Examples include a Google Drive folder URL or a link to a ZIP file containing your RAPs.",
            foreground="#555555",
        ).pack(anchor="w", pady=(0, 8))

        # Optional OAuth token for restricted folders
        ttk.Label(
            frm,
            text="Google Drive API OAuth token (optional for restricted folders)",
        ).pack(anchor="w")
        tok_var = tk.StringVar(value=self.cfg.get("rap_gdrive_token", ""))
        _with_tooltip(
            ttk.Entry(frm, textvariable=tok_var, show="*"),
            "Authorize access to a restricted Google Drive folder.",
        ).pack(fill=tk.X, pady=(2, 12))

        btn_bar = ttk.Frame(frm)
        btn_bar.pack(fill=tk.X)

        def _clear_fields():
            loc_var.set("")
            rem_var.set("")
            tok_var.set("")

        def _test_repo():
            entry = self._selected_ps3_entry()
            cid = entry.content_id if (entry and entry.content_id) else ""
            if not cid:
                asked = simpledialog.askstring(
                    "Test RAP Lookup",
                    "Enter a Content ID to look up, such as UP9000-NPUA80472_00-GLITTLEBIG000001.",
                    parent=dlg,
                )
                if not asked:
                    return
                cid = asked.strip().upper()
            temp_cfg = dict(self.cfg)
            temp_cfg["rap_local_dir"] = loc_var.get().strip()
            temp_cfg["rap_remote_source"] = rem_var.get().strip()
            temp_cfg["rap_gdrive_token"] = tok_var.get().strip()
            storage = self._current_storage()
            test_dir = ps3_license_dir(storage)
            res = obtain_rap_for_pkg(cid, pkg_dir=test_dir, storage_dir=storage, cfg=temp_cfg)
            if res.found:
                messagebox.showinfo("RAP Found", res.message, parent=dlg)
            else:
                messagebox.showwarning("License Not Found", res.message, parent=dlg)

        def _save():
            self.cfg["rap_local_dir"] = loc_var.get().strip()
            self.cfg["rap_remote_source"] = rem_var.get().strip()
            self.cfg["rap_gdrive_token"] = tok_var.get().strip()
            save_config(self.cfg)
            status = "configured" if has_configured_rap_repo(self.cfg) else "cleared"
            self._append_log_ui(f"RAP license repository updated ({status}).")
            dlg.destroy()

        _with_tooltip(
            ttk.Button(btn_bar, text="Test RAP Lookup...", command=_test_repo),
            "Check whether the repository has a license for the Content ID.",
        ).pack(side=tk.LEFT)
        _with_tooltip(
            ttk.Button(btn_bar, text="Clear Fields", command=_clear_fields),
            "Empty these fields. Select Save to apply the change.",
        ).pack(side=tk.LEFT, padx=(6, 0))
        _with_tooltip(
            ttk.Button(btn_bar, text="Save", command=_save),
            "Apply the license repository settings.",
        ).pack(side=tk.RIGHT)
        _with_tooltip(
            ttk.Button(btn_bar, text="Cancel", command=dlg.destroy),
            "Close the dialog and discard changes to these fields.",
        ).pack(side=tk.RIGHT, padx=(0, 6))

    # ------------------------------------------------------------------ PS3 actions
    def _cmd_ps3_save_local_rap(self) -> None:
        picked = filedialog.askopenfilename(title="Select a local PKG", filetypes=[("PS3 Package", "*.pkg")])
        if not picked:
            return
        pkg = Path(picked)
        storage = self._current_storage()

        def _work():
            cid = normalize_content_id(read_pkg_content_id(pkg))
            if not cid:
                raise PkgInstallError(f"Missing or invalid Content ID in {pkg.name}.")
            entry = find_ps3_entry(self.ps3_catalog + self.ps3_dlc_catalog, cid)
            result, warning = resolve_rap_alongside_pkg(pkg, cid, storage, entry, self.cfg, self.log)
            if result.rap_path:
                self.ui_queue.put(("info", ("RAP Saved Alongside PKG", str(result.rap_path))))
            else:
                self.ui_queue.put(("warn", ("RAP Unavailable", warning or result.message)))

        self._run_in_background("Looking up the license for the local PKG...", _work)

    def _cmd_ps3_download_base(self) -> None:
        entry = self._selected_ps3_entry()
        if not entry:
            messagebox.showinfo("Select an Item", "Select a PS3 game or DLC from the list.")
            return
        storage = self._current_storage()

        def _work():
            path, rap_path, rap_warn = download_ps3_base_game(
                entry=entry,
                storage_dir=storage,
                cfg=self.cfg,
                fetch_rap=True,
                progress_cb=self._progress_cb,
                cancel_cb=self.cancel_flag.is_set,
                log_cb=self.log,
            )
            if rap_warn:
                self.ui_queue.put(
                    (
                        "warn",
                        (
                            "Download Complete — RAP License Unavailable",
                            f"PKG saved to\n{path}\n\nWarning\n{rap_warn}",
                        ),
                    )
                )
            elif rap_path:
                self.ui_queue.put(
                    (
                        "info",
                        (
                            "Download and RAP File Complete",
                            f"The PKG and its 16-byte RAP license were saved in the same folder.\n\n"
                            f"• PKG: {path.name}\n"
                            f"• RAP: {rap_path.name}\n"
                            f"• Folder: {path.parent}",
                        ),
                    )
                )
            else:
                self.ui_queue.put(("info", ("Download Complete", f"PKG saved to\n{path}")))

        self._run_in_background(f"Downloading {entry.name}...", _work)

    def _cmd_ps3_check_updates(self) -> None:
        entry = self._selected_ps3_entry()
        tid = entry.title_id if entry else ""
        if not tid:
            asked = simpledialog.askstring(
                "Check for Updates PS3",
                "Select a game or enter a Title ID, such as NPUA80472 or BCUS98148.",
                parent=self.root,
            )
            if not asked:
                return
            tid = asked.strip().upper()

        def _work():
            self.log(f"Checking PSN for updates to {tid}...")
            updates = query_ps3_updates(tid)
            self.ui_queue.put(("ps3_updates", updates))
            if updates:
                total_sz = format_size(sum(u.size for u in updates))
                self.log(f"Found {len(updates)} updates for {tid} ({total_sz} total).")
            else:
                self.log(f"PSN lists no updates for {tid}.")
                self.ui_queue.put(("info", ("Updates", f"No updates available for {tid}.")))

        self._run_in_background(f"Checking updates for {tid}...", _work)

    def _cmd_ps3_download_updates(self) -> None:
        entry = self._selected_ps3_entry()
        storage = self._current_storage()
        selected_iids = self.ps3_upd_tree.selection()

        if self.ps3_updates_current:
            if selected_iids:
                to_dl = [self.ps3_updates_current[int(i)] for i in selected_iids if 0 <= int(i) < len(self.ps3_updates_current)]
            else:
                to_dl = list(self.ps3_updates_current)
        else:
            if not entry:
                messagebox.showinfo("Select a Game", "Select a game or use Check for Updates first.")
                return
            to_dl = []

        def _work():
            updates = to_dl
            if not updates and entry:
                self.log(f"Retrieving the update list for {entry.title_id}...")
                updates = query_ps3_updates(entry.title_id)
                self.ui_queue.put(("ps3_updates", updates))
            if not updates:
                self.log("No updates are available to download.")
                self.ui_queue.put(("info", ("No Updates", "PSN lists no updates for this game.")))
                return
            paths = download_ps3_updates(
                updates=updates,
                storage_dir=storage,
                progress_cb=self._progress_cb,
                cancel_cb=self.cancel_flag.is_set,
                log_cb=self.log,
            )
            self.ui_queue.put(
                ("info", ("Updates Downloaded", f"Verified and saved {len(paths)} updates to\n{paths[0].parent}"))
            )

        self._run_in_background("Downloading PS3 updates...", _work)

    def _cmd_ps3_import_local(self) -> None:
        files = filedialog.askopenfilenames(
            title="Select local PS3 game, update, and DLC PKGs or RAP licenses",
            filetypes=[("PS3 Files (.pkg, .rap)", "*.pkg *.rap"), ("All files", "*.*")],
        )
        if not files:
            return

        storage = self._current_storage()

        def _work():
            imported_pkgs = 0
            imported_raps = 0
            last_tid = ""
            for fp in sorted(files, key=lambda name: Path(name).suffix.lower() != ".rap"):
                p = Path(fp)
                ext = p.suffix.lower()
                if ext == ".rap":
                    dst = import_rap_license(p, storage)
                    imported_raps += 1
                    self.log(f"Imported RAP license into the library: {dst.name}")
                elif ext == ".pkg":
                    meta = PkgArchive(p).inspect_metadata()
                    tid = meta.title_id
                    cid = normalize_content_id(meta.content_id)
                    last_tid = tid
                    dlc = find_ps3_entry(self.ps3_dlc_catalog, cid)
                    if dlc or meta.is_dlc_only:
                        if cid:
                            self.ps3_imported_dlcs[cid] = p
                        self.log(f"Registered DLC PKG: {p.name} ({cid or tid})")
                        resolve_rap_alongside_pkg(p, cid, storage, dlc, self.cfg, self.log)
                    elif meta.has_eboot and not meta.target_app_ver and "-A0" not in p.name.upper():
                        self.ps3_imported_base[tid] = p
                        self.log(
                            f"Registered base PKG: {p.name} -> {meta.title} ({tid}, v{meta.effective_version}, {format_size(p.stat().st_size)})"
                        )
                        game = find_ps3_entry(self.ps3_catalog, cid)
                        resolve_rap_alongside_pkg(p, cid, storage, game, self.cfg, self.log)
                    else:
                        lst = self.ps3_imported_updates.setdefault(tid, [])
                        if p not in lst:
                            lst.append(p)
                        self.log(
                            f"Registered update PKG: {p.name} -> {tid} v{meta.effective_version} ({format_size(p.stat().st_size)})"
                        )
                    imported_pkgs += 1

            summary = (
                f"Files processed successfully\n"
                f"• PKG files identified: {imported_pkgs}\n"
                f"• RAP licenses imported: {imported_raps}"
            )
            if last_tid:
                summary += f"\n\nDetected Title ID: {last_tid}.\nExtraction and installation use copies of the package contents."
            self.ui_queue.put(("info", ("Import Complete", summary)))

        self._run_in_background("Inspecting and importing local files...", _work)

    def _resolve_target_tid_and_entry(self) -> tuple[str, PS3GameEntry | None]:
        entry = self._selected_ps3_entry()
        if entry:
            return entry.title_id, entry
        if len(self.ps3_imported_base) == 1:
            tid = next(iter(self.ps3_imported_base.keys()))
            cid = read_pkg_content_id(self.ps3_imported_base[tid])
            return tid, find_ps3_entry(self.ps3_catalog, cid)
        return "", None

    def _cmd_ps3_extract_and_patch(self) -> None:
        if self.ps3_kind_var.get() == "DLCs":
            self._cmd_ps3_install_dlc(local_only=True)
            return
        tid, entry = self._resolve_target_tid_and_entry()
        storage = self._current_storage()
        cid = normalize_content_id(entry.content_id) if entry else ""

        base_pkg = self.ps3_imported_base.get(tid) if tid else None
        if base_pkg and cid and cid != read_pkg_content_id(base_pkg):
            base_pkg = None
        extra_upds = list(self.ps3_imported_updates.get(tid, [])) if tid else []

        if tid and base_pkg is None:
            disc_base, disc_upds = discover_local_pkgs_for_title(tid, storage, extra_upds, base_content_id=cid)
            base_pkg = disc_base
            for u in disc_upds:
                if u not in extra_upds:
                    extra_upds.append(u)

        if base_pkg is None:
            picked = filedialog.askopenfilename(
                title="Select the base-game PKG to extract",
                filetypes=[("PS3 Package (.pkg)", "*.pkg")],
            )
            if not picked:
                return
            base_pkg = Path(picked)
            try:
                meta = PkgArchive(base_pkg).inspect_metadata()
                tid = meta.title_id
            except PkgInstallError as e:
                messagebox.showerror("Invalid PKG", str(e))
                return

            if not extra_upds:
                _, disc_upds = discover_local_pkgs_for_title(tid, storage)
                extra_upds.extend(disc_upds)
                if not extra_upds and messagebox.askyesno(
                    "Select Local Updates?",
                    f"Select local patch PKGs to apply to {tid}?",
                ):
                    picked_upds = filedialog.askopenfilenames(
                        title=f"Select patch PKGs for {tid}",
                        filetypes=[("Update Packages (.pkg)", "*.pkg")],
                    )
                    extra_upds.extend(Path(x) for x in picked_upds)

        dirs = ps3_dirs(storage, tid)
        manifest = [u for u in self.ps3_updates_current if u.title_id == tid] or None

        def _work():
            actual_cid = read_pkg_content_id(base_pkg)
            game = entry if entry and cid == actual_cid else find_ps3_entry(self.ps3_catalog, actual_cid)
            _, warning = resolve_rap_alongside_pkg(base_pkg, actual_cid, storage, game, self.cfg, self.log)
            final_dir, final_ver = extract_and_install_ps3_game(
                base_pkg_path=base_pkg,
                update_pkg_paths=extra_upds,
                install_root_dir=dirs["installed_root"],
                manifest_updates=manifest,
                verify_footers=True,
                progress_cb=self._progress_cb,
                cancel_cb=self.cancel_flag.is_set,
                log_cb=self.log,
            )
            self.ui_queue.put(
                (
                    "warn" if warning else "info",
                    (
                        "Installation Complete",
                        f"Game extracted and updated successfully.\n\n"
                        f"Title ID: {tid}\n"
                        f"Installed version: {final_ver}\n"
                        f"Installation folder\n{final_dir}\n\n{warning}".rstrip(),
                    ),
                )
            )

        self._run_in_background(f"Extracting and applying patches for {tid}...", _work)

    def _cmd_ps3_full_auto_install(self) -> None:
        """Run the combined download and installation."""
        if self.ps3_kind_var.get() == "DLCs":
            self._cmd_ps3_install_dlc()
            return
        tid, entry = self._resolve_target_tid_and_entry()
        if not tid:
            messagebox.showinfo(
                "Select a Game",
                "Select a game or import a local base-game PKG.",
            )
            return

        storage = self._current_storage()
        local_base = self.ps3_imported_base.get(tid)
        cid = normalize_content_id(entry.content_id) if entry else ""
        if local_base and cid and cid != read_pkg_content_id(local_base):
            local_base = None
        local_upds = list(self.ps3_imported_updates.get(tid, []))

        def _work():
            final_dir, final_ver, rap_path, rap_warn = download_and_install_ps3_game(
                storage_dir=storage,
                entry=entry,
                title_id=tid,
                local_base_pkg=local_base,
                local_update_pkgs=local_upds,
                query_online_updates=True,
                cfg=self.cfg,
                progress_cb=self._progress_cb,
                cancel_cb=self.cancel_flag.is_set,
                log_cb=self.log,
            )
            if rap_warn:
                self.ui_queue.put(
                    (
                        "warn",
                        (
                            "Game Installed — RAP License Unavailable",
                            f"Game extracted and updated successfully.\n\n"
                            f"Game: {entry.name if entry else tid} ({tid})\n"
                            f"Verified final version: {final_ver}\n"
                            f"Installation folder\n{final_dir}\n\n"
                            f"Warning\n{rap_warn}",
                        ),
                    )
                )
            else:
                rap_line = f"\nRAP license (16 bytes): {rap_path.name} (saved alongside the PKG)" if rap_path else ""
                self.ui_queue.put(
                    (
                        "info",
                        (
                            "Game Installed and Updated",
                            f"Operation completed successfully.\n\n"
                            f"Game: {entry.name if entry else tid} ({tid})\n"
                            f"Verified final version: {final_ver}"
                            f"{rap_line}\n"
                            f"Installation folder\n{final_dir}",
                        ),
                    )
                )

        self._run_in_background(f"Downloading and installing updates for {tid}...", _work)

    def _cmd_ps3_install_dlc(self, *, local_only: bool = False) -> None:
        entry = self._selected_ps3_entry()
        storage = self._current_storage()
        cid = normalize_content_id(entry.content_id) if entry else ""
        local_pkg = self.ps3_imported_dlcs.get(cid)
        if local_pkg and not local_pkg.is_file():
            local_pkg = None
        if local_only and local_pkg is None:
            if entry and cid:
                downloaded = ps3_dirs(storage, cid[7:16])["dlc_downloads_dir"] / f"{cid}.pkg"
                if downloaded.is_file():
                    local_pkg = downloaded
            if local_pkg is None:
                path = filedialog.askopenfilename(title="Select a local DLC PKG", filetypes=[("PS3 Package", "*.pkg")])
                if not path:
                    return
                local_pkg = Path(path)
                entry = find_ps3_entry(self.ps3_dlc_catalog, read_pkg_content_id(local_pkg))
        if entry is None and local_pkg is None:
            messagebox.showinfo("Select DLC", "Select DLC from the PS3 catalog.")
            return

        def _work():
            final_dir, rap_path, warning = install_ps3_dlc(
                storage, entry=entry, local_pkg=local_pkg, cfg=self.cfg,
                progress_cb=self._progress_cb, cancel_cb=self.cancel_flag.is_set, log_cb=self.log,
            )
            rap_info = f"\nRAP license saved alongside the PKG: {rap_path.name}" if rap_path else ""
            self.ui_queue.put(("warn" if warning else "info", (
                "DLC Installed", f"Folder: {final_dir}{rap_info}\n\n{warning}".rstrip(),
            )))

        self._run_in_background("Installing DLC...", _work)


def run_app() -> None:
    root = tk.Tk()
    PlayStationLibraryApp(root)
    root.mainloop()
