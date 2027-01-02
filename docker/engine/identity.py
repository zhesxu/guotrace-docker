"""In-memory pickup identity code fetching for Taobao/Cainiao, Pinduoduo, and JD.

Identity codes, phone numbers, and real-name details are never logged or persisted.
"""

from __future__ import annotations

import asyncio
from html import unescape
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from aiohttp import ClientError, ClientSession

from .api import (
    CainiaoAuthError,
    CainiaoClient,
    CainiaoConnectionError,
    CainiaoError,
    CainiaoRateLimitError,
    CainiaoResponseError,
    CainiaoVerificationRequired,
    parse_cookie_header,
)
from .const import DEFAULT_USER_AGENT

_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)

_PHONE_RE = re.compile(r"1\d{2}[\d*＊•]{4}\d{4}")

_USE_LABELS = {
    "taobao": "适用于菜鸟驿站及淘宝合作代收点",
    "cainiao": "适用于菜鸟驿站",
    "pdd": "适用于多多驿站及拼多多合作代收点",
    "jd": "适用于京东快递服务站",
}


class IdentityNotice(CainiaoError):
    """User-facing message when a platform declines to issue an identity code."""


def mask_phone(text: str) -> str:
    """Extract and mask the first Chinese mobile number found in text."""
    match = _PHONE_RE.search(str(text or ""))
    if not match:
        return ""
    raw = match.group(0)
    return f"{raw[:3]}****{raw[-4:]}"


def mask_id_card(value: str) -> str:
    """Mask an ID card number down to its first and last characters."""
    text = str(value or "").strip()
    if len(text) < 4:
        return ""
    return f"{text[0]}{'*' * min(12, len(text) - 2)}{text[-1]}"


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    return value if isinstance(value, dict) else {}


def _extract_taobao_model(root: dict[str, Any]) -> dict[str, Any]:
    data = _mapping(root.get("data"))
    for candidate in (
        _mapping(data.get("model")),
        _mapping(_mapping(data.get("data")).get("model")),
        _mapping(data.get("data")),
        _mapping(data.get("result")),
        data,
    ):
        if candidate.get("identityCode") or candidate.get("msgInfo") or "certificated" in candidate:
            return candidate
    return data


async def _fetch_taobao_phone(client: CainiaoClient) -> str:
    try:
        root = await client._async_call("mtop.com.cainiao.pickup.user.get", {})
    except CainiaoError:
        return ""
    data = _mapping(root.get("data"))
    for candidate in (
        data,
        _mapping(data.get("model")),
        _mapping(data.get("data")),
        _mapping(data.get("result")),
    ):
        phone = mask_phone(str(candidate.get("mobile") or candidate.get("phone") or ""))
        if phone:
            return phone
    return ""


async def fetch_taobao_identity(
    session: ClientSession,
    cookie: str,
    *,
    mode: str = "taobao",
) -> dict[str, Any]:
    """Fetch a Taobao or Cainiao pickup identity code via MTOP."""
    kind = "cainiao" if mode == "cainiao" else "taobao"
    client = CainiaoClient(session, cookie, user_agent=DEFAULT_USER_AGENT)
    if kind == "cainiao":
        root = await client._async_call(
            "mtop.cainiao.nbpickup.identitycode.get",
            {"appName": "GUOGUO", "verifyVersion": "V2"},
        )
        model = _extract_taobao_model(root)
        code = str(model.get("identityCode") or "").strip()
        if not code:
            msg = _mapping(model.get("msgInfo"))
            hint = str(msg.get("content") or msg.get("title") or "").strip()
            raise IdentityNotice(hint or "菜鸟暂未返回身份码，请确认已在菜鸟或淘宝开通身份码。")
        try:
            seconds = max(60, int(model.get("expireTime") or 600))
        except (TypeError, ValueError):
            seconds = 600
        phone = mask_phone(str(model.get("mobile") or model.get("phone") or ""))
        if not phone:
            phone = await _fetch_taobao_phone(client)
        return {
            "platform": "cainiao",
            "code": code,
            "seconds": seconds,
            "phone": phone,
            "use": _USE_LABELS["cainiao"],
        }

    root = await client._async_call("mtop.cainiao.pickup.identity.getIdentityMessage", {})
    model = _extract_taobao_model(root)
    code = str(model.get("identityCode") or "").strip()
    if not code:
        if model.get("mobileExists") is False:
            raise IdentityNotice("请先在淘宝或菜鸟绑定收件手机号后再获取身份码。")
        if model.get("certificated") is False:
            raise IdentityNotice("请先在淘宝或菜鸟完成实名认证后再获取身份码。")
        msg = _mapping(model.get("msgInfo"))
        hint = str(msg.get("content") or msg.get("title") or "").strip()
        raise IdentityNotice(hint or "淘宝暂未返回身份码，请确认已在淘宝开启身份码授权，或切换到「菜鸟身份码」试试。")
    phone = mask_phone(str(model.get("mobile") or model.get("phone") or ""))
    if not phone:
        phone = await _fetch_taobao_phone(client)
    return {
        "platform": "taobao",
        "code": code,
        "seconds": 180,
        "phone": phone,
        "use": _USE_LABELS["taobao"],
    }


