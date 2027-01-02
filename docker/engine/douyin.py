"""Douyin Mall parcel provider for GuoTrace."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import logging
import re
from typing import Any, Callable
from urllib.parse import quote, unquote

from aiohttp import ClientSession

from .api import (
    CainiaoAuthError,
    CainiaoError,
    CainiaoRateLimitError,
    CainiaoResponseError,
    CainiaoSessionExpired,
    _valid_https_url,
    parse_cookie_header,
)
from .const import CONF_COOKIE, PLATFORM_DOUYIN
from .models import (
    Parcel,
    ParcelSnapshot,
    TrackingEvent,
    scan_time,
)
from .providers import (
    BaseProvider,
    ProviderValidation,
    _now,
    _opaque_account_id,
    _snapshot,
    _valid_tracking,
)

_LOGGER = logging.getLogger(__name__)

_HOME = "https://www.douyin.com/"
_H5 = "https://haohuo.jinritemai.com/"
_LIST_URL = "https://ec.ecombdapi.com/order/yata/orderListQuery"
_OLD = "https://ec.snssdk.com"
_MORE = "&b_type_new=0&device_id=0&is_outside=1"
_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

_NAME_RE = re.compile(r"^(product|goods|item)_?(name|title)$")
_PIC_RE = re.compile(
    r"^(https?:)?//\S*(ecombdimg|byteimg|pstatp|douyinpic|\.(jpe?g|png|webp|heic|image))",
    re.I,
)
_NUMBER_STATUS = {
    "2": "待发货",
    "105": "待发货",
    "3": "已发货",
    "101": "部分发货",
    "5": "交易成功",
}
# Truly unshipped states that have no waybill yet (skip waybill lookup).
_UNSHIPPED_RE = re.compile(
    r"(?:待发货|等待(?:卖家|商家)?发货|商家备货中?|备货中|待出库|等待出库|"
    r"买家已付款|预计[^，,。]{0,12}发货)"
)
_PENDING_STATUS_RE = re.compile(
    r"(?:待发货|等待(?:卖家|商家)?发货|商家备货中?|备货中|待出库|等待出库|"
    r"待揽收|等待揽收|买家已付款|部分发货|预计[^，,。]{0,12}发货)"
)
_SHIPPED_PHRASE_RE = re.compile(
    r"(?:商家已发货|卖家已发货|包裹已发出|正在安排[^，,。]{0,16}揽收|等待[^，,。]{0,10}揽收|待揽收|部分发货)"
)
_DONE_STATUSES = {
    "已签收",
    "交易成功",
    "交易完成",
    "已完成",
    "待评价",
    "已收货",
}
_SHIPPED_OR_DONE = {
    "已发货",
    "待收货",
    "运输中",
    "派送中",
    "待取件",
    *_DONE_STATUSES,
}
_WORD_RE = (
    r"^(?:待发货|等待(?:卖家|商家)?发货|商家备货中?|备货中|待出库|等待出库|"
    r"待揽收|等待揽收|买家已付款|已付款|部分发货|已发货|待收货|运输中|"
    r"派送中|待取件|已签收|交易成功|交易完成|已完成|待评价|已收货)$"
)
_OFF_RE = (
    r"^(?:待付款|待支付|等待付款|已取消|已关闭|交易关闭|订单关闭|"
    r"订单已取消|退款中|退款成功|已退款|售后中|"
    r"待使用|待核销|待消费|可使用|已使用|已核销|已消费|已过期|已失效|"
    r"待入住|待出行|待取票|待兑换)$"
)
_VIRTUAL_RE = re.compile(
    r"(?:有效期至|去使用|去核销|免预约|到店核销|团购券|代金券|核销码|消费券|凭码消费)"
)
_STATUS_KEY_RE = (
    r"^(?:shop_order_status|order_status|final_status|main_status|"
    r"status_text|status_desc|status_title|order_status_desc|order_status_text|"
    r"header_status|state_desc|state_text)$|status_?(?:text|desc|title|name|label)"
)
_TEXT_RE = r"status|state|title|text|desc|name|content"
_NON_STATUS_KEY_RE = re.compile(
    r"btn|button|action|tip|hint|dialog|modal|pop|toast|click|schema|url|jump",
    re.I,
)
_TRACKING_KEY_RE = (
    r"^(?:tracking_?(?:no|num|number|code)|waybill_?(?:no|num|number|code)?|"
    r"mail_?no|express_?no|logistics_?(?:no|code|num))$"
)


def _s(v: Any) -> str:
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v)
    return ""


def _arr(v: Any) -> list:
    return v if isinstance(v, list) else []


def _is_id(v: str) -> bool:
    return bool(re.fullmatch(r"\d{16,20}", v))


def _opened(v: Any) -> Any:
    if not isinstance(v, str) or not re.match(r"^\s*[\[{]", v):
        return v
    try:
        return json.loads(v)
    except Exception:
        return v


def _orders_in(r: Any) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}

    def walk(v: Any, depth: int) -> None:
        v = _opened(v)
        if not v or depth > 12:
            return
        if isinstance(v, list):
            for x in v:
                walk(x, depth + 1)
            return
        if not isinstance(v, dict):
            return
        own = next(
            (x for x in (_s(v.get("shop_order_id")), _s(v.get("order_id"))) if _is_id(x)),
            None,
        )
        if own:
            out.setdefault(own, []).append(v)
            return
        for k, x in v.items():
            m = re.search(r"(?:^|_)(\d{16,20})$", str(k))
            if m:
                out.setdefault(m.group(1), []).append(_opened(x))
            else:
                walk(x, depth + 1)

    walk(r, 0)
    return out


def _outside(
    v: Any,
    each: Callable[[str, Any], None],
    name: str = "",
    depth: int = 0,
) -> None:
    v = _opened(v)
    if not v or depth > 12 or not isinstance(v, (dict, list)):
        return
    if isinstance(v, dict) and any(_is_id(_s(v.get(k))) for k in ("shop_order_id", "order_id")):
        return
    items = enumerate(v) if isinstance(v, list) else v.items()
    for k, x in items:
        ks = str(k)
        if not isinstance(v, list) and re.search(r"(?:^|_)\d{16,20}$", ks):
            continue
        at = name if isinstance(v, list) else f"{name}.{ks}"
        each(at, x)
        _outside(x, each, at, depth + 1)


def _next_of(r: Any) -> dict[str, Any] | None:
    state: dict[str, Any] = {"params": None, "session": None, "end": False}

    def check(name: str, v: Any) -> None:
        if re.search(r"\.query_params$", name) and v and state["params"] is None:
            state["params"] = v
        if re.search(r"\.yata_session$", name) and _s(v) and state["session"] is None:
            state["session"] = _s(v)
        if re.search(r"\.has_more$", name) and re.fullmatch(r"false|0", str(v), re.I):
            state["end"] = True

    _outside(r, check)
    if state["end"] or not state["params"]:
        return None
    return {"params": state["params"], "session": state["session"]}


def _leaves(
    v: Any,
    each: Callable[[dict], None] | None = None,
    key: str = "",
    out: list[tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    if out is None:
        out = []
    v = _opened(v)
    if isinstance(v, list):
        for x in v:
            _leaves(x, each, key, out)
    elif isinstance(v, dict):
        if each:
            each(v)
        for k, x in v.items():
            nk = key if (key and re.fullmatch(r"url|uri|url_list", str(k))) else str(k)
            _leaves(x, each, nk, out)
    else:
        sv = _s(v)
        if sv:
            out.append((key, sv))
    return out


def _pick(
    all_leaves: list[tuple[str, str]],
    key_re: str,
    ok: Any = None,
    flags: int = 0,
) -> str:
    k_pat = re.compile(key_re, flags)
    v_pat = re.compile(ok) if isinstance(ok, str) else None
    for k, val in all_leaves:
        if not k_pat.search(k):
            continue
        if ok is None:
            return val
        if callable(ok) and ok(val):
            return val
        if v_pat and v_pat.search(val):
            return val
    return ""


def _photo(all_leaves: list[tuple[str, str]]) -> str:
    raw = _pick(
        all_leaves,
        r"^:?(img|pic|cover|(product|goods|item|main|sku)_?(img|image|pic|cover)(_url)?)$",
        r"^(https?:)?//",
    )
    if not raw:
        filtered = [
            x
            for x in all_leaves
            if not re.search(
                r"tag|icon|logo|badge|avatar|brand|shop|author|button|bg|back",
                x[0],
                re.I,
            )
        ]
        raw = _pick(filtered, r".", lambda v: bool(_PIC_RE.search(v)))
    return _valid_https_url(raw)


def _steps_of(d: Any) -> list[TrackingEvent]:
    if not isinstance(d, dict):
        return []
    events: list[TrackingEvent] = []
    seen: set[tuple[str, str]] = set()
    for blk in (d, *_arr(d.get("order_section_logistics_list"))):
        if not isinstance(blk, dict):
            continue
        for x in _arr(blk.get("data"))[:100]:
            if not isinstance(x, dict):
                continue
            text = re.sub(r"<[^>]+>", "", _s(x.get("context")))
            t = scan_time(_s(x.get("ftime")) or _s(x.get("time")))
            if text and (t, text) not in seen:
                seen.add((t, text))
                events.append(TrackingEvent(time=t, text=text, status_code=_s(x.get("title"))))
    events.sort(key=lambda e: e.time, reverse=True)
    return events


def _signed_in(d: Any) -> bool:
    if not isinstance(d, dict):
        return False
    for blk in (d, *_arr(d.get("order_section_logistics_list"))):
        data = _arr(blk.get("data")) if isinstance(blk, dict) else []
        if data and _s(data[0].get("state")) == "3":
            return True
    return False


class DouyinClient(BaseProvider):
    """Cookie-authenticated Douyin Mall parcel client."""

    platform = PLATFORM_DOUYIN

    def __init__(self, session: ClientSession, data: dict[str, Any]) -> None:
        super().__init__(session)
        self._cookie = str(data.get(CONF_COOKIE, "")).strip()
        cookies = parse_cookie_header(self._cookie)
        if not cookies.get("sessionid"):
            raise CainiaoAuthError("未找到抖音 sessionid，请重新导入 Cookie")
        guard = unquote(cookies.get("sid_guard", "")).split("|")[0]
        material = f"sid={guard}" if guard else f"session={cookies['sessionid']}"
        self.account_id = _opaque_account_id(self.platform, material)
        self.account_hint = "抖音商城账号"
        self._way_cache: dict[str, dict[str, Any]] = {}
        self._order_by_tracking: dict[str, str] = {}

    @property
    def credential_updates(self) -> dict[str, Any]:
        return {CONF_COOKIE: self._cookie}

    async def _ask(
        self,
        url: str,
        referer: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {
            "User-Agent": _UA,
            "Referer": referer,
            "Cookie": self._cookie,
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        payload, _headers = await self._request_json(
            "POST" if body is not None else "GET",
            url,
            headers=headers,
            json_body=body,
        )
        code = _s(payload.get("status_code")) or _s(payload.get("code")) or _s(payload.get("st"))
        msg = _s(payload.get("status_msg")) or _s(payload.get("msg")) or _s(payload.get("message"))
        if code in ("250000002", "10001010A") or re.search(r"未登录|请(重新|先)?登录", msg):
            raise CainiaoSessionExpired("抖音登录已过期，请重新导入 Cookie")
        if (code and code != "0") or (
            payload.get("data") is None and payload.get("yata_data") is None
        ):
            raise CainiaoResponseError(f"抖音接口返回异常：{code or 'empty'} {msg[:30]}".strip())
        return payload

    async def _ask_list(
        self,
        tab: int,
        next_page: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = {
            "ex_params": {
                "is_split": "0",
                "is_in_applet": False,
                "is_in_first_applet_page": False,
                "page_type": "YATA_Android",
                "query_type": 1,
                "order_list_params": {"tab": tab, "is_first_enter": not bool(next_page)},
                "hide_guess_you_like": True,
                "yata_session_id": next_page.get("session") if next_page else None,
                "custom_dynamic_params": {},
            },
            "yata_version": "1.23.9",
            "query_params": next_page.get("params") if next_page else None,
        }
        return await self._ask(_LIST_URL, _HOME, body=body)

    async def _ask_page(self, tab: str) -> dict[str, Any]:
        return await self._ask(f"{_OLD}/order/page?tab={quote(tab)}&page=0{_MORE}", _H5)

    async def _ask_way(self, order_id: str) -> dict[str, Any]:
        payload = await self._ask(
            f"{_OLD}/logistics/ajaxindex?id={quote(order_id)}{_MORE}",
            _H5,
        )
        d = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        p = d.get("pick_info") if isinstance(d.get("pick_info"), dict) else {}
        steps = _steps_of(d)
        tracking = _s(d.get("trackingno")).upper()
        return {
            "tracking": tracking if _valid_tracking(tracking) else "",
            "carrier": _s(d.get("name")) or _s(d.get("express_company")),
            "signed": _signed_in(d),
            "pickup_code": _s(p.get("pick_code")),
            "pickup_station": _s(p.get("pick_site")),
            "timeline": steps,
        }

    async def async_validate(self) -> ProviderValidation:
        await self._ask_list(3)
        return ProviderValidation(self.account_id, self.account_hint, self.credential_updates)

    async def async_timeline(self, tracking: str) -> list[TrackingEvent]:
        order_id = self._order_by_tracking.get(tracking.upper())
        if not order_id:
            return []
        way = await self._ask_way(order_id)
        self._way_cache[order_id] = way
        return way["timeline"]

    def _parse_order(
        self,
        order_id: str,
        nodes: list[Any],
        *,
        from_pending_tab: bool = False,
        from_receiving_tab: bool = False,
    ) -> dict[str, Any] | None:
        goods: list[dict[str, str]] = []

        def collect(o: dict) -> None:
            name = next((_s(v) for k, v in o.items() if _NAME_RE.match(str(k)) and _s(v)), "")
            if name and not any(g["name"] == name for g in goods):
                goods.append({"name": name, "pic": _photo(_leaves(o))})

        all_leaves = _leaves(nodes, collect)
        status_leaves = [item for item in all_leaves if not _NON_STATUS_KEY_RE.search(item[0])]

        if _pick(status_leaves, _STATUS_KEY_RE, _OFF_RE, flags=re.I) or _pick(
            status_leaves, _TEXT_RE, _OFF_RE, flags=re.I
        ):
            return None

        word = (
            _pick(status_leaves, _STATUS_KEY_RE, _WORD_RE, flags=re.I)
            or _pick(status_leaves, _TEXT_RE, _WORD_RE, flags=re.I)
            or _pick(status_leaves, _STATUS_KEY_RE, _SHIPPED_PHRASE_RE.pattern, flags=re.I)
            or _pick(status_leaves, _TEXT_RE, _SHIPPED_PHRASE_RE.pattern, flags=re.I)
            or _pick(status_leaves, _STATUS_KEY_RE, _PENDING_STATUS_RE.pattern, flags=re.I)
            or _pick(status_leaves, _TEXT_RE, _PENDING_STATUS_RE.pattern, flags=re.I)
            or _NUMBER_STATUS.get(
                _pick(all_leaves, r"^shop_order_status$")
                or _pick(all_leaves, r"^(?:order_status|final_status|main_status)$"),
                "",
            )
        )
        if not word:
            if from_receiving_tab:
                word = "待收货"
            elif from_pending_tab:
                word = "待发货"
            else:
                return None

        way = next((o.get("logistics") for o in nodes if isinstance(o, dict) and o.get("logistics")), None)
        steps = _steps_of(way)
        # Only truly unshipped orders skip waybill lookup. Orders in tab=3 (待收货)
        # or with 待揽收/等待揽收/部分发货/正在安排...揽收 already have waybills.
        awaiting_pickup = bool(_SHIPPED_PHRASE_RE.search(word))
        unshipped = (
            not from_receiving_tab
            and not awaiting_pickup
            and not steps
            and (
                bool(_UNSHIPPED_RE.search(word))
                or (from_pending_tab and word not in _SHIPPED_OR_DONE)
            )
        )
        tracking = ""
        if not unshipped or steps:
            tracking = _pick(
                all_leaves,
                _TRACKING_KEY_RE,
                lambda v: v != order_id and _valid_tracking(v),
                flags=re.I,
            ).upper()
        if not tracking and not steps and any(_VIRTUAL_RE.search(val) for _, val in all_leaves):
            return None
        title = (goods[0]["name"] if goods else "抖音商城订单") + (
            f" 等 {len(goods)} 件" if len(goods) > 1 else ""
        )
        order_time = scan_time(
            _pick(all_leaves, r"^(?:order_)?(?:create|pay)_time(?:_str)?$")
            or _pick(all_leaves, r"^create_time$")
        )
        return {
            "order_id": order_id,
            "order_key": sha256(f"douyin-order:{self.account_id}:{order_id}".encode()).hexdigest(),
            "tracking": tracking,
            "carrier": _pick(
                all_leaves,
                r"^(company|express_company|company_name|logistics_company|express_name)$",
                r"^[\u4e00-\u9fa5A-Za-z]{2,12}$",
            )
            or "抖音商城",
            "title": title,
            "image_url": next((g["pic"] for g in goods if g["pic"]), "") or _photo(all_leaves),
            "raw_status": "已签收" if _signed_in(way) else ("待收货" if from_receiving_tab and awaiting_pickup else word),
            "pending": unshipped,
            "from_receiving_tab": from_receiving_tab,
            "pickup_code": _pick(all_leaves, r"^pick(up)?_?code$", r"^[A-Za-z0-9-]{3,20}$"),
            "timeline": steps,
            "latest_event": steps[0].text
            if steps
            else (
                word
                if awaiting_pickup and word not in ("部分发货", "待揽收", "等待揽收")
                else _pick(all_leaves, r"^extend_title$", r"[\u4e00-\u9fa5]{4}")
            ),
            "latest_time": steps[0].time if steps else scan_time(_pick(all_leaves, r"^receipt_time$")),
            "order_time": order_time,
        }

    async def async_fetch_snapshot(
        self,
        account_name: str,
        *,
        detail_limit: int,
    ) -> ParcelSnapshot:
        all_nodes: dict[str, list[Any]] = {}
        order_tabs: dict[str, set[int]] = {}
        partial = False
        warning = ""

        for tab, max_pages in ((3, 4), (2, 2), (0, 1)):
            try:
                first = await self._ask_list(tab)
            except (CainiaoAuthError, CainiaoSessionExpired):
                raise
            except CainiaoRateLimitError:
                partial = True
                warning = "抖音接口访问频繁，已保留已读取的订单。"
                break
            except CainiaoError:
                partial = True
                continue

            for oid, nodes in _orders_in(first).items():
                order_tabs.setdefault(oid, set()).add(tab)
                all_nodes.setdefault(oid, nodes)

            nxt = _next_of(first)
            pages = 1
            while nxt and pages < max_pages:
                await asyncio.sleep(0.7)
                try:
                    more = await self._ask_list(tab, nxt)
                except CainiaoError:
                    partial = True
                    break
                for oid, nodes in _orders_in(more).items():
                    order_tabs.setdefault(oid, set()).add(tab)
                    all_nodes.setdefault(oid, nodes)
                nxt = _next_of(more)
                pages += 1
            await asyncio.sleep(0.7)

        if not all_nodes:
            for page_tab, tab_num in (("delivery", 3), ("all", 0)):
                try:
                    fallback = await self._ask_page(page_tab)
                except (CainiaoAuthError, CainiaoSessionExpired):
                    raise
                except CainiaoError:
                    continue
                for oid, nodes in _orders_in(fallback).items():
                    order_tabs.setdefault(oid, set()).add(tab_num)
                    all_nodes.setdefault(oid, nodes)
                await asyncio.sleep(0.5)
            if all_nodes:
                partial = True

        parsed = [
            p
            for oid, nodes in all_nodes.items()
            if (
                p := self._parse_order(
                    oid,
                    nodes,
                    from_pending_tab=2 in order_tabs.get(oid, ()) and 3 not in order_tabs.get(oid, ()),
                    from_receiving_tab=3 in order_tabs.get(oid, ()),
                )
            )
        ]

        need_way = [
            p
            for p in parsed
            if not p["pending"]
            and (
                not p["tracking"]
                or p["order_id"] not in self._way_cache
                or not self._way_cache[p["order_id"]].get("signed")
            )
        ]
        # Query active / receiving-tab orders before historical completed orders.
        need_way.sort(
            key=lambda item: (
                item["raw_status"] in _DONE_STATUSES,
                not item["from_receiving_tab"],
            )
        )
        limit = min(max(0, int(detail_limit)), 6)
        for idx, item in enumerate(need_way[:limit]):
            if idx:
                await asyncio.sleep(0.8)
            try:
                self._way_cache[item["order_id"]] = await self._ask_way(item["order_id"])
            except (CainiaoAuthError, CainiaoSessionExpired):
                raise
            except CainiaoRateLimitError:
                partial = True
                warning = warning or "抖音物流详情查询被限流，已保留订单列表。"
                break
            except CainiaoError as err:
                _LOGGER.debug("Douyin waybill lookup failed: %s", err)

        parcels: list[Parcel] = []
        untracked: list[dict[str, str]] = []
        seen_tracking: set[str] = set()
        self._order_by_tracking.clear()

        for item in parsed:
            way = self._way_cache.get(item["order_id"], {})
            tracking = way.get("tracking") or item["tracking"]
            if not tracking:
                if item["pending"] or item["raw_status"] not in _DONE_STATUSES:
                    untracked.append(
                        {
                            "order_key": item["order_key"],
                            "source": self.platform,
                            "kind": "pending_shipment" if item["pending"] else "in_transit",
                            "title": item["title"],
                            "image_url": item["image_url"],
                            "carrier": way.get("carrier") or item["carrier"],
                            "status": item["raw_status"],
                            "latest_event": (way.get("timeline") or item["timeline"])[0].text
                            if (way.get("timeline") or item["timeline"])
                            else item["latest_event"],
                            "date": item["latest_time"] or item["order_time"],
                        }
                    )
                continue

            if tracking in seen_tracking:
                continue
            seen_tracking.add(tracking)
            self._order_by_tracking[tracking] = item["order_id"]

            timeline = way.get("timeline") or item["timeline"]
            parcel = Parcel(
                account_id=self.account_id,
                account_name=account_name,
                tracking_number=tracking,
                source=self.platform,
                order_key=item["order_key"],
                carrier=way.get("carrier") or item["carrier"],
                title=item["title"],
                image_url=item["image_url"],
                raw_status="已签收" if way.get("signed") else item["raw_status"],
                latest_event=timeline[0].text if timeline else item["latest_event"],
                latest_time=timeline[0].time if timeline else item["latest_time"],
                pickup_code=way.get("pickup_code") or item["pickup_code"],
                pickup_station=way.get("pickup_station") or "",
                timeline=timeline,
                order_time=item["order_time"],
                last_seen_at=_now(),
            )
            parcel.refresh_status()
            parcels.append(parcel)

        snapshot = _snapshot(
            self.platform,
            self.account_id,
            account_name,
            parcels,
            partial=partial,
            warning=warning,
        )
        if untracked:
            untracked.sort(key=lambda o: o["date"], reverse=True)
            snapshot.untracked_orders = untracked
            snapshot.order_summary = {"without_tracking": len(untracked)}
        return snapshot
