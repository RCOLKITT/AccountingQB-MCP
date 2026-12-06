#!/usr/bin/env bash
# Sync the sandbox-canary credentials from Doppler (source of truth) to GitHub
# Actions secrets, then fire the first sandbox-canary run.
#
# Flow: the owner fills the four SANDBOX_* values in Doppler (project
# accountingqb-mcp, config dev) from the Intuit developer portal —
# Development keys + OAuth 2.0 Playground refresh token/realm — then runs:
#
#   bash scripts/sync-sandbox-secrets.sh
#
# Refuses to sync placeholders (values seeded as PENDING_*), so running it
# early is harmless.
set -euo pipefail

PROJECT=accountingqb-mcp
CONFIG=dev
# Shared Development keys + a realm/token PER JURISDICTION (US + CA) for the
# JE/report canary, plus the legacy single-realm names the class-contract canary
# still reads (point those at the US realm in Doppler).
NAMES=(
  SANDBOX_QB_CLIENT_ID SANDBOX_QB_CLIENT_SECRET
  SANDBOX_US_REALM_ID SANDBOX_US_REFRESH_TOKEN
  SANDBOX_CA_REALM_ID SANDBOX_CA_REFRESH_TOKEN
  SANDBOX_REALM_ID SANDBOX_REFRESH_TOKEN
)

for name in "${NAMES[@]}"; do
  value="$(doppler secrets get "$name" --project "$PROJECT" --config "$CONFIG" --plain)"
  if [ -z "$value" ] || [[ "$value" == PENDING_* ]]; then
    echo "✗ $name is still a placeholder in Doppler ($PROJECT/$CONFIG) — fill it first."
    exit 1
  fi
  printf '%s' "$value" | gh secret set "$name"
  echo "✓ $name synced to GitHub secrets"
done

echo "→ dispatching the first canary runs…"
gh workflow run je-fixes-canary.yml
gh workflow run sandbox-canary.yml
echo "Watch: gh run list --workflow=je-fixes-canary.yml --limit 1"
