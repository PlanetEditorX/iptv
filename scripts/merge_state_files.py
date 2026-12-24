import argparse
import json
import re
from pathlib import Path
from datetime import datetime, timedelta, timezone

ROOT = Path(__file__).resolve().parent.parent
SOURCES_DIR = ROOT / "sources"
STATE_DIR = SOURCES_DIR / "state"
OUTPUT_DIR = ROOT / "output"

M3U_FILE = OUTPUT_DIR / "channels_all.m3u"
TXT_FILE = OUTPUT_DIR / "channels_all.txt"
README_FILE = ROOT / "README.md"
CHANNEL_LIST_FILE = SOURCES_DIR / "channel_list.txt"

STREAM_FAIL_FILE = STATE_DIR / "stream_fail.json"
UPSTREAM_BLOCKLIST_FILE = STATE_DIR / "upstream_blocklist.json"
UPSTREAM_FAIL_FILE = STATE_DIR / "upstream_fail.json"
LIVE_URLS_FILE = SOURCES_DIR / "live_urls.txt"

# 各模式输出合并顺序
MODE_ORDER = ["cctv", "satellite", "entertainment"]

UPSTREAM_BLOCK_THRESHOLD = 10

# ============================
# JSON 工具
# ============================

def load_json(path):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except:
            return {}
    return {}

def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

# ============================
# 判断本地源
# ============================

def is_local_source(url: str) -> bool:
    u = url.lower()
    return (
        u.startswith("rtp://")
        or u.startswith("udp://")
        or "://239." in u
        or "://224." in u
        or "/rtp/" in u
    )

# ============================
# 合并各模式 M3U（唯一入口，TXT 由最终 M3U 生成）
# ============================

def merge_m3u_files(src_root):
    root = Path(src_root)
    if not root.exists():
        print(f"❌ 源目录不存在：{root}")
        return False

    files = [p for p in root.rglob("channels_*.m3u") if p.name != M3U_FILE.name]
    if not files:
        if M3U_FILE.exists():
            print("（没有各模式 M3U，沿用现有 channels_all.m3u 重建派生文件）")
            return True
        return False

    def sort_key(p: Path):
        m = re.match(r"channels_(\w+)\.m3u$", p.name)
        mode = m.group(1) if m else ""
        idx = MODE_ORDER.index(mode) if mode in MODE_ORDER else len(MODE_ORDER)
        return (idx, str(p))

    files.sort(key=sort_key)

    lines = ["#EXTM3U"]
    seen = set()

    for f in files:
        print(f"合并：{f}")
        last_extinf = None
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line == "#EXTM3U":
                continue
            if line.startswith("#EXTINF"):
                last_extinf = line
                continue
            if not last_extinf:
                continue
            key = (last_extinf, line)
            if key in seen:
                last_extinf = None
                continue
            seen.add(key)
            lines.append(last_extinf)
            lines.append(line)
            last_extinf = None

    M3U_FILE.parent.mkdir(parents=True, exist_ok=True)
    M3U_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"✅ channels_all.m3u：{len(seen)} 条源")
    return True

# ============================
# 解析最终 M3U（带 score / resolution / rank / local / group）
# ============================

def parse_m3u():
    channels = {}
    last_name = None
    last_info = {}

    if not M3U_FILE.exists():
        print("❌ channels_all.m3u 不存在")
        return channels

    for line in M3U_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()

        if line.startswith("#EXTINF"):
            # 频道名
            if "," in line:
                last_name = line.split(",", 1)[1].strip()

            # 提取字段
            m_score = re.search(r'score="([\d\.]+)"', line)
            m_res   = re.search(r'resolution="([^"]+)"', line)
            m_rank  = re.search(r'rank="(\d+)"', line)
            m_local = re.search(r'local="(yes|no)"', line)
            m_group = re.search(r'group-title="([^"]*)"', line)

            last_info = {
                "score": float(m_score.group(1)) if m_score else 0,
                "resolution": m_res.group(1) if m_res else "N/A",
                "rank": int(m_rank.group(1)) if m_rank else 0,
                "local": m_local.group(1) if m_local else "no",
                "group": m_group.group(1) if m_group else "",
            }

        elif line and not line.startswith("#") and last_name:
            channels.setdefault(last_name, []).append({
                "url": line,
                **last_info
            })
            last_name = None

    return channels

# ============================
# 由最终 M3U 生成 TXT（不使用 shell 追加，避免历史内容累积）
# ============================

def build_txt_from_m3u():
    channels = parse_m3u()
    if not channels:
        return

    blocks = []
    for group in ("电视频道", "媒体频道"):
        lines = []
        for name, items in channels.items():
            if items[0]["group"] != group:
                continue
            for x in items:
                lines.append(f"{name},{x['url']}")
            lines.append("")
        if lines:
            blocks.append(f"{group},#genre#")
            blocks.extend(lines)

    TXT_FILE.write_text("\n".join(blocks).strip() + "\n", encoding="utf-8")
    print(f"✅ channels_all.txt：{sum(1 for l in blocks if l and not l.endswith('#genre#'))} 条")

