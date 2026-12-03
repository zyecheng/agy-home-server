# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""3-repo Git operations with untrusted-working-tree diff extraction and atomic host commits.

SECURITY INVARIANT:
The host NEVER invokes `git` inside an untrusted sandbox run directory (blocking malicious
`.git/config`, `.git/hooks/`, `core.fsmonitor`, or `core.sshCommand` vectors). Instead, the
host compares regular working-tree files directly (ignoring `.git/` and rejecting symlinks),
stages clean file payloads into a trusted staging dir, and runs `git commit` exclusively on
the canonical host repository.
"""

from __future__ import annotations

import difflib
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import atomic_write_bytes, safe_read_bytes

REPO_NAMES = ("workspace", "state", "output")
MAX_DIFF_CHARS = 120_000
MAX_FILE_BYTES_DEFAULT = 2 * 1024 * 1024  # 2 MiB per file


class GitOpsError(RuntimeError):
    """Raised when a Git or working-tree operation fails."""


@dataclass(frozen=True)
class FileChange:
    rel_path: str
    action: str  # "upsert" | "delete"
    is_binary: bool = False
    size_bytes: int = 0
    is_executable: bool = False


@dataclass
class RepoDiff:
    repo_name: str
    changes: list[FileChange] = field(default_factory=list)
    symlinks: list[str] = field(default_factory=list)
    special_files: list[str] = field(default_factory=list)
    oversized_files: list[str] = field(default_factory=list)
    unified_diff: str = ""

    @property
    def has_changes(self) -> bool:
        return bool(
            self.changes or self.symlinks or self.special_files or self.oversized_files
        )


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_AUTHOR_NAME", "Mission Control")
    env.setdefault("GIT_AUTHOR_EMAIL", "missions@localhost")
    env.setdefault("GIT_COMMITTER_NAME", "Mission Control")
    env.setdefault("GIT_COMMITTER_EMAIL", "missions@localhost")
    return env


def _run_git(repo_dir: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "-C", str(repo_dir), *args]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
        timeout=60,
    )
    if check and proc.returncode != 0:
        raise GitOpsError(f"git {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr.strip()}")
    return proc


def _rmtree_force(path: Path) -> None:
    """Remove a directory tree, clearing read-only bits (e.g., Windows `.git/objects`)."""
    if not path.exists():
        return

    def _on_err(func: Any, fpath: str, _exc: Any) -> None:
        try:
            os.chmod(fpath, stat.S_IWRITE | stat.S_IREAD)
            func(fpath)
        except OSError:
            pass

    shutil.rmtree(path, onerror=_on_err)


def ensure_git_repo(
    repo_dir: Path,
    *,
    initial_files: dict[str, str] | None = None,
    initial_commit_message: str = "Initial commit",
) -> str:
    """Initialize a Git repo if missing and ensure an initial commit exists. Returns HEAD SHA."""
    if repo_dir.is_symlink():
        raise GitOpsError(f"Refusing symlink repo directory: {repo_dir}")
    repo_dir.mkdir(parents=True, exist_ok=True)
    if not (repo_dir / ".git").exists():
        # Try -b main, fall back for older git versions
        res = _run_git(repo_dir, ["init", "-b", "main"], check=False)
        if res.returncode != 0:
            _run_git(repo_dir, ["init"])
        _run_git(repo_dir, ["config", "user.name", "Mission Control"])
        _run_git(repo_dir, ["config", "user.email", "missions@localhost"])
        _run_git(repo_dir, ["config", "core.autocrlf", "false"])

    if initial_files:
        for rel, content in initial_files.items():
            target = _safe_repo_child(repo_dir, rel)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(target, content.encode("utf-8"), mode=0o644)

    head = get_head_sha(repo_dir)
    if not head:
        _run_git(repo_dir, ["add", "-A"])
        status = _run_git(repo_dir, ["status", "--porcelain"]).stdout.strip()
        if status:
            _run_git(repo_dir, ["commit", "-m", initial_commit_message])
        else:
            _run_git(repo_dir, ["commit", "--allow-empty", "-m", initial_commit_message])
        head = get_head_sha(repo_dir)
    return head


def get_head_sha(repo_dir: Path) -> str:
    if not (repo_dir / ".git").exists():
        return ""
    proc = _run_git(repo_dir, ["rev-parse", "HEAD"], check=False)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def get_log(repo_dir: Path, *, limit: int = 20) -> list[dict[str, str]]:
    if not get_head_sha(repo_dir):
        return []
    lim = max(1, min(100, int(limit)))
    fmt = "%H%x1f%aI%x1f%s"
    proc = _run_git(repo_dir, ["log", f"-n{lim}", f"--format={fmt}"], check=False)
    if proc.returncode != 0:
        return []
    out: list[dict[str, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\x1f", 2)
        if len(parts) == 3:
            out.append({"sha": parts[0], "date": parts[1], "subject": parts[2]})
    return out


def list_repo_files(repo_dir: Path) -> list[str]:
    """Return sorted relative POSIX paths of regular files in repo_dir (excluding .git)."""
    files: list[str] = []
    if not repo_dir.is_dir() or repo_dir.is_symlink():
        return files
    for root, dirs, filenames in os.walk(repo_dir, followlinks=False):
        root_p = Path(root)
        # Prune .git and any symlinked directories
        dirs[:] = sorted(
            d for d in dirs if d != ".git" and not (root_p / d).is_symlink()
        )
        for fn in sorted(filenames):
            fp = root_p / fn
            if fp.is_symlink():
                continue
            rel = fp.relative_to(repo_dir).as_posix()
            files.append(rel)
    return sorted(files)


def _safe_repo_child(repo_dir: Path, rel_path: str) -> Path:
    raw = (rel_path or "").replace("\\", "/")
    if not raw or raw.startswith("/") or "\x00" in raw:
        raise GitOpsError(f"Unsafe relative repo path: {rel_path!r}")
    norm = raw.rstrip("/")
    parts = [p for p in norm.split("/") if p]
    if (
        not parts
        or any(p in (".", "..") for p in parts)
        or parts[0] == ".git"
        or ":" in parts[0]
    ):
        raise GitOpsError(f"Unsafe relative repo path: {rel_path!r}")
    candidate = repo_dir.joinpath(*parts)
    resolved_base = repo_dir.resolve()
    # Walk ancestors to refuse any symlink component
    cur = repo_dir
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise GitOpsError(f"Refusing symlink component in path: {rel_path!r}")
    if not candidate.resolve().is_relative_to(resolved_base):
        raise GitOpsError(f"Path escapes repository root: {rel_path!r}")
    return candidate


def shallow_clone_repo(src_repo: Path, dst_dir: Path) -> None:
    """Create an isolated depth-1 shallow clone of src_repo with origin remote removed."""
    if src_repo.is_symlink() or not (src_repo / ".git").exists():
        raise GitOpsError(f"Invalid source git repository: {src_repo}")
    if dst_dir.exists():
        _rmtree_force(dst_dir)
    dst_dir.parent.mkdir(parents=True, exist_ok=True)
    # Use file:// URI so Git honors `--depth 1` for local repositories
    src_uri = src_repo.resolve().as_uri()
    proc = subprocess.run(
        [
            "git",
            "clone",
            "-c",
            "core.autocrlf=false",
            "--depth",
            "1",
            "--no-hardlinks",
            "--quiet",
            src_uri,
            str(dst_dir),
        ],
        capture_output=True,
        text=True,
        env=_git_env(),
        timeout=60,
    )
    if proc.returncode != 0:
        raise GitOpsError(f"git clone failed: {proc.stderr.strip()}")
    # Strip origin remote so sandboxed commands can never push back to canonical repo
    _run_git(dst_dir, ["remote", "remove", "origin"], check=False)
    _run_git(dst_dir, ["config", "user.name", "Mission Worker"])
    _run_git(dst_dir, ["config", "user.email", "worker@localhost"])
    _run_git(dst_dir, ["config", "core.autocrlf", "false"])


def copy_repo_snapshot_readonly(src_repo: Path, dst_dir: Path, *, max_file_bytes: int = MAX_FILE_BYTES_DEFAULT) -> None:
    """Copy regular non-symlink working-tree files (excluding `.git/`) into a read-only snapshot dir."""
    if dst_dir.exists():
        _rmtree_force(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    files, _sym, _spec, _over = _scan_tree(src_repo, max_file_bytes=max_file_bytes)
    for rel, (data, _is_exec) in files.items():
        target = _safe_repo_child(dst_dir, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, data, mode=0o444)


def _is_likely_binary(data: bytes) -> bool:
    if not data:
        return False
    if b"\x00" in data[:8192]:
        return True
    try:
        data.decode("utf-8")
        return False
    except UnicodeDecodeError:
        return True


def _scan_tree(
    root_dir: Path,
    *,
    max_file_bytes: int,
) -> tuple[dict[str, tuple[bytes, bool]], list[str], list[str], list[str]]:
    """Walk root_dir without following symlinks, skipping top-level `.git`.

    Returns `(regular_files_map, symlinks, special_files, oversized_files)` where
    `regular_files_map[rel_posix] = (raw_bytes, is_executable)`.
    """
    reg: dict[str, tuple[bytes, bool]] = {}
    symlinks: list[str] = []
    specials: list[str] = []
    oversized: list[str] = []

    if not root_dir.exists():
        return reg, symlinks, specials, oversized

    for cur_root, dirs, files in os.walk(root_dir, followlinks=False):
        cur_p = Path(cur_root)
        is_top = cur_p == root_dir
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            if is_top and d == ".git":
                continue
            dp = cur_p / d
            rel_d = dp.relative_to(root_dir).as_posix()
            if dp.is_symlink():
                symlinks.append(rel_d)
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fn in sorted(files):
            fp = cur_p / fn
            rel = fp.relative_to(root_dir).as_posix()
            if fp.is_symlink():
                symlinks.append(rel)
                continue
            try:
                st = os.lstat(fp)
            except OSError:
                specials.append(rel)
                continue
            if not stat.S_ISREG(st.st_mode):
                specials.append(rel)
                continue
            if st.st_size > max_file_bytes:
                oversized.append(rel)
                continue
            data = safe_read_bytes(fp, max_bytes=max_file_bytes)
            if data is None:
                continue
            is_exec = bool(os.name != "nt" and (st.st_mode & 0o111))
            reg[rel] = (data, is_exec)

    return reg, symlinks, specials, oversized


def extract_clean_working_tree_diff(
    repo_name: str,
    canonical_repo: Path,
    candidate_repo: Path,
    *,
    max_file_bytes: int = MAX_FILE_BYTES_DEFAULT,
    max_diff_chars: int = MAX_DIFF_CHARS,
) -> tuple[RepoDiff, dict[str, bytes]]:
    """Diff canonical_repo vs candidate_repo strictly via working-tree regular files (0 git calls on candidate).

    Returns `(RepoDiff, upserted_bytes_by_rel_path)`.
    """
    base_files, _bs, _bsp, _bo = _scan_tree(canonical_repo, max_file_bytes=max_file_bytes)
    cand_files, symlinks, specials, oversized = _scan_tree(
        candidate_repo, max_file_bytes=max_file_bytes
    )

    changes: list[FileChange] = []
    upserted_payloads: dict[str, bytes] = {}
    diff_chunks: list[str] = []
    diff_len = 0

    all_paths = sorted(set(base_files.keys()) | set(cand_files.keys()))
    for rel in all_paths:
        in_base = rel in base_files
        in_cand = rel in cand_files

        if in_base and not in_cand:
            base_bytes, _ = base_files[rel]
            is_bin = _is_likely_binary(base_bytes)
            changes.append(
                FileChange(rel_path=rel, action="delete", is_binary=is_bin, size_bytes=0)
            )
            if diff_len < max_diff_chars:
                if is_bin:
                    chunk = f"--- a/{rel}\n+++ /dev/null\n[binary file deleted: {len(base_bytes)} bytes]\n"
                else:
                    old_lines = base_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
                    chunk = "".join(
                        difflib.unified_diff(old_lines, [], fromfile=f"a/{rel}", tofile="/dev/null")
                    )
                diff_chunks.append(chunk)
                diff_len += len(chunk)
            continue

        if in_cand:
            cand_bytes, cand_exec = cand_files[rel]
            base_bytes, base_exec = base_files[rel] if in_base else (None, False)
            if base_bytes is not None and base_bytes == cand_bytes and base_exec == cand_exec:
                continue
            mode_only_change = base_bytes is not None and base_bytes == cand_bytes and base_exec != cand_exec
            is_bin = _is_likely_binary(cand_bytes) or (
                base_bytes is not None and _is_likely_binary(base_bytes)
            )
            changes.append(
                FileChange(
                    rel_path=rel,
                    action="upsert",
                    is_binary=is_bin,
                    size_bytes=len(cand_bytes),
                    is_executable=cand_exec,
                )
            )
            upserted_payloads[rel] = cand_bytes
            if diff_len < max_diff_chars:
                if mode_only_change:
                    old_m = "0755" if base_exec else "0644"
                    new_m = "0755" if cand_exec else "0644"
                    chunk = f"--- a/{rel}\n+++ b/{rel}\n[mode changed: {old_m} -> {new_m}]\n"
                elif is_bin:
                    chunk = (
                        f"--- {'a/' + rel if in_base else '/dev/null'}\n"
                        f"+++ b/{rel}\n[binary file: {len(cand_bytes)} bytes]\n"
                    )
                else:
                    old_lines = (
                        base_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
                        if base_bytes is not None
                        else []
                    )
                    new_lines = cand_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
                    chunk = "".join(
                        difflib.unified_diff(
                            old_lines,
                            new_lines,
                            fromfile=f"a/{rel}" if in_base else "/dev/null",
                            tofile=f"b/{rel}",
                        )
                    )
                diff_chunks.append(chunk)
                diff_len += len(chunk)

    unified = "".join(diff_chunks)
    if len(unified) > max_diff_chars:
        unified = unified[:max_diff_chars] + "\n... [diff truncated] ...\n"

    return (
        RepoDiff(
            repo_name=repo_name,
            changes=changes,
            symlinks=symlinks,
            special_files=specials,
            oversized_files=oversized,
            unified_diff=unified,
        ),
        upserted_payloads,
    )


def stage_file_ops(
    staging_dir: Path,
    changes: list[FileChange],
    upserted_payloads: dict[str, bytes],
) -> list[dict[str, Any]]:
    """Persist upserted file bytes into a trusted staging dir for deferred [Merge] resolution."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    ops: list[dict[str, Any]] = []
    for idx, ch in enumerate(changes):
        if ch.action == "delete":
            ops.append({"rel_path": ch.rel_path, "action": "delete"})
        else:
            blob_name = f"blob_{idx:04d}.bin"
            atomic_write_bytes(staging_dir / blob_name, upserted_payloads[ch.rel_path], mode=0o600)
            ops.append(
                {
                    "rel_path": ch.rel_path,
                    "action": "upsert",
                    "blob_name": blob_name,
                    "is_executable": ch.is_executable,
                }
            )
    return ops


