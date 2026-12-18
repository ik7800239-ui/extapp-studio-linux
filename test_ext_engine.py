"""Unit tests for ExtApp Studio standalone extension runner engine."""
from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import ext_engine


class TestExtEngine(unittest.TestCase):
    def test_starter_manifest_and_launch_command(self) -> None:
        meta = ext_engine.inspect_extension_dir(ext_engine.STARTER_DIR)
        self.assertEqual(meta["name"], "Antigem Starter Workbench")
        self.assertEqual(meta["manifest_version"], 3)
        self.assertEqual(meta["entry_page"], "popup.html")
        self.assertEqual(len(meta["extension_id"]), 32)
        self.assertTrue(all(ch in "abcdefghijklmnop" for ch in meta["extension_id"]))

        entry = ext_engine.ExtAppEntry(
            app_id="test-antigem",
            name="Antigem Starter",
            kind="extension",
            extension_paths=[str(ext_engine.STARTER_DIR)],
            entry_page=meta["entry_page"],
            extension_id=meta["extension_id"],
            low_ram=True,
        )
        cmd = ext_engine.build_launch_command(entry, browser_bin="/usr/bin/google-chrome-stable")
        joined = " ".join(cmd)
        self.assertIn(f"--app=chrome-extension://{meta['extension_id']}/popup.html", joined)
        self.assertIn(f"--load-extension={ext_engine.STARTER_DIR}", joined)
        self.assertIn("--renderer-process-limit=2", joined)

    def test_crx3_unpack_and_zipslip_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            orig_ext = ext_engine.EXTENSIONS_DIR
            ext_engine.EXTENSIONS_DIR = tdp / "installed"
            try:
                inner_zip = tdp / "payload.zip"
                with zipfile.ZipFile(inner_zip, "w") as zf:
                    zf.writestr("manifest.json", json.dumps({
                        "manifest_version": 3,
                        "name": "Demo CRX App",
                        "version": "2.0",
                        "action": {"default_popup": "index.html"},
                    }))
                    zf.writestr("index.html", "<h1>Hi</h1>")

                crx_path = tdp / "demo.crx"
                crx_path.write_bytes(b"Cr24\x03\x00\x00\x00\x04\x00\x00\x00test" + inner_zip.read_bytes())
                unpacked = ext_engine.unpack_extension_archive(crx_path, slug_hint="demo")
                self.assertTrue((unpacked / "manifest.json").is_file())
                info = ext_engine.inspect_extension_dir(unpacked)
                self.assertEqual(info["name"], "Demo CRX App")
                self.assertEqual(info["entry_page"], "index.html")

                bad_zip = tdp / "bad.zip"
                with zipfile.ZipFile(bad_zip, "w") as zf:
                    zf.writestr("../../evil.txt", "nope")
                with self.assertRaises(ValueError):
                    ext_engine.unpack_extension_archive(bad_zip)
            finally:
                ext_engine.EXTENSIONS_DIR = orig_ext

    def test_desktop_shortcut_export(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            entry = ext_engine.ExtAppEntry(
                app_id="demo1",
                name="Antigem App",
                kind="web_ext",
                start_url="https://gemini.google.com/",
                extension_paths=[str(ext_engine.STARTER_DIR)],
            )
            with mock.patch("ext_engine.find_chromium_binary", return_value="/usr/bin/google-chrome-stable"):
                desk = ext_engine.export_desktop_shortcut(entry, dest_dir=Path(td))
            txt = desk.read_text(encoding="utf-8")
            self.assertIn("Name=Antigem App", txt)
            self.assertIn("--app=https://gemini.google.com/", txt)
            self.assertIn("--load-extension=", txt)

    def test_vsix_package_and_isolated_codium_launch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            orig_ext, orig_prof = ext_engine.EXTENSIONS_DIR, ext_engine.PROFILES_DIR
            ext_engine.EXTENSIONS_DIR = tdp / "installed"
            ext_engine.PROFILES_DIR = tdp / "profiles"
            try:
                vsix_path = tdp / "demo.vsix"
                with zipfile.ZipFile(vsix_path, "w") as zf:
                    zf.writestr("extension/package.json", json.dumps({
                        "name": "antigem-demo",
                        "displayName": "AntiGem Demo",
                        "publisher": "santoshkurmi",
                        "version": "0.2.1",
                        "description": "Standalone AI panel",
                    }))
                unpacked = ext_engine.unpack_vsix_archive(vsix_path)
                meta = ext_engine.inspect_vsix_dir(unpacked)
                self.assertEqual(meta["extension_id"], "santoshkurmi.antigem-demo")
                self.assertEqual(meta["name"], "AntiGem Demo")

                entry = ext_engine.ExtAppEntry(
                    app_id="vsix-antigem",
                    name=meta["name"],
                    kind="vsix",
                    extension_paths=[str(unpacked)],
                    extension_id=meta["extension_id"],
                    low_ram=True,
                )
                cmd = ext_engine.build_launch_command(entry, browser_bin="/usr/bin/codium")
                joined = " ".join(cmd)
                self.assertIn("--extensions-dir=", joined)
                self.assertIn("--user-data-dir=", joined)
                self.assertIn("--disable-gpu", joined)
                self.assertIn("max-old-space-size=384", joined)
                settings = ext_engine.PROFILES_DIR / "vsix-antigem" / "userdata" / "User" / "settings.json"
                self.assertTrue(settings.is_file())
            finally:
                ext_engine.EXTENSIONS_DIR = orig_ext
                ext_engine.PROFILES_DIR = orig_prof

    def test_openvsx_search_and_antigem_priority(self) -> None:
        class _FakeResp:
            def __init__(self, body: bytes):
                self._b = body
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return self._b

        sample = json.dumps({
            "extensions": [{
                "namespace": "santoshkurmi",
                "name": "antigem-vscode-extension",
                "displayName": "AntiGem VSCode Extension",
                "version": "0.2.1",
                "description": "One chat UI for Antigravity",
                "files": {"download": "https://open-vsx.org/api/santoshkurmi/antigem-vscode-extension/0.2.1/file/demo.vsix"},
            }]
        }).encode("utf-8")

        with mock.patch("urllib.request.urlopen", return_value=_FakeResp(sample)):
            hits = ext_engine.search_openvsx("santoshkurmi antigem")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["id"], "santoshkurmi.antigem-vscode-extension")


if __name__ == "__main__":
    unittest.main(verbosity=2)
