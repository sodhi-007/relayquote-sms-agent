#!/usr/bin/env bash
# One-time Azure setup for Angad AI Services: App Service (Docker) + PostgreSQL, with the AI on
# OpenAI (your API key, the default) or optionally Azure OpenAI (AI_PROVIDER=azure_openai; needs a
# subscription with model quota: Azure for Students has too little to write proposals).
#
# Run it yourself in a Terminal window (not through an assistant): it generates passwords and keys
# and shows a few of them once, for you to save in your password manager.
#
#   bash scripts/azure_setup.sh
#
# Safe to re-run: existing resources are kept, and secrets that are already set are not replaced.
# Override any default with an environment variable, e.g. LOCATION=eastus bash scripts/azure_setup.sh
set -euo pipefail

SUBSCRIPTION="${SUBSCRIPTION:-Azure for Students}"
RG="${RG:-angad-ai}"
LOCATION="${LOCATION:-canadacentral}"          # app + database (data stays in Canada)
APP_LOCATION="${APP_LOCATION:-$LOCATION}"      # override just the app region if B1 quota is unavailable
AI_PROVIDER="${AI_PROVIDER:-openai}"            # openai (default) | azure_openai
OPENAI_CHAT_MODEL="${OPENAI_CHAT_MODEL:-gpt-4o-mini}"
OPENAI_PROPOSAL_MODEL="${OPENAI_PROPOSAL_MODEL:-gpt-4o}"        # gpt-4o-mini misjudges feasibility; see README
AI_LOCATION="${AI_LOCATION:-canadaeast}"       # Azure OpenAI region (AI_PROVIDER=azure_openai only)
DB_SERVER="${DB_SERVER:-angad-ai-db-$(whoami | tr -cd 'a-z0-9' | head -c 6)}"
DB_NAME="${DB_NAME:-relayquote}"
DB_ADMIN="${DB_ADMIN:-angadadmin}"
PLAN="${PLAN:-angad-ai-plan}"
APP="${APP:-}"
AI_ACCOUNT="${AI_ACCOUNT:-angad-ai-openai-$(whoami | tr -cd 'a-z0-9' | head -c 6)}"
CHAT_DEPLOYMENT="${CHAT_DEPLOYMENT:-gpt-4o-mini}"
CHAT_MODEL_VERSION="${CHAT_MODEL_VERSION:-2024-07-18}"
PROPOSAL_DEPLOYMENT="${PROPOSAL_DEPLOYMENT:-gpt-4o}"
PROPOSAL_MODEL_VERSION="${PROPOSAL_MODEL_VERSION:-2024-11-20}"
DEPLOY_SKU="${DEPLOY_SKU:-GlobalStandard}"     # or Standard, to keep AI processing in AI_LOCATION
REPO="${REPO:-sodhi-007/relayquote-sms-agent}"
IMAGE="${IMAGE:-ghcr.io/${REPO}:$(git rev-parse origin/main 2>/dev/null || echo latest)}"
DB_CREDENTIALS_FILE="$HOME/.angad-ai/postgres.txt"

step() { printf '\n== %s\n' "$*"; }
note() { printf '   %s\n' "$*"; }
rand() { openssl rand -base64 48 | tr -d '/+=\n' | head -c "${1:-40}"; }

step "Azure login and subscription"
az account show >/dev/null 2>&1 || az login >/dev/null
az account set --subscription "$SUBSCRIPTION"
note "Using subscription: $(az account show --query name -o tsv)"

step "Registering the Azure services this needs (first time only, can take a few minutes)"
NAMESPACES="Microsoft.Web Microsoft.DBforPostgreSQL"
[ "$AI_PROVIDER" = "azure_openai" ] && NAMESPACES="$NAMESPACES Microsoft.CognitiveServices"
for ns in $NAMESPACES; do
  az provider register --namespace "$ns" --wait >/dev/null
done

step "Resource group $RG in $LOCATION"
az group create -n "$RG" -l "$LOCATION" -o none

