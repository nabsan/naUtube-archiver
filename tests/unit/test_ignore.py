from pathlib import Path
import shutil
import subprocess

import pytest


def test_bootstrap_ignore_retains_examples_and_covers_operational_artifacts(tmp_path):
    git = shutil.which("git")
    if git is None:
        pytest.skip("Git is required for semantic ignore verification")

    project = Path(__file__).resolve().parents[2]
    subprocess.run([git, "init", "--quiet", "--template=", str(tmp_path)], check=True)
    shutil.copyfile(project / ".gitignore", tmp_path / ".gitignore")

    private = [
        ".venv/Scripts/python.exe", ".toolchain/tool", ".harness/tmp/run",
        "__pycache__/module.pyc", ".pytest_cache/data", ".cache/result",
        "config/config.yaml", "income/clip.MOV", "done/video", "error/video", "logs/run",
        "nested/token.json", "nested/client_secret-test.json", "nested/credentials/data",
        "nested/secrets/data", "nested/history.db-wal", "nested/history.sqlite",
        "nested/history.wal", "nested/history.shm", "nested/run.log", "nested/video.MOV",
        "nested/config.local.yaml",
    ]
    public = ["config_examples/config.yaml", "config_examples/categories.yaml",
              "src/nautube_archiver/config.py", "docs/design.md", "tests/unit/test_ignore.py"]
    result = subprocess.run(
        [git, "-c", "core.excludesFile=.git/info/exclude", "check-ignore",
         "--no-index", "-z", "--stdin"],
        cwd=tmp_path, input=("\0".join(private + public) + "\0").encode(),
        capture_output=True, check=True,
    )
    assert result.stdout == ("\0".join(private) + "\0").encode()
