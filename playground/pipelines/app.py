# Copyright (c) 2022 Nitro Agility S.r.l.
# SPDX-License-Identifier: Apache-2.0

"""Pipelines that analyse the playground's decision logs, simulated, traced as Open Decision Lineage,
and the compliance desk that takes up their alerts, recorded as Open Compliance Lineage.

The app follows the decision log of `commerce/order-platform` on the playground's control plane
and runs three pipelines over it, each a few steps, each emitting standard OpenTelemetry spans
with the `odl.*` attributes of Open Decision Lineage 0.1
(https://opengov.permguard.com/specs/0.1/open-decision-lineage/), which Permguard Admin reads in
Open Governance > Open Decision Lineage:

- privilege-escalation: reads decisions, enriches the identity, detects escalation, writes STIX
  sightings and scores alerts for the SOC;
- soc-alerting: ingests decisions by group id, correlates them, routes alerts;
- anomaly-scoring: featurises decisions, scores them, publishes CTI indicators, and stalls now
  and then so a stalled run can be seen.

The work is simulated: durations, failures and results are random; the decision ids are real, so
each batch's lineage opens the decisions in Decision logs. When no new decision arrives, the
pipelines replay the ones already read, so the page keeps moving.

Every few minutes a compliance desk takes up an alert `score-risk` wrote: it opens a case of Open
Compliance Lineage 0.1 (https://opengov.permguard.com/specs/0.1/open-compliance-lineage/), linked
to the alert's span with `caused_by`, which Permguard Admin reads in Open Governance > Open Compliance
Lineage. The desk assesses it under the NIST CSF the playground's organisation adopted, tells
leadership, and, when personal data is involved, owes the GDPR 33(1) notification. Its own deadlines
are minutes, by the playground's invented incident plan, so the states move while you watch: met,
late, overdue, withdrawn, closed. The GDPR deadline is the law's 72 hours.

An alert and the case that takes it up name the same business transaction, `ogs.transaction.id`:
an HMAC of the decision with a key the playground holds, never the decision itself.

The desk's records carry ids and references only. What a person reads of them, the names of the
laws, how each reference is cited, what each obligation asks, the name of the event, in English,
Italian, French and Spanish, is in the desk's catalog: the app serves it over HTTP and its records
point to it by URL and digest (https://opengov.permguard.com/specs/0.1/open-compliance-lineage/catalog).

The spans are governance records, as Span-Native Governance asks of a producer
(https://opengov.permguard.com/specs/0.1/span-native-governance/delivery): never sampled, and
flushed before the app stops, whether by Ctrl+C or by `docker stop`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import random
import secrets
import signal
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import Link, NonRecordingSpan, SpanContext, Status, StatusCode

CONTROL = os.environ.get("PERMGUARD_CONTROL_ENDPOINT", "http://127.0.0.1:6443").rstrip("/")
ZONE = os.environ.get("PERMGUARD_ZONE", "commerce")
LEDGER = os.environ.get("PERMGUARD_LEDGER", "order-platform")
OTLP = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:14317")
BATCH_EVERY = float(os.environ.get("ODL_BATCH_EVERY_SECONDS", "3"))
REPLAY = os.environ.get("ODL_REPLAY", "1") != "0"
# The key the playground derives its transaction ids with: invented, and kept by the organisation.
TRANSACTION_KEY = os.environ.get("OGS_TRANSACTION_KEY", "permguard playground transaction key").encode()
# How often the compliance desk takes up an alert, in seconds, at the earliest.
CASE_EVERY = float(os.environ.get("OCL_CASE_EVERY_SECONDS", "120"))
# Where the desk serves its catalog, and the URL its records name: the one Permguard Admin reads it
# from. Admin reads http only from its own machine, so a URL beyond it is https, from a host listed
# in Settings > Observability > Catalogs.
CATALOG_PORT = int(os.environ.get("OCL_CATALOG_PORT", "14380"))
CATALOG_URL = os.environ.get("OCL_CATALOG_URL", f"http://127.0.0.1:{CATALOG_PORT}/ocl-catalog.json")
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


def transaction_id(reference: str) -> str:
    """The business transaction of a reference: an HMAC with the organisation's key, never the reference."""
    return "txn-" + hmac.new(TRANSACTION_KEY, reference.encode(), hashlib.sha256).hexdigest()[:24]


