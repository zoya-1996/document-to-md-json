#!/bin/sh
# A prepared skill or user environment can serve multiple workspaces.
set -eu
skill_scripts=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
user_data=${XDG_DATA_HOME:-${HOME:+$HOME/.local/share}}
# Table detection needs PyMuPDF's own dependencies. An install without them
# imports cleanly and then drops every table, so probe the feature itself.
usable() {
    "$1" -B -c 'import pymupdf
pymupdf.open().new_page().find_tables().tables' >/dev/null 2>&1
}
checked='|'
for candidate in "${PDF_PYTHON:-}" "${VIRTUAL_ENV:+$VIRTUAL_ENV/bin/python}" \
    "${skill_scripts%/*}/.venv-pdf/bin/python" "${user_data:+$user_data/document-to-md-json/venv/bin/python}" \
    "${user_data:+$user_data/parse-pdf-to-md-json/venv/bin/python}" \
    "$PWD/.venv-pdf/bin/python" "$PWD/.venv/bin/python" python3; do
    [ -n "$candidate" ] || continue
    runtime=$(command -v "$candidate") || continue
    case "$checked" in *"|$runtime|"*) continue ;; esac
    checked="$checked$runtime|"
    if usable "$runtime"; then
        exec "$runtime" -B "$skill_scripts/convert_native.py" "$@"
    fi
done
# First use: prepare one private environment and reuse it from every workspace.
if [ "${PDF_NO_BOOTSTRAP:-}" != 1 ]; then
    for venv in "${user_data:+$user_data/document-to-md-json/venv}" "$PWD/.venv-pdf"; do
        [ -n "$venv" ] || continue
        mkdir -p "$(dirname -- "$venv")" 2>/dev/null || continue
        echo "首次运行：正在把 PyMuPDF 安装到 ${venv}（只需一次，约一两分钟）" >&2
        if command -v uv >/dev/null 2>&1; then
            { uv venv -q --allow-existing "$venv" && uv pip install -q --python "$venv/bin/python" pymupdf; } >&2 2>&1 || true
        else
            { python3 -m venv "$venv" && "$venv/bin/python" -m pip install -q pymupdf; } >&2 2>&1 || true
        fi
        if [ -x "$venv/bin/python" ] && usable "$venv/bin/python"; then
            exec "$venv/bin/python" -B "$skill_scripts/convert_native.py" "$@"
        fi
    done
fi
echo '未找到可用的 PyMuPDF，自动安装也未成功（可能没有网络或目录不可写）。可设置 PDF_PYTHON 指向已有环境，或手动安装一次：' >&2
echo 'v="${XDG_DATA_HOME:-$HOME/.local/share}/document-to-md-json/venv"; python3 -m venv "$v" && "$v/bin/python" -m pip install pymupdf' >&2
exit 2
