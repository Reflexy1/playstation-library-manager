"""PlayStation Library Manager application entry point."""
from __future__ import annotations

import sys
from pathlib import Path


def _run_frozen_selftest(fixtures: list[str]) -> int:
    import tkinter as tk
    from tkinter import ttk
    from plm.config import app_root, load_config, resolve_ps3_catalog_path
    from plm.crypto_ps3 import PS3_GPKG_KEY, aes_ctr_at
    from plm.gui import PlayStationLibraryApp

    cfg = load_config()
    assert (app_root() / "config.json").is_file(), "config.json is missing next to the executable"
    for key in ("ps3_catalog", "ps3_dlc_catalog"):
        assert resolve_ps3_catalog_path(cfg, key).is_file(), f"Missing catalog: {key}"

    # Test the native Windows BCrypt implementation.
    sample = b"PlayStationLibraryManagerTest123"
    iv = b"\x01" * 16
    enc = aes_ctr_at(PS3_GPKG_KEY, iv, 0, sample)
    assert enc != sample and aes_ctr_at(PS3_GPKG_KEY, iv, 0, enc) == sample

    # Test Tkinter startup in the packaged executable.
    root = tk.Tk()
    app = PlayStationLibraryApp(root)
    root.update_idletasks()
    root.update()
    assert len(app.ps3_catalog) > 7000
    assert len(app.ps3_dlc_catalog) > 9000
    notebook = next(widget for widget in root.winfo_children() if isinstance(widget, ttk.Notebook))
    library_tab, help_tab = notebook.tabs()
    assert notebook.select() == library_tab
    assert notebook.tab(help_tab, "text") == "How It Works"
    if len(fixtures) == 1:
        _check_cached_ps3_pkg(app, Path(fixtures[0]))
    elif fixtures:
        _check_frozen_ps3(app, list(map(Path, fixtures)))
    root.destroy()
    return 0


def _run_ps3_button(app, button) -> list[str]:
    from queue import Empty

    button.invoke()
    app.worker_thread.join(timeout=20)
    assert not app.worker_thread.is_alive()
    messages = []
    result = False
    try:
        while True:
            kind, message = app.ui_queue.get_nowait()
            assert kind not in ("error", "warn"), message
            result |= kind == "info"
            if kind == "log":
                messages.append(message)
    except Empty:
        pass
    assert result, "The PS3 command did not complete."
    app._set_busy(False)
    return messages


def _check_cached_ps3_pkg(app, pkg: Path) -> None:
    import urllib.request

    from plm.ps3_updates import ps3_dirs, read_pkg_content_id

    cid = read_pkg_content_id(pkg)
    app.ps3_search_var.set(cid)
    app._apply_ps3_filter()
    match = next(i for i, entry in enumerate(app.ps3_filtered) if entry.content_id.upper() == cid and entry.rap_data)
    app.ps3_tree.selection_set(str(match))
    entry = app._selected_ps3_entry()
    downloads = ps3_dirs(app._current_storage(), entry.title_id)["downloads_dir"]
    assert pkg.resolve() == (downloads / f"{cid}.pkg").resolve()
    before = pkg.stat()

    def deny_network(*args, **kwargs):
        raise AssertionError("Reusing a cached PKG attempted to access the network.")

    urlopen = urllib.request.urlopen
    try:
        urllib.request.urlopen = deny_network
        logs = _run_ps3_button(app, app.ps3_action_buttons[0])
    finally:
        urllib.request.urlopen = urlopen

    after = pkg.stat()
    assert (before.st_ino, before.st_size, before.st_mtime_ns) == (after.st_ino, after.st_size, after.st_mtime_ns)
    assert pkg.with_suffix(".rap").read_bytes() == entry.rap_data
    assert any("Reusing existing download" in line for line in logs)
    assert any(str(entry.catalog_path) in line for line in logs)


def _check_frozen_ps3(app, paths: list[Path]) -> None:
    from plm import ps3_pkg
    from plm.config import resolve_app_path
    from plm.ps3_updates import ps3_dirs

    original_games, original_dlcs, game_fixture, dlc_fixture = paths
    for source, key in ((original_games, "ps3_catalog"), (original_dlcs, "ps3_dlc_catalog")):
        app._import_ps3_catalog(source)
        assert source.read_bytes() == resolve_app_path(app.cfg[key]).read_bytes()
    cid = "UP9000-NPUA80472_00-GLITTLEBIG000001"
    game = next(entry for entry in app.ps3_catalog if entry.content_id == cid)
    assert game.rap_data is not None and app.ps3_dlc_catalog
    assert not app.cfg["rap_local_dir"] and not app.cfg["rap_remote_source"]

    def run_button(index: int) -> None:
        _run_ps3_button(app, app.ps3_action_buttons[index])

    for source, key in ((game_fixture, "ps3_catalog"), (dlc_fixture, "ps3_dlc_catalog")):
        app._import_ps3_catalog(source)
        app.ps3_tree.selection_set("0")
        entry = app._selected_ps3_entry()
        assert entry.rap_data is not None and entry.pkg_url.startswith("http://127.0.0.1:")
        if key == "ps3_catalog":
            assert entry.content_id == game.content_id and entry.rap_data == game.rap_data
        tid = entry.content_id[7:16]
        dirs = ps3_dirs(app._current_storage(), tid)
        downloads = dirs["dlc_downloads_dir" if entry.is_dlc else "downloads_dir"]
        pkg = downloads / f"{entry.content_id}.pkg"
        rap = pkg.with_suffix(".rap")
        run_button(0)
        assert pkg.stat().st_size == entry.file_size and rap.read_bytes() == entry.rap_data
        rap.unlink()
        if entry.is_dlc:
            run_button(5)
            assert (dirs["dlc_installed_dir"] / entry.content_id / "data.txt").is_file()
            rap.unlink()
            run_button(4)
        else:
            query_updates = ps3_pkg.query_ps3_updates
            try:
                ps3_pkg.query_ps3_updates = lambda _tid: []
                run_button(5)
                assert (dirs["installed_game_dir"] / "PARAM.SFO").is_file()
                rap.unlink()
                run_button(4)
            finally:
                ps3_pkg.query_ps3_updates = query_updates
        assert pkg.is_file() and rap.read_bytes() == entry.rap_data


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(_run_frozen_selftest(sys.argv[2:]))
    from plm.gui import run_app

    run_app()
