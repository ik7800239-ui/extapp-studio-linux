"""app.py — ExtApp Studio: Standalone Browser-Extension-as-Desktop-App Host.

Lets users install & run `.crx`, `.zip`, unpacked `manifest.json` extensions,
or Web + Extension apps (like Antigem / Gemini) as isolated desktop apps.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Dict, Optional

from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ext_engine import (
    ExtAppEntry,
    add_extension_app,
    add_web_ext_app,
    export_desktop_shortcut,
    find_chromium_binary,
    find_vscodium_binary,
    import_installed_vsix_extensions,
    install_openvsx_extension,
    launch_app,
    load_apps,
    remove_app,
    save_apps,
    search_openvsx,
)


class _StoreWorker(QThread):
    search_done = pyqtSignal(list)
    install_done = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, op: str, payload, parent=None) -> None:
        super().__init__(parent)
        self.op = op
        self.payload = payload

    def run(self) -> None:
        try:
            if self.op == "search":
                self.search_done.emit(search_openvsx(str(self.payload)))
            elif self.op == "install":
                entry = install_openvsx_extension(dict(self.payload))
                self.install_done.emit(entry.name)
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class ExtAppStudioWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("ExtApp Studio — Extension-as-App Host")
        self.resize(840, 580)
        self._apps: list[ExtAppEntry] = []
        self._store_results: list[dict] = []
        self._procs: Dict[str, subprocess.Popen] = {}
        self._store_worker: Optional[_StoreWorker] = None

        self._apply_theme()
        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Header
        hdr = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title = QLabel("EXTENSION APP STUDIO")
        title.setFont(QFont("Sans", 15, QFont.Weight.Bold))
        title.setStyleSheet("color: #f8fafc;")
        sub = QLabel("Run Chrome (.crx/.zip) & VSCodium (.vsix / AntiGem) Extensions as isolated low-RAM desktop apps")
        sub.setStyleSheet("color: #94a3b8; font-size: 11px;")
        title_col.addWidget(title)
        title_col.addWidget(sub)
        hdr.addLayout(title_col, 1)

        chrome_bin = find_chromium_binary()
        codium_bin = find_vscodium_binary()
        engines = [Path(b).name for b in (chrome_bin, codium_bin) if b]
        self._engine_lbl = QLabel(f"ENGINES: {' + '.join(engines)}" if engines else "ENGINE: NOT FOUND")
        self._engine_lbl.setStyleSheet(
            f"color: {'#34d399' if engines else '#f87171'}; "
            "background: #0f172a; border: 1px solid #334155; border-radius: 6px; padding: 5px 10px; font-weight: bold;"
        )
        hdr.addWidget(self._engine_lbl)
        root.addLayout(hdr)

        # Top Action Bar
        bar = QHBoxLayout()
        bar.setSpacing(6)
        for lbl, slot, pri in (
            ("📁 Add Folder", self._add_folder, True),
            ("📦 Add .CRX/.ZIP/.VSIX", self._add_archive, True),
            ("🔄 Sync VSCodium Exts", self._sync_vsix_exts, False),
            ("🌐 Add Web + Ext", self._add_web_app, False),
            ("🛒 Web Store", self._launch_webstore, False),
        ):
            btn = QPushButton(lbl)
            btn.setFixedHeight(32)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setProperty("primary", pri)
            btn.clicked.connect(slot)
            bar.addWidget(btn)
        root.addLayout(bar)

        # Tabs: My Extension Apps | Search OpenVSX Marketplace
        self._tabs = QTabWidget()
        root.addWidget(self._tabs, 1)

        # Tab 1: My Extension Apps
        tab_lib = QWidget()
        mid = QHBoxLayout(tab_lib)
        mid.setContentsMargins(6, 8, 6, 6)
        mid.setSpacing(12)

        lib_col = QVBoxLayout()
        lib_col.setSpacing(6)
        self._filter_in = QLineEdit()
        self._filter_in.setPlaceholderText("Filter installed extensions (e.g. antigem)...")
        self._filter_in.textChanged.connect(self._reload_list)
        lib_col.addWidget(self._filter_in)

        self._list = QListWidget()
        self._list.currentRowChanged.connect(self._on_select)
        self._list.itemDoubleClicked.connect(lambda _item: self._run_selected())
        lib_col.addWidget(self._list, 1)
        mid.addLayout(lib_col, 3)

        card = QFrame()
        card.setObjectName("DetailCard")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(14, 12, 14, 12)
        cl.setSpacing(8)

        self._det_title = QLabel("Select an Extension App")
        self._det_title.setFont(QFont("Sans", 12, QFont.Weight.Bold))
        self._det_title.setStyleSheet("color: #f8fafc;")
        cl.addWidget(self._det_title)

        self._det_meta = QLabel("")
        self._det_meta.setWordWrap(True)
        self._det_meta.setStyleSheet("color: #94a3b8; font-size: 11px;")
        cl.addWidget(self._det_meta)
        cl.addStretch()

        self._btn_run = QPushButton("▶ Launch as Standalone App")
        self._btn_run.setFixedHeight(36)
        self._btn_run.setProperty("primary", True)
        self._btn_run.clicked.connect(self._run_selected)
        cl.addWidget(self._btn_run)

        self._btn_stop = QPushButton("⏹ Stop App Process")
        self._btn_stop.setFixedHeight(30)
        self._btn_stop.clicked.connect(self._stop_selected)
        cl.addWidget(self._btn_stop)

        self._btn_lowram = QPushButton("⚡ Low-RAM Mode: ON")
        self._btn_lowram.setFixedHeight(30)
        self._btn_lowram.clicked.connect(self._toggle_lowram)
        cl.addWidget(self._btn_lowram)

        self._btn_shortcut = QPushButton("📌 Create Desktop Shortcut")
        self._btn_shortcut.setFixedHeight(30)
        self._btn_shortcut.clicked.connect(self._create_shortcut)
        cl.addWidget(self._btn_shortcut)

        self._btn_remove = QPushButton("🗑 Remove App")
        self._btn_remove.setFixedHeight(30)
        self._btn_remove.clicked.connect(self._delete_selected)
        cl.addWidget(self._btn_remove)

        mid.addWidget(card, 2)
        self._tabs.addTab(tab_lib, "📦 My Extension Apps")

        # Tab 2: Live OpenVSX Extension Search
        tab_store = QWidget()
        sl = QVBoxLayout(tab_store)
        sl.setContentsMargins(6, 8, 6, 6)
        sl.setSpacing(8)

        sbar = QHBoxLayout()
        sbar.setSpacing(6)
        self._store_q = QLineEdit()
        self._store_q.setPlaceholderText("Search OpenVSX extensions (e.g. santoshkurmi antigem, cline, roo)...")
        self._store_q.setText("santoshkurmi antigem")
        self._store_q.returnPressed.connect(self._search_store)
        sbar.addWidget(self._store_q, 1)

        self._btn_search = QPushButton("🔍 Search")
        self._btn_search.setFixedHeight(32)
        self._btn_search.setProperty("primary", True)
        self._btn_search.clicked.connect(self._search_store)
        sbar.addWidget(self._btn_search)

        self._btn_install_ext = QPushButton("⬇ Install & Add App")
        self._btn_install_ext.setFixedHeight(32)
        self._btn_install_ext.setEnabled(False)
        self._btn_install_ext.clicked.connect(self._install_store_selected)
        sbar.addWidget(self._btn_install_ext)
        sl.addLayout(sbar)

        self._store_list = QListWidget()
        self._store_list.currentRowChanged.connect(lambda row: self._btn_install_ext.setEnabled(row >= 0))
        self._store_list.itemDoubleClicked.connect(lambda _item: self._install_store_selected())
        sl.addWidget(self._store_list, 1)
        self._tabs.addTab(tab_store, "🔍 Search Extensions (OpenVSX)")

        self._status = QLabel("Ready — select an extension app and click Launch.")
        self._status.setStyleSheet("color: #38bdf8; font-size: 11px;")
        root.addWidget(self._status)

        import_installed_vsix_extensions()
        self._reload_list()
        self._poll_tmr = QTimer(self)
        self._poll_tmr.timeout.connect(self._refresh_running_badges)
        self._poll_tmr.start(2500)

    def _apply_theme(self) -> None:
        self.setStyleSheet("""
            QMainWindow, QWidget { background: #0b1120; color: #e2e8f0; font-family: Sans-Serif; }
            QListWidget {
                background: #111827; border: 1px solid #1e293b; border-radius: 10px; padding: 6px; font-size: 13px;
            }
            QListWidget::item { padding: 8px 10px; border-radius: 6px; margin: 2px 0; }
            QListWidget::item:selected { background: #1e3a5f; border: 1px solid #38bdf8; color: #ffffff; }
            QFrame#DetailCard { background: #111827; border: 1px solid #1e293b; border-radius: 10px; }
            QPushButton {
                background: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 7px; padding: 4px 10px;
            }
            QPushButton:hover { border-color: #38bdf8; background: #1e3a5f; }
            QPushButton[primary="true"] {
                background: #0284c7; border: 1px solid #38bdf8; color: #ffffff; font-weight: bold;
            }
            QPushButton[primary="true"]:hover { background: #0369a1; }
            QLineEdit {
                background: #111827; color: #f8fafc; border: 1px solid #334155; border-radius: 7px; padding: 6px 10px;
            }
            QTabWidget::pane { border: 1px solid #1e293b; border-radius: 8px; }
            QTabBar::tab {
                background: #111827; color: #94a3b8; padding: 7px 14px; border-top-left-radius: 6px; border-top-right-radius: 6px;
            }
            QTabBar::tab:selected { background: #1e3a5f; color: #ffffff; border-bottom: 2px solid #38bdf8; }
        """)

    def _selected_app(self) -> Optional[ExtAppEntry]:
        row = self._list.currentRow()
        if 0 <= row < len(self._apps):
            return self._apps[row]
        return None

    def _is_running(self, app_id: str) -> bool:
        p = self._procs.get(app_id)
        return p is not None and p.poll() is None

    def _reload_list(self) -> None:
        cur_id = getattr(self._selected_app(), "app_id", "")
        all_apps = load_apps()
        q = self._filter_in.text().strip().lower() if hasattr(self, "_filter_in") else ""
        if q:
            self._apps = [
                a for a in all_apps
                if q in f"{a.name} {a.extension_id} {a.description}".lower()
            ]
        else:
            self._apps = all_apps
        self._list.clear()
        sel_idx = 0
        for i, app in enumerate(self._apps):
            badge = "● LIVE  " if self._is_running(app.app_id) else "○  "
            tag = "VSIX" if app.kind == "vsix" else ("EXT" if app.kind == "extension" else "WEB+EXT")
            self._list.addItem(QListWidgetItem(f"{badge}{app.name}   [{tag}]"))
            if app.app_id == cur_id:
                sel_idx = i
        if self._apps:
            self._list.setCurrentRow(sel_idx)
        self._on_select(self._list.currentRow())

    def _refresh_running_badges(self) -> None:
        for i, app in enumerate(self._apps):
            item = self._list.item(i)
            if item is None:
                continue
            badge = "● LIVE  " if self._is_running(app.app_id) else "○  "
            tag = "VSIX" if app.kind == "vsix" else ("EXT" if app.kind == "extension" else "WEB+EXT")
            item.setText(f"{badge}{app.name}   [{tag}]")

    def _on_select(self, _row: int) -> None:
        app = self._selected_app()
        has = app is not None
        for b in (self._btn_run, self._btn_stop, self._btn_lowram, self._btn_shortcut, self._btn_remove):
            b.setEnabled(has)
        if not app:
            self._det_title.setText("No Extension App Selected")
            self._det_meta.setText("Use the top buttons to add an unpacked folder, .crx/.zip extension, or Web+Ext app.")
            return
        self._det_title.setText(app.name)
        running_txt = "Running" if self._is_running(app.app_id) else "Stopped"
        self._det_meta.setText(
            f"State: {running_txt}\n"
            f"Type: {app.kind}\n"
            f"Entry: {app.start_url or app.entry_page or 'extensions view'}\n"
            f"ID: {app.extension_id or '-'}\n"
            f"Path: {', '.join(app.extension_paths) or '-'}\n\n"
            f"{app.description}"
        )
        self._btn_lowram.setText(f"⚡ Low-RAM Mode: {'ON' if app.low_ram else 'OFF'}")

    def _add_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Unpacked Extension Folder (contains manifest.json)")
        if not folder:
            return
        try:
            entry = add_extension_app(folder)
            self._reload_list()
            self._status.setText(f"Added extension app '{entry.name}'.")
        except Exception as exc:
            QMessageBox.warning(self, "Invalid Extension Folder", str(exc))

    def _sync_vsix_exts(self) -> None:
        added = import_installed_vsix_extensions()
        self._reload_list()
        self._status.setText(f"Synced VSCodium extensions ({added} newly imported).")

    def _add_archive(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Select .CRX / .ZIP / .VSIX Extension", "", "Extensions (*.crx *.zip *.vsix)"
        )
        if not path:
            return
        try:
            entry = add_extension_app(path)
            self._reload_list()
            self._status.setText(f"Extracted and added '{entry.name}'.")
        except Exception as exc:
            QMessageBox.warning(self, "Invalid Extension Package", str(exc))

    def _add_web_app(self) -> None:
        name, ok1 = QInputDialog.getText(self, "New Web + Extension App", "App Name (e.g. Antigem / Gemini App):")
        if not ok1 or not name.strip():
            return
        url, ok2 = QInputDialog.getText(self, "New Web + Extension App", "Start URL:", text="https://gemini.google.com/")
        if not ok2 or not url.strip():
            return
        cur = self._selected_app()
        ext_paths = list(cur.extension_paths) if cur else []
        try:
            entry = add_web_ext_app(name.strip(), url.strip(), extension_paths=ext_paths)
            self._reload_list()
            self._status.setText(f"Created Web + Extension app '{entry.name}'.")
        except Exception as exc:
            QMessageBox.warning(self, "Invalid Web App", str(exc))

    def _launch_webstore(self) -> None:
        cur = self._selected_app()
        ext_paths = list(cur.extension_paths) if cur else []
        try:
            entry = add_web_ext_app("Chrome Web Store Profile", "https://chromewebstore.google.com/", extension_paths=ext_paths)
            self._reload_list()
            proc = launch_app(entry)
            self._procs[entry.app_id] = proc
            self._refresh_running_badges()
            self._status.setText("Chrome Web Store opened in isolated Extension App window.")
        except Exception as exc:
            QMessageBox.warning(self, "Launch Failed", str(exc))

    def _run_selected(self) -> None:
        app = self._selected_app()
        if not app:
            return
        try:
            proc = launch_app(app)
            self._procs[app.app_id] = proc
            self._refresh_running_badges()
            self._on_select(self._list.currentRow())
            self._status.setText(f"Launched '{app.name}' as standalone app (PID {proc.pid}).")
        except Exception as exc:
            QMessageBox.warning(self, "Launch Failed", str(exc))

    def _stop_selected(self) -> None:
        app = self._selected_app()
        if not app:
            return
        proc = self._procs.get(app.app_id)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            self._status.setText(f"Sent stop signal to '{app.name}'.")
        else:
            self._status.setText(f"'{app.name}' is not running.")
        self._refresh_running_badges()
        self._on_select(self._list.currentRow())

    def _toggle_lowram(self) -> None:
        app = self._selected_app()
        if not app:
            return
        app.low_ram = not app.low_ram
        save_apps(self._apps)
        self._on_select(self._list.currentRow())

    def _create_shortcut(self) -> None:
        app = self._selected_app()
        if not app:
            return
        try:
            desk = export_desktop_shortcut(app)
            self._status.setText(f"Desktop shortcut created: {desk.name}")
            QMessageBox.information(self, "Shortcut Created", f"Saved launcher to:\n{desk}")
        except Exception as exc:
            QMessageBox.warning(self, "Shortcut Failed", str(exc))

    def _delete_selected(self) -> None:
        app = self._selected_app()
        if not app:
            return
        if remove_app(app.app_id):
            self._reload_list()
            self._status.setText(f"Removed '{app.name}'.")

    def _search_store(self) -> None:
        if self._store_worker is not None and self._store_worker.isRunning():
            return
        q = self._store_q.text().strip()
        if not q:
            return
        self._btn_search.setEnabled(False)
        self._status.setText(f"Searching OpenVSX for '{q}'...")
        w = _StoreWorker("search", q, self)
        w.search_done.connect(self._on_store_results)
        w.failed.connect(self._on_store_error)
        w.finished.connect(lambda: self._btn_search.setEnabled(True))
        self._store_worker = w
        w.start()

    def _on_store_results(self, items: list) -> None:
        self._store_results = items
        self._store_list.clear()
        for it in items:
            self._store_list.addItem(
                QListWidgetItem(
                    f"🧩 {it.get('displayName')} ({it.get('id')} v{it.get('version')})\n    {it.get('description', '')}"
                )
            )
        if items:
            self._store_list.setCurrentRow(0)
        self._status.setText(f"Found {len(items)} extension(s) on OpenVSX.")

    def _install_store_selected(self) -> None:
        row = self._store_list.currentRow()
        if not (0 <= row < len(self._store_results)):
            return
        if self._store_worker is not None and self._store_worker.isRunning():
            return
        item = self._store_results[row]
        self._btn_install_ext.setEnabled(False)
        self._status.setText(f"Downloading & installing '{item.get('displayName')}'...")
        w = _StoreWorker("install", item, self)
        w.install_done.connect(self._on_store_installed)
        w.failed.connect(self._on_store_error)
        w.finished.connect(lambda: self._btn_install_ext.setEnabled(self._store_list.currentRow() >= 0))
        self._store_worker = w
        w.start()

    def _on_store_installed(self, name: str) -> None:
        self._reload_list()
        self._tabs.setCurrentIndex(0)
        self._status.setText(f"Installed '{name}' — ready to launch as standalone app.")

    def _on_store_error(self, msg: str) -> None:
        self._status.setText(f"Store error: {msg}")
        QMessageBox.warning(self, "OpenVSX Error", msg)

    def closeEvent(self, event) -> None:
        w = getattr(self, "_store_worker", None)
        if w is not None and w.isRunning():
            w.requestInterruption()
            w.quit()
            w.wait(2000)
        super().closeEvent(event)


def main() -> int:
    qapp = QApplication.instance() or QApplication(sys.argv)
    win = ExtAppStudioWindow()
    win.show()
    return qapp.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
