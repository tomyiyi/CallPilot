#!/bin/bash
# Package an already assembled macOS app. Compatible with macOS Bash 3.2.
set -euo pipefail
unset CDPATH

usage() {
    printf '%s\n' \
        'Usage: build_dmg.sh --app <path.app> --version <version> --out-dir <dir> [--volume-name <name>] [--dry-run]' \
        'The volume name defaults to CallPilot.' \
        'Example: build_dmg.sh --app build/CallPilot.app --version 4.0 --out-dir dist'
}

fail() {
    printf 'build_dmg.sh: %s\n' "$*" >&2
    exit 1
}

app=
version=
out_dir=
volume_name=
dry_run=false
while (($#)); do
    case "$1" in
        --app|--version|--out-dir|--volume-name)
            [[ $# -ge 2 && -n ${2:-} && $2 != --* ]] || fail "missing value for $1"
            case "$1" in
                --app)         [[ -z $app ]]         || fail "duplicate $1"; app=$2 ;;
                --version)     [[ -z $version ]]     || fail "duplicate $1"; version=$2 ;;
                --out-dir)     [[ -z $out_dir ]]     || fail "duplicate $1"; out_dir=$2 ;;
                --volume-name) [[ -z $volume_name ]] || fail "duplicate $1"; volume_name=$2 ;;
            esac
            shift 2
            ;;
        --dry-run) dry_run=true; shift ;;
        -h|--help) usage; exit 0 ;;
        *) fail "unknown argument: $1" ;;
    esac
done

[[ -n $app && -n $version && -n $out_dir ]] || { usage >&2; exit 1; }
volume_name=${volume_name:-CallPilot}
[[ $volume_name == *[![:space:]]* && $volume_name != *[/:[:cntrl:]]* ]] ||
    fail "--volume-name must be nonblank and contain no slash, colon or control characters"
# The version becomes part of a filename, a download URL and a checksum record.
suffix='[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*'
version_pattern="^[0-9]+\.[0-9]+(\.[0-9]+)?(-$suffix)?(\+$suffix)?$"
[[ $version =~ $version_pattern ]] || fail "invalid version (expected e.g. 4.0 or 4.0.0-rc.1)"
app=${app%/}
[[ $app == *.app && -d $app && -f $app/Contents/Info.plist ]] ||
    fail "--app must be an existing .app bundle with Contents/Info.plist"
app=$(cd -P -- "$app" && pwd -P)
image="CallPilot-v$version.dmg"

# Keep staging outside the source, including when reached through a symlink.
parent=$out_dir
while [[ ! -e $parent ]]; do
    case "$parent" in
        /) break ;;
        /*|*/*) parent=${parent%/*}; parent=${parent:-/} ;;
        *) parent=.; break ;;
    esac
done
[[ -d $parent ]] || fail "--out-dir is not a directory"
parent=$(cd -P -- "$parent" && pwd -P)
[[ $parent/ != "$app/"* ]] || fail "--out-dir must be outside the app bundle"
for file in "$image" "$image.sha256"; do
    [[ ! -e $out_dir/$file && ! -L $out_dir/$file ]] || fail "output already exists: $out_dir/$file"
done

if $dry_run; then
    printf '[dry-run] Copy %s to CallPilot.app and link Applications -> /Applications\n' "$app"
    printf '[dry-run] hdiutil create -volname "%s" -format UDZO -> %s/%s\n' "$volume_name" "$out_dir" "$image"
    printf '[dry-run] shasum -a 256 -> %s/%s.sha256\n' "$out_dir" "$image"
    exit 0
fi

mkdir -p -- "$out_dir"
cd -P -- "$out_dir"
[[ $PWD/ != "$app/"* ]] || fail "--out-dir must be outside the app bundle"

# Build on the destination volume. Only the private mktemp directory is disposable.
work=$(mktemp -d "$PWD/.callpilot.XXXXXXXX")
cleanup() {
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir "$work/root"
ditto "$app" "$work/root/CallPilot.app"
ln -s /Applications "$work/root/Applications"
if ! hdiutil create -verbose -volname "$volume_name" -fs HFS+ -srcfolder "$work/root" \
    -format UDZO "$work/$image" > "$work/create.log" 2>&1; then
    # Sandboxed shells may be unable to start the disk attachment service.
    # Build HFS+ in a file and compress it without mounting a temporary volume.
    if ! grep -Fq 'Cannot start hdiejectd because app is sandboxed' "$work/create.log"; then
        cat "$work/create.log" >&2
        fail 'hdiutil create failed'
    fi
    printf 'Disk attachment unavailable. Using hdiutil makehybrid and convert.\n' >&2
    hdiutil makehybrid -hfs -hfs-volume-name "$volume_name" -o "$work/source.dmg" "$work/root"
    hdiutil convert "$work/source.dmg" -format UDZO -o "$work/$image"
fi
hdiutil verify "$work/$image"
# Hash by basename so the checksum works in any download directory.
(cd "$work" && shasum -a 256 "$image" > "$image.sha256")
for file in "$image" "$image.sha256"; do
    mv -n "$work/$file" .
    [[ ! -e $work/$file ]] || fail "output already exists: $file"
done
printf 'Created %s/%s and %s/%s.sha256\n' "$PWD" "$image" "$PWD" "$image"
