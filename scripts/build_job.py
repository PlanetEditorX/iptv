#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import requests
import re
import json
from collections import defaultdict
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
import sys
import time
import random
import urllib.parse

from quality_raw import (
    quality_score,
    phash_distance,
    cache,
    save_all
)

# ============================
# 全局路径
# ============================

ROOT = Path(__file__).resolve().parent.parent
SOURCES_DIR = ROOT / "sources"
STATE_DIR = SOURCES_DIR / "state"
OUTPUT_DIR = ROOT / "output"

LIVE_URLS_FILE = SOURCES_DIR / "live_urls.txt"
CHANNEL_LIST_FILE = SOURCES_DIR / "channel_list.txt"
BLACKLIST_FILE = SOURCES_DIR / "blacklist.txt"

# ============================
# 全局变量
# ============================

WHITELIST_ORDER = []   # 保持顺序的列表
WHITELIST_SET = set()  # 用于快速成员判断
BLACKLIST = []

URL_SOURCE = {}              # URL → 上游源
LOCAL_URLS = set()           # 来自 local_spider 的内网源
SOURCE_FETCHED = {}          # 上游源 → 本次是否成功拉取
SOURCE_TOTAL = defaultdict(int)
SOURCE_FAIL = defaultdict(int)

FILTERED_LOG = defaultdict(list)

# 输出选项（命令行入口会覆盖）
SORT_MODE = "local_high_mid"
SET_GROUP = "true"

# 最低源数量
MINI_RAW_URLS = 5

# 自动创建必要目录（本地调试用）
SOURCES_DIR.mkdir(parents=True, exist_ok=True)
STATE_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# 显示文案 → 内部变量
SORT_MODE_MAP = {
    "本地源 → 高质量":           "local_high",
    "高质量 → 本地源":           "high_local",
    "本地源 → 高质量 → 中质量":   "local_high_mid",
    "高质量 → 本地源 → 中质量":   "high_local_mid",
    "高质量 → 中质量 → 本地源":   "high_mid_local",

    "high_local": "high_local",
    "local_high": "local_high",
    "local_high_mid": "local_high_mid",
    "high_local_mid": "high_local_mid",
    "high_mid_local": "high_mid_local",
}


# ============================
# 工具函数
# ============================

def load_json(path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except:
            return default
    return default

def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def is_numeric_channel(name: str) -> bool:
    n = name.strip()
    n = re.sub(r"[台频道]+$", "", n)
    return n.isdigit()

# ============================
# 频道名关系（用于「一个 URL 被多个频道共用」的假源判定）
# ============================

CJK_RE = re.compile(r"[\u4e00-\u9fff]")

def is_related_channel_name(a: str, b: str) -> bool:
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return True
    if na == nb:
        return True
    # CCTV1 / CCTV13 都是 CCTV 前缀，但属于不同频道，不能算同一家族
    if na.startswith("CCTV") and nb.startswith("CCTV"):
        return False
    return na.startswith(nb) or nb.startswith(na)

def filter_conflicting_urls(channels):
    """
    同一 URL 被多个互不相关的频道名共用 → 典型假源/广告源/占位源，
    从白名单频道里剔除（保留在非白名单频道，交给常规探测淘汰）。
    """
    owners = defaultdict(set)
    for name, urls in channels.items():
        for u in urls:
            owners[normalize_url(u)].add(name)

    dropped = 0
    for name in list(channels.keys()):
        if name not in WHITELIST_SET:
            continue
        kept = []
        for u in channels[name]:
            conflict = None
            for other in owners.get(normalize_url(u), set()):
                if other == name or is_related_channel_name(name, other):
                    continue
                # 只认「像频道名」的占用方：中文名，或另一个 CCTV 频道
                if not CJK_RE.search(other) and not other.startswith("CCTV"):
                    continue
                conflict = other
                break
            if conflict:
                dropped += 1
                print(f"[conflict] {name} 的源同时被「{conflict}」占用，剔除 → {u}", flush=True)
                FILTERED_LOG[name].append({
                    "url": u,
                    "keyword": f"shared:{conflict}",
                    "source": URL_SOURCE.get(u),
                })
            else:
                kept.append(u)
        channels[name] = kept

    print(f"[conflict] 归属冲突剔除 {dropped} 条源\n", flush=True)
    return channels

# ============================
# 名称规范化
# ============================

def normalize_name(name: str) -> str:
    raw = name.strip().upper()

    # CCTV5+ / CCTV-5+ / CCTV5PLUS 必须保留 "+"，否则会被并入 CCTV5
    m_plus = re.match(r"CCTV[- ]?0?(\d+)\s*(\+|PLUS)", raw)
    if m_plus:
        return f"CCTV{m_plus.group(1)}+"

    m = re.match(r"CCTV[- ]?0?(\d+)", raw)
    if m:
        return f"CCTV{m.group(1)}"

    m2 = re.match(r"(.*?卫视)", raw)
    if m2:
        return m2.group(1)

    cleaned = re.sub(r"(4K|8K|HD|FHD|UHD|超清|高清|标清|频道|综合)$", "", raw)
    cleaned = re.sub(r"\d+[MPKp]+$", "", cleaned)
    cleaned = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9+]+", "", cleaned)

    return cleaned

