"""ext_engine.py — Core engine for ExtApp Studio (Run Browser Extensions as Desktop Apps).

Completely standalone from JARVIS. Supports:
  - Extracting `.crx` (CRX2/CRX3) and `.zip` browser extensions safely (ZipSlip-guarded)
  - Parsing Chrome MV2/MV3 `manifest.json` (popup, side_panel, options, icons, name)
  - Computing deterministic Chromium unpacked extension IDs
  - Launching extensions or Web+Extension bundles in isolated low-RAM Chrome App windows
  - Exporting standalone Linux `.desktop` app launchers
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

APP_ROOT = Path(__file__).resolve().parent
DATA_DIR = APP_ROOT / "data"
EXTENSIONS_DIR = DATA_DIR / "installed_extensions"
PROFILES_DIR = DATA_DIR / "profiles"
STORE_FILE = DATA_DIR / "extapps.json"
STARTER_DIR = APP_ROOT / "extensions" / "antigem-starter"

_EXT_ALPHABET = "abcdefghijklmnop"
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    EXTENSIONS_DIR.mkdir(parents=True, exist_ok=True)
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)


def find_chromium_binary() -> Optional[str]:
    """Locate Google Chrome / Chromium executable for MV3 extension execution."""
    candidates = (
        "google-chrome-stable",
        "google-chrome",
        "chromium",
        "chromium-browser",
        "brave-browser",
        "microsoft-edge",
    )
    for name in candidates:
        hit = shutil.which(name)
        if hit:
            return hit
    for direct in ("/opt/google/chrome/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium"):
        if Path(direct).is_file() and os.access(direct, os.X_OK):
            return direct
    return None


def find_vscodium_binary() -> Optional[str]:
    """Locate VSCodium / VS Code binary for isolated single-extension app mode."""
    for name in ("codium", "vscodium", "code"):
        hit = shutil.which(name)
        if hit:
            return hit
    for direct in ("/usr/bin/codium", "/usr/share/codium/bin/codium", "/usr/bin/code"):
        if Path(direct).is_file() and os.access(direct, os.X_OK):
            return direct
    return None


def _bytes_to_ext_id(raw_digest: bytes) -> str:
    """Convert first 16 digest bytes into Chromium's 32-char a-p extension ID."""
    out: list[str] = []
    for b in raw_digest[:16]:
        out.append(_EXT_ALPHABET[(b >> 4) & 0x0F])
        out.append(_EXT_ALPHABET[b & 0x0F])
    return "".join(out)


def compute_extension_id(extension_dir: str | Path, manifest: Optional[dict] = None) -> str:
    """Compute Chromium's deterministic extension ID from manifest key or absolute path."""
    if manifest and isinstance(manifest.get("key"), str) and manifest["key"].strip():
        try:
            der = base64.b64decode(manifest["key"].strip())
            return _bytes_to_ext_id(hashlib.sha256(der).digest())
        except Exception:
            pass
    norm_path = os.path.realpath(str(extension_dir))
    return _bytes_to_ext_id(hashlib.sha256(norm_path.encode("utf-8")).digest())


def _safe_extract_zip(zf: zipfile.ZipFile, dest: Path) -> None:
    """Extract zip safely while blocking path traversal."""
    root = dest.resolve()
    root.mkdir(parents=True, exist_ok=True)
    for member in zf.infolist():
        if member.is_dir():
            (root / member.filename).resolve().relative_to(root)
            (root / member.filename).mkdir(parents=True, exist_ok=True)
            continue
        target = (root / member.filename).resolve()
        target.relative_to(root)  # raises ValueError on traversal
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(member, "r") as src, target.open("wb") as dst:
            shutil.copyfileobj(src, dst)


