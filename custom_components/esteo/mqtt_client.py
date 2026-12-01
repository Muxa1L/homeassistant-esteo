"""MQTT push client for the Esteo/Chery TSP (near-real-time state updates).

Connects to the Chery EMQX broker with mutual TLS (certs shipped from the
Esteo APK, see certs/) using credentials derived client-side:

    username  = accountId
    password  = MD5(accountId + MQTT_PASSWORD_SALT) hex  (32 chars)
    client_id = app_<channelId>_<accountId>
    topic     = app/<channelId>/<accountId>/account/msgCenter/msg

Every push message is a CVBasePushBean envelope; content.data carries
data-pool field names which can be merged straight into the coordinator's
raw state. See const.py for the reverse-engineered details.
"""

from __future__ import annotations

import hashlib
import json
import logging
import ssl
from pathlib import Path
from typing import Any, Callable

from .const import (
    MQTT_BROKER_HOST,
    MQTT_BROKER_PORT,
    MQTT_PASSWORD_SALT,
    TSP_CHANNEL_ID,
)

_LOGGER = logging.getLogger(__name__)

CERTS_DIR = Path(__file__).parent / "certs"


def derive_mqtt_password(account_id: str) -> str:
    """MD5(accountId + salt) hex — matches ConfigController.getPassword().

    Java: new BigInteger(1, digest).toString(16) padded to 32 with '0' —
    identical to Python's hexdigest() (always 32 lowercase hex chars).
    """
    return hashlib.md5((account_id + MQTT_PASSWORD_SALT).encode()).hexdigest()


def mqtt_topic(account_id: str) -> str:
    """The account's push topic: app/<channelId>/<accountId>/account/msgCenter/msg."""
    return f"app/{TSP_CHANNEL_ID}/{account_id}/account/msgCenter/msg"


def mqtt_client_id(account_id: str, suffix: str = "homeassistant") -> str:
    """Unique MQTT client id: app_<channelId>_<accountId>_<suffix>.

    MUST differ from the phone app's plain app_<channelId>_<accountId> —
    brokers kick the existing client when a new one connects with the SAME
    client id (that would knock the Esteo app offline whenever HA starts,
    and the app would then nag about "activating telematics").
    """
    return f"app_{TSP_CHANNEL_ID}_{account_id}_{suffix}"


def _build_tls_context() -> ssl.SSLContext:
    """TLSv1.2 context with the Chery client certificate chain (mutual TLS)."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_verify_locations(cafile=str(CERTS_DIR / "ca.pem"))
    context.load_cert_chain(
        certfile=str(CERTS_DIR / "client.pem"),
        keyfile=str(CERTS_DIR / "client.key"),
    )
    return context


class EsteoMqttClient:
    """Paho-based MQTT listener feeding push data into a callback."""

    def __init__(
        self,
        account_id: str,
        vin: str,
        on_data: Callable[[str, dict[str, Any]], None],
        client_suffix: str = "homeassistant",
    ) -> None:
        """on_data(service_type, data_dict) is called for every valid push."""
        self._account_id = str(account_id)
        self._vin = vin
        self._on_data = on_data
        self._client_id = mqtt_client_id(self._account_id, client_suffix)
        self._client: Any = None
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    def start(self) -> None:
        """Create the paho client, connect, and start its network thread."""
        try:
            import paho.mqtt.client as mqtt  # ships with HA core (mqtt integration)
        except ImportError:
            _LOGGER.warning(
                "paho-mqtt not available — MQTT push disabled, polling only"
            )
            return

        try:
            tls = _build_tls_context()
        except (OSError, ssl.SSLError) as err:
            _LOGGER.warning("Cannot load Chery MQTT certs — push disabled: %s", err)
            return

        # paho 2.x requires CallbackAPIVersion; paho 1.x (older HA) does not
        try:
            client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION1,
                client_id=self._client_id,
            )
        except (AttributeError, TypeError):
            client = mqtt.Client(client_id=self._client_id)

        client.username_pw_set(
            self._account_id, derive_mqtt_password(self._account_id)
        )
        client.tls_set_context(tls)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.reconnect_delay_set(min_delay=5, max_delay=600)
        try:
            client.connect(MQTT_BROKER_HOST, MQTT_BROKER_PORT, keepalive=60)
            client.loop_start()
            self._client = client
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("MQTT connect failed — push disabled, polling only: %s", err)

    def stop(self) -> None:
        """Disconnect and stop the network thread."""
        if self._client is None:
            return
        try:
            self._client.disconnect()
            self._client.loop_stop()
        except Exception:  # noqa: BLE001
            pass
        self._client = None
        self._connected = False

    # ------------------------------------------------------------------
    # paho callbacks (network thread — bridge to caller's thread)
    # ------------------------------------------------------------------
    def _on_connect(self, client, userdata, flags, rc, *args) -> None:
        if rc == 0:
            self._connected = True
            client.subscribe(mqtt_topic(self._account_id), qos=1)
            _LOGGER.info("Esteo MQTT push connected for %s", self._vin)
        else:
            _LOGGER.warning("Esteo MQTT connect refused (rc=%s)", rc)

    def _on_disconnect(self, client, userdata, rc, *args) -> None:
        self._connected = False
        if rc != 0:
            _LOGGER.debug(
                "Esteo MQTT unexpected disconnect (rc=%s) — auto-reconnect", rc
            )

    def _on_message(self, client, userdata, msg) -> None:
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            _LOGGER.debug("MQTT push with non-JSON payload — ignored")
            return
        content = payload.get("content") if isinstance(payload, dict) else None
        if not isinstance(content, dict):
            _LOGGER.debug("MQTT push without content — ignored: %.200s", payload)
            return
        vin = content.get("vin")
        msg_type = content.get("type")
        data = content.get("data")
        if vin != self._vin or msg_type != 1 or not isinstance(data, dict):
            _LOGGER.debug(
                "MQTT push ignored (vin/type mismatch or no data): %.200s", content
            )
            return
        try:
            self._on_data(str(content.get("serviceType", "")), data)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("MQTT push handler failed")