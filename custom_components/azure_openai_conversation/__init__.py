"""The Azure OpenAI Conversation integration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import MappingProxyType
from typing import Any
from urllib.parse import quote

import httpx
import openai

# The client imports its responses and audio resources lazily on first use,
# which would happen inside the event loop. Import them with the integration.
from openai.resources.audio import AsyncAudio  # noqa: F401
from openai.resources.responses import AsyncResponses  # noqa: F401

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import CONF_API_KEY, EVENT_HOMEASSISTANT_CLOSE, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import (
    config_entry_oauth2_flow,
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.httpx_client import (
    DEFAULT_LIMITS,
    SERVER_SOFTWARE,
    USER_AGENT,
)
from homeassistant.util.hass_dict import HassKey
from homeassistant.util.ssl import SSL_ALPN_HTTP11, create_client_context

from .auth import async_get_oauth_implementation
from .const import (
    AUTH_API_KEY,
    AUTH_ENTRA_ID,
    CONF_API_BASE,
    CONF_AUTH_TYPE,
    CONF_CHAT_MODEL,
    CONF_DEPLOYMENTS,
    CONF_MAX_TOKENS,
    CONF_REASONING_EFFORT,
    CONF_RECOMMENDED,
    CONF_SEND_SAMPLING_PARAMETERS,
    CONF_TEMPERATURE,
    CONF_TOP_P,
    CONF_WEB_SEARCH_INLINE_CITATIONS,
    DEFAULT_AI_TASK_NAME,
    DOMAIN,
    LOGGER,
    RECOMMENDED_AI_TASK_OPTIONS,
    supports_decisions,
)
from .deployments import (
    sync_deployment_subentries,
    validate_inference_endpoint,
)

PLATFORMS = (Platform.AI_TASK, Platform.CONVERSATION, Platform.STT, Platform.TTS)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type OpenAIConfigEntry = ConfigEntry[openai.AsyncClient]

_LEGACY_CONF_STRIP_WEB_CITATIONS = "strip_web_citations"
_LEGACY_REASONING_EFFORT_DISABLED = "disabled"
# Latest dated API version; its reference lists every gpt-4o transcription model.
_DEPLOYMENT_API_VERSION = "2025-04-01-preview"

# OpenSSL 3.5+ adds a post-quantum key share by default, which makes the
# ClientHello span two TCP segments. Azure front ends have rejected it with a
# decode_error alert (#200), and when they accept it they still negotiate a
# NIST curve, after a HelloRetryRequest. Offering only P-256, which every
# TLS 1.3 server must support, avoids both; Azure's regional front ends reject
# X25519. Home Assistant imports the integration in the executor, so loading
# the CA certificates here doesn't block the event loop.
_SSL_CONTEXT = create_client_context(alpn_protocols=SSL_ALPN_HTTP11)
_SSL_CONTEXT.set_ecdh_curve("prime256v1")
_DATA_HTTP_CLIENT: HassKey[httpx.AsyncClient] = HassKey(f"{DOMAIN}_http_client")


@callback
def _async_get_http_client(hass: HomeAssistant) -> httpx.AsyncClient:
    """Return the HTTP client shared by the integration's Azure OpenAI clients."""
    if (client := hass.data.get(_DATA_HTTP_CLIENT)) is None:
        client = hass.data[_DATA_HTTP_CLIENT] = httpx.AsyncClient(
            verify=_SSL_CONTEXT,
            headers={USER_AGENT: SERVER_SOFTWARE},
            limits=DEFAULT_LIMITS,
        )

        async def _async_close_client(event: Event) -> None:
            await client.aclose()

        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_CLOSE, _async_close_client)
    return client


def normalize_azure_endpoint(uri: str) -> str:
    """Normalize Azure OpenAI endpoint URI by ensuring it ends with /openai/v1/."""

    normalized = uri.rstrip("/")

    if not normalized.endswith("/openai/v1"):
        normalized += "/openai/v1"

    return normalized + "/"


