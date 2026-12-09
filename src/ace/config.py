"""Typed experiment configuration.

A config is YAML or JSON validated into ``ExperimentConfig``. Unknown fields are
errors, so a typo never silently falls back to a default. Secrets are never config
values: a model names the environment variable that holds its key.

The resolved config (every default filled in) is serialized canonically and hashed;
that hash is stored with each run so results always point at the exact config.
"""

import hashlib
import json
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ace.db.models import Experiment, Run


class ConfigError(Exception):
    """A config file is unreadable or invalid. The message names each bad field."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Arm(StrEnum):
    CONTROL = "control"  # no communication
    A = "A"  # unrestricted English
    B = "B"  # concise English under a budget
    C = "C"  # fixed serialization and compression
    D = "D"  # agent shorthand with memory
    E = "E"  # evolving stateless codecs
    F = "F"  # evolving stateful codecs and dictionaries
    G = "G"  # competing populations


class ModelEndpoint(_Strict):
    kind: Literal["openai", "mock"] = "openai"
    base_url: str | None = None
    model: str
    api_key_env: str | None = Field(
        default=None, description="Name of the environment variable holding the key."
    )
    quantization: str | None = None
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1024, gt=0)
    stream: bool = False
    """Stream completions, so a gateway's header timeout cannot cut off a long one."""
    price_per_million_input: float | None = Field(default=None, ge=0)
    price_per_million_output: float | None = Field(default=None, ge=0)
    """List prices, if known. Without them cost is recorded as missing, never zero."""

    @model_validator(mode="after")
    def _openai_needs_url(self) -> Self:
        if self.kind == "openai" and not self.base_url:
            raise ValueError("an openai model needs base_url")
        return self


class Roles(_Strict):
    sender: str
    receiver: str


class TaskSpec(_Strict):
    family: Literal["referential", "record"]
    generator_version: str = "1"
    train: int = Field(gt=0)
    validation: int = Field(gt=0)
    test: int = Field(gt=0)
    split_seed: int = 0
    """Seeds the task splits. Every arm and run seed of an experiment shares them."""
    held_out_fraction: float = Field(default=0.1, ge=0, lt=1)


class Budgets(_Strict):
    """Per-run limits. All four are required: a run without a budget is refused."""

    tokens: int = Field(gt=0)
    wall_clock_seconds: float = Field(gt=0)
    storage_bytes: int = Field(gt=0)
    compute_seconds: float = Field(gt=0)
    cost: float | None = Field(default=None, gt=0)
    """Optional spending limit in the price unit of the models' list prices. Every
    model must then have prices, or the run is refused."""


class ArmBSettings(_Strict):
    """Arm B: English under a communication budget, per message."""

    limit: int = Field(default=48, gt=0)
    unit: Literal["bytes", "tokens"] = "bytes"
    """``tokens`` are estimated (about four characters per token), never provider counts."""
    over_budget: Literal["reject", "truncate"] = "reject"
    max_attempts: int = Field(default=3, ge=1, le=10)
    """How many sends a rejected sender may try before the receiver gets no message."""


class ArmCSettings(_Strict):
    """Arm C: a fixed serialization of a semantic payload, optionally compressed."""

    codec: Literal["json", "msgpack", "cbor"] = "msgpack"
    compression: Literal["none", "zstd"] = "zstd"
    zstd_level: int = Field(default=19, ge=1, le=22)


class ArmGSettings(_Strict):
    """Arm G: populations that evolve protocols independently, then compete."""

    populations: int = Field(default=2, ge=2, le=4)
    migration: bool = False
    """After evolving, propose the winner's protocol to every other population; each
    population's evaluator decides whether to adopt it. Migrated bytes are counted."""


class ArmSettings(_Strict):
    B: ArmBSettings = ArmBSettings()
    C: ArmCSettings = ArmCSettings()
    G: ArmGSettings | None = None
    """Defaults apply when arm G runs without settings."""


Objective = Literal["wire_bytes", "tokens", "latency_seconds", "cost"]


_WIRE_ONLY: dict[Objective, float] = {"wire_bytes": 1.0}


