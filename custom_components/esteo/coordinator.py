"""DataUpdateCoordinator for the Esteo integration."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.config_entries import ConfigEntryAuthFailed

from .api import (
    CheryTspClient,
    EsteoApiError,
    EsteoClient,
    EsteoReauthRequired,
    HydraAuthError,
    TspError,
    login_with_credentials,
)
from .const import (
    AUTH_METHOD_DIRECT,
    AUTH_METHOD_OAUTH,
    CONF_ACCESS_TOKEN,
    CONF_ACCOUNT_ID,
    CONF_CONTROL_PIN,
    CONF_ENABLE_MQTT,
    CONF_EXPIRES_AT,
    CONF_PASSWORD,
    CONF_PHONE,
    CONF_REFRESH_TOKEN,
    CONF_USER_TOKEN,
    CONF_VEHICLE_NAME,
    CONF_VIN,
    DEFAULT_SCAN_INTERVAL_SEC,
    DOMAIN,
    MIN_SCAN_INTERVAL_SEC,
)
from .models import VehicleState
from .mqtt_client import EsteoMqttClient

_LOGGER = logging.getLogger(__name__)


class EsteoCoordinator(DataUpdateCoordinator[VehicleState]):
    """Poll the Chery TSP realtime state for one vehicle."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_data: dict[str, Any],
        scan_interval: int,
        config_entry: Any = None,
    ) -> None:
        """Initialize the coordinator.

        entry_data is the config-entry data dict:
          - oauth method: access_token/refresh_token/expires_at + vin (+ user_token cache)
          - direct method: user_token + vin
        config_entry is the ConfigEntry (needed for ConfigEntryAuthFailed).
        """
        self._hass = hass
        self._entry_data = entry_data
        self.config_entry = config_entry
        self._auth_method = entry_data.get("auth_method", AUTH_METHOD_OAUTH)
        self.vin: str = entry_data[CONF_VIN]
        self.vehicle_name: str = entry_data.get(CONF_VEHICLE_NAME) or self.vin
        self.account_id: str | None = entry_data.get(CONF_ACCOUNT_ID)

        session = async_get_clientsession(hass)
        self._session = session

        # Authoritative in-memory token state. entry.data is immutable from
        # HA 2025.x onward (async_update_entry no longer mutates it), so we
        # keep tokens here and persist them back to the entry ourselves.
        self._tokens: dict[str, Any] = {
            "access_token": entry_data.get(CONF_ACCESS_TOKEN) or "",
            "refresh_token": entry_data.get(CONF_REFRESH_TOKEN) or "",
            "expires_at": int(entry_data.get(CONF_EXPIRES_AT) or 0),
        }
        self._persisted_tokens: dict[str, Any] = dict(self._tokens)
        self._esteo: EsteoClient | None = None
        if self._auth_method == AUTH_METHOD_OAUTH:
            self._esteo = EsteoClient(
                session,
                token_provider=self._token_snapshot,
                token_updater=self._store_oauth_tokens,
                relogin_handler=self._relogin_oauth,
            )

        self._tsp = CheryTspClient(
            session,
            vin=self.vin,
            token_provider=lambda: self._entry_data.get(CONF_USER_TOKEN, ""),
            relogin_handler=self._relogin_tsp,
        )
        self._task_id_ts: float = 0.0
        self._mqtt: EsteoMqttClient | None = None
        self._push_lock = asyncio.Lock()

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{self.vin}",
            update_interval=timedelta(
                seconds=max(scan_interval, MIN_SCAN_INTERVAL_SEC)
            ),
        )

    # ------------------------------------------------------------------
    # credential handling
    # ------------------------------------------------------------------
    @property
    def has_control_pin(self) -> bool:
        """Whether a control PIN is configured."""
        return bool(self._entry_data.get(CONF_CONTROL_PIN))

    async def ensure_task_id(self) -> None:
        """Ensure a FRESH taskId (from PIN check) for command authorization.

        The TSP ROTATES the taskId after every command — the official app
        re-fetches it after each completed command (setNewTaskId). Reusing a
        consumed taskId looks like a replay attack and may trigger the TSP's
        protective unbind. Therefore: NO caching — check the PIN right before
        every command.
        """
        if not self.has_control_pin:
            raise TspError(None, "No control PIN configured — add it in integration options")
        pin = self._entry_data[CONF_CONTROL_PIN]
        # OAuth mode: use the Esteo backend endpoint; direct mode: use the TSP endpoint
        if self._esteo is not None:
            result = await self._esteo.check_control_password(self.vin, pin)
        else:
            t_user_id = None
            if self.account_id:
                try:
                    t_user_id = int(self.account_id)
                except (TypeError, ValueError):
                    t_user_id = None
            result = await self._tsp.check_password(pin, t_user_id=t_user_id)
        task_id = result.get("taskId")
        if not task_id:
            raise TspError(None, f"Control PIN check returned no taskId: {result!r:.200}")
        self._tsp.set_task_id(task_id)
        _LOGGER.debug("Fresh taskId obtained for %s", self.vin)

    async def execute_command(self, coro_factory) -> Any:
        """Execute a TSP command. coro_factory: zero-arg callable → coroutine.

        Always checks the PIN for a FRESH taskId (the TSP rotates the taskId
        after each command; a reused one looks like a replay attack), then
        invalidates it after the command so the next command re-checks.
        A coroutine cannot be re-awaited, hence the factory.
        """
        await self.ensure_tsp_credentials()
        await self.ensure_task_id()
        try:
            result = await coro_factory()
            # taskId is consumed — the app refreshes it after every command
            self._tsp._task_id = None
            return result
        except TspError as err:
            _LOGGER.debug("Command failed (%s) — retrying once with a fresh taskId", err.code)
            self._tsp._task_id = None
            await self.ensure_task_id()
            result = await coro_factory()
            self._tsp._task_id = None
            return result

    def _token_snapshot(self) -> dict[str, Any]:
        """Current OAuth tokens (copy — safe to hand to EsteoClient)."""
        return dict(self._tokens)

    def _store_oauth_tokens(self, tokens: dict[str, Any]) -> None:
        """Persist refreshed OAuth tokens (in-memory + entry.data).

        Hydra rotates refresh tokens on every use, so a successfully used
        refresh token MUST be replaced everywhere immediately — otherwise a
        later reload would reuse the stale (now revoked) one and Hydra
        answers 400 invalid_grant.
        """
        self._tokens = {
            "access_token": tokens["access_token"],
            "refresh_token": tokens.get("refresh_token")
            or self._tokens.get("refresh_token", ""),
            "expires_at": int(tokens.get("expires_at") or 0),
        }
        # keep the legacy mirror in entry_data for any direct readers
        self._entry_data[CONF_ACCESS_TOKEN] = self._tokens["access_token"]
        self._entry_data[CONF_REFRESH_TOKEN] = self._tokens["refresh_token"]
        self._entry_data[CONF_EXPIRES_AT] = self._tokens["expires_at"]
        # ask HA to persist (entry object set after coordinator construction)
        if (updater := getattr(self, "_entry_update", None)) is not None:
            updater()

    def set_entry_update_callback(self, cb) -> None:
        """Register a callback that persists entry.data changes."""
        self._entry_update = cb

    async def _relogin_tsp(self) -> None:
        """Refresh TSP credentials (called by the TSP client on auth errors)."""
        if self._esteo is None:
            raise TspError(
                None,
                "TSP token was rejected; using 'direct token' setup — "
                "update the token in integration settings.",
            )
        # If the Esteo OAuth session itself is dead (e.g. Hydra returned
        # invalid_grant), login_tsp would fail with a confusing error and
        # could trigger another reactive re-login loop. Surface it as a
        # re-auth request instead.
        tokens = self._token_snapshot()
        if not tokens.get("access_token") and not tokens.get("refresh_token"):
            raise EsteoReauthRequired(
                "Esteo OAuth tokens are missing/expired — re-authenticate "
                "the integration (or re-add phone/password in options)."
            )
        creds = await self._esteo.login_tsp()
        user_token = creds.get("userToken")
        if not user_token:
            raise UpdateFailed(f"TSP re-login returned no userToken: {creds!r:.200}")
        self._entry_data[CONF_USER_TOKEN] = user_token
        if creds.get("accountId") is not None:
            self._entry_data[CONF_ACCOUNT_ID] = self.account_id = creds["accountId"]
            self.start_mqtt()  # accountId may have arrived just now
        if (updater := getattr(self, "_entry_update", None)) is not None:
            updater()
        _LOGGER.debug("TSP token refreshed for %s", self.vin)

    async def _relogin_oauth(self) -> dict[str, Any]:
        """Full phone+password re-login when the refresh token is expired.

        Creates a temporary session with unsafe cookie jar (the OAuth
        redirect chain goes through HTTP). Returns a fresh token dict and
        also refreshes the TSP credentials.
        """
        import aiohttp as _aiohttp

        phone = self._entry_data.get(CONF_PHONE)
        password = self._entry_data.get(CONF_PASSWORD)
        if not phone or not password:
            raise EsteoReauthRequired(
                "OAuth refresh token expired and no phone/password stored — "
                "re-authenticate the integration in settings."
            )
        _LOGGER.info("Performing full re-login for %s", self.vin)
        jar = _aiohttp.CookieJar(unsafe=True)
        timeout = _aiohttp.ClientTimeout(total=30)
        try:
            async with _aiohttp.ClientSession(
                cookie_jar=jar, timeout=timeout
            ) as login_session:
                tokens = await login_with_credentials(login_session, phone, password)
        except HydraAuthError as err:
            # Stored phone/password no longer valid (e.g. password changed)
            raise EsteoReauthRequired(
                f"Stored credentials were rejected during re-login: {err}"
            ) from err
        # Persist new OAuth tokens (single authoritative path — also updates
        # the in-memory token state used by EsteoClient)
        self._store_oauth_tokens(tokens)
        # The EsteoClient now has a valid access token; refresh TSP too
        await self._relogin_tsp()
        return tokens

    async def ensure_tsp_credentials(self) -> None:
        """Fetch TSP credentials on startup if not cached yet."""
        if self._entry_data.get(CONF_USER_TOKEN) or self._esteo is None:
            return
        await self._relogin_tsp()

    # ------------------------------------------------------------------
    # polling
    # ------------------------------------------------------------------
    async def _async_update_data(self) -> VehicleState:
        try:
            await self.ensure_tsp_credentials()
            raw = await self._tsp.realtime()
            if not raw:
                raise UpdateFailed("TSP returned an empty state body")
            state = VehicleState.from_data_pool(raw)
            # Best-effort: also query the location-sharing switch state
            try:
                loc = await self._tsp.query_location_sharing()
                switch = loc.get("locationSwitch")
                if switch is not None:
                    state.location_sharing_disabled = str(switch) == "1"
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Location switch query failed (ignored)")
            return state
        except EsteoReauthRequired as err:
            # Stored credentials missing/rejected → HA shows the re-auth flow
            if self.config_entry is not None:
                raise ConfigEntryAuthFailed(self.config_entry, str(err)) from err
            raise UpdateFailed(f"Esteo re-authentication required: {err}") from err
        except HydraAuthError as err:
            raise UpdateFailed(f"Esteo authentication failed: {err}") from err
        except EsteoApiError as err:
            raise UpdateFailed(f"Esteo API error: {err}") from err
        except TspError as err:
            raise UpdateFailed(f"Chery TSP error: {err}") from err

    async def async_unload(self) -> None:
        """Best-effort TSP logout (only for OAuth method)."""
        self.stop_mqtt()
        if self._esteo is not None:
            try:
                await self._esteo.logout_tsp()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------
    # MQTT push (near-real-time updates)
    # ------------------------------------------------------------------
    def start_mqtt(self) -> None:
        """Subscribe to the Chery MQTT push topic (needs accountId).

        OPT-IN feature: does nothing unless entry_data['enable_mqtt'] is set.
        Safe to call even when the broker is unreachable — the integration
        gracefully falls back to polling.
        """
        if not self._entry_data.get(CONF_ENABLE_MQTT):
            return  # feature flag: MQTT push disabled by default
        if self._mqtt is not None or not self.account_id:
            return
        self._mqtt = EsteoMqttClient(
            str(self.account_id), self.vin, self._handle_push_threadsafe
        )
        self._mqtt.start()

    def stop_mqtt(self) -> None:
        """Stop the MQTT listener (called on unload)."""
        if self._mqtt is not None:
            self._mqtt.stop()
            self._mqtt = None

    def _handle_push_threadsafe(self, service_type: str, data: dict) -> None:
        """Bridge from the paho network thread onto the HA event loop."""
        self._hass.add_job(self._handle_push, service_type, data)

    async def _handle_push(self, service_type: str, data: dict) -> None:
        """Merge a push payload (data-pool fields) into the current state."""
        _LOGGER.debug("MQTT push serviceType=%s fields=%s", service_type, list(data))
        current = self.data
        if current is None or not current.raw:
            return  # nothing to merge into — next poll will fetch a full state
        merged = dict(current.raw)
        merged.update(data)
        state = VehicleState.from_data_pool(merged)
        state.location_sharing_disabled = current.location_sharing_disabled
        # command ACK metadata is exposed but not treated as a data-pool field
        async with self._push_lock:
            self.async_set_updated_data(state)