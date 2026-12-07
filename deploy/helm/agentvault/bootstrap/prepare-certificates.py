#!/usr/bin/env python3
"""Prepare only chart-owned PKI from Helm-rendered YAML before workload installation."""
import argparse
import subprocess
import sys

import yaml


class CertificateBootstrap:
    @staticmethod
    def main() -> None:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--namespace", required=True)
        parser.add_argument("--release", required=True)
        parser.add_argument("--timeout", default="180s")
        args = parser.parse_args()
        identities = [
            item
            for item in yaml.safe_load_all(sys.stdin)
            if item
            and item.get("apiVersion") == "cert-manager.io/v1"
            and item["kind"] in ("Issuer", "ClusterIssuer", "Certificate")
        ]
        if not identities:
            return
        subprocess.run(
            ["kubectl", "apply", "-n", args.namespace, "-f", "-"],
            input=yaml.safe_dump_all(identities),
            text=True,
            check=True,
        )
        subprocess.run(
            [
                "kubectl",
                "wait",
                "certificates",
                "-n",
                args.namespace,
                "-l",
                "app.kubernetes.io/instance=" + args.release,
                "--for=condition=Ready",
                "--timeout=" + args.timeout,
            ],
            check=True,
        )


if __name__ == "__main__":
    CertificateBootstrap.main()
