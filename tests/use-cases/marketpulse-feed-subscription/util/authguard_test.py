from pathlib import Path
import importlib.util
import io
import json
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import yaml

from util.authguard import E2EAuthguardDeployment
from util.certificates import E2ECertificates
from util.constant import E2EOtherDefinitions as Project


class AuthguardDeploymentTest(unittest.TestCase):
    def test_shared_controller_issues_only_inside_the_e2e_namespaces(self):
        documents = []
        ownership = {
            "meta.helm.sh/release-name": "another-cert-manager",
            "meta.helm.sh/release-namespace": "shared-infrastructure",
        }
        runtime = SimpleNamespace(
            _apply_document=documents.append,
            _kubectl=lambda *args: (
                json.dumps({"metadata": {"annotations": ownership}})
                if args[0] == "get"
                else ""
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            pki = E2ECertificates(runtime, "identity")
            path = pki.install(Path(directory), "business")
            self.assertTrue(
                path.read_bytes().startswith(b"-----BEGIN CERTIFICATE-----")
            )

        self.assertEqual(
            [(item["kind"], item["metadata"]["namespace"]) for item in documents],
            [
                ("Secret", "identity"),
                ("Issuer", "identity"),
                ("Secret", "business"),
                ("Issuer", "business"),
            ],
        )
        self.assertEqual(
            documents[0]["data"]["tls.crt"], documents[2]["data"]["tls.crt"]
        )

    def test_leaf_renewal_is_scoped_to_a_mismatched_chart_owned_certificate(self):
        certificate = {
            "apiVersion": "cert-manager.io/v1",
            "kind": "Certificate",
            "metadata": {"name": "business-tls"},
            "spec": {"secretName": "business-tls"},
        }
        for current in ("current-ca", "old-ca"):
            with self.subTest(current=current):
                calls = []
                runtime = SimpleNamespace(
                    _helm=lambda *a: yaml.safe_dump(certificate),
                    _apply_document=lambda document: None,
                    _kubectl=lambda *a: calls.append(a)
                    or (current if a[0] == "get" else ""),
                )
                pki = E2ECertificates(runtime, "identity")
                pki.ca_data = "current-ca"
                pki.prepare("business", Path("chart"), "business", ())
                deletions = [call for call in calls if call[0] == "delete"]
                self.assertEqual(
                    deletions,
                    [("delete", "secret", "business-tls", "-n", "business")]
                    if current != "current-ca"
                    else [],
                )
                self.assertTrue(all("tls.key" not in str(call) for call in calls))

    def test_certificate_bootstrap_applies_only_selected_helm_pki(self):
        script = Project.AGENTVAULT_CHART / "bootstrap/prepare-certificates.py"
        spec = importlib.util.spec_from_file_location(
            "agentvault_certificate_bootstrap", script
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        certificate = {
            "apiVersion": "cert-manager.io/v1",
            "kind": "Certificate",
            "metadata": {"name": "business-tls"},
            "spec": {"secretName": "business-tls"},
        }
        document = yaml.safe_dump_all(
            [
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": "credentials"},
                },
                certificate,
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "metadata": {"name": "business"},
                },
            ]
        )
        with patch(
            "sys.argv", [str(script), "--namespace", "review", "--release", "review"]
        ), patch("sys.stdin", io.StringIO(document)), patch.object(
            module.subprocess, "run"
        ) as run:
            module.CertificateBootstrap.main()
        self.assertEqual(
            list(yaml.safe_load_all(run.call_args_list[0].kwargs["input"])),
            [certificate],
        )
        self.assertTrue(all(call.kwargs["check"] for call in run.call_args_list))
        self.assertIn("--for=condition=Ready", run.call_args_list[1].args[0])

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
            rendered = subprocess.check_output(
                [
                    "helm",
                    "template",
                    "review",
                    str(Project.AGENTVAULT_CHART),
                    "--values",
                    str(E2EAuthguardDeployment.VALUES),
                    "--set",
                    "authguard-middleware.enabled=true",
                ],
                text=True,
                timeout=30,
            )
            deployment.config = next(
                yaml.safe_load(item["data"]["authguard.yaml"])
                for item in yaml.safe_load_all(rendered)
                if item
                and item["kind"] == "ConfigMap"
                and "authguard.yaml" in item.get("data", {})
            )
            deployment.config["authn"]["standalone"]["oidc_server"]["clients"]["worker"] = {
                "jwks": {"keys": [jwk]}
            }
            deployment.values = {
                "authguard-middleware": {"enabled": True, "authguard": {}}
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
                config["authn"]["standalone"]["oidc_server"]["clients"]["worker"]["jwks"][
                    "keys"
                ][0],
                jwk,
            )

    @unittest.skipUnless(
        shutil.which("openssl"), "OpenSSL is required for independent CA verification"
    )
    def test_shared_issuer_is_a_strict_ca_with_matching_private_key(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization

        key, authority = E2ECertificates.authority()
        certificate = x509.load_pem_x509_certificate(authority)
        private = serialization.load_pem_private_key(key, password=None)
        assert (
            certificate.public_key().public_numbers()
            == private.public_key().public_numbers()
        )
        assert certificate.extensions.get_extension_for_class(
            x509.BasicConstraints
        ).value.ca
        with tempfile.TemporaryDirectory() as directory:
            ca = Path(directory) / "ca.pem"
            ca.write_bytes(authority)
            subprocess.run(
                ["openssl", "verify", "-x509_strict", "-CAfile", str(ca), str(ca)],
                check=True,
                capture_output=True,
            )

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
