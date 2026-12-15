from __future__ import annotations

import base64
import http.client
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import ssl
import urllib.error
import urllib.request
import tempfile
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import pyotp

from cryptography.hazmat.primitives.asymmetric import rsa
from playwright.sync_api import expect, sync_playwright
from sdk.authn import AuthguardAuthnClient
import yaml

from util.authguard import E2EAuthguardDeployment
from verifier.context import VerificationContext
from verifier.infra.s00_infrastructure import (
    AGENTVAULT_CHART,
    AGENTVAULT_NAMESPACE,
    AGENTVAULT_VALUES,
    E2ES00InfrastructureVerifier as Infra,
)


class E2ES18AuthguardIntegrationVerifier(E2EAuthguardDeployment):
    @staticmethod
    def deploy(context: VerificationContext) -> None:
        if context.deployer != "kubernetes":
            raise ValueError(
                "authguard validates the Helm/Gateway integration; select --deployer kubernetes"
            )
        context.require("purchase")

    @staticmethod
    def init(context: VerificationContext) -> None:
        Infra.session(context)

    @classmethod
    def verify(cls, context: VerificationContext) -> str:
        case = cls(
            context,
            Infra.session(context),
            AGENTVAULT_CHART,
            AGENTVAULT_NAMESPACE,
            AGENTVAULT_VALUES,
        )
        with ExitStack() as stack:
            directory = stack.enter_context(
                tempfile.TemporaryDirectory(prefix="agentvault-authguard-")
            )
            case.private = Path(directory)
            original = socket.getaddrinfo
            # DNS mapping only: every HTTP response comes from the real Gateway.
            stack.enter_context(
                patch(
                    "socket.getaddrinfo",
                    side_effect=lambda host, *a, **kw: original(
                        "127.0.0.1" if host == cls.HOST else host, *a, **kw
                    ),
                )
            )
            no_proxy = os.environ.get("NO_PROXY", "") + "," + cls.HOST
            stack.enter_context(
                patch.dict(os.environ, {"NO_PROXY": no_proxy, "no_proxy": no_proxy})
            )
            case.middleware()
            case.gateway(stack)
            case.identities()
            case.entitlement()
            case.business()
            case.protocol()
            case.browser(stack)
        evidence = {
            "origin": case.origin,
            "authguard_version": "4.0.1",
            "middleware_revision": case.revision,
            "checks": case.checks,
            "screenshots": [
                str(path.relative_to(context.report_root)) for path in case.screenshots
            ],
        }
        path = case.reports / "evidence.json"
        path.write_text(json.dumps(evidence, indent=2))
        gallery = case.reports / "index.md"
        gallery.write_text(
            "# AuthGuard browser verification\n\n"
            + "\n\n".join(f"![{shot.stem}]({shot.name})" for shot in case.screenshots)
            + "\n",
            encoding="utf-8",
        )
        return "\n".join(
            [
                "Real AuthGuard 4.0.1, PostgreSQL, Redis, Envoy Gateway and production React remote passed.",
                *[f"- {item}" for item in case.checks],
                f"Evidence: {path.relative_to(context.report_root)}",
                f"Screenshot gallery: {gallery.relative_to(context.report_root)}",
            ]
        )

    def identities(self) -> None:
        metadata = self._request("GET", "/.well-known/authn.json")
        assert metadata["version"] == "2" and metadata["bizApp"]["id"] == "agentvault"
        keys = self._request("GET", "/auth/oidc/jwks")
        invitation = self._request(
            "POST",
            "/auth/management/api/v1/principal-invitations",
            {
                "email": "agentvault-reviewer@example.test",
                "display_name": "AgentVault local reviewer",
            },
            headers={"Authorization": "Bearer " + self.admin_token},
            status=201,
        )
        code = parse_qs(urlsplit(invitation["invitation_url"]).fragment)["code"][0]
        challenge = self._request(
            "POST",
            "/auth/password/activation/challenge",
            {
                "code": code,
                "password": self.password,
                "displayName": "AgentVault local reviewer",
            },
        )
        self.totp = pyotp.parse_uri(challenge["uri"])
        activation = self._request(
            "POST",
            "/auth/password/activation/verify",
            {
                "challengeId": challenge["challengeId"],
                "totp": self.totp.at(time.time() - 30),
            },
        )
        self.user = activation["principal"]["principalId"]
        self.worker = self._workload_principal()
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.worker_key = self.private / "workload.pem"
        self.worker_key.write_bytes(self._key_bytes(key))
        self.worker_key.chmod(0o600)
        numbers = key.public_key().public_numbers()
        encode = (
            lambda value: base64.urlsafe_b64encode(
                value.to_bytes((value.bit_length() + 7) // 8, "big")
            )
            .decode()
            .rstrip("=")
        )
        self.config["authn"]["standalone"]["oidc_server"]["clients"]["agentvault-worker"] = {
            "grant_types": ["client_credentials"],
            "token_endpoint_auth_method": "private_key_jwt",
            "principal_id": self.worker,
            "audience": "authguard",
            "scopes": ["api"],
            "token_ttl": "60s",
            "jwks": {
                "keys": [
                    {
                        "kty": "RSA",
                        "kid": "agentvault-e2e",
                        "alg": "RS256",
                        "use": "sig",
                        "n": encode(numbers.n),
                        "e": encode(numbers.e),
                    }
                ]
            },
            "claims": {
                "tenant_id": "agentvault-e2e",
                "env": "e2e",
                "component": "integration",
            },
        }
        child = self.values["authguard-middleware"]["authguard"]
        child.setdefault("authn", {}).setdefault("canonical_jwt", {})["local_jwks"] = {
            "inline": json.dumps(keys)
        }
        self._install()
        self.resource = (
            "urn:iam:e2e:agentvault:global:agentvault-e2e:workspace/default/client/list"
        )
        self._create(
            "actions",
            {
                "identifier": "agentvault.clients.read",
                "route_matchers": [
                    {
                        "id": "agentvault-clients",
                        "methods": ["GET"],
                        "hosts": [self.HOST],
                        "path": "/api/v1/admin/clients",
                        "resource_urn": self.resource,
                        "parent_urns": [],
                    }
                ],
            },
        )
        role = self._create(
            "roles",
            {
                "name": "AgentVault client reader",
                "action_ids": ["agentvault.clients.read"],
            },
        )
        for principal in (self.user, self.worker):
            self._create(
                "role-bindings",
                {
                    "principal_id": principal,
                    "role_id": role["id"],
                    "effect": "ALLOW",
                    "resource_urn": self.resource,
                    "conditions": {},
                },
            )
        scenarios = "urn:iam:e2e:agentvault:global:agentvault-e2e:workspace/default/scenario/list"
        self._create(
            "actions",
            {
                "identifier": "agentvault.scenarios.read",
                "route_matchers": [
                    {
                        "id": "agentvault-scenarios",
                        "methods": ["GET"],
                        "hosts": [self.HOST],
                        "path": "/api/v1/admin/scenarios",
                        "resource_urn": scenarios,
                        "parent_urns": [],
                    }
                ],
            },
        )
        reader = self._create(
            "roles",
            {
                "name": "AgentVault scenario reader",
                "action_ids": ["agentvault.scenarios.read"],
            },
        )
        self._create(
            "role-bindings",
            {
                "principal_id": self.user,
                "role_id": reader["id"],
                "effect": "ALLOW",
                "resource_urn": scenarios,
                "conditions": {},
            },
        )
        self.revision = json.loads(
            self.runtime._helm(
                "status", self.RELEASE, "-n", self.NAMESPACE, "-o", "json"
            )
        )["version"]

    def entitlement(self) -> None:
        approver = self._entitlement_approver()
        self.enable_entitlement(approver)
        catalog = self.runtime._kubectl(
            "get",
            "configmap",
            f"{self.RELEASE}-entitlement",
            "-n",
            self.NAMESPACE,
            "-o",
            "jsonpath={.data.entitlement\\.yaml}",
        )
        assert "service: agentvault" in catalog
        assert "urn:iam:e2e:global:agentvault:agentvault-e2e:client/*" in catalog
        deployment = json.loads(
            self.runtime._kubectl(
                "get",
                "deployment",
                f"{self.RELEASE}",
                "-n",
                self.NAMESPACE,
                "-o",
                "json",
            )
        )
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        assert any(
            mount.get("mountPath") == "/etc/authz/entitlement.yaml"
            and mount.get("subPath") == "entitlement.yaml"
            for mount in container["volumeMounts"]
        )
        assert any(
            env["name"] == "AUTHGUARD__AUTHZ__ENTITLEMENT__DEFINITIONS_FILE"
            and env["value"] == "/etc/authz/entitlement.yaml"
            for env in container["env"]
        )
        self.checks.append(
            "Resource entitlement enabled with AgentVault L1 catalog and bootstrap approver"
        )

    def protocol(self) -> None:
        gateway = json.loads(
            self.runtime._kubectl(
                "-n", self.NAMESPACE, "get", "gateway", self.RELEASE, "-o", "json"
            )
        )
        assert {
            item["name"]: item["protocol"] for item in gateway["spec"]["listeners"]
        } == {
            "http": "HTTP",
            "https": "HTTPS",
        }, "Middleware upgrades changed the native listeners"
        for url, trust in (
            (self.origin, ssl.create_default_context()),
            (
                f"https://127.0.0.1:{self.PORT}",
                ssl.create_default_context(cafile=str(self.ca)),
            ),
        ):
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=trust),
            )
            try:
                opener.open(url + "/.well-known/authn.json", timeout=5)
            except urllib.error.URLError as error:
                assert isinstance(
                    error.reason, ssl.SSLCertVerificationError
                ), error.reason
            else:
                raise AssertionError("Gateway accepted an untrusted CA or wrong SAN")
        redirect = http.client.HTTPConnection("127.0.0.1", 38082, timeout=5)
        try:
            path = "/api/v1/admin/clients?transport=verify"
            redirect.request("POST", path, headers={"Host": self.HOST})
            response = redirect.getresponse()
            assert (
                response.status == 308
                and response.getheader("Location") == self.origin + path
            )
        finally:
            redirect.close()
        self.checks.append(
            "Real issuance, wrong CA/SAN rejection and method-preserving HTTPS redirect passed"
        )
        self._request("GET", "/api/v1/admin/clients", status=401)
        self._request(
            "GET",
            "/api/v1/admin/clients",
            headers={"x-authguard-context": "forged"},
            status=401,
        )
        with patch.dict(
            os.environ,
            {
                "AUTHGUARD__SDK__AUTHN__TOKEN_ENDPOINT": self.origin
                + "/auth/oidc/token",
                "AUTHGUARD__SDK__AUTHN__CLIENT_ID": "agentvault-worker",
                "AUTHGUARD__SDK__AUTHN__PRIVATE_KEY_FILE": str(self.worker_key),
                "AUTHGUARD__SDK__AUTHN__KEY_ID": "agentvault-e2e",
                "AUTHGUARD__SDK__AUTHN__SCOPE": "api",
                "AUTHGUARD__SDK__AUTHN__TLS_CA_FILE": str(self.ca),
            },
        ):
            entry = AuthguardAuthnClient.from_env()
            client = entry.for_workload_identity()
            assert entry.for_workload_identity() is client
        token = client.get_access_token()
        assert (
            client.get_access_token() == token
        ), "Native SDK token cache did not reuse the token"
        self._request(
            "GET", "/api/v1/admin/clients", headers={"Authorization": "Bearer " + token}
        )
        self._request(
            "GET",
            "/api/v1/admin/wallets",
            headers={"Authorization": "Bearer " + token},
            status=403,
        )
        self.checks.append(
            "Real OIDC SDK private_key_jwt/TLS/cache and Gateway JWT/PDP authorization passed"
        )
        self.checks.append(
            "Missing JWT, forged identity header and ungranted business route were denied"
        )

    def browser(self, stack: ExitStack) -> None:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(
            executable_path=os.getenv("E2E_CHROMIUM_EXECUTABLE"),
            headless=True,
            args=[
                "--proxy-server=direct://",
                "--proxy-bypass-list=*",
                f"--host-resolver-rules=MAP {self.HOST} 127.0.0.1",
            ],
        )
        stack.callback(browser.close)
        context = browser.new_context(
            ignore_https_errors=True, viewport={"width": 1440, "height": 1000}
        )
        page = context.new_page()
        errors, requests = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: requests.append(request.url))
        page.goto(self.origin + "/auth/login?return_to=/clients")
        page.wait_for_function(
            "new URLSearchParams(location.search).get('return_to')?.startsWith('/auth/oidc/authorize?interaction_id=')"
        )
        page.get_by_test_id("login-id").fill("agentvault-reviewer@example.test")
        page.get_by_test_id("login-password").fill(self.password)
        page.get_by_test_id("login-totp").fill(self.totp.now())
        page.get_by_test_id("login-password-submit").click()
        page.wait_for_url(self.origin + "/clients", timeout=60000)
        expect(page.get_by_test_id("client-list")).to_be_visible()
        requests.clear()
        page.reload(wait_until="networkidle")
        expect(page.locator(".error-banner")).to_have_count(0)
        assert not any("authguard-remoteEntry" in url for url in requests)
        self._screenshot(page, "01-business-login")
        header = page.locator("header.topbar")
        style = header.evaluate(
            "el => { const s = getComputedStyle(el); return [s.fontFamily, s.fontSize, s.color, s.backgroundColor] }"
        )
        attributes = page.locator("html").evaluate(
            "el => [...el.attributes].map(a => [a.name, a.value])"
        )
        page.evaluate(
            "window.__agentvaultHeader = document.querySelector('header.topbar')"
        )
        started = time.perf_counter()
        page.get_by_role("link", name="Access Management", exact=True).click()
        expect(page.get_by_test_id("authguard-nav-policy")).to_be_visible(timeout=30000)
        self.checks.append(
            f"Federation cold switch latency: {(time.perf_counter() - started) * 1000:.1f} ms"
        )
        expect(page.get_by_test_id("authguard-management")).to_have_css(
            "display", "grid"
        )
        assert page.locator("aside").count() == 1 and header.count() == 1
        assert page.evaluate(
            "window.__agentvaultHeader === document.querySelector('header.topbar')"
        )
        assert (
            header.evaluate(
                "el => { const s = getComputedStyle(el); return [s.fontFamily, s.fontSize, s.color, s.backgroundColor] }"
            )
            == style
        )
        assert (
            page.locator("html").evaluate(
                "el => [...el.attributes].map(a => [a.name, a.value])"
            )
            == attributes
        )
        page.go_back()
        expect(page.get_by_test_id("client-list")).to_be_visible()
        page.go_forward()
        expect(page.get_by_test_id("authguard-nav-policy")).to_be_visible()
        page.get_by_role("button", name="Profile preferences").click()
        page.get_by_test_id("api-token").fill(self.admin_token)
        page.get_by_test_id("api-token-submit").click()
        page.keyboard.press("Escape")
        for key in ("overview", "policy", "principals", "accountSecurity"):
            page.get_by_test_id("authguard-nav-" + key).click()
            if key == "policy":
                expect(
                    page.get_by_text("agentvault.clients.read", exact=True)
                ).to_be_visible()
            self._screenshot(page, "02-access-" + key)
            page.get_by_test_id("authguard-return").click()
            page.wait_for_url(self.origin + "/clients")
            page.get_by_role("link", name="Access Management", exact=True).click()
            expect(page.get_by_test_id("authguard-nav-policy")).to_be_visible()
        page.get_by_role("button", name="Profile preferences").click()
        page.get_by_test_id("locale-zh_CN").click()
        expect(page.get_by_test_id("authguard-nav-policy")).to_have_text("策略管理")
        page.get_by_test_id("theme-light").click()
        expect(
            page.get_by_test_id("authguard-management").locator("..")
        ).to_have_attribute("data-authguard-theme", "light")
        page.get_by_test_id("theme-dark").click()
        expect(
            page.get_by_test_id("authguard-management").locator("..")
        ).to_have_attribute("data-authguard-theme", "dark")
        page.keyboard.press("Escape")
        page.set_viewport_size({"width": 390, "height": 844})
        self._screenshot(page, "03-access-mobile")
        assert page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"
        )
        page.set_viewport_size({"width": 1440, "height": 1000})
        page.get_by_test_id("authguard-return").click()
        page.wait_for_url(self.origin + "/clients")
        expect(
            page.get_by_role("navigation", name="Primary navigation")
        ).to_be_visible()
        page.get_by_role("button", name="Profile preferences").click()
        page.get_by_test_id("authguard-menu-access-management").click()
        expect(page.get_by_test_id("authguard-nav-policy")).to_be_visible()
        page.evaluate("localStorage.setItem('agentvault.theme', 'system')")
        page.goto(self.origin + "/access-management/policy")
        expect(page.get_by_test_id("authguard-nav-policy")).to_be_visible()
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme)
            expect(page.locator(".app-shell")).to_have_attribute(
                "data-agentvault-theme", scheme
            )
            expect(
                page.get_by_test_id("authguard-management").locator("..")
            ).to_have_attribute("data-authguard-theme", scheme)
        context.clear_cookies(name="authguard_token")
        page.reload()
        expect(page.locator(".authguard-sign-in")).to_be_visible()
        page.locator(".authguard-sign-in").click()
        expect(page.get_by_test_id("authguard-nav-policy")).to_be_visible(timeout=30000)
        self.checks.append(
            "Deep-link reload, light/dark/system synchronization and expired-session SSO recovery passed"
        )
        page.get_by_role("button", name="Profile preferences").click()
        page.get_by_test_id("locale-en_US").click()
        page.get_by_test_id("sign-out").click()
        page.wait_for_url("**/auth/login?return_to=**")
        assert all(cookie["name"] != "authguard_token" for cookie in context.cookies())
        assert not errors, errors
        failure = browser.new_context(
            ignore_https_errors=True, viewport={"width": 1440, "height": 1000}
        )
        failure.route(
            "**/auth/assets/authguard-remoteEntry.js", lambda route: route.abort()
        )
        failed = failure.new_page()
        failed.goto(self.origin + "/")
        failed.get_by_role("link", name="Access Management", exact=True).click()
        expect(failed.get_by_role("alert")).to_be_visible()
        expect(failed.locator("header.topbar")).to_have_count(1)
        failed.get_by_role("button", name="Back to workspace").click()
        expect(
            failed.get_by_role("navigation", name="Primary navigation")
        ).to_be_visible()
        failure.close()
        self.checks.append(
            "Remote-entry network failure retained the host and workspace return"
        )
        self.checks.append(
            "Real browser PKCE login/logout, both federation entries, pages, return and mobile layout passed"
        )

    def _screenshot(self, page, name: str) -> None:
        path = self.reports / (name + ".png")
        page.screenshot(path=str(path), full_page=True, animations="disabled")
        self.screenshots.append(path)