# --- Database ----------------------------------------------------------------------------------
step "PostgreSQL server $DB_SERVER (Burstable B1ms, 32 GB, version 16)"
if az postgres flexible-server show -g "$RG" -n "$DB_SERVER" >/dev/null 2>&1; then
  note "Already exists, kept."
  DB_PASSWORD=""
else
  DB_PASSWORD="$(rand 32)"
  az postgres flexible-server create -g "$RG" -n "$DB_SERVER" -l "$LOCATION" \
    --tier Burstable --sku-name Standard_B1ms --storage-size 32 --version 16 \
    --admin-user "$DB_ADMIN" --admin-password "$DB_PASSWORD" \
    --public-access 0.0.0.0 --yes -o none
  mkdir -p "$HOME/.angad-ai" && chmod 700 "$HOME/.angad-ai"
  (umask 077; printf 'host=%s.postgres.database.azure.com user=%s password=%s db=%s\n' \
    "$DB_SERVER" "$DB_ADMIN" "$DB_PASSWORD" "$DB_NAME" > "$DB_CREDENTIALS_FILE")
  chmod 600 "$DB_CREDENTIALS_FILE"
  note "Database password saved to ~/.angad-ai/postgres.txt (move it to your password manager)."
fi
EXISTING_DB="$(az postgres flexible-server db list -g "$RG" --server-name "$DB_SERVER" \
    --query "[?name=='$DB_NAME'].name" -o tsv)"
if [ -z "$EXISTING_DB" ]; then
  # The create command's database-name option differs between Azure CLI versions.
  DB_CREATE_HELP="$(az postgres flexible-server db create --help)"
  DB_NAME_OPTION=--name
  if [[ "$DB_CREATE_HELP" == *--database-name* ]]; then
    DB_NAME_OPTION=--database-name
  fi
  az postgres flexible-server db create -g "$RG" --server-name "$DB_SERVER" "$DB_NAME_OPTION" "$DB_NAME" -o none
fi

# Check App Service quota before asking for the OpenAI key.
step "App Service plan $PLAN (Linux B1, $APP_LOCATION)"
az appservice plan show -g "$RG" -n "$PLAN" >/dev/null 2>&1 || \
  az appservice plan create -g "$RG" -n "$PLAN" -l "$APP_LOCATION" --is-linux --sku B1 -o none

if [ -z "$APP" ]; then
  APP="$(az webapp list -g "$RG" --query '[0].name' -o tsv 2>/dev/null || true)"
  [ -n "$APP" ] || APP="angad-ai-$(rand 6 | tr 'A-Z' 'a-z')"
fi

# --- AI --------------------------------------------------------------------------------------
AI_SETTINGS=()
if [ "$AI_PROVIDER" = "openai" ]; then
  step "AI: OpenAI ($OPENAI_CHAT_MODEL for chat, $OPENAI_PROPOSAL_MODEL for proposals)"
  AI_SETTINGS=("LLM_PROVIDER=openai" "OPENAI_MODEL=$OPENAI_CHAT_MODEL" "PROPOSAL_MODEL=$OPENAI_PROPOSAL_MODEL")
  CURRENT_KEY_SET="$(az webapp config appsettings list -g "$RG" -n "$APP" --query "[?name=='OPENAI_API_KEY'].name" -o tsv 2>/dev/null || true)"
  if [ -z "$CURRENT_KEY_SET" ]; then
    printf '   OpenAI API key (sk-..., not shown; leave empty to keep the current one or add it later): '
    read -rs OPENAI_KEY; echo
    [ -n "$OPENAI_KEY" ] && AI_SETTINGS+=("OPENAI_API_KEY=$OPENAI_KEY")
  else
    note "OPENAI_API_KEY already set, kept."
  fi
else
step "Azure OpenAI $AI_ACCOUNT in $AI_LOCATION"
if ! az cognitiveservices account show -g "$RG" -n "$AI_ACCOUNT" >/dev/null 2>&1; then
  az cognitiveservices account create -g "$RG" -n "$AI_ACCOUNT" -l "$AI_LOCATION" \
    --kind OpenAI --sku S0 --custom-domain "$AI_ACCOUNT" --yes -o none
