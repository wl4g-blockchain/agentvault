import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest

import yaml


class ArtifactWorkflowsTest(unittest.TestCase):
    ROOT = Path(__file__).resolve().parents[3]
    HEAD = "1234abcd" + "0" * 32

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.output = self.directory / "output"
        self.calls = self.directory / "calls.jsonl"
        self.state = self.directory / "state.json"
        self.ci = yaml.safe_load((self.ROOT / ".github/workflows/ci.yml").read_text())
        self.release = yaml.safe_load(
            (self.ROOT / ".github/workflows/release.yml").read_text()
        )
        chart = self.directory / "deploy/helm/agentvault"
        chart.mkdir(parents=True)
        (chart / "Chart.yaml").write_text("version: 0.1.0\n")
        self.configuration = {
            "head": self.HEAD,
            "head_tag": "",
            "latest_tag": "v3.0.1",
            "merge_tree": "same-tree",
            "head_tree": "same-tree",
            "runs": [
                {
                    "id": 100,
                    "run_number": 2,
                    "status": "completed",
                    "conclusion": "success",
                    "pull_requests": [{"number": 14}],
                }
            ],
        }
        self.environment = {
            **os.environ,
            "PATH": f"{self.directory}:{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(self.output),
            "PR_NUMBER": "14",
            "HEAD_SHA": self.HEAD,
            "GITHUB_REPOSITORY": "wl4g-blockchain/agentvault",
            "RUNNER_TEMP": str(self.directory),
            "TEST_STATE": str(self.state),
            "TEST_CALLS": str(self.calls),
        }
        self.stub(
            "git",
            """
if args[0] == 'tag':
    print(s['head_tag'] if '--points-at' in args else s['latest_tag'])
elif args[0] == 'rev-parse':
    print({'FETCH_HEAD': s['head'], 'HEAD^{tree}': s['merge_tree'], 'FETCH_HEAD^{tree}': s['head_tree']}[args[1]])
""",
        )
        self.stub(
            "gh",
            """
value = json.dumps({'workflow_runs': s['runs']})
sys.exit(subprocess.run(['jq', '-r', args[args.index('--jq') + 1]], input=value, text=True).returncode)
""",
        )

    def stub(self, name, body):
        path = self.directory / name
        path.write_text(
            """#!/usr/bin/env python3
import copy, json, os, subprocess, sys
from pathlib import Path
state = Path(os.environ['TEST_STATE'])
s = json.loads(state.read_text())
args = sys.argv[1:]
with Path(os.environ['TEST_CALLS']).open('a') as log:
    log.write(json.dumps([Path(sys.argv[0]).name, *args]) + '\\n')
"""
            + body
        )
        path.chmod(0o755)

    def run_step(self, workflow, job, name, **environment):
        step = next(
            item for item in workflow["jobs"][job]["steps"] if item.get("name") == name
        )
        self.state.write_text(json.dumps(self.configuration))
        self.output.write_text("")
        result = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", step["run"]],
            cwd=self.directory,
            env={**self.environment, **environment},
            capture_output=True,
            text=True,
            timeout=15,
        )
        outputs = dict(
            line.split("=", 1) for line in self.output.read_text().splitlines()
        )
        return result, outputs

    def test_pr_updates_cancel_previous_runs_and_reuse_published_images(self):
        events = self.ci.get("on", self.ci.get(True))["pull_request"]
        self.assertEqual(events["types"], ["opened", "synchronize", "reopened"])
        self.assertTrue(self.ci["concurrency"]["cancel-in-progress"])
        self.assertIn("pull_request.number", self.ci["concurrency"]["group"])
        jobs = self.ci["jobs"]
        self.assertNotIn("needs", jobs["build-and-test"])
        self.assertEqual(
            jobs["publish-dirty"]["needs"], ["build-and-test", "build-arm64"]
        )
        for backend in ("docker", "kubernetes"):
            job = jobs[f"e2e-{backend}"]
            self.assertEqual(job["needs"], "publish-dirty")
            self.assertEqual(job["env"]["E2E_RUNNER_PREBUILT_AGENTVAULT"], "1")
            self.assertEqual(job["env"]["E2E_RUNNER_PREBUILT_WEB"], "1")
            self.assertIn(
                "needs.publish-dirty.outputs.dirty_tag",
                job["env"]["E2E_AGENTVAULT_IMAGE"],
            )

    def test_chart_push_uses_the_same_org_as_the_images(self):
        self.stub("helm", "pass\n")
        result, _ = self.run_step(
            self.ci,
            "build-and-test",
            "Package dirty Helm chart",
            CHART_VERSION="0.1.0-dirty.pr14.g1234abcd",
            DIRTY_TAG="dirty-pr14-1234abcd",
            GH_TOKEN="unit-test-only",
            GITHUB_ACTOR="github-actions[bot]",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        pushes = [args for args in calls if args[:2] == ["helm", "push"]]
        self.assertEqual(
            pushes,
            [
                [
                    "helm",
                    "push",
                    "dist/agentvault-charts-0.1.0-dirty.pr14.g1234abcd.tgz",
                    "oci://ghcr.io/wl4g-blockchain",
                ]
            ],
        )
        promotion = next(
            step["run"]
            for step in self.release["jobs"]["publish"]["steps"]
            if step.get("name") == "Promote and pull-verify the tested chart"
        )
        self.assertIn(
            'helm push "dist/agentvault-charts-${VERSION}.tgz" oci://ghcr.io/wl4g-blockchain',
            promotion,
        )

    def test_dirty_names_include_the_pr_and_exact_head(self):
        result, outputs = self.run_step(
            self.ci, "build-and-test", "Derive immutable dirty tag"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            outputs,
            {
                "value": "dirty-pr14-1234abcd",
                "chart_version": "0.1.0-dirty.pr14.g1234abcd",
            },
        )

    def test_release_requires_latest_successful_ci_for_this_pr(self):
        self.configuration["runs"].append(
            {
                "id": 101,
                "run_number": 3,
                "status": "completed",
                "conclusion": "failure",
                "pull_requests": [{"number": 15}],
            }
        )
        result, outputs = self.run_step(
            self.release, "prepare", "Verify the merged tree and successful PR CI"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CI run 100", result.stdout)
        self.assertEqual(outputs["dirty_tag"], "dirty-pr14-1234abcd")
        for conclusion in ("failure", "cancelled", "timed_out", None):
            with self.subTest(conclusion=conclusion):
                self.configuration["runs"].append(
                    {
                        "id": 102,
                        "run_number": 4,
                        "status": "completed" if conclusion else "in_progress",
                        "conclusion": conclusion,
                        "pull_requests": [{"number": 14}],
                    }
                )
                result, outputs = self.run_step(
                    self.release,
                    "prepare",
                    "Verify the merged tree and successful PR CI",
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(outputs, {})
                self.configuration["runs"].pop()

    def test_merge_tree_and_pull_head_mismatches_refuse_promotion(self):
        for key in ("merge_tree", "head"):
            with self.subTest(key=key):
                original = self.configuration[key]
                self.configuration[key] = "unexpected"
                result, outputs = self.run_step(
                    self.release,
                    "prepare",
                    "Verify the merged tree and successful PR CI",
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(outputs, {})
                self.configuration[key] = original

    def test_all_merged_pr_titles_produce_one_consistent_version(self):
        for title, version in (
            ("refactor: simplify", "4.0.0"),
            ("refactor(sdk)!: align", "4.0.0"),
            ("feat(web): add", "3.1.0"),
            ("fix: repair", "3.0.2"),
            ("ci: promote", "3.0.2"),
            ("docs: describe", "3.0.2"),
            ("chore: maintain", "3.0.2"),
        ):
            with self.subTest(title=title):
                result, outputs = self.run_step(
                    self.release, "prepare", "Determine release version", PR_TITLE=title
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    outputs,
                    {"version": version, "tag": f"v{version}", "published": "false"},
                )
        self.configuration["head_tag"] = "v3.0.2"
        result, outputs = self.run_step(
            self.release, "prepare", "Determine release version", PR_TITLE="feat: rerun"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            outputs, {"version": "3.0.2", "tag": "v3.0.2", "published": "true"}
        )

    def test_cd_is_queued_and_does_not_rebuild_or_mask_cleanup_failure(self):
        self.assertEqual(self.release["concurrency"]["queue"], "max")
        self.assertFalse(self.release["concurrency"]["cancel-in-progress"])
        self.assertEqual(
            set(self.release["jobs"]),
            {"prepare", "publish", "cleanup-dirty-images", "comment-final"},
        )
        cleanup = self.release["jobs"]["cleanup-dirty-images"]
        self.assertNotIn("continue-on-error", cleanup)
        for job in self.release["jobs"].values():
            for step in job["steps"]:
                self.assertNotIn("docker/build-push-action", step.get("uses", ""))
                self.assertNotIn("cargo build", step.get("run", ""))
                self.assertNotIn("continue-on-error", step)

    def test_promotion_reuses_platform_manifests_and_survives_cleanup_reruns(self):
        self.configuration["source"] = {
            "schemaVersion": 2,
            "annotations": {"org.opencontainers.image.revision": self.HEAD},
            "manifests": [
                {
                    "digest": "sha256:amd64",
                    "platform": {"os": "linux", "architecture": "amd64"},
                },
                {
                    "digest": "sha256:arm64",
                    "platform": {"os": "linux", "architecture": "arm64"},
                },
            ],
        }
        self.stub(
            "docker",
            """
if args[2] == 'create':
    index = copy.deepcopy(s['source'])
    for i, arg in enumerate(args):
        if arg == '--annotation':
            key, value = args[i+1].removeprefix('index:').split('=', 1)
            index['annotations'][key] = value
    s['release'] = index
    state.write_text(json.dumps(s))
elif args[2] == 'inspect':
    print(json.dumps(s['source'] if ':dirty-' in args[3] else s['release']))
else:
    sys.exit(1)
""",
        )
        environment = {
            "VERSION": "3.0.2",
            "DIRTY_TAG": "dirty-pr14-1234abcd",
            "PUBLISHED": "false",
            "RELEASE_SHA": "merge-sha",
        }
        result, _ = self.run_step(
            self.release,
            "publish",
            "Promote and verify both image indexes",
            **environment,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["source"]["manifests"], state["release"]["manifests"])
        self.assertNotEqual(state["source"], state["release"])
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        creates = [
            args for args in calls if args[0] == "docker" and args[3] == "create"
        ]
        self.assertEqual(len(creates), 2)
        self.assertTrue(all(any(":latest" in arg for arg in args) for args in creates))
        # A release rerun must not read dirty versions already deleted by cleanup.
        self.calls.write_text("")
        self.configuration["release"] = state["release"]
        del self.configuration["source"]
        result, _ = self.run_step(
            self.release,
            "publish",
            "Promote and verify both image indexes",
            **{**environment, "PUBLISHED": "true"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(":dirty-", self.calls.read_text())

    def test_source_revision_mismatch_stops_before_publishing(self):
        self.configuration["source"] = {
            "annotations": {"org.opencontainers.image.revision": "wrong-head"}
        }
        self.stub("docker", "print(json.dumps(s['source']))\n")
        result, _ = self.run_step(
            self.release,
            "publish",
            "Promote and verify both image indexes",
            VERSION="3.0.2",
            DIRTY_TAG="dirty-pr14-1234abcd",
            PUBLISHED="false",
            RELEASE_SHA="merge-sha",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("create", self.calls.read_text())

    @unittest.skipUnless(
        shutil.which("helm"), "Helm is required to verify real chart packages"
    )
    def test_chart_promotion_changes_only_version_metadata_and_renders_matching_images(
        self,
    ):
        chart = self.ROOT / "deploy/helm/agentvault"
        dirty_version = "0.1.0-dirty.pr14.g1234abcd"
        for source, version, app_version in (
            (chart, dirty_version, "dirty-pr14-1234abcd"),
            (self.directory / "tested/agentvault-charts", "3.0.2", "3.0.2"),
        ):
            result = subprocess.run(
                [
                    "helm",
                    "package",
                    str(source),
                    "--destination",
                    str(self.directory),
                    "--version",
                    version,
                    "--app-version",
                    app_version,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            package = self.directory / f"agentvault-charts-{version}.tgz"
            if version == dirty_version:
                with tarfile.open(package) as archive:
                    archive.extractall(self.directory / "tested", filter="data")
            rendered = subprocess.check_output(
                ["helm", "template", "agentvault", str(package)],
                text=True,
                timeout=30,
            )
            manifests = [item for item in yaml.safe_load_all(rendered) if item]
            deployments = {
                item["metadata"]["name"]: item
                for item in manifests
                if item["kind"] == "Deployment"
            }
            self.assertIn("agentvault-agentvault", deployments)
            for name, image in (
                ("agentvault-agentvault", "agentvault"),
                ("agentvault-agentvault-web", "agentvault-web"),
            ):
                containers = deployments[name]["spec"]["template"]["spec"]["containers"]
                self.assertIn(
                    f"ghcr.io/wl4g-blockchain/{image}:{app_version}",
                    [item["image"] for item in containers],
                )
        contents = []
        for version in (dirty_version, "3.0.2"):
            with tarfile.open(
                self.directory / f"agentvault-charts-{version}.tgz"
            ) as archive:
                entries = {
                    item.name: archive.extractfile(item).read()
                    for item in archive.getmembers()
                    if item.isfile()
                }
            metadata = yaml.safe_load(entries.pop("agentvault-charts/Chart.yaml"))
            metadata.pop("version")
            metadata.pop("appVersion")
            contents.append((metadata, entries))
        self.assertEqual(contents[0], contents[1])
