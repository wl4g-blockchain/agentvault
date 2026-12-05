from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import yaml

from util.authguard import E2EAuthguardDeployment
from util.constant import E2EOtherDefinitions as Project


class AuthguardDeploymentTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("helm"), "Helm is required for Gateway rendering")
    def test_local_gateway_uses_the_official_chart_https_listener(self):
        rendered = subprocess.check_output(
            [
                "helm",
                "template",
                "agentvault-authguard",
                str(Project.AGENTVAULT_CHART),
                "--values",
                str(E2EAuthguardDeployment.VALUES),
                "--set",
                "authguard-middleware.enabled=true",
            ],
            text=True,
            timeout=30,
        )
        gateway = next(
            item
            for item in yaml.safe_load_all(rendered)
            if item and item["kind"] == "Gateway"
        )
        listeners = {item["name"]: item for item in gateway["spec"]["listeners"]}
        self.assertEqual(listeners["http"]["protocol"], "HTTP")
        self.assertEqual(listeners["https"]["protocol"], "HTTPS")
        self.assertEqual(listeners["https"]["port"], E2EAuthguardDeployment.PORT)
        self.assertEqual(
            listeners["https"]["tls"],
            {
                "mode": "Terminate",
                "certificateRefs": [
                    {"kind": "Secret", "name": "agentvault-gateway-tls"}
                ],
            },
        )
        business_routes = [
            item
            for item in yaml.safe_load_all(rendered)
            if item
            and item["kind"] == "HTTPRoute"
            and item["metadata"].get("labels", {}).get("app.kubernetes.io/name")
            == "agentvault"
        ]
        self.assertEqual(len(business_routes), 2)
        for route in business_routes:
            self.assertEqual(route["spec"]["parentRefs"][0]["sectionName"], "https")

    @unittest.skipUnless(
        shutil.which("helm"), "Helm is required for the serialization boundary check"
    )
    def test_workload_jwk_keys_survive_the_real_helm_application_overlay(self):
        with tempfile.TemporaryDirectory() as directory:
            deployment = E2EAuthguardDeployment.__new__(E2EAuthguardDeployment)
            deployment.reports = Path(directory)
            jwk = {"kty": "RSA", "n": "modulus-value", "e": "AQAB"}
            deployment.config = {
                "authn": {"oidc": {"clients": {"worker": {"jwks": {"keys": [jwk]}}}}}
            }
            deployment.values = {
                "authguard-middleware": {
                    "enabled": True,
                    "authguard": {
                        "authn": {
                            "applications": {
                                "agentvault": {
                                    "hosts": ["agentvault.test"],
                                    "returnUris": ["https://agentvault.test/**"],
                                }
                            }
                        }
                    },
                }
            }
            path = deployment._values_file()
            rendered = subprocess.check_output(
                [
                    "helm",
                    "template",
                    "review",
                    str(Project.AGENTVAULT_CHART),
                    "--values",
                    str(path),
                ],
                text=True,
                timeout=30,
            )
            config = next(
                yaml.safe_load(item["data"]["authguard.yaml"])
                for item in yaml.safe_load_all(rendered)
                if item
                and item["kind"] == "ConfigMap"
                and "authguard.yaml" in item.get("data", {})
            )
            self.assertEqual(
                config["authn"]["oidc"]["clients"]["worker"]["jwks"]["keys"][0], jwk
            )

    @unittest.skipUnless(
        shutil.which("openssl"),
        "OpenSSL is required for independent certificate verification",
    )
    def test_gateway_certificate_passes_strict_verification_only_for_its_test_host(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            deployment = E2EAuthguardDeployment.__new__(E2EAuthguardDeployment)
            deployment.private = Path(directory)
            _, chain = deployment._certificates()
            leaf = deployment.private / "chain.pem"
            leaf.write_bytes(chain)
            command = [
                "openssl",
                "verify",
                "-x509_strict",
                "-CAfile",
                str(deployment.ca),
            ]
            for host, accepted in ((deployment.HOST, True), ("other.test", False)):
                result = subprocess.run(
                    [*command, "-verify_hostname", host, str(leaf)],
                    capture_output=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode == 0, accepted)

    def test_bootstrap_sql_uses_stdin_and_the_database_pods_existing_secret_reference(
        self,
    ):
        deployment = E2EAuthguardDeployment.__new__(E2EAuthguardDeployment)
        deployment.database = "authguard_test"
        deployment.application_database = "agentvault_authguard_test"
        deployment.database_password = "unit-password-not-sent-in-argv"
        deployment.runtime = SimpleNamespace(
            _privileged_command=lambda *args: list(args)
        )
        calls = []
        deployment._input = lambda command, data: calls.append((command, data))
        deployment._database()
        command, sql = calls[0]
        self.assertNotIn(deployment.database_password, " ".join(command))
        self.assertIn("$POSTGRES_POSTGRES_PASSWORD", command[-1])
        self.assertIn(deployment.database_password, sql)
        self.assertIn("\\gexec\n", sql)
        self.assertNotIn("\\\\gexec", sql)

    def test_setup_errors_redact_generated_credentials(self):
        deployment = E2EAuthguardDeployment.__new__(E2EAuthguardDeployment)
        deployment.password, deployment.admin_token = "browser-secret", "api-secret"
        deployment.mac_key, deployment.database_password = (
            "mac-secret",
            "database-secret",
        )
        deployment.runtime = SimpleNamespace(environment={})
        deployment.context = SimpleNamespace(timeout_seconds=30)
        credentials = (
            deployment.password,
            deployment.admin_token,
            deployment.mac_key,
            deployment.database_password,
        )
        result = subprocess.CompletedProcess(["kubectl"], 1, "", " ".join(credentials))
        with patch("util.authguard.subprocess.run", return_value=result):
            with self.assertRaises(RuntimeError) as error:
                deployment._input(["kubectl"], "")
        self.assertTrue(all(value not in str(error.exception) for value in credentials))
        self.assertIn("<redacted>", str(error.exception))
