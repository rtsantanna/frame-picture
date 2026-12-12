"""Manual rotation addressed from the Remote (absolute player path)."""

from pathlib import Path
from typing import Any

from picframe.core.repositories.sqlite_catalog import SQLiteCatalogRepository
from picframe.core.services.catalog_service import CatalogService


class FakeConfig:
    def __init__(self, pic_dir: str) -> None:
        self.values: dict[str, Any] = {"model.pic_dir": pic_dir}

    def get_app_config(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    def get_app_config_bool(self, key: str, default: bool = False) -> bool:
        return bool(self.values.get(key, default))

    def set_app_config(self, key: str, value: Any) -> None:
        self.values[key] = value


def _svc(tmp_path: Path) -> tuple[CatalogService, SQLiteCatalogRepository, Path]:
    lib = tmp_path / "photos"
    (lib / "sub").mkdir(parents=True)
    repo = SQLiteCatalogRepository(str(tmp_path / "catalog.db3"))
    return CatalogService(repo, FakeConfig(str(lib))), repo, lib


def test_rotate_from_absolute_path_hits_the_render_lookup(tmp_path: Path) -> None:
    svc, repo, lib = _svc(tmp_path)
    photo = lib / "sub" / "a b.jpg"
    photo.write_bytes(b"x")

    result = svc.rotate(str(photo), "right")

    assert result == {"rel_path": "sub/a b.jpg", "manual_rotation": 90}
    # The renderer looks the rotation up by absolute path: it must see it.
    assert svc.manual_rotation_for(str(photo)) == 90
    svc.rotate(str(photo), "right")
    assert svc.manual_rotation_for(str(photo)) == 180


def test_rotate_by_catalog_key_still_works(tmp_path: Path) -> None:
    svc, repo, lib = _svc(tmp_path)
    (lib / "x.jpg").write_bytes(b"x")
    repo.upsert_scanned("x.jpg", {"filename": "x.jpg", "media_type": "photo"})

    assert svc.rotate("x.jpg", "left") == {"rel_path": "x.jpg", "manual_rotation": 270}


def test_rotate_never_creates_phantom_rows(tmp_path: Path) -> None:
    svc, repo, lib = _svc(tmp_path)
    (lib / "file_017590.jpg").write_bytes(b"x")

    # What the broken Remote used to send: a URL fragment, not a file.
    assert svc.rotate("media?path=%2Fdata%2Fphotos%2Ffile_017590.jpg", "right") is None
    assert svc.rotate(str(lib / "missing.jpg"), "right") is None
    assert repo.get("media?path=%2Fdata%2Fphotos%2Ffile_017590.jpg") is None
    assert repo.get("missing.jpg") is None


def test_rotate_rejects_paths_outside_the_library(tmp_path: Path) -> None:
    svc, repo, lib = _svc(tmp_path)
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"x")

    assert svc.rotate(str(outside), "right") is None
    assert svc.rotate("../outside.jpg", "right") is None
    assert svc.rotate(str(lib), "right") is None
    assert svc.catalog_key("") is None
