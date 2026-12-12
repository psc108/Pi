"""USP (TR-369) client over MQTT-over-WebSocket for the BT/EE Smart Hub.

Transport: wss://<hub>/ws, MQTT 3.1.1, admin auth, USP Records wrapping USP
Msgs in a NoSessionContextRecord. Requests are correlated to responses by the
msg_id inside the wrapped Msg; the reply-to topic is conveyed MQTT-3.1.1 style
by appending it to the request topic (the hub GUI does the same).

The hub's broker enforces topic ACLs and the agent silently drops any Record
whose ``to_id`` does not match its real endpoint id, so ``agent_id`` on the
transport MUST be the value captured from a live GUI session.

Folded in from HouseSentinel; the only change is that the transport parameters
(host, credentials, topics) arrive as a plain object rather than that project's
Config, so pimon's helper can own the credential store.
"""

from __future__ import annotations

import logging
import ssl
import threading
import uuid
from dataclasses import dataclass, field
from typing import Protocol

import paho.mqtt.client as mqtt

from . import usp_msg_pb2 as um
from . import usp_record_pb2 as ur

log = logging.getLogger("pimon.helper.router.usp")


class Transport(Protocol):
    """The connection parameters UspClient needs (see router.RouterTransport)."""

    hub_host: str
    hub_port: int
    hub_ws_path: str
    hub_user: str
    hub_password: str
    hub_agent_id: str
    controller_id: str
    usp_timeout_s: float

    @property
    def request_topic(self) -> str: ...

    @property
    def response_topic(self) -> str: ...

    def reply_to_topic(self, device_id: str) -> str: ...


class UspError(Exception):
    """A USP-level Error response (err_code + message)."""

    def __init__(self, code: int, msg: str):
        super().__init__(f"USP error {code}: {msg}")
        self.code = code
        self.msg = msg


class UspTimeout(Exception):
    """No response within the configured timeout."""


@dataclass
class _Pending:
    event: threading.Event = field(default_factory=threading.Event)
    record: ur.Record | None = None