def unpack_extension_archive(archive_path: str | Path, slug_hint: str = "") -> Path:
    """Unpack a `.zip` or `.crx` (CRX2/CRX3) archive into `EXTENSIONS_DIR` cleanly."""
    ensure_dirs()
    src = Path(archive_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Archive not found: {src}")

    raw = src.read_bytes()
    zip_offset = 0
    if raw[:4] == b"Cr24":
        # CRX2 / CRX3 container: locate the standard PK\x03\x04 ZIP header safely
        pk_idx = raw.find(b"PK\x03\x04")
        if pk_idx < 0:
            raise ValueError("Invalid CRX archive: embedded ZIP payload not found.")
        zip_offset = pk_idx
    elif raw[:2] != b"PK":
        raise ValueError("Unsupported package format (expected .crx or .zip extension archive).")

    slug = _SAFE_SLUG_RE.sub("-", (slug_hint or src.stem).lower()).strip("-") or "ext"
    dest = EXTENSIONS_DIR / f"{slug}-{uuid.uuid4().hex[:6]}"
    tmp_zip = dest.with_suffix(".tmp.zip")
    try:
        if zip_offset == 0:
            with zipfile.ZipFile(src, "r") as zf:
                _safe_extract_zip(zf, dest)
        else:
            tmp_zip.write_bytes(raw[zip_offset:])
            with zipfile.ZipFile(tmp_zip, "r") as zf:
                _safe_extract_zip(zf, dest)
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    finally:
        tmp_zip.unlink(missing_ok=True)

    # Unwrap single top-level folder if zip wrapped files inside a subdirectory
    if not (dest / "manifest.json").is_file():
        subs = [p for p in dest.iterdir() if p.is_dir()]
        if len(subs) == 1 and (subs[0] / "manifest.json").is_file():
            inner = subs[0]
            for child in list(inner.iterdir()):
                shutil.move(str(child), str(dest / child.name))
            inner.rmdir()

    if not (dest / "manifest.json").is_file():
        shutil.rmtree(dest, ignore_errors=True)
        raise ValueError("Archive does not contain a Chrome/Chromium manifest.json file.")
    return dest


def _resolve_i18n_name(ext_dir: Path, raw_name: str, manifest: dict) -> str:
    """Resolve `__MSG_appName__` placeholders from `_locales/*/messages.json`."""
    m = re.fullmatch(r"__MSG_([A-Za-z0-9_@.-]+)__", str(raw_name or "").strip())
    if not m:
        return str(raw_name or ext_dir.name).strip()
    key = m.group(1)
    locale = str(manifest.get("default_locale") or "en")
    for cand in (locale, "en", "en_US"):
        msg_file = ext_dir / "_locales" / cand / "messages.json"
        if msg_file.is_file():
            try:
                msgs = json.loads(msg_file.read_text(encoding="utf-8"))
                entry = msgs.get(key) or msgs.get(key.lower())
                if isinstance(entry, dict) and entry.get("message"):
                    return str(entry["message"]).strip()
            except Exception:
                pass
    return ext_dir.name


def inspect_extension_dir(ext_dir: str | Path) -> dict[str, Any]:
    """Read MV2/MV3 manifest metadata and determine launch entry page."""
    root = Path(ext_dir).expanduser().resolve()
    mpath = root / "manifest.json"
    if not mpath.is_file():
        raise FileNotFoundError(f"manifest.json not found inside {root}")
    manifest = json.loads(mpath.read_text(encoding="utf-8"))

    name = _resolve_i18n_name(root, manifest.get("name", root.name), manifest)
    desc = _resolve_i18n_name(root, manifest.get("description", ""), manifest)
    version = str(manifest.get("version") or "1.0")
    mv = int(manifest.get("manifest_version") or 3)

    # Determine best standalone UI entry page inside the extension
    entry_page = ""
    action = manifest.get("action") or manifest.get("browser_action") or manifest.get("page_action") or {}
    if isinstance(action, dict) and action.get("default_popup"):
        entry_page = str(action["default_popup"]).lstrip("/")
    if not entry_page:
        sp = manifest.get("side_panel") or {}
        if isinstance(sp, dict) and sp.get("default_path"):
            entry_page = str(sp["default_path"]).lstrip("/")
    if not entry_page:
        opt = manifest.get("options_ui") or {}
        if isinstance(opt, dict) and opt.get("page"):
            entry_page = str(opt["page"]).lstrip("/")
        elif manifest.get("options_page"):
            entry_page = str(manifest["options_page"]).lstrip("/")
    if not entry_page:
        for fallback in ("popup.html", "index.html", "sidepanel.html", "options.html"):
            if (root / fallback).is_file():
                entry_page = fallback
                break

    ext_id = compute_extension_id(root, manifest)
    return {
        "name": name,
        "description": desc,
        "version": version,
        "manifest_version": mv,
        "extension_id": ext_id,
        "entry_page": entry_page,
        "path": str(root),
    }


def _resolve_nls_text(ext_dir: Path, raw_text: str) -> str:
    """Resolve `%key%` localization tokens from `package.nls.json` when present."""
    txt = str(raw_text or "").strip()
    if not (txt.startswith("%") and txt.endswith("%") and len(txt) > 2):
        return txt
    key = txt[1:-1]
    nls = ext_dir / "package.nls.json"
    if nls.is_file():
        try:
            data = json.loads(nls.read_text(encoding="utf-8"))
            if key in data and data[key]:
                return str(data[key]).strip()
        except Exception:
            pass
    return key


def inspect_vsix_dir(vsix_dir: str | Path) -> dict[str, Any]:
    """Read VS Code / VSCodium extension metadata from `package.json`."""
    root = Path(vsix_dir).expanduser().resolve()
    pkg_path = root / "package.json"
    if not pkg_path.is_file():
        raise FileNotFoundError(f"package.json not found inside {root}")
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    pub = str(pkg.get("publisher") or "local").strip()
    raw_name = str(pkg.get("name") or root.name).strip()
    ext_id = f"{pub}.{raw_name}" if pub else raw_name
    disp = _resolve_nls_text(root, str(pkg.get("displayName") or raw_name))
    desc = _resolve_nls_text(root, str(pkg.get("description") or ""))
    return {
        "name": disp or raw_name,
        "description": desc,
        "version": str(pkg.get("version") or "1.0.0"),
        "extension_id": ext_id,
        "path": str(root),
    }


def unpack_vsix_archive(vsix_path: str | Path, slug_hint: str = "") -> Path:
    """Extract a `.vsix` package safely into `EXTENSIONS_DIR`."""
    ensure_dirs()
    src = Path(vsix_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"VSIX file not found: {src}")
    slug = _SAFE_SLUG_RE.sub("-", (slug_hint or src.stem).lower()).strip("-") or "vsix"
    dest = EXTENSIONS_DIR / f"vsix-{slug}-{uuid.uuid4().hex[:6]}"
    try:
        with zipfile.ZipFile(src, "r") as zf:
            _safe_extract_zip(zf, dest)
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise

    # Standard .vsix puts extension payload inside `extension/`
    if not (dest / "package.json").is_file() and (dest / "extension" / "package.json").is_file():
        inner = dest / "extension"
        for child in list(inner.iterdir()):
            shutil.move(str(child), str(dest / child.name))
        shutil.rmtree(inner, ignore_errors=True)

    if not (dest / "package.json").is_file():
        shutil.rmtree(dest, ignore_errors=True)
        raise ValueError("Archive does not contain a VS Code/VSCodium extension package.json.")
    return dest


def discover_installed_vsix_extensions(roots: Optional[list[Path]] = None) -> list[dict[str, Any]]:
    """Scan local VSCodium/VS Code `extensions.json` registries cleanly."""
    search_roots = roots or [
        Path.home() / ".vscode-oss" / "extensions",
        Path.home() / ".vscode" / "extensions",
    ]
    found: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for base in search_roots:
        reg = base / "extensions.json"
        if not reg.is_file():
            continue
        try:
            entries = json.loads(reg.read_text(encoding="utf-8"))
        except Exception:
            continue
        for item in entries if isinstance(entries, list) else []:
            if not isinstance(item, dict):
                continue
            loc = item.get("location") or {}
            raw_path = loc.get("fsPath") or loc.get("path") or ""
            ext_path = Path(raw_path) if raw_path else (base / str(item.get("relativeLocation") or ""))
            if not (ext_path / "package.json").is_file():
                continue
            try:
                meta = inspect_vsix_dir(ext_path)
            except Exception:
                continue
            eid = meta["extension_id"]
            if eid in seen_ids:
                continue
            seen_ids.add(eid)
            found.append(meta)
    return found


def import_installed_vsix_extensions(roots: Optional[list[Path]] = None) -> int:
    """Import any installed VSCodium extensions into ExtApp Studio idempotently."""
    apps = load_apps()
    existing_ids = {a.extension_id for a in apps if a.kind == "vsix" and a.extension_id}
    added = 0
    for meta in discover_installed_vsix_extensions(roots):
        eid = meta["extension_id"]
        if eid in existing_ids:
            continue
        slug = _SAFE_SLUG_RE.sub("-", eid.lower()).strip("-") or "vsix"
        apps.append(ExtAppEntry(
            app_id=f"vsix-{slug}-{uuid.uuid4().hex[:4]}",
            name=meta["name"],
            kind="vsix",
            extension_paths=[meta["path"]],
            entry_page=meta["version"],
            extension_id=eid,
            description=meta["description"],
            low_ram=True,
        ))
        existing_ids.add(eid)
        added += 1
    # Ensure AntiGem extensions appear first by default for 1-click launch
    def _sort_key(item: ExtAppEntry) -> tuple[int, str]:
        low_id = f"{item.extension_id} {item.name}".lower()
        return (0 if "antigem" in low_id else 1, item.name.lower())

    if added:
        apps.sort(key=_sort_key)
        save_apps(apps)
    return added


def search_openvsx(query: str, size: int = 18) -> list[dict[str, str]]:
    """Search OpenVSX registry (e.g. 'santoshkurmi antigem') using stdlib urllib."""
    q = " ".join(str(query or "").split())
    if not q:
        return []
    url = f"https://open-vsx.org/api/-/search?query={urllib.parse.quote(q)}&size={max(1, min(30, int(size)))}"
    req = urllib.request.Request(url, headers={"User-Agent": "ExtApp-Studio/1.0"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))

    results: list[dict[str, str]] = []
    for item in payload.get("extensions") or []:
        if not isinstance(item, dict):
            continue
        ns = str(item.get("namespace") or "").strip()
        name = str(item.get("name") or "").strip()
        if not (ns and name):
            continue
        files = item.get("files") if isinstance(item.get("files"), dict) else {}
        results.append({
            "id": f"{ns}.{name}",
            "namespace": ns,
            "name": name,
            "displayName": str(item.get("displayName") or name).strip(),
            "version": str(item.get("version") or "").strip(),
            "description": " ".join(str(item.get("description") or "").split())[:180],
            "download_url": str(files.get("download") or "").strip(),
        })
    return results


def install_openvsx_extension(item: dict[str, Any]) -> ExtAppEntry:
    """Download a `.vsix` extension from OpenVSX and register it as a standalone app."""
    dl_url = str(item.get("download_url") or "").strip()
    ns = str(item.get("namespace") or "").strip()
    name = str(item.get("name") or "").strip()
    if not dl_url and ns and name:
        meta_url = f"https://open-vsx.org/api/{urllib.parse.quote(ns)}/{urllib.parse.quote(name)}"
        req = urllib.request.Request(meta_url, headers={"User-Agent": "ExtApp-Studio/1.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            meta = json.loads(resp.read().decode("utf-8", errors="replace"))
        dl_url = str(((meta.get("files") or {}).get("download")) or "").strip()
    if not dl_url.startswith(("http://", "https://")):
        raise ValueError("No downloadable .vsix package URL found for this extension.")

    with tempfile.NamedTemporaryFile(suffix=".vsix", delete=False) as tf:
        tmp_path = Path(tf.name)
    try:
        req = urllib.request.Request(dl_url, headers={"User-Agent": "ExtApp-Studio/1.0"})
        with urllib.request.urlopen(req, timeout=45) as resp, tmp_path.open("wb") as out:
            shutil.copyfileobj(resp, out)
        return add_extension_app(tmp_path, custom_name=str(item.get("displayName") or name or ""))
    finally:
        tmp_path.unlink(missing_ok=True)


@dataclass
class ExtAppEntry:
    """Saved standalone Extension App definition."""

    app_id: str
    name: str
    kind: str  # "extension" | "web_ext"
    extension_paths: list[str] = field(default_factory=list)
    start_url: str = ""
    entry_page: str = ""
    extension_id: str = ""
    description: str = ""
    low_ram: bool = True


def load_apps() -> list[ExtAppEntry]:
    ensure_dirs()
    seed_starter_app()
    if not STORE_FILE.is_file():
        return []
    try:
        raw = json.loads(STORE_FILE.read_text(encoding="utf-8"))
        out: list[ExtAppEntry] = []
        for item in raw if isinstance(raw, list) else []:
            if isinstance(item, dict) and item.get("app_id"):
                out.append(ExtAppEntry(**item))
        return out
    except Exception:
        return []


def save_apps(apps: list[ExtAppEntry]) -> None:
    ensure_dirs()
    tmp = STORE_FILE.with_name(f"{STORE_FILE.name}.tmp")
    tmp.write_text(json.dumps([asdict(a) for a in apps], indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STORE_FILE)


def seed_starter_app() -> None:
    """Seed the bundled Antigem Starter extension app on first run."""
    if STORE_FILE.is_file() or not (STARTER_DIR / "manifest.json").is_file():
        return
    meta = inspect_extension_dir(STARTER_DIR)
    starter = ExtAppEntry(
        app_id="antigem-starter",
        name=meta["name"],
        kind="extension",
        extension_paths=[str(STARTER_DIR)],
        entry_page=meta["entry_page"],
        extension_id=meta["extension_id"],
        description=meta["description"],
        low_ram=True,
    )
    save_apps([starter])


def add_extension_app(source_path: str | Path, custom_name: str = "", start_url: str = "") -> ExtAppEntry:
    """Register an unpacked folder or `.crx`/`.zip`/`.vsix` package as a standalone App."""
    p = Path(source_path).expanduser().resolve()
    is_vsix = False
    if p.is_file():
        if p.suffix.lower() == ".vsix":
            ext_dir = unpack_vsix_archive(p, slug_hint=custom_name or p.stem)
            is_vsix = True
        else:
            ext_dir = unpack_extension_archive(p, slug_hint=custom_name or p.stem)
    elif p.is_dir():
        ext_dir = p
        is_vsix = (p / "package.json").is_file() and not (p / "manifest.json").is_file()
    else:
        raise FileNotFoundError(f"Extension path not found: {source_path}")

    apps = load_apps()
    if is_vsix:
        meta = inspect_vsix_dir(ext_dir)
        slug = _SAFE_SLUG_RE.sub("-", (custom_name or meta["name"]).lower()).strip("-") or "vsix"
        entry = ExtAppEntry(
            app_id=f"vsix-{slug}-{uuid.uuid4().hex[:5]}",
            name=custom_name.strip() or meta["name"],
            kind="vsix",
            extension_paths=[str(ext_dir)],
            entry_page=meta["version"],
            extension_id=meta["extension_id"],
            description=meta["description"],
            low_ram=True,
        )
    else:
        meta = inspect_extension_dir(ext_dir)
        slug = _SAFE_SLUG_RE.sub("-", (custom_name or meta["name"]).lower()).strip("-") or "extapp"
        entry = ExtAppEntry(
            app_id=f"{slug}-{uuid.uuid4().hex[:5]}",
            name=custom_name.strip() or meta["name"],
            kind="web_ext" if start_url.strip() else "extension",
            extension_paths=[str(ext_dir)],
            start_url=start_url.strip(),
            entry_page=meta["entry_page"],
            extension_id=meta["extension_id"],
            description=meta["description"],
            low_ram=True,
        )
    apps.append(entry)
    save_apps(apps)
    return entry


def add_web_ext_app(name: str, start_url: str, extension_paths: Optional[list[str]] = None) -> ExtAppEntry:
    """Create a standalone app opening `start_url` (e.g. Gemini/Web Store) with selected extensions."""
    url = str(start_url or "").strip()
    if not url.startswith(("http://", "https://", "chrome://", "chrome-extension://")):
        raise ValueError("Start URL must begin with http:// or https://")
    apps = load_apps()
    slug = _SAFE_SLUG_RE.sub("-", (name or "webapp").lower()).strip("-") or "webapp"
    entry = ExtAppEntry(
        app_id=f"{slug}-{uuid.uuid4().hex[:5]}",
        name=(name or url).strip(),
        kind="web_ext",
        extension_paths=[str(Path(x).expanduser().resolve()) for x in (extension_paths or []) if x],
        start_url=url,
        description=f"Web + Extension App ({url})",
        low_ram=True,
    )
    apps.append(entry)
    save_apps(apps)
    return entry


def remove_app(app_id: str) -> bool:
    apps = load_apps()
    kept = [a for a in apps if a.app_id != app_id]
    if len(kept) == len(apps):
        return False
    save_apps(kept)
    return True


def _resolve_loaded_ext_id_from_profile(profile_dir: Path, ext_path: Path) -> str:
    """Read Chrome's own assigned extension ID from Default/Preferences when present."""
    pref = profile_dir / "Default" / "Preferences"
    if not pref.is_file():
        return ""
    try:
        data = json.loads(pref.read_text(encoding="utf-8"))
        settings = ((data.get("extensions") or {}).get("settings") or {})
        want = os.path.realpath(str(ext_path))
        for eid, info in settings.items():
            if isinstance(info, dict) and os.path.realpath(str(info.get("path") or "")) == want:
                return str(eid)
    except Exception:
        pass
    return ""


def _prepare_isolated_codium_profile(app: ExtAppEntry, profile_dir: Path) -> tuple[Path, Path, Path]:
    """Create an isolated VSCodium userdata, slim empty workspace, and single-extension dir."""
    userdata = profile_dir / "userdata"
    extdir = profile_dir / "extdir"
    empty_ws = profile_dir / "workspace"
    user_cfg_dir = userdata / "User"
    user_cfg_dir.mkdir(parents=True, exist_ok=True)
    extdir.mkdir(parents=True, exist_ok=True)
    empty_ws.mkdir(parents=True, exist_ok=True)

    settings_file = user_cfg_dir / "settings.json"
    if not settings_file.is_file():
        settings_file.write_text(json.dumps({
            "workbench.startupEditor": "none",
            "window.menuBarVisibility": "compact",
            "workbench.statusBar.visible": False,
            "workbench.enableExperiments": False,
            "workbench.tips.enabled": False,
            "editor.minimap.enabled": False,
            "extensions.autoUpdate": False,
            "extensions.autoCheckUpdates": False,
            "extensions.ignoreRecommendations": True,
            "telemetry.telemetryLevel": "off",
            "git.enabled": False,
            "search.followSymlinks": False,
            "typescript.disableAutomaticTypeAcquisition": True,
            "files.watcherExclude": {"**/.git/**": True, "**/node_modules/**": True},
        }, indent=2), encoding="utf-8")

    # Link only the extension(s) belonging to this app so zero extra extensions load
    for raw_p in app.extension_paths:
        src = Path(raw_p).expanduser().resolve()
        if not src.is_dir():
            continue
        link_path = extdir / src.name
        if not link_path.exists():
            try:
                os.symlink(src, link_path, target_is_directory=True)
            except OSError:
                shutil.copytree(src, link_path, dirs_exist_ok=True)
    return userdata, extdir, empty_ws


def build_launch_command(app: ExtAppEntry, browser_bin: Optional[str] = None) -> list[str]:
    """Build isolated standalone launch command (Chromium App or Single-Extension VSCodium)."""
    ensure_dirs()
    profile_dir = PROFILES_DIR / app.app_id
    profile_dir.mkdir(parents=True, exist_ok=True)

    if app.kind == "vsix":
        codium_exe = browser_bin or find_vscodium_binary()
        if not codium_exe:
            raise RuntimeError("VSCodium/VS Code binary not found (codium / code).")
        userdata, extdir, empty_ws = _prepare_isolated_codium_profile(app, profile_dir)
        cmd = [
            codium_exe,
            f"--user-data-dir={userdata}",
            f"--extensions-dir={extdir}",
            "--new-window",
            "--disable-telemetry",
            "--disable-gpu-vsync",
            str(empty_ws),
        ]
        if app.low_ram:
            cmd.extend(["--disable-gpu", "--js-flags=--max-old-space-size=384"])
        return cmd

    exe = browser_bin or find_chromium_binary()
    if not exe:
        raise RuntimeError(
            "Google Chrome or Chromium executable not found. Install google-chrome or chromium."
        )

    profile_dir = PROFILES_DIR / app.app_id
    profile_dir.mkdir(parents=True, exist_ok=True)

    valid_exts = [str(Path(p).resolve()) for p in app.extension_paths if Path(p).is_dir()]
    target_url = app.start_url.strip()
    if not target_url and valid_exts:
        primary = Path(valid_exts[0])
        ext_id = _resolve_loaded_ext_id_from_profile(profile_dir, primary) or app.extension_id or compute_extension_id(primary)
        page = app.entry_page.lstrip("/")
        if page:
            target_url = f"chrome-extension://{ext_id}/{page}"
        else:
            target_url = f"chrome://extensions/?id={ext_id}"
    if not target_url:
        target_url = "chrome://extensions/"

    cmd = [
        exe,
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--disable-background-networking",
        f"--app={target_url}",
    ]
    if valid_exts:
        cmd.append(f"--load-extension={','.join(valid_exts)}")
    if app.low_ram:
        cmd.extend(["--renderer-process-limit=2", "--disable-gpu-vsync"])
    return cmd


def launch_app(app: ExtAppEntry) -> subprocess.Popen:
    """Spawn the standalone extension app window asynchronously."""
    cmd = build_launch_command(app)
    return subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def export_desktop_shortcut(app: ExtAppEntry, dest_dir: Optional[Path] = None) -> Path:
    """Create a standalone `.desktop` launcher for running this extension directly as an app."""
    out_dir = Path(dest_dir or (Path.home() / "Desktop"))
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = build_launch_command(app)
    exec_line = " ".join(f'"{arg}"' if " " in arg else arg for arg in cmd)
    desk = out_dir / f"extapp-{app.app_id}.desktop"
    desk.write_text(
        "[Desktop Entry]\n"
        "Version=1.0\n"
        "Type=Application\n"
        f"Name={app.name}\n"
        f"Comment={app.description or 'Standalone Extension App via ExtApp Studio'}\n"
        f"Exec={exec_line}\n"
        "Icon=applications-internet\n"
        "Terminal=false\n"
        "Categories=Utility;Network;\n",
        encoding="utf-8",
    )
    desk.chmod(0o755)
    return desk
