from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from carrier import serialize
from engine.api import CainiaoResponseError
from engine.douyin import DouyinClient
from engine.models import ParcelStatus, TrackingEvent


class TestDouyinProvider(IsolatedAsyncioTestCase):
    def _client(self) -> DouyinClient:
        return DouyinClient(None, {"cookie": "sessionid=test_session; sid_guard=abc|1700000000|86400|0"})

    async def test_receiving_order_awaiting_sf_pickup_fetches_waybill_and_is_in_transit(self):
        client = self._client()
        oid = "7588123456789012345"
        tab3 = {
            "data": {
                f"order_{oid}": {
                    "shop_order_id": oid,
                    "product_name": "测试顺丰商品",
                    "status_desc": "等待揽收",
                    "extend_title": "正在安排顺丰陆运揽收",
                    "create_time": "2027-01-02 10:00:00",
                }
            }
        }
        empty = {"data": {}}
        way = {
            "tracking": "SF1234567890123",
            "carrier": "顺丰速运",
            "signed": False,
            "pickup_code": "",
            "pickup_station": "",
            "timeline": [
                TrackingEvent(
                    time="2027-01-02 10:30:00",
                    text="正在安排顺丰陆运揽收",
                    status_code="等待揽收",
                )
            ],
        }
        with (
            patch.object(client, "_ask_list", new=AsyncMock(side_effect=[tab3, empty, empty])),
            patch.object(client, "_ask_way", new=AsyncMock(return_value=way)) as ask_way,
            patch("engine.douyin.asyncio.sleep", new=AsyncMock()),
        ):
            snap = await client.async_fetch_snapshot("抖音", detail_limit=6)

        ask_way.assert_awaited_once_with(oid)
        self.assertEqual(len(snap.parcels), 1)
        parcel = snap.parcels[0]
        self.assertEqual(parcel.tracking_number, "SF1234567890123")
        self.assertEqual(parcel.carrier, "顺丰速运")
        self.assertEqual(parcel.canonical_status, ParcelStatus.IN_TRANSIT)
        self.assertEqual(parcel.latest_event, "正在安排顺丰陆运揽收")

    async def test_receiving_order_without_waybill_is_not_dropped_by_serialize(self):
        client = self._client()
        oid = "7588123456789012346"
        tab3 = {
            "data": {
                f"order_{oid}": {
                    "shop_order_id": oid,
                    "product_name": "暂未查到单号的待收货商品",
                    "status_desc": "正在安排顺丰陆运揽收",
                    "create_time": "2027-01-02 11:00:00",
                }
            }
        }
        empty = {"data": {}}
        with (
            patch.object(client, "_ask_list", new=AsyncMock(side_effect=[tab3, empty, empty])),
            patch.object(client, "_ask_way", new=AsyncMock(side_effect=CainiaoResponseError("busy"))),
            patch("engine.douyin.asyncio.sleep", new=AsyncMock()),
        ):
            snap = await client.async_fetch_snapshot("抖音", detail_limit=6)

        self.assertEqual(len(snap.parcels), 0)
        self.assertEqual(len(snap.untracked_orders), 1)
        self.assertEqual(snap.untracked_orders[0]["kind"], "in_transit")
        rows = serialize(snap, "entry-1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["canonical_status"], "in_transit")
        self.assertEqual(rows[0]["title"], "暂未查到单号的待收货商品")
        self.assertIn("顺丰陆运揽收", rows[0]["latest_event"])

    async def test_receiving_orders_prioritized_over_signed_orders_and_page_fallback(self):
        client = self._client()
        signed_ids = [f"758800000000000000{i}" for i in range(6)]
        active_id = "7588999999999999999"
        page_delivery = {
            "data": {
                f"order_{active_id}": {
                    "shop_order_id": active_id,
                    "product_name": "待收货优先件",
                    "shop_order_status": "3",
                }
            }
        }
        page_all = {
            "data": {
                f"order_{oid}": {
                    "shop_order_id": oid,
                    "product_name": f"历史签收件{idx}",
                    "status_desc": "已签收",
                }
                for idx, oid in enumerate(signed_ids)
            }
        }
        queried: list[str] = []

        async def fake_way(oid: str):
            queried.append(oid)
            return {
                "tracking": f"SF{oid[-13:]}",
                "carrier": "顺丰速运",
                "signed": oid != active_id,
                "pickup_code": "",
                "pickup_station": "",
                "timeline": [],
            }

        with (
            patch.object(client, "_ask_list", new=AsyncMock(side_effect=CainiaoResponseError("down"))),
            patch.object(client, "_ask_page", new=AsyncMock(side_effect=[page_delivery, page_all])),
            patch.object(client, "_ask_way", new=AsyncMock(side_effect=fake_way)),
            patch("engine.douyin.asyncio.sleep", new=AsyncMock()),
        ):
            snap = await client.async_fetch_snapshot("抖音", detail_limit=2)

        self.assertEqual(queried[0], active_id)
        self.assertTrue(any(p.tracking_number == f"SF{active_id[-13:]}" for p in snap.parcels))

    async def test_local_life_voucher_in_tab3_is_filtered_out(self):
        client = self._client()
        oid1 = "7588123456789012350"
        oid2 = "7588123456789012351"
        tab3 = {
            "data": {
                f"order_{oid1}": {
                    "shop_order_id": oid1,
                    "product_name": "【新客福利】招牌槐花粉（中杯）",
                    "status_desc": "待使用",
                    "create_time": "2026-09-29 16:33:00",
                },
                f"order_{oid2}": {
                    "shop_order_id": oid2,
                    "product_name": "另一张团购券",
                    "expire_text": "有效期至 2027.09.24",
                    "button_text": "去使用",
                    "create_time": "2026-09-29 16:35:00",
                },
            }
        }
        empty = {"data": {}}
        with (
            patch.object(client, "_ask_list", new=AsyncMock(side_effect=[tab3, empty, empty])),
            patch.object(client, "_ask_way", new=AsyncMock()) as ask_way,
            patch("engine.douyin.asyncio.sleep", new=AsyncMock()),
        ):
            snap = await client.async_fetch_snapshot("抖音", detail_limit=6)

        ask_way.assert_not_awaited()
        self.assertEqual(len(snap.parcels), 0)
        self.assertEqual(len(snap.untracked_orders), 0)
