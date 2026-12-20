#!/usr/bin/env bash
# Delivery ledger storage — split from opencode-factory-heartbeat.sh (sourced by the entry loader; do not run directly).
# New functions for this area belong in a new file in this directory.


ledger_init() {
  if [[ ! -f "$LEDGER" ]]; then
    printf 'issue\tbranch\thead\tattempts\tprogress_heads\tlast_progress_at\tpr_number\tstate\n' > "$LEDGER"
  fi
}

ledger_has_header() {
  head -1 "$LEDGER" 2>/dev/null | grep -q '^issue'
}

# Ledger helpers — field indices (1-based for awk)
# 1=issue 2=branch 3=head 4=attempts 5=progress_heads 6=last_progress_at 7=pr_number 8=state
ledger_get() {
  local issue="$1"
  awk -F'\t' -v issue="$issue" 'NR>1 && $1==issue' "$LEDGER"
}

ledger_get_field() {
  local issue="$1" field="$2"
  ledger_get "$issue" | awk -F'\t' -v f="$field" '{print $f}'
}

ledger_update() {
  local issue="$1" field="$2" value="$3"
  local tmp="$LEDGER.tmp"
  awk -F'\t' -v issue="$issue" -v field="$field" -v value="$value" '
    BEGIN {OFS="\t"}
    NR==1 {print; next}
    $1==issue {$(field)=value}
    {print}
  ' "$LEDGER" > "$tmp"
  mv "$tmp" "$LEDGER"
}

ledger_append() {
  local issue="$1" branch="$2" head="$3"
  printf '%s\t%s\t%s\t0\t\t\t\tclaiming\n' "$issue" "$branch" "$head" >> "$LEDGER"
}

ledger_release() {
  local issue="$1"
  local tmp="$LEDGER.tmp"
  awk -F'\t' -v issue="$issue" '$1!=issue || NR==1' "$LEDGER" > "$tmp"
  mv "$tmp" "$LEDGER"
}

ledger_list_active() {
  awk -F'\t' 'NR>1 && $8!="released" && $8!="merged"' "$LEDGER"
}
