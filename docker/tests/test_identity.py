"""Unit tests for Taobao/Cainiao, Pinduoduo, and JD pickup identity codes."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import types
import unittest

DOCKER_DIR = Path(__file__).resolve().parents[1]
if str(DOCKER_DIR) not in sys.path:
    sys.path.insert(0, str(DOCKER_DIR))


def _ensure_stubs() -> None:
    if "aiohttp" in sys.modules:
        return
    aio = types.ModuleType("aiohttp")
    aio.ClientError = Exception
    aio.ClientSession = object
    sys.modules["aiohttp"] = aio


_ensure_stubs()

from engine.api import CainiaoAuthError  # noqa: E402
from engine.identity import (  # noqa: E402
    IdentityNotice,
    fetch_identity_code,
    mask_id_card,
    mask_phone,
)


class _FakeResp:
    def __init__(self, payload: dict, status: int = 200, headers: dict | None = None) -> None:
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.status = status
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def read(self) -> bytes:
        return self._raw


class _FakeSession:
    def __init__(self, routes: list[tuple[str, _FakeResp]]) -> None:
        self._routes = routes
        self.calls: list[tuple[str, str]] = []

    def _match(self, method: str, url: str) -> _FakeResp:
        self.calls.append((method, url))
        for needle, resp in self._routes:
            if needle in url:
                return resp
        raise AssertionError(f"Unexpected request: {method} {url}")

    def get(self, url: str, **kwargs):
        return self._match("GET", url)

    def post(self, url: str, **kwargs):
        return self._match("POST", url)


class IdentityTests(unittest.IsolatedAsyncioTestCase):
    def test_masking(self) -> None:
        self.assertEqual(mask_phone("mobile: 13812345678"), "138****5678")
        self.assertEqual(mask_phone("139****9876"), "139****9876")
        self.assertEqual(mask_phone("no phone"), "")
        self.assertEqual(mask_id_card("310101199001011234"), "3************4")

    async def test_taobao_and_cainiao_identity(self) -> None:
        session = _FakeSession([
            (
                "getidentitymessage",
                _FakeResp({
                    "ret": ["SUCCESS::调用成功"],
                    "data": {"model": {"identityCode": "889900112233"}},
                }),
            ),
            (
                "pickup.user.get",
                _FakeResp({
                    "ret": ["SUCCESS::调用成功"],
                    "data": {"mobile": "13800138000"},
                }),
            ),
            (
                "nbpickup.identitycode.get",
                _FakeResp({
                    "ret": ["SUCCESS::调用成功"],
                    "data": {"identityCode": "776655443322", "expireTime": 600},
                }),
            ),
        ])
        cookie = "unb=12345; _m_h5_tk=abcdef_1700000000; _m_h5_tk_enc=xyz"
        tb = await fetch_identity_code(session, "taobao", {"cookie": cookie}, mode="taobao")
        self.assertEqual(tb["platform"], "taobao")
        self.assertEqual(tb["code"], "889900112233")
        self.assertEqual(tb["seconds"], 180)
        self.assertEqual(tb["phone"], "138****8000")

        cn = await fetch_identity_code(session, "taobao", {"cookie": cookie}, mode="cainiao")
        self.assertEqual(cn["platform"], "cainiao")
        self.assertEqual(cn["code"], "776655443322")
        self.assertEqual(cn["seconds"], 600)
        self.assertEqual(cn["phone"], "138****8000")

    async def test_pdd_identity_success_and_unbound(self) -> None:
        session = _FakeSession([
            ("pre/check", _FakeResp({"result": {"has_binding_express_mobile": True}})),
            (
                "generate_identification_code",
                _FakeResp({
                    "result": {
                        "identification_code": "PDD99887766",
                        "expire_mills": 600000,
                        "mobile_info": {"mobile": "13911112222"},
                    }
                }),
            ),
        ])
        cookie = "pdd_user_id=98765; PDDAccessToken=tok123"
        out = await fetch_identity_code(session, "pdd", {"cookie": cookie})
        self.assertEqual(out["platform"], "pdd")
        self.assertEqual(out["code"], "PDD99887766")
        self.assertEqual(out["seconds"], 600)
        self.assertEqual(out["phone"], "139****2222")

        unbound = _FakeSession([
            ("api.pinduoduo.com", _FakeResp({}, status=424)),
            ("pre/check", _FakeResp({"result": {"has_binding_express_mobile": False}})),
        ])
        with self.assertRaises(IdentityNotice):
            await fetch_identity_code(unbound, "pdd", {"cookie": cookie})

    async def test_pdd_identity_xml_wrapper(self) -> None:
        raw_xml = (
            b"<H5Response><RESULT>"
            b'{"identification_code":"PDD_XML_7788","expire_mills":300000,"mobile_info_desc":"137****6655"}'
            b"</RESULT></H5Response>"
        )
        resp = _FakeResp({})
        resp._raw = raw_xml
        session = _FakeSession([
            ("mobile.yangkeduo.com", _FakeResp({}, status=424)),
            ("api.pinduoduo.com", resp),
        ])
        out = await fetch_identity_code(session, "pdd", {"cookie": "pdd_user_id=1; PDDAccessToken=t1"})
        self.assertEqual(out["code"], "PDD_XML_7788")
        self.assertEqual(out["seconds"], 300)
        self.assertEqual(out["phone"], "137****6655")

    async def test_pdd_identity_browser_fallback(self) -> None:
        from unittest.mock import patch
        from engine.api import CainiaoVerificationRequired

        blocked = _FakeSession([
            ("pre/check", _FakeResp({}, status=424)),
            ("generate_identification_code", _FakeResp({}, status=424)),
        ])
        cookie = "pdd_user_id=98765; PDDAccessToken=tok123"

        with patch(
            "engine.identity._render_pdd_identity",
            return_value={
                "state": "ok",
                "code": "PDD_WEB_123456",
                "expire_mills": 600000,
                "mobile_info": {"mobile": "13800138000"},
            },
        ):
            out = await fetch_identity_code(blocked, "pdd", {"cookie": cookie})
        self.assertEqual(out["platform"], "pdd")
        self.assertEqual(out["code"], "PDD_WEB_123456")
        self.assertEqual(out["seconds"], 600)
        self.assertEqual(out["phone"], "138****8000")

        with patch("engine.identity._render_pdd_identity", return_value={"state": "bind_phone"}):
            with self.assertRaises(IdentityNotice):
                await fetch_identity_code(blocked, "pdd", {"cookie": cookie})

        with patch("engine.identity._render_pdd_identity", return_value={"state": "login"}):
            with self.assertRaises(CainiaoAuthError):
                await fetch_identity_code(blocked, "pdd", {"cookie": cookie})

        with patch("engine.identity._render_pdd_identity", return_value={"state": "check"}):
            with self.assertRaises(CainiaoVerificationRequired):
                await fetch_identity_code(blocked, "pdd", {"cookie": cookie})

        # Direct APIs returning 401/403 or 40001 must still fall through to headless Chromium.
        direct_auth_rejected = _FakeSession([
            ("pre/check", _FakeResp({"error_code": 40001})),
            ("generate_identification_code", _FakeResp({"error_code": 40001}, status=401)),
        ])
        with patch(
            "engine.identity._render_pdd_identity",
            return_value={
                "state": "ok",
                "code": "PDD_BROWSER_FALLBACK",
                "expire_mills": 600000,
                "mobile_info_desc": "136****1234",
            },
        ):
            out = await fetch_identity_code(direct_auth_rejected, "pdd", {"cookie": cookie})
        self.assertEqual(out["code"], "PDD_BROWSER_FALLBACK")
        self.assertEqual(out["phone"], "136****1234")

        with patch("engine.identity._render_pdd_identity", return_value={"state": "unavailable"}):
            with self.assertRaises(CainiaoAuthError):
                await fetch_identity_code(direct_auth_rejected, "pdd", {"cookie": cookie})

    async def test_jd_identity_success_and_expired(self) -> None:
        session = _FakeSession([
            (
                "generateIdentityCode",
                _FakeResp({
                    "data": {
                        "identityCode": "JD1122334455",
                        "expirationTime": 1200,
                        "phone": "18600009999",
                    }
                }),
            ),
        ])
        out = await fetch_identity_code(session, "jd", {"cookie": "pt_pin=alice; pt_key=k1"})
        self.assertEqual(out["platform"], "jd")
        self.assertEqual(out["code"], "JD1122334455")
        self.assertEqual(out["seconds"], 1200)
        self.assertEqual(out["phone"], "186****9999")

        expired = _FakeSession([
            ("generateIdentityCode", _FakeResp({"error_response": {"zh_desc": "用户未登录"}})),
        ])
        with self.assertRaises(CainiaoAuthError):
            await fetch_identity_code(expired, "jd", {"cookie": "pt_pin=alice; pt_key=k1"})

    def test_pdd_import_preserves_full_cookie_jar(self) -> None:
        from engine.api import parse_cookie_header
        from engine.web_login import import_session

        raw = "PDDAccessToken=tok123; pdd_user_id=98765; pdd_user_uin=UIN99; api_uid=API88; _nano_fp=FP77"
        creds = import_session("pdd", raw)
        parsed = parse_cookie_header(creds["cookie"])
        self.assertEqual(creds["access_token"], "tok123")
        self.assertEqual(parsed["PDDAccessToken"], "tok123")
        self.assertEqual(parsed["pdd_user_id"], "98765")
        self.assertEqual(parsed["pdd_user_uin"], "UIN99")
        self.assertEqual(parsed["api_uid"], "API88")
        self.assertEqual(parsed["_nano_fp"], "FP77")

    async def test_pdd_identity_passes_profile_to_browser_fallback(self) -> None:
        from unittest.mock import patch

        blocked = _FakeSession([
            ("pre/check", _FakeResp({}, status=424)),
            ("generate_identification_code", _FakeResp({}, status=424)),
        ])
        cookie = "pdd_user_id=98765; PDDAccessToken=tok123"
        prof = "a" * 64
        with patch(
            "engine.identity._render_pdd_identity",
            return_value={"state": "ok", "code": "PDD_PROF_1", "expire_mills": 600000},
        ) as mock_render:
            out = await fetch_identity_code(blocked, "pdd", {"cookie": cookie}, profile=prof)
        self.assertEqual(out["code"], "PDD_PROF_1")
        mock_render.assert_called_once()
        self.assertEqual(mock_render.call_args.kwargs.get("profile"), prof)

    def test_pdd_browser_login_prefers_newest_token_on_reused_profile(self) -> None:
        # Simulate a reused profile with a stale PDDAccessToken listed before the freshly issued one.
        rows = [
            {"name": "PDDAccessToken", "value": "OLD_EXPIRED_TOKEN", "expires": 1700000100},
            {"name": "pdd_user_id", "value": "98765", "expires": 1700000100},
            {"name": "PDDAccessToken", "value": "NEW_FRESH_TOKEN", "expires": 1800000900},
            {"name": "api_uid", "value": "API_UID_1", "expires": 1800000900},
        ]
        # Import browser_login without requiring playwright/qrcode in unit tests.
        import ast
        from engine.web_login import import_session

        src = (DOCKER_DIR / "workspace.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn_node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "browser_login")
        ns = {"import_session": import_session}
        exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "workspace.py", "exec"), ns)
        creds = ns["browser_login"]("pdd", rows)
        self.assertEqual(creds["access_token"], "NEW_FRESH_TOKEN")
        self.assertIn("PDDAccessToken=NEW_FRESH_TOKEN", creds["cookie"])
        self.assertIn("api_uid=API_UID_1", creds["cookie"])


if __name__ == "__main__":
    unittest.main()