# ============================
# URL 过滤 / 归一化
# ============================

def is_good_url(u: str) -> bool:
    u = u.strip()
    if not u.startswith("http"):
        return False
    if u.endswith("$"):
        return False

    # 真正的组播协议不可远程播放
    low = u.lower()
    if low.startswith(("rtp://", "udp://")):
        return False

    # 目标主机就是组播地址时不可用；http 代理（udpxy）路径里的 /rtp/239.x 是可用源
    try:
        host = urllib.parse.urlparse(u).hostname or ""
    except ValueError:
        return False
    if host.startswith(("239.", "224.")):
        return False

    return True

def looks_local_source(url: str) -> bool:
    """按协议/路径判断是否是内网组播源（rtp/udp/239.x/udpxy 的 /rtp/ 路径）"""
    u = url.lower()
    return (
        u.startswith("rtp://")
        or u.startswith("udp://")
        or "://239." in u
        or "://224." in u
        or "/rtp/" in u
    )

def is_local_source(url: str, from_local_spider=False) -> bool:
    """
    本地源判定：只有来自 local_spider 的内网源才算本地源
    （上游列表里的 udpxy 地址对公网用户无意义，仍按远程源探测后自然淘汰）
    """
    if from_local_spider:
        return looks_local_source(url)
    return url in LOCAL_URLS

from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse

def normalize_url(url: str) -> str:
    if not url.startswith("http"):
        return url

    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query))

    drop_keys = {
        "token", "auth", "ts", "sign", "expires", "expiry",
        "e", "_t", "_ts", "uuid", "session", "sessionid",
        "v", "ver", "random", "r", "t"
    }

    query = {k: v for k, v in query.items() if k.lower() not in drop_keys}
    sorted_query = urlencode(sorted(query.items()))

    path = parsed.path.rstrip("/")
    path = re.sub(r"\.m3u8.*$", ".m3u8", path)
    path = re.sub(r"\.flv.*$", ".flv", path)

    # scheme / host 统一小写；fragment 不参与服务端请求，直接丢弃以避免重复
    return urlunparse((
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        path,
        parsed.params,
        sorted_query,
        ""
    ))

# ============================
# 添加频道源
# ============================

