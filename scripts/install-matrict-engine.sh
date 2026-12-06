#!/bin/sh
# Build the private wallet executable from the same locked SDK source used by CI.
set -eu

if [ "$#" -ne 1 ]; then
    echo "Usage: sh scripts/install-matrict-engine.sh NEW_DIRECTORY" >&2
    exit 2
fi

sdk_revision=73e74162cc9e1f9f052366e84c46ef56c463b807
mkdir "$1"
cd "$1"
git init --quiet
git fetch --quiet --no-tags --depth 1 https://github.com/xian-technology/xian-js.git "$sdk_revision"
git checkout --quiet --detach FETCH_HEAD
test "$(git rev-parse HEAD)" = "$sdk_revision"
npm ci --ignore-scripts --no-audit --no-fund
npm run build --workspace @xian-tech/types
npm run build --workspace @xian-tech/client
test -x node_modules/.bin/xian-matrict-wallet
printf 'Wallet engine built in %s/node_modules/.bin\n' "$(pwd)"