def rfc3339(seconds: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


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
                if step.output == "alerts/soc" and written:
                    # The findings name the business transactions they are about (Span-Native Governance).
                    denied = [d for d in batch if not d.permit] or batch
                    transactions = [transaction_id(f"{ZONE}/{LEDGER}:{d.id}") for d in denied[:written]]
                    span.set_attribute("ogs.transaction.ids", transactions[:1000])
                    DESK.alert(span.get_span_context(), transactions[0])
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


# ---------------------------------------------------------------------------------------------
# The compliance desk
# ---------------------------------------------------------------------------------------------

ORGANIZATION = "playground-commerce"
# The playground's invented incident plan: its deadlines are minutes so the states move while you watch.
PLAN = "org:playground-ir-plan"


def texts(en: str, it: str, fr: str, es: str) -> dict:
    return {"en": en, "it": it, "fr": fr, "es": es}


# The desk's catalog: what a person reads of the laws and events its records cite, in every language
# it carries. A new edition is a new document with a new digest; records sent before keep the old one.
CATALOG = {
    "ocl_catalog": "0.1",
    "id": f"{ORGANIZATION}/legal",
    "version": "2026-11-23",
    "default_language": "en",
    "laws": {
        "std:nist-csf-2.0": {
            "name": {"en": "NIST CSF 2.0"},
            "title": {"en": "NIST Cybersecurity Framework 2.0"},
            "uri": "https://doi.org/10.6028/NIST.CSWP.29",
            "version": "2024-02-26",
            "provisions": {
                "DE.AE.08": {
                    "citation": {"en": "DE.AE-08"},
                    "title": texts(
                        "Declare an incident when the criteria are met",
                        "Dichiarare un incidente quando i criteri sono soddisfatti",
                        "Déclarer un incident lorsque les critères sont remplis",
                        "Declarar un incidente cuando se cumplen los criterios",
                    ),
                },
                "RS.CO.02": {
                    "citation": {"en": "RS.CO-02"},
                    "title": texts("Inform senior leadership", "Informare l'alta direzione", "Informer la direction", "Informar a la alta dirección"),
                },
            },
        },
        "eu-gdpr": {
            "name": {"en": "GDPR", "fr": "RGPD", "es": "RGPD"},
            "title": texts(
                "General Data Protection Regulation",
                "Regolamento generale sulla protezione dei dati",
                "Règlement général sur la protection des données",
                "Reglamento General de Protección de Datos",
            ),
            "jurisdiction": "eu",
            "uri": "https://eur-lex.europa.eu/eli/reg/2016/679/oj",
            "version": "2016-05-04",
            "provisions": {
                "33.1": {
                    "citation": {"en": "33(1)"},
                    "title": texts("Notify the supervisory authority", "Notificare l'autorità di controllo", "Notifier l'autorité de contrôle", "Notificar a la autoridad de control"),
                },
                "33.5": {
                    "citation": {"en": "33(5)"},
                    "title": texts("Document the breach", "Documentare la violazione", "Documenter la violation", "Documentar la violación"),
                },
            },
        },
    },
    "triggers": {
        "adverse_event": {"name": texts("Adverse event", "Evento avverso", "Événement indésirable", "Evento adverso")},
    },
}
# The bytes served are the bytes digested: the same document every time the app starts.
CATALOG_BYTES = (json.dumps(CATALOG, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
CATALOG_DIGEST = "sha256:" + hashlib.sha256(CATALOG_BYTES).hexdigest()


class CatalogHandler(BaseHTTPRequestHandler):
    """Serves the catalog, and nothing else."""

    def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
        if urllib.parse.urlsplit(self.path).path != "/ocl-catalog.json":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(CATALOG_BYTES)))
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.end_headers()
        self.wfile.write(CATALOG_BYTES)

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - http.server's signature
        log.debug("catalog: " + format, *args)


def serve_catalog() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", CATALOG_PORT), CatalogHandler)
    threading.Thread(target=server.serve_forever, name="catalog", daemon=True).start()
    log.info("serving the desk's catalog on port %d, named %s (%s)", CATALOG_PORT, CATALOG_URL, CATALOG_DIGEST)


def catalog_title(law_id: str, key: str) -> str | None:
    return CATALOG["laws"].get(law_id, {}).get("provisions", {}).get(key, {}).get("title", {}).get("en")


@dataclass
class Case:
    id: str
    context: object
    awareness: float
    personal_data: bool
    events: list = field(default_factory=list)
    notified: bool = False
    closed: bool = False


class ComplianceDesk:
    """Takes up an alert now and then, and records the case it opens as Open Compliance Lineage."""

    def __init__(self) -> None:
        resource = Resource.create(
            {
                "service.name": "playground-compliance-desk",
                "ocl.version": "0.1",
                "ocl.organization.id": ORGANIZATION,
                "ocl.organization.name": "Playground Commerce (invented)",
                "ocl.catalog.url": CATALOG_URL,
                "ocl.catalog.digest": CATALOG_DIGEST,
            }
        )
        self.provider = TracerProvider(resource=resource, sampler=ALWAYS_ON)
        self.provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=OTLP, insecure=True)))
        self.tracer = self.provider.get_tracer("permguard.playground.compliance")
        self.cases: list[Case] = []
        self.next_case = time.time() + 30

    def record(self, case: Case, kind: str, at: float, attributes: dict, error: str | None = None) -> None:
        """One record of `case`, at `at` seconds: a child of its trigger, ending when it happened."""
        nanos = int(at * 1_000_000_000)
        span = self.tracer.start_span(
            f"ocl.{kind}",
            context=trace.set_span_in_context(NonRecordingSpan(case.context)),
            start_time=nanos,
            attributes={"ocl.span.kind": kind, "ocl.case.id": case.id} | attributes,
        )
        if error:
            span.set_status(Status(StatusCode.ERROR, error))
        span.end(end_time=nanos)

    def obligation(self, case: Case, at: float, ident: str, name: str, action: str, law: tuple, due: float | None, **more) -> None:
        law_id, article, paragraph, version, role = law
        # Ids and references only: names, citations and titles are in the catalog. The desk's own
        # name for an obligation travels in the record when the catalog's title does not say it.
        own_name = {} if catalog_title(law_id, f"{article}.{paragraph}") == name else {"ocl.obligation.name": name}
        attributes = {
            "ocl.obligation.id": ident,
            "ocl.obligation.action": action,
            "ocl.law.id": law_id,
            "ocl.law.article": article,
            "ocl.law.version": version,
            "ocl.party.role": role,
            "ocl.obligation.anchor": "awareness",
        } | own_name | ({"ocl.law.paragraph": paragraph} if paragraph else {}) | ({"ocl.obligation.due": rfc3339(due)} if due else {})
        self.record(case, "obligation", at, attributes | more)

    def action(self, case: Case, at: float, obligation: str, kind: str, actor: str, role: str, **more) -> None:
        attributes = {"ocl.obligation.id": obligation, "ocl.action.kind": kind, "ocl.actor.id": actor, "ocl.actor.role": role}
        error = more.pop("error", None)
        self.record(case, "action", at, attributes | more, error)

    def alert(self, context: SpanContext, transaction: str) -> None:
        now = time.time()
        if now < self.next_case:
            return
        self.next_case = now + CASE_EVERY * random.uniform(0.8, 1.6)
        case_id = uuid7()
        start = int((now - random.uniform(60, 300)) * 1_000_000_000)
        trigger = self.tracer.start_span(
            "ocl.trigger",
            start_time=start,
            links=[Link(context, {"ogs.link.relation": "caused_by"})],
            attributes={
                "ocl.span.kind": "trigger",
                "ocl.case.id": case_id,
                "ocl.trigger.type": "adverse_event",
                "ocl.subject.id": f"{ZONE}-{LEDGER}",
                "ocl.subject.type": "service",
                "ogs.transaction.id": transaction,
                "ogs.transaction.type": "authorization_decision",
            },
        )
        trigger.end(end_time=int(now * 1_000_000_000))
        case = Case(case_id, trigger.get_span_context(), now, personal_data=random.random() < 0.35)
        csf = ("std:nist-csf-2.0", "DE.AE", "08", "2024-02-26", "adopter")
        self.obligation(case, now + 1, "csf-de-ae-08", "Declare an incident when the criteria are met", "assess", csf, now + 600, **{"ocl.obligation.due_basis": f"{PLAN}#triage-10m"})
        # Most alerts are triaged in time, some late, a few never.
        triage = random.choices([random.uniform(60, 480), random.uniform(660, 1200), None], weights=[70, 20, 10])[0]
        if triage is not None:
            case.events.append((now + triage, self.triage))
        self.cases.append(case)
        log.info("the compliance desk opened case %s from an alert", case_id)

    def triage(self, case: Case, at: float) -> None:
        incident = random.random() < 0.45
        self.action(case, at, "csf-de-ae-08", "assess", "soc-analyst-4e1d", "incident_handler", **{"ocl.action.result": "applies" if incident else "not_applicable"})
        if not incident:
            self.record(case, "close", at + 30, {"ocl.case.state": "withdrawn", "ocl.actor.id": "soc-analyst-4e1d"})
            case.closed = True
            return
        tell = ("std:nist-csf-2.0", "RS.CO", "02", "2024-02-26", "adopter")
        self.obligation(case, at + 5, "csf-rs-co-02", "Inform senior leadership", "inform", tell, at + 900, **{"ocl.obligation.due_basis": f"{PLAN}#leadership-15m"})
        case.events.append((at + random.uniform(120, 1300), self.tell_leadership))
        if case.personal_data:
            gdpr = ("eu-gdpr", "33", "1", "2016-05-04", "controller")
            self.obligation(case, at + 10, "gdpr-33-1", "Notify the supervisory authority", "notify", gdpr, case.awareness + 72 * 3600)
            self.obligation(case, at + 10, "gdpr-33-5", "Document the breach", "record", ("eu-gdpr", "33", "5", "2016-05-04", "controller"), None)
            case.events.append((at + random.uniform(60, 300), self.document))
            if random.random() < 0.5:
                case.events.append((at + random.uniform(600, 1500), self.notify))
        case.events.append((at + random.uniform(1800, 2700), self.close))

    def tell_leadership(self, case: Case, at: float) -> None:
        self.action(case, at, "csf-rs-co-02", "inform", "ciso-2b9c", "ciso", **{"ocl.action.recipient": "senior_leadership"})

    def document(self, case: Case, at: float) -> None:
        digest = hashlib.sha256(case.id.encode()).hexdigest()
        self.action(case, at, "gdpr-33-5", "record", "dpo-7f3a", "dpo", **{"ocl.evidence.ref": f"https://grc.playground.example/breaches/{case.id}", "ocl.evidence.digest": f"sha256:{digest}"})

    def notify(self, case: Case, at: float) -> None:
        if random.random() < 0.2:
            self.action(case, at - 120, "gdpr-33-1", "notify", "dpo-7f3a", "dpo", **{"ocl.action.recipient": "supervisory_authority", "error": "the authority's portal answered 503"})
        self.action(case, at, "gdpr-33-1", "notify", "dpo-7f3a", "dpo", **{"ocl.action.recipient": "supervisory_authority", "ocl.action.reference": f"SA-PG-{random.randint(1000, 9999)}"})
        case.notified = True

    def close(self, case: Case, at: float) -> None:
        # A case with the GDPR notification still running stays open: its clock is the law's.
        if case.personal_data and not case.notified:
            return
        self.record(case, "close", at, {"ocl.case.state": "closed", "ocl.actor.id": "ciso-2b9c"})
        case.closed = True

    def tick(self) -> None:
        now = time.time()
        for case in self.cases:
            due = [event for event in case.events if event[0] <= now]
            case.events = [event for event in case.events if event[0] > now]
            for at, work in sorted(due, key=lambda event: event[0]):
                if not case.closed:
                    work(case, at)
        self.cases = [case for case in self.cases if not case.closed or case.events][-200:]


DESK = ComplianceDesk()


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
    serve_catalog()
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
            DESK.tick()
            time.sleep(BATCH_EVERY * random.uniform(0.6, 1.4))
    except KeyboardInterrupt:
        pass
    finally:
        for pipeline in PIPELINES:
            for provider, _ in pipeline.tracers.values():
                provider.shutdown()
        DESK.provider.shutdown()


if __name__ == "__main__":
    main()
