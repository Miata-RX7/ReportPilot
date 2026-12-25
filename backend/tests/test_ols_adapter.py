"""OLS(PRTG) 适配器单测（2026-12-24）。

用真实接口结构（裁剪后的 fixture）验证：
- 通道目录 / 定位串编解码
- 目录浏览（groups -> devices -> sensors × channels）
- 小时历史映射：Ping 的 min/avg/max、流量 speed ×8、volume 原值、空值跳过
- SLA 事件派生：Down→Up 秒数、跨区间起点计入本期、Paused 排除有效时长、中断次数
- Es/N0 原始点极值 ÷10
不触网（monkeypatch 内部取数方法 / _get_json）。
"""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.services.adapters.base import AdapterAPIError, _LIST_CACHE
from app.services.adapters.ols_adapter import OlsAdapter
from app.services.adapters.ols_keys import (
    ALL_CHANNELS,
    REPORT_LINES,
    REPORT_LINES_BY_LINE,
    channels_for_sensor,
    decode_ref,
    encode_ref,
)
from app.services.period_utils import period_to_unix_range

pytestmark = pytest.mark.asyncio

SP = ZoneInfo("America/Sao_Paulo")
CFG = {
    "url": "https://status.ols-br.com",
    "username": "probe-user",
    "timeout": 10,
    "verify_ssl": True,
}


def make_adapter(cache_ns: str = "ols-test") -> OlsAdapter:
    _LIST_CACHE.clear()
    return OlsAdapter(CFG, "probe-secret-password", cache_ns=cache_ns)


class TestKeys:
    def test_encode_decode_roundtrip(self) -> None:
        loc = encode_ref(15975, "out_speed")
        assert loc == "p:15975:out_speed"
        ref = decode_ref(loc)
        assert ref.sensor_id == 15975
        assert ref.channel_key == "out_speed"

    def test_rejects_bad_locator(self) -> None:
        for bad in ("", "15975", "p:abc:ping", "p:13867:nope", "n:1:2"):
            with pytest.raises(ValueError):
                decode_ref(bad)

    def test_channel_catalog_by_sensor_type(self) -> None:
        ping = channels_for_sensor({"type": "Ping", "name": "Ping"})
        keys = {c.key for c in ping}
        assert {"ping", "loss", "outage_sec", "effective_sec", "online_sec", "outage_count"} <= keys
        traffic = channels_for_sensor({"type": "SNMP Traffic 64bit", "name": "x"})
        assert {"out_speed", "in_speed", "out_vol", "in_vol", "total_vol"} <= {c.key for c in traffic}
        esno = channels_for_sensor({"type": "SNMP Custom", "name": "Es/N0"})
        assert {"esno", "esno_min", "esno_max"} <= {c.key for c in esno}
        assert channels_for_sensor({"type": "SNMP System Uptime", "name": "Uptime"}) == ()
        assert "ping" in ALL_CHANNELS and "out_speed" in ALL_CHANNELS and "esno_min" in ALL_CHANNELS

    def test_confirmed_report_sensor_mapping(self) -> None:
        """2026-12-24 用户确认的日报传感器映射（不得混用 15149/13903）。"""
        assert [x.line for x in REPORT_LINES] == [
            "GEO",
            "Starlink（LEO-01）",
            "LEO（Kymeta）",
        ]
        geo = REPORT_LINES_BY_LINE["GEO"]
        assert (geo.business, geo.traffic_sensor_id, geo.ping_sensor_id, geo.esno_sensor_id) == (
            "内网业务",
            15975,
            13867,
            14819,
        )
        starlink = REPORT_LINES_BY_LINE["Starlink（LEO-01）"]
        assert (starlink.business, starlink.traffic_sensor_id, starlink.ping_sensor_id) == (
            "互联网业务",
            15151,
            13871,
        )
        kymeta = REPORT_LINES_BY_LINE["LEO（Kymeta）"]
        assert (kymeta.business, kymeta.traffic_sensor_id, kymeta.ping_sensor_id) == (
            "互联网业务",
            15760,
            13873,
        )
        traffic_ids = {x.traffic_sensor_id for x in REPORT_LINES}
        assert 15149 not in traffic_ids and 13903 not in traffic_ids


