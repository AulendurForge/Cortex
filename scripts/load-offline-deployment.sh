#!/usr/bin/env bash
# Import a Cortex transfer bundle on the air-gapped host (CLI equivalent of Transfer -> Import).
#
# Loads every image listed in images.json (verifying checksums first), re-tags them if the tar
# carried a different name, then prints what is missing. Model folders in the bundle
# (models/<served>/files) are copied into CORTEX_MODELS_DIR; registering them in the database
# is done by the UI import (or by re-running the import from the Deployment page), because
# the gateway must be running for that.
#
# Usage:  make load-offline BUNDLE=/media/usb/cortex-bundle-...   (default ./cortex-offline-bundle)
#   VERIFY_CHECKSUMS=false   skip sha256 verification
#   COPY_MODELS=false        do not copy model files
#   YES=1                    no confirmation prompt
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GREEN='\033[0;32m'; RED='\033[0;31m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'

BUNDLE=${BUNDLE:-${IMAGE_DIR:-./cortex-offline-bundle}}
LOAD_TIMEOUT_SEC=${LOAD_TIMEOUT_SEC:-1800}
run_with_timeout() { local t="$1"; shift; if [ "$t" = "0" ] || ! command -v timeout >/dev/null 2>&1; then "$@"; else timeout --preserve-status "$t" "$@"; fi; }

