"""Exercise scripts/github_deploy_setup.sh against simulated az and gh commands (no real Azure)."""

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "github_deploy_setup.sh"

AZ_STUB = """#!/bin/bash
printf 'az %s\\n' "$*" >> "$TEST_TRACE"
case "$*" in
  "account show --query name "*) printf '%s\\n' "$TEST_SUBSCRIPTION";;
  "account show --query id "*) printf '00000000-0000-0000-0000-000000000001\\n';;
  "account show --query tenantId "*) printf '00000000-0000-0000-0000-000000000002\\n';;
  "group show "*) printf 'canadacentral\\n';;
  "containerapp show "*) printf 'sample-app.example.azurecontainerapps.io\\n';;
  "identity show "*"--query clientId"*) printf 'client-0003\\n';;
  "identity show "*"--query principalId"*) printf 'principal-0004\\n';;
  "identity show "*) exit 1;;
esac
"""

GH_STUB = """#!/bin/bash
if [ "$1" = "api" ]; then printf 'gh %s\\n' "$*" >> "$TEST_TRACE"; printf '1001 2002\\n'
elif [ "$1 $2" = "secret set" ]; then printf 'gh %s stdin=%s\\n' "$*" "$(cat)" >> "$TEST_TRACE"
else printf 'gh %s\\n' "$*" >> "$TEST_TRACE"; fi
"""


def _run(tmp_path: Path, subscription: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("az", AZ_STUB), ("gh", GH_STUB)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    trace = tmp_path / "trace"
    trace.touch()
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "REPO": "example-owner/example-repo",
        "TEST_TRACE": str(trace),
        "TEST_SUBSCRIPTION": subscription,
    }
    result = subprocess.run(["bash", str(SCRIPT)], env=env, text=True, capture_output=True, timeout=15)
    return result, trace.read_text().splitlines()


def test_refuses_any_subscription_but_azure_for_students(tmp_path: Path) -> None:
    result, commands = _run(tmp_path, "Some Other Subscription")
    assert result.returncode != 0
    assert not any(" create " in f" {line} " or line.startswith("gh ") for line in commands)


def test_sets_up_oidc_identity_scoped_to_the_resource_group(tmp_path: Path) -> None:
    result, commands = _run(tmp_path, "Azure for Students")
    assert result.returncode == 0, result.stderr
    joined = "\n".join(commands)

    assert "az identity create -n angad-ai-github-deploy -g angad-ai -l canadacentral -o none" in commands
    assert "--subject repo:example-owner/example-repo:environment:production" in joined
    # GitHub may present the newer subject with immutable owner and repo IDs, so both are trusted.
    assert "--subject repo:example-owner@1001/example-repo@2002:environment:production" in joined
    assert "--issuer https://token.actions.githubusercontent.com" in joined
    role = next(line for line in commands if line.startswith("az role assignment create"))
    assert "--role Contributor" in role
    assert role.endswith("--scope /subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/angad-ai -o none")

    # IDs go in through stdin as secrets and are never echoed.
    assert "gh secret set AZURE_CLIENT_ID --repo example-owner/example-repo stdin=client-0003" in commands
    assert "client-0003" not in result.stdout + result.stderr
    assert "00000000-0000-0000-0000-000000000001" not in result.stdout + result.stderr
    assert (
        "gh variable set AZURE_CONTAINERAPP_URL --repo example-owner/example-repo "
        "--body https://sample-app.example.azurecontainerapps.io"
    ) in commands
    # The variable that switches deploys on is written last.
    assert commands[-1] == "gh variable set AZURE_CONTAINERAPP_NAME --repo example-owner/example-repo --body angad-ai-web"
