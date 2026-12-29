#!/usr/bin/env bash
# Publish the files GitHub built for a release to PyPI, then test the published package.
# Never build locally for PyPI: 1.12.0 and 1.12.1 were, and shipped without the dashboard.
# Usage: scripts/publish_release.sh 1.12.2
set -euo pipefail
version="${1:?Usage: scripts/publish_release.sh VERSION}"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "VERSION must look like 1.12.2" >&2; exit 2; }
repo="sasivardhini/fereld"
here="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
files=("fereld-$version-py3-none-any.whl" "fereld-$version.tar.gz")

gh release download "v$version" --repo "$repo" --dir "$work"
(cd "$work" && shasum -a 256 -c SHA256SUMS)
for file in "${files[@]}"; do
    gh attestation verify "$work/$file" --repo "$repo" --source-ref "refs/tags/v$version" >/dev/null
    echo "$file: built by GitHub from v$version"
done
python3 "$here/check_wheel.py" "$work/${files[0]}"

(cd "$work" && uvx twine upload --non-interactive --disable-progress-bar "${files[@]}")

echo "Waiting for PyPI to serve $version"
for _ in $(seq 60); do
    curl -fsS "https://pypi.org/simple/fereld/" | grep -q "fereld-$version-py3" && break
    sleep 5
done
gh workflow run verify-published.yml --repo "$repo" -f version="$version"
echo "Started the published package check: gh run list -R $repo -w verify-published.yml"
