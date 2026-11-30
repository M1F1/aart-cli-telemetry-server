"""The telemetry API's version 1 request, read strictly (docs/telemetry-api-v1.md).

A request is accepted whole, as a `Batch`, or refused with the reason and every event that is
itself invalid, so the client can set those aside and send the rest. The wire shape is a pydantic
model in strict mode; what the rest of the server sees is `domain.events`. Nothing a client
submitted is repeated in a reason beyond an event's id and index: not a value, and not the name of
a field the contract does not have.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)
from pydantic_core import ErrorDetails, PydanticCustomError
from returns.result import Failure, Result, Success

from .events import (
    FAILURE_KINDS,
    SOURCES_FOR,
    Batch,
    Cause,
    Context,
    Environment,
    Event,
    EventType,
    Interface,
    Scope,
    Source,
    Via,
    context_problem,
    fingerprint,
)
from .events import Failure as FailureReport

__all__ = [
    "CONTRACT_REVISION",
    "MAX_BODY_BYTES",
    "MAX_EVENTS",
    "Refusal",
    "RefusalKind",
    "RejectedEvent",
    "read_batch",
    "too_large",
]

MAX_BODY_BYTES = 1024 * 1024
#: The last revision of version 1 this server holds, as `GET /api/v1/contract` says it: the
#: contract's table of revisions ends here.
CONTRACT_REVISION = 8
MAX_EVENTS = 500

_UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_MOMENT = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$"
_NAME = r"^[0-9A-Za-z._@:+-]{1,200}$"
_KIND = r"^[a-z0-9-]{1,64}$"
_VERSION = r"^[0-9A-Za-z.+-]{1,64}$"
_SLUG = r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$"
_DIGEST = r"^sha256:[0-9a-f]{64}$"
#: A harness's version as it reported itself (revision 8): the pattern aart-cli tests it by too.
_HARNESS_VERSION = r"^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,6}(?:[-+][0-9A-Za-z.\-]{1,32})?$"
#: The longest action a duration is kept for: a day.
MAX_DURATION_MS = 86_400_000
MAX_INPUTS = 1000
_UUID_PATTERN = re.compile(_UUID)
_PLACE = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
_MODULE_MAX = 128
MAX_FRAMES = 30
MAX_CAUSES = 5
MAX_DIAGNOSTICS = 10


def _moment(value: str) -> datetime:
    """The UTC moment `value` names; the pattern has already held its shape."""

    return datetime.fromisoformat(value).astimezone(UTC)


def _a_moment_that_exists(value: str) -> str:
    try:
        _moment(value)
    except ValueError:
        raise PydanticCustomError("no_such_moment", "no such moment") from None
    return value


Uuid = Annotated[str, StringConstraints(pattern=_UUID)]
Moment = Annotated[str, StringConstraints(pattern=_MOMENT), AfterValidator(_a_moment_that_exists)]


def _a_frame_of_aart_cli(value: str) -> str:
    if len(value.split(":", 1)[0]) > _MODULE_MAX:
        raise PydanticCustomError("failure_frame", "a frame of aart-cli's own package")
    return value


Frame = Annotated[
    str,
    StringConstraints(pattern=r"^aart_cli(\.[A-Za-z0-9_]+)*:[A-Za-z0-9_<>]{1,128}:[0-9]{1,6}$"),
    AfterValidator(_a_frame_of_aart_cli),
]
Code = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.-]{0,63}$")]
ExceptionName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_.]{0,127}$")]


class _CauseDocument(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    exception: ExceptionName
    frames: Annotated[list[Frame], Field(max_length=MAX_FRAMES)]

    def cause(self) -> Cause:
        return Cause(self.exception, tuple(self.frames))


class _FailureDocument(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    fingerprint: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]
    exception: ExceptionName | None = None
    frames: Annotated[list[Frame], Field(max_length=MAX_FRAMES)]
    causes: Annotated[list[_CauseDocument], Field(min_length=1, max_length=MAX_CAUSES)] | None = (
        None
    )
    diagnostics: Annotated[list[Code], Field(max_length=MAX_DIAGNOSTICS)]
    exit_code: Annotated[int, Field(strict=True, ge=0, le=255)] | None = None
    python: Annotated[str, StringConstraints(pattern=r"^[0-9A-Za-z.+-]{1,32}$")]
    platform: Literal["darwin", "linux", "other"]

    @model_validator(mode="after")
    def _codes_are_distinct(self) -> Self:
        if len(set(self.diagnostics)) != len(self.diagnostics):
            raise PydanticCustomError("failure_codes", "diagnostics are distinct")
        if self.causes is not None and self.exception is None:
            raise PydanticCustomError("failure_causes", "causes are an exception's")
        return self

    def _causes(self) -> tuple[Cause, ...]:
        return tuple(cause.cause() for cause in self.causes or ())

    def failure(self) -> FailureReport:
        return FailureReport(
            self.fingerprint,
            self.exception,
            tuple(self.frames),
            tuple(self.diagnostics),
            self.exit_code,
            self.python,
            self.platform,
            self._causes(),
        )


Slug = Annotated[str, StringConstraints(pattern=_SLUG, max_length=64)]
Version = Annotated[str, StringConstraints(pattern=_VERSION)]
Name = Annotated[str, StringConstraints(pattern=_NAME)]
Count = Annotated[int, Field(strict=True, ge=0, le=MAX_INPUTS)]
HarnessVersion = Annotated[str, StringConstraints(pattern=_HARNESS_VERSION, max_length=64)]


class _EnvironmentDocument(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    os: Literal["darwin", "linux", "windows", "other"]
    arch: Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,16}$")]
    python: Annotated[str, StringConstraints(pattern=r"^[0-9A-Za-z.+-]{1,32}$")]

    def environment(self) -> Environment:
        return Environment(self.os, self.arch, self.python)


class _EventDocument(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    event_id: Uuid
    occurred_at: Moment
    event_type: Literal[
        "artifact.installed",
        "artifact.updated",
        "artifact.removed",
        "artifact.used",
        "unmanaged.used",
        "aart_cli.failed",
    ]
    source: Literal["aart_cli", "claude_hook", "opencode_plugin"]
    artifact_id: Annotated[str, StringConstraints(pattern=_NAME)]
    artifact_type: Annotated[str, StringConstraints(pattern=_KIND)]
    artifact_version: Annotated[str, StringConstraints(pattern=_VERSION)] | None = None
    failure: _FailureDocument | None = None
    # Revision 7: where and how it happened.
    harness: Slug | None = None
    scope: Literal["user", "project"] | None = None
    registry: Slug | None = None
    interface: Literal["tui", "cli"] | None = None
    previous_version: Version | None = None
    via: Literal["direct", "collection", "plugin"] | None = None
    collection: Name | None = None
    collection_version: Version | None = None
    package_digest: Annotated[str, StringConstraints(pattern=_DIGEST)] | None = None
    duration_ms: Annotated[int, Field(strict=True, ge=0, le=MAX_DURATION_MS)] | None = None
    configuration_inputs: Count | None = None
    credential_inputs: Count | None = None
    tool: Name | None = None
    session: Uuid | None = None
    # Revision 8: the version the harness reported of itself.
    harness_version: HarnessVersion | None = None

    def context(self) -> Context:
        return Context(
            harness=self.harness,
            scope=None if self.scope is None else Scope(self.scope),
            registry=self.registry,
            interface=None if self.interface is None else Interface(self.interface),
            previous_version=self.previous_version,
            via=None if self.via is None else Via(self.via),
            collection=self.collection,
            collection_version=self.collection_version,
            package_digest=self.package_digest,
            duration_ms=self.duration_ms,
            configuration_inputs=self.configuration_inputs,
            credential_inputs=self.credential_inputs,
            tool=self.tool,
            session=self.session,
            harness_version=self.harness_version,
        )

    @model_validator(mode="after")
    def _source_reports_its_own_types(self) -> Self:
        if Source(self.source) not in SOURCES_FOR[EventType(self.event_type)]:
            raise PydanticCustomError(
                "source_event_type", "this source cannot report this event_type"
            )
        if self.event_type == EventType.UNMANAGED_USED.value and self.artifact_version is not None:
            raise PydanticCustomError(
                "unmanaged_version", "an unmanaged.used event has no artifact_version"
            )
        problem = context_problem(
            EventType(self.event_type), Source(self.source), self.artifact_type, self.context()
        )
        if problem is not None:
            raise PydanticCustomError("event_context", problem)
        if self.event_type != EventType.FAILED.value:
            if self.failure is not None:
                raise PydanticCustomError("failure_elsewhere", "only aart_cli.failed has a failure")
            return self
        return self._a_failure_that_is_its_own()

    def _a_failure_that_is_its_own(self) -> Self:
        failure = self.failure
        if failure is None:
            raise PydanticCustomError("failure_missing", "aart_cli.failed has a failure")
        if (
            self.artifact_type not in FAILURE_KINDS
            or _PLACE.fullmatch(self.artifact_id) is None
            or self.artifact_version is not None
            or (self.artifact_type == "crash" and failure.exception is None)
        ):
            raise PydanticCustomError("failure_shape", "a failure does not follow the contract")
        expected = fingerprint(
            self.artifact_type,
            self.artifact_id,
            failure.exception,
            failure.frames,
            failure.diagnostics,
            causes=failure._causes(),
        )
        if failure.fingerprint != expected:
            raise PydanticCustomError("failure_fingerprint", "the fingerprint is not the failure's")
        return self

    def event(self) -> Event:
        return Event(
            self.event_id,
            _moment(self.occurred_at),
            EventType(self.event_type),
            Source(self.source),
            self.artifact_id,
            self.artifact_type,
            self.artifact_version,
            None if self.failure is None else self.failure.failure(),
            self.context(),
        )


class _RequestDocument(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Annotated[int, Field(strict=True, ge=1, le=1)]
    client_id: Uuid
    client_version: Annotated[str, StringConstraints(pattern=_VERSION)]
    events: Annotated[list[Any], Field(min_length=1, max_length=MAX_EVENTS)]
    automated: bool = False
    environment: _EnvironmentDocument | None = None


_EVENTS = Annotated[list[_EventDocument], Field(min_length=1, max_length=MAX_EVENTS)]


class _Events(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    events: _EVENTS


class RefusalKind(StrEnum):
    TOO_LARGE = "too_large"
    NOT_JSON = "not_json"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class RejectedEvent:
    index: int
    event_id: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class Refusal:
    kind: RefusalKind
    error: str
    rejected_events: tuple[RejectedEvent, ...] = ()


_ENVELOPE = (
    "the request must hold exactly schema_version, client_id, client_version and events, "
    "and may hold automated and environment"
)
_ENVELOPE_REASONS = {
    "schema_version": "schema_version must be 1",
    "client_id": "client_id must be a lowercase UUID",
    "client_version": "client_version must be 1-64 characters of [0-9A-Za-z.+-]",
    "events": f"events must be a list of 1 to {MAX_EVENTS} events",
    "automated": "automated must be true or false",
    "environment": "environment must be the contract's os, arch and python",
}
_EVENT_REASONS = {
    "event_id": "event_id must be a lowercase UUID",
    "occurred_at": "occurred_at must be UTC as YYYY-MM-DDTHH:MM:SS[.ffffff]Z",
    "event_type": "unknown event_type",
    "source": "unknown source",
    "artifact_id": "artifact_id must be 1-200 characters of [0-9A-Za-z._@:+-]",
    "artifact_type": "artifact_type must be 1-64 characters of [a-z0-9-]",
    "artifact_version": "artifact_version must be 1-64 characters of [0-9A-Za-z.+-]",
    "failure": "failure must be the contract's failure object",
    "harness": "harness must be a lowercase slug of 1-64 characters",
    "scope": "scope must be user or project",
    "registry": "registry must be a lowercase slug of 1-64 characters",
    "interface": "interface must be tui or cli",
    "previous_version": "previous_version must be 1-64 characters of [0-9A-Za-z.+-]",
    "via": "via must be direct, collection or plugin",
    "collection": "collection must be 1-200 characters of [0-9A-Za-z._@:+-]",
    "collection_version": "collection_version must be 1-64 characters of [0-9A-Za-z.+-]",
    "package_digest": "package_digest must be sha256: and 64 lowercase hex digits",
    "duration_ms": f"duration_ms must be an integer from 0 to {MAX_DURATION_MS}",
    "configuration_inputs": f"configuration_inputs must be an integer from 0 to {MAX_INPUTS}",
    "credential_inputs": f"credential_inputs must be an integer from 0 to {MAX_INPUTS}",
    "tool": "tool must be 1-200 characters of [0-9A-Za-z._@:+-]",
    "session": "session must be a lowercase UUID",
    "harness_version": "harness_version must be a version such as 2.3.2, at most 64 characters",
}
#: Reasons the contract's own rules give, by the custom error each raises.
_RULE_REASONS = {
    "source_event_type": "this source cannot report this event_type",
    "unmanaged_version": "an unmanaged.used event has no artifact_version",
    "failure_elsewhere": "only an aart_cli.failed event has a failure",
    "failure_missing": "an aart_cli.failed event has a failure",
    "failure_shape": (
        "an aart_cli.failed event is a crash, error or interruption at a place, with no "
        "artifact_version, and a crash names its exception"
    ),
    "failure_fingerprint": "the failure's fingerprint is not its own",
}


def _envelope_reason(error: ErrorDetails) -> str:
    location = error["loc"]
    if not location:
        return "the request must be a JSON object"
    if error["type"] == "missing" and len(location) == 1:
        return _ENVELOPE
    # A key the contract does not have is not in the table either, so it reads as the envelope.
    return _ENVELOPE_REASONS.get(str(location[0]), _ENVELOPE)


def _event_reason(error: ErrorDetails) -> str:
    """Why one event is refused, in the contract's words; never a submitted value or key."""

    kind, location = error["type"], error["loc"]
    if kind == "extra_forbidden":
        return "a field the contract does not have"
    field = str(location[2]) if len(location) > 2 else ""
    if field == "failure":
        return _EVENT_REASONS["failure"]
    if kind == "model_type":
        return "an event must be an object"
    if kind == "missing":
        return f"missing {field}"
    if kind == "event_context":
        # The rule's own words, which name fields of the contract and never a submitted value.
        return str(error["msg"])
    if kind in _RULE_REASONS:
        return _RULE_REASONS[str(kind)]
    return _EVENT_REASONS.get(field, "an event does not follow the contract")


