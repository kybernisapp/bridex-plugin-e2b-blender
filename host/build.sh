#!/bin/bash
# Packs dist/bxblender/: what a Mac needs to run scenes on its own GPU.
#
#   Blender.app        the official build, signed again so that it accepts bxwork.dylib
#   lib/               MCP for Blender and its dependencies, for Blender's own Python
#   lib-versions.txt   what is in lib/
#   template/ sandbox/ the scene's files, the same ones the cloud sandbox runs
#   host/              the service that opens the scenes: host/bxhost.py
#   bxwork.dylib       /work and /tmp of a scene (DYLD_INSERT_LIBRARIES, BX_WORK, BX_TMP)
#   startup/bx_gpu.py  Metal for every render (BLENDER_SYSTEM_SCRIPTS=<this folder>)
#   versions.json      what the plugin and the host compare
#
# Run it on an Apple silicon Mac with the Xcode command line tools, then copy the
# folder to the host. Versions and mirrors come from template/template.mjs. The
# archive is kept in $BX_CACHE (~/.cache/bxblender-build).
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
cache=${BX_CACHE:-$HOME/.cache/bxblender-build}/download
out=$root/dist/bxblender
new=$out.new
template=$root/template/template.mjs

die() { echo "build: $*" >&2; exit 1; }
[ "$(uname -sm)" = "Darwin arm64" ] || die "needs an Apple silicon Mac"

blender=$(sed -n 's/^export const BLENDER = "\(.*\)";$/\1/p' "$template")
mcp=$(sed -n 's/^export const MCP_FOR_BLENDER = "\(.*\)";$/\1/p' "$template")
mirrors=$(sed -n 's/.*"for m in \(https[^;]*\); do.*/\1/p' "$template")
[ -n "$blender" ] && [ -n "$mcp" ] && [ -n "$mirrors" ] || die "no versions or mirrors in $template"

# --- the archive, checked against the sum on blender.org itself, not on a mirror

release=Blender${blender%.*}
dmg=blender-$blender-macos-arm64.dmg
mkdir -p "$cache"
sum=$(curl -fsSL --retry 3 -A "Mozilla/5.0" "https://download.blender.org/release/$release/blender-$blender.sha256" |
    awk -v f="$dmg" '$2 == f { print $1 }')
[ ${#sum} = 64 ] || die "blender.org gave no SHA-256 for $dmg"
matches() { [ -f "$1" ] && echo "$sum  $1" | shasum -a 256 -c - >/dev/null 2>&1; }

if ! matches "$cache/$dmg"; then
    for m in $mirrors; do
        echo "download $dmg from $m"
        curl -fL --retry 3 --retry-delay 5 -A "Mozilla/5.0" -o "$cache/$dmg.part" "$m/$release/$dmg" &&
            matches "$cache/$dmg.part" && mv "$cache/$dmg.part" "$cache/$dmg" && break
        echo "no good $dmg from $m"
        rm -f "$cache/$dmg.part"
    done
fi
matches "$cache/$dmg" || die "no mirror gave $dmg with the published SHA-256"

# --- Blender

rm -rf "$new"
mkdir -p "$new/startup" "$new/host"
mnt=$(mktemp -d)
trap 'hdiutil detach -quiet "$mnt" 2>/dev/null || true; rmdir "$mnt" 2>/dev/null || true' EXIT
hdiutil attach -quiet -nobrowse -readonly -mountpoint "$mnt" "$cache/$dmg"
ditto "$mnt/Blender.app" "$new/Blender.app"
python=$(echo "$new"/Blender.app/Contents/Resources/*/python/bin/python3.13)
[ -x "$python" ] || die "no python3.13 in Blender.app"

# --- MCP for Blender: wheels only, nothing is compiled or run while installing

export PYTHONDONTWRITEBYTECODE=1  # Blender.app stays as it was shipped
"$python" -m pip install --isolated --disable-pip-version-check --quiet --only-binary=:all: \
    --target "$new/lib" "mcp-for-blender==$mcp"
rm -rf "$new/lib/bin"  # commands with this Mac's paths inside
"$python" -m pip list --isolated --disable-pip-version-check --path "$new/lib" --format freeze > "$new/lib-versions.txt"
grep -qx "mcp-for-blender==$mcp" "$new/lib-versions.txt" || die "lib/ has other versions than expected"
[ -f "$new/lib/blender_mcp/bundled/addon.py" ] || die "no addon.py in mcp-for-blender $mcp"

# --- our files

for d in template sandbox; do rsync -a --exclude __pycache__ "$root/$d" "$new/"; done
cp "$root/host/bx_gpu.py" "$new/startup/"
cp "$root"/host/{bxhost,limits,scene}.py "$new/host/"
clang -dynamiclib -arch arm64 -mmacosx-version-min=13.0 -O2 -Wall -Wextra -Werror -lobjc \
    -install_name bxwork.dylib -o "$new/bxwork.dylib" "$root/host/bxwork.c"
# the protocol number is also in index.mjs (createMac): change both together
printf '{"protocol":1,"blender":"%s","mcp":"%s"}\n' "$blender" "$mcp" > "$new/versions.json"

# --- signatures: without a hardened runtime, which would drop DYLD_INSERT_LIBRARIES.
# Python first: Blender's signature covers the files of the whole app.

codesign -f -s - "$new/bxwork.dylib"
codesign -f -s - "$python"
codesign -f -s - "$new/Blender.app/Contents/MacOS/Blender"
"$new/Blender.app/Contents/MacOS/Blender" --version | grep -qx "Blender $blender" || die "Blender does not start"

rm -rf "$out"
mv "$new" "$out"
echo "ready: $out ($(du -sh "$out" | cut -f1))"
