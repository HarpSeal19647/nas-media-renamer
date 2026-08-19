#!/usr/bin/env python3
"""NAS 媒体文件规范化重命名与按日期归类服务（常驻 + 内部定时）。

功能：
  - 递归扫描 MEDIA_ROOT 下的图片/视频文件
  - 时间来源（优先级从高到低，图片与视频一致）：
      ① 拍摄/录制时间（第一）：
         - 图片：HEIC/HEIF 经 pillow-heif 读 EXIF → 标准格式经 PIL 读 EXIF → RAW 经 exifread 读拍摄时间
         - 视频：录制时间（ffprobe 全格式 / MP4·MOV 纯 Python 解析 mvhd）
      ② 文件修改时间（第二）
      ③ 文件创建/诞生时间（第二兜底；Linux 无 birth time 时回退 ctime）
      取不到任何时间则该文件跳过。
  - 重命名为：{小写后缀}_{年月日}_{时分秒}_{序号}.{后缀}
      例：mp4_20250101_213547_001.mp4
  - 归类存放（ORGANIZE_BY_DATE=true 时）：{年}/{年-月}/{年-月-日}/  （均在 MEDIA_ROOT 内）
      若 ORGANIZE_BY_DATE=false：改名后留在原文件所在目录（输入输出同目录）
  - 已规范命名的文件自动跳过（幂等，可反复运行）
  - 重命名即移动，原文件不再保留
  - 仅输出日志到控制台，不在目标目录生成 rename.log
  - 每 SCAN_INTERVAL_HOURS 小时执行一次，容器启动立即跑一次

配置（环境变量）：
  MEDIA_ROOT          扫描根目录，默认 /data
  SCAN_INTERVAL_HOURS 扫描间隔（小时），默认 24
  MIN_AGE_MINUTES     跳过的“最近修改”阈值（分钟），避免重命名正在写入的文件，默认 2
  ORGANIZE_BY_DATE    是否按 年/年-月/年-月-日 归类，默认 true（true/false/1/0/yes/no）
  TZ                  时区，默认 Asia/Shanghai
"""
import os
import re
import sys
import json
import time
import struct
import shutil
import logging
import subprocess
from datetime import datetime, timedelta, timezone

try:
    from PIL import Image
    _HAS_PIL = True
except Exception:  # pragma: no cover
    _HAS_PIL = False

try:
    _FFPROBE_AVAILABLE = shutil.which("ffprobe") is not None
except Exception:  # pragma: no cover
    _FFPROBE_AVAILABLE = False

# HEIC/HEIF 需要 pillow-heif 注册后，Pillow 才能打开并读取 EXIF
try:
    import pillow_heif
    _HAS_HEIF = True
except Exception:  # pragma: no cover
    _HAS_HEIF = False
_HEIF_REGISTERED = False

# RAW（CR2/NEF/ARW/DNG 等 TIFF 系）的拍摄时间由 exifread 直接解析
try:
    import exifread
    _HAS_EXIFREAD = True
except Exception:  # pragma: no cover
    _HAS_EXIFREAD = False

def _env_int(name: str, default: int) -> int:
    """安全读取整型环境变量，非法值回退默认值（避免单个变量写错导致容器启动崩溃）。"""
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


MEDIA_ROOT = (os.environ.get("MEDIA_ROOT", "/data") or "/data").rstrip("/") or "/"
SCAN_INTERVAL_HOURS = _env_int("SCAN_INTERVAL_HOURS", 24)
MIN_AGE_MINUTES = _env_int("MIN_AGE_MINUTES", 2)
ORGANIZE_BY_DATE = str(os.environ.get("ORGANIZE_BY_DATE", "true")).strip().lower() in (
    "1", "true", "yes", "y", "on"
)

# 图片后缀（用于尝试读取 EXIF 拍摄时间）
IMAGE_EXT = {
    "jpg", "jpeg", "jpe", "png", "gif", "bmp", "tif", "tiff", "webp",
    "heic", "heif", "svg", "raw", "cr2", "nef", "arw", "dng", "psd",
    "ico", "avif", "jxl",
}
# 视频后缀
VIDEO_EXT = {
    "mp4", "mov", "avi", "mkv", "m4v", "wmv", "flv", "webm", "mpg", "mpeg",
    "3gp", "3g2", "ts", "mts", "m2ts", "vob", "ogv", "rm", "rmvb", "asf",
    "m2v", "mpv",
}
# 使用 ISO-BMFF / QuickTime 盒结构的视频（可由纯 Python 直接读录制时间）
VIDEO_ISOBMFF = {"mp4", "m4v", "mov", "3gp", "3g2"}
MEDIA_EXT = IMAGE_EXT | VIDEO_EXT