# ============================
# 频道类型（以白名单为准，避免 CHC 之类被误判为媒体频道）
# ============================

def load_whitelist():
    names = set()
    if CHANNEL_LIST_FILE.exists():
        for line in CHANNEL_LIST_FILE.read_text(encoding="utf-8").splitlines():
            name = line.strip()
            if name:
                names.add(name)
    return names

WHITELIST = load_whitelist()

def get_channel_type(name: str) -> str:
    if name in WHITELIST:
        return "tv"
    if name.startswith("CCTV") or name.endswith("卫视"):
        return "tv"
    return "entertainment"

# ============================
# 构建频道报表（忽略本地源）
# ============================

def build_channel_report(channels):
    report = {}

    for name, items in channels.items():

        # 只统计远程源
        remote_items = [x for x in items if x["local"] == "no"]

        total = len(remote_items)
        usable = sum(1 for x in remote_items if x["score"] > 0)

        # 最佳远程源：从上往下找第一个有分辨率、有分数的远程源
        best = next(
            (x for x in remote_items if x["score"] > 0 and x["resolution"] != "N/A"),
            None
        )

        best_res = best["resolution"] if best else "N/A"
        best_score = best["score"] if best else 0

        removed = usable == 0

        report[name] = {
            "total": total,
            "usable": usable,
            "removed": removed,
            "best_res": best_res,
            "best_score": best_score,
            "type": get_channel_type(name),
        }

    return report

# ============================
# 上游失败统计（cross-job，唯一写入点）
# ============================

def update_upstream():
    stats_files = sorted(STATE_DIR.glob("source_stats_*.json"))
    upstream_fail = load_json(UPSTREAM_FAIL_FILE)
    blocklist = load_json(UPSTREAM_BLOCKLIST_FILE)

    if not stats_files:
        print("（未找到 source_stats_*.json，跳过上游失败统计）")
        return upstream_fail, blocklist

    # 多个 job 的上游统计先聚合
    agg = {}
    for f in stats_files:
        data = load_json(f)
        for src, info in data.items():
            try:
                total = int(info.get("total", 0) or 0)
                failed = int(info.get("failed", 0) or 0)
            except (TypeError, ValueError):
                total, failed = 0, 0
            # 兼容旧格式：没有 fetched 字段时按“拉取成功”处理
            fetched = bool(info.get("fetched", True))
            cur = agg.setdefault(src, {"total": 0, "failed": 0, "fetched": True})
            cur["total"] += total
            cur["failed"] += failed
            cur["fetched"] = cur["fetched"] and fetched

    cst = timezone(timedelta(hours=8))
    now = datetime.now(cst)
    today = now.strftime("%Y-%m-%d")

    for src, cur in agg.items():
        # 拉取失败 = 真失败
        if not cur["fetched"]:
            upstream_fail[src] = int(upstream_fail.get(src, 0) or 0) + 1
            print(f"[upstream] {src} 拉取失败（连续 {upstream_fail[src]} 次）")
            if upstream_fail[src] >= UPSTREAM_BLOCK_THRESHOLD:
                blocklist[src] = {
                    "fail_time": today,
                    "remove_time": (now + timedelta(days=30)).strftime("%Y-%m-%d"),
                }
                print(f"[upstream] {src} 连续 {UPSTREAM_BLOCK_THRESHOLD} 次失败 → 已加入黑名单")
            continue

        # 拉取成功但本次没命中该模式的白名单频道：不参与判定（列表本身没问题）
        if cur["total"] == 0:
            continue

        if cur["failed"] >= cur["total"]:
            upstream_fail[src] = int(upstream_fail.get(src, 0) or 0) + 1
            print(f"[upstream] {src} 全部失败（连续 {upstream_fail[src]} 次）")
            if upstream_fail[src] >= UPSTREAM_BLOCK_THRESHOLD:
                blocklist[src] = {
                    "fail_time": today,
                    "remove_time": (now + timedelta(days=30)).strftime("%Y-%m-%d"),
                }
                print(f"[upstream] {src} 连续 {UPSTREAM_BLOCK_THRESHOLD} 次失败 → 已加入黑名单")
        else:
            upstream_fail[src] = 0

    for src in blocklist:
        upstream_fail.pop(src, None)

    save_json(UPSTREAM_BLOCKLIST_FILE, blocklist)
    return upstream_fail, blocklist

# ============================
# stream_fail（按本轮实际探测过的 URL 统计，裁剪历史条目）
# ============================

