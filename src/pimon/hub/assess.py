"""Hardware assessments: every stress test run, kept on the hub for good.

A node's helper keeps only its latest run. The hub records each finished run
(results, rated maxima, whole-run summary, log tail) against the node's name
and its board serial, so a Pi's capabilities stay on record across renames
and later runs. A Pi that joins the cluster is queued for a full assessment,
started as soon as it is up and idle.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from pimon.hub.config import HubConfig
from pimon.hub.control import AgentControl, require_csrf_header
from pimon.hub.poller import Poller
from pimon.hub.store import Store

log = logging.getLogger("pimon.hub.assess")

SCHEMA = """
CREATE TABLE IF NOT EXISTS stress_runs (
    id        INTEGER PRIMARY KEY,
    node      TEXT NOT NULL,
    serial    TEXT,
    model     TEXT,
    started   REAL NOT NULL,
    finished  REAL,
    status    TEXT NOT NULL,
    areas     TEXT NOT NULL,
    hold_s    INTEGER,
    burnin_s  INTEGER,
    trigger   TEXT NOT NULL,
    job       TEXT NOT NULL,
    log       TEXT,
    recorded  REAL NOT NULL,
    UNIQUE (node, started)
);
CREATE INDEX IF NOT EXISTS stress_runs_serial ON stress_runs (serial);
CREATE TABLE IF NOT EXISTS assess_queue (
    node         TEXT PRIMARY KEY,
    reason       TEXT NOT NULL,
    requested    REAL NOT NULL,
    requested_by TEXT,
    started      REAL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT
);
"""

FINISHED = {"passed", "failed", "stopped", "error"}
AREAS = ["cpu", "memory", "storage", "network"]
TICK_S = 20.0  # queued or running nodes are checked this often
SCAN_S = 300.0  # every control node, to catch runs started elsewhere
GIVE_UP_S = 6 * 3600.0  # a queued assessment that cannot start is dropped
SUMMARY_KEYS = (
    "id", "node", "serial", "model", "started", "finished", "status", "areas",
    "hold_s", "burnin_s", "trigger",
)  # fmt: skip


class Assessments:
    def __init__(
        self, cfg: HubConfig, store: Store, poller: Poller, control: AgentControl
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.poller = poller
        self.control = control
        self._watching: set[str] = set()
        self._last_scan: dict[str, float] = {}
        self._task: asyncio.Task | None = None
        store.executescript(SCHEMA)

    # ---------------------------------------------------------------- records

    def record(self, node: str, st: Any) -> bool:
        """Store a finished run from a helper status, once. True if new."""
        if not isinstance(st, dict):
            return False
        job = st.get("job")
        if (
            st.get("running")
            or not isinstance(job, dict)
            or job.get("status") not in FINISHED
            or not isinstance(job.get("started"), (int, float))
        ):
            return False
        started = float(job["started"])
        if self.store.query(
            "SELECT 1 FROM stress_runs WHERE node = ? AND started = ?", (node, started)
        ):
            return False
        queued = self.queued().get(node)
        trigger = "manual"
        if queued and queued["started"] == started:
            trigger = queued["reason"]
            self.store.execute("DELETE FROM assess_queue WHERE node = ?", (node,))
        state = self.poller.nodes.get(node)
        info = (state.info if state else None) or {}
        self.store.execute(
            "INSERT OR IGNORE INTO stress_runs (node, serial, model, started, "
            "finished, status, areas, hold_s, burnin_s, trigger, job, log, recorded) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                node,
                info.get("serial"),
                (job.get("rated") or {}).get("model") or info.get("model"),
                started,
                job.get("finished"),
                job["status"],
                ",".join(job.get("areas") or []),
                job.get("hold_s"),
                job.get("burnin_s"),
                trigger,
                json.dumps(job),
                st.get("log"),
                time.time(),
            ),
        )
        log.info("recorded %s stress run on %s: %s", trigger, node, job["status"])
        return True

    def _summary(self, row: tuple[Any, ...], job: dict[str, Any]) -> dict[str, Any]:
        out = dict(zip(SUMMARY_KEYS, row, strict=True))
        out["areas"] = [a for a in (out["areas"] or "").split(",") if a]
        out["results"] = {
            k: v.get("status") for k, v in (job.get("results") or {}).items()
        }
        return out

    def runs(self, node: str) -> list[dict[str, Any]]:
        rows = self.store.query(
            f"SELECT {', '.join(SUMMARY_KEYS)}, job FROM stress_runs "
            "WHERE node = ? ORDER BY started DESC",
            (node,),
        )
        return [self._summary(r[:-1], json.loads(r[-1])) for r in rows]

    def run(self, node: str, run_id: int) -> dict[str, Any]:
        rows = self.store.query(
            f"SELECT {', '.join(SUMMARY_KEYS)}, job, log FROM stress_runs "
            "WHERE node = ? AND id = ?",
            (node, run_id),
        )
        if not rows:
            raise HTTPException(404, f"no stress run {run_id} for {node}")
        row = rows[0]
        job = json.loads(row[-2])
        return {**self._summary(row[:-2], job), "job": job, "log": row[-1]}

    def latest(self) -> dict[str, dict[str, Any]]:
        """Each node's most recent full run (all four areas), else its latest."""
        rows = self.store.query(
            f"SELECT {', '.join(SUMMARY_KEYS)}, job FROM stress_runs "
            "ORDER BY started DESC"
        )
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            s = self._summary(r[:-1], json.loads(r[-1]))
            have = out.get(s["node"])
            full = set(AREAS) <= set(s["areas"])
            if have is None or (full and not have["full"]):
                out[s["node"]] = {**s, "full": full}
        return out

    # ---------------------------------------------------------------- queue

    def queued(self) -> dict[str, dict[str, Any]]:
        keys = ("node", "reason", "requested", "requested_by", "started",
                "attempts", "last_error")  # fmt: skip
        rows = self.store.query(f"SELECT {', '.join(keys)} FROM assess_queue")
        return {r[0]: dict(zip(keys, r, strict=True)) for r in rows}

    def request(self, node: str, reason: str, user: str | None) -> None:
        self.store.execute(
            "INSERT OR REPLACE INTO assess_queue (node, reason, requested, "
            "requested_by) VALUES (?, ?, ?, ?)",
            (node, reason, time.time(), user),
        )
        self._last_scan.pop(node, None)
        log.info("assessment of %s queued: %s", node, reason)

    def cancel(self, node: str) -> bool:
        had = node in self.queued()
        self.store.execute("DELETE FROM assess_queue WHERE node = ?", (node,))
        return had

    def watch(self, node: str) -> None:
        """A run was started from the dashboard: check it often until done."""
        self._watching.add(node)

    # ---------------------------------------------------------------- loop

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="assessments")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # keep recording whatever one tick hit
                log.exception("assessment tick failed")
            await asyncio.sleep(TICK_S)

    async def tick(self) -> None:
        queue = await asyncio.to_thread(self.queued)
        now = time.time()
        for name, state in list(self.poller.nodes.items()):
            if not self.cfg.control_enabled(state.config) or not state.online:
                continue
            due = (
                name in queue
                or name in self._watching
                or now - self._last_scan.get(name, 0.0) >= SCAN_S
            )
            if not due:
                continue
            self._last_scan[name] = now
            try:
                st = await self.control.call(state, "GET", "/stress")
            except HTTPException as exc:
                log.debug("stress status of %s: %s", name, exc.detail)
                continue
            await asyncio.to_thread(self.record, name, st)
            if isinstance(st, dict) and st.get("running"):
                self._watching.add(name)
                continue
            self._watching.discard(name)
            if name in queue:
                await self._start_queued(name, queue[name], st)

    async def _start_queued(
        self, name: str, queued: dict[str, Any], st: dict[str, Any]
    ) -> None:
        job = st.get("job") if isinstance(st, dict) else None
        if queued["started"] is not None:
            # Ours was started; if a newer run replaced it, stop waiting.
            if isinstance(job, dict) and (job.get("started") or 0) > queued["started"]:
                await asyncio.to_thread(self.cancel, name)
            return
        if not isinstance(st, dict) or not st.get("configured"):
            await self._give_up(name, queued, "stress tests are disabled on the node")
            return
        peer = (st.get("defaults") or {}).get("peer") or self.cfg.stress_peer
        areas = AREAS if peer else [a for a in AREAS if a != "network"]
        body: dict[str, Any] = {"areas": areas}
        if peer:
            body["peer"] = peer
        state = self.poller.nodes[name]
        try:
            started = await self.control.call(state, "POST", "/stress/start", body)
        except HTTPException as exc:
            msg = str(
                exc.detail.get("message")
                if isinstance(exc.detail, dict)
                else exc.detail
            )
            await asyncio.to_thread(
                self.store.execute,
                "UPDATE assess_queue SET attempts = attempts + 1, last_error = ? "
                "WHERE node = ?",
                (msg, name),
            )
            if time.time() - queued["requested"] > GIVE_UP_S:
                await self._give_up(name, queued, msg)
            return
        when = (started or {}).get("started") if isinstance(started, dict) else None
        await asyncio.to_thread(
            self.store.execute,
            "UPDATE assess_queue SET started = ?, attempts = attempts + 1, "
            "last_error = NULL WHERE node = ?",
            (when, name),
        )
        self._watching.add(name)
        note = "" if peer else " (no iperf3 peer: network skipped)"
        await asyncio.to_thread(
            self.store.audit_write,
            queued["requested_by"],
            name,
            "stress",
            f"assessment start {','.join(areas)}",
            True,
            f"{queued['reason']}{note}",
        )
        log.info("assessment of %s started%s", name, note)

    async def _give_up(self, name: str, queued: dict[str, Any], why: str) -> None:
        await asyncio.to_thread(self.cancel, name)
        await asyncio.to_thread(
            self.store.audit_write,
            queued["requested_by"],
            name,
            "stress",
            "assessment",
            False,
            f"not started: {why}",
        )
        log.warning("assessment of %s dropped: %s", name, why)


