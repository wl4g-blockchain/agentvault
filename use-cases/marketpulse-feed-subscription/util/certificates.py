"""Real cert-manager issuance for the isolated AgentVault Gateway acceptance."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tarfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import yaml

from util.constant import E2EOtherDefinitions as Project


class E2ECertificates:
    ISSUER = "agentvault-e2e-ca"
    CONTROLLER_RELEASE = "agentvault-cert-manager"

    def __init__(self, runtime, namespace: str):
        self.runtime, self.namespace = runtime, namespace

    @staticmethod
    def authority() -> tuple[bytes, bytes]:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "AgentVault local E2E CA")]
        )
        now = datetime.now(timezone.utc)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=2))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    False, False, False, False, False, True, True, False, False
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        return key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ), certificate.public_bytes(serialization.Encoding.PEM)

    def _ensure_controller(self) -> None:
        resource = self.runtime._kubectl(
            "get", "crd", "issuers.cert-manager.io", "--ignore-not-found", "-o", "json"
        )
        if resource:
            ownership = json.loads(resource)["metadata"].get("annotations", {})
            if (
                ownership.get("meta.helm.sh/release-name"),
                ownership.get("meta.helm.sh/release-namespace"),
            ) != (self.CONTROLLER_RELEASE, self.namespace):
                return
        archive = next(
            (Project.AGENTVAULT_CHART / "charts").glob("authguard-charts-*.tgz")
        )
        root = Project.E2E_ROOT / "reports" / ".runtime" / "authguard-pki"
        root.mkdir(parents=True, exist_ok=True)
        prefix = "authguard-charts/charts/cert-manager/"
        with tarfile.open(archive) as source:
            source.extractall(
                root,
                members=[m for m in source.getmembers() if m.name.startswith(prefix)],
                filter="data",
            )
        chart = root / prefix
        values = {
            "fullnameOverride": self.CONTROLLER_RELEASE,
            "crds": {"enabled": True, "keep": True},
            "global": {"leaderElection": {"namespace": self.namespace}},
        }
        for component in ("controller", "webhook", "cainjector", "startupapicheck"):
            image = f"quay.io/jetstack/cert-manager-{component}:v1.21.3"
            inspection = self.runtime._image_loader.inspect_image(
                self.runtime.docker,
                self.runtime.environment,
                image,
                platform="linux/amd64",
                template="{{.Id}}",
                check=False,
            )
            if inspection.returncode:
                self.runtime._run(
                    [*self.runtime.docker, "pull", "--platform", "linux/amd64", image]
                )
            self.runtime._ensure_cluster_image(image)
            target = (
                values
                if component == "controller"
                else values.setdefault(component, {})
            )
            target.update(
                image={"repository": image.rsplit(":", 1)[0], "tag": "v1.21.3"},
                resources={
                    "requests": {"cpu": "10m", "memory": "32Mi"},
                    "limits": {"cpu": "300m", "memory": "192Mi"},
                },
            )
        file = root / "controller-values.json"
        file.write_text(json.dumps(values))
        self.runtime._helm(
            "upgrade",
            "--install",
            self.CONTROLLER_RELEASE,
            str(chart),
            "-n",
            self.namespace,
            "--create-namespace",
            "-f",
            str(file),
            "--wait",
            "--timeout",
            "5m",
            timeout=330,
        )

    def install(self, private: Path, application_namespace: str) -> Path:
        self._ensure_controller()
        key, certificate = self.authority()
        self.ca_data = base64.b64encode(certificate).decode()
        key_data = base64.b64encode(key).decode()
        for namespace in (self.namespace, application_namespace):
            metadata = {"name": self.ISSUER, "namespace": namespace}
            self.runtime._apply_document(
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": metadata,
                    "type": "kubernetes.io/tls",
                    "data": {"tls.key": key_data, "tls.crt": self.ca_data},
                }
            )
            self.runtime._apply_document(
                {
                    "apiVersion": "cert-manager.io/v1",
                    "kind": "Issuer",
                    "metadata": metadata,
                    "spec": {"ca": {"secretName": self.ISSUER}},
                }
            )
            self.runtime._kubectl(
                "wait",
                "issuer/" + self.ISSUER,
                "-n",
                namespace,
                "--for=condition=Ready",
                "--timeout=120s",
            )
        ca = private / "gateway-ca.pem"
        ca.write_bytes(certificate)
        return ca

    def prepare(
        self, release: str, chart: Path, namespace: str, values: tuple[Path, ...]
    ) -> None:
        rendered = self.runtime._helm(
            "template",
            release,
            str(chart),
            "-n",
            namespace,
            *[arg for value in values for arg in ("-f", str(value))],
        )
        identities = [
            item
            for item in yaml.safe_load_all(rendered)
            if item and item["apiVersion"] == "cert-manager.io/v1"
        ]
        for identity in identities:
            identity["metadata"]["namespace"] = namespace
            self.runtime._apply_document(identity)
            if identity["kind"] == "Certificate":
                secret = identity["spec"]["secretName"]
                current = self.runtime._kubectl(
                    "get",
                    "secret",
                    secret,
                    "-n",
                    namespace,
                    "--ignore-not-found",
                    "-o",
                    "jsonpath={.data.ca\\.crt}",
                )
                if current and current != self.ca_data:
                    self.runtime._kubectl("delete", "secret", secret, "-n", namespace)
                self.runtime._kubectl(
                    "wait",
                    "secret/" + secret,
                    "-n",
                    namespace,
                    "--for=create",
                    "--timeout=90s",
                )
                self.runtime._kubectl(
                    "wait",
                    "secret/" + secret,
                    "-n",
                    namespace,
                    "--for=jsonpath={.data.ca\\.crt}=" + self.ca_data,
                    "--timeout=90s",
                )
        if identities:
            self.runtime._kubectl(
                "wait",
                "certificates",
                "-n",
                namespace,
                "-l",
                "app.kubernetes.io/instance=" + release,
                "--for=condition=Ready",
                "--timeout=180s",
            )
