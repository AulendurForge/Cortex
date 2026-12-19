#!/usr/bin/env bash
# Build the Linux/amd64 Cortex variant of upstream Prometheus 3.17.0.
set -euo pipefail
umask 022
root=$(cd "$(dirname "$0")/.." && pwd)
image=${1:?supply a new prom/prometheus tag}
if [[ ! $image =~ ^prom/prometheus:(cortex|validation|kestrel)-[A-Za-z0-9_.-]+$ ]]; then
    echo 'Use a dedicated cortex-, validation- or kestrel- tag under prom/prometheus' >&2
    exit 1
fi
docker info >/dev/null
if docker image inspect "$image" >/dev/null 2>&1; then
    echo "Refusing to overwrite $image" >&2
    exit 1
fi

work=$(mktemp -d "${TMPDIR:-/tmp}/cortex-prometheus.XXXXXXXXXX")
trap 'chmod -R u+w "$work" && rm -r --one-file-system -- "$work"' EXIT
cd "$work"
mkdir -p context/apks source
export GOENV=off GOWORK=off GOFLAGS='' GOTOOLCHAIN=go1.27.5
export GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org GOPRIVATE='' GONOSUMDB='' GONOPROXY=''
export GOPATH="$work/gopath" GOCACHE="$work/cache" GOMODCACHE="$work/mod" TMPDIR="$work" GOTMPDIR="$work"
export GOOS=linux GOARCH=amd64 GOAMD64=v1 CGO_ENABLED=0 GOMAXPROCS=8 LC_ALL=C
revision=09044a3c117f4690a75518ae0ef591a9c7181939
go mod download -json github.com/prometheus/prometheus@v0.317.0 > module.json
jq -e --arg rev "$revision" '.Origin.Hash == $rev and .Sum == "h1:UAookqhtgQdVoqOO7/wb3a5Cat/ddeESV1TNSgoEEA4="' module.json >/dev/null
cp -R "$(jq -er .Dir module.json)/." source/
chmod -R u+w source

fetch() {
    curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 -o "$1" "$2"
}
fetch web.tar.gz https://github.com/prometheus/prometheus/releases/download/v3.17.0/prometheus-web-ui-3.17.0.tar.gz
for pkg in busybox busybox-binsh ssl_client; do
    file="$pkg-1.38.0-r13.apk"
    fetch "context/apks/$file" "https://dl-cdn.alpinelinux.org/alpine/v3.25/main/x86_64/$file"
done
sha256sum -c <<'SUMS'
7ccce00ce1179e1b9efb28c82b63b6bed11b6503be9a371cb364f6be9cb84d01  web.tar.gz
c052b732278c0ddae64ae49c1e1c0c0243a2657402a3dbd2028d6e75f24b1c8b  context/apks/busybox-1.38.0-r13.apk
dff14c9e59422138bc9317b8a6eedaf23aae8ed05b82b02a7d3a1dbf12cad7a4  context/apks/busybox-binsh-1.38.0-r13.apk
5933ae84f4ad0d1e60752ff39a8016e4a649f0e6817f3cb712f82234a7e97b0f  context/apks/ssl_client-1.38.0-r13.apk
SUMS

cd source
tar -xzf ../web.tar.gz -C web/ui
bash scripts/compress_assets.sh
go mod edit -require=golang.org/x/net@v0.64.0 -require=golang.org/x/crypto@v0.60.0
go mod download golang.org/x/net golang.org/x/crypto
sha256sum -c <<'SUMS'
dca5c86216ebd38ee962f1f315ff6d104748e94886d1fc2b6e2f2d1181412d33  go.mod
1010266f199c5de43b58a07db1595604c3c997a402d719a4cd0bfd539b6c6760  go.sum
SUMS

# Use the upstream release timestamp and build tags for both binaries.
v=github.com/prometheus/common/version
flags="-s -w -X $v.Version=3.17.0-cortex.1 -X $v.Revision=$revision -X $v.Branch=cortex -X $v.BuildUser=cortex -X $v.BuildDate=20261211-08:17:18"
go build -p 8 -mod=readonly -tags netgo,builtinassets -trimpath -buildvcs=false \
    -ldflags "$flags" -o ../context/ ./cmd/prometheus ./cmd/promtool
cp LICENSE NOTICE documentation/examples/prometheus.yml ../context/
cd ../context
sha256sum prometheus promtool
docker build --platform linux/amd64 --network none --build-arg SOURCE_DATE_EPOCH=1796977038 \
    -f "$root/infra/Dockerfile.prometheus" -t "$image" .
