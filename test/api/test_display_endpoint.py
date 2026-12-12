"""POST /api/display: liga/desliga a saida HDMI pelo barramento de eventos.

Usado pela Home Assistant para apagar a tela do porta-retrato quando falta energia
(o Pi segue no nobreak) e acender quando a energia volta. Publica os mesmos comandos
DISPLAY_ON/DISPLAY_OFF que a tela Controle ja envia pelo WebSocket.
"""

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI

from picframe.api.app import create_app
from picframe.core.events.dto import Command
from picframe.core.services.basic_auth import BasicAuthStore
from picframe.core.services.resource_paths import ResourcePaths


class ASGITestClient:
    """Cliente sincrono minimo sobre httpx.ASGITransport (mesmo motivo do de test_app.py:
    o TestClient do Starlette trava neste ambiente com Python 3.14)."""

    def __init__(self, app: FastAPI) -> None:
        self._app = app

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        async def _request() -> httpx.Response:
            transport = httpx.ASGITransport(app=self._app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
                return await c.request(method, url, **kwargs)

        return asyncio.run(_request())

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("PUT", url, **kwargs)


@pytest.fixture(autouse=True)
def isolate_default_resource_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "default-home"
    home.mkdir()
    monkeypatch.setattr("picframe.api.app._path_picker_root", lambda: home.resolve())


@pytest.mark.parametrize(
    ("on", "command", "status"),
    [(False, Command.DISPLAY_OFF, "display_off"), (True, Command.DISPLAY_ON, "display_on")],
)
def test_display_publishes_command(on: bool, command: Command, status: str) -> None:
    publisher = MagicMock()
    client = ASGITestClient(create_app(cors_allowed_origins=["*"], event_publisher=publisher))

    response = client.post("/api/display", json={"on": on})

    assert response.status_code == 200
    assert response.json() == {"status": status}
    publisher.publish.assert_called_once()
    assert publisher.publish.call_args[0][0].command == command


@pytest.mark.parametrize("body", [None, {}, {"on": "talvez"}])
def test_display_rejects_missing_or_invalid_body(body: dict | None) -> None:
    publisher = MagicMock()
    client = ASGITestClient(create_app(cors_allowed_origins=["*"], event_publisher=publisher))

    response = client.post("/api/display", json=body) if body is not None else client.post("/api/display")

    assert response.status_code == 422
    publisher.publish.assert_not_called()


def test_display_without_event_bus_returns_503() -> None:
    client = ASGITestClient(create_app(cors_allowed_origins=["*"]))

    response = client.post("/api/display", json={"on": False})

    assert response.status_code == 503


def test_display_stays_public_under_settings_auth(tmp_path: Path) -> None:
    """Mesmo nivel de acesso dos comandos da tela Controle: nao exige a senha de Configuracoes."""
    base_dir = tmp_path / "picframe"
    html_dir = base_dir / "html"
    html_dir.mkdir(parents=True)
    (html_dir / "index.html").write_text("<h1>Index</h1>")
    resource_paths = ResourcePaths.from_base_dir(base_dir)
    publisher = MagicMock()
    client = ASGITestClient(
        create_app(
            cors_allowed_origins=["*"],
            html_dir=str(html_dir),
            resource_paths=resource_paths,
            auth_store=BasicAuthStore(resource_paths),
            event_publisher=publisher,
        )
    )
    assert client.put(
        "/api/auth/config", json={"scope": "settings", "username": "admin", "password": "secret"}
    ).status_code == 200

    assert client.post("/api/system/reboot").status_code == 401
    assert client.post("/api/display", json={"on": False}).status_code == 200
