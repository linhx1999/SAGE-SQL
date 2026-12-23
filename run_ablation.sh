#!/usr/bin/env bash
set -euo pipefail

variant="${1:?supply an ablation name from the README}"
shift
case "$variant" in
    neither)                flags=(--disable_pcsl --disable_guard) ;;
    pcsl_only)              flags=(--disable_guard) ;;
    guard_only)             flags=(--guard_only) ;;
    pcsl_guard)             flags=(--enable_guard) ;;
    full_schema)            flags=(--without_selector) ;;
    refiner_1|refiner_2|refiner_3)
        flags=(--enable_guard --refiner_max_attempts "${variant#refiner_}") ;;
    rewrite_mixed_nulls)    flags=(--disable_mixed_null_retention) ;;
    no_progressive_repair)  flags=(--disable_progressive_repair) ;;
    no_aggregate_probe)     flags=(--disable_aggregate_probe) ;;
    *) echo "Unknown ablation: $variant" >&2; exit 2 ;;
esac

case "${DATASET:-bird_dev}" in
    bird_dev)                launcher=run_exp_main_bird_dev.sh ;;
    bird_minidev)
        launcher=run_exp_main_bird_dev.sh
        export DATA_ROOT="${DATA_ROOT:-../datasets/bird/MINIDEV}" ;;
    spider_dev|spider_test)  launcher=run_exp_main_spider_dev.sh ;;
    *) echo "Unknown dataset: $DATASET" >&2; exit 2 ;;
esac

export RUN_TAG="${RUN_TAG:-${variant}_temp${TEMPERATURE:-0}_${RUN_ID:-run01}}"
exec bash "$(dirname "${BASH_SOURCE[0]}")/$launcher" "${flags[@]}" "$@"