def add_channel(channels, name, url, source_url=None, from_local_spider=False):
    name = normalize_name(name)
    url = normalize_url(url.strip())

    if not name or not url:
        return

    if name not in WHITELIST_SET:
        for key in BLACKLIST:
            if key in name:
                FILTERED_LOG[name].append({
                    "url": url,
                    "keyword": key,
                    "source": source_url
                })
                return

    # 本地源也要加入 channels
    if not is_good_url(url) and not is_local_source(url, from_local_spider):
        return

    # 记录内网源，后续分类/跳过探测都靠这个集合
    if from_local_spider and looks_local_source(url):
        LOCAL_URLS.add(url)

    if source_url == "local_spider":
        URL_SOURCE[url] = "local_spider"
    elif url not in URL_SOURCE:
        URL_SOURCE[url] = source_url

    if url not in channels[name]:
        channels[name].append(url)

# ============================
# 解析 TXT / M3U / JSON
# ============================

def parse_txt_like(content, channels, source_url=None, from_local_spider=False):
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ",http" in line:
            name, url = line.split(",", 1)
        elif "#" in line and "http" in line:
            name, url = line.split("#", 1)
        else:
            continue
        add_channel(channels, name, url, source_url, from_local_spider)

def parse_m3u(content, channels, source_url=None, from_local_spider=False):
    last_name = None
    for line in content.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            if "," in line:
                name = line.split(",", 1)[1].strip()
                # 少数列表写成 "#EXTINF:-1,tvg-id=... ,频道名"（属性在第一个逗号之后），
                # 此时频道名在最后一个逗号之后
                if re.match(r'^[A-Za-z][\w-]*="', name) and "," in name:
                    name = name.rsplit(",", 1)[1].strip()
                last_name = name
        elif line and not line.startswith("#") and last_name:
            add_channel(channels, last_name, line, source_url, from_local_spider)
            last_name = None

def parse_tvbox_json(content, channels, source_url=None):
    try:
        data = json.loads(content)
    except:
        return
    lives = data.get("lives") or []
    for live in lives:
        for ch in live.get("channels", []):
            name = ch.get("name")
            urls = ch.get("urls") or []
            for url in urls:
                add_channel(channels, name, url, source_url)

def detect_and_parse(content, channels, source_url=None, from_local_spider=False):
    text = content.lstrip()
    if text.startswith("{") and '"lives"' in text:
        parse_tvbox_json(text, channels, source_url, from_local_spider)
    elif "#EXTM3U" in text or "#EXTINF" in text:
        parse_m3u(text, channels, source_url, from_local_spider)
    else:
        parse_txt_like(text, channels, source_url, from_local_spider)

# ============================
# 并发测速 + 上游源统计
# ============================

def detect_and_sort_urls(name, urls, is_entertainment=False):
    urls = list(set(urls))
    good_urls = [u for u in urls if is_good_url(u)]
    total = len(good_urls)

    print(f"\n[{name}] 开始检测，共 {total} 条源\n", flush=True)

    results = {}
    THREADS = 4

    with ThreadPoolExecutor(max_workers=THREADS) as exe:
        future_map = {}

        for u in good_urls:

            if is_local_source(u):
                results[u] = 100.0
                print(f"[{name}] 本地源 → 默认 100 分 | {u}", flush=True)

                src = URL_SOURCE.get(u)
                if src:
                    SOURCE_TOTAL[src] += 1
                continue

            src = URL_SOURCE.get(u, "unknown")
            future_map[exe.submit(quality_score, u, src)] = u

        for idx, future in enumerate(as_completed(future_map), start=1):
            url = future_map[future]
            score, cached = future.result()

            info = cache.get(url, {})
            w = info.get("width", 0)
            h = info.get("height", 0)
            bitrate = info.get("bitrate", 0)
            delay = info.get("delay", 0)
            blur = info.get("blur", 0)
            err = info.get("error", "")

            print(
                f"[{name}] {idx}/{total} "
                f"{'缓存' if cached else '检测'} → "
                f"{w}x{h} | {bitrate/1_000_000:.2f}Mbps | 延迟 {delay}s | 清晰度 {blur:.1f} | 得分 {score:.1f}",
                flush=True
            )

            src = URL_SOURCE.get(url)
            if src:
                SOURCE_TOTAL[src] += 1
                if score <= 0:
                    SOURCE_FAIL[src] += 1

            if err in ("timeout", "connection refused", "network unreachable", "dns error"):
                continue

            if score <= 0:
                continue

            results[url] = score

    if is_entertainment:
        filtered = {}
        for url, score in results.items():
            info = cache.get(url, {})
            w = info.get("width", 0)
            h = info.get("height", 0)
            # 媒体频道量大，仍要求有效分辨率，但不再把 720p 以下一律判死
            if w >= 1024 and h >= 576:
                filtered[url] = score
        results = filtered

    print(f"[{name}] 检测完成，可用 {len(results)} / {total}\n", flush=True)

    return sorted(results.keys(), key=lambda u: results[u], reverse=True)