fi
deploy_model() {  # name model version
  if az cognitiveservices account deployment show -g "$RG" -n "$AI_ACCOUNT" --deployment-name "$1" >/dev/null 2>&1; then
    note "Model deployment $1 already exists."
    return
  fi
  if ! az cognitiveservices account deployment create -g "$RG" -n "$AI_ACCOUNT" --deployment-name "$1" \
      --model-name "$2" --model-version "$3" --model-format OpenAI \
      --sku-name "$DEPLOY_SKU" --sku-capacity 10 -o none; then
    note "Could not deploy $2 ($3). Your subscription may have no quota for it in $AI_LOCATION."
    note "Try another region (AI_LOCATION=eastus) or model, then re-run this script."
    exit 1
  fi
  note "Deployed $2 as $1."
}
deploy_model "$CHAT_DEPLOYMENT" gpt-4o-mini "$CHAT_MODEL_VERSION"
deploy_model "$PROPOSAL_DEPLOYMENT" gpt-4o "$PROPOSAL_MODEL_VERSION"
AI_ENDPOINT="$(az cognitiveservices account show -g "$RG" -n "$AI_ACCOUNT" --query properties.endpoint -o tsv)"
AI_KEY="$(az cognitiveservices account keys list -g "$RG" -n "$AI_ACCOUNT" --query key1 -o tsv)"
AI_SETTINGS=(
  "LLM_PROVIDER=azure_openai" "AZURE_OPENAI_ENDPOINT=$AI_ENDPOINT" "AZURE_OPENAI_API_KEY=$AI_KEY"
  "OPENAI_MODEL=$CHAT_DEPLOYMENT" "PROPOSAL_MODEL=$PROPOSAL_DEPLOYMENT"
)
fi

# --- Web app -----------------------------------------------------------------------------------
step "Web app $APP running $IMAGE"
if ! az webapp show -g "$RG" -n "$APP" >/dev/null 2>&1; then
  az webapp create -g "$RG" -p "$PLAN" -n "$APP" --container-image-name "$IMAGE" -o none
fi
az webapp config set -g "$RG" -n "$APP" --always-on true --http20-enabled true --min-tls-version 1.2 -o none
az webapp update -g "$RG" -n "$APP" --https-only true -o none
az webapp config set -g "$RG" -n "$APP" --generic-configurations '{"healthCheckPath": "/health"}' -o none
HOST="$(az webapp show -g "$RG" -n "$APP" --query defaultHostName -o tsv)"
URL="https://$HOST"

step "App settings"
EXISTING="$(az webapp config appsettings list -g "$RG" -n "$APP" --query '[].name' -o tsv)"
has() { printf '%s\n' "$EXISTING" | grep -qx "$1"; }
SETTINGS=(
  "WEBSITES_PORT=8000"
  "PUBLIC_BASE_URL=$URL"
  "VERIFY_TWILIO_SIGNATURE=true"
  ${AI_SETTINGS[@]+"${AI_SETTINGS[@]}"}
)
has MOCK_LLM || SETTINGS+=("MOCK_LLM=true")                 # switch to false after the first check
has DEMO_CHAT_ENABLED || SETTINGS+=("DEMO_CHAT_ENABLED=true")
if ! has DATABASE_URL; then
  # A previous run may have created the database before it could configure the web app.
  if [ -z "$DB_PASSWORD" ] && [ -r "$DB_CREDENTIALS_FILE" ]; then
    read -r saved_host saved_user saved_password saved_db < "$DB_CREDENTIALS_FILE"
    if [ "$saved_host" = "host=$DB_SERVER.postgres.database.azure.com" ] &&
       [ "$saved_user" = "user=$DB_ADMIN" ] && [ "$saved_db" = "db=$DB_NAME" ] &&
       [[ "$saved_password" == password=* ]]; then
      DB_PASSWORD="${saved_password#password=}"
    fi
  fi
  if [ -z "$DB_PASSWORD" ]; then
    printf '   Password for PostgreSQL server %s (not shown): ' "$DB_SERVER"
    read -rs DB_PASSWORD; echo
    if [ -z "$DB_PASSWORD" ]; then
      note "The database password is required to configure DATABASE_URL."
      exit 1
    fi
  fi
  DB_PASSWORD_URL="$(printf '%s' "$DB_PASSWORD" | python3 -c 'import sys; from urllib.parse import quote; print(quote(sys.stdin.read(), safe=""))')"
  SETTINGS+=("DATABASE_URL=postgresql://$DB_ADMIN:$DB_PASSWORD_URL@$DB_SERVER.postgres.database.azure.com:5432/$DB_NAME?sslmode=require")
