"""Read the buyer's order pages as the official mobile site scrolls."""
import base64
import json
import time
from urllib.parse import urlsplit


_URL = "https://mobile.yangkeduo.com/orders.html"
_ID_URL = "https://mobile.yangkeduo.com/mdkd/package?tab=ID_CODE"
_ID_ALT_ORIGIN = "https://m.pinduoduo.net/mdkd/package"
_LIST = "/proxy/api/api/aristotle/order_list_v4"
_FIELDS = (
    "order_sn", "tracking_number", "shipping_name", "order_status_prompt", "source_type",
    "pay_status", "shipping_status", "shipping_time", "receive_time", "order_time",
)
_STATUS = r"""(() => {
    if (location.href === "about:blank") return {state:"loading"};
    if (location.origin !== "https://mobile.yangkeduo.com" || location.pathname !== "/orders.html")
        return {state:"redirect"};
    const text = document.body?.innerText || "";
    if (/请完成验证|安全验证|滑块验证|验证后继续|账号异常/.test(text)) return {state:"check"};
    if (/请先登录|登录后查看/.test(text)) return {state:"login"};
    const store = window.rawData?.ordersStore;
    if (!store?.uid) return {state:"loading"};
    return {state:"ready",uid:String(store.uid),tab:String(store.currentType),
        end:/没有更多订单|没有更多了|已显示全部订单|已加载全部订单|已经到底了/.test(text)};
})()"""


_FIRST_PAGE = r"""(() => {
    const store = window.rawData?.ordersStore;
    if (location.origin !== "https://mobile.yangkeduo.com" || !Array.isArray(store?.orders)) return null;
    return {uid:String(store.uid),tab:String(store.currentType),orders:store.orders.map(o => ({
        order_sn:o.orderSn,tracking_number:o.trackingNumber,shipping_name:o.shippingName,source_type:o.sourceType,
        order_status_prompt:o.orderStatusPrompt,pay_status:o.payStatus,shipping_status:o.shippingStatus,
        shipping_time:o.shippingTime,receive_time:o.receiveTime,order_time:o.orderTime,
        order_goods:(o.orderGoods||[]).map(g=>({goods_name:g.goodsName,thumb_url:g.thumbUrl,image_url:g.imageUrl}))
    }))};
})()"""


_ID_PROXY_SCRIPT = r"""(function(){
  if (location.pathname.indexOf('/mdkd/') !== 0) return;
  function own(u){
    try {
      var t = new URL(String(u), location.href);
      return t.origin === 'https://api.pinduoduo.com' && t.pathname.indexOf('/api/') === 0
        ? location.origin + '/proxy/api' + t.pathname + t.search + t.hash : u;
    } catch (e) { return u; }
  }
  var xo = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function(m, u){ arguments[1] = own(u); return xo.apply(this, arguments); };
  var f = window.fetch;
  if (f) window.fetch = function(u, i){
    return f.call(this, u instanceof Request ? (own(u.url) === u.url ? u : new Request(own(u.url), u)) : own(u), i);
  };
})();"""


_ID_PROBE = r"""(() => {
    const href = location.href || "";
    if (href === "about:blank") return {state:"loading"};
    if (/\/login|passport/i.test(href)) return {state:"login"};
    const text = document.body?.innerText || "";
    if (/请完成验证|安全验证|滑块验证|验证后继续|账号异常/.test(text)) return {state:"check"};
    if (/请先登录|登录后查看/.test(text)) return {state:"login"};
    const iframes = Array.from(document.querySelectorAll("iframe"));
    if (iframes.some(f => /^https:\/\/(login|passport)\./.test(f.src || "") && f.getBoundingClientRect().height > 100))
        return {state:"login"};
    if (document.querySelector(".guide-bind-phone-wrapper")) return {state:"bind_phone"};
    const codeEl = document.querySelector(".identification-code-content-code");
    const phoneEl = document.querySelector(".identification-code-mobile-info");
    const code = (codeEl?.textContent || "").replace(/\s+/g, "").trim();
    const phone = (phoneEl?.textContent || "").trim();
    return {state: code ? "dom_ok" : "waiting", code: code, phone: phone};
})()"""


def _compact(row):
    """Whitelist only the same fields used to parse the first page."""
    if not isinstance(row, dict) or not row.get("order_sn"):
        raise ValueError("invalid order")
    out = {k: row[k] for k in _FIELDS if isinstance(row.get(k), (str, int))}
    out["order_goods"] = [
        {k: product[k] for k in ("goods_name", "thumb_url", "image_url")
         if isinstance(product.get(k), str)}
        for product in (row.get("order_goods") or [])[:30] if isinstance(product, dict)
    ]
    return out


