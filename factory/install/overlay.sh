#!/usr/bin/env bash
# Copy the checked-out Rotisserie factory runtime into an adopter checkout.
#
# Usage: overlay.sh [adopter-dir]
#
# The copied paths are untracked and listed in the adopter's .git/info/exclude,
# so `git add -A` in a worker never commits them. Adopter state and config
# (.github/factory-*.json, .rotisserie/config.toml) stay tracked in the adopter.
set -Eeuo pipefail

factory_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
adopter="$(cd "${1:-.}" && pwd)"
paths_file="$factory_root/install/overlay-paths.txt"

[[ -d "$adopter/.git" ]] || { echo "overlay: $adopter is not a git checkout" >&2; exit 1; }
[[ -f "$paths_file" ]] || { echo "overlay: missing $paths_file" >&2; exit 1; }

exclude_file="$(git -C "$adopter" rev-parse --git-path info/exclude)"
[[ "$exclude_file" = /* ]] || exclude_file="$adopter/$exclude_file"
# Ownership record for module-directory paths shipped by previous installs,
# kept beside the exclude file: invisible to git and destroyed with the
# checkout, so a missing record simply skips pruning (never deletes).
info_dir="$(git -C "$adopter" rev-parse --git-path info)"
[[ "$info_dir" = /* ]] || info_dir="$adopter/$info_dir"
modules_manifest="$info_dir/overlay-modules.txt"

native_script='scripts/_rotisserie_native.abi3.so'
if git -C "$adopter" ls-files --error-unmatch -- "$native_script" >/dev/null 2>&1; then
  printf 'overlay: adopter already tracks %s\n' "$native_script" >&2
  exit 1
fi

# The .github/scripts/ entry expands by walking that directory at install
# time, so adding a script there needs no registry edit. Expansion is
# fail-loud: a missing directory aborts, and any file whose shape is not a
# shipped script (unknown extension, path deeper than one module directory)
# aborts naming it, so new stray files cannot ship unnoticed. Entry scripts
# may keep their function areas in one module directory beside them
# (for example free-model-factory-worker-primitives/*.sh); those files ship
# like flat scripts. The test_* files below shipped historically and keep
# shipping; all other test files stay out.
expanded_paths() {
  local scripts_dir="$factory_root/.github/scripts"
  if [[ ! -d "$scripts_dir" ]]; then
    echo "overlay: missing scripts directory: $scripts_dir" >&2
    return 1
  fi
  local rejected=()
  while IFS= read -r entry; do
    if [[ "$entry" == ".github/scripts/" ]]; then
      local found
      while IFS= read -r found; do
        # Module directories ship through their files; only a directory
        # nested inside one is an unexpected shape.
        if [[ -d "$scripts_dir/$found" ]]; then
          case "$found" in
            */*) rejected+=(".github/scripts/$found") ;;
          esac
          continue
        fi
        local base="${found##*/}"
        case "$base" in
          test_*.py|*.test.cjs)
            case "$base" in
              test_classify_fixed_model_run.py|test_classify_fixed_model_run_provider.py|test_factory_merge_linkage.py|test_factory_post_merge_closure_acceptance.py|test_factory_post_merge_closure_dependencies.py|test_factory_post_merge_closure_person_reopen.py|test_factory_post_merge_closure_policy.py|test_factory_post_merge_closure_reopen.py|test_factory_post_merge_closure_sweep.py) ;;
              *) continue ;;
            esac
            ;;
        esac
        case "$found" in
          */*/*) rejected+=(".github/scripts/$found") ;;
          factory-staging-manifest.txt) printf '.github/scripts/%s\n' "$found" ;;
          *.py|*.sh|*.cjs|*.mjs) printf '.github/scripts/%s\n' "$found" ;;
          *) rejected+=(".github/scripts/$found") ;;
        esac
      done < <(cd "$scripts_dir" && find . -mindepth 1 -not -path './__pycache__*' -print | sed 's|^\./||' | sort)
    else
      printf '%s\n' "$entry"
    fi
  done < "$paths_file"
  if ((${#rejected[@]})); then
    echo "overlay: refusing to ship unexpected files under .github/scripts/:" >&2
    printf '  %s\n' "${rejected[@]}" >&2
    return 1
  fi
}

expanded_file="$(mktemp)"
trap 'rm -f "$expanded_file"' EXIT
expanded_paths > "$expanded_file"

# The copy loop revisits only paths the current source ships, so a module
# retired upstream would stay active in repeat installs. Reconcile the
# module paths recorded by the last successful install: prune those the
# current source no longer ships, and refuse (tracked-file guard) any the
# adopter has since taken into git. Files the installer never owned are
# not in the record and are never touched.
current_modules="$(grep -E '^\.github/scripts/[^/]+/[^/]+\.(py|sh|cjs|mjs)$' "$expanded_file" || true)"
conflicts=()
prune_modules=()
previous_modules=""
if [[ -f "$modules_manifest" ]]; then
  previous_modules="$(cat "$modules_manifest")"
  while IFS= read -r previous; do
    [[ -n "$previous" ]] || continue
    [[ "$previous" =~ ^\.github/scripts/[^/]+/[^/]+\.(py|sh|cjs|mjs)$ ]] || continue
    if printf '%s\n' "$current_modules" | grep -qxF "$previous"; then
      continue
    fi
    if git -C "$adopter" ls-files --error-unmatch -- "$previous" >/dev/null 2>&1; then
      conflicts+=("$previous")
    else
      prune_modules+=("$previous")
    fi
  done < "$modules_manifest"
fi
# Preflight every tracked-path conflict (copy targets and recorded
# retirements the adopter now tracks) before copying or deleting
# anything. A refusal here leaves the destination checkout untouched:
# no copies, no prunes, no record change. A tracked copy means the
# adopter still carries the pre-cutover factory; overwriting it would
# put Rotisserie code into the adopter's diff.
while IFS= read -r path; do
  [[ -n "$path" && "$path" != \#* ]] || continue
  relative="${path%/}"
  if git -C "$adopter" ls-files --error-unmatch -- "$relative" >/dev/null 2>&1; then
    conflicts+=("$relative")
  fi
done < "$expanded_file"
if ((${#conflicts[@]})); then
  printf 'overlay: adopter still tracks factory paths; remove them first:\n' >&2
  printf '  %s\n' "${conflicts[@]}" >&2
  exit 1
fi

# Exclude writes begin only now, past the refusal gate: a refused install
# (including a first install) must not change .git/info/exclude at all.
mkdir -p "$(dirname "$exclude_file")"
marker='# rotisserie factory overlay'
grep -qxF "$marker" "$exclude_file" 2>/dev/null || printf '\n%s\n' "$marker" >> "$exclude_file"
grep -qxF '/.rotisserie/runtime/' "$exclude_file" || printf '%s\n' '/.rotisserie/runtime/' >> "$exclude_file"

# Stage the module record for this install beside the published one. It
# is published (atomic rename) only after the native build and the final
# checkout verification pass below, so any failure leaves the previous
# successful record byte-identical for the next reconciliation.
mkdir -p "$info_dir"
staged_manifest="$(mktemp "$info_dir/.overlay-modules.XXXXXX")"
trap 'rm -f "$expanded_file" "$staged_manifest"' EXIT
printf '%s\n' "$current_modules" > "$staged_manifest"

while IFS= read -r path; do
  [[ -n "$path" && "$path" != \#* ]] || continue
  relative="${path%/}"
  mkdir -p "$adopter/$(dirname "$relative")"
  rm -rf "${adopter:?}/$relative"
  cp -R "$factory_root/$relative" "$adopter/$relative"
  grep -qxF "/$relative" "$exclude_file" || printf '/%s\n' "$relative" >> "$exclude_file"
done < "$expanded_file"
rm -f "$expanded_file"

if ((${#prune_modules[@]})); then
  for relative in "${prune_modules[@]}"; do
    rm -f "${adopter:?}/$relative"
    rmdir --ignore-fail-on-non-empty "$(dirname "${adopter:?}/$relative")" 2>/dev/null || true
  done
fi

# A module copied by an install that then failed verification is on disk
# but unrecorded, so the manifest above cannot retire it. Prune untracked
# leftovers in module directories the overlay owns (stems shipped now or
# recorded by a previous install) that the current source no longer
# ships. Directories the overlay does not own are never scanned, tracked
# files (adopter-owned) survive, and files copied by this install are in
# current_modules and are skipped.
owned_stems="$(printf '%s\n%s\n' "$current_modules" "$previous_modules" | sed -n 's|^\.github/scripts/\([^/]*\)/.*|\1|p' | sort -u)"
if [[ -d "$adopter/.github/scripts" ]]; then
  while IFS= read -r leftover; do
    relative=".github/scripts/$leftover"
    [[ "$relative" =~ ^\.github/scripts/[^/]+/[^/]+\.(py|sh|cjs|mjs)$ ]] || continue
    printf '%s\n' "$owned_stems" | grep -qxF "${leftover%%/*}" || continue
    if printf '%s\n' "$current_modules" | grep -qxF "$relative"; then
      continue
    fi
    if printf '%s\n' "$previous_modules" | grep -qxF "$relative"; then
      continue
    fi
    if git -C "$adopter" ls-files --error-unmatch -- "$relative" >/dev/null 2>&1; then
      continue
    fi
    rm -f "${adopter:?}/$relative"
    rmdir --ignore-fail-on-non-empty "$(dirname "${adopter:?}/$relative")" 2>/dev/null || true
  done < <(cd "$adopter/.github/scripts" && find . -mindepth 2 -maxdepth 2 -type f -print | sed 's|^\./||')
fi

# The shared eligibility module imports this binary beside the overlaid script.
python3 "$factory_root/native/build_extension.py" "$adopter/scripts"
grep -qxF "/$native_script" "$exclude_file" || printf '/%s\n' "$native_script" >> "$exclude_file"

if [[ -n "${GITHUB_ENV:-}" ]]; then
  {
    printf 'ROTISSERIE_FACTORY_ROOT=%s\n' "$factory_root"
    printf 'ROTISSERIE_CONFIG=%s\n' "$adopter/.rotisserie/config.toml"
  } >> "$GITHUB_ENV"
fi

if [[ -n "$(git -C "$adopter" status --porcelain --untracked-files=all -- .github scripts docs prompts .opencode .agents)" ]]; then
  echo "overlay: copied files are visible to git; check .git/info/exclude" >&2
  git -C "$adopter" status --porcelain --untracked-files=all -- .github scripts docs prompts .opencode .agents >&2
  exit 1
fi

# Publish the staged record atomically, now that the build and the final
# checkout verification have passed.
mv "$staged_manifest" "$modules_manifest"
echo "overlay: installed Rotisserie factory runtime from $factory_root into $adopter"
