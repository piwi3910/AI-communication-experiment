import hashlib
import json

import pytest

from ace.evaluator.scoring import score_record, score_referential
from ace.tasks import RecordGenerator, RecordSchema
from ace.tasks.record import SHIPMENT, VERSION, FieldSpec

GEN = RecordGenerator()


def test_records_are_deterministic_from_seed_and_schema() -> None:
    assert GEN.generate(5).digest() == RecordGenerator().generate(5).digest()
    assert GEN.generate(5).digest() != GEN.generate(6).digest()


def test_a_different_schema_gives_different_records_and_ids() -> None:
    other = RecordSchema("tiny", (FieldSpec("n", "int", low=0, high=9),))
    a, b = GEN.generate(5), RecordGenerator(schema=other).generate(5)
    assert a.id != b.id
    assert set(b.answer["record"]) == {"n"}


def test_record_output_is_pinned_to_its_version() -> None:
    tasks = "".join(GEN.generate(seed).digest() for seed in range(50))
    assert hashlib.sha256(tasks.encode()).hexdigest() == GOLDEN


GOLDEN = "e996d49ad448d73c2a91408fce0bbd2be049fcd10c160761871e1a866abb0cba"


def test_the_task_records_its_generator_version() -> None:
    task = GEN.generate(9)
    assert (task.family, task.generator_version, task.seed) == ("record", VERSION, 9)
    assert VERSION in task.id


@pytest.mark.parametrize("seed", range(100))
def test_values_respect_the_schema_and_stay_with_the_sender(seed: int) -> None:
    task = GEN.generate(seed)
    record = task.answer["record"]
    for spec in SHIPMENT.fields:
        v = record[spec.name]
        match spec.kind:
            case "int":
                assert type(v) is int and spec.low <= v <= spec.high
            case "enum":
                assert v in spec.values
            case "bool":
                assert type(v) is bool
            case "code":
                assert len(v) == spec.length
    receiver = json.dumps(task.receiver_view)
    assert set(task.receiver_view) == {"schema"}
    assert record["tracking"] not in receiver


def test_exact_reconstruction_scores_every_field() -> None:
    task = GEN.generate(1)
    score = score_record(task.answer, dict(task.answer["record"]))
    assert score.success and score.accuracy == 1.0 and all(score.fields.values())


def test_scoring_is_field_by_field() -> None:
    answer = GEN.generate(1).answer
    got = dict(answer["record"])
    got["weight_kg"] += 1
    del got["insured"]
    got["extra"] = "ignored"
    score = score_record(answer, got)
    assert not score.success
    assert {k for k, ok in score.fields.items() if not ok} == {"weight_kg", "insured"}
    assert score.accuracy == pytest.approx(6 / 8)


def test_a_value_of_the_wrong_type_is_wrong() -> None:
    answer = {"record": {"pieces": 1, "hazardous": True, "n": 7}}
    score = score_record(answer, {"pieces": True, "hazardous": 1, "n": "7"})
    assert score.accuracy == 0.0


def test_no_reconstruction_scores_zero() -> None:
    assert score_record(GEN.generate(2).answer, None).accuracy == 0.0


def test_referential_scoring() -> None:
    assert score_referential({"id": "obj-1"}, "obj-1").success
    assert not score_referential({"id": "obj-1"}, None).success


def test_invalid_schemas_are_refused() -> None:
    with pytest.raises(ValueError):
        FieldSpec("x", "enum", values=("only",))
    with pytest.raises(ValueError):
        RecordSchema("dup", (FieldSpec("a", "bool"), FieldSpec("a", "bool")))
