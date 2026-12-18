import asyncio
import json
import secrets
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any, Dict

from awscrt import mqtt5
from awsiot import mqtt5_client_builder  # type: ignore[import-untyped]

from pyhon import const, log
from pyhon.appliance import HonAppliance

if TYPE_CHECKING:
    from pyhon import Hon

_LOGGER = log.get_logger(__name__)

# The client only receives, so without a short keep-alive it sends nothing for
# minutes. A NAT or router that drops idle TCP mappings then cuts the connection
# silently: the cloud stops delivering, and pyhon notices only at the next
# PINGREQ. The awscrt default is 1200 s.
KEEP_ALIVE_INTERVAL = 60
# The hOn broker closes every connection 8 h after it was opened. A new
# connection is opened and subscribed shortly before that, and only then the old
# one is stopped, so no message is lost at the cut.
RENEW_AFTER = 7 * 3600 + 50 * 60
# Each renewal needs a password login; a failed one is retried at most once
# before the broker cuts the old connection.
RENEW_RETRY_AFTER = 5 * 60
CONNECT_TIMEOUT = 30


# pylint: disable=too-many-instance-attributes
class MQTTClient:
    def __init__(self, hon: "Hon", mobile_id: str) -> None:
        self._client: mqtt5.Client | None = None
        self._hon = hon
        self._mobile_id = mobile_id or const.MOBILE_ID
        self._api = hon.api
        self._appliances = hon.appliances
        self._connection = False
        self._subscribed = False
        self._needs_reauth = False
        self._watchdog_task: asyncio.Task[None] | None = None
        self._subscribe_task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False
        # Lifecycle callbacks of a replaced client must not change the state of
        # the current one, so every client gets its own generation number.
        self._generation = 0
        self._renewal: tuple[int, asyncio.Future[bool]] | None = None
        self._connected_at: float | None = None
        self._next_renewal_try = 0.0
        self._event_ids: dict[str, int] = {}
        self._offline_since_event: set[str] = set()

    @property
    def client(self) -> mqtt5.Client:
        if self._client is not None:
            return self._client
        raise AttributeError("Client is not set")

    async def create(self) -> "MQTTClient":
        self._loop = asyncio.get_running_loop()
        await self._start()
        await self.start_watchdog()
        return self

    def _on_lifecycle_stopped(
        self, lifecycle_stopped_data: mqtt5.LifecycleStoppedData
    ) -> None:
        _LOGGER.info("Lifecycle Stopped: %s", str(lifecycle_stopped_data))

    def _resolve_renewal(self, generation: int, connected: bool) -> bool:
        """Report the result of a renewal client's connection attempt."""
        renewal = self._renewal
        if renewal is None or renewal[0] != generation:
            return False
        future = renewal[1]

        def resolve() -> None:
            if not future.done():
                future.set_result(connected)

        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(resolve)
        return True

    def _on_lifecycle_connection_success(
        self,
        lifecycle_connect_success_data: mqtt5.LifecycleConnectSuccessData,
        generation: int = 0,
    ) -> None:
        _LOGGER.info(
            "Lifecycle Connection Success: %s", str(lifecycle_connect_success_data)
        )
        if self._resolve_renewal(generation, True) or generation != self._generation:
            return
        self._connection = True
        self._connected_at = time.time()
        settings = lifecycle_connect_success_data.negotiated_settings
        if settings is None or not settings.rejoined_session:
            # Resubscribe to all topics after reconnection
            # This is needed because we use a new client_id each time (no session persistence)
            _LOGGER.info("MQTT connection established, subscribing")
            self._subscribed = False
            if self._loop is not None and not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._start_subscribe_task)
        else:
            _LOGGER.info("Rejoined existing session")

    def _on_lifecycle_attempting_connect(
        self,
        lifecycle_attempting_connect_data: mqtt5.LifecycleAttemptingConnectData,
    ) -> None:
        _LOGGER.info(
            "Lifecycle Attempting Connect - %s", str(lifecycle_attempting_connect_data)
        )

    def _on_lifecycle_connection_failure(
        self,
        lifecycle_connection_failure_data: mqtt5.LifecycleConnectFailureData,
        generation: int = 0,
    ) -> None:
        _LOGGER.info(
            "Lifecycle Connection Failure - %s", str(lifecycle_connection_failure_data)
        )
        if self._resolve_renewal(generation, False) or generation != self._generation:
            return
        self._connection = False
        connack = lifecycle_connection_failure_data.connack_packet
        if connack is not None and connack.reason_code in (
            mqtt5.ConnectReasonCode.NOT_AUTHORIZED,
            mqtt5.ConnectReasonCode.BAD_USERNAME_OR_PASSWORD,
        ):
            _LOGGER.info(
                "MQTT connection rejected as unauthorized, will re-authenticate"
            )
            self._needs_reauth = True
            if self._client is not None:
                # Stop the client's own reconnect loop immediately, otherwise it
                # keeps retrying with the same stale token until the watchdog
                # notices and restarts with a fresh one.
                self._client.stop()

    def _on_lifecycle_disconnection(
        self,
        lifecycle_disconnect_data: mqtt5.LifecycleDisconnectData,
        generation: int = 0,
    ) -> None:
        if generation != self._generation or self._closed:
            _LOGGER.info("Lifecycle Disconnection - %s", str(lifecycle_disconnect_data))
            return
        self._connection = False
        # Messages sent until the next subscription are lost; the planned 8 h cut
        # is avoided by renewing the connection, so this one was unexpected.
        _LOGGER.warning("MQTT connection lost: %s", str(lifecycle_disconnect_data))

    def _on_publish_received(self, data: mqtt5.PublishReceivedData) -> None:
        # AWS CRT invokes callbacks on a worker thread. Handle the message on the
        # owning asyncio loop instead, and ignore anything arriving after close.
        if self._closed or not self._loop or self._loop.is_closed():
            return
        self._loop.call_soon_threadsafe(self._process_publish, data)

    def _process_publish(self, data: mqtt5.PublishReceivedData) -> None:
        if self._closed:
            return
        if not (data and data.publish_packet and data.publish_packet.payload):
            return
        topic = data.publish_packet.topic or ""
        payload = data.publish_packet.payload.decode(errors="replace")
        try:
            self._handle_message(topic, json.loads(payload))
        # awscrt only prints exceptions from this callback to stderr, outside the HA log
        except Exception as error:  # pylint: disable=broad-exception-caught
            _LOGGER.exception(
                "MQTT message handling failed (%s: %s): %s - %s",
                type(error).__name__,
                error,
                topic,
                payload,
            )

    async def close(self) -> None:
        """Stop reconnects and ignore queued callbacks after unload."""
        self._closed = True
        for task in (self._watchdog_task, self._subscribe_task):
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        self._watchdog_task = None
        self._subscribe_task = None
        if self._client:
            self._client.stop()
            self._client = None
        self._connection = False
        self._subscribed = False

    def _handle_message(self, topic: str, payload: Dict[str, Any]) -> None:
        _LOGGER.info("%s - %s", topic, payload)
        # A multi-zone appliance (e.g. a wine cellar) is loaded as one appliance
        # per zone plus the base appliance, all on the same topics: each of them
        # needs the update, not only the first one.
        appliances = [
            a for a in self._appliances if topic in a.info["topics"]["subscribe"]
        ]
        if not appliances:
            _LOGGER.warning("No appliance for topic %s", topic)
            return
        mac = appliances[0].mac_address
        if "appliancestatus" in topic:
            if not self._check_event_id(appliances[0], payload):
                return
            self._offline_since_event.discard(mac)
        elif "disconnected" in topic:
            self._offline_since_event.add(mac)
        for appliance in appliances:
            self._update_appliance(appliance, topic, payload)
        if "appliancestatus" in topic and self._cycle_finished(payload):
            self._hon.cycle_finished(mac)
        self._hon.notify()

    def _check_event_id(self, appliance: HonAppliance, payload: Dict[str, Any]) -> bool:
        """Log missed messages; return False for a duplicate.

        eventId grows by 1 with every status message of an appliance and drops
        to 0 when the appliance resets it (e.g. after a power cut). parOldVal
        cannot be used instead: it often differs from the last value sent.
        """
        try:
            event_id = int(payload["eventId"])
        except (KeyError, TypeError, ValueError):
            return True
        mac = appliance.mac_address
        last = self._event_ids.get(mac)
        if last is not None and event_id == last:
            # Both clients deliver it while the connection is being renewed
            _LOGGER.debug("%s: duplicate message %d", appliance.nick_name, event_id)
            return False
        self._event_ids[mac] = event_id
        if last is not None and event_id > last + 1:
            # An appliance that was offline could not send its messages, that is
            # not an error of this connection.
            log_missed = (
                _LOGGER.info if mac in self._offline_since_event else _LOGGER.warning
            )
            log_missed(
                "%s: %d MQTT messages missed (eventId %d -> %d)",
                appliance.nick_name,
                event_id - last - 1,
                last,
                event_id,
            )
        return True

    @staticmethod
    def _cycle_finished(payload: Dict[str, Any]) -> bool:
        """machMode changed to 7 (END_MODE)."""
        return any(
            parameter.get("parName") == "machMode"
            and str(parameter.get("parNewVal")) == "7"
            and str(parameter.get("parOldVal")) != "7"
            for parameter in payload.get("parameters", [])
        )

    @staticmethod
    def _update_appliance(
        appliance: HonAppliance, topic: str, payload: Dict[str, Any]
    ) -> None:
        if topic and "appliancestatus" in topic:
            appliance.update_parameters(payload["parameters"])
            # A status update comes from the appliance, so it is online, even if the
            # presence "connected" message was missed. Without this, an appliance
            # that was offline when HA started keeps machMode forced to 0.
            appliance.connection = True
            appliance.attributes.setdefault("lastConnEvent", {})["category"] = (
                "CONNECTED"
            )
            appliance.refresh_derived_attributes()
            appliance.sync_params_to_command("settings")
        elif topic and "disconnected" in topic:
            _LOGGER.info(
                "Disconnected %s: %s",
                appliance.nick_name,
                payload.get("disconnectReason"),
            )
            appliance.connection = False
            # The connectivity sensors read lastConnEvent, which REST only loads at
            # startup. Keep it in step with the presence messages.
            appliance.attributes.setdefault("lastConnEvent", {})["category"] = (
                "DISCONNECTED"
            )
        elif topic and "connected" in topic:
            appliance.connection = True
            appliance.attributes.setdefault("lastConnEvent", {})["category"] = (
                "CONNECTED"
            )
            _LOGGER.info("Connected %s", appliance.nick_name)
        elif topic and "discovery" in topic:
            _LOGGER.info("Discovered %s", appliance.nick_name)

    async def _start(self) -> None:
        # A new generation first, so that stopping the old client cannot touch
        # the state of the new one.
        self._generation += 1
        self._connection = False
        self._connected_at = None
        if self._client is not None:
            self._client.stop()
        if self._needs_reauth:
            _LOGGER.info("Re-authenticating before reconnecting to mqtt")
            await self._api.auth.refresh()
            self._needs_reauth = False
        aws_token = await self._api.load_aws_token()
        id_token = self._api.auth.id_token
        loop = asyncio.get_running_loop()
        self._client = await loop.run_in_executor(
            None, self._build_mqtt_client, aws_token, id_token, self._generation
        )
        self.client.start()

    async def _renew(self) -> None:
        """Replace the connection before the broker closes it (8 h limit)."""
        _LOGGER.info("Renewing mqtt connection before the 8 h limit")
        loop = asyncio.get_running_loop()
        generation = self._generation + 1
        connected: asyncio.Future[bool] = loop.create_future()
        self._renewal = (generation, connected)
        client: mqtt5.Client | None = None
        renewed = False
        try:
            # The id_token stays valid for 8 h from the password login, and the
            # broker needs a valid one, so a session refresh is not enough.
            await self._api.auth.authenticate()
            aws_token = await self._api.load_aws_token()
            id_token = self._api.auth.id_token
            client = await loop.run_in_executor(
                None, self._build_mqtt_client, aws_token, id_token, generation
            )
            client.start()
            if not await asyncio.wait_for(connected, CONNECT_TIMEOUT):
                raise ConnectionError("connection refused")
            if not await loop.run_in_executor(None, self._subscribe_topics, client):
                raise ConnectionError("subscription failed")
            old, self._client = self._client, client
            self._generation = generation
            self._connection = True
            self._subscribed = True
            self._connected_at = time.time()
            renewed = True
            if old is not None:
                old.stop()
            _LOGGER.info("MQTT connection renewed")
        except Exception as error:  # pylint: disable=broad-exception-caught
            self._next_renewal_try = time.time() + RENEW_RETRY_AFTER
            _LOGGER.warning(
                "MQTT connection renewal failed, keeping the current one: %r", error
            )
        finally:
            self._renewal = None
            if client is not None and not renewed:
                client.stop()

    def _renewal_due(self) -> bool:
        now = time.time()
        return (
            self._connected_at is not None
            and now - self._connected_at >= RENEW_AFTER
            and now >= self._next_renewal_try
        )

    def _build_mqtt_client(
        self, aws_token: str, id_token: str, generation: int
    ) -> mqtt5.Client:
        client: mqtt5.Client = mqtt5_client_builder.websockets_with_custom_authorizer(
            endpoint=const.AWS_ENDPOINT,
            auth_authorizer_name=const.AWS_AUTHORIZER,
            auth_authorizer_signature=aws_token,
            auth_token_key_name="token",
            auth_token_value=id_token,
            client_id=f"{self._mobile_id}_{secrets.token_hex(8)}",
            on_lifecycle_stopped=self._on_lifecycle_stopped,
            on_lifecycle_connection_success=lambda data: (
                self._on_lifecycle_connection_success(data, generation)
            ),
            on_lifecycle_attempting_connect=self._on_lifecycle_attempting_connect,
            on_lifecycle_connection_failure=lambda data: (
                self._on_lifecycle_connection_failure(data, generation)
            ),
            on_lifecycle_disconnection=lambda data: self._on_lifecycle_disconnection(
                data, generation
            ),
            on_publish_received=self._on_publish_received,
            enable_metrics_collection=False,
            keep_alive_interval_sec=KEEP_ALIVE_INTERVAL,
        )
        return client

    def _start_subscribe_task(self) -> asyncio.Task[None]:
        """Subscribe the current client; one subscription at a time."""
        if self._subscribe_task is None or self._subscribe_task.done():
            self._subscribe_task = asyncio.get_running_loop().create_task(
                self._subscribe_current()
            )
        return self._subscribe_task

    async def _subscribe_current(self) -> None:
        client = self._client
        if self._closed or self._subscribed or client is None:
            return
        # subscribe() blocks until SUBACK, so keep it off the event loop
        loop = asyncio.get_running_loop()
        if await loop.run_in_executor(None, self._subscribe_topics, client):
            if client is self._client:
                self._subscribed = True

    def _subscribe_appliances(self) -> None:
        if self._subscribe_topics(self._client):
            self._subscribed = True

    def _subscribe_topics(self, client: mqtt5.Client | None) -> bool:
        try:
            if client is None:
                raise AttributeError("Client is not set")
            for topic in self._topics():
                self._subscribe(client, topic)
            return True
        # Any failure (no client yet, timeout, awscrt error) only leaves _subscribed
        # False; the watchdog retries, so log it instead of crashing the caller.
        except Exception as e:  # pylint: disable=broad-exception-caught
            _LOGGER.error("Error subscribing to appliances: %s - %s", repr(e), str(e))
            return False

    def _topics(self) -> list[str]:
        # Zone clones of a multi-zone appliance share the base appliance's topics
        topics: list[str] = []
        for appliance in self._appliances:
            for topic in appliance.info.get("topics", {}).get("subscribe", []):
                if topic not in topics:
                    topics.append(topic)
        return topics

    @staticmethod
    def _subscribe(client: mqtt5.Client, topic: str) -> None:
        # A transport error or timeout raises from result() and leaves the client
        # unsubscribed for the watchdog. A refusal is logged and the other topics
        # still go ahead; refused topics are tried again on the next connection.
        suback = client.subscribe(
            mqtt5.SubscribePacket([mqtt5.Subscription(topic)])
        ).result(10)
        codes = list(suback.reason_codes or [])
        refused = [code for code in codes if int(code) >= 0x80]
        if refused or not codes:
            _LOGGER.warning(
                "Subscription to %s refused: %s",
                topic,
                ", ".join(getattr(code, "name", str(code)) for code in refused)
                or "no reason code",
            )
            return
        _LOGGER.info("Subscribed to topic %s", topic)

    async def start_watchdog(self) -> None:
        if not self._watchdog_task or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog())

    async def _watchdog(self) -> None:
        while not self._closed:
            await asyncio.sleep(5)
            try:
                if not self._connection:
                    _LOGGER.info("Restart mqtt connection")
                    await self._start()
                    # Give the fresh client time to finish its handshake before
                    # the next check, otherwise it gets torn down and rebuilt
                    # every 5 seconds while still connecting.
                    await asyncio.sleep(25)
                elif not self._subscribed:
                    _LOGGER.info("Resubscribing to appliance topics")
                    await self._start_subscribe_task()
                elif self._renewal_due():
                    await self._renew()
            except Exception as error:  # pylint: disable=broad-except
                # A transient failure inside _start() (token refresh, AWS token
                # fetch, client build) used to escape and kill this task
                # silently; the connection was then never restarted and all
                # updates stopped until a manual reload. Log and keep going.
                _LOGGER.warning("MQTT watchdog iteration failed, retrying: %r", error)