def recompute_fail(channels):
    old = load_json(STREAM_FAIL_FILE)

    # 优先用 raw_results_*：本轮探测过的全部 URL（含失败源）
    observed = {}
    for f in sorted(STATE_DIR.glob("raw_results_*.json")):
        for url, info in load_json(f).items():
            ok = bool(info.get("ok")) and float(info.get("score", 0) or 0) > 0
            observed[url] = observed.get(url, False) or ok

    # 本地调试没有 raw_results 时退回最终 M3U
    if not observed:
        for items in channels.values():
            for x in items:
                observed[x["url"]] = observed.get(x["url"], False) or x["score"] > 0

    stream_fail = {}
    for url, ok in observed.items():
        stream_fail[url] = 0 if ok else int(old.get(url, 0) or 0) + 1

    return stream_fail

# ============================
# 清理 live_urls（不删除本地源，去重）
# ============================

def rebuild_live_urls(blocklist):
    if not LIVE_URLS_FILE.exists():
        return set()

    new_lines = []
    seen = set()
    for line in LIVE_URLS_FILE.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        url = raw.split("$")[0].strip()
        if not url or url in seen or url in blocklist:
            continue
        seen.add(url)
        new_lines.append(raw)

    content = "\n".join(new_lines)
    if content:
        content += "\n"
    LIVE_URLS_FILE.write_text(content, encoding="utf-8")
    return seen

# ============================
# 生成 README（基于远程源统计）
# ============================
def build_readme(report):
    # 自然排序键
    def natural_key(name: str):
        parts = re.split(r'(\d+)', name)
        return [int(part) if part.isdigit() else part for part in parts]

    lines = []
    lines.append("# IPTV 质量报表（仅统计远程源）\n")

    cst = timezone(timedelta(hours=8))
    build_time = datetime.now(cst).strftime("%Y-%m-%d %H:%M:%S")
    lines.append(f"⏱ **构建时间：{build_time} (CST)**\n\n")

    total_channels = len(report)
    removed_channels = sum(1 for x in report.values() if x["removed"])
    kept_channels = total_channels - removed_channels
    total_usable = sum(x["usable"] for x in report.values())

    lines.append("## 📊 总览统计\n")
    lines.append(f"- **总频道数：** {total_channels}")
    lines.append(f"- **保留频道数：** {kept_channels}")
    lines.append(f"- **已过滤频道数：** {removed_channels}")
    lines.append(f"- **总可用远程源数：** {total_usable}\n\n")

    def append_table(items):
        lines.append("| 频道 | 可用源 | 最佳分辨率 | 最高得分 | 状态 |")
        lines.append("|------|--------|------------|----------|------|")
        for name, info in items:
            status = "❌ 过滤" if info["removed"] else "✅ 保留"
            lines.append(
                f"| {name} | {info['usable']} | {info['best_res']} | {info['best_score']:.1f} | {status} |"
            )
        lines.append("")

    # 电视频道（Markdown 表格）
    lines.append("## 电视频道（远程源统计）\n")
    tv_items = [(name, info) for name, info in report.items() if info["type"] == "tv"]
    tv_items.sort(key=lambda x: natural_key(x[0]))
    append_table(tv_items)

    # 媒体频道（同样使用 Markdown 表格）
    ent_items = [(name, info) for name, info in report.items() if info["type"] == "entertainment"]
    if ent_items:
        lines.append("## 媒体频道（远程源统计）\n")
        ent_items.sort(key=lambda x: natural_key(x[0]))
        append_table(ent_items)

    README_FILE.write_text("\n".join(lines), encoding="utf-8")

# ============================
# 主流程
# ============================

def main(argv=None):
    parser = argparse.ArgumentParser(description="合并 M3U、生成 TXT/README、更新状态文件")
    parser.add_argument(
        "--from",
        dest="src",
        default=str(OUTPUT_DIR),
        help="各模式 channels_*.m3u 所在目录（CI 传 merged，本地用 output）",
    )
    args = parser.parse_args(argv)

    print("=== 合并各模式 M3U ===")
    if not merge_m3u_files(args.src):
        print("（没有可合并的 channels_*.m3u，保留现有产物不动）")
        return

    print("=== 解析最终 M3U ===")
    channels = parse_m3u()

    print("=== 构建频道报表（仅远程源） ===")
    report = build_channel_report(channels)

    print("=== 更新上游失败统计 ===")
    upstream_fail, blocklist = update_upstream()

    print("=== 清理 live_urls ===")
    kept_sources = rebuild_live_urls(blocklist)
    upstream_fail = {k: v for k, v in upstream_fail.items() if k in kept_sources}
    save_json(UPSTREAM_FAIL_FILE, upstream_fail)

    print("=== 更新失败统计 ===")
    stream_fail = recompute_fail(channels)
    save_json(STREAM_FAIL_FILE, stream_fail)

    print("=== 生成 TXT ===")
    build_txt_from_m3u()

    print("=== 生成 README ===")
    build_readme(report)

    print("=== merge_state_files 完成 ===")

if __name__ == "__main__":
    main()