# 已规范命名：前缀_8位日期_6位时间_3位序号（前缀大小写均可，保证幂等）
NORMALIZED_RE = re.compile(r"^[a-z0-9]+_\d{8}_\d{6}_\d{3}$", re.IGNORECASE)

LOG = logging.getLogger("media-renamer")


def setup_logging() -> None:
    # 仅输出到控制台（stdout），不在 MEDIA_ROOT 内生成 rename.log 文件
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


def is_normalized(stem: str) -> bool:
    return bool(NORMALIZED_RE.match(stem))


# --------------------------------------------------------------------------- #
# 时间获取
# --------------------------------------------------------------------------- #
def _ensure_heif() -> bool:
    """注册 pillow-heif 的 opener（只需一次），返回是否可用。"""
    global _HEIF_REGISTERED
    if _HEIF_REGISTERED:
        return True
    if not _HAS_HEIF:
        return False
    try:
        pillow_heif.register_heif_opener()
        _HEIF_REGISTERED = True
        return True
    except Exception:
        return False


def _exif_datetime_from_pil(img) -> "datetime | None":
    """从已打开的 PIL 图像读取拍摄时间（EXIF）。失败返回 None。"""
    try:
        exif = img.getexif()
    except Exception:
        return None
    if not exif:
        return None
    # 优先：拍摄时间 > 数字化时间 > 修改时间
    for tag in (36867, 36868, 306):
        val = exif.get(tag)
        if isinstance(val, bytes):
            val = val.decode("utf-8", "ignore")
        if val:
            try:
                return datetime.strptime(val.strip().replace("\x00", ""), "%Y:%m:%d %H:%M:%S")
            except ValueError:
                continue
    # 部分格式的 EXIF 放在 ExifIFD 子目录
    try:
        ifd = exif.get_ifd(0x8769)
        for tag in (36867, 36868, 306):
            val = ifd.get(tag)
            if val:
                try:
                    return datetime.strptime(str(val).strip(), "%Y:%m:%d %H:%M:%S")
                except ValueError:
                    continue
    except Exception:
        pass
    return None


def get_image_datetime(path: str, ext: str):
    """尝试从图片读取拍摄时间，优先级：HEIC/HEIF( pillow-heif ) > PIL EXIF > exifread(RAW) > None。"""
    # 1) HEIC/HEIF：需 pillow-heif 注册 opener
    if ext in ("heic", "heif") and _HAS_PIL and _ensure_heif():
        try:
            with Image.open(path) as img:
                dt = _exif_datetime_from_pil(img)
                if dt:
                    return dt
        except Exception:
            pass
    # 2) 标准格式（jpg/tif/webp…）直接用 PIL 读 EXIF
    if _HAS_PIL:
        try:
            with Image.open(path) as img:
                dt = _exif_datetime_from_pil(img)
                if dt:
                    return dt
        except Exception:
            pass
    # 3) RAW 及兜底：exifread 直接解析 TIFF 系 EXIF（CR2/NEF/ARW/DNG 等）
    if _HAS_EXIFREAD:
        try:
            with open(path, "rb") as f:
                tags = exifread.process_file(f, details=False)
            for key in ("EXIF DateTimeOriginal", "EXIF DateTimeDigitized", "Image DateTime"):
                val = tags.get(key)
                if val:
                    try:
                        return datetime.strptime(str(val).strip(), "%Y:%m:%d %H:%M:%S")
                    except ValueError:
                        continue
        except Exception:
            pass
    return None


def _parse_iso(s: str):
    """解析 ISO-8601 时间（允许结尾 Z / 时区），返回本地 naive datetime。"""
    if not s:
        return None
    s = s.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z")
        except ValueError:
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)  # 统一转成本地时间，与 mtime 一致
    return dt


def _find_box(data: bytes, box_type: bytes, start: int, end: int) -> int:
    """在 data[start:end] 内按 MP4 盒结构查找指定 type 的盒起始偏移。"""
    pos = start
    while pos + 8 <= end:
        size = struct.unpack(">I", data[pos:pos + 4])[0]
        typ = data[pos + 4:pos + 8]
        if typ == box_type:
            return pos
        if size == 0:
            break
        if size == 1:  # 64 位超大盒
            if pos + 16 > end:
                break
            size = struct.unpack(">Q", data[pos + 8:pos + 16])[0]
            if size < 16:
                break
            pos += 16
            continue
        if size < 8:
            break
        pos += size
    return -1