# 同一频道在 TXT / M3U 两次输出中只排序一次
SORTED_CACHE = {}

# 同一频道名下的源，首帧指纹应基本一致（同一时刻同一节目）
PHASH_MAX_DISTANCE = 12
PHASH_MIN_SAMPLES = 4
# 首帧指纹比的是「同一时刻的画面」，而各源是先后几分钟探测的，节目内容本就不同，
# 因此这个过滤会随机误杀；已停用，改由台标共识（filter_watermark）承担。
PHASH_FILTER_ENABLED = False

def filter_consistent(name, urls):
    """
    剔除与同频道其他源画面完全不一致的源（名字冒充/广告台）。
    只有当至少有 4 条源带指纹、且某条源与其余所有源都不相似时才剔除。
    """
    if len(urls) < PHASH_MIN_SAMPLES:
        return urls

    hashed = []
    for u in urls:
        h = cache.get(normalize_url(u), {}).get("phash")
        if isinstance(h, int):
            hashed.append((u, h))

    if len(hashed) < PHASH_MIN_SAMPLES:
        return urls

    dropped = set()
    for u, h in hashed:
        agree = sum(
            1 for v, g in hashed
            if v != u and phash_distance(h, g) <= PHASH_MAX_DISTANCE
        )
        if agree == 0:
            dropped.add(u)

    if not dropped:
        return urls

    # 安全阀：剔除超过一半、或剩余不足 2 条时视为「判断不确定」，全保留
    if len(dropped) * 2 >= len(urls) or len(urls) - len(dropped) < 2:
        print(f"[phash] {name} 画面分歧过大（{len(dropped)}/{len(urls)}），跳过一致性过滤", flush=True)
        return urls

    print(f"[phash] {name} 剔除 {len(dropped)} 个画面与同频道不一致的源", flush=True)
    return [u for u in urls if u not in dropped]

# 同一频道名下，角部「在播台标」区域应一致（指路牌/广告台会明显偏离）
WM_MAX_DIFF_BITS = 110     # 512 bit 里允许的差异位数（实测：同频道多为 1~30，异频道 ≥190）
WM_MIN_SAMPLES = 4         # 至少几条源带指纹才做共识判断
WM_MIN_CONSENSUS = 5       # 主力台标簇至少要有几条源，否则视为判断不确定
WM_MAX_DROP_RATIO = 0.25   # 单频道最多剔除比例，超过说明是渲染差异而非假源

def wm_diff(a, b):
    try:
        return bin(int(a) ^ int(b)).count("1")
    except (TypeError, ValueError):
        return 512

