from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import zipfile


PROJECT = Path(__file__).resolve().parents[2]


def test_build_archives_exclude_private_files_without_git(tmp_path):
    source = tmp_path / "source"
    output = tmp_path / "dist"
    expected = {
        "pyproject.toml", ".gitignore", "AGENTS.md", "HARNESS_GUIDE.md",
        "README.md", "README_JP.md",
        "docs/design.md", "docs/decisions.md", "docs/implementation-plan.md",
        "docs/operations.md", "scripts/run.ps1", "scripts/register_task.ps1",
        "config_examples/config.yaml", "config_examples/categories.yaml",
    }
    package = {
        path.relative_to(PROJECT).as_posix()
        for path in (PROJECT / "src/nautube_archiver").glob("*.py")
    }
    expected |= package | {
        path.relative_to(PROJECT).as_posix()
        for path in (PROJECT / "tests").glob("*/test_*.py")
    }
    for name in expected:
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROJECT / name, target)

    for name in (
        ".harness/tmp/run.yaml", ".venv/pyvenv.cfg", ".toolchain/tool.txt",
        ".cache/cached.txt", "docs/local/private.md", "docs/future.md",
        "config/config.yaml", "config/categories.yaml", "config/upload_history.db-wal",
        "income/sample.MOV", "logs/run.log", "config_examples/token.json",
        "config_examples/private.yaml", "config_examples/local/credentials.json",
        "src/nautube_archiver/__pycache__/cached.pyc", "src/nautube_archiver/local.py",
        "src/nautube_archiver/client_secrets.json", "tests/unit/test_private.py",
        "scripts/local.ps1",
    ):
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("synthetic private file", encoding="utf-8")
    assert not (source / ".git").exists()

    result = subprocess.run(
        [sys.executable, "-B", "-m", "hatchling", "build", "-d", str(output)],
        cwd=source, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    sdist, = output.glob("*.tar.gz")
    with tarfile.open(sdist) as archive:
        prefix = sdist.name.removesuffix(".tar.gz") + "/"
        members = archive.getmembers()
        assert all(member.isfile() and member.name.startswith(prefix) for member in members)
        assert {member.name.removeprefix(prefix) for member in members} == expected | {"PKG-INFO"}

    wheel, = output.glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        metadata = "nautube_archiver-0.1.0.dist-info"
        assert set(archive.namelist()) == {
            name.removeprefix("src/") for name in package
        } | {
            "nautube_archiver/config_examples/config.yaml",
            "nautube_archiver/config_examples/categories.yaml",
            f"{metadata}/METADATA", f"{metadata}/WHEEL", f"{metadata}/RECORD",
        }
        for name in ("config.yaml", "categories.yaml"):
            assert archive.read(f"nautube_archiver/config_examples/{name}") == (
                PROJECT / "config_examples" / name
            ).read_bytes()