fi
has PHONE_HASH_SALT || SETTINGS+=("PHONE_HASH_SALT=$(rand 40)")
has PHONE_ENCRYPTION_KEY || SETTINGS+=("PHONE_ENCRYPTION_KEY=$(openssl rand -base64 32 | tr '+/' '-_')")
has JOBS_API_KEY || SETTINGS+=("JOBS_API_KEY=$(rand 40)")
NEW_ADMIN_KEY=""; NEW_VERIFY_TOKEN=""
if ! has ADMIN_API_KEY; then NEW_ADMIN_KEY="$(rand 32)"; SETTINGS+=("ADMIN_API_KEY=$NEW_ADMIN_KEY"); fi
if ! has WHATSAPP_VERIFY_TOKEN; then NEW_VERIFY_TOKEN="$(rand 32)"; SETTINGS+=("WHATSAPP_VERIFY_TOKEN=$NEW_VERIFY_TOKEN"); fi

if ! has OWNER_EMAIL; then
  printf '\n   Email for alerts (acceptances, handoffs). Leave empty to set up later: '
  read -r OWNER_EMAIL
  if [ -n "$OWNER_EMAIL" ]; then
    printf '   Gmail address that sends them (SMTP_USERNAME): '; read -r SMTP_USER
    printf '   Gmail App Password (16 characters, not shown): '; read -rs SMTP_PASS; echo
    SETTINGS+=("OWNER_EMAIL=$OWNER_EMAIL" "SMTP_HOST=smtp.gmail.com" "SMTP_PORT=587"
               "SMTP_USERNAME=$SMTP_USER" "SMTP_PASSWORD=$SMTP_PASS" "SMTP_FROM=$SMTP_USER")
  fi
fi
az webapp config appsettings set -g "$RG" -n "$APP" --settings "${SETTINGS[@]}" -o none
note "Set ${#SETTINGS[@]} settings (values not shown)."

# --- Deploys from GitHub -----------------------------------------------------------------------
step "Connecting GitHub Actions deploys"
az resource update -g "$RG" --namespace Microsoft.Web --resource-type basicPublishingCredentialsPolicies \
  --parent "sites/$APP" --name scm --set properties.allow=true -o none
if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  az webapp deployment list-publishing-profiles -g "$RG" -n "$APP" --xml | \
    gh secret set AZURE_WEBAPP_PUBLISH_PROFILE --repo "$REPO" >/dev/null
  gh variable set AZURE_WEBAPP_NAME --repo "$REPO" --body "$APP" >/dev/null
  gh variable set AZURE_WEBAPP_URL --repo "$REPO" --body "$URL" >/dev/null
  note "GitHub secret AZURE_WEBAPP_PUBLISH_PROFILE and variables AZURE_WEBAPP_NAME / AZURE_WEBAPP_URL set."
else
  note "GitHub CLI not logged in: add the publish profile and variables by hand (see README)."
fi

# --- Done --------------------------------------------------------------------------------------
step "Done"
note "App:    $URL   (first start pulls the image and creates the tables: allow ~3 minutes)"
note "Health: $URL/health"
note "Admin:  $URL/admin/proposals"
if [ -n "$NEW_ADMIN_KEY" ]; then
  note "Admin password (any user name), shown once, save it now:  $NEW_ADMIN_KEY"
fi
if [ -n "$NEW_VERIFY_TOKEN" ]; then
  note "WhatsApp verify token for Meta's webhook form, shown once, save it now:  $NEW_VERIFY_TOKEN"
fi
note "Next: make the GitHub package public (README, 'Deploying to Azure'), check /health,"
note "then set MOCK_LLM=false:  az webapp config appsettings set -g $RG -n $APP --settings MOCK_LLM=false"
