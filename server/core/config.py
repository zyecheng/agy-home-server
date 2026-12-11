# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Configuration loader, safe file persistence, and localhost IPC helpers for v3."""

from __future__ import annotations

import json
import os
import secrets
import stat
import tempfile
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
DEFAULT_TELEGRAM_API_BASE_URL = "https://api.telegram.org"
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
MAX_SAFE_READ_BYTES = 2 * 1024 * 1024  # 2 MiB


def validate_telegram_api_base_url(raw: str) -> str:
    """Allow only official Telegram API HTTPS or loopback HTTP (for local E2E tests)."""
    url = (raw or DEFAULT_TELEGRAM_API_BASE_URL).strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.params or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError(
            f"Refusing TELEGRAM_API_BASE_URL '{url}'; must not include userinfo, query, or fragment"
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in TELEGRAM_API_BASE_URL '{url}'") from exc
    if (
        parsed.scheme == "https"
        and parsed.hostname == "api.telegram.org"
        and not parsed.path
        and port in (None, 443)
    ):
        return url
    if parsed.scheme == "http" and parsed.hostname in _LOOPBACK_HOSTS and not parsed.path:
        return url
    raise ValueError(
        f"Refusing TELEGRAM_API_BASE_URL '{url}'; must be https://api.telegram.org or loopback http://"
    )


def _safe_exists(path: Path) -> bool:
    """Return True if path exists, returning False on PermissionError/OSError (e.g. root-only 0700 dir)."""
    try:
        return path.exists()
    except OSError:
        return False


def resolve_credentials_dir(repo_root: Path) -> Path:
    """Resolve the dedicated credentials directory (default: `<base_dir>/credentials`)."""
    env_override = os.environ.get("AGY_CREDENTIALS_DIR", "").strip()
    if env_override:
        return Path(env_override)
    return repo_root.parent / "credentials"


def resolve_env_file(repo_root: Path) -> Path | None:
    """Resolve optional BRIDGE_ENV_FILE consistently across daemon, hooks, and CLI."""
    env_override = os.environ.get("BRIDGE_ENV_FILE")
    if env_override is not None:
        return Path(env_override) if env_override.strip() else None
    cred_dir = resolve_credentials_dir(repo_root)
    cred_env = cred_dir / ".env"
    if os.environ.get("AGY_CREDENTIALS_DIR", "").strip() or _safe_exists(cred_env):
        return cred_env
    legacy_env = repo_root / ".env"
    if _safe_exists(legacy_env):
        return legacy_env
    return cred_env if _safe_exists(cred_dir) else legacy_env


def _resolve_default_ipc_token_path(
    db_path: Path, *, db_path_overridden: bool
) -> Path:
    """Resolve default ipc.token path (preferring systemd RuntimeDirectory outside base_dir)."""
    if not db_path_overridden:
        rt_dir = os.environ.get("RUNTIME_DIRECTORY", "").strip()
        if rt_dir:
            return Path(rt_dir) / "ipc.token"
        if os.name != "nt":
            systemd_rt = Path("/run/agy-telegram/ipc.token")
            if _safe_exists(systemd_rt):
                return systemd_rt
    return db_path.parent / "ipc.token"


def parse_dotenv(path: Path) -> dict[str, str]:
    """Parse a KEY=VALUE .env file into a dict without mutating os.environ."""
    values: dict[str, str] = {}
    try:
        if not path.exists():
            return values
        raw_text = path.read_text(encoding="utf-8")
    except (PermissionError, OSError):
        return values
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        k = key.strip()
        if k:
            values[k] = value.strip().strip('"').strip("'")
    return values


def _parse_int_set(raw: str) -> frozenset[int]:
    return frozenset(int(x.strip()) for x in raw.split(",") if x.strip())


def _parse_str_set(raw: str) -> frozenset[str]:
    return frozenset(x.strip().lower() for x in raw.split(",") if x.strip())


def _parse_optional_int(raw: str | None) -> int | None:
    s = (raw or "").strip()
    return int(s) if s else None


def _parse_int(raw: str | None, default: int) -> int:
    s = (raw or "").strip()
    return int(s) if s else default


def _parse_float(raw: str | None, default: float) -> float:
    s = (raw or "").strip()
    return float(s) if s else default


def format_loopback_url_host(host: str) -> str:
    clean = (host or "127.0.0.1").strip()
    if clean not in _LOOPBACK_HOSTS:
        raise ValueError(f"Refusing non-loopback BRIDGE_IPC_HOST '{clean}'; must be loopback")
    return f"[{clean}]" if ":" in clean else clean


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    mode: int = 0o600,
    exclusive: bool = False,
) -> Path:
    """Atomically write bytes with O_NOFOLLOW, mode, and fsync."""
    if path.parent.is_symlink():
        raise ValueError(f"Refusing symlink parent directory: {path.parent}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"Refusing symlink target file: {path}")
    write_target = (
        path if exclusive else (path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW
    fd = os.open(str(write_target), flags, mode)
    try:
        try:
            os.fchmod(fd, mode)
        except AttributeError:
            pass
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if not exclusive:
            os.replace(write_target, path)
    except Exception:
        try:
            write_target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def atomic_write_json(
    path: Path,
    payload: dict[str, Any],
    *,
    mode: int = 0o600,
    exclusive: bool = False,
) -> Path:
    encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    return atomic_write_bytes(path, encoded, mode=mode, exclusive=exclusive)


def safe_read_bytes(path: Path, *, max_bytes: int = MAX_SAFE_READ_BYTES) -> bytes | None:
    """Read a regular file safely with O_NOFOLLOW, O_NONBLOCK, S_ISREG, and byte cap."""
    if path.is_symlink():
        raise ValueError(f"Refusing symlink file: {path}")
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"Cannot safely open {path.name}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refusing non-regular file: {path.name}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"File {path.name} exceeds {max_bytes:,}-byte limit")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def safe_read_text(path: Path, *, max_bytes: int = MAX_SAFE_READ_BYTES) -> str | None:
    raw = safe_read_bytes(path, max_bytes=max_bytes)
    if raw is None:
        return None
    return raw.decode("utf-8", errors="replace")


def safe_read_json(path: Path, *, max_bytes: int = MAX_SAFE_READ_BYTES) -> dict[str, Any] | None:
    raw = safe_read_bytes(path, max_bytes=max_bytes)
    if raw is None:
        return None
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Corrupt JSON in {path.name}: {exc}") from exc
    if not isinstance(obj, dict):
        raise ValueError(f"Expected JSON object in {path.name}")
    return obj


def ensure_ipc_token(token_path: Path) -> str:
    """Read or atomically create a 0600 shared secret for localhost IPC auth."""
    if token_path.exists():
        existing = token_path.read_text(encoding="utf-8").strip()
        if existing:
            try:
                os.chmod(token_path, 0o600)
            except OSError:
                pass
            return existing
    token = secrets.token_hex(32)
    atomic_write_bytes(token_path, (token + "\n").encode("utf-8"), mode=0o600)
    return token


def load_ipc_client_settings(repo_root: Path) -> tuple[str, int, Path, float]:
    """Load validated loopback IPC settings for hooks & CLI."""
    env_file = resolve_env_file(repo_root)
    env_vals = parse_dotenv(env_file) if env_file is not None else {}

    def _get(key: str, default: str) -> str:
        val = os.environ.get(key)
        if val is not None and val != "":
            return val.strip()
        fval = env_vals.get(key)
        if fval is not None and fval != "":
            return fval.strip()
        return default

    url_host = format_loopback_url_host(_get("BRIDGE_IPC_HOST", "127.0.0.1"))
    ipc_port = int(_get("BRIDGE_IPC_PORT", "8765"))
    raw_db_path = _get("BRIDGE_DB_PATH", "")
    db_path = Path(raw_db_path) if raw_db_path else (repo_root / "data" / "bridge.db")
    raw_token_path = _get("BRIDGE_IPC_TOKEN_PATH", "")
    token_path = (
        Path(raw_token_path)
        if raw_token_path
        else _resolve_default_ipc_token_path(db_path, db_path_overridden=bool(raw_db_path))
    )
    approval_timeout = max(0.05, _parse_float(_get("APPROVAL_TIMEOUT_SECONDS", "120"), 120.0))
    return url_host, ipc_port, token_path, approval_timeout


def post_bridge_ipc(
    ipc_host: str,
    ipc_port: int,
    token_path: Path,
    endpoint: str,
    payload: dict[str, Any],
    *,
    method: str = "POST",
    timeout: float = 30.0,
) -> tuple[int, dict[str, Any]]:
    """Send authenticated JSON to localhost Core IPC (bypassing ambient HTTP_PROXY)."""
    raw_host = ipc_host.strip("[]")
    url_host = format_loopback_url_host(raw_host)
    if not token_path.exists():
        return 0, {"status": "error", "error": "ipc_token_missing"}
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return 0, {"status": "error", "error": f"ipc_token_unreadable: {exc}"}
    if not token:
        return 0, {"status": "error", "error": "ipc_token_empty"}

    path = endpoint if endpoint.startswith("/") else f"/{endpoint}"
    headers = {"X-Bridge-Token": token}
    body: bytes | None = None
    if method.upper() != "GET":
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"http://{url_host}:{int(ipc_port)}{path}",
        data=body,
        headers=headers,
        method=method.upper(),
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return int(resp.status), parsed if isinstance(parsed, dict) else {"raw": parsed}
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
        except Exception:
            parsed = {"status": "error", "error": f"http_{exc.code}"}
        return int(exc.code), parsed if isinstance(parsed, dict) else {"status": "error"}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, {"status": "error", "error": f"ipc_network_error: {exc}"}


@dataclass(frozen=True)
class ServerConfig:
    missions_dir: Path
    db_path: Path
    ipc_host: str
    ipc_port: int
    ipc_token_path: Path
    agy_bin: str
    agy_model: str
    agy_brain_dir: Path
    agy_timeout_seconds: int
    timezone_name: str
    runs_tmp_dir: Path
    max_concurrent_runs: int = 2
    scheduler_poll_seconds: float = 30.0
    scrutinizer_timeout_seconds: int = 120
    overseer_timeout_seconds: int = 120
    pending_merge_ttl_seconds: int = 7 * 86400
    tailscale_allowed_users: frozenset[str] = frozenset()
    telegram_bot_token: str = ""
    allowed_user_ids: frozenset[int] = frozenset()
    allowed_chat_ids: frozenset[int] = frozenset()
    watcher_forum_chat_id: int | None = None
    telegram_api_base_url: str = DEFAULT_TELEGRAM_API_BASE_URL
    approval_timeout_seconds: float = 120.0
    max_inline_chars: int = 3500
    use_agy_sandbox: bool = True
    alpha_dir: Path | None = None
    base_dir: Path | None = None
    credentials_dir: Path | None = None

    @property
    def effective_alpha_dir(self) -> Path:
        """Chief-of-Staff UI workspace (`~/alpha/`, outside `~/missions/`)."""
        return self.alpha_dir if self.alpha_dir is not None else (self.missions_dir.parent / "alpha")

    @property
    def effective_base_dir(self) -> Path | None:
        """Relocated periodic-missions base directory (e.g. `~/agy-periodic-agent-tasks`), if distinct from `$HOME`."""
        home = Path.home().resolve()
        if self.base_dir is not None:
            try:
                resolved = self.base_dir.resolve()
                if resolved != home and resolved != resolved.parent:
                    return self.base_dir
            except OSError:
                return self.base_dir
        try:
            m_parent = self.missions_dir.parent.resolve()
            a_parent = self.effective_alpha_dir.parent.resolve()
            if m_parent == a_parent and m_parent != home and m_parent != m_parent.parent:
                return self.missions_dir.parent
        except OSError:
            pass
        return None

    @property
    def effective_credentials_dir(self) -> Path:
        """Dedicated credentials directory (strictly denied to all agent sessions)."""
        if self.credentials_dir is not None:
            return self.credentials_dir
        if self.base_dir is not None:
            return self.base_dir / "credentials"
        return self.missions_dir.parent / "credentials"

    @property
    def effective_bridge_read_roots(self) -> list[Path]:
        """Read roots auto-approved for interactive Alpha sessions (credentials always excluded by hook)."""
        roots: list[Path] = []
        seen: set[str] = set()

        def _add(p: Path) -> None:
            s = str(p)
            if s not in seen:
                seen.add(s)
                roots.append(p)

        base = self.effective_base_dir
        if base is not None:
            _add(base)
        _add(self.effective_alpha_dir)
        _add(self.missions_dir)
        if base is None:
            _add(Path(__file__).resolve().parent.parent.parent)
        return roots

    @property
    def alpha_workspace(self) -> Path:
        """Workspace path for Chief-of-Staff UI turns."""
        return self.effective_alpha_dir

    @property
    def profile_path(self) -> Path:
        return self.missions_dir / "profile.md"

    @property
    def taste_log_path(self) -> Path:
        return self.missions_dir / "taste_log.md"

    @property
    def shared_rules_path(self) -> Path:
        return self.missions_dir / "GEMINI.md"

    @property
    def staging_merges_dir(self) -> Path:
        return self.db_path.parent / "staged_merges"

    @classmethod
    def from_env(
        cls, env_file: Path | None = None, *, repo_root: Path | None = None
    ) -> "ServerConfig":
        file_vals = parse_dotenv(env_file) if env_file is not None else {}

        def get(key: str, default: str = "") -> str:
            if key in os.environ and os.environ[key] != "":
                return os.environ[key]
            if key in file_vals and file_vals[key] != "":
                return file_vals[key]
            return default

        home = Path.home()
        root = repo_root or Path(__file__).resolve().parent.parent.parent
        ipc_host = get("BRIDGE_IPC_HOST", "127.0.0.1").strip()
        format_loopback_url_host(ipc_host)

        raw_db_path = get("BRIDGE_DB_PATH", "").strip()
        db_path = Path(raw_db_path) if raw_db_path else (root / "data" / "bridge.db")
        raw_token_path = get("BRIDGE_IPC_TOKEN_PATH", "").strip()
        ipc_token_path = (
            Path(raw_token_path)
            if raw_token_path
            else _resolve_default_ipc_token_path(db_path, db_path_overridden=bool(raw_db_path))
        )
        base_dir_raw = get("AGY_BASE_DIR", "").strip()
        base_dir = Path(base_dir_raw) if base_dir_raw else None
        cred_dir_raw = get("AGY_CREDENTIALS_DIR", "").strip()
        credentials_dir = Path(cred_dir_raw) if cred_dir_raw else (
            (base_dir / "credentials") if base_dir is not None else resolve_credentials_dir(root)
        )
        default_missions = (
            (base_dir / "missions")
            if base_dir is not None
            else (root.parent / "missions")
            if (root.parent / "missions").is_dir()
            else (home / "missions")
        )
        missions_dir = Path(get("MISSIONS_DIR", str(default_missions)))
        alpha_dir_raw = get("ALPHA_DIR", "").strip()
        default_alpha = (
            (base_dir / "alpha")
            if base_dir is not None
            else (root.parent / "alpha")
            if (root.parent / "alpha").is_dir()
            else (home / "alpha")
        )
        alpha_dir = Path(alpha_dir_raw) if alpha_dir_raw else default_alpha
        runs_tmp_raw = get("RUNS_TMP_DIR", "").strip()
        runs_tmp_dir = Path(runs_tmp_raw) if runs_tmp_raw else Path(tempfile.gettempdir())
        telegram_api_base_url = validate_telegram_api_base_url(
            get("TELEGRAM_API_BASE_URL", DEFAULT_TELEGRAM_API_BASE_URL)
        )
        use_sandbox_raw = get("USE_AGY_SANDBOX", "1").strip().lower()
        use_agy_sandbox = use_sandbox_raw not in ("0", "false", "no", "off")

        return cls(
            missions_dir=missions_dir,
            db_path=db_path,
            ipc_host=ipc_host,
            ipc_port=_parse_int(get("BRIDGE_IPC_PORT", "8765"), 8765),
            ipc_token_path=ipc_token_path,
            agy_bin=get("AGY_BIN", str(home / ".local/bin/agy")),
            agy_model=get("AGY_MODEL", "").strip(),
            agy_brain_dir=Path(
                get("AGY_BRAIN_DIR", str(home / ".gemini/antigravity-cli/brain"))
            ),
            agy_timeout_seconds=_parse_int(get("AGY_TIMEOUT_SECONDS", "1800"), 1800),
            timezone_name=get("BRIDGE_TIMEZONE", "America/Los_Angeles").strip(),
            runs_tmp_dir=runs_tmp_dir,
            max_concurrent_runs=max(1, min(8, _parse_int(get("MAX_CONCURRENT_RUNS", "2"), 2))),
            scheduler_poll_seconds=max(
                0.5, _parse_float(get("SCHEDULER_POLL_SECONDS", "30"), 30.0)
            ),
            scrutinizer_timeout_seconds=max(
                15, min(600, _parse_int(get("SCRUTINIZER_TIMEOUT_SECONDS", "120"), 120))
            ),
            overseer_timeout_seconds=max(
                15, min(600, _parse_int(get("OVERSEER_TIMEOUT_SECONDS", "120"), 120))
            ),
            pending_merge_ttl_seconds=max(
                60, _parse_int(get("PENDING_MERGE_TTL_SECONDS", str(7 * 86400)), 7 * 86400)
            ),
            tailscale_allowed_users=_parse_str_set(get("TAILSCALE_ALLOWED_USERS", "")),
            telegram_bot_token=get("TELEGRAM_BOT_TOKEN", "").strip(),
            allowed_user_ids=_parse_int_set(get("TELEGRAM_ALLOWED_USER_IDS", "")),
            allowed_chat_ids=_parse_int_set(get("TELEGRAM_ALLOWED_CHAT_IDS", "")),
            watcher_forum_chat_id=_parse_optional_int(get("WATCHER_FORUM_CHAT_ID", "")),
            telegram_api_base_url=telegram_api_base_url,
            approval_timeout_seconds=max(
                0.05, _parse_float(get("APPROVAL_TIMEOUT_SECONDS", "120"), 120.0)
            ),
            max_inline_chars=max(500, _parse_int(get("MAX_INLINE_CHARS", "3500"), 3500)),
            use_agy_sandbox=use_agy_sandbox,
            alpha_dir=alpha_dir,
            base_dir=base_dir,
            credentials_dir=credentials_dir,
        )
