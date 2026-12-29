#!/usr/bin/env bash
# Connect GitHub Actions to the Azure Container App so every merge to main deploys itself.
#
# Why a managed identity: GitHub signs in to Azure with a short-lived OIDC token that a
# user-assigned managed identity trusts. No Azure password or key is stored in GitHub, and the
# identity is an ordinary resource inside the app's resource group (no app registration in the
# directory). Its only role is Contributor on that resource group.
#
# Run once, after `az login` and `gh auth login`:
#   bash scripts/github_deploy_setup.sh
# Re-running it is safe: existing pieces are kept.
set -euo pipefail

RG="${RG:-angad-ai}"
APP="${APP:-angad-ai-web}"
IDENTITY="${IDENTITY:-angad-ai-github-deploy}"
ENVIRONMENT="${ENVIRONMENT:-production}"
EXPECTED_SUBSCRIPTION="Azure for Students"

for tool in az gh; do
  command -v "$tool" >/dev/null || { echo "Install the $tool CLI first." >&2; exit 1; }
done

subscription_name=$(az account show --query name -o tsv)
if [ "$subscription_name" != "$EXPECTED_SUBSCRIPTION" ]; then
  echo "The active Azure subscription is '$subscription_name', not '$EXPECTED_SUBSCRIPTION'." >&2
  echo "Run: az account set --subscription \"$EXPECTED_SUBSCRIPTION\"" >&2
  exit 1
fi

REPO="${REPO:-$(gh repo view --json nameWithOwner -q .nameWithOwner)}"
subscription_id=$(az account show --query id -o tsv)
tenant_id=$(az account show --query tenantId -o tsv)
location=$(az group show -n "$RG" --query location -o tsv)
app_host=$(az containerapp show -n "$APP" -g "$RG" --query properties.configuration.ingress.fqdn -o tsv)

echo "Managed identity $IDENTITY in $RG"
if ! az identity show -n "$IDENTITY" -g "$RG" -o none 2>/dev/null; then
  az identity create -n "$IDENTITY" -g "$RG" -l "$location" -o none
fi
client_id=$(az identity show -n "$IDENTITY" -g "$RG" --query clientId -o tsv)
principal_id=$(az identity show -n "$IDENTITY" -g "$RG" --query principalId -o tsv)

echo "Trust GitHub deploys from $REPO (environment: $ENVIRONMENT)"
# GitHub presents one of two subject formats, depending on the repository: the classic
# "repo:owner/name:..." or the newer one with immutable IDs, "repo:owner@id/name@id:...".
# Azure needs an exact match, so register both.
repo_ids=$(gh api "repos/${REPO}" --jq '"\(.owner.id) \(.id)"')
owner_id=${repo_ids% *}
repo_id=${repo_ids#* }
trust_subject() {  # <credential name> <subject>
  if [ -z "$(az identity federated-credential list --identity-name "$IDENTITY" -g "$RG" \
        --query "[?subject=='$2'].name" -o tsv)" ]; then
    az identity federated-credential create --name "$1" \
      --identity-name "$IDENTITY" -g "$RG" \
      --issuer https://token.actions.githubusercontent.com \
      --subject "$2" --audiences api://AzureADTokenExchange -o none
  fi
}
trust_subject github-production "repo:${REPO}:environment:${ENVIRONMENT}"
trust_subject github-production-ids \
  "repo:${REPO%/*}@${owner_id}/${REPO#*/}@${repo_id}:environment:${ENVIRONMENT}"

echo "Contributor on resource group $RG only"
rg_scope="/subscriptions/${subscription_id}/resourceGroups/${RG}"
if [ -z "$(az role assignment list --assignee "$principal_id" --scope "$rg_scope" \
      --role Contributor --query "[].id" -o tsv)" ]; then
  # A new identity can take a few seconds to appear in the directory.
  for attempt in 1 2 3 4 5 6; do
    if az role assignment create --assignee-object-id "$principal_id" \
         --assignee-principal-type ServicePrincipal --role Contributor --scope "$rg_scope" -o none; then
      break
    fi
    [ "$attempt" = 6 ] && { echo "Could not assign the role." >&2; exit 1; }
    sleep 10
  done
fi

echo "GitHub settings for $REPO"
# IDs go in as secrets so they are masked in the public repo's workflow logs. Values are read
# from stdin and never printed.
printf '%s' "$client_id" | gh secret set AZURE_CLIENT_ID --repo "$REPO"
printf '%s' "$tenant_id" | gh secret set AZURE_TENANT_ID --repo "$REPO"
printf '%s' "$subscription_id" | gh secret set AZURE_SUBSCRIPTION_ID --repo "$REPO"
gh variable set AZURE_RESOURCE_GROUP --repo "$REPO" --body "$RG"
gh variable set AZURE_CONTAINERAPP_URL --repo "$REPO" --body "https://${app_host}"
# Set last: this variable switches the deploy job on.
gh variable set AZURE_CONTAINERAPP_NAME --repo "$REPO" --body "$APP"

echo "Done. The next merge to main deploys to $APP. To deploy now:"
echo "  gh workflow run deploy-azure.yml --repo $REPO"