class UspClient:
    """Synchronous request/response USP client.

    Usage:
        with UspClient(transport) as c:
            info = c.get(["Device.DeviceInfo."])
    """

    def __init__(self, cfg: Transport):
        self.cfg = cfg
        self.device_id = str(uuid.uuid4())
        self.reply_to = cfg.reply_to_topic(self.device_id)
        self._pending: dict[str, _Pending] = {}
        self._lock = threading.Lock()
        self._connected = threading.Event()
        self._connect_rc: int | None = None

        self._client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"gui-{uuid.uuid4()}",
            protocol=mqtt.MQTTv311,
            transport="websockets",
        )
        self._client.ws_set_options(path=cfg.hub_ws_path)
        self._client.tls_set(cert_reqs=ssl.CERT_NONE)
        self._client.tls_insecure_set(True)  # hub uses a private BT CA cert
        self._client.username_pw_set(cfg.hub_user, cfg.hub_password)
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message

    # -- context manager --------------------------------------------------
    def __enter__(self) -> UspClient:
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def connect(self) -> None:
        self._client.connect(self.cfg.hub_host, self.cfg.hub_port, keepalive=30)
        self._client.loop_start()
        if not self._connected.wait(timeout=self.cfg.usp_timeout_s):
            self._client.loop_stop()
            raise UspTimeout("MQTT connect timed out")
        if self._connect_rc not in (0, "Success", None):
            raise ConnectionError(f"MQTT connect failed: rc={self._connect_rc}")

    def close(self) -> None:
        try:
            self._client.loop_stop()
            self._client.disconnect()
        except Exception:  # best-effort teardown
            pass

    # -- MQTT callbacks ---------------------------------------------------
    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        self._connect_rc = getattr(reason_code, "value", reason_code)
        log.debug("connected rc=%s", reason_code)
        client.subscribe(self.reply_to, qos=1)
        client.subscribe(self.cfg.response_topic, qos=1)
        self._connected.set()

    def _on_message(self, client, userdata, message):
        try:
            rec = ur.Record()
            rec.ParseFromString(message.payload)
        except Exception as exc:
            log.warning("undecodable record on %s: %r", message.topic, exc)
            return
        msg = self._unwrap(rec)
        if msg is None:
            return
        msg_id = msg.header.msg_id
        with self._lock:
            pending = self._pending.get(msg_id)
        if pending is None:
            log.debug(
                "unsolicited/unknown msg_id=%s type=%s",
                msg_id,
                um.Header.MsgType.Name(msg.header.msg_type),
            )
            return
        pending.record = rec
        pending.event.set()

    # -- USP framing ------------------------------------------------------
    @staticmethod
    def _unwrap(rec: ur.Record) -> um.Msg | None:
        which = rec.WhichOneof("record_type")
        if which == "no_session_context":
            payload = rec.no_session_context.payload
        elif which == "session_context":
            payload = b"".join(rec.session_context.payload)
        else:
            return None
        msg = um.Msg()
        msg.ParseFromString(payload)
        return msg

    def _publish_topic(self) -> str:
        """Request topic with the reply-to appended, MQTT-3.1.1 USP style:
        '<request>/reply-to=<reply topic with / percent-encoded>'. The hub
        GUI encodes only '/' (to %2F), leaving ':' and '-' literal."""
        encoded = self.reply_to.replace("/", "%2F")
        return f"{self.cfg.request_topic}/reply-to={encoded}"

    def _wrap(self, msg: um.Msg) -> bytes:
        rec = ur.Record()
        rec.version = "1.0"
        rec.from_id = self.cfg.controller_id
        rec.to_id = self.cfg.hub_agent_id
        rec.payload_security = ur.Record.PLAINTEXT
        rec.no_session_context.payload = msg.SerializeToString()
        return rec.SerializeToString()

    def _request(self, msg: um.Msg) -> um.Msg:
        msg_id = msg.header.msg_id
        pending = _Pending()
        with self._lock:
            self._pending[msg_id] = pending

        self._client.publish(self._publish_topic(), payload=self._wrap(msg), qos=1)

        try:
            if not pending.event.wait(timeout=self.cfg.usp_timeout_s):
                raise UspTimeout(
                    f"no response to {um.Header.MsgType.Name(msg.header.msg_type)} "
                    f"(msg_id={msg_id}); check the endpoint id"
                )
        finally:
            with self._lock:
                self._pending.pop(msg_id, None)

        resp = self._unwrap(pending.record)
        if resp is None:
            raise UspError(0, "response was not a USP message record")
        body = resp.body.WhichOneof("msg_body")
        if body == "error":
            e = resp.body.error
            raise UspError(e.err_code, e.err_msg)
        return resp

    @staticmethod
    def _new_msg(msg_type) -> um.Msg:
        msg = um.Msg()
        msg.header.msg_id = uuid.uuid4().hex[:12]
        msg.header.msg_type = msg_type
        return msg

    # -- high-level operations -------------------------------------------
    def get(self, paths: list[str], max_depth: int = 0) -> dict[str, str]:
        """USP Get. Returns a flat {full_param_path: value} dict."""
        msg = self._new_msg(um.Header.GET)
        msg.body.request.get.param_paths.extend(paths)
        msg.body.request.get.max_depth = max_depth
        resp = self._request(msg)
        out: dict[str, str] = {}
        for rpr in resp.body.response.get_resp.req_path_results:
            if rpr.err_code:
                raise UspError(rpr.err_code, f"{rpr.requested_path}: {rpr.err_msg}")
            for res in rpr.resolved_path_results:
                for k, v in res.result_params.items():
                    out[f"{res.resolved_path}{k}"] = v
        return out

    def get_instances(
        self, obj_paths: list[str], first_level_only: bool = False
    ) -> list[str]:
        msg = self._new_msg(um.Header.GET_INSTANCES)
        msg.body.request.get_instances.obj_paths.extend(obj_paths)
        msg.body.request.get_instances.first_level_only = first_level_only
        resp = self._request(msg)
        out: list[str] = []
        for rpr in resp.body.response.get_instances_resp.req_path_results:
            if rpr.err_code:
                raise UspError(rpr.err_code, f"{rpr.requested_path}: {rpr.err_msg}")
            for inst in rpr.curr_insts:
                out.append(inst.instantiated_obj_path)
        return out

    def set(
        self, obj_path: str, params: dict[str, str], allow_partial: bool = False
    ) -> None:
        """USP Set on a single object path."""
        msg = self._new_msg(um.Header.SET)
        s = msg.body.request.set
        s.allow_partial = allow_partial
        upd = s.update_objs.add()
        upd.obj_path = obj_path
        for param, value in params.items():
            ps = upd.param_settings.add()
            ps.param = param
            ps.value = value
            ps.required = True
        resp = self._request(msg)
        for r in resp.body.response.set_resp.updated_obj_results:
            st = r.oper_status
            if st.WhichOneof("oper_status") == "oper_failure":
                raise UspError(st.oper_failure.err_code, st.oper_failure.err_msg)

    def add(self, obj_path: str, params: dict[str, str]) -> str:
        """USP Add; returns the instantiated object path."""
        msg = self._new_msg(um.Header.ADD)
        a = msg.body.request.add
        a.allow_partial = False
        co = a.create_objs.add()
        co.obj_path = obj_path
        for param, value in params.items():
            ps = co.param_settings.add()
            ps.param = param
            ps.value = value
            ps.required = True
        resp = self._request(msg)
        for r in resp.body.response.add_resp.created_obj_results:
            st = r.oper_status
            if st.WhichOneof("oper_status") == "oper_failure":
                raise UspError(st.oper_failure.err_code, st.oper_failure.err_msg)
            return st.oper_success.instantiated_path
        return ""

    def delete(self, obj_paths: list[str]) -> None:
        msg = self._new_msg(um.Header.DELETE)
        d = msg.body.request.delete
        d.allow_partial = False
        d.obj_paths.extend(obj_paths)
        resp = self._request(msg)
        for r in resp.body.response.delete_resp.deleted_obj_results:
            st = r.oper_status
            if st.WhichOneof("oper_status") == "oper_failure":
                raise UspError(st.oper_failure.err_code, st.oper_failure.err_msg)

    def operate(
        self,
        command: str,
        input_args: dict[str, str] | None = None,
        send_resp: bool = True,
    ) -> dict[str, str]:
        """USP Operate (e.g. Device.Reboot()). Returns output args."""
        msg = self._new_msg(um.Header.OPERATE)
        op = msg.body.request.operate
        op.command = command
        op.command_key = uuid.uuid4().hex[:8]
        op.send_resp = send_resp
        for k, v in (input_args or {}).items():
            op.input_args[k] = v
        if not send_resp:
            # Fire-and-forget (reboot drops the connection anyway).
            self._client.publish(self._publish_topic(), payload=self._wrap(msg), qos=1)
            return {}
        resp = self._request(msg)
        out: dict[str, str] = {}
        for r in resp.body.response.operate_resp.operation_results:
            kind = r.WhichOneof("operation_resp")
            if kind == "cmd_failure":
                raise UspError(r.cmd_failure.err_code, r.cmd_failure.err_msg)
            if kind == "req_output_args":
                out.update(dict(r.req_output_args.output_args))
        return out
