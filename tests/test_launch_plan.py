"""What a launched run plans to record."""

from ace.launch import _planned


def test_planned_episodes_follow_the_limit_and_the_observers_examples() -> None:
    tasks = {str(i): str(i) for i in range(30)}
    assert _planned({"tasks": tasks, "limit": None}) == 30
    assert _planned({"tasks": tasks, "limit": 10}) == 10
    assert _planned({"tasks": tasks, "limit": 10, "variant": "observer", "examples": 5}) == 5
