"""The evaluator scores stored episodes against hidden answers it reads itself.

It runs on its own database credentials (role ``ace_evaluator``): the only role that
may read answers next to receiver actions, and the only one allowed to write scores.
Nothing an agent sends reaches this code except the stored action.
"""

import uuid

from sqlalchemy.orm import Session

from ace.db import models as m
from ace.evaluator.scoring import Score, score_record, score_referential

SCORER = "ace-evaluator-1"


class NotScorable(Exception):
    pass


def score_episode(session: Session, episode_id: uuid.UUID) -> Score:
    episode = session.get(m.Episode, episode_id)
    if episode is None:
        raise NotScorable(f"episode {episode_id} does not exist")
    task = session.get(m.Task, episode.task_id)
    answer = session.get(m.TaskAnswer, episode.task_id)
    if task is None or answer is None:
        raise NotScorable(f"episode {episode_id} has no task answer")
    action = episode.action or {}
    if task.family == "referential":
        choice = action.get("id")
        score = score_referential(answer.answer, choice if isinstance(choice, str) else None)
    elif task.family == "record":
        record = action.get("record")
        score = score_record(answer.answer, record if isinstance(record, dict) else None)
    else:
        raise NotScorable(f"unknown task family {task.family!r}")
    session.add(
        m.Score(
            episode_id=episode_id,
            success=score.success,
            accuracy=score.accuracy,
            fields=score.fields,
            scorer=SCORER,
        )
    )
    return score
