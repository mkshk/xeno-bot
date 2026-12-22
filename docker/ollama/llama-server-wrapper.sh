#!/bin/sh
# Wraps Ollama's llama-server runner to force a fast model-load mode.
#
# Under WSL2 the default mmap load pages the GGUF in through page faults and
# uploads pageable memory to the GPU at ~0.3 GB/s, so a 5-6 GB model took
# 60-130 s to load. Direct I/O (dio) reads the SSD straight into pinned staging
# buffers: the same model loads in ~4-8 s. Ollama itself sometimes passes
# "--load-mode none" (when it thinks host RAM is tight), which is just as slow
# and would override the LLAMA_ARG_LOAD_MODE env var, so the flag is rewritten
# here. dio never maps the file, so it also respects that low-RAM intent.
#
# XENO_LOAD_MODE=passthrough disables the rewrite.
mode="${XENO_LOAD_MODE:-dio}"
real="$(dirname "$0")/llama-server.real"
[ "$mode" = passthrough ] && exec "$real" "$@"

n=$#
seen=0
skip=0
i=0
for arg in "$@"; do
    i=$((i + 1))
    if [ "$skip" = 1 ]; then
        skip=0
        set -- "$@" "$mode"
    else
        case "$arg" in
            --load-mode|-lm) seen=1; skip=1; set -- "$@" "$arg" ;;
            --load-mode=*) seen=1; set -- "$@" "--load-mode=$mode" ;;
            --no-mmap|--mmap) ;;
            *) set -- "$@" "$arg" ;;
        esac
    fi
done
shift "$n"
# Only model loads get the flag; discovery/--list-devices/--version calls pass through untouched.
if [ "$seen" = 0 ]; then
    case " $* " in
        *" --model "*|*" -m "*) set -- "$@" --load-mode "$mode" ;;
    esac
fi
exec "$real" "$@"