class Promotion(_Strict):
    """When the evaluator promotes a candidate (ace.evaluator.objectives).

    Accuracy is a hard floor: the one-sided lower confidence bound of the paired
    accuracy difference against the active protocol must stay above
    ``-accuracy_tolerance``. Each objective is measured and reported on its own;
    ``weights`` only decide whether the candidate improved enough
    (``min_improvement``, a relative reduction) to be worth promoting."""

    accuracy_tolerance: float = Field(default=0.01, ge=0.0, le=1.0)
    confidence: float = Field(default=0.95, gt=0.0, lt=1.0)
    manual_approval: bool = False
    weights: dict[Objective, float] = Field(default_factory=lambda: _WIRE_ONLY.copy())
    min_improvement: float = Field(default=0.0, ge=0.0, lt=1.0)
    amortize_over_messages: int = Field(default=1000, gt=0)
    """One-time bytes (dictionary, negotiation) are spread over this many messages."""

    @model_validator(mode="after")
    def _some_weight(self) -> Self:
        if not any(w > 0 for w in self.weights.values()) or any(
            w < 0 for w in self.weights.values()
        ):
            raise ValueError("promotion weights must be non-negative with at least one positive")
        return self


class Evolution(_Strict):
    """The bounded generation loop (ace.evolution). It stops at the first limit hit:
    ``max_generations``, the run budget (tokens or wall clock), or ``plateau_generations``
    generations in a row without a promotion."""

    max_generations: int = Field(default=5, ge=1, le=1000)
    plateau_generations: int = Field(default=2, ge=1)
    train_tasks_per_generation: int = Field(default=8, ge=1)


class ExperimentConfig(_Strict):
    version: Literal[1] = 1
    name: str = Field(min_length=1)
    seeds: list[int] = Field(min_length=1)
    models: dict[str, ModelEndpoint] = Field(min_length=1)
    roles: Roles
    task: TaskSpec
    arms: list[Arm] = Field(min_length=1)
    budgets: Budgets
    arm_settings: ArmSettings = ArmSettings()
    promotion: Promotion = Promotion()
    evolution: Evolution = Evolution()

    @model_validator(mode="after")
    def _cost_needs_prices(self) -> Self:
        if self.budgets.cost is not None:
            unpriced = [
                n
                for n, m in self.models.items()
                if m.kind != "mock"
                and (m.price_per_million_input is None or m.price_per_million_output is None)
            ]
            if unpriced:
                raise ValueError(f"a cost budget needs prices for {', '.join(sorted(unpriced))}")
        return self

    @model_validator(mode="after")
    def _roles_name_models(self) -> Self:
        for role in ("sender", "receiver"):
            name = getattr(self.roles, role)
            if name not in self.models:
                raise ValueError(f"roles.{role} names unknown model {name!r}")
        return self

    def resolved(self) -> dict[str, Any]:
        """The config with every default filled in, as plain JSON data. Arm G's
        settings appear only when set, so configs without them keep their hash."""
        data = self.model_dump(mode="json")
        if data["arm_settings"].get("G") is None:
            del data["arm_settings"]["G"]
        return data

    def config_hash(self) -> str:
        """SHA-256 of the canonical JSON of the resolved config."""
        canonical = json.dumps(self.resolved(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


def _describe(error: ValidationError) -> str:
    lines = []
    for e in error.errors():
        where = ".".join(str(p) for p in e["loc"]) or "(top level)"
        lines.append(f"{where}: {e['msg']}")
    return "invalid config:\n  " + "\n  ".join(lines)


def parse_config(data: Any) -> ExperimentConfig:
    try:
        return ExperimentConfig.model_validate(data)
    except ValidationError as e:
        raise ConfigError(_describe(e)) from None


def load_config(path: Path) -> ExperimentConfig:
    try:
        data = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as e:
        raise ConfigError(f"cannot read {path}: {e}") from None
    return parse_config(data)


def new_experiment(config: ExperimentConfig) -> Experiment:
    """An Experiment row holding the resolved config and its hash."""
    return Experiment(name=config.name, config=config.resolved(), config_hash=config.config_hash())


def new_run(experiment: Experiment, config: ExperimentConfig, arm: Arm, seed: int) -> Run:
    """A Run row stamped with the config hash, keyed so a resubmission is idempotent."""
    digest = config.config_hash()
    return Run(
        experiment_id=experiment.id,
        arm=arm.value,
        seed=seed,
        config_hash=digest,
        idempotency_key=f"{digest}:{arm.value}:{seed}",
    )
