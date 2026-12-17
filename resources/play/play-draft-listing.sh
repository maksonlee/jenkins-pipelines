#!/bin/bash
set -euo pipefail
umask 077
: "${PLAY_SERVICE_JSON_B64:?ERROR: PLAY_SERVICE_JSON_B64 is empty or unset}"
play_json=$(mktemp /dev/shm/play-service.XXXXXX) # tmpfs, never the workspace disk
trap 'rm -f -- "$play_json"' EXIT
printf %s "${PLAY_SERVICE_JSON_B64}" | sed 's/^data:[^,]*,//' | tr -d '\r\n ' | base64 -d > "$play_json"
unset PLAY_SERVICE_JSON_B64
if [[ "$PLAY_LISTING_OPERATION" == save-default || "$PLAY_LISTING_OPERATION" == submit-default ]]; then
  replace=
  case "${PLAY_LISTING_REPLACE_GRAPHICS:-false}" in
    true) replace=replace-graphics ;;
    false) ;;
    *) echo 'ERROR: PLAY_LISTING_REPLACE_GRAPHICS must be true or false' >&2; exit 2 ;;
  esac
  python3 .ci/play/play_default_listing.py apply "$play_json" "$PLAY_PACKAGE_NAME" "$PLAY_DRAFT_VERSION_CODE" \
    "$PLAY_DRAFT_AAB_SHA256" "$PLAY_METADATA_ROOT" "$PLAY_LISTING_PLAN_SHA256" "$PLAY_LISTING_INTERNAL_STATUS" \
    "${PLAY_LISTING_OPERATION%-default}" ${replace:+"$replace"}
  exit
fi
python3 .ci/play/play_draft_listing.py apply "$play_json" "$PLAY_PACKAGE_NAME" "$PLAY_DRAFT_VERSION_CODE" \
  "$PLAY_DRAFT_AAB_SHA256" "$PLAY_METADATA_ROOT" "$PLAY_LISTING_PLAN_SHA256" "$PLAY_LISTING_INTERNAL_STATUS" \
  "$PLAY_LISTING_OPERATION"
