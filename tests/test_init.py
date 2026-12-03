"""Verify runtime setup, reload behavior, and preservation of legacy configuration."""

import asyncio
from pathlib import Path
import subprocess
import sys

import openai
import pytest
from pytest_homeassistant.common import MockConfigEntry
from respx import MockRouter

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError

from custom_components.azure_openai_conversation import (
    async_create_entry_client,
    async_migrate_entry,
    create_client,
    create_deployment_client,
)
from custom_components.azure_openai_conversation.const import (
    AUTH_API_KEY,
    CONF_API_BASE,
    CONF_AUTH_TYPE,
    CONF_CHAT_MODEL,
    CONF_DEPLOYMENTS,
    DOMAIN,
)
from custom_components.azure_openai_conversation.deployments import DeploymentData

from .const import ENDPOINT, RESOURCE_ID


async def test_legacy_client_keeps_api_key(
    hass: HomeAssistant, respx_mock: MockRouter
) -> None:
    """Entries lacking the new authentication field must keep their existing API key."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_API_BASE: ENDPOINT, "api_key": "legacy-key"}
    )
    entry.add_to_hass(hass)
    route = respx_mock.get(f"{ENDPOINT}openai/v1/models").respond(
        json={"object": "list", "data": []}
    )
    client = await async_create_entry_client(hass, entry)
    await hass.async_add_executor_job(client.platform_headers)
    await client.models.list()
    assert route.calls[0].request.headers["Authorization"] == "Bearer legacy-key"


async def test_deployment_client_targets_deployment_route(
    hass: HomeAssistant, respx_mock: MockRouter
) -> None:
    """Deployment routes escape the name, keep the API key and leave v1 unchanged."""
    client = create_client(hass, ENDPOINT, "api-key")
    route = respx_mock.post(
        f"{ENDPOINT}openai/deployments/team%2Fstt/audio/transcriptions"
    ).respond(json={"text": "Hola"})
    await hass.async_add_executor_job(client.platform_headers)
    transcription = await create_deployment_client(
        client, "team/stt"
    ).audio.transcriptions.create(model="team/stt", file=("a.wav", b"RIFF"))
    assert transcription.text == "Hola"
    request = route.calls[0].request
    assert request.url.raw_path == (
        b"/openai/deployments/team%2Fstt/audio/transcriptions"
        b"?api-version=2025-04-01-preview"
    )
    assert request.headers["Authorization"] == "Bearer api-key"
    assert str(client.base_url) == f"{ENDPOINT}openai/v1/"
    assert client.default_query == {"api-version": "preview"}


def _key_share_groups(hello: bytes) -> list[int]:
    """Return the groups of the key shares in a TLS ClientHello record."""
    # Skip the record and handshake headers, the version and the random, then
    # the session ID, cipher suites and compression methods.
    pos = 43
    pos += 1 + hello[pos]
    pos += 2 + int.from_bytes(hello[pos : pos + 2])
    pos += 1 + hello[pos]
    end = pos + 2 + int.from_bytes(hello[pos : pos + 2])
    pos += 2
    while pos < end:
        extension = int.from_bytes(hello[pos : pos + 2])
        length = int.from_bytes(hello[pos + 2 : pos + 4])
        if extension == 51:  # key_share
            groups, share = [], pos + 6
            while share < pos + 4 + length:
                groups.append(int.from_bytes(hello[share : share + 2]))
                share += 4 + int.from_bytes(hello[share + 2 : share + 4])
            return groups
        pos += 4 + length
    return []


@pytest.mark.usefixtures("socket_enabled")
async def test_client_offers_only_a_p256_key_share(hass: HomeAssistant) -> None:
    """Some Azure front ends reject OpenSSL's default post-quantum ClientHello."""
    hello: asyncio.Future[bytes] = hass.loop.create_future()

    async def capture_hello(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        hello.set_result(await reader.read(4096))
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(capture_hello, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = create_client(hass, f"https://127.0.0.1:{port}/", "api-key")
    await hass.async_add_executor_job(client.platform_headers)
    with pytest.raises(openai.APIConnectionError):
        await client.with_options(max_retries=0).models.list()
    server.close()
    await server.wait_closed()

    # 0x0017 is secp256r1 (P-256)
    assert _key_share_groups(await hello) == [0x0017]


async def test_unknown_authentication_is_not_an_api_key_fallback(
    hass: HomeAssistant,
) -> None:
    """An unsupported authentication method is a visible error, not a key fallback."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_AUTH_TYPE: "unknown",
            CONF_API_BASE: ENDPOINT,
            "api_key": "do-not-use",
        },
    )
    entry.add_to_hass(hass)
    with pytest.raises(ConfigEntryError, match="Unsupported"):
        await async_create_entry_client(hass, entry)


async def test_minor_migration_does_not_change_services(hass: HomeAssistant) -> None:
    """Mark API-key authentication explicitly while keeping legacy subentry IDs/options."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_API_BASE: ENDPOINT, "api_key": "legacy-key"},
        version=2,
        minor_version=1,
        subentries_data=[
            {
                "subentry_type": "conversation",
                "title": "Keep my name",
                "unique_id": None,
                "data": {CONF_CHAT_MODEL: "custom-deployment", "prompt": "My prompt"},
            }
        ],
    )
    entry.add_to_hass(hass)
    original = dict(entry.subentries)
    await async_migrate_entry(hass, entry)
    assert entry.minor_version == 3
    assert entry.data[CONF_AUTH_TYPE] == AUTH_API_KEY
    assert entry.subentries == original


async def test_v1_migration_keeps_explicit_recommended_deployment(
    hass: HomeAssistant,
) -> None:
    """A stored deployment must survive migration even if recommended settings is enabled."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_API_BASE: ENDPOINT, "api_key": "legacy-key"},
        version=1,
        options={CONF_CHAT_MODEL: "ha-chat", "recommended": True, "prompt": "Keep me"},
    )
    entry.add_to_hass(hass)
    await async_migrate_entry(hass, entry)
    assert entry.version == 2
    assert entry.minor_version == 3
    assert len(entry.subentries) == 2
    assert all(
        subentry.data[CONF_CHAT_MODEL] == "ha-chat"
        for subentry in entry.subentries.values()
    )


async def test_discovered_decision_models_offer_evaluations_without_adding_them(
    hass: HomeAssistant,
    oauth_data: dict,
    deployment_inventory: list[DeploymentData],
) -> None:
    """Inventories from before 5.1 offer evaluations, but no evaluation is created."""
    inventory = [
        *deployment_inventory,
        DeploymentData(
            id=f"{RESOURCE_ID}/deployments/decide",
            name="decide",
            model_name="gpt-6-luna",
            services=["conversation", "ai_task_data"],
            unsupported_reason="",
        ),
        DeploymentData(
            id=f"{RESOURCE_ID}/deployments/failed-luna",
            name="failed-luna",
            model_name="gpt-6-luna",
            services=[],
            unsupported_reason="deployment state: Failed",
        ),
    ]
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**oauth_data, CONF_DEPLOYMENTS: inventory},
        version=2,
        minor_version=2,
    )
    entry.add_to_hass(hass)
    await async_migrate_entry(hass, entry)
    assert entry.minor_version == 3
    services = {item["name"]: item["services"] for item in entry.data[CONF_DEPLOYMENTS]}
    assert services["decide"] == ["conversation", "ai_task_data", "ai_task_evaluate"]
    assert services["failed-luna"] == []
    assert services["ha-chat"] == ["conversation", "ai_task_data"]
    assert not entry.subentries


CHECK_CLIENT_RESOURCE_IMPORTS = """
import importlib

import homeassistant
from custom_components.azure_openai_conversation import create_deployment_client
import openai

imports = []
import_module = importlib.import_module


def record_import(name, package=None):
    imports.append(name)
    return import_module(name, package)


importlib.import_module = record_import
client = openai.AsyncOpenAI(api_key="test", base_url="https://test.openai.azure.com/")
client.models
client.responses
client.images
client.decisions
client.audio.speech
create_deployment_client(client, "stt").audio.transcriptions
print(imports)
"""


def test_client_resources_are_imported_with_the_integration() -> None:
    """Accessing the client's resources must not import anything in the event loop.

    The client imports some resources on first use through
    importlib.import_module, which Home Assistant reports as a blocking call in
    the event loop. Only a clean interpreter shows this: anything the test
    suite imported first would hide it.
    """
    result = subprocess.run(
        [sys.executable, "-c", CHECK_CLIENT_RESOURCE_IMPORTS],
        capture_output=True,
        check=True,
        cwd=Path(__file__).parents[1],
        text=True,
        timeout=60,
    )

    assert result.stdout.strip() == "[]"