class OrderPages:
    """Collect completed order list responses for this single browser tab."""

    def __init__(self):
        self.inflight = set()
        self.ready = []
        self.failed = False

    def event(self, method, params):
        req = params.get("requestId")
        if method == "Network.responseReceived" and params.get("type") in ("XHR", "Fetch"):
            response = params["response"]
            url = urlsplit(response["url"])
            if (url.scheme, url.netloc, url.path) != ("https", "mobile.yangkeduo.com", _LIST):
                return
            if response.get("status") != 200:
                self.failed = True
            else:
                self.inflight.add(req)
        if req in self.inflight and method in ("Network.loadingFailed", "Network.loadingFinished"):
            self.inflight.remove(req)
            if method == "Network.loadingFinished":
                self.ready.append(req)
            else:
                self.failed = True

    def take(self, page):
        msg = page.command("Network.getResponseBody", requestId=self.ready.pop(0))
        body = msg["body"]
        if msg.get("base64Encoded"):
            body = base64.b64decode(body, validate=True)
        payload = json.loads(body)
        if (not isinstance(payload, dict) or payload.get("success") is False
                or not isinstance(payload.get("orders"), list)):
            raise ValueError("missing page")
        return [_compact(row) for row in payload["orders"]]


class _IdentityEvents:
    """Capture generate_identification_code and mobile pre-check XHR/Fetch responses."""

    def __init__(self):
        self.inflight = {}
        self.ready = []

    def event(self, method, params):
        req = params.get("requestId")
        if method == "Network.responseReceived" and params.get("type") in ("XHR", "Fetch"):
            response = params["response"]
            url = response.get("url", "")
            status = response.get("status")
            if "generate_identification_code" in url and status == 200:
                self.inflight[req] = "code"
            elif "mobile/pre/check" in url and status == 200:
                self.inflight[req] = "pre"
        elif req in self.inflight and method in ("Network.loadingFailed", "Network.loadingFinished"):
            kind = self.inflight.pop(req)
            if method == "Network.loadingFinished":
                self.ready.append((req, kind))

    def drain(self, page):
        while self.ready:
            req, kind = self.ready.pop(0)
            try:
                msg = page.command("Network.getResponseBody", requestId=req)
                body = msg["body"]
                if msg.get("base64Encoded"):
                    body = base64.b64decode(body, validate=True)
                payload = json.loads(body)
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            err_code = str(payload.get("error_code") or "").strip()
            if err_code == "54001":
                return {"state": "check"}
            result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
            if kind == "pre":
                if result.get("has_binding_express_mobile") is False:
                    return {"state": "bind_phone"}
                continue
            if err_code in ("40001", "40002", "43001"):
                self.auth_error = True
                continue
            code = str(result.get("identification_code") or "").strip()
            if code:
                return {
                    "state": "ok",
                    "code": code,
                    "expire_mills": result.get("expire_mills") or 600000,
                    "mobile_info": result.get("mobile_info"),
                    "mobile_info_desc": result.get("mobile_info_desc"),
                }
        return None