def create_assess_router(poller: Poller, assessments: Assessments) -> APIRouter:
    router = APIRouter(prefix="/api")

    def known(name: str) -> None:
        if name not in poller.nodes:
            raise HTTPException(404, f"unknown node {name!r}")

    @router.get("/assessments")
    def overview() -> dict[str, Any]:
        latest = assessments.latest()
        queued = assessments.queued()
        return {
            "nodes": {
                name: {"latest": latest.get(name), "queued": queued.get(name)}
                for name in poller.nodes
            }
        }

    @router.get("/nodes/{name}/assessments")
    def runs(name: str) -> dict[str, Any]:
        known(name)
        return {
            "node": name,
            "runs": assessments.runs(name),
            "queued": assessments.queued().get(name),
        }

    @router.get("/nodes/{name}/assessments/{run_id}")
    def run(name: str, run_id: int) -> dict[str, Any]:
        return assessments.run(name, run_id)

    @router.post(
        "/nodes/{name}/assessments", dependencies=[Depends(require_csrf_header)]
    )
    def queue(name: str, request: Request) -> dict[str, Any]:
        known(name)
        user = request.scope.get("pimon.user")
        assessments.request(name, "requested from the dashboard", user)
        assessments.store.audit_write(
            user, name, "stress", "assessment queued", True, "ok"
        )
        return {"queued": assessments.queued().get(name)}

    @router.delete(
        "/nodes/{name}/assessments/queued",
        dependencies=[Depends(require_csrf_header)],
    )
    def cancel(name: str, request: Request) -> dict[str, Any]:
        known(name)
        if not assessments.cancel(name):
            raise HTTPException(404, f"no assessment queued for {name}")
        assessments.store.audit_write(
            request.scope.get("pimon.user"), name, "stress", "assessment cancelled",
            True, "ok",
        )  # fmt: skip
        return {"cancelled": name}

    return router
