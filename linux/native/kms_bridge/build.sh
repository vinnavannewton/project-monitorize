#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SRC="${SCRIPT_DIR}/monitorize-kms-bridge.c"
REQUIRE_STATIC=0
OUT=""

while (( $# > 0 )); do
    case "$1" in
        --require-static) REQUIRE_STATIC=1; shift ;;
        *) OUT="$1"; shift ;;
    esac
done
OUT="${OUT:-${SCRIPT_DIR}/monitorize-kms-bridge}"

mkdir -p "$(dirname -- "${OUT}")"

CFLAGS=(-std=c11 -O2 -Wall -Wextra -Werror)

if command -v musl-gcc >/dev/null 2>&1; then
    musl-gcc "${CFLAGS[@]}" -static "${SRC}" -o "${OUT}"
elif [[ "${REQUIRE_STATIC}" -eq 1 ]]; then
    if ! "${CC:-cc}" "${CFLAGS[@]}" -static "${SRC}" -o "${OUT}"; then
        echo "error: static linking of monitorize-kms-bridge failed (musl-gcc or libc.a required)" >&2
        exit 1
    fi
elif "${CC:-cc}" "${CFLAGS[@]}" -static "${SRC}" -o "${OUT}" 2>/dev/null; then
    :
else
    "${CC:-cc}" "${CFLAGS[@]}" "${SRC}" -o "${OUT}"
fi

chmod 0755 "${OUT}"
