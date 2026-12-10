"""Self-update from the GitHub releases of PalcoLivre.

The flow is: ask GitHub for the latest release, compare it with the running
version, and, if newer, download the release zip, copy it over the install and
restart. Only runs for a source install (the package sits beside a
pyproject.toml), which is how PalcoLivre is installed; a copy living in
site-packages cannot be updated this way and says so.

Safety rules:
- Only https URLs on GitHub hosts are downloaded.
- Zip entries that would escape the install folder are refused.
- The downloaded version must match the release tag.
- Every file about to be replaced is first copied to `.update_backup/`, and put
  back if the copy fails halfway.
- Songs, the virtualenv and git data are never touched.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from pikaraoke.version import __version__

GITHUB_REPO = "HeitorBoracine/PalcoLivre"
RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases"

_ALLOWED_HOSTS = {"api.github.com", "github.com", "codeload.github.com"}
_MAX_DOWNLOAD_BYTES = 300 * 1024 * 1024
_CHECK_CACHE_S = 300

# Top-level names an update must never overwrite or delete.
_PROTECTED = {
    ".git",
    ".venv",
    "venv",
    "musicas",
    "songs",
    "node_modules",
    ".update",
    ".update_backup",
    ".env",
}

_lock = threading.Lock()
_check_cache: dict[str, Any] = {"at": 0.0, "value": None}
_state: dict[str, Any] = {"phase": "idle", "message": "", "progress": 0, "new_version": ""}


# ----------------------------------------------------------------------
# Versions
# ----------------------------------------------------------------------


def parse_version(text: str) -> tuple[int, int, int] | None:
    """'v1.2.3' or '1.2.3-beta' -> (1, 2, 3); None when there is no x.y.z in it."""
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def compare_versions(current: str, latest: str) -> int | None:
    """-1 when current is older than latest, 0 when equal, 1 when newer."""
    a, b = parse_version(current), parse_version(latest)
    if a is None or b is None:
        return None
    return (a > b) - (a < b)


# ----------------------------------------------------------------------
# Where this install lives
# ----------------------------------------------------------------------


def install_root() -> Path | None:
    """The project folder when running from a source install, else None."""
    package_dir = Path(__file__).resolve().parents[1]
    root = package_dir.parent
    if (root / "pyproject.toml").is_file() and (root / "pikaraoke").resolve() == package_dir:
        return root
    return None


# ----------------------------------------------------------------------
# Checking
# ----------------------------------------------------------------------


def _safe_url(url: str) -> bool:
    p = urlparse(url)
    return p.scheme == "https" and (p.hostname or "") in _ALLOWED_HOSTS


def _headers() -> dict[str, str]:
    return {"Accept": "application/vnd.github+json", "User-Agent": "PalcoLivre-Updater"}


def check_for_update(force: bool = False) -> dict[str, Any]:
    """Compare the running version with GitHub's latest release.

    `status` is one of: up_to_date, update_available, ahead (running something
    newer than the latest release), no_release, error.
    """
    now = time.monotonic()
    with _lock:
        cached = _check_cache["value"]
        if not force and cached and now - _check_cache["at"] < _CHECK_CACHE_S:
            return cached

    result: dict[str, Any] = {
        "current_version": __version__,
        "latest_version": None,
        "status": "error",
        "message": "",
        "notes": "",
        "release_url": RELEASES_PAGE,
        "can_install": install_root() is not None,
        "asset_url": None,
    }
    try:
        r = requests.get(RELEASE_API, headers=_headers(), timeout=10)
        if r.status_code == 404:
            result.update(status="no_release", message="Ainda não há nenhuma versão publicada.")
        elif r.status_code != 200:
            result.update(message=f"O GitHub respondeu {r.status_code}. Tente de novo mais tarde.")
        else:
            data = r.json()
            tag = str(data.get("tag_name") or "")
            cmp = compare_versions(__version__, tag)
            asset = next(
                (
                    a.get("browser_download_url")
                    for a in data.get("assets", [])
                    if re.fullmatch(r"PalcoLivre-.*\.zip", str(a.get("name", "")))
                ),
                None,
            )
            result.update(
                latest_version=tag.lstrip("vV"),
                notes=str(data.get("body") or "")[:4000],
                release_url=str(data.get("html_url") or RELEASES_PAGE),
                asset_url=asset or data.get("zipball_url"),
            )
            if cmp is None:
                result.update(message="Não consegui comparar as versões.")
            elif cmp < 0:
                result.update(status="update_available", message=f"Nova versão {tag.lstrip('vV')} disponível.")
            elif cmp == 0:
                result.update(status="up_to_date", message="Você já está na versão mais recente.")
            else:
                result.update(
                    status="ahead",
                    message="Esta versão é mais nova que a última publicada (versão de desenvolvimento).",
                )
    except requests.RequestException as exc:
        logging.warning(f"Update check failed: {exc}")
        result["message"] = "Sem conexão com o GitHub. Verifique a internet."

    with _lock:
        _check_cache.update(at=now, value=result)
    return result


# ----------------------------------------------------------------------
# Applying
# ----------------------------------------------------------------------


def get_state() -> dict[str, Any]:
    with _lock:
        return dict(_state)


def _set(phase: str, message: str, progress: int | None = None, **extra: Any) -> None:
    with _lock:
        _state.update(phase=phase, message=message, **extra)
        if progress is not None:
            _state["progress"] = progress


def start_update() -> tuple[bool, str]:
    """Start downloading and installing the latest release in the background."""
    root = install_root()
    if root is None:
        return False, "Esta instalação não pode se atualizar sozinha (instale pelo código-fonte)."
    with _lock:
        if _state["phase"] in ("downloading", "installing", "deps", "restarting"):
            return False, "Uma atualização já está em andamento."
    info = check_for_update(force=True)
    if info["status"] != "update_available":
        return False, info["message"] or "Nenhuma atualização disponível."
    url = info.get("asset_url") or ""
    if not _safe_url(url):
        return False, "Endereço de download inválido."

    _set("downloading", "Baixando a atualização…", 0, new_version=info["latest_version"])
    threading.Thread(
        target=_run_update, args=(root, url, info["latest_version"]), daemon=True
    ).start()
    return True, "Atualização iniciada."


def _run_update(root: Path, url: str, version: str) -> None:
    work = Path(tempfile.mkdtemp(prefix="palcolivre-update-"))
    try:
        zip_path = work / "release.zip"
        _download(url, zip_path)

        _set("installing", "Instalando…", 55)
        extracted = work / "src"
        top = _extract(zip_path, extracted)
        new_root = extracted / top if top else extracted

        new_version = _read_version(new_root / "pikaraoke" / "version.py")
        if parse_version(new_version or "") != parse_version(version):
            raise RuntimeError(
                f"A versão dentro do pacote ({new_version}) não bate com a publicada ({version})."
            )

        old_pyproject = (root / "pyproject.toml").read_bytes()
        _install_files(root, new_root)

        if (root / "pyproject.toml").read_bytes() != old_pyproject:
            _set("deps", "Atualizando dependências (pode levar alguns minutos)…", 75)
            _install_dependencies(root)

        with _lock:
            _check_cache["value"] = None
        _set("done", f"Atualizado para a versão {version}. Reinicie para usar a nova versão.", 100)
    except Exception as exc:  # noqa: BLE001 - reported to the user, never raised to the thread
        logging.exception("Update failed")
        _set("error", f"Falha na atualização: {exc}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _download(url: str, dest: Path) -> None:
    with requests.get(url, headers=_headers(), stream=True, timeout=30) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                done += len(chunk)
                if done > _MAX_DOWNLOAD_BYTES:
                    raise RuntimeError("O arquivo da atualização é grande demais.")
                f.write(chunk)
                if total:
                    _set("downloading", "Baixando a atualização…", min(50, int(done / total * 50)))


def _extract(zip_path: Path, dest: Path) -> str:
    """Unzip safely and return the single top-level folder name ('' if none)."""
    dest.mkdir(parents=True)
    with zipfile.ZipFile(zip_path) as z:
        names = z.namelist()
        base = dest.resolve()
        for n in names:
            target = (dest / n).resolve()
            if n.startswith(("/", "\\")) or ".." in Path(n).parts or base not in (target, *target.parents):
                raise RuntimeError(f"Arquivo suspeito no pacote: {n}")
        z.extractall(dest)
    tops = {Path(n).parts[0] for n in names if n.strip("/")}
    if len(tops) == 1:
        only = next(iter(tops))
        if (dest / only).is_dir() and not (dest / "pikaraoke").exists():
            return only
    return ""


def _read_version(path: Path) -> str | None:
    try:
        m = re.search(r'__version__\s*=\s*"([^"]+)"', path.read_text(encoding="utf-8"))
        return m.group(1) if m else None
    except OSError:
        return None


def _install_files(root: Path, new_root: Path) -> None:
    """Copy the release over the install, with a backup to undo a half-done copy."""
    backup = root / ".update_backup" / __version__
    if backup.parent.exists():
        shutil.rmtree(backup.parent, ignore_errors=True)
    backup.mkdir(parents=True)

    copied: list[Path] = []
    created: list[Path] = []
    try:
        for src in new_root.rglob("*"):
            if not src.is_file():
                continue
            rel = src.relative_to(new_root)
            if rel.parts[0] in _PROTECTED:
                continue
            dst = root / rel
            if dst.exists():
                bak = backup / rel
                bak.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst, bak)
                copied.append(rel)
            else:
                created.append(rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    except Exception:
        for rel in copied:
            shutil.copy2(backup / rel, root / rel)
        for rel in created:
            (root / rel).unlink(missing_ok=True)
        raise


def _find_uv() -> str | None:
    """uv on PATH, or where its installer puts it (a running app may have a stale PATH)."""
    found = shutil.which("uv")
    if found:
        return found
    home = Path.home()
    for candidate in (
        home / ".local" / "bin" / "uv.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "uv" / "bin" / "uv.exe",
        home / ".local" / "bin" / "uv",
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def _dependency_specs(root: Path) -> list[str] | None:
    """The project's own dependencies, without the project; None when this Python cannot read them."""
    try:
        import tomllib
    except ImportError:  # Python 3.10
        return None
    with open(root / "pyproject.toml", "rb") as f:
        return tomllib.load(f)["project"]["dependencies"]


