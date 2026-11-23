# Copyright (c) 2022 Nitro Agility S.r.l.
# SPDX-License-Identifier: Apache-2.0

"""Pipelines that analyse the playground's decision logs, simulated, traced as Open Decision Lineage.

The app follows the decision log of `commerce/order-platform` on the playground's control plane
and runs three pipelines over it, each a few steps, each emitting standard OpenTelemetry spans
with the `odl.*` attributes of Open Decision Lineage 0.1
(https://opengov.permguard.com/specs/0.1/open-decision-lineage/), which Permguard Admin reads in
Traces > Open Decision Lineage:

- privilege-escalation: reads decisions, enriches the identity, detects escalation, writes STIX
  sightings and scores alerts for the SOC;
- soc-alerting: ingests decisions by group id, correlates them, routes alerts;
- anomaly-scoring: featurises decisions, scores them, publishes CTI indicators, and stalls now
  and then so a stalled run can be seen.

The work is simulated: durations, failures and results are random; the decision ids are real, so
each batch's lineage opens the decisions in Decision logs. When no new decision arrives, the
pipelines replay the ones already read, so the page keeps moving.

The spans are governance records, as Span-Native Governance asks of a producer
(https://opengov.permguard.com/specs/0.1/span-native-governance/delivery): never sampled, and
flushed before the app stops, whether by Ctrl+C or by `docker stop`.
"""

from __future__ import annotations

import json
import logging
import os
import random
import secrets
import signal
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import Status, StatusCode

CONTROL = os.environ.get("PERMGUARD_CONTROL_ENDPOINT", "http://127.0.0.1:6443").rstrip("/")
ZONE = os.environ.get("PERMGUARD_ZONE", "commerce")
LEDGER = os.environ.get("PERMGUARD_LEDGER", "order-platform")
OTLP = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:14317")
BATCH_EVERY = float(os.environ.get("ODL_BATCH_EVERY_SECONDS", "3"))
REPLAY = os.environ.get("ODL_REPLAY", "1") != "0"
STREAM = f"decisions/{ZONE}/{LEDGER}"
# An https control plane signed by a private authority, the lab's among them, names its CA file.
CA_FILE = os.environ.get("PERMGUARD_TLS_CA_FILE")
TLS = ssl.create_default_context(cafile=CA_FILE) if CA_FILE else None
if TLS is not None:
    # The chain is still verified against that CA; only the strict X.509 profile Python 3.13 adds
    # by default is relaxed, since a lab's certificates carry no Authority Key Identifier.
    TLS.verify_flags &= ~ssl.VERIFY_X509_STRICT

log = logging.getLogger("pipelines")


def uuid7() -> str:
    """A UUIDv7: time ordered, as ODL asks of a run id."""
    millis = time.time_ns() // 1_000_000
    value = (millis & ((1 << 48) - 1)) << 80 | 0x7 << 76 | secrets.randbits(12) << 64 | 0b10 << 62 | secrets.randbits(62)
    return str(uuid.UUID(int=value))


# ---------------------------------------------------------------------------------------------
# The decision log
# ---------------------------------------------------------------------------------------------


@dataclass
class Decision:
    id: str
    seq: int
    permit: bool
    action: str
    subject: str


class DecisionLog:
    """Follows the control plane's decision log of one ledger, page by page, from where it left."""

    def __init__(self) -> None:
        self.next: str | None = None
        self.seen: list[Decision] = []

    def read(self) -> list[Decision]:
        fresh: list[Decision] = []
        for _ in range(5):
            query = {"limit_records": "200"}
            if self.next:
                query["from"] = self.next
            path = f"/decisions/v1/zones/{urllib.parse.quote(ZONE)}/ledgers/{urllib.parse.quote(LEDGER)}/records"
            url = f"{CONTROL}{path}?{urllib.parse.urlencode(query)}"
            try:
                with urllib.request.urlopen(url, timeout=5, context=TLS) as response:
                    page = json.load(response)
            except urllib.error.HTTPError as error:
                body = json.loads(error.read() or b"{}")
                if body.get("code") == "offset_expired":
                    log.warning("the offset left the retention: reading from the oldest record held")
                    self.next = body.get("oldest_available")
                    continue
                log.warning("decisions: %s %s", error.code, body.get("message", ""))
                break
            except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
                log.warning("decisions: the control plane does not answer: %s", error)
                break
            for record in page.get("records", []):
                if record.get("kind", "decision") != "decision" or not record.get("id"):
                    continue
                subject = record.get("subject") or {}
                fresh.append(
                    Decision(
                        id=record["id"],
                        seq=int(record.get("seq", 0)),
                        permit=bool(record.get("decision")),
                        action=(record.get("action") or {}).get("name", ""),
                        subject=f"{subject.get('type', '')}:{subject.get('id', '')}",
                    )
                )
            self.next = page.get("next") or self.next
            if not page.get("more"):
                break
        self.seen.extend(fresh)
        del self.seen[:-5000]
        return fresh


