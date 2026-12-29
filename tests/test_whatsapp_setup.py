"""Exercise scripts/whatsapp_setup.sh against a simulated az command (no real Azure, no real keys)."""

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "whatsapp_setup.sh"

AZ_STUB = """#!/bin/bash
printf 'az %s\\n' "$*" >> "$TEST_TRACE"
case "$*" in
  "account show --query name "*) printf '%s\\n' "$TEST_SUBSCRIPTION";;
  "containerapp show "*latestRevisionName*)
    if grep -q '^az containerapp update ' "$TEST_TRACE" && [ "$TEST_NEW_REVISION" = 1 ]; then printf 'web--rev2\\n'
    else printf 'web--rev1\\n'; fi;;
  "containerapp show "*fqdn*) printf 'sample-app.example.azurecontainerapps.io\\n';;
esac
"""

TOKEN = "EAAexampletoken123"
APP_SECRET = "0123456789abcdef0123456789abcdef"


def _run(
    tmp_path: Path, answers: str, subscription: str = "Azure for Students", new_revision: bool = True
) -> tuple[subprocess.CompletedProcess, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "az").write_text(AZ_STUB)
    (bin_dir / "az").chmod(0o755)
    trace = tmp_path / "trace"
    trace.touch()
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "TEST_TRACE": str(trace),
        "TEST_SUBSCRIPTION": subscription,
        "TEST_NEW_REVISION": str(int(new_revision)),
    }
    result = subprocess.run(
        ["bash", str(SCRIPT)], env=env, input=answers, text=True, capture_output=True, timeout=15
    )
    return result, trace.read_text().splitlines()


def test_refuses_any_subscription_but_azure_for_students(tmp_path: Path) -> None:
    result, commands = _run(tmp_path, f"123456\n{TOKEN}\n{APP_SECRET}\n\n", subscription="Some Other Subscription")
    assert result.returncode != 0
    assert commands == ["az account show --query name -o tsv"]


def test_rejects_a_phone_number_in_place_of_the_phone_number_id(tmp_path: Path) -> None:
    result, commands = _run(tmp_path, f"+1 555 010 0000\n{TOKEN}\n{APP_SECRET}\n\n")
    assert result.returncode != 0
    assert "digits only" in result.stderr
    assert not any("secret set" in line or "containerapp update" in line for line in commands)


def test_first_run_stores_secrets_and_points_settings_at_them(tmp_path: Path) -> None:
    result, commands = _run(tmp_path, f"123456789012345\n{TOKEN}\n{APP_SECRET}\n+15550100000\n")
    assert result.returncode == 0, result.stderr

    secret_set = next(line for line in commands if line.startswith("az containerapp secret set"))
    assert f"whatsapp-access-token={TOKEN}" in secret_set and f"whatsapp-app-secret={APP_SECRET}" in secret_set
    update = next(line for line in commands if line.startswith("az containerapp update"))
    assert "WHATSAPP_ACCESS_TOKEN=secretref:whatsapp-access-token" in update
    assert "WHATSAPP_APP_SECRET=secretref:whatsapp-app-secret" in update
    assert "WHATSAPP_PHONE_NUMBER_ID=123456789012345" in update
    assert "WHATSAPP_DISPLAY_NUMBER=+15550100000" in update
    # The secret values go only into secrets, never into plain settings or the terminal.
    assert TOKEN not in update and APP_SECRET not in update
    assert TOKEN not in result.stdout + result.stderr
    assert APP_SECRET not in result.stdout + result.stderr
    # The update made a new revision, so no extra restart is needed.
    assert not any("revision restart" in line for line in commands)
    assert "https://sample-app.example.azurecontainerapps.io/webhooks/whatsapp" in result.stdout


def test_rerun_with_a_fresh_token_restarts_the_running_revision(tmp_path: Path) -> None:
    result, commands = _run(tmp_path, f"123456789012345\n{TOKEN}\n{APP_SECRET}\n\n", new_revision=False)
    assert result.returncode == 0, result.stderr
    assert "az containerapp revision restart -n angad-ai-web -g angad-ai --revision web--rev1 -o none" in commands
    assert not any("WHATSAPP_DISPLAY_NUMBER" in line for line in commands)