def _read_mp4_creation_time(path: str):
    """纯 Python 读取 MP4/MOV 等 ISO-BMFF 文件的录制时间（mvhd creation_time）。

    时间基准通常为 1904-01-01（QuickTime），部分文件用 1970；这里做合理性回退。
    失败时返回 None（交给上层回退到文件修改时间）。
    """
    try:
        with open(path, "rb") as f:
            data = f.read(16 * 1024 * 1024)  # 头信息集中在文件前部，最多读 16MB
    except Exception:
        return None
    n = len(data)
    moov = _find_box(data, b"moov", 0, n)
    if moov < 0:
        return None
    size = struct.unpack(">I", data[moov:moov + 4])[0]
    if size == 1:
        size = struct.unpack(">Q", data[moov + 8:moov + 16])[0]
        hdr = 16
    else:
        hdr = 8
    moov_end = moov + size if size > 0 else n
    mvhd = _find_box(data, b"mvhd", moov + hdr, moov_end)
    if mvhd < 0:
        return None
    payload = mvhd + 8  # 跳过 size + type
    if payload >= n:
        return None
    version = data[payload]
    if version == 1:
        off = payload + 4
        if off + 8 > n:
            return None
        val = struct.unpack(">Q", data[off:off + 8])[0]
    else:
        off = payload + 4
        if off + 4 > n:
            return None
        val = struct.unpack(">I", data[off:off + 4])[0]
    if val == 0:
        return None
    # 1904 纪元（QuickTime）优先，结果落在合理年份则用；否则试 1970 纪元
    dt1904 = (datetime(1904, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=val)).astimezone().replace(tzinfo=None)
    if 1970 <= dt1904.year <= 2038:
        return dt1904
    dt1970 = (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=val)).astimezone().replace(tzinfo=None)
    if 1970 <= dt1970.year <= 2038:
        return dt1970
    return None


def _read_video_datetime_ffprobe(path: str):
    """用 ffprobe 读取视频创建时间（容器里装了 ffmpeg 后对所有视频格式生效）。"""
    if not _FFPROBE_AVAILABLE:
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=30,
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None
    try:
        info = json.loads(out.stdout or "{}")
    except Exception:
        return None
    cands = []
    fmt = info.get("format", {})
    if fmt.get("tags", {}).get("creation_time"):
        cands.append(fmt["tags"]["creation_time"])
    for st in info.get("streams", []):
        t = st.get("tags", {}).get("creation_time")
        if t:
            cands.append(t)
    for c in cands:
        dt = _parse_iso(c)
        if dt:
            return dt
    return None


def get_video_datetime(path: str, ext: str):
    """视频录制时间：优先 ffprobe（装了 ffmpeg 后对所有视频格式生效）；
    ISO-BMFF（mp4/mov 等）再用纯 Python 解析兜底（无 ffmpeg 时也能读）；
    都读不到则上层回退到文件修改时间。"""
    dt = _read_video_datetime_ffprobe(path)
    if dt:
        return dt
    if ext in VIDEO_ISOBMFF:
        return _read_mp4_creation_time(path)
    return None