def read_identity(page, options):
    """Open the official PDD identity-code page and capture the generated code in memory."""
    uid = str(options.get("uid") or "")
    token = str(options.get("token") or "")
    raw_cookies = options.get("cookies") if isinstance(options.get("cookies"), dict) else {}
    events = _IdentityEvents()
    events.auth_error = False
    page.deadline = time.monotonic() + 28
    page.on_event = events.event
    page.attach()
    page.command("Page.enable")
    page.command("Network.enable")
    page.command("Page.addScriptToEvaluateOnNewDocument", source=_ID_PROXY_SCRIPT)
    ua = options.get("ua")
    if isinstance(ua, str) and ua:
        page.command("Network.setUserAgentOverride", userAgent=ua)
    cookie_map = {str(k): str(v) for k, v in raw_cookies.items() if k and v}
    if uid:
        cookie_map["pdd_user_id"] = uid
    if token:
        cookie_map["PDDAccessToken"] = token
    existing = set()
    if page.private_profile:
        try:
            for item in page.command("Network.getCookies", urls=[_URL, _ID_ALT_ORIGIN]).get("cookies", []):
                if item.get("name") and item.get("value"):
                    existing.add(item["name"])
        except Exception:
            pass
    if token:
        for dom in ("mobile.yangkeduo.com", ".yangkeduo.com", "m.pinduoduo.net", ".pinduoduo.net"):
            try:
                page.command("Network.deleteCookies", name="PDDAccessToken", domain=dom)
            except Exception:
                pass
    cookies = []
    for domain in (".yangkeduo.com", ".pinduoduo.net"):
        for key, value in cookie_map.items():
            if page.private_profile and key in existing and key not in ("PDDAccessToken", "pdd_user_id", "pdduid"):
                continue
            cookies.append({"name": key, "value": value, "domain": domain, "path": "/", "secure": True})
    if cookies:
        page.command("Network.setCookies", cookies=cookies)
    page.command("Emulation.setDeviceMetricsOverride", width=420, height=860, deviceScaleFactor=1, mobile=True)
    page.command("Page.navigate", url=_ID_URL)
    login_hits = 0
    auth_hits = 0
    try:
        while time.monotonic() < page.deadline - 2:
            time.sleep(0.3)
            captured = events.drain(page)
            if captured:
                return captured
            status = page.view(_ID_PROBE) or {}
            st = status.get("state")
            if st == "login":
                login_hits += 1
                if login_hits >= 6:
                    return {"state": "login"}
                continue
            login_hits = 0
            if st in ("check", "bind_phone"):
                return {"state": st}
            if st == "dom_ok" and status.get("code"):
                if events.inflight:
                    continue
                captured = events.drain(page)
                if captured:
                    return captured
                return {
                    "state": "ok",
                    "code": str(status["code"]),
                    "expire_mills": 600000,
                    "phone": str(status.get("phone") or ""),
                }
            if events.auth_error:
                auth_hits += 1
                if auth_hits >= 6:
                    return {"state": "login"}
        captured = events.drain(page)
        if captured:
            return captured
        if events.auth_error:
            return {"state": "login"}
    except (TimeoutError, ValueError, RuntimeError, OSError, KeyError):
        pass
    return {"state": "unavailable"}


def read_site(page, options):
    uid = options["uid"]
    pages = OrderPages()
    page.deadline = time.monotonic() + 600
    page.on_event = pages.event
    page.attach()
    page.command("Network.enable")
    page.command("Network.setCookies", cookies=[
        {"name": key, "value": value, "url": _URL, "path": "/", "secure": True}
        for key, value in (("pdd_user_id", uid), ("PDDAccessToken", options["token"]))
    ])
    page.command("Emulation.setDeviceMetricsOverride", width=420, height=860, deviceScaleFactor=1, mobile=True)
    page.command("Page.navigate", url=_URL)
    orders = {}
    count = 0
    state = "interrupted"
    last_progress = time.monotonic()
    next_scroll = last_progress + 1
    at_bottom = False
    try:
        while time.monotonic() < page.deadline - 3:
            time.sleep(.3)
            status = page.view(_STATUS) or {}
            now = time.monotonic()
            if now - last_progress > 35:
                break
            if status.get("state") == "loading":
                continue
            if status.get("state") != "ready":
                return {"state": status.get("state", "unavailable")}
            if status["uid"] != uid or status["tab"] != "0":
                return {"state": "mismatch"}
            if not count:
                front = page.view(_FIRST_PAGE)
                if not front or front.get("uid") != uid or front.get("tab") != "0":
                    return {"state": "mismatch"}
                for row in front["orders"]:
                    item = _compact(row)
                    orders[item["order_sn"]] = item
                count = 1
                last_progress = now
                if len(orders) < 10 and not pages.ready and not pages.inflight:
                    state = "complete"
                    break
            if pages.failed:
                break
            if pages.ready:
                batch = pages.take(page)
                count += 1
                before = len(orders)
                for row in batch:
                    orders.setdefault(row["order_sn"], row)
                if batch and len(orders) == before:
                    if count > 2 or len(batch) < 10:
                        state = "repeated"
                        break
                elif len(batch) < 10 and not pages.ready and not pages.inflight:
                    state = "complete"
                    break
                last_progress = now
                at_bottom = False
                next_scroll = now + .9
            if not pages.inflight and not pages.ready and now >= next_scroll:
                if status.get("end") and count:
                    state = "complete"
                    break
                # A repeated scrollTo at the bottom does not fire a scroll event.
                # Re-enter the viewport after the site's list has finished layout.
                if at_bottom:
                    page.view("window.scrollBy(0, -Math.max(1000, innerHeight * 2))")
                    at_bottom = False
                    next_scroll = now + .5
                else:
                    page.view("window.scrollTo(0, document.documentElement.scrollHeight)")
                    at_bottom = True
                    next_scroll = now + 4
    except (TimeoutError, ValueError, RuntimeError, OSError, KeyError):
        pass
    return {"state": state, "rows": list(orders.values()), "pages": count}
