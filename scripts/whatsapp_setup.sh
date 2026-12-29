#!/usr/bin/env bash
# Connect the live Container App to a Meta WhatsApp Cloud API number.
#
# Why a script: the access token and app secret must never be pasted into a chat or committed.
# You type them here (hidden), they are stored as Container Apps secrets, and the app's
# environment variables point at those secrets. The webhook verify token already exists from
# the first deployment.
#
# Before running, in the Meta app dashboard (developers.facebook.com):
#   WhatsApp > API Setup          -> Phone number ID and an access token
#   App settings > Basic          -> App secret
#
# Run in your own terminal, after `az login`:
#   bash scripts/whatsapp_setup.sh
# Re-run it whenever the access token changes (temporary tokens expire after about a day).
set -euo pipefail

RG="${RG:-angad-ai}"
APP="${APP:-angad-ai-web}"
EXPECTED_SUBSCRIPTION="Azure for Students"

command -v az >/dev/null || { echo "Install the az CLI first." >&2; exit 1; }

subscription_name=$(az account show --query name -o tsv)
if [ "$subscription_name" != "$EXPECTED_SUBSCRIPTION" ]; then
  echo "The active Azure subscription is '$subscription_name', not '$EXPECTED_SUBSCRIPTION'." >&2
  echo "Run: az account set --subscription \"$EXPECTED_SUBSCRIPTION\"" >&2
  exit 1
fi

printf 'Phone number ID (WhatsApp > API Setup, digits only): '; read -r phone_id
printf 'Access token (not shown): '; read -rs access_token; echo
printf 'App secret (App settings > Basic, not shown): '; read -rs app_secret; echo
printf 'WhatsApp number clients will message, e.g. +15551234567 (optional, Enter to skip): '; read -r display_number || true

case "$phone_id" in
  ''|*[!0-9]*) echo "The phone number ID must be digits only (it is not the phone number)." >&2; exit 1;;
esac
[ -n "$access_token" ] || { echo "The access token is empty." >&2; exit 1; }
[ -n "$app_secret" ] || { echo "The app secret is empty." >&2; exit 1; }
case "$display_number" in
  ''|+[0-9]*) ;;
  *) echo "Write the WhatsApp number with a leading + and digits, or leave it empty." >&2; exit 1;;
esac

revision_before=$(az containerapp show -n "$APP" -g "$RG" --query properties.latestRevisionName -o tsv)

echo "Storing the token and app secret as Container App secrets"
az containerapp secret set -n "$APP" -g "$RG" -o none \
  --secrets "whatsapp-access-token=${access_token}" "whatsapp-app-secret=${app_secret}"

echo "Pointing the app's settings at them"
env_vars=(
  "WHATSAPP_ACCESS_TOKEN=secretref:whatsapp-access-token"
  "WHATSAPP_APP_SECRET=secretref:whatsapp-app-secret"
  "WHATSAPP_PHONE_NUMBER_ID=${phone_id}"
)
[ -n "$display_number" ] && env_vars+=("WHATSAPP_DISPLAY_NUMBER=${display_number}")
az containerapp update -n "$APP" -g "$RG" -o none --set-env-vars "${env_vars[@]}"

# A changed secret only reaches a running revision when it restarts. A first run creates a new
# revision by itself; a re-run with a fresh token changes no setting, so restart explicitly.
revision_after=$(az containerapp show -n "$APP" -g "$RG" --query properties.latestRevisionName -o tsv)
if [ "$revision_after" = "$revision_before" ]; then
  echo "Restarting the app so it reads the new token"
  az containerapp revision restart -n "$APP" -g "$RG" --revision "$revision_after" -o none
fi

app_host=$(az containerapp show -n "$APP" -g "$RG" --query properties.configuration.ingress.fqdn -o tsv)
cat <<EOF

Done. In the Meta app dashboard, open WhatsApp > Configuration and set:
  Callback URL:  https://${app_host}/webhooks/whatsapp
  Verify token:  the value of the "whatsapp-verify-token" secret
                 (Azure portal > Container App ${APP} > Security > Secrets > copy icon)
Click "Verify and save", then subscribe to the "messages" field.
Then send "Hello" to the WhatsApp number from a phone on its allowed list.
EOF