def filter_watermark(name, urls):
    """
    同频道多源台标共识：角部区域（左/右上）指纹与同频道其他源都不相似的源剔除。
    只在样本足够、且剔除后仍有多数源时才动手，避免误杀。
    """
    if len(urls) < WM_MIN_SAMPLES:
        return urls

    samples = []
    for u in urls:
        info = cache.get(normalize_url(u), {})
        tl, tr = info.get("wm_tl"), info.get("wm_tr")
        if isinstance(tl, int) and isinstance(tr, int):
            samples.append((u, tl, tr))

    if len(samples) < WM_MIN_SAMPLES:
        return urls

    agrees = {}
    for u, tl, tr in samples:
        agree = 0
        for v, vl, vr in samples:
            if v == u:
                continue
            if min(wm_diff(tl, vl), wm_diff(tr, vr)) <= WM_MAX_DIFF_BITS:
                agree += 1
        agrees[u] = agree

    consensus = max(agrees.values()) + 1 if agrees else 0
    dropped = {u for u, n in agrees.items() if n == 0}

    if not dropped:
        return urls

    # 没有形成明显的主力台标簇 → 说明这台本身各源渲染差异大，不做剔除
    if consensus < WM_MIN_CONSENSUS:
        print(f"[watermark] {name} 台标无共识（最大簇 {consensus}），跳过台标过滤", flush=True)
        return urls

    if len(dropped) > len(urls) * WM_MAX_DROP_RATIO or len(urls) - len(dropped) < 2:
        print(f"[watermark] {name} 台标剔除比例过高（{len(dropped)}/{len(urls)}），跳过台标过滤", flush=True)
        return urls

    print(f"[watermark] {name} 剔除 {len(dropped)} 个台标与同频道不一致的源（主力簇 {consensus} 条）", flush=True)
    return [u for u in urls if u not in dropped]

def get_sorted_urls(name, urls, is_entertainment=False):
    key = (name, is_entertainment)
    if key not in SORTED_CACHE:
        sorted_urls = detect_and_sort_urls(name, urls, is_entertainment)
        if PHASH_FILTER_ENABLED:
            sorted_urls = filter_consistent(name, sorted_urls)
        SORTED_CACHE[key] = filter_watermark(name, sorted_urls)
    return SORTED_CACHE[key]

def score_of(url):
    if is_local_source(url):
        return 100.0
    return cache.get(normalize_url(url), {}).get("score", 0)

def split_by_quality(sorted_urls):
    """远程源分级：高 >90 / 中 75~90 / 低 <=75"""
    high = [u for u in sorted_urls if score_of(u) > 90]
    mid = [u for u in sorted_urls if 75 < score_of(u) <= 90]
    low = [u for u in sorted_urls if score_of(u) <= 75]
    return high, mid, low

# ============================
# TXT 输出
# ============================

def build_output_txt(channels, mode, whitelist_order):
    lines = []

    # ============================
    # 排序模式 → 启用哪些质量档
    # ============================
    if SORT_MODE in ("local_high", "high_local"):
        ENABLE_HIGH = True
        ENABLE_MID  = False
        ENABLE_LOW  = False

    elif SORT_MODE in ("local_high_mid", "high_local_mid", "high_mid_local"):
        ENABLE_HIGH = True
        ENABLE_MID  = True
        ENABLE_LOW  = False

    else:
        ENABLE_HIGH = True
        ENABLE_MID  = False
        ENABLE_LOW  = False

    # ============================
    # 电视台部分
    # ============================
    if mode in ("all", "cctv", "satellite"):
        lines.append("电视频道,#genre#")

        # 遍历白名单顺序列表
        for name in whitelist_order:   # 需要将 whitelist_order 作为参数传入
            # 模式过滤
            if mode == "cctv" and not name.startswith("CCTV"):
                continue
            if mode == "satellite" and name.startswith("CCTV"):
                continue

            # 如果该频道在 channels 中不存在，跳过
            if name not in channels:
                continue

            raw_urls = channels[name]

            # 分离本地源和远程源
            local_urls = [u for u in raw_urls if is_local_source(u)]
            remote_urls = [u for u in raw_urls if not is_local_source(u)]

            # 远程源按质量排序（同一频道只检测一次，TXT/M3U 复用）
            sorted_remote = get_sorted_urls(name, remote_urls)
            high_remote, mid_remote, low_remote = split_by_quality(sorted_remote)

            # 根据启用情况选择远程源
            use_high = high_remote if ENABLE_HIGH else []
            use_mid  = mid_remote  if ENABLE_MID  else []
            use_low  = low_remote  if ENABLE_LOW  else []

            # ============================
            # 排序逻辑（只执行一次）
            # ============================
            if SORT_MODE == "local_high":
                urls = local_urls + use_high

            elif SORT_MODE == "high_local":
                urls = use_high + local_urls

            elif SORT_MODE == "local_high_mid":
                urls = local_urls + use_high + use_mid

            elif SORT_MODE == "high_local_mid":
                urls = use_high + local_urls + use_mid

            elif SORT_MODE == "high_mid_local":
                urls = use_high + use_mid + local_urls

            else:
                urls = local_urls + use_high

            # 输出
            for url in urls:
                lines.append(f"{name},{url}")
            lines.append("")

    # ============================
    # 媒体频道部分（保持原样）
    # ============================
    if mode in ("all", "entertainment"):
        lines.append("媒体频道,#genre#")
        for name in sorted(channels.keys()):
            if name in WHITELIST_SET:
                continue
            raw_urls = channels[name]

            if len(raw_urls) < MINI_RAW_URLS:
                continue

            if is_numeric_channel(name):
                continue

            urls = get_sorted_urls(name, raw_urls, is_entertainment=True)

            for url in urls:
                lines.append(f"{name},{url}")
            lines.append("")

    return "\n".join(lines)

