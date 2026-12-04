from __future__ import annotations

import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import tempfile
import time
from unittest.mock import patch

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
            case.business()
            case.protocol()
            case.browser(stack)
        evidence = {
            "origin": case.origin,
            "authguard_version": "2.3.5",
            "middleware_revision": case.revision,
            "checks": case.checks,
            "screenshots": [
                str(path.relative_to(context.report_root)) for path in case.screenshots
            ],
        }
        path = case.reports / "evidence.json"
        path.write_text(json.dumps(evidence, indent=2))
        return "\n".join(
            [
                "Real AuthGuard 2.3.5, PostgreSQL, Redis, Envoy Gateway and production React remote passed.",
                *[f"- {item}" for item in case.checks],
                f"Evidence: {path}",
            ]
        )

    def identities(self) -> None:
        metadata = self._request("GET", "/.well-known/authn.json")
        assert metadata["version"] == "2" and metadata["bizApp"]["id"] == "agentvault"
        keys = self._request("GET", "/auth/oidc/jwks")
        registered = self._request(
            "POST",
            "/auth/password/register",
            {
                "login": "agentvault-reviewer",
                "password": self.password,
                "displayName": "AgentVault local reviewer",
            },
        )
        self.user = registered["principal"]["principalId"]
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
        self.config["authn"]["oidc"]["clients"]["agentvault-worker"] = {
            "grantTypes": ["client_credentials"],
            "tokenEndpointAuthMethod": "private_key_jwt",
            "principalId": self.worker,
            "audience": "authguard",
            "scopes": ["api"],
            "tokenTtl": "60s",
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
        child["authn"]["canonical_jwt"]["local_jwks"] = {"inline": json.dumps(keys)}
        self._install()
        # A middleware upgrade restores its declared HTTP listener; reapply local TLS.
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

    def protocol(self) -> None:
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
            client = AuthguardAuthnClient.from_env()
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
        page.get_by_test_id("login-id").fill("agentvault-reviewer")
        page.get_by_test_id("login-password").fill(self.password)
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
