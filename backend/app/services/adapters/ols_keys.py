"""OLS(PRTG) 定位串与通道目录。

PRTG 的一个「可取数对象」是 **(传感器 id, 通道名)**，通道名带空格/括号/中文，
而 ``calc_engine`` 要求 ``item_id`` 为整数（见 aiops_keys.py 的同类说明）。因此：

- ``query_config`` 存稳定定位串 ``p:<sensor_objid>:<channel_key>``
- 计算时经 ``normalize_item_keys`` 换成进程内合成整数，取数时反查

``channel_key`` 用固定 slug（不是 PRTG 展示名），避免界面语言/大小写变化导致
配置失效；真实 PRTG 通道名（``usecaption=1``）见各 ``ChannelSpec.caption``。
"""

from dataclasses import dataclass
import re

PREFIX = "p"

_LOCATOR_RE = re.compile(r"^p:(\d+):([a-z0-9_]+)$")


@dataclass(frozen=True)
class ChannelSpec:
    """一个可选通道。"""

    key: str
    label: str
    unit: str
    #: PRTG historicdata 的通道名（usecaption=1）；虚拟通道为 None
    caption: str | None = None
    #: 数值缩放：流量 speed Byte/s -> bit/s 乘 8；Es/N0 原始值 0.1dB -> dB 乘 0.1
    scale: float = 1.0
    #: 由同传感器的伴随通道补 values_min / values_max（如 Ping 的 Minimum/Maximum）
    min_caption: str | None = None
    max_caption: str | None = None
    #: hourly=取小时历史通道；sla=消息事件派生；raw_extreme=原始采样点派生极值
    kind: str = "hourly"
    #: kind=sla / raw_extreme 时用：outage_sec / effective_sec / online_sec /
    #: outage_count / min / max
    derived: str | None = None


@dataclass(frozen=True)
class OlsRef:
    sensor_id: int
    channel_key: str


@dataclass(frozen=True)
class OlsReportLine:
    """南海八号 OLS 日报的「业务 × 线路」传感器映射（2026-12-24 用户确认）。

    - 流量传感器：上行/流出峰值带宽与流入/流出总流量
    - Ping 传感器：在线率、延迟、丢包等
    - esno_sensor_id：GEO 专属 Es/N0
    """

    business: str
    line: str
    traffic_sensor_id: int
    ping_sensor_id: int
    esno_sensor_id: int | None = None


#: 现有 OLS 日报实际使用的传感器（已与 2026-12-13 日报逐项核对一致）。
#: 注意：15149（LEO-01 Petrobras）与 13903（LEO-02 WAN）属于**其他接口统计口径**，
#: 现有日报**使用 15151 与 15760**，不要混用。
REPORT_LINES: tuple[OlsReportLine, ...] = (
    OlsReportLine(
        business="内网业务",
        line="GEO",
        traffic_sensor_id=15975,
        ping_sensor_id=13867,
        esno_sensor_id=14819,
    ),
    OlsReportLine(
        business="互联网业务",
        line="Starlink（LEO-01）",
        traffic_sensor_id=15151,
        ping_sensor_id=13871,
    ),
    OlsReportLine(
        business="互联网业务",
        line="LEO（Kymeta）",
        traffic_sensor_id=15760,
        ping_sensor_id=13873,
    ),
)
#: 公共上网流量走独立 Starlink 平台，不在这份 OLS 映射里。
REPORT_LINES_BY_LINE: dict[str, OlsReportLine] = {x.line: x for x in REPORT_LINES}


# ---------------------------------------------------------------------------
# 通道目录（按传感器 type 展开；2026-12-24 实测字段名）
# ---------------------------------------------------------------------------
# 注意：`Downtime` / `coverage` 实测在真实中断（39~36 秒 Down）时仍是 0.0 / 100 %，
# 不能用来算可用率；保留仅作诊断。可用率必须用 SLA 事件派生通道。

_COVERAGE = ChannelSpec(
    key="coverage", label="覆盖率(PRTG)", unit="%", caption="coverage"
)
_DOWNTIME = ChannelSpec(
    key="downtime", label="Downtime(PRTG 仅诊断)", unit="%", caption="Downtime"
)

