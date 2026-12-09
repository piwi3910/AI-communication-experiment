"""The observer sees only permitted transcripts."""

import json

from ace.observer import Example, meaning, observable, observer_input
from ace.tasks import RecordGenerator, ReferentialGenerator


def test_the_observer_input_holds_examples_and_the_receivers_view_only() -> None:
    gen = RecordGenerator()
    ex_task, test_task = gen.generate(1), gen.generate(2)
    examples = [Example("tracking ABC ...", meaning("record", ex_task.sender_view))]
    text = observer_input(examples, "hex:01ff", test_task.receiver_view)
    given = json.loads(text)
    assert set(given) == {"examples", "message", *test_task.receiver_view}
    assert given["examples"][0]["meaning"] == {"record": ex_task.sender_view["record"]}
    # nothing of the tested task beyond the receiver's view (the schema): its unique
    # tracking code, and so its record and answer, never appear
    assert test_task.answer["record"]["tracking"] not in text
    assert json.dumps(test_task.answer, sort_keys=True) not in text


def test_referential_observer_never_learns_the_tested_target() -> None:
    gen = ReferentialGenerator()
    ex_task, test_task = gen.generate(1), gen.generate(2)
    text = observer_input(
        [Example("red circle", meaning("referential", ex_task.sender_view))],
        "blue square",
        test_task.receiver_view,
    )
    given = json.loads(text)
    assert "target" not in {k for k in given if k != "examples"}
    assert test_task.answer["id"] not in json.dumps(given["examples"])
    assert "answer" not in text


def test_observable_shows_text_or_wire_bytes() -> None:
    assert observable("héllo".encode(), "text") == "héllo"
    assert observable(b"\x01\xff", "msgpack") == "hex:01ff"
