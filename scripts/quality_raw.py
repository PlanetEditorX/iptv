import math
import time
import threading
import subprocess
import json
import re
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

# 评分/检测算法版本：版本不一致的缓存条目视为过期，强制重新检测
SCORE_VERSION = 3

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
# 首帧指纹（dHash 64 位，用于同频道画面一致性）
# ============================

def frame_phash(img_gray):
    """9x8 灰度差分哈希：同一画面/同一频道同时刻应高度一致"""
    try:
        small = cv2.resize(img_gray, (9, 8), interpolation=cv2.INTER_AREA)
    except Exception:
        return None

    diff = small[:, 1:] > small[:, :-1]
    bits = 0
    for v in diff.flatten():
        bits = (bits << 1) | int(bool(v))
    return bits

def phash_distance(a, b):
    try:
        return bin(int(a) ^ int(b)).count("1")
    except (TypeError, ValueError):
        return 99

# ============================
# ffmpeg：抓首帧（同时得到首帧延迟 + 清晰度 + 指纹）
# ============================

def capture_first_frame(url, timeout=8):
    """
    一次 ffmpeg 调用同时得到：是否可解析、首帧耗时（秒）、Laplacian 清晰度、dHash
    :return: (ok, delay, blur, phash)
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
            return False, 999.0, 0.0, None

        arr = np.array(Image.open(tmp).convert("L"))
        blur = float(cv2.Laplacian(arr, cv2.CV_64F).var())
        return True, min(elapsed, 5.0), blur, frame_phash(arr)
    except Exception:
        return False, 999.0, 0.0, None
    finally:
        Path(tmp).unlink(missing_ok=True)

# ============================
# ffmpeg：一次调用检测 黑屏 / 静帧 / 静音
# ============================

MEAN_VOLUME_RE = re.compile(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB")


# ============================
# 台标区域指纹（同频道多源共识用）
# ============================

WM_COLS = 32
WM_ROWS = 16
WM_BAND_X = 0.30   # 左上/右上取画面宽度 30%
WM_BAND_Y = 0.20   # 顶部 20% 高度


def region_signature(gray, band_x=WM_BAND_X, band_y=WM_BAND_Y, right=False):
    """
    取角部区域 → 缩小到 32x16 → Otsu 二值化 → 512 bit 指纹。
    台标是画面里最稳定的白色高亮结构，同频道不同源应该高度相似。
    """
    try:
        h, w = gray.shape
        bh, bw = max(1, int(band_y * h)), max(1, int(band_x * w))
        crop = gray[0:bh, (w - bw):w] if right else gray[0:bh, 0:bw]
        if crop.size == 0:
            return None
        small = cv2.resize(crop, (WM_COLS, WM_ROWS), interpolation=cv2.INTER_AREA)
        _, binimg = cv2.threshold(small, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        return int.from_bytes(np.packbits((binimg > 0).astype(np.uint8)).tobytes(), "big")
    except Exception:
        return None


def probe_media(url, timeout=25, frames=6, interval=1.0,
                static_threshold=8, black_threshold=10, silent_dbfs=-75):
    """
    一次 ffmpeg 同时输出多帧（判黑屏/静帧/冻结）并用 volumedetect 判静音
    采样窗口拉长到 6 帧 / 6s，跨过 HLS 分段边界，避免重复帧误判静帧
    :return: dict(black, static, frozen, silent, frame_count)
    """
    result = {"black": False, "static": False, "frozen": False,
              "silent": False, "frame_count": 0, "wm_tl": None, "wm_tr": None}
    tmpdir = tempfile.mkdtemp(prefix="probe_")
    pattern = str(Path(tmpdir) / "f_%02d.jpg")

    try:
        cmd = [
            "ffmpeg", "-hide_banner", "-y",
            "-t", str(max(2, int(frames * interval) + 1)),
            "-i", url,
            "-map", "0:v:0",
            "-vf", f"fps=1/{interval}",
            "-frames:v", str(frames),
            pattern,
            "-map", "0:a:0?",
            "-af", "volumedetect",
            "-f", "null", "-"
        ]
        proc = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="ignore",
            timeout=timeout
        )

        # 静音检测
        m = MEAN_VOLUME_RE.search(proc.stderr or "")
        if m:
            try:
                result["silent"] = float(m.group(1)) <= silent_dbfs
            except ValueError:
                pass

        # 读帧
        imgs = []
        for f in sorted(Path(tmpdir).glob("f_*.jpg")):
            try:
                if f.stat().st_size > 0:
                    imgs.append(np.array(Image.open(f).convert("L")))
            finally:
                f.unlink(missing_ok=True)

        result["frame_count"] = len(imgs)
        if len(imgs) < 2:
            return result

        # 台标指纹：多帧取中位数（内容变化、台标稳定）
        shapes = {img.shape for img in imgs}
        if len(shapes) == 1:
            med = np.median(np.stack(imgs), axis=0).astype(np.uint8)
            result["wm_tl"] = region_signature(med)
            result["wm_tr"] = region_signature(med, right=True)

        # 全黑
        result["black"] = all(float(img.mean()) < black_threshold for img in imgs)

        # 冻结（逐帧完全相同）/ 静帧（连续画面几乎不变）
        if len(imgs) >= 3:
            result["frozen"] = all(np.array_equal(imgs[0], img) for img in imgs[1:])

            diffs = [float(np.mean(cv2.absdiff(imgs[i], imgs[i+1]))) for i in range(len(imgs)-1)]
            avg_diff = float(np.mean(diffs))
            std_diff = float(np.std(diffs))
            result["static"] = bool(
                not result["frozen"]
                and avg_diff < static_threshold
                and std_diff < static_threshold * 0.5
            )

        return result

    except Exception:
        # 出错时保守：不判无效，避免误杀
        return result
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

    # 1. 缓存命中（算法版本不一致时重新检测）
    with cache_lock:
        if url in cache:
            entry = cache[url]
            ts = entry.get("ts", 0)
            if entry.get("score_v") == SCORE_VERSION and now - ts < EXPIRE_SECONDS:
                return entry["score"], True

    # 2. ffprobe / ffmpeg 检测
    ok, w, h, bitrate = probe_stream(url)
    frame_ok, delay, blur, phash = capture_first_frame(url)

    failed = (not ok) or (not frame_ok) or (w == 0) or (h == 0)

    # 3. 无效源检测：黑屏 / 冻结 / 静音（一次 ffmpeg 完成）
    #    静帧只扣分，不再直接判无效，避免静态画面的正常直播被误杀
    media = {"black": False, "static": False, "frozen": False,
             "silent": False, "frame_count": 0, "wm_tl": None, "wm_tr": None}
    if not failed:
        try:
            media = probe_media(url)
            if media["black"]:
                print(f"[invalid] 黑屏 → {url}", flush=True)
                failed = True
            elif media["frozen"]:
                print(f"[invalid] 画面冻结（逐帧相同）→ {url}", flush=True)
                failed = True
            elif media["silent"]:
                print(f"[invalid] 静音 → {url}", flush=True)
                failed = True
        except Exception:
            # 检测异常时保守放行，避免误杀
            pass

    # 4. 评分
    if failed:
        raw_score = -100
    else:
        # 分辨率分：1080p 封顶 40，720p≈31，576p≈14，保证低分辨率不被数学判死
        resolution_score = min((w * h) / 50000 * 1.7, 40.0)
        blur_score = min(blur / 20, 20)
        # 首帧延迟惩罚：4 分/秒、最多 20 分，避免网络抖动决定生死
        delay_penalty = min(delay, 5) * 4

        raw_score = resolution_score + blur_score - delay_penalty

        # 静帧/循环画面：降到中质量档，不判死
        if media["static"]:
            print(f"[static] 静帧画面，降分处理 → {url}", flush=True)
            raw_score = min(raw_score, 15.0)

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
            "phash": phash,
            "black": media["black"],
            "static": media["static"],
            "frozen": media["frozen"],
            "silent": media["silent"],
            "wm_tl": media["wm_tl"],
            "wm_tr": media["wm_tr"],
            "raw_score": raw_score,
            "score": final_score,
            "score_v": SCORE_VERSION,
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
        "blur": blur,
        "phash": phash,
        "black": media["black"],
        "static": media["static"],
        "frozen": media["frozen"],
        "silent": media["silent"],
        "wm_tl": media["wm_tl"],
        "wm_tr": media["wm_tr"]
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
