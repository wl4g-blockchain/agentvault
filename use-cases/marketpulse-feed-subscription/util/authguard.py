from __future__ import annotations

import base64
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import http.cookiejar
import json
from pathlib import Path
import secrets
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit, urlunsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
import yaml
from uuid6 import uuid7

from util.constant import E2EOtherDefinitions as Project


class E2EAuthguardDeployment:
    HOST = "agentvault.test"

    PORT = 38443

    NAMESPACE = "e2e-agentvault-authguard-system"

    RELEASE = "agentvault-authguard"

    APPLICATION = "agentvault-iam"

    VALUES = Project.AGENTVAULT_CONFIG / "authguard-values.yaml"

    def __init__(
        self, context, runtime, chart: Path, namespace: str, base_values: Path
    ):
        self.context = context
        self.runtime = runtime
        self.chart = chart
        self.app_namespace = namespace
        self.base_values = base_values
        self.origin = f"https://{self.HOST}:{self.PORT}"
        self.database = f"authguard_{context.run_id}_r{context.round_number}"
        self.application_database = (
            f"agentvault_authguard_{context.run_id}_r{context.round_number}"
        )
        self.reports = context.report_root / "identity" / "authguard"
        self.reports.mkdir(parents=True, exist_ok=True)
        self.checks: list[str] = []
        self.screenshots: list[Path] = []
        self.password = secrets.token_urlsafe(24)
        self.admin_token = secrets.token_urlsafe(32)
        self.mac_key = secrets.token_urlsafe(32)
        self.database_password = secrets.token_urlsafe(24)

    def _input(self, command: list[str], data: str) -> str:
        result = subprocess.run(
            command,
            input=data,
            text=True,
            capture_output=True,
            env=self.runtime.environment,
            timeout=min(self.context.timeout_seconds, 120),
        )
        if result.returncode:
            details = result.stderr[-2000:]
            for value in (
                self.password,
                self.admin_token,
                self.mac_key,
                self.database_password,
            ):
                details = details.replace(value, "<redacted>")
            raise RuntimeError(
                f"Integration setup command failed: {command[0]} (exit {result.returncode}): {details}"
            )
        return result.stdout

    def _apply(self, kind: str, name: str, **fields) -> None:
        self.runtime._apply_document(
            {
                "apiVersion": "v1",
                "kind": kind,
                "metadata": {"name": name, "namespace": self.NAMESPACE},
                **fields,
            }
        )

    @staticmethod
    def _key_bytes(key) -> bytes:
        return key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )

    def _certificates(self) -> tuple[bytes, bytes]:
        authority = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        issuer = x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "AgentVault local E2E CA")]
        )
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, self.HOST)])
        now = datetime.now(timezone.utc)
        ca = (
            x509.CertificateBuilder()
            .subject_name(issuer)
            .issuer_name(issuer)
            .public_key(authority.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=2))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=None,
                    decipher_only=None,
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(authority.public_key()),
                critical=False,
            )
            .sign(authority, hashes.SHA256())
        )
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=2))
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None), critical=True
            )
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(self.HOST)]), critical=False
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=True,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=None,
                    decipher_only=None,
                ),
                critical=True,
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    authority.public_key()
                ),
                critical=False,
            )
            .sign(authority, hashes.SHA256())
        )
        ca_pem = ca.public_bytes(serialization.Encoding.PEM)
        self.ca = self.private / "gateway-ca.pem"
        self.ca.write_bytes(ca_pem)
        return (
            self._key_bytes(key),
            certificate.public_bytes(serialization.Encoding.PEM) + ca_pem,
        )

    def _database(self) -> None:
        sql = (
            "SELECT 'CREATE ROLE authguard LOGIN' WHERE NOT EXISTS "
            "(SELECT FROM pg_roles WHERE rolname='authguard') \\gexec\n"
            f"ALTER ROLE authguard PASSWORD '{self.database_password}';\n"
            f"SELECT 'CREATE DATABASE {self.database} OWNER authguard' WHERE NOT EXISTS "
            f"(SELECT FROM pg_database WHERE datname='{self.database}') \\gexec\n"
            f"SELECT 'CREATE DATABASE {self.application_database} OWNER agentvault' WHERE NOT EXISTS "
            f"(SELECT FROM pg_database WHERE datname='{self.application_database}') \\gexec\n"
        )
        command = self.runtime._privileged_command(
            "kubectl",
            "-n",
            "e2e-agentvault-infra-system",
            "exec",
            "-i",
            "postgres-0",
            "--",
            "sh",
            "-ec",
            'PGPASSWORD="$POSTGRES_POSTGRES_PASSWORD" exec psql -U postgres -v ON_ERROR_STOP=1',
        )
        self._input(command, sql)

    def _values_file(self) -> Path:
        # JSON is valid YAML and preserves JWK keys through Helm's YAML 1.1 parser.
        self.values["authguard-middleware"]["authguard"][
            "authguard-config"
        ] = json.dumps(self.config, indent=2)
        path = self.reports / "middleware-values.yaml"
        path.write_text(yaml.safe_dump(self.values, sort_keys=False))
        return path

    def _install(self) -> None:
        path = self._values_file()
        self.runtime._helm(
            "upgrade",
            "--install",
            self.RELEASE,
            str(self.chart),
            "--namespace",
            self.NAMESPACE,
            "--values",
            str(self.VALUES),
            "--values",
            str(path),
            "--atomic",
            "--wait",
            "--timeout",
            "10m",
            timeout=630,
        )

    def _workload_principal(self) -> str:
        """Prepare the existing WORKLOAD identity required by native client credentials."""
        principal, identity = str(uuid7()), str(uuid7())
        sql = (
            "BEGIN;\n"
            f"INSERT INTO iam_principal(id,kind,display_name) VALUES ('{principal}','WORKLOAD','AgentVault local workload');\n"
            f"INSERT INTO iam_principal_identity(id,principal_id,provider,issuer,subject) VALUES "
            f"('{identity}','{principal}','workload','{self.origin}','agentvault-worker');\n"
            "COMMIT;\n"
        )
        command = self.runtime._privileged_command(
            "kubectl",
            "-n",
            "e2e-agentvault-infra-system",
            "exec",
            "-i",
            "postgres-0",
            "--",
            "sh",
            "-ec",
            'PGPASSWORD="$POSTGRES_POSTGRES_PASSWORD" exec psql -U postgres -v ON_ERROR_STOP=1 -d "$1"',
            "sh",
            self.database,
        )
        self._input(command, sql)
        return principal

    def middleware(self) -> None:
        self._database()
        key, certificate = self._certificates()
        self._apply(
            "Secret",
            "agentvault-gateway-tls",
            type="kubernetes.io/tls",
            data={
                "tls.key": base64.b64encode(key).decode(),
                "tls.crt": base64.b64encode(certificate).decode(),
            },
        )
        signer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self._apply(
            "Secret",
            "authguard-secrets",
            stringData={
                "AUTHGUARD__AUTHN__TOKEN__PRIVATE_KEY_B64": base64.b64encode(
                    self._key_bytes(signer)
                ).decode(),
                "AUTHGUARD__AUTHZ__SCOPE_DELIVERY__DIRECT_CONTEXT_HMAC_KEY": self.mac_key,
                "AUTHGUARD__AUTHZ__API__TOKEN": self.admin_token,
                "AUTHGUARD__STORAGE__POSTGRES__PASSWORD": self.database_password,
                "AUTHGUARD__CACHE__REDIS__PASSWORD": secrets.token_urlsafe(24),
            },
        )
        self._apply(
            "Secret",
            "authguard-e2e-operator",
            stringData={
                "login": "agentvault-reviewer",
                "password": self.password,
            },
        )
        self.values = {
            "agentvault": {
                "backend": {"enabled": False},
                "frontend": {"enabled": False},
            },
            **{name: {"enabled": False} for name in ("postgres", "redis", "jaeger")},
            "authguard-middleware": {"enabled": True},
        }
        rendered = self.runtime._helm(
            "template",
            self.RELEASE,
            str(self.chart),
            "--namespace",
            self.NAMESPACE,
            "--values",
            str(self.VALUES),
            "--set",
            "authguard-middleware.enabled=true",
        )
        config = next(
            yaml.safe_load(item["data"]["authguard.yaml"])
            for item in yaml.safe_load_all(rendered)
            if item
            and item["kind"] == "ConfigMap"
            and "authguard.yaml" in item.get("data", {})
        )
        config["storage"]["postgres"].update(
            url=f"postgresql://postgres.e2e-agentvault-infra-system.svc.cluster.local:5432/{self.database}?sslmode=disable",
            username="authguard",
            password="",
            max_connections=4,
        )
        config["authn"]["token"]["issuer"] = self.origin
        config["authn"]["standalone"]["enabled"] = True
        config["authn"]["accountLinking"]["strategy"] = "first-login"
        config["authn"]["oidc"].update(
            enabled=True,
            clients={
                "agentvault": {
                    "grantTypes": ["authorization_code"],
                    "tokenEndpointAuthMethod": "none",
                    "redirectUris": [self.origin + "/auth/oidc/callback"],
                    "scopes": ["openid", "profile", "api"],
                    "browserSession": True,
                }
            },
        )
        config["cache"]["redis"]["key_prefix"] = self.database
        self.config = config
        child = self.values["authguard-middleware"]
        child["authguard"] = {
            "authn": {"canonical_jwt": {"issuer": self.origin}},
        }
        self._images(child)
        self._install()
        self.checks.append(
            "Separate middleware release deployed with business workloads disabled"
        )

    def _images(self, child: dict) -> None:
        if self.runtime.environment.get("E2E_IMAGE_NETWORK") == "NON_GFW":
            child["envoy_gateway"] = {
                "global": {
                    "images": {
                        "envoyGateway": {"image": "envoyproxy/gateway:v1.9.0"},
                        "envoyProxy": {"image": "envoyproxy/envoy:distroless-v1.36.4"},
                    }
                }
            }
            child["redis_cluster"] = {
                "image": {
                    "registry": "docker.io",
                    "repository": "bitnamilegacy/redis-cluster",
                    "tag": "7.0.14-debian-11-r3",
                }
            }
        # Import exactly the rendered dependency images through the shared deployer.
        file = self._values_file()
        rendered = self.runtime._helm(
            "template",
            self.RELEASE,
            str(self.chart),
            "--namespace",
            self.NAMESPACE,
            "--values",
            str(self.VALUES),
            "--values",
            str(file),
        )
        images = set()
        for item in yaml.safe_load_all(rendered):
            if not item:
                continue
            spec = item.get("spec", {}).get("template", {}).get("spec", {})
            images.update(
                container["image"]
                for field in ("containers", "initContainers")
                for container in spec.get(field, [])
            )
            if item["kind"] == "EnvoyProxy":
                images.add(
                    item["spec"]["provider"]["kubernetes"]["envoyDeployment"][
                        "container"
                    ]["image"]
                )
        for image in sorted(images):
            inspection = self.runtime._image_loader.inspect_image(
                self.runtime.docker,
                self.runtime.environment,
                image,
                check=False,
                template="{{.Id}}",
                platform="linux/amd64",
            )
            if inspection.returncode:
                self.runtime._run(
                    [*self.runtime.docker, "pull", "--platform", "linux/amd64", image]
                )
            self.runtime._ensure_cluster_image(image)

    def gateway(self, stack: ExitStack) -> None:
        self.runtime._kubectl(
            "-n",
            self.NAMESPACE,
            "patch",
            "envoyproxy",
            "agentvault-authguard-authguard",
            "--type=merge",
            "-p",
            json.dumps(
                {
                    "spec": {
                        "provider": {
                            "kubernetes": {"envoyService": {"type": "NodePort"}}
                        }
                    }
                }
            ),
        )
        self.runtime._kubectl(
            "-n",
            self.NAMESPACE,
            "patch",
            "gateway",
            "agentvault-authguard",
            "--type=json",
            "-p",
            json.dumps(
                [
                    {
                        "op": "replace",
                        "path": "/spec/listeners/0/protocol",
                        "value": "HTTPS",
                    },
                    {
                        "op": "add",
                        "path": "/spec/listeners/0/tls",
                        "value": {
                            "mode": "Terminate",
                            "certificateRefs": [
                                {"name": "agentvault-gateway-tls", "kind": "Secret"}
                            ],
                        },
                    },
                ]
            ),
        )
        self.runtime._kubectl(
            "-n",
            self.NAMESPACE,
            "wait",
            "--for=create",
            "deployment/agentvault-authguard-proxy",
            "--timeout=120s",
        )
        self.runtime._kubectl(
            "-n",
            self.NAMESPACE,
            "rollout",
            "status",
            "deployment/agentvault-authguard-proxy",
            "--timeout=180s",
        )
        services = json.loads(
            self.runtime._kubectl(
                "-n",
                self.NAMESPACE,
                "get",
                "service",
                "-l",
                "gateway.envoyproxy.io/owning-gateway-name=agentvault-authguard",
                "-o",
                "json",
            )
        )["items"]
        if len(services) != 1:
            raise AssertionError("Expected one Envoy Gateway data-plane service")
        name = services[0]["metadata"]["name"]
        log = stack.enter_context((self.reports / "gateway-forward.log").open("w"))
        process = subprocess.Popen(
            self.runtime._privileged_command(
                "kubectl",
                "-n",
                self.NAMESPACE,
                "port-forward",
                "service/" + name,
                f"{self.PORT}:{self.PORT}",
                "--address=127.0.0.1",
            ),
            env=self.runtime.environment,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        stack.callback(process.terminate)
        self.http = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(
                context=ssl.create_default_context(cafile=str(self.ca))
            ),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        for _ in range(60):
            try:
                self._request("GET", "/.well-known/authn.json")
                break
            except (OSError, AssertionError):
                time.sleep(1)
        else:
            raise AssertionError("TLS Gateway did not serve AuthN metadata")

    def _request(self, method: str, path: str, body=None, *, headers=None, status=200):
        payload = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(
            self.origin + path,
            data=payload,
            method=method,
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        try:
            reply = self.http.open(request, timeout=30)
        except urllib.error.HTTPError as error:
            reply = error
        with reply:
            if reply.status != status:
                raise AssertionError(
                    f"{method} {path}: expected HTTP {status}, got {reply.status}"
                )
            data = reply.read()
            if not data:
                return None
            return (
                json.loads(data)
                if "json" in reply.headers.get("Content-Type", "")
                else data.decode()
            )

    def _create(self, collection: str, body: dict) -> dict:
        headers = {"Authorization": "Bearer " + self.admin_token}
        revision = self._request(
            "GET", "/auth/management/api/v1/policy", headers=headers
        )["revision"]
        result = self._request(
            "POST",
            "/auth/management/api/v1/" + collection,
            body,
            headers={**headers, "If-Match": str(revision)},
            status=201,
        )
        return result["resource"]

    def business(self) -> None:
        config = yaml.safe_load(
            yaml.safe_load(self.base_values.read_text())["agentvault"][
                "agentvault-config"
            ]
        )
        config["server"]["authguard"].update(
            enabled=True,
            scope_resolver={"enabled": False, "target": "", "timeout": "3s"},
            direct_context_hmac_key={
                "env": "AGENTVAULT_E2E_AUTHGUARD_HMAC_KEY",
                "file": "",
            },
        )
        config["agentvault"]["payer"]["enabled"] = True
        config["agentvault"]["payee"]["enabled"] = False
        original = json.loads(
            self.runtime._kubectl(
                "-n",
                self.app_namespace,
                "get",
                "secret",
                "agentvault-secrets",
                "-o",
                "json",
            )
        )
        data = dict(original["data"])
        key = config["storage"]["postgres"]["url"]["env"]
        url = urlsplit(base64.b64decode(data[key]).decode())
        data[key] = base64.b64encode(
            urlunsplit(url._replace(path="/" + self.application_database)).encode()
        ).decode()
        data["AGENTVAULT_E2E_AUTHGUARD_HMAC_KEY"] = base64.b64encode(
            self.mac_key.encode()
        ).decode()
        self.runtime._apply_document(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {
                    "name": "agentvault-iam-secrets",
                    "namespace": self.app_namespace,
                },
                "data": data,
            }
        )
        clients = yaml.safe_dump_all(
            [
                {
                    "consoleVersion": "core.agentvault.io/v1",
                    "kind": "Client",
                    "metadata": {
                        "name": "client-authguard-" + kind,
                        "status": "active",
                    },
                    "data": {"name": "AuthGuard " + kind, "auth_principal": principal},
                }
                for kind, principal in (("user", self.user), ("worker", self.worker))
            ]
        )
        self.runtime._apply_document(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {
                    "name": "agentvault-iam-clients",
                    "namespace": self.app_namespace,
                },
                "data": {"resources.yaml": clients},
            }
        )
        overlay = self.reports / "application-values.yaml"
        overlay.write_text(
            yaml.safe_dump(
                {
                    "agentvault": {
                        "agentvault-config": yaml.safe_dump(config),
                        "backend": {
                            "fullnameOverride": self.APPLICATION,
                            "podAnnotations": {
                                "agentvault.io/e2e-run": self.context.run_id
                            },
                            "resourceImport": {
                                "enabled": True,
                                "configMap": "agentvault-iam-clients",
                                "key": "resources.yaml",
                            },
                            "secrets": {
                                "kubernetes": {
                                    "existingSecret": "agentvault-iam-secrets"
                                }
                            },
                            "env": {
                                "AGENTVAULT__SERVER__AUTHGUARD__ENABLED": "true",
                                "AGENTVAULT__AGENTVAULT__PAYER__ENABLED": "true",
                                "AGENTVAULT__AGENTVAULT__PAYEE__ENABLED": "false",
                                "AGENTVAULT__AGENTVAULT__PAYER__X402__ENABLED": "true",
                                "AGENTVAULT__AGENTVAULT__PAYEE__X402__ENABLED": "false",
                            },
                        },
                    }
                }
            )
        )
        images = {
            **self.runtime._image_values("agentvault", "agentvault.backend.image"),
            **self.runtime._image_reference_values(
                self.runtime.environment["E2E_AGENTVAULT_WEB_IMAGE"],
                "agentvault.frontend.image",
            ),
        }
        self.runtime._ensure_cluster_image(
            self.runtime.environment["E2E_AGENTVAULT_WEB_IMAGE"]
        )
        self.runtime._helm_install(
            self.APPLICATION,
            self.chart,
            self.app_namespace,
            values=(self.base_values, self.VALUES, overlay),
            set_strings=images,
        )
        current = json.loads(
            self.runtime._helm(
                "status", self.RELEASE, "-n", self.NAMESPACE, "-o", "json"
            )
        )["version"]
        assert (
            current == self.revision
        ), "Application upgrade changed the middleware release"
        self.runtime._kubectl(
            "-n",
            self.app_namespace,
            "wait",
            "httproute/" + self.APPLICATION + "-api",
            "--for=jsonpath={.status.parents[0].conditions[0].status}=True",
            "--timeout=120s",
        )
        self.checks.append(
            "Isolated business release and SQL database retained independent middleware ownership"
        )
