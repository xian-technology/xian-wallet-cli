#!/bin/sh
# Build the private wallet executable from the same locked SDK source used by CI.
set -eu

if [ "$#" -ne 1 ]; then
    echo "Usage: sh scripts/install-matrict-engine.sh NEW_DIRECTORY" >&2
    exit 2
fi

scripts=$(CDPATH= cd -- "$(dirname "$0")" && pwd -P)
sdk_revision=ea3bc339babd04c4768ca7714e95fd8a976a89b8
source_repo=https://github.com/xian-technology/xian-js.git
if [ -n "${XIAN_MATRICT_SDK_SOURCE:-}" ]; then
    source_repo=$(CDPATH= cd -- "$XIAN_MATRICT_SDK_SOURCE" && pwd -P)
fi
mkdir "$1"
cd "$1"
git init --quiet
git fetch --quiet --no-tags --depth 1 "$source_repo" "$sdk_revision"
git checkout --quiet --detach FETCH_HEAD
test "$(git rev-parse HEAD)" = "$sdk_revision"
npm ci --ignore-scripts --no-audit --no-fund
npm run build --workspace @xian-tech/types
npm run build --workspace @xian-tech/client
test -x node_modules/.bin/xian-matrict-wallet
digest=$(node "$scripts/pack-matrict-engine.mjs" . wallet-engine.json)
printf 'XIAN_MATRICT_ENGINE=%s/wallet-engine.json\nXIAN_MATRICT_ENGINE_SHA256=%s\n' "$(pwd -P)" "$digest"
