"""
updater.py - Non-blocking GitHub release update checker for Pravda Translations.
"""

import re
import threading
import logging

import requests
from PyQt6.QtCore import QObject, pyqtSignal

from config import APP_VERSION, GITHUB_REPO, RELEASES_URL

try:
    import certifi
    _CA_BUNDLE = certifi.where()
except Exception:
    _CA_BUNDLE = True

logger = logging.getLogger(__name__)

_NUMERIC_PREFIX_RE = re.compile(r"^[vV]?\s*(\d+(?:\.\d+)*)")


def parse_version(tag: str) -> tuple[int, ...]:
    """
    Extracts numeric version tuple from tags like 'v2.2.0', '2.10.1-beta', or 'v2.1'.
    Ignores suffixes such as '-beta' / '-rc1' / '+build'. Returns () when unparseable.
    """
    if not tag or not isinstance(tag, str):
        return ()
    m = _NUMERIC_PREFIX_RE.match(tag.strip())
    if not m:
        return ()
    return tuple(int(part) for part in m.group(1).split("."))


def is_newer_version(remote_tag: str, local_version: str = APP_VERSION) -> bool:
    """Returns True strictly when remote numeric version > local numeric version."""
    remote = parse_version(remote_tag)
    local = parse_version(local_version)
    if not remote or not local:
        return False
    width = max(len(remote), len(local))
    r_pad = remote + (0,) * (width - len(remote))
    l_pad = local + (0,) * (width - len(local))
    return r_pad > l_pad


def check_latest_release(
    current_version: str = APP_VERSION,
    repo: str = GITHUB_REPO,
    timeout: float = 8.0,
    getter=None,
) -> dict:
    """
    Queries GitHub Releases API for the latest published release.
    Returns dict: {"status": "update_available"|"up_to_date"|"error",
                   "message": str, "latest_version": str|None, "url": str}
    """
    fallback_url = f"https://github.com/{repo}/releases" if repo else RELEASES_URL
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Pravda-Translations/{current_version}",
    }
    http_get = getter or requests.get
    try:
        resp = http_get(api_url, headers=headers, timeout=timeout, verify=_CA_BUNDLE)
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, requests.exceptions.RequestException, OSError) as e:
        logger.info("Update check network error: %s", e)
        return {
            "status": "error",
            "message": "Couldn't reach GitHub. Check your internet connection.",
            "latest_version": None,
            "url": fallback_url,
        }

    code = int(getattr(resp, "status_code", 0) or 0)
    if code == 404:
        return {
            "status": "error",
            "message": "No published releases found on GitHub yet.",
            "latest_version": None,
            "url": fallback_url,
        }
    if code in (403, 429):
        return {
            "status": "error",
            "message": "GitHub rate limit reached. Try again in a few minutes.",
            "latest_version": None,
            "url": fallback_url,
        }
    if code != 200:
        return {
            "status": "error",
            "message": f"GitHub returned HTTP {code}.",
            "latest_version": None,
            "url": fallback_url,
        }

    try:
        data = resp.json()
    except Exception:
        return {
            "status": "error",
            "message": "Couldn't parse GitHub release response.",
            "latest_version": None,
            "url": fallback_url,
        }

    tag = str(data.get("tag_name") or "").strip()
    html_url = str(data.get("html_url") or fallback_url).strip() or fallback_url
    clean_local = str(current_version).lstrip("vV").strip()

    if not tag or not parse_version(tag):
        return {
            "status": "error",
            "message": "No valid version tag found on GitHub.",
            "latest_version": None,
            "url": html_url,
        }

    if is_newer_version(tag, current_version):
        return {
            "status": "update_available",
            "message": f"Update available: {tag}",
            "latest_version": tag,
            "url": html_url,
        }
    return {
        "status": "up_to_date",
        "message": f"You're up to date (v{clean_local})",
        "latest_version": tag,
        "url": html_url,
    }


class UpdateCheckWorker(QObject):
    """Runs check_latest_release on a daemon thread and guards against closed dialogs."""

    finished = pyqtSignal(dict)

    def __init__(self, current_version: str = APP_VERSION, repo: str = GITHUB_REPO, parent=None):
        super().__init__(parent)
        self._current_version = current_version
        self._repo = repo
        self._cancelled = False
        self._thread = None

    def cancel(self):
        self._cancelled = True

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return

        def _run():
            result = check_latest_release(self._current_version, self._repo)
            if self._cancelled:
                return
            try:
                self.finished.emit(result)
            except RuntimeError:
                pass

        self._thread = threading.Thread(target=_run, name="UpdateCheck", daemon=True)
        self._thread.start()
