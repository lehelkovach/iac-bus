import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, RefResolver, ValidationError


ROOT = Path(__file__).resolve().parents[1]


def _load_schema(name: str):
    return json.loads((ROOT / "schemas" / name).read_text(encoding="utf-8"))


def _message_validator():
    iac_schema = _load_schema("iac-bus.schema.json")
    orchestration_schema = _load_schema("orchestration.schema.json")
    schema = {
        "$schema": iac_schema["$schema"],
        "$id": iac_schema["$id"],
        "$ref": "#/$defs/MessageCreate",
        "$defs": iac_schema["$defs"],
    }
    resolver = RefResolver.from_schema(
        schema,
        store={
            orchestration_schema["$id"]: orchestration_schema,
        },
    )
    return Draft202012Validator(schema, resolver=resolver)


def test_orchestration_job_message_valid():
    validator = _message_validator()
    payload = {
        "type": "orchestration.job",
        "message": {
            "job": {
                "job_id": "job-1",
                "name": "build-service",
                "steps": [
                    {"id": "design"},
                    {"id": "impl", "depends_on": [{"step_id": "design"}]},
                ],
            }
        },
    }
    validator.validate(payload)


def test_orchestration_step_assign_valid():
    validator = _message_validator()
    payload = {
        "type": "orchestration.step.assign",
        "message": {
            "job_id": "job-1",
            "step": {
                "id": "impl",
                "depends_on": [{"step_id": "design"}],
            },
        },
    }
    validator.validate(payload)


def test_orchestration_step_status_valid():
    validator = _message_validator()
    payload = {
        "type": "orchestration.step.status",
        "message": {
            "job_id": "job-1",
            "step_id": "impl",
            "status": "completed",
            "note": "done",
        },
    }
    validator.validate(payload)


def test_orchestration_job_message_invalid():
    validator = _message_validator()
    payload = {
        "type": "orchestration.job",
        "message": {
            "job": {
                "name": "missing-job-id",
                "steps": [{"id": "one"}],
            }
        },
    }
    with pytest.raises(ValidationError):
        validator.validate(payload)


def _def_validator(name):
    iac_schema = _load_schema("iac-bus.schema.json")
    schema = {"$schema": iac_schema["$schema"], "$id": iac_schema["$id"], "$ref": f"#/$defs/{name}",
              "$defs": iac_schema["$defs"]}
    resolver = RefResolver.from_schema(
        schema, store={_load_schema("orchestration.schema.json")["$id"]: _load_schema("orchestration.schema.json")})
    return Draft202012Validator(schema, resolver=resolver)


def test_retry_and_dead_letter_fields_are_in_the_protocol():
    _def_validator("QueueNackRequest").validate({
        "queue": "work", "message_id": "m", "worker": "w", "lease_id": "l", "requeue": True,
        "reason": "path busy", "delay_seconds": 5, "count_attempt": False})
    with pytest.raises(ValidationError):
        _def_validator("QueueNackRequest").validate({
            "queue": "work", "message_id": "m", "worker": "w", "lease_id": "l", "requeue": True, "delay_seconds": -1})
    _message_validator().validate({"queue": "work", "message": "x", "max_attempts": 3})
    with pytest.raises(ValidationError):
        _message_validator().validate({"queue": "work", "message": "x", "max_attempts": 0})
    _def_validator("Message").validate({
        "id": "m", "ts": 1.0, "channel": "work", "sender": "lead", "message": "x", "queue": "work",
        "status": "dead", "attempts": 3, "max_attempts": 3, "not_before": 0, "dead_at": 2.0,
        "dead_reason": "max attempts reached", "last_error": "boom", "redriven": 0})
    _def_validator("QueueRedriveRequest").validate({"queue": "work", "message_ids": ["m"]})
    with pytest.raises(ValidationError):
        _def_validator("QueueRedriveRequest").validate({"message_ids": ["m"]})
