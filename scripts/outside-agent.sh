#!/usr/bin/env bash
unset CDPATH
src="$0"
hops=0
while [ -L "$src" ]; do
  hops=$((hops + 1))
  if [ "$hops" -gt 40 ]; then
    echo "[outside-agent] too many symlink levels: $0" >&2
    exit 2
  fi
  dir="$(cd -P -- "$(dirname -- "$src")" && pwd)" || exit 2
  target="$(readlink -- "$src")" || exit 2
  case "$target" in
    /*) src="$target" ;;
    *)  src="$dir/$target" ;;
  esac
done
dir="$(cd -P -- "$(dirname -- "$src")" && pwd)" || exit 2
exec python3 "$dir/outside_agent.py" "$@"
