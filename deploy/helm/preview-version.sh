#!/usr/bin/env bash
# Both image publication and chart packaging use the calling workflow's run number.
set -euo pipefail
ref=${1:?expected a full branch ref}
run=${2:?expected the workflow run number}
[[ "$run" =~ ^[1-9][0-9]*$ ]] || { echo "Invalid run number" >&2; exit 1; }
case "$ref" in
  refs/heads/poc/campaign) echo "0.4.1-poc.$run" ;;
  refs/heads/develop) echo "0.5.0-dev.$run" ;;
  *) echo "Unsupported preview ref: $ref" >&2; exit 1 ;;
esac
