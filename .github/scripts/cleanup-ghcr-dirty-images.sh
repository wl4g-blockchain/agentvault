#!/usr/bin/env bash

# Delete dirty package versions belonging to merged PRs; retain the
# untagged platform manifests referenced by promoted multi-architecture indexes.
set -euo pipefail

if [[ $# -lt 4 ]]; then
  echo "usage: $0 <owner/repository> <pull-request> <package-owner> <package>..." >&2
  exit 1
fi

repository=$1
pull_request=$2
package_owner=$3
shift 3
packages=("$@")

[[ "${pull_request}" =~ ^[1-9][0-9]*$ ]]
pull=$(gh api "/repos/${repository}/pulls/${pull_request}")
jq -e '.merged == true' <<< "${pull}" >/dev/null
owner_type=$(gh api "/users/${package_owner}" --jq .type)
case "${owner_type}" in
  Organization) package_scope=orgs ;;
  User) package_scope=users ;;
  *) echo "Unknown package owner type: ${owner_type}" >&2; exit 1 ;;
esac

temporary_directory=$(mktemp -d)
trap 'rm -rf -- "${temporary_directory}"' EXIT
printf 'true\n' > "${temporary_directory}/pr-${pull_request}"

deleted=0
failed=0
for package in "${packages[@]}"; do
  encoded_package=$(jq -rn --arg name "${package}" '$name | @uri')
  endpoint="/${package_scope}/${package_owner}/packages/container/${encoded_package}/versions"
  if ! gh api --paginate --slurp "${endpoint}?per_page=100" > "${temporary_directory}/versions.json"; then
    failed=$((failed + 1))
    continue
  fi
  : > "${temporary_directory}/history-tags.txt"
  if [[ "${CLEANUP_MERGED_HISTORY:-false}" == true ]]; then
    jq -r '[.[][] | .metadata.container.tags[]? | select(
      test("^dirty-pr[1-9][0-9]*-[0-9a-f]{8}$") or
      test("^[0-9]+\\.[0-9]+\\.[0-9]+-dirty\\.pr[1-9][0-9]*\\.g[0-9a-f]{8}$") or
      test("^dirty-[0-9a-f]{8}$"))] | unique[]' \
      "${temporary_directory}/versions.json" > "${temporary_directory}/candidate-tags.txt"
    while IFS= read -r tag; do
      if [[ "${tag}" =~ ^dirty-pr([1-9][0-9]*)-[0-9a-f]{8}$ ||
            "${tag}" =~ ^[0-9]+\.[0-9]+\.[0-9]+-dirty\.pr([1-9][0-9]*)\.g[0-9a-f]{8}$ ]]; then
        merged_file="${temporary_directory}/pr-${BASH_REMATCH[1]}"
        lookup="/repos/${repository}/pulls/${BASH_REMATCH[1]}"
        expression='.merged == true'
      else
        merged_file="${temporary_directory}/commit-${tag#dirty-}"
        lookup="/repos/${repository}/commits/${tag#dirty-}/pulls?per_page=100"
        expression='any(.[]; .merged_at != null)'
      fi
      if [[ ! -f "${merged_file}" ]] && ! gh api "${lookup}" --jq "${expression}" > "${merged_file}"; then
        echo "::error::Could not confirm merged ownership for ${tag}"
        failed=$((failed + 1))
        continue
      fi
      if [[ "$(cat "${merged_file}")" == true ]]; then
        printf '%s\n' "${tag}" >> "${temporary_directory}/history-tags.txt"
      fi
    done < "${temporary_directory}/candidate-tags.txt"
  fi
  jq -Rs 'split("\n") | map(select(length > 0))' "${temporary_directory}/history-tags.txt" \
    > "${temporary_directory}/history-tags.json"
  jq -r --arg pr "${pull_request}" --slurpfile history "${temporary_directory}/history-tags.json" '
    def belongs:
      . as $tag |
      test("^dirty-pr" + $pr + "-[0-9a-f]{8}$") or
      test("^[0-9]+\\.[0-9]+\\.[0-9]+-dirty\\.pr" + $pr + "\\.g[0-9a-f]{8}$") or
      ($history[0] | index($tag) != null);
    .[][] | (.metadata.container.tags // []) as $tags
    | select(any($tags[]; belongs))
    | [(.id | tostring), ($tags | join(",")), (all($tags[]; belongs) | tostring)] | @tsv
  ' "${temporary_directory}/versions.json" > "${temporary_directory}/targets.tsv"
  while IFS=$'\t' read -r version_id tags safe_to_delete; do
    if [[ "${safe_to_delete}" != true ]]; then
      echo "::error::Refusing to delete ${package} version ${version_id}: shared tags ${tags}"
      failed=$((failed + 1))
    elif gh api --method DELETE "${endpoint}/${version_id}" >/dev/null; then
      echo "Deleted ghcr.io/${package_owner}/${package}:${tags}"
      deleted=$((deleted + 1))
    else
      failed=$((failed + 1))
    fi
  done < "${temporary_directory}/targets.tsv"
done

echo "Dirty artifact cleanup: ${deleted} version(s) deleted, ${failed} failure(s)."
test "${failed}" -eq 0
