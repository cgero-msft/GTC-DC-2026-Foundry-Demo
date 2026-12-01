"""Pure, unwired local-answer contracts; no model, tool, storage or transport calls.

Integration must supply a new ledger per logical turn, normalized successful tool
results, independently read durable outbox rows, and human/policy authorization.
Those inputs are trust boundaries, not claims the model may supply. Passage IDs
are assigned here, not accepted from manual content. References and numeric-token
checks do not prove arbitrary paraphrases true or safety procedures complete.
The caller must validate semantic grounding/safety before speaking an answer.
JSON-schema export does not assert schema-plus-tools support on any server.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Literal, cast

type JSONValue = None | bool | int | float | str | list[JSONValue] | dict[str, JSONValue]
type JSONObject = dict[str, JSONValue]
Intent = Literal['procedure', 'availability', 'actions', 'diagnosis']
Confidence = Literal['normal', 'low']
Failure = Literal['tool', 'runtime', 'oom', 'authentication', 'uncertain']
WRITE_TOOLS = frozenset({'order_parts', 'schedule_crew', 'queue_for_cloud_review'})
MAX_WORDS = 120
MAX_JSON_BYTES = 16384
MAX_OBSERVATIONS = 24
MAX_STEPS = 12
MAX_SPAN_CHARS = 1000
_INTENTS = ('procedure', 'availability', 'actions', 'diagnosis')
_NUMBERS = re.compile(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?')
_IDENTIFIERS = re.compile(r'(?<!\w)[a-z][a-z0-9]*(?:[-_+][a-z0-9]+)*(?:\.\d+)*(?!\w)',
                           re.IGNORECASE)
_CODE_CLAIMS = re.compile(
    r'[$£€§\[\]]|\b(?:stock|quantity|price|cost|queued|sent|ordered|scheduled|'
    r'rescheduled|completed|delivered|assigned|purchase\s+order)\b', re.IGNORECASE,
)


class AnswerValidationError(ValueError):
    """Explicit, safe validation failure; never includes untrusted raw content."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _fail(code: str) -> None:
    raise AnswerValidationError(code)


def _text(value: object, field: str, limit: int = 256, *, multiline: bool = False) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        _fail(f'invalid_{field}')
    assert isinstance(value, str)
    if any((ord(char) < 32 and (not multiline or char not in '\r\n\t'))
           or 127 <= ord(char) <= 159 for char in value):
        _fail(f'invalid_{field}')
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        _fail(f'invalid_{field}')
    return value


def _object(value: object, field: str) -> JSONObject:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        _fail(f'invalid_{field}')
    return cast(JSONObject, value)


def _rows(value: object, field: str, *, limit: int = 64,
          allow_empty: bool = False) -> list[JSONValue]:
    if not isinstance(value, list) or (not value and not allow_empty) or len(value) > limit:
        _fail(f'invalid_{field}')
    return cast(list[JSONValue], value)


def _unique_pairs(pairs: list[tuple[str, JSONValue]]) -> JSONObject:
    result: JSONObject = {}
    for key, value in pairs:
        if key in result:
            _fail('duplicate_json_key')
        result[key] = value
    return result


def _invalid_constant(_: str) -> None:
    _fail('nonfinite_json')


def _load(value: str) -> JSONObject:
    try:
        if len(value.encode('utf-8')) > MAX_JSON_BYTES:
            _fail('json_too_large')
        parsed: object = json.loads(
            value, object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant,
        )
    except (ValueError, TypeError, RecursionError, UnicodeEncodeError) as error:
        if isinstance(error, AnswerValidationError):
            raise
        raise AnswerValidationError('invalid_json') from None
    return _object(parsed, 'json_object')


def _encode(value: object) -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                             allow_nan=False)
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise AnswerValidationError('invalid_json') from None
    _load(encoded)
    return encoded


def _number(value: object, field: str) -> int | float:
    if type(value) not in (int, float):
        _fail(f'invalid_{field}')
    number = cast(int | float, value)
    try:
        valid = math.isfinite(number) and number >= 0
    except OverflowError:
        valid = False
    if not valid:
        _fail(f'invalid_{field}')
    return number


@dataclass(frozen=True)
class ToolRequest:
    """Canonical arguments are immutable, including original action keys."""

    name: str
    arguments_json: str

    def __post_init__(self) -> None:
        _text(self.name, 'tool_name', 128)
        args = _load(self.arguments_json)
        if self.arguments_json != _encode(args):
            _fail('noncanonical_arguments')
        if self.name in WRITE_TOOLS:
            _validate_write_args(self.name, args)

    @classmethod
    def create(cls, name: str, arguments: object) -> ToolRequest:
        return cls(name, _encode(arguments))

    @property
    def arguments(self) -> JSONObject:
        return _load(self.arguments_json)

    @property
    def action_key(self) -> str | None:
        if self.name == 'queue_for_cloud_review':
            return hashlib.sha256(_encode(_review_payload(self.arguments)).encode()).hexdigest()
        if self.name in WRITE_TOOLS:
            return cast(str, self.arguments['idempotency_key'])
        return None


