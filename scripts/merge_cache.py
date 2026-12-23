import json
from pathlib import Path

MERGED_DIR = Path("merged")
STATE_DIR = Path("sources/state")

def load_json(path):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except:
            return {}
    return {}

def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def main():
    # 本地构建时没有 merged/ 目录，build_job.py 已经把 cache.json 写回原位，
    # 此时直接保留现有缓存，绝不覆盖为空对象。
    if not MERGED_DIR.exists():
        print("（未找到 merged/ 目录，保留现有 cache.json）")
        return

    files = list(MERGED_DIR.rglob("cache.json"))
    if not files:
        print("（merged/ 下没有 cache.json，保留现有 cache.json）")
        return

    merged = {}
    for f in files:
        data = load_json(f)
        # 后写入的覆盖旧的（最新检测结果优先）
        merged.update(data)
        print(f"合并：{f}（{len(data)} 条）")

    save_json(STATE_DIR / "cache.json", merged)
    print(f"✅ cache.json：{len(merged)} 条")

if __name__ == "__main__":
    main()
