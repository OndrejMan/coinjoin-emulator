#!/bin/sh
# Clone WalletWasabi at a ref and record what was built.
# Usage: fetch_upstream.sh <ref|latest> <destination> <record.json>
# "latest" is the highest stable release tag (vX.Y.Z, no release candidates) at build time.
set -eu
requested="$1"
destination="$2"
record="$3"
repository=https://github.com/WalletWasabi/WalletWasabi.git

ref="$requested"
if [ "$ref" = latest ]; then
    ref=$(git ls-remote --tags --refs "$repository" \
        | sed 's#.*refs/tags/##' \
        | grep -E '^v[0-9]+(\.[0-9]+)*$' \
        | sort -V \
        | tail -n 1)
    if [ -z "$ref" ]; then
        echo "no stable release tag found in $repository" >&2
        exit 1
    fi
fi

git clone --depth 1 --branch "$ref" "$repository" "$destination"
commit=$(git -C "$destination" rev-parse HEAD)
printf '{"repository": "%s", "requested": "%s", "ref": "%s", "commit": "%s"}\n' \
    "$repository" "$requested" "$ref" "$commit" > "$record"
echo "WalletWasabi $ref ($commit), requested $requested"