echo "=========================================="
echo "Cortex bundle import"
echo "=========================================="
if [ ! -f "$BUNDLE/bundle.json" ]; then
    if [ -f "$BUNDLE/manifest.json" ]; then
        echo -e "${YELLOW}$BUNDLE is a legacy (pre-0.2) package; loading every .tar in it${NC}"
        for t in "$BUNDLE"/*.tar; do
            [ -f "$t" ] || { echo "No legacy image archives found"; exit 1; }
            echo -n "  $(basename "$t")... "
            run_with_timeout "$LOAD_TIMEOUT_SEC" docker load -i "$t" >/dev/null
            echo -e "${GREEN}✓${NC}"
        done
        exit 0
    fi
    echo -e "${RED}No bundle.json in $BUNDLE${NC}"; echo "Usage: make load-offline BUNDLE=/media/usb/<bundle-dir>"; exit 1
fi
command -v python3 >/dev/null || { echo -e "${RED}python3 is required${NC}"; exit 1; }

# Validate the entire image list before the first Docker call. A failed
# process substitution in a while loop would otherwise look like zero images.
plan=$(mktemp)
trap 'rm -f "$plan"' EXIT
python3 - "$BUNDLE" "$plan" "${VERIFY_CHECKSUMS:-true}" <<'PYTHON'
import json, re, sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
bundle = json.loads((root / "bundle.json").read_text())
images = json.loads((root / "images.json").read_text())
if bundle.get("kind") != "cortex-bundle" or bundle.get("schema_version") != 1:
    sys.exit("Unsupported bundle format")
contents = bundle["contents"]
if not isinstance(images, list) or contents.get("images") != images:
    sys.exit("Image list does not match bundle.json")
if not images and contents.get("program"):
    sys.exit("Program bundle has no images")
checks = {}
if sys.argv[3] == "true":
    path = root / "checksums.sha256"
    if not path.is_file():
        sys.exit("Missing checksums.sha256")
    for line in path.read_text().splitlines():
        digest, sep, rel = line.partition("  ")
        if not sep or not re.fullmatch(r"[a-f0-9]{64}", digest) or not (root / rel).resolve().is_relative_to(root):
            sys.exit("Invalid checksum entry")
        checks[rel] = digest
    if "images.json" not in checks:
        sys.exit("Missing checksum for images.json")
with open(sys.argv[2], "w") as plan:
    for item in images:
        ref, rel, iid = item["ref"], item["file"], item.get("id") or ""
        if not ref or not rel or any(c in ref + rel + iid for c in "\r\n\t") or ref.startswith("-"):
            sys.exit("Invalid image entry")
        if not (root / rel).resolve().is_relative_to(root) or not (root / rel).is_file():
            sys.exit(f"Missing or invalid archive for {ref}")
        if checks and (rel not in checks or checks[rel] != item["sha256"]):
            sys.exit(f"Missing or inconsistent checksum for {ref}")
        print(ref, rel, iid, sep="\t", file=plan)
print(f"  Cortex {bundle.get('cortex_version')}, {len(images)} images, {len(contents.get('models', []))} models")
PYTHON

if [ "${VERIFY_CHECKSUMS:-true}" = "true" ]; then
    echo -e "${BLUE}Verifying checksums...${NC}"
    ( cd "$BUNDLE" && sha256sum --quiet -c checksums.sha256 ) || {
        echo -e "${RED}Checksum verification failed: the bundle is incomplete or corrupted${NC}"
        exit 1
    }
    echo -e "  ${GREEN}✓ all files verified${NC}"
fi

if [ "${YES:-0}" != "1" ]; then read -r -p "Load images into Docker? (yes/no): " C; [ "$C" = "yes" ] || { echo "Cancelled"; exit 0; }; fi

echo -e "${BLUE}Loading images...${NC}"
FAILED=0
while IFS=$'\t' read -r ref file iid; do
    [ -z "$ref" ] && continue
    tar="$BUNDLE/$file"
    printf "  %-60s " "$ref"
    if [ ! -f "$tar" ]; then echo -e "${YELLOW}⚠ file missing ($file)${NC}"; FAILED=$((FAILED+1)); continue; fi
    if [ -n "$iid" ] && [ "$(docker image inspect "$ref" --format '{{.Id}}' 2>/dev/null || true)" = "$iid" ]; then echo -e "${GREEN}already present${NC}"; continue; fi
    if out=$(run_with_timeout "$LOAD_TIMEOUT_SEC" docker load -i "$tar" 2>&1); then
        actual=$(docker image inspect "$ref" --format '{{.Id}}' 2>/dev/null || true)
        if [ -z "$actual" ] && [ -n "$iid" ]; then
            docker tag "$iid" "$ref" || { FAILED=$((FAILED+1)); continue; }
            actual=$(docker image inspect "$ref" --format '{{.Id}}')
        fi
        if [ -z "$actual" ] || { [ -n "$iid" ] && [ "$actual" != "$iid" ]; }; then
            echo -e "${RED}✗ loaded image does not match manifest${NC}"
            FAILED=$((FAILED+1))
            continue
        fi
        echo -e "${GREEN}✓${NC}"
    else echo -e "${RED}✗ $out${NC}"; FAILED=$((FAILED+1)); fi
done < "$plan"
if [ "$FAILED" -gt 0 ]; then echo -e "${RED}$FAILED image(s) failed to load${NC}"; exit 1; fi

# Model files: copy into the models dir (the UI import does the same, plus the database registration)
if [ "${COPY_MODELS:-true}" = "true" ] && [ -d "$BUNDLE/models" ]; then
    MODELS_DIR=${CORTEX_MODELS_DIR:-}
    if [ -z "$MODELS_DIR" ] && [ -f "$ROOT/.env" ]; then
        MODELS_DIR=$(sed -n 's/^CORTEX_MODELS_DIR=//p' "$ROOT/.env" | tail -1)
    fi
    MODELS_DIR=${MODELS_DIR:-/var/cortex/models}
    mkdir -p "$MODELS_DIR"
    for m in "$BUNDLE"/models/*/; do
        [ -d "$m/files" ] || { echo -e "  model $(basename "$m"): configuration only (no files in bundle)"; continue; }
        echo -e "${BLUE}Copying model files of $(basename "$m") into $MODELS_DIR${NC}"
        if command -v rsync >/dev/null 2>&1; then rsync -a --ignore-existing --info=progress2 "$m/files/" "$MODELS_DIR/"; else cp -an "$m/files/." "$MODELS_DIR/"; fi
    done
    echo -e "${YELLOW}Register the model(s): admin UI -> Transfer -> Import -> this bundle (files already present are not copied again)${NC}"
fi

[ -f "$BUNDLE/wheels/requirements.txt" ] && [ ! -d "$ROOT/backend/wheels" ] && { mkdir -p "$ROOT/backend/wheels"; cp "$BUNDLE"/wheels/* "$ROOT/backend/wheels/"; echo "  wheelhouse copied to backend/wheels"; }

echo ""
echo -e "${GREEN}✓ Bundle imported${NC}"
echo "Next: echo 'OFFLINE_MODE=true' >> .env && make verify-offline && make up   (make build-offline rebuilds from source without network)"