def _render_pdd_identity(
    uid: str,
    access_token: str,
    cookies: dict[str, str],
    *,
    profile: str = "",
) -> dict[str, Any]:
    """Run the isolated headless Chromium worker to read the official PDD identity-code page."""
    if not sys.platform.startswith("linux"):
        return {"state": "unsupported"}
    try:
        if not Path("/usr/bin/python3").is_file() or not Path("/usr/bin/chromium").is_file():
            return {"state": "unsupported"}
        privileges: dict[str, Any] = {}
        if os.geteuid() == 0:
            import pwd
            account = pwd.getpwnam("nobody")
            privileges = {"user": account.pw_uid, "group": account.pw_gid, "extra_groups": []}
        worker = "\n".join(
            Path(__file__).with_name(name).read_text(encoding="utf-8")
            for name in ("browser.py", "pdd_render.py")
        ) + "\nrun_worker(read_identity)\n"
        options: dict[str, Any] = {
            "site": "pdd",
            "uid": uid,
            "token": access_token,
            "cookies": cookies,
            "ua": _MOBILE_UA,
        }
        if profile and re.fullmatch(r"[a-f0-9]{64}", profile):
            from .providers import _profile_parent
            try:
                options["profile"] = profile
                options["profile_parent"] = _profile_parent(
                    privileges.get("user", os.geteuid()),
                    privileges.get("group", os.getegid()),
                )
            except (OSError, ValueError):
                options.pop("profile", None)
                options.pop("profile_parent", None)
        with subprocess.Popen(
            ["/usr/bin/python3", "-I", "-c", worker],
            cwd="/tmp",
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            **privileges,
        ) as proc:
            payload = json.dumps(options).encode("utf-8")
            try:
                output, _ = proc.communicate(input=payload, timeout=35)
                if proc.returncode == 0 and len(output) <= 1024 * 1024:
                    return _mapping(json.loads(output))
            except subprocess.TimeoutExpired:
                pass
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        proc.kill()
    except (OSError, subprocess.SubprocessError, KeyError, ValueError):
        pass
    return {"state": "unavailable"}


def _parse_pdd_payload(raw: bytes) -> dict[str, Any]:
    """Parse PDD JSON or XML/H5Response payloads returned by api.pinduoduo.com."""
    text = raw.decode("utf-8", errors="replace").strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for tag in ("RESULT", "result", "DATA", "data", "DATA_JSON", "body"):
        match = re.search(rf"<{tag}>([\s\S]*?)</{tag}>", text, re.I)
        if match:
            nested = unescape(match.group(1).strip())
            try:
                parsed = json.loads(nested)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    extracted: dict[str, Any] = {}
    for field in ("identification_code", "expire_mills", "mobile_info_desc", "error_code", "error_msg"):
        match = re.search(rf"<{field}>([^<]+)</{field}>", text, re.I)
        if match:
            extracted[field] = unescape(match.group(1).strip())
    if extracted:
        return {"result": extracted}
    plain = re.sub(r"<[^>]*>", " ", text)
    if "登录" in plain or "验证" in plain:
        raise CainiaoAuthError("拼多多会话失效或需要官方安全验证")
    raise CainiaoResponseError("拼多多接口未返回有效 JSON")


