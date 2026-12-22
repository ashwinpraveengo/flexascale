"""
Independent recovery service: gives frozen HPAs back when the FlexaScale operator stops owning the application.

It runs as its own Deployment (two replicas on different nodes), in its own small image, with no code path into the
operator process. The only shared state is in the Kubernetes API:

* ``Lease flexascale-<app>``          who may scale the application (the operator, or a recovery replica during recovery)
* ``Lease flexascale-<app>-recovery`` which recovery replica is active; the other one watches and takes over
* annotations on each frozen HPA      its original bounds and the fencing token of the term that froze it

Failure detection follows client-go's leader election: a term is expired when its Lease record has not *changed* for
``leaseDuration + grace`` on this process's own monotonic clock, so clock differences between nodes do not matter. Time
during which the API cannot be read does not count, because the operator could not renew then either.

Recovery first *takes over the controller Lease* (compare-and-swap on resourceVersion). From then on every write of the
old operator fails its fence check, and a new operator cannot start. Only then are the HPAs restored, each with one
atomic conditional patch that sets the original bounds and removes the markers. An HPA is therefore always either
completely frozen or completely restored, and recovery can be interrupted anywhere and simply run again.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from flexascale.k8s import annotations as A
from flexascale.k8s.kube import Kube

logger = logging.getLogger(__name__)
RECOVERY_PREFIX = "recovery-"


def _stamp(t: Optional[float] = None) -> str:
    return datetime.fromtimestamp(time.time() if t is None else t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _seconds(value: Optional[str]) -> Optional[float]:
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(value or "", fmt).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    return None


class LeaseWatch:
    """How long a Lease record has gone unchanged, on the local monotonic clock."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self.clock = clock
        self._record: Optional[Tuple[Any, ...]] = None
        self._since = 0.0

    def unknown(self) -> None:
        """The API could not be read: start counting again at the next successful read."""
        self._record = None

    def observe(self, obj: Optional[Dict[str, Any]]) -> float:
        spec = (obj or {}).get("spec", {}) or {}
        record = (obj is not None, spec.get("holderIdentity") or "", spec.get("renewTime"), spec.get("leaseTransitions"))
        if record != self._record:
            self._record, self._since = record, self.clock()
        return self.clock() - self._since


