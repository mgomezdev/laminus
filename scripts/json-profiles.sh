#!/bin/bash
# Usage: json-profiles.sh <orca install dir> <orca version> <local dir>
#
# Puts the vendor preset JSON (about 15,000 small files) in <local dir>, on the container's own disk.
# The install dir may be a bind mount. On Docker Desktop for Windows every file opened there costs
# milliseconds (file share plus antivirus), which made one catalog build take over 7 minutes. So the
# install dir only ever holds one archive, and the small files are read from local disk.
set -eo pipefail

install_dir="$1"
version="$2"
local_dir="$3"
archive="$install_dir/json-profiles.tar.gz"
legacy_dir="$install_dir/json-profiles"

if [ -f "$local_dir/.ready" ] && [ "$(cat "$local_dir/.ready")" = "$version" ]; then
    exit 0
fi

staging=$(mktemp -d)
trap 'rm -rf "$staging" "$archive.tmp.$$"' EXIT

if [ ! -f "$archive" ]; then
    if [ -f "$legacy_dir/.ready" ]; then
        # Earlier versions unpacked the files here. Read them one last time; no download needed.
        echo "[laminus] Packing vendor presets into one archive (once; slow on a bind mount)..."
        tar -czf "$staging/profiles.tar.gz" --exclude=./.ready -C "$legacy_dir" .
    else
        echo "[laminus] Downloading vendor preset sources for OrcaSlicer v${version}..."
        curl --retry 3 -fsSL -o "$staging/source.tar.gz" \
            "https://codeload.github.com/OrcaSlicer/OrcaSlicer/tar.gz/refs/tags/v${version}"
        mkdir "$staging/json"
        tar -xzf "$staging/source.tar.gz" --wildcards --strip-components=3 \
            -C "$staging/json" '*/resources/profiles/*.json'
        tar -czf "$staging/profiles.tar.gz" -C "$staging/json" .
    fi
    # Rename into place so an interrupted start never leaves a partial archive.
    cp "$staging/profiles.tar.gz" "$archive.tmp.$$"
    mv "$archive.tmp.$$" "$archive"
fi

rm -rf "$local_dir"
mkdir -p "$local_dir"
tar -xzf "$archive" -C "$local_dir"
echo "$version" > "$local_dir/.ready"