async def _pdd_post(
    session: ClientSession,
    path: str,
    uid: str,
    access_token: str,
    cookie: str,
    body: dict[str, Any],
    *,
    use_api_host: bool = False,
) -> dict[str, Any]:
    if use_api_host:
        url = f"https://api.pinduoduo.com/api/{path}"
        headers = {
            "User-Agent": _MOBILE_UA,
            "Referer": "https://m.pinduoduo.net/mdkd/package?pr_page_from=scheme&tab=ID_CODE",
            "Accept": "application/json",
            "Content-Type": "application/json;charset=UTF-8",
            "AccessToken": access_token,
            "Cookie": cookie,
        }
    else:
        url = f"https://mobile.yangkeduo.com/proxy/api/api/{path}?pdduid={uid}"
        headers = {
            "User-Agent": _MOBILE_UA,
            "Referer": "https://mobile.yangkeduo.com/orders.html",
            "Origin": "https://mobile.yangkeduo.com",
            "Accept": "application/json",
            "Content-Type": "application/json;charset=UTF-8",
            "AccessToken": access_token,
            "Cookie": cookie,
        }
    try:
        async with session.post(url, headers=headers, json=body, allow_redirects=False) as resp:
            raw = await resp.read()
            if resp.status == 429:
                raise CainiaoRateLimitError("拼多多接口暂时限流")
            if resp.status in (401, 403):
                raise CainiaoAuthError("拼多多登录已过期，请重新登录")
            if resp.status != 200:
                raise CainiaoConnectionError(f"拼多多接口 HTTP {resp.status}")
    except CainiaoError:
        raise
    except (ClientError, TimeoutError) as err:
        raise CainiaoConnectionError("连接拼多多接口失败") from err
    data = _parse_pdd_payload(raw)
    err_code = str(data.get("error_code") or "").strip()
    if err_code in ("40001", "40002", "43001"):
        raise CainiaoAuthError("拼多多登录已过期，请重新登录")
    if err_code == "54001":
        raise CainiaoVerificationRequired("拼多多要求安全验证，请在官方页面完成验证后重试")
    return data