def create_client(
    hass: HomeAssistant,
    api_base: str,
    api_key: str | Callable[[], Awaitable[str]],
) -> openai.AsyncOpenAI:
    """Create a client for the Azure OpenAI v1 API."""
    return openai.AsyncOpenAI(
        base_url=normalize_azure_endpoint(api_base),
        default_query={"api-version": "preview"},
        api_key=api_key,
        http_client=_async_get_http_client(hass),
    )


def create_deployment_client(
    client: openai.AsyncOpenAI, deployment: str
) -> openai.AsyncOpenAI:
    """Return a client for a deployment's routes from before the v1 API.

    Azure's v1 API returns DeploymentNotFound for audio transcriptions, but
    /openai/deployments/{deployment}/audio/transcriptions works.
    """
    # The base URL ends with /openai/v1/, so this resolves to /openai/deployments/.
    path = f"../deployments/{quote(deployment, safe='')}/"
    return client.with_options(
        base_url=client.base_url.join(path),
        default_query={"api-version": _DEPLOYMENT_API_VERSION},
    )


async def async_create_entry_client(
    hass: HomeAssistant, entry: OpenAIConfigEntry
) -> openai.AsyncOpenAI:
    """Use a renewable OAuth token provider or the entry's existing API key."""
    auth_type = entry.data.get(CONF_AUTH_TYPE, AUTH_API_KEY)
    if auth_type == AUTH_API_KEY:
        return create_client(hass, entry.data[CONF_API_BASE], entry.data[CONF_API_KEY])
    if auth_type != AUTH_ENTRA_ID:
        raise ConfigEntryError("Unsupported Azure OpenAI authentication method")
    try:
        api_base = validate_inference_endpoint(entry.data[CONF_API_BASE])
        implementation = await async_get_oauth_implementation(hass, entry)
    except ValueError as err:
        raise ConfigEntryError(
            "Invalid Entra tenant or Azure inference endpoint"
        ) from err
    except config_entry_oauth2_flow.UnknownImplementationError as err:
        raise ConfigEntryAuthFailed(
            "Microsoft OAuth application credentials are missing"
        ) from err
    session = config_entry_oauth2_flow.OAuth2Session(hass, entry, implementation)
    await session.async_ensure_token_valid()

    async def token_provider() -> str:
        await session.async_ensure_token_valid()
        return session.token["access_token"]

    return create_client(hass, api_base, token_provider)


async def async_setup_entry(hass: HomeAssistant, entry: OpenAIConfigEntry) -> None:
    """Set up Azure OpenAI Conversation from a config entry."""
    client = await async_create_entry_client(hass, entry)

    # Cache current platform data which gets added to each request
    # (caching done by library)
    _ = await hass.async_add_executor_job(client.platform_headers)

    try:
        await client.models.list(timeout=10.0)
    except openai.AuthenticationError as err:
        raise ConfigEntryAuthFailed(err) from err
    except openai.NotFoundError as err:
        # Some endpoints, such as API gateways, don't expose the models route
        LOGGER.warning("Unable to list models, continuing setup: %s", err)
    except openai.OpenAIError as err:
        raise ConfigEntryNotReady(err) from err

    entry.runtime_data = client
    sync_deployment_subentries(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    settings = _entry_settings(entry)

    async def async_update_options(
        hass: HomeAssistant, entry: OpenAIConfigEntry
    ) -> None:
        """Reload configuration changes, but not OAuth token rotation."""
        nonlocal settings
        # Coalesce synchronous parent/subentry updates before deciding to reload.
        await asyncio.sleep(0)
        updated = _entry_settings(entry)
        if settings == updated:
            return
        settings = updated
        await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(async_update_options))


