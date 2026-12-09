"""Seeded, versioned task generators.

A task gives each side its own view. The sender's view and the hidden answer never
reach the receiver; the answer is held by the evaluator. The same generator version
and seed always produce the same task, byte for byte, so a version string is bumped
whenever a generator's output changes (``tests/test_tasks.py`` pins golden hashes).
"""

from ace.tasks.base import Task
from ace.tasks.record import RecordGenerator, RecordSchema
from ace.tasks.referential import ReferentialGenerator

__all__ = ["RecordGenerator", "RecordSchema", "ReferentialGenerator", "Task"]