class TestBrowse:
    async def test_hierarchy_and_items_cached(self, monkeypatch) -> None:
        calls: list[tuple[str, dict]] = []

        async def fake_get_json(self, path, params):
            calls.append((path, dict(params)))
            content = params.get("content")
            if content == "groups":
                return {
                    "groups": [
                        {"objid": "0", "name": "Root"},
                        {"objid": "15075", "name": "NH8"},
                    ]
                }
            if content == "devices":
                return {
                    "devices": [
                        {"objid": "13866", "name": "JUNIPER_BR__GEO_NH8", "group": "NH8"},
                        {"objid": "13899", "name": "OTHER", "group": "Other"},
                    ]
                }
            if content == "sensors":
                return {
                    "sensors": [
                        {
                            "objid": "13867",
                            "name": "Ping",
                            "device": "JUNIPER_BR__GEO_NH8",
                            "group": "NH8",
                            "status": "Up",
                            "type": "Ping",
                        },
                        {
                            "objid": "15975",
                            "name": "ge-0/0/2 TRAFEGO PETROBRAS-GEO",
                            "device": "JUNIPER_BR__GEO_NH8",
                            "group": "NH8",
                            "status": "Up",
                            "type": "SNMP Traffic 64bit",
                        },
                    ]
                }
            if content == "groups" and params.get("count") == 1:
                return {"groups": [{"objid": "1", "name": "x"}]}
            return {}

        monkeypatch.setattr(OlsAdapter, "_get_json", fake_get_json)
        a = make_adapter("ns-browse")
        assert await a.test_connection() is True

        groups = await a.list_host_groups()
        assert groups == [{"group_id": "15075", "name": "NH8"}]
        await a.list_host_groups()
        # 第二次命中缓存，不再请求
        assert sum(1 for _, p in calls if p.get("content") == "groups") == 2  # test_connection + 首次

        hosts = await a.list_hosts(["15075"])
        assert [h["host_id"] for h in hosts] == ["13866"]
        items = await a.list_items(["13866"])
        ids = {i["item_id"] for i in items}
        assert "p:13867:ping" in ids
        assert "p:13867:outage_sec" in ids
        assert "p:15975:out_speed" in ids
        # 每个 item 带周期属性
        ping_item = next(i for i in items if i["item_id"] == "p:13867:ping")
        assert ping_item["units"] == "ms" and ping_item["host_id"] == "13866"

        # 未命中的组 id 返回空（不能退化成全量）
        assert await a.list_hosts(["99999"]) == []


class TestTrendMapping:
    async def test_hourly_ping_and_traffic(self, monkeypatch) -> None:
        start, end = period_to_unix_range("2026-12-13", "America/Sao_Paulo")
        h0 = start
        h1 = start + 3600

        async def fake_hourly(self, sensor_id, sdate, edate):
            if sensor_id == 13867:
                return [
                    {
                        "clock": h0,
                        "cells": {
                            "Ping Time": "590.9",
                            "Minimum": "580.0",
                            "Maximum": "600.0",
                            "Packet Loss": "0.0",
                            "Downtime": "0.0",
                            "coverage": "100 %",
                        },
                    },
                    {
                        "clock": h1,
                        "cells": {
                            "Ping Time": "-",  # 空值必须跳过，不能当 0
                            "Minimum": "-",
                            "Maximum": "-",
                            "Packet Loss": "-",
                        },
                    },
                ]
            if sensor_id == 15975:
                return [
                    {
                        "clock": h0,
                        "cells": {
                            "Traffic Out (speed)": "1000",  # Byte/s -> 8000 bit/s
                            "Traffic Out (volume)": "3600",
                            "Traffic In (speed)": "500",
                            "Traffic In (volume)": "1800",
                        },
                    }
                ]
            return []

        monkeypatch.setattr(OlsAdapter, "_history_hourly", fake_hourly)
        a = make_adapter("ns-trend")
        keys = [
            "p:13867:ping",
            "p:13867:loss",
            "p:15975:out_speed",
            "p:15975:out_vol",
        ]
        mapping = await a.normalize_item_keys(keys)
        rows = await a.fetch_trend_data(list(mapping.values()), start, end)
        by: dict[int, list[dict]] = {}
        for r in rows:
            by.setdefault(r["item_id"], []).append(r)

        ping_rows = by[mapping["p:13867:ping"]]
        assert len(ping_rows) == 1  # 第二小时空值被跳过
        assert ping_rows[0]["value_avg"] == pytest.approx(590.9)
        assert ping_rows[0]["value_min"] == pytest.approx(580.0)
        assert ping_rows[0]["value_max"] == pytest.approx(600.0)
        assert by[mapping["p:13867:loss"]][0]["value_avg"] == 0.0

        speed = by[mapping["p:15975:out_speed"]][0]
        assert speed["value_avg"] == pytest.approx(8000.0)  # ×8 换算成 bit/s
        vol = by[mapping["p:15975:out_vol"]][0]
        assert vol["value_avg"] == pytest.approx(3600.0)

    async def test_raw_esno_extremes(self, monkeypatch) -> None:
        start, end = period_to_unix_range("2026-12-13", "America/Sao_Paulo")
        hour = start

        async def fake_raw(self, sensor_id, sdate, edate):
            assert sensor_id == 14819
            return {hour: {"min": 133.0, "max": 144.0, "avg": 138.0}}

        monkeypatch.setattr(OlsAdapter, "_history_raw_hourly", fake_raw)
        a = make_adapter("ns-raw")
        keys = ["p:14819:esno_min", "p:14819:esno_max"]
        mapping = await a.normalize_item_keys(keys)
        rows = await a.fetch_trend_data(list(mapping.values()), start, end)
        assert len(rows) == 2
        for r in rows:
            assert r["value_min"] == pytest.approx(13.3)
            assert r["value_max"] == pytest.approx(14.4)
            assert r["value_avg"] == pytest.approx(13.8)


