"""Reproducibility metadata for every episode, and regenerating its task from it.

The metadata names everything needed to rerun an episode: the models as requested
and as served, decoding parameters, every seed, the software and hardware it ran
on, the protocol (arm, framing, codec) by hash, and how its task was generated.
What is not known is recorded as None with a reason, never guessed: the gateway
does not report the hardware the model runs on.

``regenerate_task`` rebuilds the task from that metadata alone; ``task_inputs``
gives the exact bytes each side saw, to compare byte for byte.
"""

import hashlib
import json
import platform
import sys
from typing import Any

from ace import __version__
from ace.codecs.fixed import FRAME_VERSION
from ace.config import Arm, ExperimentConfig
from ace.episode import ENVELOPE_VERSION, EpisodeResult
from ace.tasks import RecordGenerator, ReferentialGenerator, Task
from ace.tasks.splits import SplitPlan, build_splits, plan_for

REQUIRED = ("config_hash", "models", "seeds", "hardware", "protocol", "task")


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def task_inputs(task: Task) -> bytes:
    """The exact inputs of a task: both views, canonically serialized."""
    return _canonical({"sender_view": task.sender_view, "receiver_view": task.receiver_view})


def protocol_descriptor(
    config: ExperimentConfig, arm: Arm, version_hash: str | None = None
) -> dict[str, Any]:
    if arm is Arm.CONTROL:
        return {"arm": "control", "channel": "none"}
    if arm is Arm.D:
        return {"arm": "D", "channel": "text", "envelope": ENVELOPE_VERSION, "memory": "notes"}
    if arm in (Arm.E, Arm.F, Arm.G):
        return {"arm": str(arm), "channel": "agent-codec", "protocol_hash": version_hash}
    if arm in (Arm.A, Arm.B):
        d: dict[str, Any] = {"arm": str(arm), "channel": "text", "envelope": ENVELOPE_VERSION}
        if arm is Arm.B:
            d["budget"] = config.arm_settings.B.model_dump(mode="json")
        return d
    c = config.arm_settings.C
    return {"arm": "C", "channel": "fixed-codec", "frame": FRAME_VERSION, **c.model_dump()}


def repro_metadata(
    config: ExperimentConfig,
    result: EpisodeResult,
    *,
    split: str | None,
    held_out: bool | None = None,
) -> dict[str, Any]:
    """``split`` is None when the task came straight from its generator at its seed."""
    models: dict[str, Any] = {}
    call_seeds: dict[str, list[int | None]] = {}
    for role, agent in (("sender", result.sender), ("receiver", result.receiver)):
        if agent is None:
            continue
        endpoint = config.models[getattr(config.roles, role)]
        records = [c.record for c in agent.completions]
        models[role] = {
            "kind": endpoint.kind,
            "base_url": endpoint.base_url,
            "requested_model": endpoint.model,
            "served_models": sorted({r.served_model or "unknown" for r in records}),
            "quantization": endpoint.quantization,
            "temperature": endpoint.temperature,
            "max_tokens": endpoint.max_tokens,
        }
        call_seeds[role] = [r.seed for r in records]
    protocol = protocol_descriptor(config, result.arm, result.protocol)
    task = result.task
    source: dict[str, Any]
    if split is None:
        source = {"source": "generator"}
    else:
        plan = plan_for(config.task)
        source = {
            "source": "splits",
            "split": split,
            "held_out": held_out,
            "plan": {
                "family": plan.family,
                "train": plan.train,
                "validation": plan.validation,
                "test": plan.test,
                "seed": plan.seed,
                "held_out_fraction": plan.held_out_fraction,
                "held_out_share_of_test": plan.held_out_share_of_test,
            },
        }
    return {
        "config_hash": result.config_hash,
        "models": models,
        "seeds": {"episode": result.seed, "task": task.seed, "model_calls": call_seeds},
        "hardware": {
            "controller": {
                "platform": platform.platform(),
                "machine": platform.machine(),
                "python": sys.version.split()[0],
                "ace": __version__,
            },
            "model_server": None,
            "model_server_note": "not reported by the gateway",
        },
        "protocol": {
            "hash": hashlib.sha256(_canonical(protocol)).hexdigest(),
            "descriptor": protocol,
        },
        "task": {
            "id": task.id,
            "family": task.family,
            "generator_version": task.generator_version,
            "seed": task.seed,
            "digest": task.digest(),
            "inputs_sha256": hashlib.sha256(task_inputs(task)).hexdigest(),
            **source,
        },
    }


def regenerate_task(repro: dict[str, Any]) -> Task:
    """Rebuild an episode's task from its reproducibility metadata alone."""
    t = repro["task"]
    if t["source"] == "generator":
        generator = RecordGenerator() if t["family"] == "record" else ReferentialGenerator()
        if generator.version != t["generator_version"]:
            raise ValueError(
                f"this code generates {generator.version}, not {t['generator_version']}"
            )
        return generator.generate(t["seed"])
    splits = build_splits(SplitPlan(**t["plan"]))
    pool = {
        "train": splits.train,
        "validation": splits.validation,
        "test": splits.final_test._open(),  # regeneration is an evaluator-side check
    }[t["split"]]
    for st in pool:
        if st.task.id == t["id"]:
            return st.task
    raise LookupError(f"task {t['id']} is not in the {t['split']} split of its plan")