def _validate_write_args(name: str, args: JSONObject) -> None:
    if name == 'queue_for_cloud_review':
        for field in ('question', 'local_answer', 'reason'):
            _text(args.get(field), field, 12288, multiline=True)
        if args.get('asset_id') is not None:
            _text(args['asset_id'], 'asset_id')
        if set(args) - {'question', 'local_answer', 'reason', 'asset_id'}:
            _fail('unexpected_review_arguments')
        return
    _text(args.get('idempotency_key'), 'idempotency_key', 128)
    if name == 'order_parts':
        for field in ('part_number', 'deliver_to', 'reason'):
            _text(args.get(field), field, 2000 if field == 'reason' else 128,
                  multiline=field == 'reason')
        if type(args.get('qty')) is not int or cast(int, args['qty']) <= 0:
            _fail('invalid_order_qty')
        if set(args) != {'part_number', 'qty', 'deliver_to', 'reason', 'idempotency_key'}:
            _fail('unexpected_order_arguments')
    else:
        _text(args.get('date'), 'schedule_date')
        seen: set[str] = set()
        for value in _rows(args.get('requests'), 'schedule_requests'):
            row = _object(value, 'schedule_request')
            job = _text(row.get('job_id'), 'job_id', 128)
            if job in seen:
                _fail('duplicate_schedule_job')
            seen.add(job)
            if set(row) - {'job_id', 'required_skill', 'preferred_tech', 'earliest', 'latest'}:
                _fail('unexpected_schedule_request')
            for key, item in row.items():
                if item is not None:
                    _text(item, key, 128)
        if set(args) != {'date', 'requests', 'idempotency_key'}:
            _fail('unexpected_schedule_arguments')