class TestSlaDerivation:
    async def test_outage_and_paused_math(self, monkeypatch) -> None:
        start, end = period_to_unix_range("2026-12-21", "America/Sao_Paulo")
        # 1) 一条跨区间起点的中断：本期前开始、start+1800 结束 -> 计 1800s + 1 次
        # 2) 03:40:32 -> 03:41:11（39s）-> 计 39s + 1 次
        # 3) 05:00:00 -> 05:10:00 Paused -> 不计中断，有效时长减 600s
        out2_start = start + 3 * 3600 + 40 * 60 + 32
        out2_end = out2_start + 39
        pause_start = start + 5 * 3600
        pause_end = pause_start + 600

        async def fake_messages(self):
            return {
                "intervals": {
                    "13873": {
                        "outages": [
                            (start - 600, start + 1800),
                            (out2_start, out2_end),
                        ],
                        "paused": [(pause_start, pause_end)],
                    }
                },
                "oldest": start - 86400,
                "newest": end,
            }

        monkeypatch.setattr(OlsAdapter, "_message_data", fake_messages)
        a = make_adapter("ns-sla")
        keys = [
            "p:13873:outage_sec",
            "p:13873:outage_count",
            "p:13873:effective_sec",
            "p:13873:online_sec",
        ]
        mapping = await a.normalize_item_keys(keys)
        rows = await a.fetch_trend_data(list(mapping.values()), start, end)
        by: dict[int, list[dict]] = {}
        for r in rows:
            by.setdefault(r["item_id"], []).append(r)

        def total(k: str) -> float:
            return sum(r["value_avg"] for r in by[mapping[k]])

        assert total("p:13873:outage_sec") == pytest.approx(1800 + 39)
        assert total("p:13873:outage_count") == pytest.approx(2.0)
        assert total("p:13873:effective_sec") == pytest.approx(86400 - 600)
        assert total("p:13873:online_sec") == pytest.approx(86400 - 600 - 1800 - 39)
        # 每天 24 个小时桶
        assert len(by[mapping["p:13873:outage_sec"]]) == 24

    async def test_open_outage_extends_to_period_end(self, monkeypatch) -> None:
        start, end = period_to_unix_range("2026-12-21", "America/Sao_Paulo")
        # 中断在区间开始前 1000s 发生且始终未恢复 -> 整段都算中断
        async def fake_messages(self):
            return {
                "intervals": {"13873": {"outages": [(start - 1000, None)], "paused": []}},
                "oldest": start - 86400,
                "newest": end,
            }

        monkeypatch.setattr(OlsAdapter, "_message_data", fake_messages)
        a = make_adapter("ns-open")
        mapping = await a.normalize_item_keys(["p:13873:outage_sec"])
        rows = await a.fetch_trend_data(list(mapping.values()), start, end)
        assert sum(r["value_avg"] for r in rows) == pytest.approx(86400.0)


class TestMisc:
    def test_https_required_and_secret_required(self) -> None:
        from app.services.adapters.base import AdapterAuthError, AdapterConnectionError

        with pytest.raises(AdapterConnectionError):
            OlsAdapter({"url": "http://status.ols-br.com", "username": "u"}, "p")
        with pytest.raises(AdapterAuthError):
            OlsAdapter({"url": "https://x", "username": ""}, "p")

    async def test_invalid_key_rejected(self) -> None:
        a = make_adapter("ns-bad")
        with pytest.raises(AdapterAPIError):
            await a.normalize_item_keys(["bad-key"])
