import math
import time
import threading
import subprocess
import json
import shutil
import tempfile
from pathlib import Path
from PIL import Image
import numpy as np
import cv2

# ============================
# 全局路径
# ============================

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT / "sources/state"
CACHE_FILE = STATE_DIR / "cache.json"

# ============================
# 全局缓存 + 原始观测
# ============================

cache_lock = threading.Lock()
cache = {}
RAW_RESULTS = {}
EXPIRE_SECONDS = 24 * 3600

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

# 加载缓存
cache = load_json(CACHE_FILE)

# ============================
# 静默运行子进程
# ============================

def run_silent(cmd, timeout=5):
    return subprocess.run(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=timeout
    )

# ============================
# ffprobe：分辨率 + 码率
# ============================

def probe_stream(url, timeout=5):
    try:
        cmd = [
            "ffprobe", "-v", "quiet",
            "-print_format", "json",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height,bit_rate",
            url
        ]
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout
        )
        data = json.loads(result.stdout)
        stream = data["streams"][0]
        return True, stream.get("width", 0), stream.get("height", 0), int(stream.get("bit_rate", 0))
    except:
        return False, 0, 0, 0

# ============================
# ffmpeg：抓首帧（同时得到首帧延迟 + 清晰度）
# ============================

def capture_first_frame(url, timeout=8):
    """
    一次 ffmpeg 调用同时得到：是否可解析、首帧耗时（秒）、Laplacian 清晰度
    :return: (ok, delay, blur)
    """
    tmp = tempfile.NamedTemporaryFile(suffix=".jpg", delete=False).name
    start = time.time()
    try:
        run_silent(
            ["ffmpeg", "-v", "quiet", "-y", "-i", url, "-vframes", "1", tmp],
            timeout=timeout
        )
        elapsed = time.time() - start

        if not Path(tmp).exists() or Path(tmp).stat().st_size == 0:
            return False, 999.0, 0.0

        img = Image.open(tmp).convert("L")
        blur = float(cv2.Laplacian(np.array(img), cv2.CV_64F).var())
        return True, min(elapsed, 5.0), blur
    except Exception:
        return False, 999.0, 0.0
    finally:
        Path(tmp).unlink(missing_ok=True)

# ============================
# ffmpeg：检测静态画面（单次调用抓多帧）
# ============================

def is_static_stream(url, timeout=12, frames=4, interval=1.0, threshold=20):
    """
    通过连续采样多帧判断是否为静态画面（一次 ffmpeg 抓多帧，减少进程开销）
    :param url: 流地址
    :param timeout: 总超时
    :param frames: 采样帧数（至少3）
    :param interval: 每帧间隔秒数（至少0.5）
    :param threshold: 相邻帧平均像素差的阈值（越大越宽松）
    :return: True 表示静态画面
    """
    tmpdir = tempfile.mkdtemp(prefix="static_")
    pattern = str(Path(tmpdir) / "f_%02d.jpg")

    try:
        cmd = [
            "ffmpeg", "-v", "quiet", "-y",
            "-i", url,
            "-vf", f"fps=1/{interval}",
            "-frames:v", str(frames),
            pattern
        ]
        run_silent(cmd, timeout=timeout)

        imgs = []
        for f in sorted(Path(tmpdir).glob("f_*.jpg")):
            try:
                if f.stat().st_size > 0:
                    imgs.append(np.array(Image.open(f).convert("L")))
            finally:
                f.unlink(missing_ok=True)

        # 帧数不足无法判断，保守认为不是静态（避免误杀）
        if len(imgs) < 3:
            return False

        diffs = []
        for i in range(len(imgs) - 1):
            diffs.append(np.mean(cv2.absdiff(imgs[i], imgs[i+1])))

        avg_diff = np.mean(diffs)
        std_diff = np.std(diffs)

        return bool(avg_diff < threshold and std_diff < (threshold * 0.5))

    except Exception:
        # 出错时保守认为不是静态（避免误杀）
        return False
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

# ============================
# 正态分布观感映射：raw_score → 0~100
# ============================

def map_to_0_100(raw_score):
    if raw_score <= -100:
        return 0.0

    x = raw_score / 25.0
    y = math.tanh(x)
    return (y + 1) * 50

# ============================
# 质量检测（核心）
# ============================

def quality_score(url, source="unknown"):
    now = time.time()

    # 1. 缓存命中
    with cache_lock:
        if url in cache:
            ts = cache[url].get("ts", 0)
            if now - ts < EXPIRE_SECONDS:
                return cache[url]["score"], True

    # 2. ffprobe / ffmpeg 检测
    ok, w, h, bitrate = probe_stream(url)
    frame_ok, delay, blur = capture_first_frame(url)

    failed = (not ok) or (not frame_ok) or (w == 0) or (h == 0)

    # 3. 静态画面检测（假频道）
    if not failed:
        try:
            if is_static_stream(url):
                print(f"[static] 静态画面 → {url}")
                failed = True
        except:
            pass

    # 4. 评分
    if failed:
        raw_score = -100
    else:
        resolution_score = (w * h) / 50000
        blur_score = min(blur / 20, 20)
        delay_penalty = min(delay, 5) * 15

        raw_score = resolution_score + blur_score - delay_penalty

    # 5. 映射到 0~100
    final_score = map_to_0_100(raw_score)

    # 6. 写入缓存
    with cache_lock:
        cache[url] = {
            "width": w,
            "height": h,
            "bitrate": bitrate,
            "delay": delay,
            "blur": blur,
            "raw_score": raw_score,
            "score": final_score,
            "ts": now,
            "source": source
        }

    # 7. 上报原始观测
    RAW_RESULTS[url] = {
        "ok": not failed,
        "raw_score": raw_score,
        "score": final_score,
        "width": w,
        "height": h,
        "bitrate": bitrate,
        "delay": delay,
        "blur": blur
    }

    return final_score, False

# ============================
# 保存（cache + raw_results）
# ============================

def cleanup_cache():
    now = time.time()
    new_cache = {}

    for url, info in cache.items():
        ts = info.get("ts", 0)
        score = info.get("score", 0)

        # 失败源：短 TTL（1 小时）
        if score <= 0:
            if now - ts < 3600:
                new_cache[url] = info
            continue

        # 正常源：标准 TTL（24 小时，与每日定时构建间隔一致）
        if now - ts < EXPIRE_SECONDS:
            new_cache[url] = info

    return new_cache

def save_all(job_name=None):
    global cache

    # 自动清理过期缓存
    cache = cleanup_cache()

    # 保存 cache.json
    save_json(CACHE_FILE, cache)

    # 保存 raw_results
    if job_name:
        raw_file = STATE_DIR / f"raw_results_{job_name}.json"
        save_json(raw_file, RAW_RESULTS)