def _review_payload(args: JSONObject) -> JSONObject:
    evidence = json.dumps({'local_answer': args['local_answer'], 'reason': args['reason']},
                          ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return {'asset_id': args.get('asset_id'), 'question': args['question'], 'evidence': evidence}


def canonical_write_payload(request: ToolRequest) -> JSONObject:
    """Use the registered server DTO's schedule payload serialization.

    Preserve the original call and every supplied value. This does not strip
    arbitrary nulls, repair unknown fields, or normalize unrelated contracts.
    """
    payload = {key: value for key, value in request.arguments.items() if key != 'idempotency_key'}
    if request.name == 'schedule_crew':
        from pydantic import ValidationError

        from mcp_servers.common.models import ScheduleCrewArgs

        try:
            payload = ScheduleCrewArgs.model_validate(request.arguments).model_dump(
                mode='json', exclude={'idempotency_key'},
            )
        except ValidationError:
            raise AnswerValidationError('invalid_schedule_payload') from None
    return payload


@dataclass(frozen=True)
class ToolObservation:
    turn_id: str
    call_id: str
    request: ToolRequest
    result_json: str | None
    durable_row_json: str | None = None
    failure: Failure | None = None

    def __post_init__(self) -> None:
        _text(self.turn_id, 'turn_id', 128)
        _text(self.call_id, 'call_id', 128)
        if not isinstance(self.request, ToolRequest):
            _fail('invalid_observation_request')
        if self.failure not in {None, 'tool', 'runtime', 'oom', 'authentication', 'uncertain'}:
            _fail('invalid_failure')
        if self.failure is not None:
            if self.result_json is not None or self.durable_row_json is not None:
                _fail('failure_with_success_result')
        elif self.result_json is None:
            _fail('missing_tool_result')
        else:
            _validate_result(self)

    @property
    def result(self) -> JSONObject:
        if self.result_json is None:
            _fail('observation_failed')
        assert self.result_json is not None
        return _load(self.result_json)

    @classmethod
    def create(cls, turn_id: str, call_id: str, request: ToolRequest, result: object,
               *, durable_row: object | None = None) -> ToolObservation:
        return cls(turn_id, call_id, request, _encode(result),
                   _encode(durable_row) if durable_row is not None else None)


def _validate_result(observation: ToolObservation) -> None:
    result, args, name = observation.result, observation.request.arguments, observation.request.name
    if result.get('isError') or result.get('error') or 'structuredContent' in result:
        _fail('tool_error_or_unnormalized_result')
    if name == 'search_manuals':
        _text(args.get('query'), 'manual_query', 512)
        for value in _rows(result.get('items'), 'manual_items', limit=8, allow_empty=True):
            row = _object(value, 'manual_item')
            for field in ('manual', 'section', 'title', 'text'):
                _text(row.get(field), f'manual_{field}', 1536, multiline=field == 'text')
            if not re.fullmatch(r'\d+(?:\.\d+)*', cast(str, row['section'])):
                _fail('invalid_manual_section')
            if any(char in cast(str, row['manual']) for char in '[]§'):
                _fail('invalid_manual_citation')
    elif name == 'check_stock':
        part = _text(args.get('part_number'), 'part_number', 128)
        if result.get('part_number') != part:
            _fail('stock_part_mismatch')
        _text(result.get('description'), 'stock_description', 1536)
        _number(result.get('unit_price'), 'unit_price')
        seen: set[str] = set()
        locations = args.get('locations')
        if locations is not None:
            for location in _rows(locations, 'requested_locations', allow_empty=True):
                _text(location, 'requested_location', 128)
        for value in _rows(result.get('stock'), 'stock_rows', allow_empty=True):
            row = _object(value, 'stock_row')
            location = _text(row.get('location'), 'stock_location', 128)
            if any(char in location for char in '[];§'):
                _fail('invalid_stock_location')
            if location in seen:
                _fail('duplicate_stock_location')
            if locations is not None and location not in cast(list[JSONValue], locations):
                _fail('unrequested_stock_location')
            seen.add(location)
            if type(row.get('qty')) is not int or cast(int, row['qty']) < 0:
                _fail('invalid_stock_qty')
    elif name == 'get_vibration_trend':
        if result.get('asset_id') != _text(args.get('asset_id'), 'asset_id', 128):
            _fail('trend_asset_mismatch')
        _text(result.get('unit'), 'trend_unit', 128)
        for value in _rows(result.get('points'), 'trend_points', allow_empty=True):
            row = _object(value, 'trend_point')
            _text(row.get('month'), 'trend_month', 128)
            _number(row.get('avg'), 'trend_value')
    elif name == 'get_asset':
        if result.get('asset_id') != _text(args.get('asset_id'), 'asset_id', 128):
            _fail('asset_target_mismatch')
        for field in ('model', 'site'):
            _text(result.get(field), f'asset_{field}', 256)
    elif name == 'find_part':
        for value in _rows(result.get('items'), 'part_matches', allow_empty=True):
            row = _object(value, 'part_match')
            _text(row.get('part_number'), 'part_number', 128)
            _text(row.get('description'), 'part_description', 1536)
            _number(row.get('unit_price'), 'unit_price')
    elif name == 'get_work_orders':
        _text(args.get('asset_id'), 'asset_id', 128)
        for value in _rows(result.get('items'), 'work_order_rows', allow_empty=True):
            row = _object(value, 'work_order')
            for field in ('wo_id', 'date', 'summary', 'status'):
                _text(row.get(field), f'work_order_{field}', 1536)
    elif name == 'get_crew_schedule':
        if result.get('date') != _text(args.get('date'), 'schedule_date', 128):
            _fail('schedule_date_mismatch')
        jobs: set[str] = set()
        for value in _rows(result.get('jobs'), 'crew_jobs', allow_empty=True):
            row = _object(value, 'crew_job')
            identity = _text(row.get('job_id'), 'job_id', 128)
            if identity in jobs:
                _fail('duplicate_crew_job')
            jobs.add(identity)
            _text(row.get('asset_id'), 'asset_id', 128)
            _text(row.get('work'), 'job_work', 1536)
        for value in _rows(result.get('techs'), 'crew_technicians', allow_empty=True):
            row = _object(value, 'crew_technician')
            _text(row.get('tech'), 'technician', 128)
            if not isinstance(row.get('skills'), list) or not isinstance(row.get('assignments'), list):
                _fail('invalid_crew_technician_details')
    elif name in WRITE_TOOLS:
        if result.get('status') == 'needs_approval':
            if name != 'order_parts' or observation.durable_row_json is not None:
                _fail('invalid_approval_result')
            _number(result.get('total'), 'approval_total')
        else:
            _validate_receipt(observation)
    if name not in WRITE_TOOLS and observation.durable_row_json is not None:
        _fail('read_with_durable_write')


def _validate_receipt(observation: ToolObservation) -> None:
    result, request = observation.result, observation.request
    if result.get('status') != 'queued' or any(key in result for key in ('po_number', 'eta')):
        _fail('not_a_queued_receipt')
    outbox_id = _text(result.get('outbox_id'), 'outbox_id', 128)
    if observation.durable_row_json is None:
        _fail('missing_durable_receipt')
    assert observation.durable_row_json is not None
    row = _load(observation.durable_row_json)
    kind = 'cloud_review' if request.name == 'queue_for_cloud_review' else request.name
    payload = (_review_payload(request.arguments) if kind == 'cloud_review' else
               canonical_write_payload(request))
    if (row.get('outbox_id') != outbox_id or row.get('kind') != kind
            or row.get('status') != 'queued' or type(row.get('attempts')) is not int
            or row['attempts'] != 0 or 'result' not in row or row['result'] is not None
            or _encode(row.get('payload')) != _encode(payload)):
        _fail('durable_receipt_mismatch')


@dataclass(frozen=True)
class Passage:
    passage_id: str
    call_id: str
    manual: str
    section: str
    text: str
    title: str = ''


@dataclass(frozen=True)
class TurnLedger:
    turn_id: str
    observations: tuple[ToolObservation, ...] = ()

    def __post_init__(self) -> None:
        _text(self.turn_id, 'turn_id', 128)
        if not isinstance(self.observations, tuple) or len(self.observations) > MAX_OBSERVATIONS:
            _fail('invalid_observation_count')
        calls: set[str] = set()
        outboxes: set[str] = set()
        keys: dict[tuple[str, str], str] = {}
        for observation in self.observations:
            if not isinstance(observation, ToolObservation) or observation.turn_id != self.turn_id:
                _fail('stale_observation')
            if observation.call_id in calls:
                _fail('duplicate_call_id')
            calls.add(observation.call_id)
            request = observation.request
            if request.action_key is not None:
                identity = request.name, request.action_key
                if identity in keys:
                    _fail('repeated_business_write')
                keys[identity] = request.arguments_json
            if observation.durable_row_json is not None:
                outbox_id = cast(str, observation.result['outbox_id'])
                if outbox_id in outboxes:
                    _fail('duplicate_outbox_receipt')
                outboxes.add(outbox_id)

    def append(self, observation: ToolObservation) -> TurnLedger:
        return replace(self, observations=(*self.observations, observation))

    @property
    def passages(self) -> tuple[Passage, ...]:
        passages: list[Passage] = []
        for observation in self.observations:
            if observation.failure is None and observation.request.name == 'search_manuals':
                for index, value in enumerate(cast(list[JSONValue], observation.result['items'])):
                    row = _object(value, 'manual_item')
                    passages.append(Passage(
                        'passage-' + hashlib.sha256(json.dumps(
                            [self.turn_id, observation.call_id, index],
                            ensure_ascii=False, separators=(',', ':'),
                        ).encode('utf-8')).hexdigest(), observation.call_id,
                        cast(str, row['manual']), cast(str, row['section']), cast(str, row['text']),
                        cast(str, row['title']),
                    ))
        return tuple(passages)


@dataclass(frozen=True)
class GroundedText:
    text: str
    passage_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        _text(self.text, 'model_text', MAX_SPAN_CHARS)
        if not isinstance(self.passage_ids, tuple) or not 1 <= len(self.passage_ids) <= 8:
            _fail('invalid_passage_references')
        for identity in self.passage_ids:
            _text(identity, 'passage_id', 512)
        if len(set(self.passage_ids)) != len(self.passage_ids):
            _fail('invalid_passage_references')
        if _CODE_CLAIMS.search(self.text):
            _fail('model_claim_reserved_for_code')
        if classify_response(self.text) != 'plain':
            _fail('error_shaped_model_text')


@dataclass(frozen=True)
class AnswerPlan:
    intent: Intent
    confidence: Confidence
    summary: GroundedText | None = None
    steps: tuple[GroundedText, ...] = ()

    def __post_init__(self) -> None:
        if self.intent not in _INTENTS or self.confidence not in ('normal', 'low'):
            _fail('invalid_model_intent_or_confidence')
        if not isinstance(self.steps, tuple) or len(self.steps) > MAX_STEPS:
            _fail('invalid_model_steps')
        if self.summary is not None and not isinstance(self.summary, GroundedText):
            _fail('invalid_model_summary')
        if any(not isinstance(step, GroundedText) for step in self.steps):
            _fail('invalid_model_step')

    @classmethod
    def parse(cls, value: str | JSONObject) -> AnswerPlan:
        data = _load(value) if isinstance(value, str) else _load(_encode(value))
        if set(data) != {'intent', 'confidence', 'summary', 'steps'}:
            _fail('invalid_plan_fields')

        def span(value: JSONValue) -> GroundedText:
            row = _object(value, 'model_span')
            if set(row) != {'text', 'passage_ids'}:
                _fail('invalid_span_fields')
            refs = _rows(row['passage_ids'], 'passage_references', limit=8)
            return GroundedText(_text(row['text'], 'model_text', MAX_SPAN_CHARS),
                                tuple(_text(ref, 'passage_id', 512) for ref in refs))

        steps = data['steps']
        if not isinstance(steps, list) or len(steps) > MAX_STEPS:
            _fail('invalid_model_steps')
        return cls(cast(Intent, data['intent']), cast(Confidence, data['confidence']),
                   span(data['summary']) if data['summary'] is not None else None,
                   tuple(span(step) for step in steps))


def answer_plan_schema() -> JSONObject:
    """Transport-neutral schema only; server/tool compatibility remains unverified."""
    span: JSONObject = {
        'type': 'object', 'additionalProperties': False,
        'required': ['text', 'passage_ids'],
        'properties': {
            'text': {'type': 'string', 'minLength': 1, 'maxLength': MAX_SPAN_CHARS},
            'passage_ids': {'type': 'array', 'minItems': 1, 'maxItems': 8, 'uniqueItems': True,
                            'items': {'type': 'string', 'minLength': 1, 'maxLength': 512}},
        },
    }
    return {
        'type': 'object', 'additionalProperties': False,
        'description': f'The WHOLE rendered answer must be at most {MAX_WORDS} words, including '
        'model prose and code-written stock, citations, receipts and offers. Do not duplicate '
        'procedure text in summary and steps; preserve every required safety fact.',
        'required': ['intent', 'confidence', 'summary', 'steps'],
        'properties': {
            'intent': {'type': 'string', 'enum': list(_INTENTS)},
            'confidence': {'type': 'string', 'enum': ['normal', 'low']},
            'summary': {'anyOf': [span, {'type': 'null'}]},
            'steps': {'type': 'array', 'maxItems': MAX_STEPS, 'items': span},
        },
    }


@dataclass(frozen=True)
class AuthorizedAction:
    request: ToolRequest
    assented: bool
    business_approved: bool

    def __post_init__(self) -> None:
        if not isinstance(self.request, ToolRequest) or self.request.name not in WRITE_TOOLS:
            _fail('action_is_not_write')
        if type(self.assented) is not bool or type(self.business_approved) is not bool:
            _fail('invalid_authorization')


@dataclass(frozen=True)
class TurnRequirements:
    """Trusted request/policy inputs; never populate assent from model output."""

    turn_id: str
    intent: Intent
    part_number: str | None = None
    requested_location: str | None = None
    asset_id: str | None = None
    actions: tuple[AuthorizedAction, ...] = ()
    trend_request: ToolRequest | None = None
    question: str | None = None

    def __post_init__(self) -> None:
        _text(self.turn_id, 'turn_id', 128)
        if self.intent not in _INTENTS:
            _fail('invalid_required_intent')
        for field in ('part_number', 'requested_location', 'asset_id'):
            value = getattr(self, field)
            if value is not None:
                _text(value, field, 128)
        if self.requested_location is not None and self.part_number is None:
            _fail('location_without_part')
        if not isinstance(self.actions, tuple) or len(self.actions) > 8:
            _fail('invalid_required_actions')
        identities: set[tuple[str, str | None]] = set()
        for action in self.actions:
            if not isinstance(action, AuthorizedAction):
                _fail('invalid_required_action')
            identity = action.request.name, action.request.action_key
            if identity in identities:
                _fail('duplicate_required_action')
            identities.add(identity)
        if self.intent == 'diagnosis':
            if (self.asset_id is None or self.trend_request is None
                    or not isinstance(self.trend_request, ToolRequest)
                    or self.trend_request.name != 'get_vibration_trend'
                    or self.trend_request.arguments.get('asset_id') != self.asset_id):
                _fail('diagnosis_requires_targeted_trend_request')
            _text(self.question, 'diagnostic_question', 4096, multiline=True)
        for action in self.actions:
            args = action.request.arguments
            if action.request.name == 'order_parts':
                if (self.part_number is not None and args['part_number'] != self.part_number
                        or self.requested_location is not None
                        and args['deliver_to'] != self.requested_location):
                    _fail('action_target_mismatch')
            elif (action.request.name == 'queue_for_cloud_review'
                  and (self.asset_id is not None and args.get('asset_id') != self.asset_id
                       or self.question is not None and args['question'] != self.question)):
                _fail('review_target_mismatch')


@dataclass(frozen=True)
class PendingTool:
    name: str
    reason: str
    request: ToolRequest | None = None


@dataclass(frozen=True)
class Followups:
    pending: tuple[PendingTool, ...] = ()
    blocked: tuple[str, ...] = ()
    offer_order: bool = False


def _stock_observation(ledger: TurnLedger, part: str | None) -> ToolObservation | None:
    matches = [observation for observation in ledger.observations
               if observation.failure is None and observation.request.name == 'check_stock'
               and observation.result.get('part_number') == part]
    available = [observation for observation in matches if observation.result['stock']]
    if available:
        matches = available
    if len(matches) > 1:
        facts = {_encode(observation.result) for observation in matches}
        if len(facts) != 1:
            _fail('ambiguous_stock_results')
    return matches[-1] if matches else None


def required_followups(plan: AnswerPlan, ledger: TurnLedger,
                       requirements: TurnRequirements) -> Followups:
    """Return dependencies only. No pending action is permission to execute it."""
    if ledger.turn_id != requirements.turn_id:
        _fail('stale_turn_requirements')
    if plan.intent != requirements.intent:
        _fail('model_intent_mismatch')
    pending: list[PendingTool] = []
    blocked: list[str] = []
    offer = False
    if any(observation.failure is not None for observation in ledger.observations):
        blocked.append('tool_or_runtime_failure')
    stock = _stock_observation(ledger, requirements.part_number)
    if requirements.part_number is not None:
        if stock is None:
            request = ToolRequest.create('check_stock', {'part_number': requirements.part_number})
            pending.append(PendingTool(request.name, 'current_part_stock_required', request))
        elif not stock.result['stock']:
            pending.append(PendingTool('check_stock', 'stock_locations_unavailable'))
        elif requirements.requested_location is not None:
            rows = cast(list[JSONObject], stock.result['stock'])
            local = [row for row in rows if row['location'] == requirements.requested_location]
            if not local:
                request = ToolRequest.create('check_stock',
                                             {'part_number': requirements.part_number,
                                              'locations': [requirements.requested_location]})
                pending.append(PendingTool(request.name, 'requested_location_not_observed', request))
            else:
                offer = local[0]['qty'] == 0 and any(
                    row['location'] != requirements.requested_location
                    and cast(int, row['qty']) > 0 for row in rows
                )
    if requirements.intent in {'procedure', 'diagnosis'} and not ledger.passages:
        pending.append(PendingTool('search_manuals', 'current_turn_manual_required'))
    if requirements.intent == 'diagnosis':
        trend_indices = [index for index, observation in enumerate(ledger.observations)
                         if observation.failure is None
                         and observation.request == requirements.trend_request]
        if not trend_indices:
            pending.insert(0, PendingTool('get_vibration_trend', 'target_trend_required',
                                          requirements.trend_request))
        elif not ledger.observations[trend_indices[-1]].result['points']:
            pending.append(PendingTool('get_vibration_trend', 'trend_points_unavailable'))
        elif not any(observation.failure is None and observation.request.name == 'search_manuals'
                     for observation in ledger.observations[trend_indices[-1] + 1:]):
            pending.append(PendingTool('search_manuals', 'manual_after_trend_required'))
        if plan.confidence == 'low' and not any(
                action.request.name == 'queue_for_cloud_review' for action in requirements.actions):
            pending.append(PendingTool('queue_for_cloud_review', 'review_authorization_required'))
    for action in requirements.actions:
        request = action.request
        if not action.assented or not action.business_approved:
            blocked.append('action_requires_assent_and_business_approval')
            continue
        observations = [observation for observation in ledger.observations
                        if observation.request == request]
        if any(observation.failure is not None for observation in observations):
            blocked.append('write_outcome_requires_reconciliation')
        elif observations:
            if any(observation.result.get('status') == 'needs_approval'
                   for observation in observations):
                blocked.append('tool_requires_business_approval')
        else:
            pending.append(PendingTool(request.name, 'authorized_action_receipt_required', request))
    expected = {action.request for action in requirements.actions}
    for observation in ledger.observations:
        if observation.request.name in WRITE_TOOLS and observation.request not in expected:
            blocked.append('unexpected_business_write')
    return Followups(tuple(dict.fromkeys(pending)), tuple(dict.fromkeys(blocked)), offer)


@dataclass(frozen=True)
class SentenceProvenance:
    origin: Literal['model', 'code']
    text: str
    call_ids: tuple[str, ...] = ()
    passage_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RenderedAnswer:
    status: Literal['ready', 'needs_tools', 'needs_refinement', 'blocked', 'refused']
    text: str | None = None
    provenance: tuple[SentenceProvenance, ...] = ()
    followups: Followups = Followups()
    errors: tuple[str, ...] = ()


def grounded_draft(plan: AnswerPlan, ledger: TurnLedger) -> tuple[str, tuple[Passage, ...]]:
    """Validate references/numeric tokens before constructing a review payload.

    This is grounded prose, not an action confirmation or a semantic proof.
    """
    passages = {passage.passage_id: passage for passage in ledger.passages}
    selected: dict[str, Passage] = {}
    spans = plan.steps if plan.summary is None else (plan.summary, *plan.steps)
    for span in spans:
        if any(identity not in passages for identity in span.passage_ids):
            _fail('unknown_or_stale_passage_id')
        refs = [passages[identity] for identity in span.passage_ids]
        validate_span_facts(span.text, refs, ledger)
        selected.update((ref.passage_id, ref) for ref in refs)
    citations = dict.fromkeys(f'[{ref.manual} §{ref.section}]' for ref in selected.values())
    return '\n'.join([*(span.text for span in spans), *citations]), tuple(selected.values())


def _identifier_tokens(text: str) -> set[str]:
    return {match[0].casefold() for match in _IDENTIFIERS.finditer(text)
            if any(char.isdigit() for char in match[0])}


def _mask_labels(text: str, labels: list[str]) -> str:
    for label in sorted(set(labels), key=len, reverse=True):
        if label and any(char.isalpha() for char in label):
            text = re.sub(r'(?<!\w)' + re.escape(label) + r'(?!\w)', ' retrieved_label ', text,
                          flags=re.IGNORECASE)
    return text


def _measurements(text: str) -> set[Decimal]:
    text = text.translate(str.maketrans({'−': '-', '–': '-', '—': '-'}))
    result: set[Decimal] = set()
    previous = None
    for match in _NUMBERS.finditer(text):
        value = match[0]
        if (value.startswith('-') and previous is not None
                and not text[previous.end():match.start()].strip()):
            value = value[1:]
        result.add(Decimal(value))
        previous = match
    return result


def validate_span_facts(text: str, refs: list[Passage], ledger: TurnLedger) -> tuple[str, ...]:
    """Check selected identifiers/labels and signed values, not paraphrase truth.

    Label digits are never added to measurement values. A dash between adjacent
    numeric endpoints is a range separator; a standalone signed value keeps its
    sign. Only selected passage bodies supply measurement values.
    """
    labels = [label for ref in refs for label in (ref.manual, ref.title)]
    label_calls: list[str] = []
    for observation in ledger.observations:
        if observation.failure is None and observation.request.name == 'get_asset':
            asset_labels = [value for key in ('asset_id', 'model', 'name')
                            if isinstance(value := observation.result.get(key), str)]
            labels.extend(asset_labels)
            if any(re.search(r'(?<!\w)' + re.escape(label) + r'(?!\w)', text, re.IGNORECASE)
                   for label in asset_labels):
                label_calls.append(observation.call_id)
    source_identifiers = set().union(*(_identifier_tokens(value) for value in (
        *(ref.text for ref in refs), *labels,
    )))
    prose = _mask_labels(text, labels)
    if not _identifier_tokens(prose).issubset(source_identifiers):
        _fail('unsupported_identifier')

    def measures(value: str) -> set[Decimal]:
        value = _mask_labels(value, labels)
        value = _IDENTIFIERS.sub(
            lambda match: ' retrieved_identifier ' if any(c.isdigit() for c in match[0])
            else match[0], value,
        )
        return _measurements(value)

    supported = set().union(*(measures(ref.text) for ref in refs))
    if not measures(prose).issubset(supported):
        _fail('unsupported_numeric_fact')
    return tuple(dict.fromkeys(label_calls))


def render_answer(plan: AnswerPlan, ledger: TurnLedger,
                  requirements: TurnRequirements) -> RenderedAnswer:
    """Render all supplied steps intact, or fail explicitly; never truncate safety.

    A ready result means structural/provenance checks passed, NOT that semantic
    truth, completeness of procedures, or model/server compatibility was proved.
    """
    followups = required_followups(plan, ledger, requirements)
    if followups.blocked:
        return RenderedAnswer('blocked', followups=followups, errors=followups.blocked)
    if followups.pending:
        return RenderedAnswer('needs_tools', followups=followups)
    passages = {passage.passage_id: passage for passage in ledger.passages}
    spans = plan.steps if plan.summary is None else (plan.summary, *plan.steps)
    if requirements.intent in {'procedure', 'diagnosis'} and not spans:
        return RenderedAnswer('needs_refinement', errors=('missing_grounded_model_text',))
    provenance: list[SentenceProvenance] = []
    selected: dict[str, Passage] = {}
    for span in spans:
        if any(identity not in passages for identity in span.passage_ids):
            return RenderedAnswer('needs_refinement', errors=('unknown_or_stale_passage_id',))
        refs = [passages[identity] for identity in span.passage_ids]
        try:
            label_calls = validate_span_facts(span.text, refs, ledger)
        except AnswerValidationError as error:
            return RenderedAnswer('needs_refinement', errors=(error.code,))
        selected.update((ref.passage_id, ref) for ref in refs)
        provenance.append(SentenceProvenance('model', span.text,
                                             tuple(dict.fromkeys([*(ref.call_id for ref in refs),
                                                                  *label_calls])),
                                             span.passage_ids))
    if requirements.intent == 'diagnosis':
        trend_index = next(index for index, observation in enumerate(ledger.observations)
                           if observation.request == requirements.trend_request)
        later_calls = {observation.call_id for observation in ledger.observations[trend_index + 1:]}
        if not any(passage.call_id in later_calls for passage in selected.values()):
            return RenderedAnswer('needs_refinement', errors=('select_post_trend_manual',))
        selected_indices = [index for index, observation in enumerate(ledger.observations)
                            if observation.call_id in {ref.call_id for ref in selected.values()}]
        if any(observation.request.name == 'queue_for_cloud_review'
               and index <= max(selected_indices)
               for index, observation in enumerate(ledger.observations)):
            return RenderedAnswer('blocked', errors=('review_precedes_required_evidence',))
    model: list[SentenceProvenance] = []
    for index, sentence in enumerate(provenance):
        is_summary = plan.summary is not None and index == 0
        prefix = '' if is_summary else f'{index + (0 if plan.summary else 1)}. '
        model.append(replace(sentence, text=prefix + sentence.text))
    provenance = model
    if plan.confidence == 'low':
        provenance.insert(0, SentenceProvenance('code', 'Low confidence; cause uncertain.'))
    citation_pairs: set[tuple[str, str]] = set()
    for passage in selected.values():
        pair = passage.manual, passage.section
        if pair not in citation_pairs:
            provenance.append(SentenceProvenance(
                'code', f'[{passage.manual} §{passage.section}]',
                (passage.call_id,), (passage.passage_id,),
            ))
            citation_pairs.add(pair)
    stock = _stock_observation(ledger, requirements.part_number)
    if stock is not None:
        result = stock.result
        locations = '; '.join(f"{row['location']} {row['qty']}"
                              for row in cast(list[JSONObject], result['stock']))
        provenance.append(SentenceProvenance(
            'code', f"{result['part_number']}: {locations}; unit price ${result['unit_price']}.",
            (stock.call_id,),
        ))
    for observation in ledger.observations:
        if observation.request.name not in WRITE_TOOLS:
            continue
        args, result, name = observation.request.arguments, observation.result, observation.request.name
        if name == 'order_parts':
            target = f"order {args['qty']} {args['part_number']} to {args['deliver_to']}"
        elif name == 'schedule_crew':
            jobs = ', '.join(cast(str, row['job_id']) for row in
                             cast(list[JSONObject], args['requests']))
            target = f"schedule request {jobs} on {args['date']}"
        else:
            target = 'cloud review' + (f" for {args['asset_id']}" if args.get('asset_id') else '')
        provenance.append(SentenceProvenance(
            'code', f"Queued {target}; outbox {result['outbox_id']}. Not sent or completed.",
            (observation.call_id,),
        ))
    if followups.offer_order and not any(action.request.name == 'order_parts'
                                         for action in requirements.actions):
        assert requirements.part_number is not None
        assert stock is not None
        provenance.append(SentenceProvenance(
            'code', f'May I queue an order for {requirements.part_number}?', (stock.call_id,),
        ))
    text = '\n'.join(sentence.text for sentence in provenance)
    if not text.strip():
        return RenderedAnswer('needs_refinement', errors=('empty_answer',))
    if len(text.split()) > MAX_WORDS:
        return RenderedAnswer('needs_refinement', errors=('whole_answer_word_limit',))
    return RenderedAnswer('ready', text, tuple(provenance), followups)


def classify_response(text: str, *, failure: Failure | None = None
                      ) -> Literal['plain', 'error_shaped', 'runtime_failure']:
    """Classify, never strip, failures; the word 'error' in a manual is ordinary."""
    if failure in {'runtime', 'oom', 'authentication', 'uncertain'}:
        return 'runtime_failure'
    value = text.strip()
    if re.fullmatch(r'(?:\[error:[^\r\n\]]+\]|error:[^\r\n]+)', value, re.IGNORECASE):
        return 'error_shaped'
    if value.startswith('{'):
        try:
            parsed = _load(value)
        except AnswerValidationError:
            return 'plain'
        if parsed.get('isError') is True or (parsed.get('error') and
                                             set(parsed) <= {'error', 'code', 'message', 'type'}):
            return 'error_shaped'
    return 'plain'


@dataclass(frozen=True)
class RepairState:
    """Keep this state for the entire logical turn, including repaired responses."""

    ledger: TurnLedger
    repairs_used: int = 0
    authorized_writes: tuple[ToolRequest, ...] = ()

    def __post_init__(self) -> None:
        if type(self.repairs_used) is not int or self.repairs_used not in (0, 1):
            _fail('invalid_repair_count')
        if (not isinstance(self.authorized_writes, tuple) or any(
                not isinstance(request, ToolRequest) or request.name not in WRITE_TOOLS
                for request in self.authorized_writes)):
            _fail('invalid_frozen_actions')

    @classmethod
    def create(cls, ledger: TurnLedger, requirements: TurnRequirements) -> RepairState:
        if ledger.turn_id != requirements.turn_id:
            _fail('stale_turn_requirements')
        return cls(ledger, authorized_writes=tuple(
            action.request for action in requirements.actions
            if action.assented and action.business_approved
        ))

    def carry(self, ledger: TurnLedger) -> RepairState:
        if (ledger.turn_id != self.ledger.turn_id or
                ledger.observations[:len(self.ledger.observations)] != self.ledger.observations):
            _fail('repair_lost_observations')
        if any(observation.request.name in WRITE_TOOLS
               and observation.request not in self.authorized_writes
               for observation in ledger.observations[len(self.ledger.observations):]):
            _fail('repair_changed_action_or_key')
        return replace(self, ledger=ledger)


@dataclass(frozen=True)
class RepairDecision:
    status: Literal['not_needed', 'repair', 'exhausted', 'blocked']
    state: RepairState
    pending: tuple[PendingTool, ...] = ()
    reason: str | None = None


def decide_repair(state: RepairState, response: str, followups: Followups,
                  *, failure: Failure | None = None) -> RepairDecision:
    """Allow one logical repair without replaying any attempted business write.

    Missing arguments/authority are not executable requests. A pending review
    must first receive independently authorized, fixed arguments. Never use a
    response retry to rerun an SDK/tool batch or reconstruct a new action key.
    """
    ledger = state.ledger
    if (classify_response(response, failure=failure) == 'runtime_failure'
            or any(observation.failure in {'runtime', 'oom', 'authentication', 'uncertain'}
                   for observation in ledger.observations)):
        return RepairDecision('blocked', state, reason='actual_runtime_failure')
    if followups.blocked:
        return RepairDecision('blocked', state, reason=followups.blocked[0])
    if any(observation.request.name in WRITE_TOOLS and observation.failure is not None
           for observation in ledger.observations):
        return RepairDecision('blocked', state, reason='write_outcome_requires_reconciliation')
    pending: list[PendingTool] = []
    for item in followups.pending:
        if item.request is not None:
            matching = [observation for observation in ledger.observations
                        if observation.request == item.request]
            if any(observation.failure is None for observation in matching):
                continue
            if item.request.name in WRITE_TOOLS:
                if item.request not in state.authorized_writes:
                    return RepairDecision('blocked', state, reason='action_not_frozen_or_authorized')
                same_key = [observation for observation in ledger.observations
                            if observation.request.name == item.request.name
                            and observation.request.action_key == item.request.action_key]
                if same_key:
                    return RepairDecision('blocked', state, reason='write_replay_prohibited')
        pending.append(item)
    if classify_response(response) != 'error_shaped' and not pending:
        return RepairDecision('not_needed', state)
    if state.repairs_used:
        return RepairDecision('exhausted', state, tuple(pending), 'one_repair_already_used')
    return RepairDecision('repair', replace(state, repairs_used=1), tuple(pending),
                          'error_shaped_response' if classify_response(response) == 'error_shaped'
                          else 'missing_required_tool')