def apply_staged_ops_and_commit(
    canonical_repo: Path,
    file_ops: list[dict[str, Any]],
    *,
    staging_dir: Path | None = None,
    inline_payloads: dict[str, bytes] | None = None,
    commit_message: str,
) -> str:
    """Apply verified file operations to canonical_repo and commit on host. Returns new HEAD SHA."""
    if not file_ops:
        return get_head_sha(canonical_repo)

    for op in file_ops:
        rel = str(op.get("rel_path") or "")
        action = str(op.get("action") or "")
        target = _safe_repo_child(canonical_repo, rel)
        if action == "delete":
            if target.exists() and not target.is_symlink():
                target.unlink()
        elif action == "upsert":
            if inline_payloads is not None and rel in inline_payloads:
                data = inline_payloads[rel]
            elif staging_dir is not None and op.get("blob_name"):
                bpath = _safe_repo_child(staging_dir, str(op["blob_name"]))
                loaded = safe_read_bytes(bpath, max_bytes=10 * 1024 * 1024)
                if loaded is None:
                    raise GitOpsError(f"Missing staged blob for {rel}")
                data = loaded
            else:
                raise GitOpsError(f"No payload available for {rel}")
            mode = 0o755 if op.get("is_executable") else 0o644
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(target, data, mode=mode)
        else:
            raise GitOpsError(f"Unknown file op action: {action!r}")

    _run_git(canonical_repo, ["add", "-A"])
    status = _run_git(canonical_repo, ["status", "--porcelain"]).stdout.strip()
    if not status:
        return get_head_sha(canonical_repo)
    clean_msg = (commit_message or "Mission update").strip()[:500]
    _run_git(canonical_repo, ["commit", "-m", clean_msg])
    return get_head_sha(canonical_repo)