def _named(raw: object) -> str | None:
    """A refused event's id, when it has one the contract would accept; else nothing."""

    identifier = raw.get("event_id") if isinstance(raw, dict) else None
    if isinstance(identifier, str) and _UUID_PATTERN.fullmatch(identifier) is not None:
        return identifier
    return None


def too_large() -> Refusal:
    return Refusal(RefusalKind.TOO_LARGE, f"the request body is larger than {MAX_BODY_BYTES} bytes")


def _refused(error: str, rejected: tuple[RejectedEvent, ...] = ()) -> Result[Batch, Refusal]:
    return Failure(Refusal(RefusalKind.INVALID, error, rejected))


def read_batch(raw: bytes) -> Result[Batch, Refusal]:
    """The batch `raw` is, or why it is refused. Accepts all or nothing."""

    if len(raw) > MAX_BODY_BYTES:
        return Failure(too_large())
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return Failure(Refusal(RefusalKind.NOT_JSON, "the request body is not JSON"))

    try:
        request = _RequestDocument.model_validate(document)
    except ValidationError as invalid:
        first = invalid.errors(include_url=False, include_input=False)[0]
        return _refused(_envelope_reason(first))

    try:
        events = _Events.model_validate({"events": request.events}).events
    except ValidationError as invalid:
        reasons: dict[int, str] = {}
        for error in invalid.errors(include_url=False, include_input=False):
            location = error["loc"]
            if len(location) >= 2 and isinstance(location[1], int):
                reasons.setdefault(location[1], _event_reason(error))
        rejected = tuple(
            RejectedEvent(index, _named(request.events[index]), reason)
            for index, reason in sorted(reasons.items())
        )
        return _refused(f"{len(rejected)} event(s) do not follow the contract", rejected)

    return Success(
        Batch(
            request.client_id,
            request.client_version,
            tuple(item.event() for item in events),
            request.automated,
            None if request.environment is None else request.environment.environment(),
        )
    )