class RecoveryService:
    def __init__(self, namespace: str, app: str, kube: Kube, identity: Optional[str] = None, *,
                 grace_seconds: float = 5.0, poll_seconds: float = 2.0, leader_lease_seconds: int = 10,
                 takeover_lease_seconds: int = 15, audit_path: Optional[str] = None, emit_events: bool = True,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.ns, self.app, self.kube = namespace, app, kube
        self.identity = RECOVERY_PREFIX + (identity or f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}")
        self.lease_name, self.leader_name = f"flexascale-{app}", f"flexascale-{app}-recovery"
        self.holder = f"flexascale-{app}"
        self.grace, self.poll = grace_seconds, poll_seconds
        self.leader_duration, self.takeover_duration = leader_lease_seconds, takeover_lease_seconds
        self.audit_path, self.emit_events, self.clock = audit_path, emit_events, clock
        self._watch, self._leader_watch = LeaseWatch(clock), LeaseWatch(clock)
        self._stop = threading.Event()
        self.leader = False
        self.state = "starting"
        self.last_api_ok: Optional[float] = None
        self.started = clock()
        self.last_tick = clock()
        self.current: Dict[str, Any] = {}
        self.events: Deque[Dict[str, Any]] = deque(maxlen=200)
        self.counters = {"recoveries_total": 0, "hpas_restored_total": 0, "conflicts_total": 0, "api_errors_total": 0,
                         "unrecoverable_total": 0, "aborted_total": 0}
        self.last_unprotected_seconds: Optional[float] = None
        self._recovery: Optional[Dict[str, Any]] = None
        self._reported_bad: set = set()

    # -- audit -----------------------------------------------------------

    def audit(self, event: str, **fields: Any) -> Dict[str, Any]:
        rec = {"ts": time.time(), "component": "recovery", "app": self.app, "identity": self.identity, "event": event, **fields}
        self.events.append(rec)
        line = json.dumps(rec, default=str)
        print(line, flush=True)
        if self.audit_path:
            with open(self.audit_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        return rec

    def _k8s_event(self, reason: str, message: str, kind: str, name: str, uid: Optional[str]) -> None:
        if not self.emit_events:
            return
        api = {"HorizontalPodAutoscaler": "autoscaling/v2", "Lease": "coordination.k8s.io/v1", "Deployment": "apps/v1"}[kind]
        now = _stamp()[:19] + "Z"
        self.kube.create({  # best effort: recovery never depends on it
            "apiVersion": "v1", "kind": "Event",
            "metadata": {"name": f"{name}.{uuid.uuid4().hex[:12]}", "namespace": self.ns},
            "involvedObject": {"apiVersion": api, "kind": kind, "name": name, "namespace": self.ns, **({"uid": uid} if uid else {})},
            "reason": reason, "message": message[:1000], "type": "Warning", "count": 1,
            "firstTimestamp": now, "lastTimestamp": now, "source": {"component": "flexascale-recovery"}})

    # -- leases ----------------------------------------------------------

    def _lease(self, name: str, obj: Optional[Dict[str, Any]], duration: int, new_term: bool) -> Dict[str, Any]:
        spec = dict((obj or {}).get("spec", {}) or {})
        spec.update(holderIdentity=self.identity, leaseDurationSeconds=int(duration), renewTime=_stamp())
        if new_term:
            spec["acquireTime"] = spec["renewTime"]
            spec["leaseTransitions"] = int(spec.get("leaseTransitions") or 0) + (1 if obj else 0)
        meta: Dict[str, Any] = {"name": name, "namespace": self.ns, "labels": {"app.kubernetes.io/managed-by": "flexascale"}}
        if obj:
            meta["resourceVersion"] = obj["metadata"].get("resourceVersion")
        return {"apiVersion": "coordination.k8s.io/v1", "kind": "Lease", "metadata": meta, "spec": spec}

    def _take(self, name: str, obj: Optional[Dict[str, Any]], duration: int, new_term: bool) -> bool:
        manifest = self._lease(name, obj, duration, new_term)
        res = self.kube.replace(manifest) if obj else self.kube.create(manifest)
        if res.conflict:
            self.counters["conflicts_total"] += 1
        return res.ok

    def _elect(self) -> Optional[bool]:
        """True: this replica is active. False: standby. None: API unavailable."""
        obj, err = self.kube.lookup("lease", self.ns, self.leader_name)
        if err is not None:
            self._leader_watch.unknown()
            return None
        idle = self._leader_watch.observe(obj)
        holder = ((obj or {}).get("spec") or {}).get("holderIdentity") or None
        if holder == self.identity:
            return self._take(self.leader_name, obj, self.leader_duration, False)
        if holder is None or idle > float(obj["spec"].get("leaseDurationSeconds") or self.leader_duration):
            return self._take(self.leader_name, obj, self.leader_duration, True)
        return False

    # -- one pass --------------------------------------------------------

    def tick(self) -> str:
        """One observation (and, on the active replica, recovery). Returns the state it ended in."""
        self.last_tick = self.clock()
        was_leader = self.leader
        elected = self._elect()
        lease, err = self.kube.lookup("lease", self.ns, self.lease_name) if elected is not None else (None, "leader lease unreadable")
        if err is not None:
            self._watch.unknown()
            self.counters["api_errors_total"] += 1
            self.leader = False
            return self._set("api_unavailable", error=err)
        self.last_api_ok = self.clock()
        self.leader = bool(elected)
        if self.leader != was_leader:
            self.audit("became_active" if self.leader else "became_standby")
        # The standby keeps observing too, so it needs no warm-up when it takes over.
        idle = self._watch.observe(lease)
        spec = (lease or {}).get("spec", {}) or {}
        holder = spec.get("holderIdentity") or None
        duration = float(spec.get("leaseDurationSeconds") or self.takeover_duration)
        mine = holder == self.identity
        expired = holder is None or idle > duration + self.grace
        orphan_wait = holder is None and idle <= self.grace  # an operator handing back or starting up needs a moment
        info = {"lease_holder": holder, "lease_idle_seconds": round(idle, 2), "lease_transitions": spec.get("leaseTransitions")}
        if not self.leader:
            return self._set("standby", **info)
        if not mine and not expired:
            self._recovery = None
            return self._set("owner_active", **info)

        frozen = self._frozen()
        if frozen is None:
            self.counters["api_errors_total"] += 1
            return self._set("api_unavailable", error="cannot list frozen objects", **info)
        info["frozen"] = [f"{k}/{o['metadata']['name']}" for k, o, bad in frozen if not bad]
        bad = [f"{k}/{o['metadata']['name']}" for k, o, b in frozen if b]
        for name in bad:
            if name not in self._reported_bad:
                self._reported_bad.add(name)
                self.counters["unrecoverable_total"] += 1
                self.audit("unrecoverable", object=name, reason="freeze markers without valid original bounds; not guessing")
        work = [(k, o) for k, o, b in frozen if not b]
        if not work and not mine:
            return self._set("idle_unowned" if holder is None else "owner_expired_nothing_frozen", **info)
        if orphan_wait and not mine:
            return self._set("orphans_waiting_grace", **info)
        return self._recover(lease, spec, holder, idle, mine, work, info)

    def _set(self, state: str, **info: Any) -> str:
        if state != self.state:
            self.audit("state", state=state, previous=self.state, **info)
        self.state, self.current = state, info
        return state

    def _frozen(self) -> Optional[List[Tuple[str, Dict[str, Any], bool]]]:
        """(kind, object, unrecoverable) for every object this application's operator still holds."""
        hpas, deps = self.kube.list_items("hpa", self.ns), self.kube.list_items("deployment", self.ns)
        if hpas is None or deps is None:
            return None
        out = []
        for kind, items, keys in (("hpa", hpas, (A.ORIGINAL_MIN, A.ORIGINAL_MAX)), ("deployment", deps, (A.ORIGINAL_REPLICAS,))):
            for o in items:
                ann = o.get("metadata", {}).get("annotations") or {}
                if ann.get(A.FROZEN_BY) != self.holder:
                    continue
                vals = [str(ann.get(k, "")) for k in keys]
                bad = not all(v.isdigit() for v in vals) or (kind == "hpa" and not (int(vals[0]) <= int(vals[1]) and int(vals[1]) >= 1))
                out.append((kind, o, bad))
        return out

    def _recover(self, lease, spec, holder, idle, mine, work, info) -> str:
        if not mine:
            self._recovery = {"started": self.clock(), "previous_holder": holder, "last_renew": _seconds(spec.get("renewTime")),
                              "restored": [], "detected_after": round(idle, 2)}
        elif self._recovery is None:
            self._recovery = {"started": self.clock(), "previous_holder": holder, "last_renew": None, "restored": [], "detected_after": None}
        # Fence out the old owner: taking the lease is a compare-and-swap, so a renewal that arrives first wins.
        if not self._take(self.lease_name, lease, self.takeover_duration, new_term=not mine):
            self.counters["aborted_total"] += 1
            self.audit("takeover_aborted", reason="the lease changed; its owner may be back", **info)
            self._recovery = None
            return self._set("takeover_aborted", **info)
        if not mine:
            self.audit("takeover", previous_holder=holder, detected_after_seconds=round(idle, 2), frozen=info.get("frozen"))
        rec, failed = self._recovery, []
        for kind, obj in work:
            name = obj["metadata"]["name"]
            ok, detail = self._restore(kind, name)
            if ok and detail is None:
                continue  # someone already restored it
            if not ok:
                failed.append(f"{kind}/{name}: {detail}")
                continue
            now = time.time()
            detail["unprotected_seconds"] = round(now - rec["last_renew"], 3) if rec["last_renew"] else None
            rec["restored"].append(name)
            self.counters["hpas_restored_total"] += 1
            self.audit("restored", kind=kind, name=name, previous_holder=rec["previous_holder"], **detail)
            self._k8s_event("FlexaScaleRecovered", f"{kind} {name} returned to native autoscaling: owner {rec['previous_holder']} stopped "
                            f"renewing its lease", "HorizontalPodAutoscaler" if kind == "hpa" else "Deployment", name, obj["metadata"].get("uid"))
        if failed:
            self.audit("recovery_incomplete", failed=failed)
            return self._set("recovering", failed=failed, **info)
        self._release()
        if rec["restored"]:
            self.counters["recoveries_total"] += 1
            self.last_unprotected_seconds = round(time.time() - rec["last_renew"], 3) if rec["last_renew"] else None
        self.audit("recovery_complete", restored=rec["restored"], previous_holder=rec["previous_holder"],
                   detected_after_seconds=rec["detected_after"], recovery_seconds=round(self.clock() - rec["started"], 3),
                   unprotected_seconds=self.last_unprotected_seconds)
        self._recovery = None
        return self._set("recovered", restored=rec["restored"], **info)

    def _still_mine(self) -> bool:
        obj, err = self.kube.lookup("lease", self.ns, self.lease_name)
        return err is None and ((obj or {}).get("spec") or {}).get("holderIdentity") == self.identity

    def _restore(self, kind: str, name: str) -> Tuple[bool, Any]:
        """Conditional, idempotent restore of one object. (True, None) when there was nothing left to do."""
        err = "conflict"
        for attempt in range(6):
            obj, err = self.kube.lookup(kind, self.ns, name)
            if err is not None:
                return False, err
            ann = ((obj or {}).get("metadata", {}) or {}).get("annotations") or {}
            if obj is None or ann.get(A.FROZEN_BY) != self.holder:
                return True, None
            if not self._still_mine():
                return False, "recovery lost the controller lease"
            clear = {k: None for k in (A.ORIGINAL_MIN, A.ORIGINAL_MAX, A.FROZEN_BY, A.FROZEN_AT, A.OWNER_TOKEN, A.ORIGINAL_REPLICAS)}
            clear[A.RECOVERED_AT], clear[A.RECOVERED_FROM] = _stamp(), ann.get(A.OWNER_TOKEN) or "unknown"
            patch: Dict[str, Any] = {"metadata": {"annotations": clear, "resourceVersion": obj["metadata"].get("resourceVersion")}}
            frozen_at = _seconds(ann.get(A.FROZEN_AT))
            detail: Dict[str, Any] = {"frozen_seconds": round(time.time() - frozen_at, 3) if frozen_at else None}
            if kind == "hpa":
                lo, hi = int(ann[A.ORIGINAL_MIN]), int(ann[A.ORIGINAL_MAX])
                patch["spec"] = {"minReplicas": lo, "maxReplicas": hi}
                detail.update(min_replicas=lo, max_replicas=hi, frozen_at_replicas=obj["spec"].get("minReplicas"))
            else:
                # No HPA will correct this Deployment, so never take capacity away: keep the larger count.
                cur, orig = int(obj["spec"].get("replicas") or 0), int(ann[A.ORIGINAL_REPLICAS])
                if cur < orig:
                    res = self.kube.scale(name, self.ns, orig, resource_version=obj["metadata"].get("resourceVersion"))
                    if not res.ok:
                        err = res.stderr
                        if res.conflict:
                            continue
                        return False, err
                    patch["metadata"].pop("resourceVersion")
                detail.update(replicas=max(cur, orig), original_replicas=orig)
            res = self.kube.patch(kind, name, self.ns, patch)
            if res.ok:
                return True, detail
            err = res.stderr
            if not res.conflict:
                return False, err
            self.counters["conflicts_total"] += 1
            time.sleep(0.02 * (attempt + 1))
        return False, err

    def _release(self) -> None:
        obj, err = self.kube.lookup("lease", self.ns, self.lease_name)
        if err is None and ((obj or {}).get("spec") or {}).get("holderIdentity") == self.identity:
            m = self._lease(self.lease_name, obj, self.takeover_duration, False)
            m["spec"]["holderIdentity"] = ""
            m["spec"].pop("renewTime", None)
            self.kube.replace(m)

    # -- running ---------------------------------------------------------

    def status(self) -> Dict[str, Any]:
        return {"identity": self.identity, "app": self.app, "namespace": self.ns, "active": self.leader, "state": self.state,
                "detail": self.current, "counters": dict(self.counters), "last_unprotected_seconds": self.last_unprotected_seconds,
                "node": os.environ.get("NODE_NAME"), "events": list(self.events)[-30:]}

    def alive(self) -> bool:
        """The loop is running. An API outage is not a reason to restart this pod."""
        return self.clock() - self.last_tick < max(30.0, 10 * self.poll)

    def ready(self) -> bool:
        return self.last_api_ok is not None and self.clock() - self.last_api_ok < max(15.0, 5 * self.poll)

    def metrics(self) -> str:
        lab = f'{{app="{self.app}",namespace="{self.ns}"}}'
        lines = []
        for k, v in self.counters.items():
            lines += [f"# TYPE flexascale_recovery_{k} counter", f"flexascale_recovery_{k}{lab} {v}"]
        gauges = {"active": int(self.leader), "api_ready": int(self.ready()), "frozen_objects": len(self.current.get("frozen") or []),
                  "lease_idle_seconds": self.current.get("lease_idle_seconds"), "last_unprotected_seconds": self.last_unprotected_seconds}
        for k, v in gauges.items():
            if v is not None:
                lines += [f"# TYPE flexascale_recovery_{k} gauge", f"flexascale_recovery_{k}{lab} {v}"]
        return "\n".join(lines) + "\n"

    def run(self) -> None:
        self.audit("started", grace_seconds=self.grace, poll_seconds=self.poll)
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # the loop must survive anything
                logger.exception("recovery pass failed")
                self.audit("tick_failed", error=f"{type(exc).__name__}: {exc}")
            self._stop.wait(self.poll)
        self._resign()

    def stop(self) -> None:
        self._stop.set()

    def _resign(self) -> None:
        """Clean shutdown: let the standby take over at once instead of after the lease expires."""
        obj, err = self.kube.lookup("lease", self.ns, self.leader_name)
        if err is None and ((obj or {}).get("spec") or {}).get("holderIdentity") == self.identity:
            m = self._lease(self.leader_name, obj, self.leader_duration, False)
            m["spec"]["holderIdentity"] = ""
            self.kube.replace(m)
        self.audit("stopped")