# ============================
# M3U 输出
# ============================

LOGO_BASES = [
    "https://www.xn--rgv465a.top/tvlogo/",
    "https://live.fanmingming.cn/tv/",
    "https://gitee.com/cquptxiong/live/raw/main/tv/"
]

LOGO_CACHE = {}

def build_output_m3u(channels, mode, whitelist_order):
    lines = []
    lines.append("#EXTM3U")

    def get_logo(name):
        if name in LOGO_CACHE:
            return LOGO_CACHE[name]

        if name.startswith("CCTV"):
            num = name.replace("CCTV", "")
            filename_main = f"CCTV-{num}.png"
            filename_alt  = f"CCTV{num}.png"
        else:
            filename_main = f"{name}.png"
            filename_alt  = f"{name}.png"

        filename_main = urllib.parse.quote(filename_main)
        filename_alt  = urllib.parse.quote(filename_alt)

        found = None
        for filename in (filename_main, filename_alt):
            for base in LOGO_BASES:
                url = base + filename
                try:
                    if requests.head(url, timeout=1.5).status_code == 200:
                        found = url
                        break
                except:
                    pass
            if found:
                break

        LOGO_CACHE[name] = found
        return found

    def get_group(name):
        # 白名单中的频道归为“电视频道”，否则归为“媒体频道”
        if name in WHITELIST_SET:   # 全局集合
            return "电视频道"
        return "媒体频道"

    # ============================
    # 排序模式 → 启用哪些质量档（只执行一次）
    # ============================
    if SORT_MODE in ("local_high", "high_local"):
        ENABLE_HIGH = True
        ENABLE_MID  = False
        ENABLE_LOW  = False

    elif SORT_MODE in ("local_high_mid", "high_local_mid", "high_mid_local"):
        ENABLE_HIGH = True
        ENABLE_MID  = True
        ENABLE_LOW  = False

    else:
        ENABLE_HIGH = True
        ENABLE_MID  = False
        ENABLE_LOW  = False

    # ============================
    # 电视台部分
    # ============================
    if mode in ("all", "cctv", "satellite"):
        # 遍历白名单顺序列表
        for name in whitelist_order:   # 需要将 whitelist_order 作为参数传入
            # 模式过滤
            if mode == "cctv" and not name.startswith("CCTV"):
                continue
            if mode == "satellite" and name.startswith("CCTV"):
                continue

            # 如果该频道在 channels 中不存在，跳过
            if name not in channels:
                continue

            raw_urls = channels[name]

            # 分离本地源和远程源
            local_urls = [u for u in raw_urls if is_local_source(u)]
            remote_urls = [u for u in raw_urls if not is_local_source(u)]

            # 远程源按质量排序（同一频道只检测一次，TXT/M3U 复用）
            sorted_remote = get_sorted_urls(name, remote_urls)
            high_remote, mid_remote, low_remote = split_by_quality(sorted_remote)

            # 根据启用情况选择远程源
            use_high = high_remote if ENABLE_HIGH else []
            use_mid  = mid_remote  if ENABLE_MID  else []
            use_low  = low_remote  if ENABLE_LOW  else []

            # ============================
            # 排序逻辑（只执行一次）
            # ============================
            if SORT_MODE == "local_high":
                urls = local_urls + use_high

            elif SORT_MODE == "high_local":
                urls = use_high + local_urls

            elif SORT_MODE == "local_high_mid":
                urls = local_urls + use_high + use_mid

            elif SORT_MODE == "high_local_mid":
                urls = use_high + local_urls + use_mid

            elif SORT_MODE == "high_mid_local":
                urls = use_high + use_mid + local_urls

            else:
                urls = local_urls + use_high

            # ============================
            # 找到最佳远程源（第一个 score>0 的远程源）
            # ============================
            if not urls:
                continue

            best_remote = next(
                (u for u in urls if not is_local_source(u) and score_of(u) > 0),
                None
            )

            # ============================
            # 输出 M3U
            # ============================
            tvg_id = name
            logo = get_logo(name) or ""
            group = get_group(name)

            # 根据 SET_GROUP 决定是否输出 group-title
            if SET_GROUP == "true":
                group_field = f'group-title="{group}" '
            else:
                group_field = ""

            for idx, url in enumerate(urls, start=1):
                norm_url = normalize_url(url)
                info = cache.get(norm_url, {})

                score = score_of(url)
                w = info.get("width", 0)
                h = info.get("height", 0)
                bitrate = info.get("bitrate", 0)
                delay = info.get("delay", 0)
                blur = info.get("blur", 0)

                res = f"{w}x{h}" if w and h else "N/A"

                best_flag = "yes" if url == best_remote else "no"
                local_flag = "yes" if is_local_source(url) else "no"

                extinf = (
                    f'#EXTINF:-1 '
                    f'tvg-id="{tvg_id}" '
                    f'tvg-name="{name}" '
                    f'tvg-logo="{logo}" '
                    f'{group_field}'
                    f'score="{score:.1f}" '
                    f'resolution="{res}" '
                    f'bitrate="{bitrate}" '
                    f'delay="{delay:.2f}" '
                    f'blur="{blur:.2f}" '
                    f'best="{best_flag}" '
                    f'rank="{idx}" '
                    f'local="{local_flag}",{name}'
                )

                lines.append(extinf)
                lines.append(url)

    return "\n".join(lines)

