"""The public listing: server.json (the MCP Registry) agrees with the release it names."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from exchange_mcp.config import Settings

ROOT = Path(__file__).resolve().parents[2]
SERVER = json.loads((ROOT / "server.json").read_text())
PACKAGE = SERVER["packages"][0]


def test_the_listing_names_this_version_and_its_image():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert SERVER["version"] == version
    assert PACKAGE["identifier"] == f"ghcr.io/wide-moat/exchange-mcp:{version}"


def test_the_image_carries_the_listed_name():
    # The registry reads this label from the pushed image and refuses a listing whose name differs.
    label = re.search(
        r'^LABEL io\.modelcontextprotocol\.server\.name="([^"]+)"$', (ROOT / "Dockerfile").read_text(), re.M
    )
    assert label and label.group(1) == SERVER["name"]


def test_the_listing_fits_the_registry_and_says_where_the_server_runs():
    assert len(SERVER["description"]) <= 100
    assert "self-hosted" in SERVER["description"].lower()
    assert "remotes" not in SERVER  # nobody hosts it for the reader


def test_the_listed_settings_start_the_server():
    given = {
        "EXCHANGE_MCP_EWS_URL": "https://mail.corp.example/EWS/Exchange.asmx",
        "EXCHANGE_MCP_LOGIN_DOMAIN": "corp.example",
    }
    env = {v["name"]: v.get("default") or given[v["name"]] for v in PACKAGE["environmentVariables"]}
    settings = Settings.from_env(env)
    # Nothing is offered that needs settings the listing does not name (AD FS, a key file, Vault).
    assert all(v.get("choices", [v.get("default")]) == [v.get("default")] for v in PACKAGE["environmentVariables"])
    assert PACKAGE["transport"]["url"] == f"{settings.public_url}/mcp"


def test_the_password_page_is_published_to_this_machine_only():
    # The listed address is plain http and the sign-in page takes a password.
    assert [a["value"] for a in PACKAGE["runtimeArguments"] if a["name"] == "--publish"] == ["127.0.0.1:8000:8000"]