async def async_unload_entry(hass: HomeAssistant, entry: OpenAIConfigEntry) -> None:
    """Unload Azure OpenAI."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


def _entry_settings(entry: OpenAIConfigEntry) -> dict[str, Any]:
    """Snapshot mutable subentries separately from the renewable OAuth token."""
    return {
        "data": {key: value for key, value in entry.data.items() if key != "token"},
        "options": entry.options,
        "title": entry.title,
        "pref_disable_new_entities": entry.pref_disable_new_entities,
        "pref_disable_polling": entry.pref_disable_polling,
        "subentries": {
            subentry_id: (subentry.data, subentry.title, subentry.unique_id)
            for subentry_id, subentry in entry.subentries.items()
        },
    }


async def async_migrate_entry(hass: HomeAssistant, entry: OpenAIConfigEntry) -> None:
    """Migrate entry."""
    LOGGER.debug("Migrating from version %s:%s", entry.version, entry.minor_version)

    if entry.version == 1:
        _migrate_options_to_subentries(hass, entry)

    if entry.minor_version < 2:
        hass.config_entries.async_update_entry(
            entry,
            data={CONF_AUTH_TYPE: AUTH_API_KEY, **entry.data},
            minor_version=2,
        )

    if entry.minor_version < 3:
        data = dict(entry.data)
        if CONF_DEPLOYMENTS in data:
            # Offer AI task evaluations for deployments discovered before 5.1
            data[CONF_DEPLOYMENTS] = [
                {
                    **deployment,
                    "services": [*deployment["services"], "ai_task_evaluate"],
                }
                if deployment["services"]
                and supports_decisions(deployment["model_name"])
                and "ai_task_evaluate" not in deployment["services"]
                else deployment
                for deployment in data[CONF_DEPLOYMENTS]
            ]
        hass.config_entries.async_update_entry(entry, data=data, minor_version=3)

    LOGGER.debug(
        "Migration to version %s:%s successful", entry.version, entry.minor_version
    )


def _migrate_options_to_subentries(
    hass: HomeAssistant, entry: OpenAIConfigEntry
) -> None:
    """Move the conversation options of a version 1 entry into subentries."""
    options = dict(entry.options)
    # Normalize options introduced by unreleased version 1 builds.
    if options.get(CONF_REASONING_EFFORT) in (
        "",
        _LEGACY_REASONING_EFFORT_DISABLED,
    ):
        options[CONF_REASONING_EFFORT] = "none"
    if (
        strip_citations := options.pop(_LEGACY_CONF_STRIP_WEB_CITATIONS, None)
    ) is not None:
        options[CONF_WEB_SEARCH_INLINE_CITATIONS] = not strip_citations
    conversation = ConfigSubentry(
        data=MappingProxyType(options),
        subentry_type="conversation",
        title=entry.title,
        unique_id=None,
    )
    hass.config_entries.async_add_subentry(entry, conversation)

    entity_registry = er.async_get(hass)
    if entity_id := entity_registry.async_get_entity_id(
        "conversation", DOMAIN, entry.entry_id
    ):
        entity_registry.async_update_entity(
            entity_id,
            config_subentry_id=conversation.subentry_id,
            new_unique_id=conversation.subentry_id,
        )

    device_registry = dr.async_get(hass)
    if device := device_registry.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    ):
        device_registry.async_update_device(
            device.id,
            new_identifiers={(DOMAIN, conversation.subentry_id)},
            new_config_subentry_id=conversation.subentry_id,
        )

    # Azure needs a deployment name, so reuse the one the agent already uses
    ai_task_options = dict(RECOMMENDED_AI_TASK_OPTIONS)
    if CONF_CHAT_MODEL in options:
        ai_task_options[CONF_CHAT_MODEL] = options[CONF_CHAT_MODEL]
    if not options.get(CONF_RECOMMENDED):
        ai_task_options = {
            CONF_RECOMMENDED: False,
            **{
                key: options[key]
                for key in (
                    CONF_CHAT_MODEL,
                    CONF_MAX_TOKENS,
                    CONF_SEND_SAMPLING_PARAMETERS,
                    CONF_TEMPERATURE,
                    CONF_TOP_P,
                    CONF_REASONING_EFFORT,
                )
                if key in options
            },
        }
    hass.config_entries.async_add_subentry(
        entry,
        ConfigSubentry(
            data=MappingProxyType(ai_task_options),
            subentry_type="ai_task_data",
            title=DEFAULT_AI_TASK_NAME,
            unique_id=None,
        ),
    )

    hass.config_entries.async_update_entry(
        entry, options={}, version=2, minor_version=1
    )
