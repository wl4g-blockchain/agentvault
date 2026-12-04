import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class DirtyArtifactsCleanupTest(unittest.TestCase):
    SCRIPT = (
        Path(__file__).resolve().parents[3]
        / ".github/scripts/cleanup-ghcr-dirty-images.sh"
    )
    PACKAGES = ("agentvault", "agentvault-web", "agentvault-charts")

    def run_cleanup(
        self, versions, *, merged=True, owner_type="User", failure="", pr="14"
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state.json"
            calls = root / "calls.jsonl"
            state.write_text(
                json.dumps(
                    {
                        "versions": versions,
                        "merged": merged,
                        "owner_type": owner_type,
                        "failure": failure,
                    }
                )
            )
            gh = root / "gh"
            gh.write_text(
                """#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
s = json.loads(Path(os.environ['TEST_STATE']).read_text())
args = sys.argv[1:]
with Path(os.environ['TEST_CALLS']).open('a') as log:
    log.write(json.dumps(args) + '\\n')
endpoint = next(a for a in args if a.startswith('/'))
if s['failure'] and s['failure'] in endpoint:
    sys.exit(1)
if '--method' in args:
    sys.exit(0)
if '/pulls/' in endpoint:
    value = {'merged': s['merged']}
elif endpoint.startswith('/users/') and '/packages/' not in endpoint:
    value = {'type': s['owner_type']}
else:
    value = s['versions']
if '--jq' in args:
    sys.exit(subprocess.run(['jq', '-r', args[args.index('--jq')+1]], input=json.dumps(value), text=True).returncode)
print(json.dumps(value))
"""
            )
            gh.chmod(0o755)
            result = subprocess.run(
                [
                    "bash",
                    str(self.SCRIPT),
                    "wl4g-blockchain/agentvault",
                    pr,
                    "wl4g",
                    *self.PACKAGES,
                ],
                env={
                    **os.environ,
                    "PATH": f"{root}:{os.environ['PATH']}",
                    "TEST_STATE": str(state),
                    "TEST_CALLS": str(calls),
                },
                text=True,
                capture_output=True,
                timeout=15,
            )
            history = (
                [json.loads(line) for line in calls.read_text().splitlines()]
                if calls.exists()
                else []
            )
            return result, history

    @staticmethod
    def version(identifier, *tags):
        return {"id": identifier, "metadata": {"container": {"tags": tags}}}

    def deleted(self, history):
        return [
            next(a for a in args if a.startswith("/"))
            for args in history
            if "DELETE" in args
        ]

    def test_all_commit_versions_including_force_pushes_and_chart_pages_are_deleted(
        self,
    ):
        versions = [
            [
                self.version(1, "dirty-pr14-1234abcd"),
                self.version(2, "dirty-pr14-abcdef12"),
            ],
            [
                self.version(3, "0.1.0-dirty.pr14.g1234abcd"),
                self.version(4, "0.2.0-dirty.pr14.gabcdef12"),
            ],
        ]
        result, history = self.run_cleanup(versions)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.deleted(history)), 12)
        for package in self.PACKAGES:
            for identifier in range(1, 5):
                self.assertIn(
                    f"/users/wl4g/packages/container/{package}/versions/{identifier}",
                    self.deleted(history),
                )
        listings = [args for args in history if "--paginate" in args]
        self.assertEqual(len(listings), 3)
        self.assertTrue(all("--slurp" in args for args in listings))
        self.assertFalse(
            any("/commits" in a or "/timeline" in a for args in history for a in args)
        )

    def test_official_other_pr_and_untagged_platform_manifests_are_retained(self):
        versions = [
            [
                self.version(1, "3.0.2", "latest"),
                self.version(2),
                self.version(3, "dirty-pr140-1234abcd"),
                self.version(4, "0.1.0-dirty.pr140.g1234abcd"),
                self.version(5, "dirty-pr15-1234abcd"),
                self.version(6, "dirty-1234abcd"),
            ]
        ]
        result, history = self.run_cleanup(versions)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.deleted(history), [])

    def test_shared_official_tag_is_never_deleted_and_fails_cleanup(self):
        for shared_tag in ("latest", "3.0.2", "dirty-pr15-1234abcd"):
            with self.subTest(shared_tag=shared_tag):
                result, history = self.run_cleanup(
                    [[self.version(1, "dirty-pr14-1234abcd", shared_tag)]]
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.deleted(history), [])
                self.assertIn("Refusing to delete", result.stdout)

    def test_unmerged_or_invalid_pr_cannot_delete_packages(self):
        for arguments in ({"merged": False}, {"pr": "0"}, {"pr": "14/versions"}):
            with self.subTest(arguments=arguments):
                result, history = self.run_cleanup(
                    [[self.version(1, "dirty-pr14-1234abcd")]], **arguments
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.deleted(history), [])

    def test_list_and_delete_errors_propagate(self):
        for endpoint in ("/versions?", "/versions/1"):
            with self.subTest(endpoint=endpoint):
                result, _ = self.run_cleanup(
                    [[self.version(1, "dirty-pr14-1234abcd")]], failure=endpoint
                )
                self.assertNotEqual(result.returncode, 0)

    def test_organization_scope_and_idempotent_empty_cleanup(self):
        result, history = self.run_cleanup(
            [[self.version(1, "dirty-pr14-1234abcd")]], owner_type="Organization"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(
            all(
                endpoint.startswith("/orgs/wl4g/") for endpoint in self.deleted(history)
            )
        )
        result, history = self.run_cleanup([[]])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.deleted(history), [])