def _build_pdd_result(result: dict[str, Any], *, phone_override: str = "") -> dict[str, Any] | None:
    code = str(result.get("identification_code") or "").strip()
    if not code:
        return None
    try:
        expire_ms = int(result.get("expire_mills") or 600000)
    except (TypeError, ValueError):
        expire_ms = 600000
    seconds = max(60, expire_ms // 1000)
    mobile_info = result.get("mobile_info")
    phone = mask_phone(
        phone_override
        or str(result.get("mobile_info_desc") or "")
        or (json.dumps(mobile_info, ensure_ascii=False) if mobile_info else "")
    )
    return {
        "platform": "pdd",
        "code": code,
        "seconds": seconds,
        "phone": phone,
        "use": _USE_LABELS["pdd"],
    }


async def fetch_pdd_identity(
    session: ClientSession,
    cookie: str,
    *,
    access_token: str = "",
    profile: str = "",
) -> dict[str, Any]:
    """Fetch a Pinduoduo pickup identity code via direct APIs, falling back to headless Chromium."""
    cookies = parse_cookie_header(cookie)
    uid = cookies.get("pdd_user_id") or cookies.get("pdduid") or ""
    token = str(access_token or "").strip() or cookies.get("PDDAccessToken") or ""
    if not token:
        raise CainiaoAuthError("拼多多登录信息不完整，请重新登录")

    direct_err: CainiaoError | None = None
    auth_err: CainiaoAuthError | None = None

    # Layer 1: Same-origin mobile.yangkeduo.com/proxy/api endpoint + mobile binding pre-check.
    # Direct API calls without browser risk signatures frequently return 401/403/40001;
    # record auth errors instead of failing early so Layer 2 and headless Chromium can run.
    if uid:
        try:
            pre = await _pdd_post(
                session,
                "apoc/binding/mobile/dsd/fast/bind/c/mobile/pre/check",
                uid,
                token,
                cookie,
                {},
                use_api_host=False,
            )
            pre_res = _mapping(pre.get("result")) or pre
            if pre_res.get("has_binding_express_mobile") is False:
                raise IdentityNotice("拼多多需先绑定收快递的手机号，才有身份码。")
        except IdentityNotice:
            raise
        except CainiaoAuthError as err:
            auth_err = err
        except CainiaoError:
            pass

        try:
            data = await _pdd_post(
                session,
                "express_trackbox/generate_identification_code",
                uid,
                token,
                cookie,
                {"entry_source": "APP"},
                use_api_host=False,
            )
            built = _build_pdd_result(_mapping(data.get("result")) or data)
            if built:
                return built
            result = _mapping(data.get("result")) or data
            hint = str(result.get("error_msg") or data.get("error_msg") or "").strip()
            direct_err = IdentityNotice(hint or "拼多多暂未返回身份码，可能触发临时风控，请稍后再试。")
        except CainiaoAuthError as err:
            auth_err = err
        except CainiaoError as err:
            direct_err = err

    # Layer 2: Direct api.pinduoduo.com endpoint (works for App-issued PDDAccessToken).
    try:
        data = await _pdd_post(
            session,
            "express_trackbox/generate_identification_code",
            uid,
            token,
            cookie,
            {"entry_source": "APP"},
            use_api_host=True,
        )
        built = _build_pdd_result(_mapping(data.get("result")) or data)
        if built:
            return built
    except CainiaoAuthError as err:
        auth_err = auth_err or err
    except CainiaoError as err:
        direct_err = direct_err or err

    # Layer 3: Isolated headless Chromium opening the official /mdkd/package?tab=ID_CODE page.
    rendered = await asyncio.to_thread(_render_pdd_identity, uid, token, cookies, profile=profile)
    state = rendered.get("state")
    if state == "ok":
        built = _build_pdd_result(
            {
                "identification_code": rendered.get("code"),
                "expire_mills": rendered.get("expire_mills"),
                "mobile_info": rendered.get("mobile_info"),
                "mobile_info_desc": rendered.get("mobile_info_desc"),
            },
            phone_override=str(rendered.get("phone") or ""),
        )
        if built:
            return built
    if state == "bind_phone":
        raise IdentityNotice("拼多多需先绑定收快递的手机号，才有身份码。")
    if state == "login":
        raise CainiaoAuthError("拼多多登录已过期，请重新登录")
    if state == "check":
        raise CainiaoVerificationRequired("拼多多要求安全验证，请先在官方页面完成验证后再试。")
    raise direct_err or auth_err or CainiaoConnectionError("拼多多身份码暂时不可用，请稍后再试。")


async def fetch_jd_identity(session: ClientSession, cookie: str) -> dict[str, Any]:
    """Fetch a JD Express pickup identity code."""
    if not parse_cookie_header(cookie):
        raise CainiaoAuthError("京东登录信息为空，请重新登录")
    url = "https://lop-proxy.jd.com/generateIdentityCode"
    headers = {
        "User-Agent": _MOBILE_UA,
        "Origin": "https://convenient-h5.jd.com",
        "Referer": "https://convenient-h5.jd.com/",
        "Cookie": cookie,
        "Content-Type": "application/json;charset=UTF-8",
        "LOP-DN": "convenient-h5.jd.com",
        "AppParams": '{"appid":"2410","ticket_type":"m"}',
        "ClientInfo": '{"client":"m"}',
    }
    try:
        async with session.post(
            url,
            headers=headers,
            json=[{"source": "ConvenientH5", "jdPin": -1}],
            allow_redirects=False,
        ) as resp:
            raw = await resp.read()
            if resp.status == 429:
                raise CainiaoRateLimitError("京东接口暂时限流")
            if resp.status in (401, 403):
                raise CainiaoAuthError("京东登录已过期，请重新登录")
            if resp.status != 200:
                raise CainiaoConnectionError(f"京东接口 HTTP {resp.status}")
    except CainiaoError:
        raise
    except (ClientError, TimeoutError) as err:
        raise CainiaoConnectionError("连接京东接口失败") from err

    try:
        root = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise CainiaoResponseError("京东接口未返回有效 JSON") from err
    if not isinstance(root, dict):
        raise CainiaoResponseError("京东响应结构无效")

    err_resp = _mapping(root.get("error_response"))
    if err_resp:
        err_msg = str(err_resp.get("zh_desc") or err_resp.get("en_desc") or "").strip()
        if any(k in err_msg.lower() for k in ("login", "登录", "auth", "token")):
            raise CainiaoAuthError("京东登录已过期，请重新登录")
        raise IdentityNotice(err_msg or "京东暂未返回身份码，请稍后再试。")

    data = _mapping(root.get("data")) or root
    code = str(data.get("identityCode") or "").strip()
    if not code:
        msg = str(root.get("msg") or root.get("message") or data.get("msg") or "").strip()
        if any(k in msg.lower() for k in ("login", "登录", "未登", "过期")):
            raise CainiaoAuthError("京东登录已过期，请重新登录")
        raise IdentityNotice(msg or "京东暂未返回身份码，请确认已在京东手机端登录。")
    try:
        seconds = max(60, int(data.get("expirationTime") or 1200))
    except (TypeError, ValueError):
        seconds = 1200
    phone = mask_phone(str(data.get("phone") or ""))
    return {
        "platform": "jd",
        "code": code,
        "seconds": seconds,
        "phone": phone,
        "use": _USE_LABELS["jd"],
    }


async def fetch_identity_code(
    session: ClientSession,
    site: str,
    creds: dict[str, Any],
    *,
    mode: str = "",
    profile: str = "",
) -> dict[str, Any]:
    """Dispatch identity code lookup for a supported account."""
    cookie = str(creds.get("cookie") or "").strip()
    if site in ("taobao", "cainiao"):
        chosen = mode if mode in ("taobao", "cainiao") else site
        return await fetch_taobao_identity(session, cookie, mode=chosen)
    if site == "pdd":
        return await fetch_pdd_identity(
            session,
            cookie,
            access_token=str(creds.get("access_token") or ""),
            profile=profile,
        )
    if site == "jd":
        return await fetch_jd_identity(session, cookie)
    raise IdentityNotice("当前平台暂不支持取件身份码。")
