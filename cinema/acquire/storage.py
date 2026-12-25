"""Single authoritative storage accounting for Add to Plex, qBittorrent, Autopilot, and the UI.

Every storage check in the app reads from this module so free space, the protected reserve floor
(e.g. 1,000 GB), genuinely committed remaining bytes, and speculative queue estimates never contradict
each other or double-count partial transfers already on disk.
"""
from __future__ import annotations

import ctypes
import os
import shutil
from pathlib import Path

from . import release
from .plex import folder_name, release_name

TYPICAL_BYTES = 32_000_000_000       # fallback estimate for a standard film with no candidates yet
LIGHT_BYTES = 16_000_000_000         # fallback estimate for a light-tier film with no candidates yet
COMMITTED_STATUSES = {"downloading"}
SPECULATIVE_STATUSES = {"queued", "looking", "adding"}

if os.name == "nt":
    _GetCompressedFileSizeW = ctypes.windll.kernel32.GetCompressedFileSizeW
    _GetCompressedFileSizeW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)]
    _GetCompressedFileSizeW.restype = ctypes.c_uint32
else:
    _GetCompressedFileSizeW = None


def allocated_bytes(path: str | Path) -> int:
    """Actual bytes currently allocated on disk for ``path`` (accounts for NTFS sparse files cleanly).
    Returns 0 if the file does not exist or cannot be inspected."""
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return 0
    if not p.is_file():
        return 0
    if _GetCompressedFileSizeW is not None:
        try:
            hi = ctypes.c_uint32(0)
            lo = _GetCompressedFileSizeW(str(p), ctypes.byref(hi))
            if lo != 0xFFFFFFFF or ctypes.GetLastError() == 0:
                return int((hi.value << 32) | lo)
        except Exception:
            pass
    return int(st.st_size)


def drive_usage(movies_dir: str | Path | None) -> dict:
    """Disk space on the configured movies drive (never the system/DB drive)."""
    if not movies_dir:
        return {"readable": False, "drive": "", "total_bytes": 0, "used_bytes": 0, "free_bytes": 0}
    p = Path(movies_dir)
    target = Path(p.anchor) if p.anchor else p
    try:
        du = shutil.disk_usage(target)
        return {
            "readable": True,
            "drive": str(target),
            "total_bytes": int(du.total),
            "used_bytes": int(du.used),
            "free_bytes": int(du.free),
        }
    except OSError:
        return {"readable": False, "drive": str(target), "total_bytes": 0, "used_bytes": 0, "free_bytes": 0}


def effective_reserve_gb(s, ap_min_free_gb: float | None = None) -> float:
    """Authoritative protected free-space floor in decimal GB: never falls below either MIN_FREE_GB (.env)
    or Autopilot's saved min_free_gb (e.g. 1,000 GB)."""
    env_floor = float(getattr(s, "min_free_gb", 50.0) or 0.0)
    if ap_min_free_gb is None:
        try:
            from . import autopilot, store
            saved = store.load_autopilot(autopilot._db())
            if isinstance(saved, dict):
                ap_min_free_gb = float((saved.get("settings") or {}).get("min_free_gb") or 0.0)
        except Exception:
            ap_min_free_gb = 0.0
    return max(0.0, env_floor, float(ap_min_free_gb or 0.0))


def _job_dest(j: dict, s, f: dict) -> Path:
    title = j.get("title") or ""
    chosen_title = (j.get("chosen") or {}).get("title") or ""
    rname = release_name(chosen_title, f.get("short_name") or f["name"], f["name"].split("/")[0])
    ext = os.path.splitext(f["name"])[1].lower()
    suffix = ".upgrade" if j.get("upgrade") else ""
    return Path(s.movies_dir) / folder_name(title, j.get("year")) / f"{rname}{suffix}{ext}"


def _torbox_copy_files(j: dict, s) -> list[dict]:
    files = j.get("files") or []
    if not files:
        return []
    return release.pick_files(files, bool(getattr(s, "download_subtitles", True)))


def torbox_partial_on_disk(j: dict, s) -> int:
    """Bytes already allocated on disk for a TorBox copy job's selected files (.part and finished targets)."""
    if not getattr(s, "movies_dir", ""):
        return 0
    files = _torbox_copy_files(j, s)
    if not files:
        return 0
    have = 0
    base_dest = _job_dest(j, s, files[0])
    for i, f in enumerate(files):
        if i == 0:
            dest = base_dest
        else:
            from .plex import safe_name
            stem, ext = os.path.splitext(os.path.basename(f.get("short_name") or f["name"]))
            lang = stem.rsplit(".", 1)[-1] if "." in stem and len(stem.rsplit(".", 1)[-1]) <= 12 else safe_name(stem)[:30]
            dest = base_dest.parent / f"{base_dest.stem.removesuffix('.upgrade')}.{lang}{ext.lower()}"
        part = dest.with_name(dest.name + ".part")
        if dest.exists():
            have += allocated_bytes(dest)
        elif part.exists():
            have += allocated_bytes(part)
    return have


def classify_job(j: dict) -> str:
    """'committed' for work actively allocating or already bound to a download on TorBox/qBittorrent;
    'speculative' for queued/looking/adding/waiting-in-TorBox-queue jobs; 'none' for scanning/paused/terminal."""
    st = j.get("status")
    if st == "downloading":
        return "committed"
    if st == "torbox":
        return "committed" if j.get("torbox_id") else "speculative"
    if st in SPECULATIVE_STATUSES:
        return "speculative"
    return "none"


