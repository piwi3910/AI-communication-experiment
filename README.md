# Emergent Agent Communication Laboratory

A research platform that tests whether frozen, off-the-shelf LLM agents can evolve a shared communication protocol through tools: dictionaries, grammars and executable codecs, with no change to model weights. The evolving protocol is the subject of study. The full brief is in [emergent-communication-research.md](emergent-communication-research.md).

Work is in progress: milestone 1, the scaffold, is being built. Nothing here produces research results yet.

## Quick start

Requires [uv](https://docs.astral.sh/uv/). It installs Python 3.13 if needed.

```sh
make setup   # uv sync: create .venv and install everything
make check   # lint (ruff, mypy) and test (pytest)
uv run ace --version
```

## Development

| Task                | Command                                      |
| ------------------- | -------------------------------------------- |
| Install             | `make setup`                                 |
| Lint and type check | `make lint`                                  |
| Format              | `make format`                                |
| All tests           | `make test`                                  |
| One test            | `uv run pytest tests/test_cli.py::test_name` |

Design decisions are recorded in the Orbit project ACE as decision records ACE-ADR-1 to ACE-ADR-4. Assumptions about the model gateway are in [docs/assumptions.md](docs/assumptions.md).