# ============================
# 上游源统计（只写本 job 的统计，失败判定/拉黑在 merge 阶段统一处理）
# ============================

def save_source_stats(mode, live_sources):
    stats = {}
    for src, _label in live_sources:
        fetched = SOURCE_FETCHED.get(src, False)
        stats[src] = {
            "total": SOURCE_TOTAL.get(src, 0),
            "failed": SOURCE_FAIL.get(src, 0),
            "fetched": fetched,
        }
        if not fetched:
            print(f"[source] {src} 拉取失败（被墙/失效）")
        elif stats[src]["total"] == 0:
            print(f"[source] {src} 拉取成功但没命中任何频道")

    save_json(STATE_DIR / f"source_stats_{mode}.json", stats)
    print(f"[source] 已写入 source_stats_{mode}.json（{len(stats)} 个上游）")

# ============================
# 主流程
# ============================

def load_live_urls():
    items = []
    seen = set()
    with LIVE_URLS_FILE.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "$" in line:
                url, name = line.split("$", 1)
            else:
                url, name = line, ""
            url, name = url.strip(), name.strip()
            if not url or url in seen:
                continue
            seen.add(url)
            items.append((url, name))
    return items

def load_channel_whitelist():
    order = []
    s = set()
    if CHANNEL_LIST_FILE.exists():
        with CHANNEL_LIST_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                name = line.strip()
                if name:
                    norm = normalize_name(name)
                    order.append(norm)
                    s.add(norm)
    return order, s

