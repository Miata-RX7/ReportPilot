"""OLS(PRTG) 数据源适配器（2026-12-24）。

实测接口（status.ols-br.com，PRTG 20.3.62）：
- 认证：``GET /api/getpasshash.htm?username=&password=`` 返回数字串 passhash，
  之后所有请求带 ``username`` + ``passhash`` query 参数
- 目录：``table.json`` 的 ``content=groups|devices|sensors``
- 历史：``historicdata.json?id=&sdate=&edate=&avg=3600&usecaption=1``
  - ``sdate``/``edate`` 为 **America/Sao_Paulo** 本地时间（``YYYY-MM-DD-HH-MM-SS``，
    左闭右开）；行时间字段为 ``DD/MM/YYYY HH:MM:SS - HH:MM:SS``
  - ``avg=0`` 返回原始采样点（每点约 1 分钟，字段 value / value_raw / coverage）
- 消息：``table.json?content=messages&columns=...&count=N`` 返回最近 N 条（无服务端
  objid/时间过滤，实测 filter_objid/sdate/edate 均不生效），需本地排序过滤
- 缺口：``getobjectstatus.htm`` 对传感器/设备返回 ``Not found``；``content=channels``
  为空；通道清单只能按 sensor type 静态映射（见 ols_keys.py）

实现约定：
- 凭据（密码）只在内存里换 passhash，模块级缓存按 (url, username, sha256(密码)) 隔离；
  任何异常信息/日志都不得包含 URL 查询串或凭据（红线）
- 浏览类缓存复用 base._cached（TTL 300/120s，按数据源 id 隔离，single-flight）
- historicdata / messages 也走 base._cached（TTL 300 / 600s）
- SLA（中断秒数/在线秒数/中断次数）基于 messages 的 Down→Up/Paused 状态机；
  **不用**小时 ``Downtime`` 通道（实测短中断时恒为 0）
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import logging
import re
import threading
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.services.adapters.base import (
    LIST_CHILDREN_TTL,
    LIST_GROUPS_TTL,
    AdapterAPIError,
    AdapterAuthError,
    AdapterConnectionError,
    DataSourceAdapter,
    _cached,
)
from app.services.adapters.ols_keys import (
    ALL_CHANNELS,
    ChannelSpec,
    OlsRef,
    channels_for_sensor,
    decode_ref,
    encode_ref,
)

logger = logging.getLogger(__name__)

SAO_PAULO = ZoneInfo("America/Sao_Paulo")

#: 一次拉多少条 PRTG 消息（实测 40000 条 ≈ 31 天 / 4.6MB / 25s；TTL 600s 内复用）
MESSAGES_COUNT = 40000
#: 历史/消息缓存秒数
HISTORY_TTL = 300.0
RAW_HISTORY_TTL = 600.0
MESSAGES_TTL = 600.0

_PRTG_HOUR_RE = re.compile(r"^\s*(\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2})")
_NUM_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")


# ---------------------------------------------------------------------------
# 定位串 <-> 合成整数（与 AIOps 同一套模式，见 aiops_adapter.py）
# ---------------------------------------------------------------------------
_KEY_REGISTRY: dict[str, int] = {}
_KEY_REVERSE: dict[int, str] = {}
_KEY_LOCK = threading.Lock()
_KEY_SEQ = itertools.count(1)


def _register_key(key: str) -> int:
    with _KEY_LOCK:
        got = _KEY_REGISTRY.get(key)
        if got is None:
            got = next(_KEY_SEQ)
            _KEY_REGISTRY[key] = got
            _KEY_REVERSE[got] = key
        return got


def _lookup_key(synthetic_id: int) -> str:
    with _KEY_LOCK:
        got = _KEY_REVERSE.get(int(synthetic_id))
    if got is None:
        raise AdapterAPIError(None, "OLS 定位串未注册（须先经 normalize_item_keys 归一）")
    return got


def _to_number(raw: Any) -> float | None:
    """PRTG 单元格 -> float；'-'/空/非数字返回 None（绝不把空值当 0）。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip().replace("%", "").replace(" ", "")
    if not text or text in ("-", "--", "n/a", "N/A"):
        return None
    m = _NUM_RE.search(text)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def _parse_sp_time(raw: Any) -> datetime | None:
    """``DD/MM/YYYY HH:MM:SS``（可带 `` - HH:MM:SS`` 后缀）-> 圣保罗时区 datetime。"""
    if raw is None:
        return None
    m = _PRTG_HOUR_RE.match(str(raw))
    if not m:
        return None
    try:
        dt = datetime.strptime(m.group(1), "%d/%m/%Y %H:%M:%S")
    except ValueError:
        return None
    return dt.replace(tzinfo=SAO_PAULO)


