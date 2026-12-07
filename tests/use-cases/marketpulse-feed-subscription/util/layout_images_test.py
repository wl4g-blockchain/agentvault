import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from util.constant import E2EOtherDefinitions as Project
from util.images import E2EImagesDefinitions as Images
from util.kubernetes import E2EKubernetesDeployer
from util.process import E2EProcessHelper as Process


class LayoutImagesTest(unittest.TestCase):
    def _production_objects(self, *settings):
        arguments = [
            "helm",
            "template",
            "review",
            str(Project.AGENTVAULT_CHART),
            "--namespace",
            "review",
        ]
        for setting in settings:
            arguments += ["--set", setting]
        return [
            item
            for item in yaml.safe_load_all(
                subprocess.check_output(arguments, text=True)
            )
            if item
        ]

    def test_normal_application_release_does_not_own_authguard(self):
        objects = self._production_objects()
        self.assertTrue(
            any(
                item["kind"] == "Deployment"
                and item["metadata"]["name"] == "review-agentvault"
                for item in objects
            )
        )
        self.assertFalse(
            any(
                item["kind"] in {"Gateway", "GatewayClass", "SecurityPolicy"}
                for item in objects
            )
        )
        self.assertFalse(
            any("authguard" in item["metadata"]["name"] for item in objects)
        )

    def test_explicit_middleware_release_can_exclude_all_business_workloads(self):
        objects = self._production_objects(
            "authguard-middleware.enabled=true",
            "agentvault.backend.enabled=false",
            "agentvault.frontend.enabled=false",
            "postgres.enabled=false",
            "redis.enabled=false",
            "jaeger.enabled=false",
        )
        workloads = [
            item["metadata"]["name"]
            for item in objects
            if item["kind"] in {"Deployment", "StatefulSet"}
        ]
        self.assertIn("agentvault-authguard", workloads)
        self.assertIn("agentvault-authguard-authn", workloads)
        self.assertIn("agentvault-authguard-web", workloads)
        self.assertNotIn("review-agentvault", workloads)
        self.assertNotIn("review-agentvault-web", workloads)
        self.assertFalse(
            any(
                item["metadata"]["name"].startswith("review-agentvault")
                for item in objects
            )
        )

    def test_cross_namespace_gateway_grant_targets_only_the_protected_business_route(
        self,
    ):
        objects = self._production_objects(
            "agentvault.backend.route.enabled=true",
            "agentvault.backend.route.gatewayNamespace=identity-system",
            "agentvault.frontend.route.enabled=true",
            "agentvault.frontend.route.gatewayNamespace=identity-system",
            "agentvault.backend.certs.enabled=true",
            "agentvault.frontend.certs.enabled=true",
            "agentvault.backend.route.sectionName=https",
            "agentvault.frontend.route.sectionName=https",
            "global.pki.issuerRef.name=review-ca",
            "global.pki.issuerRef.kind=ClusterIssuer",
        )
        api = next(
            item
            for item in objects
            if item["kind"] == "HTTPRoute"
            and item["metadata"]["name"] == "review-agentvault-api"
        )
        self.assertEqual(api["metadata"]["labels"]["authguard.io/protected"], "true")
        self.assertEqual(api["spec"]["parentRefs"][0]["namespace"], "identity-system")
        grant = next(item for item in objects if item["kind"] == "ReferenceGrant")
        self.assertEqual(
            grant["spec"]["from"],
            [
                {
                    "group": "gateway.envoyproxy.io",
                    "kind": "SecurityPolicy",
                    "namespace": "identity-system",
                }
            ],
        )
        self.assertEqual(
            grant["spec"]["to"],
            [
                {
                    "group": "gateway.networking.k8s.io",
                    "kind": "HTTPRoute",
                    "name": "review-agentvault-api",
                }
            ],
        )

    def test_e2e_telemetry_env_uses_the_case_collector_route(self):
        values = Project.AGENTVAULT_CONFIG / "e2e-values.yaml"
        native = yaml.safe_load(
            yaml.safe_load(values.read_text())["agentvault"]["agentvault-config"]
        )
        output = subprocess.check_output(
            [
                "helm",
                "template",
                "agentvault",
                str(Project.AGENTVAULT_CHART),
                "--namespace",
                "e2e-agentvault-system",
                "--values",
                str(values),
                "--show-only",
                "templates/server/deployment.yaml",
            ],
            text=True,
        )
        deployment = yaml.safe_load(output)
        container = next(
            item
            for item in deployment["spec"]["template"]["spec"]["containers"]
            if item["name"] == "agentvault"
        )
        env = {item["name"]: item.get("value") for item in container["env"]}
        self.assertEqual(
            env["AGENTVAULT__MGMT__OTEL__ENDPOINT"], native["mgmt"]["otel"]["endpoint"]
        )

    def test_shared_network_services_do_not_set_container_port_options(self):
        env = {
            key: os.environ[key]
            for key in ("PATH", "HOME", "DOCKER_CONFIG")
            if key in os.environ
        }
        env["E2E_AGENTVAULT_CONFIG_PATH"] = str(
            Project.AGENTVAULT_CONFIG / "e2e-values.yaml"
        )
        env["E2E_IMAGE_NETWORK"] = "NON_GFW"
        Images.configure(env)
        command = [
            "docker",
            "compose",
            "-f",
            str(Project.E2E_ROOT / "docker-compose.yaml"),
        ]
        for profile in ("infra", "payee", "apps", "payee-rust", "ingestor-rust", "web"):
            command += ["--profile", profile]
        services = json.loads(
            subprocess.check_output(
                [*command, "config", "--format", "json"],
                env=env,
                text=True,
            )
        )["services"]
        shared = {
            name: service
            for name, service in services.items()
            if service.get("network_mode", "").startswith(("service:", "container:"))
        }
        self.assertIn("jaeger", shared)
        for name, service in shared.items():
            self.assertFalse(service.get("ports"), name)
            self.assertFalse(service.get("expose"), name)

    def test_compose_middleware_profiles_and_external_open_edge(self):
        root = Project.REPOSITORY_ROOT / "deploy/docker"
        env = {
            **{
                key: os.environ[key]
                for key in ("PATH", "HOME", "USERPROFILE", "DOCKER_CONFIG")
                if key in os.environ
            },
            "HELPER_INTERNAL_ENV_FILE": str(root / ".env.example"),
        }
        tls = tempfile.TemporaryDirectory()
        self.addCleanup(tls.cleanup)
        subprocess.run(
            ["bash", str(root / "bootstrap/setup-tls.sh"), tls.name],
            check=True,
            capture_output=True,
        )
        env.update(
            HELPER_INTERNAL_TLS_DIR=tls.name,
            HELPER_INTERNAL_AUTHN_ENV_FILE=str(
                root / "bootstrap/authguard-authn.env.example"
            ),
            HELPER_INTERNAL_AUTHZ_ENV_FILE=str(
                root / "bootstrap/authguard-authz.env.example"
            ),
        )
        for topology in ("docker-compose.yaml", "docker-compose.open.yaml"):
            rendered = subprocess.check_output(
                [
                    "docker",
                    "compose",
                    "--env-file",
                    str(root / ".env.example"),
                    "-f",
                    str(root / topology),
                    "config",
                    "--format",
                    "json",
                ],
                env=env,
                text=True,
            )

            services = json.loads(rendered)["services"]
            for name in ("postgres", "redis", "jaeger"):
                self.assertIn("agentvault-" + name, services)
            postgres = services["agentvault-postgres"]
            self.assertEqual(
                postgres["image"],
                "registry.cn-shenzhen.aliyuncs.com/wl4g/bitnami_postgresql:18.3",
            )
            self.assertTrue(
                any(
                    volume.get("source") == "agentvault-postgres-data"
                    and volume["target"] == "/bitnami/postgresql"
                    for volume in postgres["volumes"]
                )
            )
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "external.env"
            config.write_text(
                "COMPOSE_PROFILES=\nHELPER_INTERNAL_AGENTVAULT_IMAGE=localhost/vault:review\n"
                "HELPER_INTERNAL_AGENTVAULT_WEB_IMAGE=localhost/web:review\n"
                "AGENTVAULT__STORAGE__POSTGRES__URL=postgres://external/db\n"
                "AGENTVAULT__CACHE__REDIS__URLS=redis://external:6379/0\n"
            )
            env["HELPER_INTERNAL_ENV_FILE"] = str(config)
            services = subprocess.check_output(
                [
                    "docker",
                    "compose",
                    "--env-file",
                    str(config),
                    "-f",
                    str(root / "docker-compose.open.yaml"),
                    "config",
                    "--services",
                ],
                env=env,
                text=True,
            ).splitlines()
            self.assertIn("agentvault", services)
            self.assertTrue(
                all(
                    "agentvault-" + name not in services
                    for name in ("postgres", "redis", "jaeger")
                )
            )

    def test_production_middleware_defaults_and_external_switches(self):
        chart = Project.AGENTVAULT_CHART
        command = [
            "helm",
            "template",
            "review",
            str(chart),
            "--namespace",
            "review",
            "--set",
            "authguard-middleware.integration.enabled=false",
        ]
        objects = list(yaml.safe_load_all(subprocess.check_output(command, text=True)))
        workloads = {
            item["metadata"]["name"]: item
            for item in objects
            if item and item["kind"] in {"Deployment", "StatefulSet"}
        }
        for name, kind in (
            ("postgres", "StatefulSet"),
            ("redis-master", "StatefulSet"),
            ("jaeger", "Deployment"),
        ):
            workload = workloads[f"review-{name}"]
            self.assertEqual(workload["kind"], kind)
            self.assertEqual(workload["metadata"].get("namespace", "review"), "review")
        postgres = workloads["review-postgres"]
        self.assertEqual(
            [
                claim["metadata"]["name"]
                for claim in postgres["spec"]["volumeClaimTemplates"]
            ],
            ["data"],
        )
        pg = postgres["spec"]["template"]["spec"]
        self.assertIn(
            {"name": "data", "mountPath": "/bitnami/postgresql"},
            pg["containers"][0]["volumeMounts"],
        )
        password = next(
            env
            for env in pg["containers"][0]["env"]
            if env["name"] == "POSTGRES_PASSWORD"
        )
        self.assertEqual(
            password["valueFrom"]["secretKeyRef"]["name"], "agentvault-secrets"
        )
        for name in ("postgres", "redis", "jaeger"):
            command += ["--set", f"{name}.enabled=false"]
        command += [
            "--set-string",
            "agentvault.backend.env.AGENTVAULT__MGMT__OTEL__ENDPOINT=http://external-otel:4317",
        ]
        disabled = list(yaml.safe_load_all(subprocess.check_output(command, text=True)))
        names = {item["metadata"]["name"] for item in disabled if item}
        self.assertTrue(
            all(
                not name.startswith(
                    ("review-postgres", "review-redis", "review-jaeger")
                )
                for name in names
            )
        )
        self.assertIn("http://external-otel:4317", str(disabled))

    def test_e2e_reuses_production_middleware_with_disposable_storage(self):
        for component in Project.PRODUCTION_MIDDLEWARE:
            self.assertFalse((Project.DEPLOY_ROOT / component).exists())
            chart = Project.component_chart(component)
            self.assertEqual(chart.parent, Project.AGENTVAULT_CHART / "charts")
            self.assertEqual(chart.suffix, ".tgz")
            self.assertTrue(chart.is_file())
            self.assertFalse(chart.is_symlink())
            metadata = yaml.safe_load(Project.chart_text(chart, "Chart.yaml"))
            self.assertEqual(
                metadata["name"],
                "postgresql" if component == "postgres" else component,
            )
            self.assertEqual(
                chart.name, f'{metadata["name"]}-{metadata["version"]}.tgz'
            )
            rendered = subprocess.check_output(
                [
                    "helm",
                    "template",
                    component,
                    str(chart),
                    "--namespace",
                    "e2e-agentvault-infra-system",
                    "--values",
                    str(Project.AGENTVAULT_CONFIG / f"{component}-values.yaml"),
                ],
                text=True,
            )
            objects = [item for item in yaml.safe_load_all(rendered) if item]
            self.assertTrue(
                all(
                    item["metadata"].get("namespace", "e2e-agentvault-infra-system")
                    == "e2e-agentvault-infra-system"
                    for item in objects
                )
            )
            self.assertTrue(
                all(item["metadata"]["name"].startswith(component) for item in objects)
            )
            workloads = [
                item
                for item in objects
                if item["kind"] in {"Deployment", "StatefulSet"}
            ]
            self.assertEqual(len(workloads), 1)
            self.assertEqual(workloads[0]["metadata"]["name"], component)
            self.assertFalse(workloads[0]["spec"].get("volumeClaimTemplates"))
            self.assertFalse(
                any(
                    "persistentVolumeClaim" in volume
                    for item in workloads
                    for volume in (
                        item["spec"]["template"]["spec"].get("volumes") or []
                    )
                )
            )
            self.assertFalse(
                any(item["kind"] == "PersistentVolumeClaim" for item in objects)
            )

    def test_project_uses_production_links_and_only_mutable_config_below_config(self):
        directory = Project.AGENTVAULT_ROOT
        self.assertEqual(
            {p.name for p in directory.iterdir()},
            {
                "Dockerfile",
                "Dockerfile.dockerignore",
                "config",
                "docker-compose.yaml",
                "web",
            },
        )
        for name in ("Dockerfile", "Dockerfile.dockerignore"):
            self.assertTrue((directory / name).is_symlink())
            self.assertEqual(
                (directory / name).resolve(),
                Project.REPOSITORY_ROOT / "deploy/docker" / name,
            )
        self.assertEqual(
            Project.component_chart("agentvault"),
            Project.REPOSITORY_ROOT / "deploy/helm/agentvault",
        )
        for name, target in (
            ("Dockerfile", "Dockerfile"),
            ("Dockerfile.dockerignore", ".dockerignore"),
        ):
            self.assertTrue((directory / "web" / name).is_symlink())
            self.assertEqual(
                (directory / "web" / name).resolve(),
                Project.REPOSITORY_ROOT / "web" / target,
            )

    def test_all_network_matrix_dependencies_have_explicit_correct_origins(self):
        for host in Images.MATRIX[Images.IN_GFW]:
            for key, reference in Images.MATRIX[Images.IN_GFW][host].items():
                if reference.startswith("localhost/"):
                    continue
                self.assertTrue(
                    reference.startswith(Images.ALIYUN + "/"), (key, reference)
                )
            for key, reference in Images.MATRIX[Images.NON_GFW][host].items():
                if reference.startswith("localhost/") or (
                    host == Images.ARM64 and key == "solana"
                ):
                    continue
                self.assertTrue(
                    reference.startswith(("docker.io/", "ghcr.io/")), (key, reference)
                )

    def test_platform_policy_includes_macos_linux_and_windows(self):
        for system in ("darwin", "linux", "win32"):
            for cpu in ("arm64", "x86_64"):
                for network in ("IN_GFW", "NON_GFW"):
                    with (
                        self.subTest(system=system, cpu=cpu, network=network),
                        patch("util.images.sys.platform", system),
                        patch("util.images.platform.machine", return_value=cpu),
                    ):
                        env = {"E2E_IMAGE_NETWORK": network}
                        Images.configure(env)
                        self.assertEqual(env["E2E_IMAGE_PLATFORM"], "linux/amd64")
                        self.assertEqual(
                            env["E2E_SOLANA_PLATFORM"],
                            "linux/arm64" if system == "darwin" else "linux/amd64",
                        )
                        if system == "darwin":
                            self.assertEqual(
                                env["E2E_SOLANA_IMAGE"], Images.SOLANA_ARM64
                            )

    def test_network_switch_reprojects_defaults_and_preserves_custom_outputs(self):
        env = {
            "E2E_IMAGE_NETWORK": "IN_GFW",
            "E2E_AGENTVAULT_IMAGE": "localhost/custom-vault:review",
        }
        Images.configure(env)
        self.assertTrue(env["E2E_POSTGRES_IMAGE"].startswith(Images.ALIYUN))
        env["E2E_IMAGE_NETWORK"] = "NON_GFW"
        self.assertTrue(Images.reference("postgres", env).startswith("docker.io/"))
        Images.configure(env)
        self.assertTrue(env["E2E_POSTGRES_IMAGE"].startswith("docker.io/"))
        self.assertEqual(env["E2E_AGENTVAULT_IMAGE"], "localhost/custom-vault:review")

    def test_production_docker_build_uses_declared_arguments_and_component_overrides(
        self,
    ):
        env = {
            "E2E_IMAGE_NETWORK": "NON_GFW",
            "E2E_AGENTVAULT_BUILD_IMAGE": "localhost/custom-rust:review",
        }
        Images.configure(env)
        args = Images.build_arguments(Project.AGENTVAULT_ROOT / "Dockerfile", env)
        assignments = dict(item.split("=", 1) for item in args if "=" in item)
        declared = set(
            re.findall(
                r"(?m)^ARG (\w*IMAGE)",
                (Project.AGENTVAULT_ROOT / "Dockerfile").read_text(),
            )
        )
        self.assertEqual(set(assignments), declared | {"BUILDKIT_SYNTAX"})
        self.assertEqual(
            assignments["RUST_BUILDER_IMAGE"], "localhost/custom-rust:review"
        )
        self.assertEqual(
            assignments["RUNTIME_IMAGE"], env["E2E_AGENTVAULT_RUNTIME_IMAGE"]
        )

    def test_local_solana_alias_is_never_pulled_or_rewritten_as_registry_digest(self):
        env = {
            "E2E_IMAGE_NETWORK": "IN_GFW",
            "E2E_SOLANA_IMAGE": Images.LOCAL_SOLANA_ARM64,
            "E2E_SOLANA_PLATFORM": "linux/arm64",
        }
        loader = E2EKubernetesDeployer.LocalImageLoader(
            "linux/arm64", ["docker"], [], [], env
        )
        with (
            patch.object(
                Process,
                "execute",
                return_value=subprocess.CompletedProcess([], 0, "linux/arm64\n"),
            ),
            patch.object(Process, "run") as run,
        ):
            self.assertEqual(
                loader.deployment_image(Images.LOCAL_SOLANA_ARM64, 20),
                Images.LOCAL_SOLANA_ARM64,
            )
            run.assert_not_called()
        with (
            patch.object(
                Process,
                "execute",
                return_value=subprocess.CompletedProcess([], 1, "missing"),
            ),
            patch.object(Process, "run") as run,
        ):
            with self.assertRaises(RuntimeError):
                loader.deployment_image(Images.LOCAL_SOLANA_ARM64, 20)
            run.assert_not_called()

    def test_standalone_build_injects_the_matrix_platform(self):
        dockerfile = Project.AGENTVAULT_ROOT / "Dockerfile"
        with (
            patch.dict(os.environ, {"E2E_IMAGE_NETWORK": "NON_GFW"}, clear=True),
            patch(
                "sys.argv",
                [
                    "images.py",
                    "--",
                    "docker",
                    "buildx",
                    "build",
                    "--load",
                    "-f",
                    str(dockerfile),
                    ".",
                ],
            ),
            patch(
                "subprocess.run", return_value=subprocess.CompletedProcess([], 0)
            ) as run,
        ):
            with self.assertRaises(SystemExit) as result:
                Images.main()
            self.assertEqual(result.exception.code, 0)
            command = run.call_args.args[0]
            self.assertEqual(command[command.index("--platform") + 1], "linux/amd64")
            self.assertEqual(
                command[command.index("-f") + 1], str(dockerfile.resolve())
            )

    def test_anvil_launches_the_binary_in_both_compose_layouts_and_helm(self):
        import yaml

        for path in (
            Project.E2E_ROOT / "docker-compose.yaml",
            Project.DEPLOY_ROOT / "anvil/docker-compose.yaml",
        ):
            with self.subTest(path=path):
                service = yaml.safe_load(path.read_text())["services"]["anvil"]
                self.assertEqual(service.get("entrypoint"), ["anvil"])
                self.assertIn("--chain-id=31337", service["command"])
        values = yaml.safe_load(
            (Project.DEPLOY_ROOT / "anvil/helm/values.yaml").read_text()
        )
        self.assertEqual(values["command"], ["anvil"])
        self.assertIn("--chain-id=31337", values["args"])