def load_blacklist():
    bl = []
    if BLACKLIST_FILE.exists():
        with BLACKLIST_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                key = line.strip()
                if key:
                    bl.append(key)
    return bl

HTTP_SESSION = requests.Session()

def fetch_text(url, timeout=8, retries=3):
    print(f"[fetch] {url}")
    for attempt in range(1, retries + 1):
        try:
            r = HTTP_SESSION.get(url, timeout=timeout)
            r.raise_for_status()
            if not r.encoding or r.encoding.lower() == "iso-8859-1":
                r.encoding = r.apparent_encoding
            return r.text
        except:
            if attempt == retries:
                print(f"  >>> Skip {url}")
                return ""
            time.sleep(min(2 ** (attempt - 1), 4))

def main(mode):
    # 强制创建 output 目录，避免 GitHub Actions 报错
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    global WHITELIST_SET, WHITELIST_ORDER, BLACKLIST
    WHITELIST_ORDER, WHITELIST_SET = load_channel_whitelist()
    BLACKLIST = load_blacklist()

    # 加载上游源
    live_sources = load_live_urls()
    channels = defaultdict(list)

    # 解析所有上游源
    for src, label in live_sources:
        content = fetch_text(src)
        SOURCE_FETCHED[src] = bool(content and content.strip())
        detect_and_parse(content, channels, source_url=src)

    # 解析本地 spider 源
    local_file = SOURCES_DIR / "local_spider.m3u"
    if local_file.exists():
        print("[local spider] 加载本地 spider 源")
        content = local_file.read_text(encoding="utf-8")
        detect_and_parse(content, channels, source_url="local_spider", from_local_spider=True)

    # 剔除「一个 URL 挂多个不相关频道名」的假源/占位源
    filter_conflicting_urls(channels)

    # ============================
    # 输出 TXT / M3U（永远生成文件）
    # ============================
    txt = build_output_txt(channels, mode, WHITELIST_ORDER)
    m3u = build_output_m3u(channels, mode, WHITELIST_ORDER)

    txt_path = OUTPUT_DIR / f"channels_{mode}.txt"
    m3u_path = OUTPUT_DIR / f"channels_{mode}.m3u"

    # 即使为空也写入，避免 mv output/* 报错
    txt_path.write_text(txt or "", encoding="utf-8")
    m3u_path.write_text(m3u or "", encoding="utf-8")

    # 保存测速缓存
    save_all(mode)

    # 保存黑名单过滤日志
    filtered_file = OUTPUT_DIR / f"filtered_{mode}.json"
    filtered_file.write_text(
        json.dumps(FILTERED_LOG, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    # ============================
    # 上游源统计（失败判定交给 merge 阶段，避免多 job 并发写同一状态文件）
    # ============================
    save_source_stats(mode, live_sources)

    print("\n[done] 构建完成\n")

if __name__ == "__main__":
    # 类型
    mode = sys.argv[1] if len(sys.argv) > 1 else "cctv"
    # 排序（定时任务不传参 / CI 传空串时用默认：本地源 → 高质量 → 中质量）
    raw_sort_mode = sys.argv[2].strip() if len(sys.argv) > 2 else ""
    SORT_MODE = SORT_MODE_MAP.get(raw_sort_mode, "local_high_mid")
    # 分类
    SET_GROUP = sys.argv[3] if len(sys.argv) > 3 else "true"
    main(mode)