def _hour_floor(ts: int) -> int:
    return (int(ts) // 3600) * 3600


def _overlap(a: int, b: int, c: int, d: int) -> int:
    """[a,b) 与 [c,d) 的交集长度（秒）。"""
    return max(0, min(b, d) - max(a, c))


def _hours_in_range(start: int, end: int) -> list[tuple[int, int, int]]:
    """把 [start,end) 切成整点小时桶 -> [(clock, 桶起, 桶止)]。"""
    out: list[tuple[int, int, int]] = []
    h = _hour_floor(start)
    while h < end:
        out.append((h, max(h, start), min(h + 3600, end)))
        h += 3600
    return out


class OlsAdapter(DataSourceAdapter):
    """OLS(PRTG) 适配器。"""

    #: OLS/PRTG 数据按圣保罗当地时间切日/月边界（实测 historicdata 的 sdate/edate
    #: 即 Sao Paulo 本地时间）。未显式指定任务时区时，calc_engine 以此作为默认。
    default_timezone: str = "America/Sao_Paulo"

    def __init__(
        self,
        config: dict[str, Any],
        secret: str | None = None,
        cache_ns: Any = None,
    ) -> None:
        super().__init__(config, secret, cache_ns)
        self._url = str(config.get("url") or "").rstrip("/")
        self._username = str(config.get("username") or "").strip()
        self._password = secret or ""
        self._timeout = float(config.get("timeout") or 60)
        self._verify_ssl = bool(config.get("verify_ssl", True))
        if not self._url.lower().startswith("https://"):
            raise AdapterConnectionError("OLS(PRTG) 数据源地址必须为 https://")
        if not self._username or not self._password:
            raise AdapterAuthError("OLS(PRTG) 数据源缺少账号或密码")
        # 凭据指纹：密码变了缓存自然失配；不落盘、不进日志
        digest = hashlib.sha256(self._password.encode("utf-8")).hexdigest()[:16]
        self._auth_key = (self._url, self._username, digest)

    # ------------------------------------------------------------------
    # HTTP / 认证
    # ------------------------------------------------------------------
    async def _passhash(self) -> str:
        cached = _PASSHASH_CACHE.get(self._auth_key)
        if cached:
            return cached
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, verify=self._verify_ssl, follow_redirects=True
            ) as client:
                r = await client.get(
                    self._url + "/api/getpasshash.htm",
                    params={
                        "username": self._username,
                        "password": self._password,
                    },
                )
        except httpx.TimeoutException:
            raise AdapterConnectionError("OLS(PRTG) 认证请求超时") from None
        except httpx.HTTPError as exc:
            raise AdapterConnectionError(
                f"OLS(PRTG) 认证请求失败: {type(exc).__name__}"
            ) from None
        if r.status_code in (401, 403):
            raise AdapterAuthError("OLS(PRTG) 账号或密码错误")
        if r.status_code != 200:
            raise AdapterConnectionError(f"OLS(PRTG) 认证返回 HTTP {r.status_code}")
        text = (r.text or "").strip()
        if not text.isdigit():
            raise AdapterAuthError("OLS(PRTG) 账号或密码错误（未返回 passhash）")
        _PASSHASH_CACHE[self._auth_key] = text
        return text

    def _drop_auth(self) -> None:
        _PASSHASH_CACHE.pop(self._auth_key, None)

    async def _get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        """带认证的 GET，返回 JSON dict。异常文案不包含 URL/凭据。"""
        passhash = await self._passhash()
        query = {"username": self._username, "passhash": passhash, **params}
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, verify=self._verify_ssl, follow_redirects=True
            ) as client:
                r = await client.get(self._url + path, params=query)
        except httpx.TimeoutException:
            raise AdapterConnectionError("OLS(PRTG) 请求超时") from None
        except httpx.HTTPError as exc:
            raise AdapterConnectionError(
                f"OLS(PRTG) 请求失败: {type(exc).__name__}"
            ) from None
        if r.status_code in (401, 403):
            self._drop_auth()
            raise AdapterAuthError("OLS(PRTG) 认证失败")
        if r.status_code >= 500:
            raise AdapterConnectionError(f"OLS(PRTG) 返回 HTTP {r.status_code}")
        if r.status_code != 200:
            raise AdapterAPIError(None, f"OLS(PRTG) 返回 HTTP {r.status_code}")
        ctype = (r.headers.get("content-type") or "").lower()
        if "json" not in ctype:
            # PRTG 密码过期/错误时常返回 HTTP 200 + HTML 登录页
            self._drop_auth()
            raise AdapterAuthError("OLS(PRTG) 认证失败或返回了非 JSON 响应")
        try:
            data = r.json()
        except ValueError:
            self._drop_auth()
            raise AdapterAuthError("OLS(PRTG) 认证失败（响应不是合法 JSON）") from None
        if not isinstance(data, dict):
            raise AdapterAPIError(None, "OLS(PRTG) 响应结构异常")
        return data

    async def test_connection(self) -> bool:
        data = await self._get_json(
            "/api/table.json",
            {"content": "groups", "columns": "objid,name", "count": 1},
        )
        if not isinstance(data.get("groups"), list):
            raise AdapterAPIError(None, "OLS(PRTG) 响应缺少 groups 列表")
        return True

    # ------------------------------------------------------------------
    # 目录（groups / devices / sensors）
    # ------------------------------------------------------------------
    @property
    def _ns(self) -> tuple[Any, str]:
        return (self._cache_ns, "ols")

    async def _load_groups(self) -> list[dict[str, str]]:
        data = await self._get_json(
            "/api/table.json",
            {
                "content": "groups",
                "columns": "objid,name,probe,status",
                "count": 200,
            },
        )
        rows = data.get("groups") or []
        out: list[dict[str, str]] = []
        for row in rows:
            gid = str(row.get("objid") or "").strip()
            if not gid or gid == "0":  # 跳过 Root
                continue
            out.append(
                {
                    "group_id": gid,
                    "name": str(row.get("name") or gid),
                }
            )
        return out

    async def _groups(self) -> list[dict[str, str]]:
        return await _cached(self._ns, ("groups",), LIST_GROUPS_TTL, self._load_groups)

    async def _load_devices(self) -> list[dict[str, str]]:
        data = await self._get_json(
            "/api/table.json",
            {
                "content": "devices",
                "columns": "objid,name,group,status",
                "count": 500,
            },
        )
        out: list[dict[str, str]] = []
        for row in data.get("devices") or []:
            did = str(row.get("objid") or "").strip()
            if not did:
                continue
            out.append(
                {
                    "device_id": did,
                    "name": str(row.get("name") or did),
                    "group": str(row.get("group") or ""),
                }
            )
        return out

    async def _devices(self) -> list[dict[str, str]]:
        return await _cached(
            self._ns, ("devices",), LIST_GROUPS_TTL, self._load_devices
        )

    async def _load_sensors(self) -> list[dict[str, str]]:
        data = await self._get_json(
            "/api/table.json",
            {
                "content": "sensors",
                "columns": "objid,name,device,group,status,type",
                "count": 500,
            },
        )
        out: list[dict[str, str]] = []
        for row in data.get("sensors") or []:
            sid = str(row.get("objid") or "").strip()
            if not sid:
                continue
            out.append(
                {
                    "sensor_id": sid,
                    "name": str(row.get("name") or sid),
                    "device": str(row.get("device") or ""),
                    "group": str(row.get("group") or ""),
                    "status": str(row.get("status") or ""),
                    "type": str(row.get("type") or ""),
                }
            )
        return out

    async def _sensors(self) -> list[dict[str, str]]:
        return await _cached(self._ns, ("sensors",), LIST_CHILDREN_TTL, self._load_sensors)

    async def list_host_groups(self) -> list[dict[str, Any]]:
        return [
            {"group_id": g["group_id"], "name": g["name"]}
            for g in await self._groups()
        ]

    async def list_hosts(
        self, group_ids: list[str], q: str | None = None
    ) -> list[dict[str, Any]]:
        groups = await self._groups()
        by_id = {g["group_id"]: g["name"] for g in groups}
        wanted_names = {by_id[str(g)] for g in group_ids if str(g) in by_id}
        if not wanted_names:
            # 传了未命中的组 id（可能是 Root 或已被删）：返回空而不是全量
            return []
        devices = await self._devices()
        keyword = (q or "").strip().lower()
        out: list[dict[str, Any]] = []
        for d in devices:
            if d["group"] not in wanted_names:
                continue
            if keyword and keyword not in d["name"].lower():
                continue
            gid = next(
                (g["group_id"] for g in groups if g["name"] == d["group"]), ""
            )
            out.append(
                {
                    "host_id": d["device_id"],
                    "name": d["name"],
                    "groups": (
                        [{"group_id": gid, "name": d["group"]}] if gid else []
                    ),
                }
            )
        out.sort(key=lambda r: r["name"])
        return out

    async def list_items(
        self, host_ids: list[str], value_types: list[int] | None = None
    ) -> list[dict[str, Any]]:
        devices = await self._devices()
        dev_by_id = {d["device_id"]: d for d in devices}
        name_to_id: dict[str, str] = {}
        for d in devices:
            name_to_id.setdefault(d["name"], d["device_id"])
        selected_names = {
            dev_by_id[str(h)]["name"] for h in host_ids if str(h) in dev_by_id
        }
        if not selected_names:
            return []
        sensors = await self._sensors()
        out: list[dict[str, Any]] = []
        for s in sorted(sensors, key=lambda x: int(x["sensor_id"]) if x["sensor_id"].isdigit() else 0):
            if s["device"] not in selected_names:
                continue
            specs = channels_for_sensor(
                {"type": s.get("type"), "name": s.get("name")}
            )
            if not specs:
                continue
            dev_id = name_to_id.get(s["device"], "")
            for spec in specs:
                try:
                    locator = encode_ref(int(s["sensor_id"]), spec.key)
                except ValueError:
                    continue
                out.append(
                    {
                        "item_id": locator,
                        "name": f"{s['name']} · {spec.label}",
                        "key": spec.key,
                        "host_id": dev_id,
                        "host": s["device"],
                        "value_type": 0,
                        "units": spec.unit,
                    }
                )
        return out

    # ------------------------------------------------------------------
    # 归一：定位串 -> 合成整数
    # ------------------------------------------------------------------
    async def normalize_item_keys(self, keys: list[str]) -> dict[str, int]:
        out: dict[str, int] = {}
        for key in keys:
            try:
                decode_ref(key)
            except ValueError as exc:
                raise AdapterAPIError(None, str(exc)) from None
            out[key] = _register_key(key)
        return out

    async def get_item_meta(self, item_id: int) -> dict[str, Any] | None:
        try:
            ref = decode_ref(_lookup_key(int(item_id)))
        except ValueError:
            return None
        sensors = await self._sensors()
        sensor = next((s for s in sensors if str(s["sensor_id"]) == str(ref.sensor_id)), None)
        if sensor is None:
            return None
        specs = {
            sp.key: sp
            for sp in channels_for_sensor(
                {"type": sensor.get("type"), "name": sensor.get("name")}
            )
        }
        spec = specs.get(ref.channel_key)
        if spec is None:
            return None
        return {
            "item_id": int(item_id),
            "name": f"{sensor['name']} · {spec.label}",
            "key": spec.key,
            "value_type": 0,
            "units": spec.unit,
            "valuemap": {},
        }

    # ------------------------------------------------------------------
    # 历史数据 / 消息（进程内缓存）
    # ------------------------------------------------------------------
    async def _history_hourly(self, sensor_id: int, sdate: str, edate: str) -> list[dict[str, Any]]:
        async def factory() -> list[dict[str, Any]]:
            data = await self._get_json(
                "/api/historicdata.json",
                {
                    "id": int(sensor_id),
                    "sdate": sdate,
                    "edate": edate,
                    "avg": 3600,
                    "usecaption": 1,
                },
            )
            rows = data.get("histdata") or []
            parsed: list[dict[str, Any]] = []
            for row in rows:
                dt = _parse_sp_time(row.get("datetime"))
                if dt is None:
                    continue
                cells = {
                    str(k): v
                    for k, v in row.items()
                    if k not in ("datetime", "datetime_raw")
                }
                parsed.append({"clock": int(dt.timestamp()), "cells": cells})
            parsed.sort(key=lambda r: r["clock"])
            return parsed

        return await _cached(
            self._ns,
            ("history", "hour", int(sensor_id), sdate, edate),
            HISTORY_TTL,
            factory,
        )

    async def _history_raw_hourly(
        self, sensor_id: int, sdate: str, edate: str
    ) -> dict[int, dict[str, float]]:
        async def factory() -> dict[int, dict[str, float]]:
            data = await self._get_json(
                "/api/historicdata.json",
                {
                    "id": int(sensor_id),
                    "sdate": sdate,
                    "edate": edate,
                    "avg": 0,
                    "usecaption": 1,
                },
            )
            buckets: dict[int, list[float]] = {}
            for row in data.get("histdata") or []:
                dt = _parse_sp_time(row.get("datetime"))
                if dt is None:
                    continue
                val = _to_number(row.get("value_raw"))
                if val is None:
                    val = _to_number(row.get("value"))
                if val is None:
                    # usecaption=1 时字段名是通道展示名（Es/N0 为 "Value"）
                    val = _to_number(row.get("Value"))
                if val is None:
                    for k, v in row.items():
                        if str(k).lower() == "value":
                            val = _to_number(v)
                            break
                if val is None:
                    continue
                buckets.setdefault(_hour_floor(int(dt.timestamp())), []).append(val)
            out: dict[int, dict[str, float]] = {}
            for hour, vals in buckets.items():
                if vals:
                    out[hour] = {
                        "min": min(vals),
                        "max": max(vals),
                        "avg": sum(vals) / len(vals),
                    }
            return out

        return await _cached(
            self._ns,
            ("history", "raw", int(sensor_id), sdate, edate),
            RAW_HISTORY_TTL,
            factory,
        )

    async def _message_data(self) -> dict[str, Any]:
        """拉 PRTG 消息并构造每个传感器的中断/暂停区间（TTL 600s）。

        返回 ``{"intervals": {objid: {"outages": [(s, e|None)], "paused": [...]}},
        "oldest": epoch|None, "newest": epoch|None}``。
        """

        async def factory() -> dict[str, Any]:
            data = await self._get_json(
                "/api/table.json",
                {
                    "content": "messages",
                    "columns": "objid,datetime,status",
                    "count": MESSAGES_COUNT,
                },
            )
            raw_rows = data.get("messages") or []
            events: dict[str, list[tuple[int, str]]] = {}
            all_ts: list[int] = []
            for row in raw_rows:
                oid = str(row.get("objid") or "").strip()
                dt = _parse_sp_time(row.get("datetime"))
                if not oid or dt is None:
                    continue
                ts = int(dt.timestamp())
                all_ts.append(ts)
                events.setdefault(oid, []).append((ts, str(row.get("status") or "").strip()))
            intervals: dict[str, dict[str, list[tuple[int, int | None]]]] = {}
            for oid, evs in events.items():
                evs.sort(key=lambda x: x[0])
                outages: list[tuple[int, int | None]] = []
                paused: list[tuple[int, int | None]] = []
                state = "up"
                out_start: int | None = None
                pause_start: int | None = None
                for ts, st in evs:
                    if st == "Down":
                        if state == "paused" and pause_start is not None:
                            paused.append((pause_start, ts))
                            pause_start = None
                        if state != "down":
                            state = "down"
                            out_start = ts
                    elif st == "Up":
                        if state == "down" and out_start is not None:
                            outages.append((out_start, ts))
                            out_start = None
                        elif state == "paused" and pause_start is not None:
                            paused.append((pause_start, ts))
                            pause_start = None
                        state = "up"
                    elif st == "Paused":
                        if state == "down" and out_start is not None:
                            outages.append((out_start, ts))
                            out_start = None
                        if state != "paused":
                            state = "paused"
                            pause_start = ts
                    elif st == "Resuming":
                        # 从暂停恢复（真正回到 Up 还会再收到 Up）
                        if state == "paused" and pause_start is not None:
                            paused.append((pause_start, ts))
                            pause_start = None
                            state = "up"
                    # Warning / Active / Unknown：不改变中断/可用状态
                if state == "down" and out_start is not None:
                    outages.append((out_start, None))
                if state == "paused" and pause_start is not None:
                    paused.append((pause_start, None))
                intervals[oid] = {"outages": outages, "paused": paused}
            return {
                "intervals": intervals,
                "oldest": min(all_ts) if all_ts else None,
                "newest": max(all_ts) if all_ts else None,
            }

        return await _cached(
            self._ns, ("messages",), MESSAGES_TTL, factory
        )

    async def _sla_hourly(
        self, sensor_id: int, start: int, end: int
    ) -> dict[int, dict[str, float]]:
        """按小时桶产出 SLA 派生值：outage_sec / effective_sec / online_sec / outage_count。"""
        data = await self._message_data()
        oldest = data.get("oldest")
        if oldest is not None and start < int(oldest):
            logger.warning(
                "OLS(PRTG) 消息记录（最近 %d 条）最早仅到 %s，早于统计区间起点 %s，"
                "区间前状态可能不完整 sensor=%d",
                MESSAGES_COUNT,
                datetime.fromtimestamp(int(oldest), SAO_PAULO).isoformat(),
                datetime.fromtimestamp(int(start), SAO_PAULO).isoformat(),
                sensor_id,
            )
        info = (data.get("intervals") or {}).get(str(sensor_id)) or {}
        outages: list[tuple[int, int | None]] = list(info.get("outages") or [])
        paused: list[tuple[int, int | None]] = list(info.get("paused") or [])
        # 开放的区间（末尾未恢复）按「持续到区间结束」处理
        outages = [(a, (b if b is not None else end)) for a, b in outages]
        paused = [(a, (b if b is not None else end)) for a, b in paused]

        buckets = _hours_in_range(start, end)
        out: dict[int, dict[str, float]] = {}
        for clock, b_start, b_end in buckets:
            base = b_end - b_start
            paused_sec = sum(_overlap(a, b, b_start, b_end) for a, b in paused)
            paused_sec = min(base, max(0, paused_sec))
            effective = base - paused_sec
            outage_sec = sum(_overlap(a, b, b_start, b_end) for a, b in outages)
            outage_sec = min(effective, max(0, outage_sec))
            out[clock] = {
                "outage_sec": float(outage_sec),
                "effective_sec": float(effective),
                "online_sec": float(max(0, effective - outage_sec)),
                "outage_count": 0.0,
            }
        # 中断次数：每个与区间相交的中断事件计 1，记到「中断开始时刻（或区间起点）」
        # 所在的小时桶 —— 跨区间起点的事件算本期 1 次，跨边界不会被丢掉
        for a, b in outages:
            if b <= start or a >= end:
                continue
            anchor = max(a, start)
            key = _hour_floor(anchor)
            if key in out:
                out[key]["outage_count"] += 1.0
        return out

    # ------------------------------------------------------------------
    # 取数
    # ------------------------------------------------------------------
    async def fetch_trend_data(
        self, item_ids: list[int], time_from: int, time_till: int
    ) -> list[dict[str, Any]]:
        if not item_ids:
            return []
        # 合成 id -> 定位串 -> 按传感器分组
        grouped: dict[int, list[tuple[int, ChannelSpec]]] = {}
        for sid in item_ids:
            locator = _lookup_key(int(sid))
            try:
                ref: OlsRef = decode_ref(locator)
            except ValueError as exc:
                raise AdapterAPIError(None, str(exc)) from None
            spec = ALL_CHANNELS.get(ref.channel_key)
            if spec is None:
                raise AdapterAPIError(None, f"OLS 通道未知: {ref.channel_key!r}")
            grouped.setdefault(ref.sensor_id, []).append((int(sid), spec))

        start, end = int(time_from), int(time_till)
        sdate = datetime.fromtimestamp(start, SAO_PAULO).strftime("%Y-%m-%d-%H-%M-%S")
        edate = datetime.fromtimestamp(end, SAO_PAULO).strftime("%Y-%m-%d-%H-%M-%S")

        sem = asyncio.Semaphore(4)

        async def one(sensor_id: int, items: list[tuple[int, ChannelSpec]]):
            async with sem:
                return await self._build_sensor_rows(
                    sensor_id, items, start, end, sdate, edate
                )

        results = await asyncio.gather(
            *(one(sid, items) for sid, items in grouped.items())
        )
        out: list[dict[str, Any]] = []
        for rows in results:
            out.extend(rows)
        return out

    async def _build_sensor_rows(
        self,
        sensor_id: int,
        items: list[tuple[int, ChannelSpec]],
        start: int,
        end: int,
        sdate: str,
        edate: str,
    ) -> list[dict[str, Any]]:
        needs_hourly = any(sp.kind == "hourly" for _, sp in items)
        needs_sla = any(sp.kind == "sla" for _, sp in items)
        needs_raw = any(sp.kind == "raw_extreme" for _, sp in items)

        hourly: list[dict[str, Any]] = []
        raw: dict[int, dict[str, float]] = {}
        sla: dict[int, dict[str, float]] = {}
        if needs_hourly:
            hourly = await self._history_hourly(sensor_id, sdate, edate)
        if needs_raw:
            raw = await self._history_raw_hourly(sensor_id, sdate, edate)
        if needs_sla:
            sla = await self._sla_hourly(sensor_id, start, end)

        rows: list[dict[str, Any]] = []
        for syn_id, spec in items:
            if spec.kind == "hourly":
                for rec in hourly:
                    cells = rec["cells"]
                    val = _to_number(cells.get(spec.caption)) if spec.caption else None
                    if val is None:
                        continue
                    val *= spec.scale
                    vmin = val
                    vmax = val
                    if spec.min_caption:
                        mn = _to_number(cells.get(spec.min_caption))
                        if mn is not None:
                            vmin = mn * spec.scale
                    if spec.max_caption:
                        mx = _to_number(cells.get(spec.max_caption))
                        if mx is not None:
                            vmax = mx * spec.scale
                    rows.append(
                        {
                            "item_id": syn_id,
                            "clock": rec["clock"],
                            "value_avg": val,
                            "value_min": vmin,
                            "value_max": vmax,
                        }
                    )
            elif spec.kind == "raw_extreme":
                key = spec.derived or "avg"
                for hour, stats in sorted(raw.items()):
                    if hour < start - start % 3600 or hour >= end:
                        continue
                    vmin = stats["min"] * spec.scale
                    vmax = stats["max"] * spec.scale
                    vavg = stats["avg"] * spec.scale
                    # 三个列都带出来，具体取哪个由用户的 agg（min/max/avg）决定
                    rows.append(
                        {
                            "item_id": syn_id,
                            "clock": hour,
                            "value_avg": vavg,
                            "value_min": vmin,
                            "value_max": vmax,
                        }
                    )
            elif spec.kind == "sla":
                key = spec.derived or "outage_sec"
                for hour, vals in sorted(sla.items()):
                    v = float(vals.get(key, 0.0))
                    rows.append(
                        {
                            "item_id": syn_id,
                            "clock": hour,
                            "value_avg": v,
                            "value_min": v,
                            "value_max": v,
                        }
                    )
        return rows

    async def fetch_latest_value(
        self,
        item_id: int,
        time_from: int | None = None,
        time_till: int | None = None,
    ) -> dict[str, Any] | None:
        locator = _lookup_key(int(item_id))
        ref = decode_ref(locator)
        spec = ALL_CHANNELS.get(ref.channel_key)
        if spec is None:
            return None
        if time_till is not None:
            end = int(time_till)
            start = int(time_from) if time_from is not None else end - 3 * 3600
        else:
            end = int(time.time())
            start = int(time_from) if time_from is not None else end - 3 * 3600
        if end <= start:
            start = end - 3600
        rows = await self.fetch_trend_data([int(item_id)], start, end)
        if not rows:
            return None
        last = max(rows, key=lambda r: int(r["clock"]))
        return {
            "item_id": int(item_id),
            "clock": int(last["clock"]),
            "value": str(last["value_avg"]),
            "units": spec.unit,
        }


#: (url, username, sha256(password)[:16]) -> passhash（仅内存）
_PASSHASH_CACHE: dict[tuple[str, str, str], str] = {}