def job_remaining_bytes(j: dict, s=None, qbit_by_hash: dict[str, dict] | None = None) -> tuple[int, int, bool]:
    """Return ``(remaining_bytes, partial_on_disk_bytes, size_known)`` for one job.

    * Accounts for actual file sizes, live qBittorrent ``amount_left``, actual NTFS-allocated ``.part`` bytes,
      and existing completed files.
    * Never double-counts bytes already written to disk (which are already reflected in ``disk_usage().free``).
    * Hard-linked same-volume qBittorrent seeds require 0 extra bytes after qBittorrent finishes.
    * Upgrades temporarily require the new file's size until swap-in; old file is already in ``disk_usage().used``.
    """
    bucket = classify_job(j)
    if bucket == "none":
        return 0, 0, True

    st = j.get("status")
    # 1. qBittorrent private download
    h = str(j.get("home_hash") or "").strip().lower()
    if st == "downloading" and h:
        if qbit_by_hash and h in qbit_by_hash:
            qt = qbit_by_hash[h]
            left = max(0, int(qt.get("amount_left") or 0))
            comp = max(0, int(qt.get("completed") or 0))
            return left, comp, True
        files_sum = sum(int(f.get("size") or 0) for f in (j.get("files") or []))
        total = int(j.get("total_bytes") or files_sum or (j.get("chosen") or {}).get("size") or 0)
        done = int(j.get("bytes") or 0)
        if total > 0:
            return max(0, total - done), min(total, max(0, done)), True
        return TYPICAL_BYTES, 0, False

    # 2. TorBox local copy
    if st == "downloading":
        files = _torbox_copy_files(j, s) if s is not None else (j.get("files") or [])
        files_sum = sum(int(f.get("size") or 0) for f in files)
        total = int(files_sum or j.get("total_bytes") or (j.get("chosen") or {}).get("size") or 0)
        on_disk = torbox_partial_on_disk(j, s) if s is not None else 0
        reported = int(j.get("bytes") or 0)
        # Actual allocated bytes on disk are already subtracted from disk_usage.free; if the file isn't visible
        # (e.g. unit test without files on disk), fall back to reported logical bytes.
        have = on_disk if on_disk > 0 else reported
        if total > 0:
            return max(0, total - have), on_disk, True
        return TYPICAL_BYTES, on_disk, False

    # 3. TorBox downloading (with torbox_id) or speculative (queued/looking/adding/torbox-queued)
    chosen = j.get("chosen") or {}
    cand0 = (j.get("candidates") or [None])[0] or {}
    size = int(
        j.get("total_bytes")
        or (chosen.get("size") if (j.get("torbox_id") or st == "torbox") else 0)
        or chosen.get("size")
        or cand0.get("size")
        or 0
    )
    if size > 0:
        return size, 0, True
    fallback = LIGHT_BYTES if j.get("tier") == "light" else TYPICAL_BYTES
    return fallback, 0, False


def snapshot(
    jobs_list: list[dict],
    s,
    *,
    qbit_by_hash: dict[str, dict] | None = None,
    ap_min_free_gb: float | None = None,
    active_space: dict[str, float] | None = None,
) -> dict:
    """Compute one authoritative storage summary shared by jobs, autopilot, and the UI."""
    du = drive_usage(getattr(s, "movies_dir", ""))
    reserve_gb = effective_reserve_gb(s, ap_min_free_gb=ap_min_free_gb)
    reserve_b = int(reserve_gb * 1e9)
    free_b = du["free_bytes"]
    usable_b = max(0, free_b - reserve_b) if du["readable"] else 0

    committed_b = 0
    speculative_b = 0
    partial_b = 0
    n_committed = 0
    n_speculative = 0
    seen_ids: set[str] = set()

    for j in jobs_list:
        jid = j.get("id")
        if jid and jid in seen_ids:
            continue
        if jid:
            seen_ids.add(jid)
        bucket = classify_job(j)
        if bucket == "none":
            continue
        rem, part, _known = job_remaining_bytes(j, s, qbit_by_hash=qbit_by_hash)
        # If an active copy thread currently holds an exact live reservation in _SPACE, prefer the smaller/live
        # value only when it's strictly more recent; never add both (zero duplicate reservations).
        if active_space and jid in active_space and bucket == "committed":
            live_rem = max(0, int(active_space[jid]))
            if rem == 0 or live_rem < rem:
                rem = live_rem
        partial_b += part
        if bucket == "committed":
            committed_b += rem
            n_committed += 1
        else:
            speculative_b += rem
            n_speculative += 1

    available_b = max(0, usable_b - committed_b)
    return {
        "readable": du["readable"],
        "drive": du["drive"],
        "total_bytes": du["total_bytes"],
        "used_bytes": du["used_bytes"],
        "free_bytes": free_b,
        "reserve_bytes": reserve_b,
        "usable_bytes": usable_b,
        "committed_bytes": committed_b,
        "speculative_bytes": speculative_b,
        "partial_on_disk_bytes": partial_b,
        "available_bytes": available_b,
        "total_gb": round(du["total_bytes"] / 1e9, 1),
        "used_gb": round(du["used_bytes"] / 1e9, 1),
        "free_gb": round(free_b / 1e9, 1),
        "reserve_gb": round(reserve_gb, 1),
        "usable_gb": round(usable_b / 1e9, 1),
        "committed_gb": round(committed_b / 1e9, 1),
        "speculative_gb": round(speculative_b / 1e9, 1),
        "partial_on_disk_gb": round(partial_b / 1e9, 1),
        "available_gb": round(available_b / 1e9, 1),
        "counts": {"committed": n_committed, "speculative": n_speculative},
    }
