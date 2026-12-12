"""Host side of "Excluir": deleting from the sync source (deploy/delete_source.py).

The script is run as the host runs it (a subprocess, configured by env), against
a fake ``rclone`` that serves a local directory as the remote.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "delete_source.py"

FAKE_RCLONE = r'''#!/usr/bin/env python3
import hashlib, json, os, sys
root = os.environ["FAKE_REMOTE_DIR"]
cmd, *args = sys.argv[1:]
target = [a for a in args if a.startswith("dropbox:")][0][len("dropbox:"):]
path = os.path.join(root, target)
with open(os.environ["FAKE_RCLONE_LOG"], "a") as fh:
    fh.write(cmd + " " + target + "\n")
if os.environ.get("FAKE_RCLONE_FAIL") == cmd:
    sys.exit(1)
if not os.path.isfile(path):
    sys.exit(3)
if cmd == "lsjson":
    data = open(path, "rb").read()
    print(json.dumps([{"Path": os.path.basename(path), "Size": len(data), "IsDir": False,
                       "Hashes": {"dropbox": hashlib.sha256(data).hexdigest()}}]))
elif cmd == "deletefile":
    os.remove(path)
'''


def _h(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture()
def host(tmp_path: Path):
    remote = tmp_path / "remote"
    photos = tmp_path / "photos"
    control = tmp_path / "control"
    deleted = tmp_path / "deleted"
    for d in (remote, photos, control / "delete-requests"):
        d.mkdir(parents=True)
    rclone = tmp_path / "rclone"
    rclone.write_text(FAKE_RCLONE)
    rclone.chmod(0o755)
    env = {
        **os.environ,
        "FP_CONTROL_DIR": str(control),
        "PIC_DIR": str(photos),
        "FP_RCLONE_REMOTE": "dropbox:",
        "FP_RCLONE_BIN": str(rclone),
        "FP_DELETED_DIR": str(deleted),
        "FAKE_REMOTE_DIR": str(remote),
        "FAKE_RCLONE_LOG": str(tmp_path / "rclone.log"),
    }

    class Host:
        def __init__(self) -> None:
            self.remote, self.photos, self.control, self.deleted = remote, photos, control, deleted
            self.env = env

        def request(self, rel: str, requested_at: float | None = None) -> Path:
            f = control / "delete-requests" / f"{time.time_ns()}.json"
            f.write_text(json.dumps({"path": rel, "size": 1,
                                     "requested_at": requested_at or time.time()}))
            return f

        def run(self, **extra: str) -> subprocess.CompletedProcess:
            return subprocess.run([sys.executable, str(SCRIPT)], env={**env, **extra},
                                  capture_output=True, text=True, check=True)

        def log(self) -> list[dict]:
            p = control / "delete-log.jsonl"
            return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

        def exclude(self) -> list[str]:
            return (control / "delete-exclude.txt").read_text().splitlines()

        def queue(self) -> list[Path]:
            return sorted((control / "delete-requests").glob("*.json"))

        def rclone_calls(self) -> list[str]:
            p = tmp_path / "rclone.log"
            return p.read_text().splitlines() if p.exists() else []

    return Host()


def test_deletes_from_remote_and_drops_manifest_baseline(host) -> None:
    (host.remote / "sub").mkdir()
    (host.remote / "sub" / "a b.jpg").write_bytes(b"photo")
    (host.remote / "keep.jpg").write_bytes(b"keep")
    (host.control / "dropbox-manifest.json").write_text(json.dumps({
        "sub/a b.jpg": {"size": 5, "hash": _h(b"photo")},
        "keep.jpg": {"size": 4, "hash": _h(b"keep")},
    }))
    host.request("sub/a b.jpg")

    host.run()

    assert not (host.remote / "sub" / "a b.jpg").exists()
    assert (host.remote / "keep.jpg").exists()
    manifest = json.loads((host.control / "dropbox-manifest.json").read_text())
    assert list(manifest) == ["keep.jpg"]
    assert [e["status"] for e in host.log()] == ["deleted"]
    assert host.queue() == []
    assert host.exclude() == []


def test_remote_failure_is_retried_and_kept_out_of_the_copy(host) -> None:
    (host.remote / "x[1].jpg").write_bytes(b"x")
    host.request("x[1].jpg")

    host.run(FAKE_RCLONE_FAIL="deletefile")

    assert (host.remote / "x[1].jpg").exists()
    assert len(host.queue()) == 1
    assert host.exclude() == ["/x\\[1\\].jpg"]  # literal, anchored rclone filter
    assert host.log()[-1]["status"] == "retry"

    host.run()  # network back

    assert not (host.remote / "x[1].jpg").exists()
    assert host.queue() == [] and host.exclude() == []
    assert host.log()[-1]["status"] == "deleted"


def test_different_version_on_dropbox_is_held_not_deleted(host) -> None:
    (host.remote / "p.jpg").write_bytes(b"new content")
    (host.control / "dropbox-manifest.json").write_text(
        json.dumps({"p.jpg": {"size": 3, "hash": _h(b"old")}}))
    host.request("p.jpg")

    host.run()
    host.run()

    assert (host.remote / "p.jpg").exists()
    assert len(host.queue()) == 1
    assert host.exclude() == ["/p.jpg"]
    assert [e["status"] for e in host.log()] == ["held"]
    assert [c for c in host.rclone_calls() if c.startswith("deletefile")] == []


def test_already_gone_is_done(host) -> None:
    host.request("gone.jpg")
    host.run()
    assert host.queue() == []
    assert host.log()[-1]["status"] == "absent"


def test_paths_outside_the_library_are_rejected_without_touching_the_remote(host) -> None:
    (host.remote.parent / "outside.jpg").write_bytes(b"o")
    for bad in ("../outside.jpg", "/etc/passwd", "", "."):
        host.request(bad)
    host.run()
    assert host.queue() == []
    assert {e["status"] for e in host.log()} == {"rejected"}
    assert host.rclone_calls() == []
    assert (host.remote.parent / "outside.jpg").exists()


def test_copy_pulled_back_by_a_concurrent_sync_is_moved_aside(host) -> None:
    (host.remote / "c.jpg").write_bytes(b"c")
    (host.photos / "c.jpg").write_bytes(b"c")  # re-downloaded meanwhile
    host.request("c.jpg")
    host.run()
    assert not (host.photos / "c.jpg").exists()
    assert (host.deleted / "c.jpg").exists()
    assert not (host.remote / "c.jpg").exists()


def test_no_requests_writes_an_empty_exclude(host) -> None:
    host.run()
    assert host.exclude() == []
