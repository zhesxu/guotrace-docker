"""In-memory pickup identity code fetching for Taobao/Cainiao, Pinduoduo, and JD.

Identity codes, phone numbers, and real-name details are never logged or persisted.
"""

from __future__ import annotations

import json
import re
from typing import Any

from aiohttp import ClientError, ClientSession

from .api import (
    CainiaoAuthError,
    CainiaoClient,
    CainiaoConnectionError,
    CainiaoError,
    CainiaoRateLimitError,
    CainiaoResponseError,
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


async def _pdd_post(
    session: ClientSession,
    path: str,
    uid: str,
    access_token: str,
    cookie: str,
    body: dict[str, Any],
) -> dict[str, Any]:
    url = f"https://mobile.yangkeduo.com/proxy/api/api/{path}?pdduid={uid}"
    headers = {
        "User-Agent": _MOBILE_UA,
        "Referer": "https://mobile.yangkeduo.com/orders.html",
        "Origin": "https://mobile.yangkeduo.com",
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
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise CainiaoResponseError("拼多多接口未返回有效 JSON") from err
    if not isinstance(data, dict):
        raise CainiaoResponseError("拼多多响应结构无效")
    err_code = data.get("error_code")
    if err_code in (40001, 40002, 43001):
        raise CainiaoAuthError("拼多多登录已过期，请重新登录")
    if err_code == 54001:
        raise CainiaoRateLimitError("拼多多触发安全校验，请稍后再试")
    return data


async def fetch_pdd_identity(session: ClientSession, cookie: str) -> dict[str, Any]:
    """Fetch a Pinduoduo pickup identity code."""
    cookies = parse_cookie_header(cookie)
    uid = cookies.get("pdd_user_id") or cookies.get("pdduid") or ""
    access_token = cookies.get("PDDAccessToken") or ""
    if not uid or not access_token:
        raise CainiaoAuthError("拼多多登录信息不完整，请重新登录")

    try:
        pre = await _pdd_post(
            session,
            "apoc/binding/mobile/dsd/fast/bind/c/mobile/pre/check",
            uid,
            access_token,
            cookie,
            {},
        )
        pre_res = _mapping(pre.get("result")) or pre
        if pre_res.get("has_binding_express_mobile") is False:
            raise IdentityNotice("拼多多需先绑定收快递的手机号，才有身份码。")
    except (CainiaoAuthError, IdentityNotice):
        raise
    except CainiaoError:
        # Pre-check is advisory; proceed to code generation if pre-check is unavailable.
        pass

    data = await _pdd_post(
        session,
        "express_trackbox/generate_identification_code",
        uid,
        access_token,
        cookie,
        {"entry_source": "APP"},
    )
    result = _mapping(data.get("result")) or data
    code = str(result.get("identification_code") or "").strip()
    if not code:
        hint = str(result.get("error_msg") or data.get("error_msg") or "").strip()
        raise IdentityNotice(hint or "拼多多暂未返回身份码，可能触发临时风控，请稍后再试。")
    try:
        expire_ms = int(result.get("expire_mills") or 600000)
    except (TypeError, ValueError):
        expire_ms = 600000
    seconds = max(60, expire_ms // 1000)
    phone = mask_phone(json.dumps(result.get("mobile_info") or "", ensure_ascii=False))
    return {
        "platform": "pdd",
        "code": code,
        "seconds": seconds,
        "phone": phone,
        "use": _USE_LABELS["pdd"],
    }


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
) -> dict[str, Any]:
    """Dispatch identity code lookup for a supported account."""
    cookie = str(creds.get("cookie") or "").strip()
    if site in ("taobao", "cainiao"):
        chosen = mode if mode in ("taobao", "cainiao") else site
        return await fetch_taobao_identity(session, cookie, mode=chosen)
    if site == "pdd":
        return await fetch_pdd_identity(session, cookie)
    if site == "jd":
        return await fetch_jd_identity(session, cookie)
    raise IdentityNotice("当前平台暂不支持取件身份码。")
