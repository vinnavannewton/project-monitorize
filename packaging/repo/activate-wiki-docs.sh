#!/usr/bin/env bash
# Stage ready-to-publish repo.vinnavan.com GitHub Wiki pages into a local wiki clone.
# Does NOT commit or push automatically — review `git diff` first.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
STAGED_DIR="${SCRIPT_DIR}/staged-wiki"

if [[ $# -ne 1 ]]; then
    echo "Usage: $0 /path/to/project-monitorize.wiki" >&2
    exit 2
fi

WIKI_DIR="$1"
if [[ ! -d "${WIKI_DIR}/.git" ]]; then
    echo "error: ${WIKI_DIR} does not look like a git clone of project-monitorize.wiki" >&2
    exit 1
fi

for src in "${STAGED_DIR}"/*.md; do
    name="$(basename "${src}")"
    cp -f "${src}" "${WIKI_DIR}/${name}"
    echo "Staged: ${WIKI_DIR}/${name}"
done

echo ""
echo "Review changes in ${WIKI_DIR}:"
git -C "${WIKI_DIR}" status -sb
echo ""
echo "When satisfied, commit and push:"
echo "  cd \"${WIKI_DIR}\""
echo "  git diff"
echo "  git add -A"
echo "  git commit -m \"Add repo.vinnavan.com native and Flatpak installation guides\""
echo "  git push origin master"