def _install_dependencies(root: Path) -> None:
    """Install what the release needs, leaving the project's own entry point alone.

    Reinstalling the editable project would replace Scripts/pikaraoke.exe, which
    Windows refuses to do while the app is running from it; the files are already
    in place, so only the third-party packages need installing.
    """
    uv = _find_uv()
    specs = _dependency_specs(root)
    installer = [uv, "pip", "install", "--python", sys.executable] if uv else [
        sys.executable,
        "-m",
        "pip",
        "install",
    ]
    cmd = installer + (specs if specs is not None else ["-e", str(root)])
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=900, cwd=root)
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "").strip().splitlines()[-3:]
        raise RuntimeError("Não consegui atualizar as dependências: " + " ".join(tail))


# ----------------------------------------------------------------------
# Restart
# ----------------------------------------------------------------------

_RELAUNCH_SCRIPT = (
    "import json, subprocess, sys, time\n"
    "time.sleep(float(sys.argv[1]))\n"
    "cmd = json.loads(sys.argv[2])\n"
    "flags = 0\n"
    "if sys.platform == 'win32':\n"
    "    flags = subprocess.CREATE_NEW_CONSOLE | subprocess.CREATE_NEW_PROCESS_GROUP\n"
    "subprocess.Popen(cmd, cwd=sys.argv[3], creationflags=flags, close_fds=True)\n"
)


def relaunch_command() -> list[str]:
    """The command that starts this same app again with the same arguments."""
    return [sys.executable, "-c", "from pikaraoke.cli import main; main()", *sys.argv[1:]]


def spawn_relaunch(delay_s: float = 4.0) -> None:
    """Start a detached helper that launches the app again once this one has exited."""
    root = install_root() or Path.cwd()
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        [sys.executable, "-c", _RELAUNCH_SCRIPT, str(delay_s), json.dumps(relaunch_command()), str(root)],
        creationflags=flags,
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _set("restarting", "Reiniciando o Palco Livre…")