_PING_CHANNELS: tuple[ChannelSpec, ...] = (
    ChannelSpec(
        key="ping",
        label="Ping Time（平均延迟）",
        unit="ms",
        caption="Ping Time",
        min_caption="Minimum",
        max_caption="Maximum",
    ),
    ChannelSpec(key="loss", label="丢包率", unit="%", caption="Packet Loss"),
    _COVERAGE,
    _DOWNTIME,
    ChannelSpec(
        key="outage_sec", label="中断时长", unit="s", kind="sla", derived="outage_sec"
    ),
    ChannelSpec(
        key="effective_sec",
        label="有效统计时长",
        unit="s",
        kind="sla",
        derived="effective_sec",
    ),
    ChannelSpec(
        key="online_sec", label="在线时长", unit="s", kind="sla", derived="online_sec"
    ),
    ChannelSpec(
        key="outage_count",
        label="中断次数",
        unit="次",
        kind="sla",
        derived="outage_count",
    ),
)


def _traffic_channels() -> tuple[ChannelSpec, ...]:
    out: list[ChannelSpec] = []
    for raw, zh in (("Out", "上行/流出"), ("In", "下行/流入"), ("Total", "合计")):
        out.append(
            ChannelSpec(
                key=f"{raw.lower()}_speed",
                label=f"{zh}带宽（小时平均）",
                unit="bit/s",
                caption=f"Traffic {raw} (speed)",
                scale=8.0,  # 实测 speed 单位 Byte/s
            )
        )
    for raw, zh in (("Out", "上行/流出"), ("In", "下行/流入"), ("Total", "合计")):
        out.append(
            ChannelSpec(
                key=f"{raw.lower()}_vol",
                label=f"{zh}流量（小时累计）",
                unit="B",
                caption=f"Traffic {raw} (volume)",
            )
        )
    out.extend((_COVERAGE, _DOWNTIME))
    return tuple(out)


_TRAFFIC_CHANNELS: tuple[ChannelSpec, ...] = _traffic_channels()

_ESNO_CHANNELS: tuple[ChannelSpec, ...] = (
    ChannelSpec(
        key="esno",
        label="Es/N0（小时平均）",
        unit="dB",
        caption="Value",
        scale=0.1,  # 实测 Value 原始单位 0.1 dB（139.8 -> 13.98 dB）
    ),
    ChannelSpec(
        key="esno_min",
        label="Es/N0 最低值（原始点）",
        unit="dB",
        scale=0.1,
        kind="raw_extreme",
        derived="min",
    ),
    ChannelSpec(
        key="esno_max",
        label="Es/N0 最高值（原始点）",
        unit="dB",
        scale=0.1,
        kind="raw_extreme",
        derived="max",
    ),
    ChannelSpec(
        key="esno_avg",
        label="Es/N0 平均值（原始点）",
        unit="dB",
        scale=0.1,
        kind="raw_extreme",
        derived="avg",
    ),
    _COVERAGE,
)


#: 所有支持过的通道（按 key 扁平索引；同 key 的 spec 跨传感器类型一致）
ALL_CHANNELS: dict[str, ChannelSpec] = {
    spec.key: spec
    for spec in (*_PING_CHANNELS, *_TRAFFIC_CHANNELS, *_ESNO_CHANNELS)
}


def channels_for_sensor(sensor: dict) -> tuple[ChannelSpec, ...]:
    """按传感器元信息（type / name）返回可选通道。

    实测 PRTG 传感器 ``type``：
    - ``Ping``（日报用 13867/13871/13873，见 ``REPORT_LINES``）
    - ``SNMP Traffic 64bit``（日报用 15975/15151/15760；15149/13903 属于其他口径）
    - ``SNMP Custom``（Es/N0 14819）
    其它类型（Uptime / Custom Table / Custom Advanced）暂不暴露。
    """
    stype = str(sensor.get("type") or "").strip()
    if stype == "Ping":
        return _PING_CHANNELS
    if stype.startswith("SNMP Traffic"):
        return _TRAFFIC_CHANNELS
    if stype == "SNMP Custom":
        name = str(sensor.get("name") or "").strip().lower()
        if "es/n0" in name or "esn0" in name:
            return _ESNO_CHANNELS
    return ()


def encode_ref(sensor_id: int | str, channel_key: str) -> str:
    """组装定位串 ``p:<sensor_id>:<channel_key>``。"""
    key = str(channel_key).strip()
    if key not in ALL_CHANNELS:
        raise ValueError(f"未知的 OLS 通道: {channel_key!r}")
    return f"{PREFIX}:{int(sensor_id)}:{key}"


def decode_ref(locator: str) -> OlsRef:
    """解析定位串；格式非法或通道未知时抛 ValueError。"""
    m = _LOCATOR_RE.match(str(locator or "").strip())
    if not m:
        raise ValueError(f"OLS 定位串格式非法: {str(locator)[:48]!r}")
    channel_key = m.group(2)
    if channel_key not in ALL_CHANNELS:
        raise ValueError(f"OLS 通道未知: {channel_key!r}")
    return OlsRef(sensor_id=int(m.group(1)), channel_key=channel_key)
