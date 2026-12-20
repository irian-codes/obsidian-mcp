"""Guard the tracked instruction layout, including files arriving via upstream."""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUIDE = "docs/fork-maintenance.md#agent-instructions"


def check_instructions(root: Path) -> None:
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root)

    if Path(git("rev-parse", "--show-toplevel").decode().strip()) != root.resolve():
        pytest.fail(
            "The instruction check requires a Git checkout rooted at the server."
        )
    tracked = (
        git("ls-files", "--cached", "-z").decode(errors="surrogateescape").split("\0")
    )
    problems = []
    if "AGENTS.md" not in tracked or not (root / "AGENTS.md").is_file():
        problems.append("Missing tracked root AGENTS.md.")
    found = []
    for path in tracked:
        *folders, name = path.casefold().split("/")
        if name in {"claude.md", "claude.local.md"} or ".claude" in folders:
            found.append(path)
    if found:
        problems.append(
            "Triage these files for guidance to adapt into AGENTS.md before removing them."
        )
        problems.extend(f"  {path!r}" for path in found)
    if problems:
        pytest.fail("\n".join([*problems, f"See {GUIDE}."]))


def test_tracked_instructions():
    check_instructions(ROOT)


def test_only_tracked_paths_matter(tmp_path, monkeypatch):
    # Personal ignore lists must not affect the synthetic Git index.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "AGENTS.md").write_text("Historical reference to CLAUDE.md")
    with pytest.raises(pytest.fail.Exception, match="Missing tracked root"):
        check_instructions(tmp_path)
    subprocess.run(["git", "add", "AGENTS.md"], cwd=tmp_path, check=True)
    paths = [
        "CLAUDE.md",
        "docs/cLaUdE.LoCaL.MD",
        "a/.Claude/rules/check.md",
        ".claude/settings.json",
    ]
    for path in paths:
        (tmp_path / path).parent.mkdir(exist_ok=True, parents=True)
        (tmp_path / path).write_text("Fixture")
    check_instructions(tmp_path)
    subprocess.run(["git", "add", "--", *paths], cwd=tmp_path, check=True)
    with pytest.raises(pytest.fail.Exception) as failure:
        check_instructions(tmp_path)
    assert all(path in str(failure.value) for path in [*paths, GUIDE])