# ---------------------------------------------------------------------------------------------
# The pipelines
# ---------------------------------------------------------------------------------------------


@dataclass
class Step:
    id: str
    kind: str
    upstream: list[str]
    millis: tuple[int, int]
    fail_rate: float = 0.0
    output: str | None = None
    name: str | None = None


ERRORS = [
    "the directory timed out after 5s",
    "the enrichment cache refused the connection",
    "a record did not match the expected schema",
    "the sink answered 503 Service Unavailable",
]


@dataclass
class Pipeline:
    id: str
    name: str
    version: str
    steps: list[Step]
    by_group: bool = False
    stalls: bool = False
    workers: list[str] = field(default_factory=lambda: ["worker-a", "worker-b"])
    tracers: dict = field(default_factory=dict)
    queue: list[Decision] = field(default_factory=list)
    run: str = field(default_factory=uuid7)
    run_left: int = 0
    processed: int = 0
    failed: int = 0
    last_heartbeat: float = 0.0
    stalled_until: float = 0.0

    def __post_init__(self) -> None:
        self.run_left = random.randint(40, 90)
        for worker in self.workers:
            resource = Resource.create(
                {
                    "service.name": f"{self.id}-{worker}",
                    "odl.version": "0.1",
                    "odl.pipeline.id": self.id,
                    "odl.pipeline.name": self.name,
                    "odl.pipeline.version": self.version,
                }
            )
            # Always on, whatever OTEL_TRACES_SAMPLER says: a governance record is never sampled.
            provider = TracerProvider(resource=resource, sampler=ALWAYS_ON)
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=OTLP, insecure=True)))
            self.tracers[worker] = (provider, provider.get_tracer("permguard.playground.pipelines"))

    def job(self, worker: str) -> str:
        return f"job-{self.workers.index(worker) + 1}"

    def tick(self, log_: DecisionLog) -> None:
        now = time.time()
        if now < self.stalled_until:
            return
        if self.stalls and random.random() < 0.004:
            self.stalled_until = now + 150
            log.info("%s stalls for 150s", self.id)
            return
        batch = self.queue[:120]
        del self.queue[:120]
        if not batch and REPLAY and log_.seen:
            batch = random.sample(log_.seen, k=min(len(log_.seen), random.randint(3, 40)))
        worker = random.choice(self.workers)
        if batch:
            self.run_batch(worker, batch)
            self.run_left -= 1
        if now - self.last_heartbeat > 10:
            self.heartbeat()
        if self.run_left <= 0:
            self.end_run()

    def base(self, kind: str, worker: str) -> dict:
        return {"odl.span.kind": kind, "odl.run.id": self.run, "odl.job.id": self.job(worker)}

    def run_batch(self, worker: str, batch: list[Decision]) -> None:
        _, tracer = self.tracers[worker]
        ids = [decision.id for decision in batch]
        first, last = min(d.seq for d in batch), max(d.seq for d in batch)
        group = f"decisions:{ZONE}/{LEDGER}@{first}-{last}"
        denies = sum(1 for d in batch if not d.permit)
        start = time.time_ns() - 2_000_000_000
        ends: dict[str, int] = {}
        failed_step: Step | None = None
        spans = []
        batch_attributes = self.base("batch", worker) | {"odl.input.stream": STREAM, "odl.input.count": len(batch)}
        batch_attributes |= {"odl.input.group_id": group} if self.by_group else {"odl.input.ids": ids}
        root = tracer.start_span(f"{self.id} batch", start_time=start, attributes=batch_attributes)
        context = trace.set_span_in_context(root)
        results = 0
        failed_records = 0
        for step in self.steps:
            if failed_step and (failed_step.id in step.upstream or any(up not in ends for up in step.upstream)):
                continue
            begin = max([ends[up] for up in step.upstream if up in ends], default=start)
            took = random.randint(*step.millis) * 1_000_000
            attributes = self.base("step", worker) | {"odl.step.id": step.id, "odl.step.kind": step.kind}
            if step.name:
                attributes["odl.step.name"] = step.name
            if step.upstream:
                attributes["odl.step.upstream"] = step.upstream
            else:
                attributes |= {"odl.input.stream": STREAM, "odl.input.count": len(batch)}
                attributes |= {"odl.input.group_id": group} if self.by_group else {"odl.input.ids": ids}
            span = tracer.start_span(step.name or step.id, context=context, start_time=begin, attributes=attributes)
            if random.random() < step.fail_rate:
                message = random.choice(ERRORS)
                span.set_status(Status(StatusCode.ERROR, message))
                span.add_event("retry", {"attempt": 2, "reason": message}, timestamp=begin + took // 2)
                span.set_attribute("odl.failed.count", len(batch))
                failed_step = step
                failed_records = len(batch)
            elif step.output:
                written = max(0, denies + random.randint(-1, 2)) if step.kind in ("detect", "sink") else random.randint(1, 4)
                prefix = "sighting--" if "stix" in step.output else "indicator--" if "cti" in step.output else "alert-"
                outputs = [f"{prefix}{uuid.uuid4()}" for _ in range(written)]
                span.set_attribute("odl.output.stream", step.output)
                span.set_attribute("odl.output.count", written)
                if outputs:
                    span.set_attribute("odl.output.ids", outputs)
                results += written
            span.end(end_time=begin + took)
            ends[step.id] = begin + took
            spans.append(span)
        root.set_attribute("odl.output.count", results)
        if failed_step:
            root.set_status(Status(StatusCode.ERROR, f"the step {failed_step.id} failed"))
            root.set_attribute("odl.failed.count", failed_records)
        root.end(end_time=max(ends.values(), default=start) + 2_000_000)
        self.processed += len(batch)
        self.failed += failed_records

    def heartbeat(self) -> None:
        self.last_heartbeat = time.time()
        worker = self.workers[0]
        _, tracer = self.tracers[worker]
        attributes = self.base("heartbeat", worker) | {
            "odl.run.state": "running",
            "odl.processed.total": self.processed,
            "odl.failed.total": self.failed,
        }
        tracer.start_span(f"{self.id} heartbeat", attributes=attributes).end()

    def end_run(self) -> None:
        worker = self.workers[0]
        _, tracer = self.tracers[worker]
        state = "failed" if random.random() < 0.1 else "succeeded"
        attributes = self.base("run", worker) | {
            "odl.run.state": state,
            "odl.processed.total": self.processed,
            "odl.failed.total": self.failed,
        }
        tracer.start_span(f"{self.id} run", attributes=attributes).end()
        log.info("%s run %s ended %s after %d records", self.id, self.run, state, self.processed)
        self.run, self.run_left, self.processed, self.failed = uuid7(), random.randint(40, 90), 0, 0


PIPELINES = [
    Pipeline(
        id="privilege-escalation",
        name="Privilege escalation",
        version="3",
        steps=[
            Step("read-decisions", "source", [], (20, 60)),
            Step("enrich-identity", "enrich", ["read-decisions"], (80, 260), fail_rate=0.04),
            Step("detect-escalation", "detect", ["enrich-identity"], (120, 420), fail_rate=0.03, output="stix/sightings"),
            Step("score-risk", "aggregate", ["enrich-identity"], (40, 120), output="alerts/soc"),
        ],
    ),
    Pipeline(
        id="soc-alerting",
        name="SOC alerting",
        version="1",
        by_group=True,
        workers=["worker-a"],
        steps=[
            Step("ingest", "source", [], (10, 40)),
            Step("correlate", "aggregate", ["ingest"], (150, 600), fail_rate=0.02),
            Step("route-alerts", "sink", ["correlate"], (30, 90), fail_rate=0.05, output="soc/alerts"),
        ],
    ),
    Pipeline(
        id="anomaly-scoring",
        name="Anomaly scoring",
        version="2",
        stalls=True,
        steps=[
            Step("read-decisions", "source", [], (15, 50)),
            Step("featurize", "transform", ["read-decisions"], (60, 200)),
            Step("score", "detect", ["featurize"], (200, 700), fail_rate=0.03),
            Step("publish-indicators", "sink", ["score"], (20, 80), output="cti/indicators"),
        ],
    ),
]


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    log.info("following %s on %s, sending Open Decision Lineage to %s", STREAM, CONTROL, OTLP)
    decisions = DecisionLog()
    # `docker stop` sends SIGTERM: stop as Ctrl+C does, so that the spans are flushed below.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        while True:
            fresh = decisions.read()
            if fresh:
                log.info("%d new decisions", len(fresh))
                for pipeline in PIPELINES:
                    pipeline.queue.extend(fresh)
            for pipeline in PIPELINES:
                pipeline.tick(decisions)
            time.sleep(BATCH_EVERY * random.uniform(0.6, 1.4))
    except KeyboardInterrupt:
        pass
    finally:
        for pipeline in PIPELINES:
            for provider, _ in pipeline.tracers.values():
                provider.shutdown()


if __name__ == "__main__":
    main()