def get_file_time_fallback(path: str):
    """第二优先级（拍摄/录制时间都读不到时）：修改时间 -> 创建(诞生)时间。

    - 修改时间（st_mtime）：文件内容最后变更时间，复制时通常会被保留为原始拍摄时间。
    - 创建/诞生时间（st_birthtime；Linux 多数文件系统无此字段则回退 st_ctime 元数据变更时间）。
    都取不到返回 None。
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    mtime = getattr(st, "st_mtime", None)
    birth = getattr(st, "st_birthtime", None)
    if birth is None:
        # Linux 上通常没有 birth time，用 ctime（元数据变更时间）近似
        birth = getattr(st, "st_ctime", None)
    for t in (mtime, birth):
        if not t:
            continue
        try:
            return datetime.fromtimestamp(t)
        except (ValueError, OSError, OverflowError):
            continue
    return None


def get_media_datetime(path: str, ext: str):
    """时间来源优先级：拍摄/录制时间（第一）-> 修改时间（第二）-> 创建/诞生时间（第二兜底）。"""
    if ext in IMAGE_EXT:
        dt = get_image_datetime(path, ext)
        if dt:
            return dt
    elif ext in VIDEO_EXT:
        dt = get_video_datetime(path, ext)
        if dt:
            return dt
    return get_file_time_fallback(path)


# --------------------------------------------------------------------------- #
# 路径构建与处理
# --------------------------------------------------------------------------- #
def build_target_path(dt: datetime, ext: str, src_dir: str) -> str:
    ext = ext.lower()
    base = f"{ext}_{dt.strftime('%Y%m%d')}_{dt.strftime('%H%M%S')}"
    if ORGANIZE_BY_DATE:
        target_dir = os.path.join(
            MEDIA_ROOT, dt.strftime("%Y"), dt.strftime("%Y-%m"), dt.strftime("%Y-%m-%d")
        )
    else:
        target_dir = src_dir  # 输入输出同目录，原地改名
    seq = 1
    while seq <= 999:
        cand = os.path.join(target_dir, f"{base}_{seq:03d}.{ext}")
        if not os.path.exists(cand):
            return cand
        seq += 1
    return os.path.join(target_dir, f"{base}_{seq:03d}.{ext}")  # 极端兜底


def recently_modified(path: str) -> bool:
    try:
        age = time.time() - os.path.getmtime(path)
        return age < MIN_AGE_MINUTES * 60
    except Exception:
        return False


def process_file(path: str) -> bool:
    """处理单个文件。返回 True 表示已移动/重命名，False 表示跳过或失败。"""
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    if ext not in MEDIA_EXT:
        return False
    stem = os.path.splitext(os.path.basename(path))[0]
    if is_normalized(stem):
        return False
    if recently_modified(path):
        LOG.info("跳过（文件可能仍在写入）: %s", path)
        return False
    dt = get_media_datetime(path, ext)
    if dt is None:
        LOG.warning("跳过（无法获取时间）: %s", path)
        return False
    target = build_target_path(dt, ext, os.path.dirname(path))
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.move(path, target)
        LOG.info("重命名: %s -> %s", path, target)
        return True
    except Exception as e:
        LOG.error("失败: %s (%s)", path, e)
        return False


def scan_once() -> None:
    if not os.path.isdir(MEDIA_ROOT):
        LOG.error("根目录不存在或无权限: %s", MEDIA_ROOT)
        return
    LOG.info("开始扫描: %s （ORGANIZE_BY_DATE=%s）", MEDIA_ROOT, ORGANIZE_BY_DATE)
    # 先收集候选，避免“边遍历边移动”导致重复处理
    candidates = []
    for dirpath, _dirnames, filenames in os.walk(MEDIA_ROOT):
        for fn in filenames:
            ext = os.path.splitext(fn)[1].lstrip(".").lower()
            if ext not in MEDIA_EXT:
                continue
            stem = os.path.splitext(fn)[0]
            if is_normalized(stem):
                continue
            candidates.append(os.path.join(dirpath, fn))
    LOG.info("发现待处理文件 %d 个", len(candidates))
    moved = skipped = 0
    for p in candidates:
        try:
            if process_file(p):
                moved += 1
            else:
                skipped += 1
        except Exception as e:
            LOG.error("处理异常 %s: %s", p, e)
            skipped += 1
    LOG.info("本轮完成：移动/重命名 %d，跳过/失败 %d", moved, skipped)


def run_loop() -> None:
    while True:
        try:
            scan_once()
        except Exception as e:
            LOG.error("扫描循环异常: %s", e)
        LOG.info("下次执行在 %d 小时后", SCAN_INTERVAL_HOURS)
        time.sleep(SCAN_INTERVAL_HOURS * 3600)


def main() -> None:
    setup_logging()
    LOG.info("媒体规范化重命名服务启动 | MEDIA_ROOT=%s | 间隔=%d小时 | 最小文件年龄=%d分钟 | 归类=%s",
             MEDIA_ROOT, SCAN_INTERVAL_HOURS, MIN_AGE_MINUTES, ORGANIZE_BY_DATE)
    if not _HAS_PIL:
        LOG.warning("未安装 Pillow，图片将使用文件修改时间（无法读取 EXIF 拍摄时间）")
    if _HAS_HEIF:
        LOG.info("已启用 pillow-heif，HEIC/HEIF 可读取拍摄时间")
    else:
        LOG.warning("未安装 pillow-heif，HEIC/HEIF 将使用文件修改时间")
    if _HAS_EXIFREAD:
        LOG.info("已启用 exifread，RAW（CR2/NEF/ARW/DNG 等）可读取拍摄时间")
    else:
        LOG.warning("未安装 exifread，RAW 格式将使用文件修改时间")
    if _FFPROBE_AVAILABLE:
        LOG.info("已启用 ffprobe，视频将优先读取录制时间（覆盖全部视频格式）")
    else:
        LOG.warning("未检测到 ffprobe（ffmpeg），视频仅 MP4/MOV 用内嵌解析、其余回退文件修改时间")
    run_loop()


if __name__ == "__main__":
    main()
