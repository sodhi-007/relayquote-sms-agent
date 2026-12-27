"""Exercise the App Service retry using simulated Azure CLI commands."""

import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("quota_available", [False, True])
def test_azure_setup_resumes_after_database_creation(tmp_path: Path, quota_available: bool) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    trace = tmp_path / "trace"
    stub = bin_dir / "az"
    stub.write_text(
        """#!/bin/bash
printf '%s\n' "$*" >> "$AZURE_TEST_TRACE"
case "$*" in
  "account show --query name "*) printf 'Azure for Students\n';;
  "postgres flexible-server db create --help"*) printf 'Usage: --name -n\n';;
  "appservice plan show "*) exit 1;;
  "appservice plan create "*) [ "$AZURE_TEST_QUOTA" = 1 ];;
  "webapp show "*defaultHostName*) printf 'sample.azurewebsites.net\n';;
  "webapp config appsettings list "*OPENAI_API_KEY*) ;;
  "webapp config appsettings list "*) printf 'OWNER_EMAIL\n';;
esac
"""
    )
    stub.chmod(0o755)
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/bash\nexit 1\n")
    gh.chmod(0o755)

    settings_dir = tmp_path / ".angad-ai"
    settings_dir.mkdir()
    (settings_dir / "postgres.txt").write_text(
        "host=angad-test.postgres.database.azure.com user=angadadmin password=example:p@ss db=relayquote\n"
    )
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "APP": "angad-test",
        "APP_LOCATION": "canadaeast",
        "DB_SERVER": "angad-test",
        "IMAGE": "example.com/app:v1",
        "AZURE_TEST_TRACE": str(trace),
        "AZURE_TEST_QUOTA": str(int(quota_available)),
    }
    script = Path(__file__).resolve().parents[1] / "scripts" / "azure_setup.sh"
    result = subprocess.run(["bash", str(script)], env=env, input="\n", text=True, capture_output=True, timeout=15)
    commands = trace.read_text().splitlines()

    assert any(line.startswith("appservice plan create ") and "-l canadaeast" in line for line in commands)
    assert "postgres flexible-server create" not in "\n".join(commands)
    assert "postgres flexible-server db create -g angad-ai --server-name angad-test --name relayquote -o none" in commands
    assert "example:p@ss" not in result.stdout + result.stderr
    if quota_available:
        assert result.returncode == 0, result.stderr
        assert any(
            line.startswith("webapp config appsettings set ")
            and "DATABASE_URL=postgresql://angadadmin:example%3Ap%40ss@angad-test." in line
            for line in commands
        )
    else:
        assert result.returncode != 0
        assert "OpenAI API key" not in result.stdout
        assert not any(line.startswith("webapp ") for line in commands)
