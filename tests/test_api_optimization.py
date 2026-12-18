"""Isolated tests for API requests and OAuth refresh handling."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from enum import Enum
from importlib import import_module
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch, sentinel


def _install_import_stubs() -> None:
    """Provide the dependencies used by the API and OAuth modules."""
    aiohttp = ModuleType("aiohttp")

    class ClientError(Exception):
        """aiohttp client error stub."""

    class ClientResponseError(ClientError):
        """aiohttp response error stub."""

        def __init__(self, **kwargs: object) -> None:
            super().__init__(kwargs.get("message"))
            self.__dict__.update(kwargs)

    aiohttp.ClientError = ClientError
    aiohttp.ClientResponseError = ClientResponseError

    homeassistant = ModuleType("homeassistant")
    homeassistant.__path__ = []
    core = ModuleType("homeassistant.core")
    credentials = ModuleType("homeassistant.components.application_credentials")
    exceptions = ModuleType("homeassistant.exceptions")
    helpers = ModuleType("homeassistant.helpers")
    helpers.__path__ = []
    aiohttp_client = ModuleType("homeassistant.helpers.aiohttp_client")
    oauth2_flow = ModuleType("homeassistant.helpers.config_entry_oauth2_flow")
    const = ModuleType("homeassistant.const")

    class HomeAssistant:
        """Home Assistant stub."""

    class ConfigEntryAuthFailed(Exception):
        """Authentication failure stub."""

    # HA's OAuth errors are also aiohttp response errors. This inheritance
    # matters when a token request catches ClientResponseError.
    class OAuth2TokenRequestError(ClientResponseError):
        """Generic OAuth failure stub."""

    class OAuth2TokenRequestTransientError(OAuth2TokenRequestError):
        """Temporary OAuth failure stub."""

    class OAuth2TokenRequestReauthError(OAuth2TokenRequestError, ConfigEntryAuthFailed):
        """Permanent OAuth refresh failure stub."""

    class OAuth2Session:
        """OAuth session stub."""

    class Platform(str, Enum):
        """Platform enum stub."""

        SENSOR = "sensor"
        BINARY_SENSOR = "binary_sensor"

    core.HomeAssistant = HomeAssistant
    credentials.AuthorizationServer = credentials.ClientCredential = object
    exceptions.ConfigEntryAuthFailed = ConfigEntryAuthFailed
    exceptions.OAuth2TokenRequestError = OAuth2TokenRequestError
    exceptions.OAuth2TokenRequestTransientError = OAuth2TokenRequestTransientError
    exceptions.OAuth2TokenRequestReauthError = OAuth2TokenRequestReauthError
    aiohttp_client.async_get_clientsession = lambda _hass: None
    oauth2_flow.AbstractOAuth2Implementation = object
    oauth2_flow.LocalOAuth2ImplementationWithPkce = object
    oauth2_flow.OAuth2Session = OAuth2Session
    const.Platform = Platform

    for module in (
        aiohttp, homeassistant, core, credentials, exceptions, helpers,
        aiohttp_client, oauth2_flow, const,
    ):
        sys.modules[module.__name__] = module


with patch.dict(sys.modules):
    _install_import_stubs()
    PACKAGE = ModuleType("diapstash_api_testpkg")
    integration_path = Path(__file__).resolve().parents[1] / "custom_components" / "diapstash"
    PACKAGE.__path__ = [str(integration_path)]
    sys.modules[PACKAGE.__name__] = PACKAGE
    API = import_module(f"{PACKAGE.__name__}.api")
    AUTH = import_module(f"{PACKAGE.__name__}.application_credentials")


class TestTokenRequests(unittest.IsolatedAsyncioTestCase):
    """Exercise the actual token POST handling without network access."""

    def setUp(self) -> None:
        self.impl = AUTH.DiapStashOAuth2Implementation()
        self.impl.hass = sentinel.hass
        self.impl.client_id = sentinel.client_id
        self.impl.client_secret = None
        self.impl.token_url = AUTH.OAUTH2_TOKEN
        self.post = AsyncMock()
        http = SimpleNamespace(post=self.post)
        self.enterContext(patch.object(AUTH, "async_get_clientsession", return_value=http))

    async def test_refresh_errors_reach_first_data_request(self) -> None:
        session = SimpleNamespace(
            implementation=self.impl, token={"refresh_token": sentinel.current}
        )

        async def ensure_valid() -> None:
            session.token = await self.impl._async_refresh_token(session.token)

        session.async_ensure_token_valid = ensure_valid
        client = API.DiapStashApiClient(self.impl.hass, session)
        for status, code, expected in (
            (400, "invalid_grant", AUTH.OAuth2TokenRequestReauthError),
            (400, "temporarily_unavailable", AUTH.OAuth2TokenRequestTransientError),
            (429, "slow_down", AUTH.OAuth2TokenRequestTransientError),
            (503, "server_error", AUTH.OAuth2TokenRequestTransientError),
            (400, "invalid_request", AUTH.OAuth2TokenRequestError),
        ):
            with self.subTest(status=status, code=code):
                self.post.reset_mock()
                self.post.return_value = SimpleNamespace(
                    status=status,
                    request_info=None,
                    headers={},
                    history=(),
                    text=AsyncMock(return_value=json.dumps({"error": code})),
                )
                with (
                    self.assertLogs(AUTH.__name__, level="WARNING"),
                    self.assertRaises(expected) as ctx,
                ):
                    await client.async_get_latest_change()
                self.assertIs(type(ctx.exception), expected)
                self.assertEqual(self.impl.last_refresh_error_code, code)
                self.assertEqual(self.impl.last_refresh_error_status, status)
                self.post.assert_awaited_once()

    async def test_http_exception_without_oauth_body_remains_retryable(self) -> None:
        self.post.side_effect = AUTH.ClientResponseError(
            status=503, message="unavailable", request_info=None, headers={}, history=()
        )
        with self.assertRaises(AUTH.OAuth2TokenRequestTransientError):
            await self.impl._async_refresh_token({"refresh_token": sentinel.current})
        self.assertEqual(self.impl.last_refresh_error_code, "http_error")

    async def test_incomplete_response_does_not_replace_stored_token(self) -> None:
        token = {"refresh_token": sentinel.current}
        self.post.return_value = SimpleNamespace(
            status=200, json=AsyncMock(return_value={"expires_in": 3600})
        )
        with self.assertRaises(AUTH.ClientError) as ctx:
            await self.impl._async_refresh_token(token)
        self.assertNotIsInstance(ctx.exception, AUTH.OAuth2TokenRequestError)
        self.assertIs(token["refresh_token"], sentinel.current)

    async def test_refresh_uses_latest_replacement_across_requests(self) -> None:
        token = {"refresh_token": sentinel.current}
        for response, sent, retained in (
            ({}, sentinel.current, sentinel.current),
            ({"refresh_token": sentinel.replacement}, sentinel.current, sentinel.replacement),
            ({}, sentinel.replacement, sentinel.replacement),
        ):
            body = {"access_token": sentinel.access, "expires_in": 3600, **response}
            self.post.return_value = SimpleNamespace(status=200, json=AsyncMock(return_value=body))
            token = await self.impl._async_refresh_token(token)
            self.assertIs(self.post.await_args.kwargs["data"]["refresh_token"], sent)
            self.assertIs(token["refresh_token"], retained)
            self.assertEqual(self.impl.last_refresh_token_rotated, sent is not retained)


class TestApiOptimizationHelpers(unittest.TestCase):
    """Test request-control helpers without Home Assistant installed."""

    def test_rate_limit_delay_prefers_retry_after(self) -> None:
        headers = {"Retry-After": "45", "RateLimit": "r=0, w=900"}
        self.assertEqual(API._rate_limit_retry_after(headers), 45)

    def test_rate_limit_delay_reads_window(self) -> None:
        self.assertEqual(API._rate_limit_retry_after({"RateLimit": "r=0; w=321"}), 321)

    def test_integer_counter_validation(self) -> None:
        self.assertEqual(API._int_value(12), 12)
        self.assertEqual(API._int_value("13"), 13)
        self.assertIsNone(API._int_value(True))
        self.assertIsNone(API._int_value(1.5))


class TestApiRequestFlow(unittest.IsolatedAsyncioTestCase):
    """Test optimized async request behavior."""

    async def test_rate_limit_does_not_try_fallback_base(self) -> None:
        client = object.__new__(API.DiapStashApiClient)
        urls: list[str] = []

        async def rate_limited(url: str):
            urls.append(url)
            raise API.DiapStashApiError("limited", status=429, retry_after=60)

        client._get_json_url = rate_limited
        with self.assertRaises(API.DiapStashApiError):
            await client._api_get("/history/latest-change")
        self.assertEqual(len(urls), 1)

    async def test_temporary_forced_refresh_failure_does_not_start_reauth(self) -> None:
        client = object.__new__(API.DiapStashApiClient)

        class Session:
            async def async_refresh_token(self) -> None:
                raise RuntimeError("temporary failure")

        client.oauth_session = Session()
        with self.assertRaises(API.DiapStashApiError):
            await client._force_refresh_token()

    async def test_permanent_forced_refresh_failure_starts_reauth(self) -> None:
        client = object.__new__(API.DiapStashApiClient)

        class Session:
            async def async_refresh_token(self) -> None:
                raise API.OAuth2TokenRequestReauthError(message="invalid grant")

        client.oauth_session = Session()
        with self.assertRaises(API.ConfigEntryAuthFailed):
            await client._force_refresh_token()

    async def test_embedded_type_details_skip_catalog_request(self) -> None:
        client = object.__new__(API.DiapStashApiClient)

        async def unexpected_catalog_request(_type_id):
            self.fail("embedded details should avoid a catalog request")

        client.async_resolve_catalog_type = unexpected_catalog_request
        info = await client._resolve_diaper_info(
            {
                "typeId": 27,
                "size": "L",
                "type": {
                    "name": "LittlePawz",
                    "brand": {"name": "ABUniverse"},
                    "variant": {"name": "Blue", "primaryImage": {"url": "https://example.test/variant.png"}},
                },
            }
        )
        self.assertEqual(info["name"], "LittlePawz")
        self.assertEqual(info["brand"], "ABUniverse")
        self.assertEqual(info["variant"], "Blue")
        self.assertEqual(info["image_url"], "https://example.test/variant.png")

    async def test_latest_change_404_means_no_recorded_change(self) -> None:
        client = object.__new__(API.DiapStashApiClient)

        async def not_found(_path, _query=None, *, fallback_on_not_found=True):
            self.assertFalse(fallback_on_not_found)
            raise API.DiapStashApiError("not found", status=404)

        client._api_get = not_found
        change, url = await client.async_get_latest_change()
        self.assertIsNone(change)
        self.assertIsNone(url)

    async def test_current_change_uses_aggregate_endpoints(self) -> None:
        client = object.__new__(API.DiapStashApiClient)
        start = datetime.now(timezone.utc) - timedelta(minutes=10)
        previous_end = start - timedelta(minutes=5)

        async def latest_change():
            return (
                {
                    "id": 123,
                    "startTime": start.isoformat(),
                    "endTime": None,
                    "tags": ["night"],
                    "note": "test note",
                    "diapers": [
                        {
                            "order": 0,
                            "typeId": 27,
                            "size": "L",
                            "type": {"name": "LittlePawz", "brand": {"name": "ABUniverse"}},
                        },
                        {
                            "order": 1,
                            "typeId": 99,
                            "size": "Boost",
                            "type": {"name": "Booster", "brand": {"name": "Example"}},
                        },
                    ],
                },
                "https://api.diapstash.com/api/v1/history/latest-change",
            )

        async def history_stats():
            return {
                "changeCount": 42,
                "changesByPeriod": {"monthToDate": 7, "yearToDate": 30},
            }

        async def history_streak():
            return {
                "changeCount": 2,
                "totalTimeInDiaperMinutes": 60,
                "endAt": previous_end.isoformat(),
            }

        async def unexpected_history_paging():
            self.fail("full history paging must not be used")

        client.async_get_latest_change = latest_change
        client.async_get_history_stats = history_stats
        client.async_get_history_streak = history_streak
        client.async_get_all_history = unexpected_history_paging
        data = await client.async_get_current_diaper(enable_stock=False, enable_stats=True)

        self.assertTrue(data.wearing)
        self.assertEqual(data.total_changes, 42)
        self.assertEqual(data.month_count, 7)
        self.assertEqual(data.year_count, 30)
        self.assertEqual(data.streak_count, 3)
        self.assertEqual(data.boosters_count, 1)
        self.assertEqual(data.change_tags, ["night"])
        self.assertEqual(data.change_note, "test note")


if __name__ == "__main__":
    unittest.main()
