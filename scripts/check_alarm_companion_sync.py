"""Check alarm source parity against an explicitly supplied HA-Alarm-Clock checkout."""

from __future__ import annotations

import argparse
import ast
import runpy
from pathlib import Path


def methods(source: str) -> dict[str, str]:
    """Return class methods as location-independent ASTs."""
    host = next(node for node in ast.parse(source).body if isinstance(node, ast.ClassDef))
    return {
        node.name: ast.dump(node, include_attributes=False)
        for node in host.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def check(project: Path, server: Path) -> None:
    """Compare the companion and command hooks without changing any checkout."""
    templates = project / "prototypes/ma_one_shot"
    expected = methods(
        "class Host:\n"
        + (templates / "test_commands.py.txt").read_text()
        + "\n"
        + (templates / "alarm_commands.py.txt").read_text()
    )
    builder = runpy.run_path(str(templates / "build_patch.py"))
    fixture = (project / "tests/fixtures/pinned_queue_controls.py.txt").read_text()
    expected.update(methods("class Host:\n" + builder["external_command_hooks"](fixture)))
    actual = methods(
        (server / "music_assistant/controllers/player_queues/controller.py").read_text()
    )
    for name, body in expected.items():
        if actual.get(name) != body:
            raise ValueError(f"Companion source differs: {name}")
    mixer = ast.dump(
        ast.parse((server / "music_assistant/helpers/one_shot_briefing.py").read_text()),
        include_attributes=False,
    )
    if mixer != ast.dump(
        ast.parse((templates / "adapter.py").read_text()), include_attributes=False
    ):
        raise ValueError("Companion mixer source differs")
    print(f"Verified {len(expected)} companion/control method ASTs and the complete mixer")  # noqa: T201


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--alarm-project", required=True, type=Path)
    args = parser.parse_args()
    check(args.alarm_project.resolve(), Path(__file__).resolve().parents[1])
