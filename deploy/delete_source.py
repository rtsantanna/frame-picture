#!/usr/bin/env python3
"""
Frame Picture — delete from the sync source (Dropbox) what the operator deleted
on the frame.

Runs on the HOST (needs rclone), called by ``sync.sh`` under the sync lock,
BEFORE the divergence check and the copy. The container never touches Dropbox:
when the operator deletes a photo (Remote "Excluir", HA, hardware button) the
player moves the local file aside and drops one request per file in
``control/delete-requests/*.json`` ({"path": <relative path>, "size",
"requested_at"}), then touches ``control/sync-request``.

For each request:
- the path must be relative and stay inside the library (else: rejected);
- the remote file is looked up; already gone -> done ("absent");
- if Dropbox has a DIFFERENT content under that name than the one imported
  (manifest hash differs) it is NOT deleted: the request is held (and the file
  stays out of the frame) until the operator decides;
- otherwise ``rclone deletefile``: Dropbox keeps it in its deleted files (it can
  be restored from dropbox.com during the account's retention window);
- on success the manifest baseline is dropped (no "absent_source" divergence)
  and, if a concurrent sync had already pulled the file back, that local copy
  is moved to the deleted folder too.

Pending/held requests are written to ``control/delete-exclude.txt`` (rclone
filter syntax), which ``sync.sh`` passes to ``rclone copy --exclude-from``: a
deleted photo is never pulled back, even if the remote delete failed (no
network, no permission) and is retried on the next run.

Every outcome is appended to ``control/delete-log.jsonl``.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import time

CONTROL = os.environ.get("FP_CONTROL_DIR", "/data/frame-picture/control")
PHOTOS = os.environ.get("PIC_DIR", "/data/photos")
REMOTE = os.environ.get("FP_RCLONE_REMOTE", "dropbox:")
RCLONE = os.environ.get("FP_RCLONE_BIN", "/usr/bin/rclone")
DELETED = os.environ.get("FP_DELETED_DIR", "/data/frame-picture/deleted")
QUEUE = os.path.join(CONTROL, "delete-requests")
EXCLUDE = os.path.join(CONTROL, "delete-exclude.txt")
AUDIT = os.path.join(CONTROL, "delete-log.jsonl")
MANIFEST = os.path.join(CONTROL, "dropbox-manifest.json")
RCLONE_NOT_FOUND = 3  # rclone exit code: directory/file not found


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _audit(entry: dict) -> None:
    entry = {"ts": _now(), **entry}
    with open(AUDIT, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    print(f"{entry['ts']} [delete] {entry.get('status')} {entry.get('path')}"
          f"{' - ' + entry['detail'] if entry.get('detail') else ''}")


def _load(path: str, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _write_json(path: str, data) -> None:
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=0)
    os.replace(tmp, path)


def safe_rel(path: object) -> str | None:
    """Return a normalized relative path inside the library, or None."""
    if not isinstance(path, str) or not path or "\x00" in path or "\n" in path:
        return None
    if os.path.isabs(path):
        return None
    norm = os.path.normpath(path)
    if norm in (".", "") or norm == ".." or norm.startswith("../"):
        return None
    return norm


def rclone_filter_escape(rel: str) -> str:
    """Anchored, literal rclone filter pattern for one file."""
    out = []
    for ch in rel:
        if ch in "\\*?[]{}":
            out.append("\\")
        out.append(ch)
    return "/" + "".join(out)


def _hash_of(entry: dict) -> str:
    h = entry.get("Hashes") or {}
    return str(h.get("dropbox") or h.get("DropboxHash") or h.get("dropbox_hash") or "")


def remote_entry(rel: str) -> tuple[str, dict | None]:
    """("found", entry) | ("absent", None) | ("error", None)."""
    r = subprocess.run(
        [RCLONE, "lsjson", "--hash", f"{REMOTE}{rel}"],
        capture_output=True, text=True,
    )
    if r.returncode == RCLONE_NOT_FOUND:
        return "absent", None
    if r.returncode != 0:
        return "error", None
    try:
        items = [e for e in json.loads(r.stdout or "[]") if not e.get("IsDir")]
    except ValueError:
        return "error", None
    return ("found", items[0]) if items else ("absent", None)


def _move_aside(local: str, rel: str) -> None:
    os.makedirs(DELETED, exist_ok=True)
    dest = os.path.join(DELETED, os.path.basename(rel))
    if os.path.exists(dest):
        stem, ext = os.path.splitext(os.path.basename(rel))
        dest = os.path.join(DELETED, f"{stem}.{time.time_ns()}{ext}")
    shutil.move(local, dest)


def process(req_file: str, manifest: dict) -> bool:
    """Handle one request. Returns True when the request is finished."""
    req = _load(req_file, None)
    if not isinstance(req, dict):
        _audit({"path": None, "status": "rejected", "detail": f"unreadable {os.path.basename(req_file)}"})
        return True
    rel = safe_rel(req.get("path"))
    if rel is None:
        _audit({"path": req.get("path"), "status": "rejected", "detail": "path outside the library"})
        return True
    if req.get("held"):
        return False

    state, entry = remote_entry(rel)
    if state == "error":
        req["attempts"] = int(req.get("attempts", 0)) + 1
        _write_json(req_file, req)
        _audit({"path": rel, "status": "retry", "detail": f"lookup failed (attempt {req['attempts']})"})
        return False

    if state == "found":
        base = manifest.get(rel) or {}
        rhash, bhash = _hash_of(entry), str(base.get("hash") or "")
        if rhash and bhash and rhash != bhash:
            req["held"] = True
            _write_json(req_file, req)
            _audit({"path": rel, "status": "held",
                    "detail": "Dropbox has a different version under this name; not deleted"})
            return False
        r = subprocess.run([RCLONE, "deletefile", f"{REMOTE}{rel}"], capture_output=True, text=True)
        if r.returncode != 0:
            req["attempts"] = int(req.get("attempts", 0)) + 1
            _write_json(req_file, req)
            _audit({"path": rel, "status": "retry",
                    "detail": f"deletefile rc={r.returncode}: {r.stderr.strip()[-200:]}"})
            return False
        status = "deleted"
    else:
        status = "absent"

    manifest.pop(rel, None)
    local = os.path.join(PHOTOS, rel)
    detail = ""
    if os.path.isfile(local):
        # Pulled back by a sync that was already running when the photo was deleted.
        try:
            _move_aside(local, rel)
            detail = "local copy pulled back by a concurrent sync was moved aside"
        except OSError as exc:
            detail = f"local copy present and could not be moved: {exc}"
    _audit({"path": rel, "status": status, "detail": detail,
            "size": req.get("size"), "requested_at": req.get("requested_at")})
    return True


def write_exclude(files: list[str]) -> None:
    lines = []
    for f in files:
        req = _load(f, None)
        rel = safe_rel(req.get("path")) if isinstance(req, dict) else None
        if rel:
            lines.append(rclone_filter_escape(rel))
    tmp = f"{EXCLUDE}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("".join(line + "\n" for line in lines))
    os.replace(tmp, EXCLUDE)


def main() -> int:
    os.makedirs(QUEUE, exist_ok=True)
    pending = sorted(glob.glob(os.path.join(QUEUE, "*.json")))
    write_exclude(pending)  # protect the copy even if processing fails below
    if not pending:
        return 0
    manifest = _load(MANIFEST, {})
    before = dict(manifest)
    remaining = []
    for f in pending:
        try:
            finished = process(f, manifest)
        except Exception as exc:  # never break the sync
            _audit({"path": None, "status": "retry", "detail": f"{os.path.basename(f)}: {exc}"})
            finished = False
        if finished:
            os.remove(f)
        else:
            remaining.append(f)
    if manifest != before:
        _write_json(MANIFEST, manifest)
    write_exclude(remaining)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
