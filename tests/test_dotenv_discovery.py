"""Credential loading from the documented working-directory .env file.

These run the real CLI in a subprocess: in-process credential mocks bypass
dotenv discovery, which is the behavior under test.
"""

import os
import subprocess
import sys

import pytest

ACCESS_KEY = "INTERNET_ARCHIVE_ACCESS_KEY"
SECRET_KEY = "INTERNET_ARCHIVE_SECRET_KEY"


def _run_archiver(cwd, extra_env=None):
    """Run the CLI with no URLs, so it only loads credentials and exits."""
    env = {k: v for k, v in os.environ.items() if k not in (ACCESS_KEY, SECRET_KEY)}
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, "-m", "wayback_machine_archiver"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.fixture
def dotenv_dir(tmp_path):
    (tmp_path / ".env").write_text(f"{ACCESS_KEY}=dotenv-access\n{SECRET_KEY}=dotenv-secret\n")
    return tmp_path


def test_dotenv_in_working_directory_supplies_credentials(dotenv_dir):
    result = _run_archiver(dotenv_dir)

    assert result.returncode == 0, result.stderr
    assert "Authentication required" not in result.stderr


def test_missing_credentials_without_dotenv_fail(tmp_path):
    result = _run_archiver(tmp_path)

    assert result.returncode == 1
    assert "Authentication required" in result.stderr


def test_environment_takes_precedence_over_dotenv(dotenv_dir):
    """An empty environment value must win over the file's value.

    With no URLs the run has no request to inspect, so precedence shows up as
    the empty environment value failing the credential check.
    """
    result = _run_archiver(dotenv_dir, {ACCESS_KEY: ""})

    assert result.returncode == 1
    assert "Authentication required" in result.stderr
