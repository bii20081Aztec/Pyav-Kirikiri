# -*- coding: utf-8 -*-
"""
大聪明播放器 (PyAV / Kirikiri 风格) v1.5.0
后端：PyAV (FFmpeg) + sounddevice；界面：PyQt5

本版相对 1.3.0 的关键变更
  1. 播放前能力/规格探测（probe_media，带超时线程），失败即弹窗 + VLC 入口，不再起线程
  2. 判据全部改为阈值比较：面积 / 最长边 / 位深 / 码率 / 声道数，不做枚举相等匹配
  3. 屏蔽判据是「声道数 > 2」而不是 codec 名，AC3 / DTS 只是被顺带挡住的副作用
  4. 竖屏单独一条文案（err_portrait），与「分辨率过高」不混用；新增 3:4 / 9:16 档位后自动放行
  5. 视频侧删除双变量背压计数（_pending 与 _pending_ref 互相覆盖），改单槽帧 + 过期丢帧
  6. 缩放搬进 worker 的 frame.reformat，主线程不再做 SmoothTransformation
  7. 音频解码独立 try，一条流失败不再带走整个 worker；音频 buffer 用 PendingGate 节流
  8. 音频形状归一只认 channels，修掉 shape[0] in (1,2) 的漏判
  9. generation 令牌防止旧 worker 污染新视频画面 / 触发误连播
 10. container 一律 finally close；seek 改 sliderReleased；连播 setCurrentRow

v1.4.1（响应新国标：日志属于本机个人信息，可查看、可删除、少记录）
 11. 设置面板新增「删除日志」：只删本程序自己生成的 kiri_player.log 及其备份，
     采用严格文件名白名单，同目录的 .py / .txt / 视频等用户文件一律不碰
 12. 删除前展示文件清单 + 二次确认（默认「否」），删完回报释放空间
 13. 删除期间用 _LOG_LOCK 与写日志互斥并冻结写入，Windows 下不会「边删边写」复发
 14. 删除后仅补写一行不含播放内容的删除留痕，满足操作可追溯
 15. 日志隐私：写盘前把绝对路径统一降级成文件名（覆盖 C 盘反斜杠路径、UNC、file://、~/ 家目录
     与多级相对路径，含空格的目录名也能处理），调用点同时显式只传文件名；
     需要完整路径排错时用 KIRI_RELPATH=0 临时关闭
 16. 删除兜底：日志被占用删不掉时先重试 3 轮，仍失败就就地清空文件内容，
     保证旧记录绝不残留（界面上区分「删除」与「清空」两种结果）
 17. 纯音频占位图：同目录 Poweredby.png 取代 Audio Only 文字，底色 #C3C3C3，
     等比居中映射，换显示器或拖窗口时随 resize 重算，缺图自动回退文字
"""

import sys
import os
import re
import time
import threading
import traceback

# ============================================================
# KIRI 日志：VS Code 终端 → 控制台+文件；无控制台 exe → 仅文件
# 开关：KIRI_LOG=0 关闭；KIRI_LEVEL=DEBUG/INFO/ERROR 过滤
# ============================================================
LOG_ENABLED = os.environ.get("KIRI_LOG", "1") == "1"
LOG_LEVEL = os.environ.get("KIRI_LEVEL", "DEBUG").upper()
# 写日志前把绝对路径降级成文件名（KIRI_RELPATH=0 可关掉，仅本地调试用）
LOG_RELPATH = os.environ.get("KIRI_RELPATH", "1") == "1"
_LEVEL_NUM = {"DEBUG": 10, "INFO": 20, "ERROR": 30}
_T0 = time.time()
_LOG_LOCK = threading.Lock()      # 写日志 / 删日志 互斥，杜绝边删边写

def _log_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

LOG_FILE = os.path.join(_log_dir(), "kiri_player.log")


def kiri_format_line(level, tag, elapsed, msg):
    return "[KIRI|%s|+%.3fs|%s] %s" % (level, elapsed, tag, msg)


# ------------------------------------------------------------
# 隐私脱敏：日志里不写绝对路径，一律降级成文件名
#   覆盖 C:\ 与 D:/ 、\\NAS\share\ 、file:/// 、~/ 、a/b/c/d.mp4
#   不误伤 https 网址、16/9、2026-12-31 / 2027-01-01、M3U8 / RMVB 这类文案
# ------------------------------------------------------------
_SEG = r"[^\s\"'<>|,;()=/\\]+"          # 单段：无空格、无分隔符
_SEGSP = _SEG + r"(?: +" + _SEG + r")*"  # 单段，允许段内空格（Program Files / 我的 视频）
_DIRONE = _SEGSP + r"[\\/]"              # 一层目录（含结尾分隔符）
_T0DIR = r"(?:" + _DIRONE + r")*" + _SEGSP        # 0+ 层目录 + 尾段（强前缀特征用）
_T1DIR = r"(?:" + _DIRONE + r"){1,}" + _SEGSP     # ≥1 层目录 + 尾段（弱特征用）
_LB = r"(?<![^\s\"'=,;(|])"             # 左边界：空白/行首/常见分隔符

_RX_URL = re.compile(r"(?:https?|ftp)://[^\s\"'<>|]+", re.I)
_RX_FILE = re.compile(_LB + r"file:[\\/]{2,}" + _T0DIR, re.I)
_RX_WIN = re.compile(_LB + r"[A-Za-z]:[\\/]" + _T0DIR)
_RX_UNC = re.compile(_LB + r"[\\/]{2}" + _T0DIR)
_RX_HOME = re.compile(_LB + r"~[\\/]" + _T0DIR)
_RX_ABS = re.compile(_LB + r"[\\/]" + _T1DIR)     # 必须真有多层，才当路径处理
_RX_REL = re.compile(_LB + r"(?:" + _SEG + r"[\\/]){2,}" + _SEG)  # 严格无空格，避开 16/9 与 4/3
_RX_HOLD = re.compile(r"\x01(\d+)\x01")


def _only_name(token):
    """只留文件名；被一并匹配到的尾部叙述文字原样放回，不吞日志正文"""
    try:
        t = re.sub(r"(?i)^file:[\\/]{2,}", "", token).replace(chr(92), "/")
        tail = t.rsplit("/", 1)[-1] if "/" in t else t
        tail = tail.strip(" \t:：,，;；")
        if not tail:
            return "[路径]"
        words = tail.split()
        keep = -1
        for i, w in enumerate(words):
            if "." in w:
                keep = i
        if keep < 0:
            return "[路径]"          # 认不出带扩展名的一段就整段隐藏，宁缺不漏
        head = " ".join(words[:keep + 1])
        rest = words[keep + 1:]
        return head + (" " + " ".join(rest) if rest else "")
    except Exception:
        return "[路径]"


def sanitize_log_text(text):
    """把整行日志里的绝对路径 / 多级相对路径压成文件名"""
    if not LOG_RELPATH or not text:
        return text
    try:
        kept = []

        def _keep_url(m):
            kept.append(m.group(0))
            return "\x01%d\x01" % (len(kept) - 1)

        body = _RX_URL.sub(_keep_url, str(text))
        for rx in (_RX_FILE, _RX_WIN, _RX_UNC, _RX_HOME, _RX_ABS, _RX_REL):
            body = rx.sub(lambda m: _only_name(m.group(0)), body)
        if kept:
            body = _RX_HOLD.sub(lambda m: kept[int(m.group(1))], body)
        return body
    except Exception:
        # 兜底：脱敏自身出错时宁可丢信息，也不把绝对路径写进盘
        try:
            return " ".join(_only_name(w) if (chr(92) in w or w.startswith("/")
                             or w.startswith("~") or w.count("/") >= 2) else w
                            for w in str(text).split(" "))
        except Exception:
            return "[LOG-SANITIZED]"


def rel_name(path):
    """给调用点用的显式助手：传进来路径，出来只有文件名"""
    try:
        if not path:
            return "[路径]"
        return _only_name(str(path))
    except Exception:
        return "[路径]"


def klog(tag, level, msg):
    """绝不抛异常：日志本身不能成为新的故障点"""
    if not LOG_ENABLED:
        return
    try:
        if _LEVEL_NUM.get(str(level).upper(), 20) < _LEVEL_NUM.get(LOG_LEVEL, 10):
            return
        line = kiri_format_line(str(level).upper(), tag, time.time() - _T0, msg)
        line = sanitize_log_text(line)
        try:
            if sys.stdout is not None:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
        except Exception:
            pass
        try:
            with _LOG_LOCK:
                with open(LOG_FILE, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except Exception:
            pass
    except Exception:
        pass


# ------------------------------------------------------------
# 日志文件管理：供「设置 → 删除日志」调用
#   严格白名单，只认本程序自己生成的日志名，
#   绝不匹配同目录下的 .py / .txt / 视频等用户文件。
# ------------------------------------------------------------
LOG_BASENAME = os.path.basename(LOG_FILE)
_LOG_STEM, _LOG_EXT = os.path.splitext(LOG_BASENAME)     # kiri_player / .log


def _is_own_log_name(name):
    """只认 kiri_player.log 与它自己的轮转备份 kiri_player.log.1 / .old / .bak"""
    if name == LOG_BASENAME:
        return True
    if name.startswith(LOG_BASENAME + "."):
        tail = name[len(LOG_BASENAME) + 1:]
        return tail.isdigit() or tail.lower() in ("old", "bak")
    return False


def list_own_logs():
    """本程序生成的日志文件绝对路径列表（含轮转备份）"""
    found = []
    try:
        d = _log_dir()
        for name in os.listdir(d):
            if _is_own_log_name(name):
                p = os.path.join(d, name)
                if os.path.isfile(p):
                    found.append(p)
    except Exception:
        pass
    if os.path.isfile(LOG_FILE) and LOG_FILE not in found:
        found.append(LOG_FILE)
    return sorted(found)


def human_size(n):
    try:
        n = float(n)
    except Exception:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024.0 or unit == "GB":
            return "%d B" % n if unit == "B" else "%.1f %s" % (n, unit)
        n /= 1024.0
    return "0 B"


def logs_total_size(paths=None):
    total = 0
    for p in (paths if paths is not None else list_own_logs()):
        try:
            total += os.path.getsize(p)
        except Exception:
            pass
    return total


def _force_remove(path, tries=3, wait=0.03):
    """优先真删；被占用就重试几轮；实在删不掉就把内容清零。
       日志可以暂时留在磁盘上，但内容必须不在——返回 ('deleted'|'cleared'|'failed', 原因)"""
    last = "unknown"
    n = max(1, int(tries))
    for i in range(n):
        try:
            os.remove(path)
            return "deleted", ""
        except Exception as e:
            last = e.__class__.__name__
            if i < n - 1:
                try:
                    time.sleep(wait)
                except Exception:
                    pass
    for attempt in range(2):
        try:
            if attempt == 1:
                os.chmod(path, 0o600)
            with open(path, "r+b") as fh:
                fh.truncate(0)
                fh.flush()
            return "cleared", last
        except Exception as e:
            last = e.__class__.__name__
    return "failed", last


def delete_own_logs():
    """删除本程序自己生成的全部日志；返回 (删除数, 清空数, 失败说明列表, 释放字节)"""
    global LOG_ENABLED
    deleted, cleared, failed, freed = 0, 0, [], 0
    with _LOG_LOCK:                       # 与 klog 互斥：不会边删边写
        targets = list_own_logs()
        prev_enabled = LOG_ENABLED
        LOG_ENABLED = False               # 删除期间冻结写入
        try:
            for p in targets:
                try:
                    freed += os.path.getsize(p)
                except Exception:
                    pass
                state, why = _force_remove(p)
                if state == "deleted":
                    deleted += 1
                elif state == "cleared":
                    cleared += 1
                else:
                    failed.append("%s（%s）" % (os.path.basename(p), why))
        finally:
            LOG_ENABLED = prev_enabled
    if deleted or cleared:
        klog("log.purge", "INFO",
             "用户手动清理日志：删除 %d 个 / 清空 %d 个 / 失败 %d 个 / 释放 %s"
             % (deleted, cleared, len(failed), human_size(freed)))
    return deleted, cleared, failed, freed


def _install_excepthooks():
    def hook(et, ev, tb):
        klog("fatal", "ERROR", "未捕获异常: %s" %
             "".join(traceback.format_exception(et, ev, tb)).strip())
    sys.excepthook = hook
    try:
        def thook(args):
            hook(args.exc_type, args.exc_value, args.exc_traceback)
        threading.excepthook = thook
    except Exception:
        pass

import numpy as np
import av
import sounddevice as sd
from PyQt5.QtGui import QIcon

from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QSlider, QLabel, QFileDialog, QListWidget,
    QFrame, QMenuBar, QMenu, QAction, QActionGroup, QMessageBox
)
from PyQt5.QtCore import Qt, QTimer, QUrl
from PyQt5.QtGui import QImage, QPixmap, QDesktopServices, QIcon


# ============================================================
# 容器后缀（只做粗筛，真正的准入判据是 codec / 声道 / 规格）
# ============================================================
VIDEO_EXTS = {".mp4", ".avi", ".mkv", ".webm", ".mpg", ".mpeg"}
# MPEG-1/2 族：FFmpeg 原生支持，但规格低、码率/位深字段常缺失，
# 单独成集并走"强制放行"通道，绕开易误杀的尺寸/码率/位深校验。
MPG_EXTS = {".mpg", ".mpeg", ".m1v", ".m2v", ".mpv", ".vob"}
AUDIO_EXTS = {".mp3", ".mp2", ".flac", ".ogg", ".wav"}

# ============================================================
# 规格上限：阈值，绝不写 (w,h) in {...}
# ============================================================
MAX_PIXELS = 1920 * 1080          # 面积上限 2,073,600
MAX_EDGE = 1920                   # 最长边上限，挡 2560x1072 这类带鱼屏
MAX_BITRATE = 25_000_000          # 软解码率预算，需按自己机器实测标定
MAX_CHANNELS = 2                  # 只支持单声道 / 立体声
DEADLINE = 2.5                    # 探测超时（秒）
DROP_TOLERANCE = 0.060            # 视频过期丢帧容差（秒）

RATIO_TABLE_LANDSCAPE = {"auto": None, "4:3": 4 / 3.0, "16:9": 16 / 9.0}
RATIO_TABLE_PORTRAIT = {"auto": None, "4:3": 4 / 3.0, "16:9": 16 / 9.0,
                        "3:4": 3 / 4.0, "9:16": 9 / 16.0}
ENABLE_PORTRAIT = True            # 打开即自动放行竖屏，检测层不用改

VLC_URL = "https://www.videolan.org/vlc/"

CODEC_LABEL = {
    "h264": "H.264", "hevc": "H.265", "mpeg4": "MPEG-4", "msmpeg4v2": "MPEG-4",
    "msmpeg4v3": "MPEG-4", "mpeg2video": "MPEG-2", "mpeg1video": "MPEG-1",
    "mjpeg": "M-JPEG", "vp8": "VP8", "vp9": "VP9", "av1": "AV1",
    "mp3": "MP3", "mp2": "MP2", "mp1": "MP1", "aac": "AAC",
    "flac": "FLAC", "vorbis": "OGG", "opus": "OPUS",
    "ac3": "AC-3", "eac3": "E-AC-3", "truehd": "TrueHD","dca": "DTS",
    "pcm_s16le": "PCM", "pcm_s16be": "PCM", "pcm_s24le": "PCM",
    "pcm_s32le": "PCM", "pcm_f32le": "PCM", "pcm_u8": "PCM",
    "pcm_alaw": "A-LAW", "pcm_mulaw": "MULAW",
}


# ============================================================
# 纯逻辑层（无 GUI 依赖，可独立测试）
# ============================================================
try:
    _CODEC_SET = set(av.codecs_available)
except Exception:
    _CODEC_SET = None


def decoder_exists(name):
    """规范名清单优先：av.codec.Codec('dts','r') 会因别名成功，导致误判可用"""
    if not name:
        return False
    n = str(name).lower()
    if _CODEC_SET is not None:
        return n in _CODEC_SET
    try:
        av.codec.Codec(n, "r")
        return True
    except Exception:
        return False


def audio_channels(cc):
    """PyAV 新版 cc.layout.channels 是 AudioChannel 元组，不是数字"""
    try:
        n = int(cc.channels)
        if n > 0:
            return n
    except Exception:
        pass
    try:
        return len(cc.layout.channels)
    except Exception:
        return 0


def check_video_spec(w, h, pix_fmt, bit_rate, ratio_table, max_bitrate=MAX_BITRATE,
                   enforce_spec=True):
    """返回 (ok, err_key, detail)。竖屏判据必须在面积判据之前。
    enforce_spec=False（MPEG 族强制放行）时，仅保留分辨率有效性检查，
    跳过竖屏/过大/位深/码率这些对 MPEG-1 容易误杀的规格判据。"""
    w, h = int(w or 0), int(h or 0)
    if w <= 0 or h <= 0:
        return False, "err_nostream", ""
    if not enforce_spec:
        return True, "", ""
    if h > w and ("9:16" not in ratio_table and "3:4" not in ratio_table):
        return False, "err_portrait", "%dx%d" % (w, h)
    if w * h > MAX_PIXELS or max(w, h) > MAX_EDGE:
        return False, "err_toobig", "%dx%d" % (w, h)
    pix = pix_fmt or ""
    if "10le" in pix or "12le" in pix:
        return False, "err_bitdepth", pix
    if bit_rate and bit_rate > max_bitrate:
        return False, "err_bitrate", "%d Mbps" % (bit_rate // 1_000_000)
    return True, "", ""


def check_audio_spec(name, channels):
    """准入只看：解码器在不在、声道数超不超。codec 名不做白名单。"""
    n = (name or "").lower()
    if not decoder_exists(n):
        return False, "err_nodec", n or "?"
    if channels and channels > MAX_CHANNELS:
        return False, "err_multich", str(channels)
    return True, "", ""


def ext_allowed(ext):
    """后缀粗筛唯一口径：probe_media 与拖拽入口共用，避免两处逻辑漂移"""
    ext = (ext or "").lower()
    return ext in AUDIO_EXTS or ext in VIDEO_EXTS or ext in MPG_EXTS


def is_mpg_family(ext):
    """是否 MPEG-1/2 族，命中则 probe_media 走强制放行特权"""
    return (ext or "").lower() in MPG_EXTS


# ---- 音频内嵌封面图判定（解决 mp3 等音频里那张图被当视频误杀的 bug）----
ATTACHED_PIC_FLAG = 0x0002  # AV_DISPOSITION_ATTACHED_PIC
AUDIO_FMT_HINTS = ("mp3", "mp2", "flac", "wav", "aiff", "aif",
                   "aac", "m4a", "mp4a", "opus", "vorbis", "adpcm")


def is_cover_codec(name):
    """豁免名单：仅 jpg / png / mjpeg 这类像素封面编码可绕过视频规格限制。
    真视频编码（h264 / mpeg4 / theora / vp8 / vp9 / hevc ...）一律不在名单内。"""
    n = (name or "").lower()
    return ("mjpeg" in n) or ("jpeg" in n) or ("png" in n) or ("apng" in n)


def stream_is_attached_pic(stream):
    """容器是否把这条视频流标记为附属封面图（ID3 APIC / 内嵌封面）。"""
    try:
        disp = stream.disposition
        if isinstance(disp, dict):
            return bool(disp.get("attached_pic"))
        return bool((int(disp) if disp else 0) & ATTACHED_PIC_FLAG)
    except Exception:
        return False


def is_audio_cover(ext, fmt_name, stream):
    """判定一条视频流是否为「音频格式通道里的可豁免封面图」：
    ① 编码必须属于 jpg / png / mjpeg；
    ② 且确属音频格式（后缀命中 AUDIO_EXTS，或容器名是纯音频容器，
       或被容器显式标记为 attached_pic）。
    两条任一不满足 → 返回 False → 该流按真视频处理，启用全部规格限制。"""
    nm = (getattr(getattr(stream, "codec_context", None), "name", "") or "").lower()
    if not is_cover_codec(nm):
        return False
    audio_container = (ext in AUDIO_EXTS) or any(k in (fmt_name or "") for k in AUDIO_FMT_HINTS)
    return audio_container or stream_is_attached_pic(stream)


def normalize_audio_array(arr, channels):
    """统一成 (frames, 2) 的 C 连续 float32；>2 声道直接报错而不是静默错形"""
    ch = int(channels or 0)
    if ch > MAX_CHANNELS:
        raise ValueError("multi-channel audio is not supported: %d ch" % ch)
    a = np.asarray(arr, dtype=np.float32)
    if a.ndim == 1:
        a = a.reshape(-1, 1)
    if a.ndim != 2:
        raise ValueError("unexpected audio array shape %r" % (a.shape,))
    if ch >= 1 and a.shape[1] != ch and a.shape[0] == ch:
        a = a.T
    if a.shape[1] == 1:
        a = np.repeat(a, 2, axis=1)
    elif a.shape[1] != 2:
        raise ValueError("cannot map %r to stereo" % (a.shape,))
    return np.ascontiguousarray(np.clip(a, -1.0, 1.0))

class PendingGate(object):
    """单一真源计数闸门，取代 worker/主线程各持一份整数互相覆盖的写法"""

    def __init__(self, capacity):
        self._cap = max(1, int(capacity))
        self._n = 0
        self._lock = threading.Lock()

    def try_acquire(self):
        with self._lock:
            if self._n < self._cap:
                self._n += 1
                return True
            return False

    def release(self):
        with self._lock:
            if self._n > 0:
                self._n -= 1

    def count(self):
        with self._lock:
            return self._n

    def reset(self):
        with self._lock:
            self._n = 0

    def wait(self, stop_evt, poll=0.005):
        while not stop_evt.is_set():
            if self.try_acquire():
                return True
            time.sleep(poll)
        return False


def should_drop_frame(frame_time, now, tolerance=DROP_TOLERANCE):
    return (now - frame_time) > tolerance


def rgb_buffer(img):
    """给 QImage 准备数据：必须是 bytes。
    numpy 的 .data 是 memoryview，真 PyQt5 会抛
    TypeError: argument 1 has unexpected type 'memoryview'。
    tobytes() 顺带把非连续视图打包成连续内存。"""
    a = np.ascontiguousarray(img)
    h = a.shape[0]
    # rgb24 的 to_ndarray 是 (h, w, 3) 三维；只有二维扁平缓冲才需要 //3
    w = a.shape[1] if a.ndim == 3 else a.shape[1] // 3
    return a.tobytes(), w, h, 3 * w


def fit_box(content_w, content_h, label_w, label_h, ratio=None):
    """ratio=None 时按内容等比适配；给了 ratio 时返回该比例的显示框（不拉伸内容）"""
    content_w, content_h = int(content_w or 0), int(content_h or 0)
    label_w, label_h = int(label_w or 0), int(label_h or 0)
    if content_w <= 0 or content_h <= 0 or label_w <= 0 or label_h <= 0:
        return 0, 0
    if ratio:
        bw, bh = int(label_h * ratio), label_h
        if bw > label_w:
            bw, bh = label_w, int(label_w / ratio)
        return max(1, bw), max(1, bh)
    s = min(label_w / float(content_w), label_h / float(content_h))
    return max(1, int(content_w * s)), max(1, int(content_h * s))


def codec_label(name):
    n = (name or "").lower()
    if n in CODEC_LABEL:
        return CODEC_LABEL[n]
    if n.startswith("pcm_") or n.startswith("adpcm_"):
        return "PCM" if n.startswith("pcm_") else "ADPCM"
    return (n or "?").upper()


def format_info_text(video_info, audio_info):
    """左下面板：视频只显示编码，音频显示编码 + 码率(或采样率) + LR/L"""
    lines = []
    if video_info:
        lines.append("📺: %s" % codec_label(video_info.get("codec")))
    if audio_info:
        ch = int(audio_info.get("channels") or 0)
        tag = "LR" if ch >= 2 else "L"
        nm = (audio_info.get("codec") or "").lower()
        br = int(audio_info.get("bit_rate") or 0)
        if nm.startswith("pcm_") or nm.startswith("adpcm_"):
            rate = "%dk" % (int(audio_info.get("sample_rate") or 0) // 1000)
        else:
            rate = "%dk" % (br // 1000) if br else "--"
        lines.append("🎵: %s %s %s" % (codec_label(nm), rate, tag))
    return "\n".join(lines)


def media_duration(container):
    """总时长（秒）。MKV 等容器层 duration 可能为 None，
    必须用 流时长×流time_base 兜底，否则返回 0 让上层继承旧文件时长。"""
    if container.duration:
        return float(container.duration) / av.time_base
    best = 0.0
    for group in (container.streams.video, container.streams.audio):
        for st in group:
            if st.duration and st.time_base:
                sec = float(st.duration) * float(st.time_base)
                if st.start_time and st.time_base:
                    sec += float(st.start_time) * float(st.time_base)
                best = max(best, sec)
    return best

def probe_media(file_path, ratio_table=None):
    """返回 (ok, err_key, detail_or_info)"""
    ratio_table = ratio_table or RATIO_TABLE_LANDSCAPE
    ext = os.path.splitext(file_path)[1].lower()
    if not ext_allowed(ext):
        return False, "err_ext", ext
    is_mpg = is_mpg_family(ext)
    klog("probe", "INFO", "开始探测: %s (ext=%s)" % (rel_name(file_path), ext))
    klog("probe", "DEBUG", "is_mpg_family=%s" % is_mpg)
    try:
        c = av.open(file_path)
    except Exception as e:
        klog("probe", "ERROR", "打开失败: %s" % e)
        return False, "err_open", str(e)
    try:
        fmt_name = (getattr(getattr(c, "format", None), "name", "") or "").lower()
        is_ogg = (ext == ".ogg") or ("ogg" in fmt_name)
        v = c.streams.video[0] if c.streams.video else None
        a = c.streams.audio[0] if c.streams.audio else None
        if v is None and a is None:
            return False, "err_nostream", ""
        info = {"video": None, "audio": None, "cover": None,
                "duration": media_duration(c)}

        if v is not None:
            cc = v.codec_context
            nm = (cc.name or "").lower()
            if is_audio_cover(ext, fmt_name, v):
                # ① 音频格式（mp3/flac/wav/m4a/ogg...）里的 jpg/png/mjpeg 封面图：
                #    当作专辑封面，不作为可播放视频流——彻底绕过分辨率上限、竖屏、
                #    位深、码率等全部规格限制，并按纯音频通道播放（info["video"] 维持 None）。
                info["cover"] = {"codec": nm,
                                 "width": int(cc.width or 0),
                                 "height": int(cc.height or 0)}
            elif is_ogg:
                # ② Ogg 容器里的「真视频流」（如 Theora，非封面编码）→ 直接判不支持
                return False, "err_oggvideo", "视频 %s" % (nm or "?")
            else:
                # ③ 其余一律按真视频处理：启用解码器兜底 + 全部规格限制
                #    （音频后缀里塞 h264/mpeg4/theora 等非 jpg/png/mjpeg 编码，
                #      is_audio_cover 返回 False，会落到这里，限制照常生效）
                if not decoder_exists(nm):
                    return False, "err_nodec", "视频 %s" % (nm or "?")
                w, h = int(cc.width or 0), int(cc.height or 0)
                br = cc.bit_rate or v.bit_rate or 0
                klog("probe.video", "DEBUG",
                     "codec=%s %dx%d pix_fmt=%s bit_rate=%s"
                     % (nm, w, h, cc.pix_fmt, br))
                klog("probe.video", "DEBUG",
                     "规格校验入参 w=%d h=%d bit_rate=%s enforce_spec=%s"
                     % (w, h, br, not is_mpg))
                ok, key, det = check_video_spec(
                    w, h, cc.pix_fmt or "", br, ratio_table,
                    enforce_spec=not is_mpg)
                if not ok:
                    klog("probe", "ERROR", "视频规格拒绝: %s %s" % (key, det))
                    return False, key, det
                try:
                    fps = float(v.average_rate or 25)
                except Exception:
                    fps = 25.0
                info["video"] = {"codec": nm, "width": w, "height": h, "fps": fps,
                                 "bit_rate": int(br or 0), "pix_fmt": cc.pix_fmt or ""}

        if a is not None:
            cc = a.codec_context
            nm = (cc.name or "").lower()
            ch = audio_channels(cc)
            klog("probe.audio", "DEBUG",
                 "codec=%s ch=%d bit_rate=%s sample_rate=%s"
                 % (nm, ch, cc.bit_rate, cc.sample_rate))
            ok, key, det = check_audio_spec(nm, ch)
            if not ok:
                klog("probe", "ERROR", "音频拒绝: %s %s" % (key, det))
                return False, key, ("%s %s" % ("音频" if key != "err_multich" else "", det)).strip()
            info["audio"] = {"codec": nm, "channels": ch,
                             "bit_rate": int(cc.bit_rate or a.bit_rate or 0),
                             "sample_rate": int(cc.sample_rate or 0)}
        klog("probe", "INFO",
             "探测通过 duration=%.2fs video=%s audio=%s cover=%s"
             % (info["duration"], info["video"] is not None,
                info["audio"] is not None, info["cover"] is not None))
        return True, "", info
    finally:
        try:
            c.close()
        except Exception:
            pass


def probe_media_threaded(file_path, ratio_table=None, deadline=DEADLINE):
    """畸形文件能让 av.open 长时间阻塞，探测必须带超时，否则点一下就假死"""
    out = [(False, "err_timeout", "")]

    def run():
        try:
            out[0] = probe_media(file_path, ratio_table)
        except Exception as e:
            out[0] = (False, "err_open", str(e))

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(deadline)
    if t.is_alive():
        klog("probe", "ERROR", "探测超时 %ss: %s" % (deadline, rel_name(file_path)))
    return out[0]


def do_seek(container, seconds, stream=None):
    """seek 单位口径（旧代码病灶）：
    带 stream 时 offset 必须按 流time_base 换算；不带 stream 才用微秒。
    旧写法把 秒×av.time_base(微秒) 配 stream= 传入，
    129.56s 被解释成 ~5000万秒 → 越过 EOF → demux 秒空 → 画面卡死。"""
    seconds = max(0.0, float(seconds))
    tb = getattr(stream, "time_base", None) if stream is not None else None
    try:
        if tb:
            container.seek(int(seconds / float(tb)), backward=True, stream=stream)
        else:
            container.seek(int(seconds * av.time_base), backward=True)
    except Exception:
        pass


def clamp_seek_target(seconds, duration, tail_guard=1.0):
    """进度条拖到最右端恰好等于总时长，直接 seek 会撞 EOF；留出收尾余量。"""
    if duration is None or duration <= 0:
        return max(0.0, float(seconds))
    return max(0.0, min(float(seconds), duration - tail_guard))


def cover_display_plan(info):
    """纯音频通道的画面策略：
    - 有真视频流 → none（交给 worker 逐帧渲染，不在此处理）
    - 无视频但有内嵌封面 → image（解码封面首帧静态显示）
    - 什么都没有 → text（显示 Audio Only 文字）
    封面只是图片，不参与任何分辨率 / 规格准入判据。"""
    if (info or {}).get("video") is not None:
        return "none"
    if (info or {}).get("cover"):
        return "image"
    return "text"


def extract_cover_frame(file_path, target_size):
    """解码内嵌封面首帧为 rgb24 ndarray，按 target_size 缩放。
    尺寸非法或解码失败返回 None（调用方回退到文字提示）。"""
    ts = target_size or (0, 0)
    tw, th = int(ts[0] or 0), int(ts[1] or 0)
    if tw <= 0 or th <= 0:
        return None
    container = None
    try:
        container = av.open(file_path)
        if not container.streams.video:
            return None
        v = container.streams.video[0]
        for packet in container.demux(v):
            try:
                frames = list(packet.decode())
            except Exception:
                frames = []
            if frames:
                fr = frames[0]
                try:
                    rf = fr.reformat(width=tw, height=th, format="rgb24")
                except Exception:
                    rf = fr.reformat(format="rgb24")
                return rf.to_ndarray()
        return None
    except Exception:
        return None
    finally:
        if container is not None:
            try:
                container.close()
            except Exception:
                pass


def progress_write_blocked(is_playing, duration, dragging):
    """进度回写闸门：未播放 / 无时长 / 用户正在拖动时，禁止 setValue 抢滑块。"""
    return (not is_playing) or (duration <= 0) or bool(dragging)


# ============================================================
# 语言表
# ============================================================
LANG = {
    "zh": {
        "title": "大聪明播放器 - Kirikiri 风格",
        "menu_file": "档案", "menu_open": "打开文件...", "menu_add": "添加到播放列表...",
        "menu_exit": "退出", "menu_screen": "画面", "menu_full": "全屏", "menu_size": "窗口",
        "menu_ratio": "宽高比", "menu_lang": "语言", "menu_lang_zh": "简体中文",
        "menu_lang_en": "English", "menu_tools": "工具", "menu_setting": "设置",
        "menu_hotkey": "快捷键", "menu_help": "说明", "menu_about": "关于",
        "menu_version": "版本资讯",
        "btn_open": "打开文件", "btn_play": "▶️播放", "btn_pause": "⏸️暂停", "btn_stop": "⏹️停止",
        "btn_add": "📄添加文件", "btn_clear": "🗑️清空列表", "list_title": "🗒️播放列表",
        "status_ready": "就绪 (PyAV 后端)", "status_loaded": "已加载: {}",
        "status_adding": "已添加 {} 个文件", "status_playing": "正在播放: {}",
        "about_text": "大聪明播放器 (PyAV 后端)\nKIRIKIRI风格\nv1.5.0",
        "setting_title": "设置", "setting_vol_up": "增大音量", "setting_vol_down": "减小音量",
        "setting_vol_cur": "当前音量: {}%", "setting_disable_hk": "禁用快捷键",
        "setting_enable_hk": "启用快捷键", "setting_hk_enabled": "快捷键已启用",
        "setting_hk_disabled": "快捷键已禁用", "hotkey_title": "快捷键说明",
        # ---- v1.4.1 日志管理（新国标：可查看、可删除、只删自己生成的）----
        "setting_log_info": "本机日志：{} 个文件 / 共 {}",
        "setting_log_empty": "本机日志：暂无日志文件",
        "setting_log_tip": "日志会记录播放过的文件路径等信息，仅保存在本机，不会上传。",
        "setting_del_log": "🗑️ 删除日志",
        "log_del_title": "删除日志",
        "log_del_ask": "即将删除本程序自己生成的全部日志：\n\n{}\n\n合计 {} 个 / {}，"
                       "删除后无法恢复。是否继续？",
        "log_del_done": "日志已清理：删除 {} 个 / 清空 {} 个，释放 {}。",
        "log_del_cleared": "有文件当时被占用，已就地清空内容，旧记录不会残留。",
        "log_del_none": "当前没有本程序生成的日志文件，无需删除。",
        "log_del_fail": "以下文件未能删除（可能被占用）：\n{}",
        "log_del_note": "为保留操作痕迹，本次删除会重新写入一行删除记录（不含播放内容）。",
        "hotkey_play": "播放", "hotkey_pause": "暂停", "hotkey_mute": "静音",
        "hotkey_vol_up": "音量增大", "hotkey_vol_down": "音量减小",
        "ratio_auto": "自动", "ratio_43": "4:3", "ratio_169": "16:9",
        "ratio_34": "3:4", "ratio_916": "9:16",
        "msg_ratio_set": "宽高比已切换为: {}", "msg_muted": "已静音",
        "msg_unmuted": "已取消静音", "msg_vol_up": "音量增大: {}%",
        "msg_vol_down": "音量减小: {}%",
        "file_filter": "视频文件 (*.mp4 *.avi *.mkv *.webm *.mpg);;"
                       "音频文件 (*.mp3 *.mp2 *.flac *.ogg *.wav)",
        "msg_unsupported": "不支持的文件类型：{}",
        "audio_only": "♪ Audio Only",
        # ---- v1.4 检测提示 ----
        "err_title": "无法播放",
        "err_body": "检测到非标准视频或音频，请更换为标准格式后重试。",
        "err_ext": "不支持的文件类型：{}",
        "err_open": "文件无法打开或已损坏：{}",
        "err_nostream": "文件中没有可播放的音视频流",
        "err_nodec": "本机缺少{}解码器：{}",
        "err_oggvideo": "不支持的视频格式（Ogg 容器内的视频，如 Theora）：{}",
        "err_toobig": "分辨率过高：{}，超出 1080p 上限",
        "err_portrait": "本播放器只提供横屏画面档位，不支持竖屏视频（{}）",
        "err_bitdepth": "视频为高位深（{}），本机软解无法胜任",
        "err_bitrate": "码率过高（{}），超出软解预算",
        "err_multich": "音轨为 {} 声道，本播放器只支持立体声",
        "err_timeout": "探测超时：文件可能损坏（这不代表格式不支持）",
        "err_hint": "不支持范围：M3U8 / RMVB / WMV / FLV / Theora / Ogg视频，UHD、10bit；"
                    "音频 MP1 / WMA / RA / MOD，超多声道。",
        "err_vlc_head": "这个文件用了我那颗小解码器啃不动的东西。不是你的文件有问题，是我太朴素——",
        "btn_vlc": "前往 VLC 下载页",
        "btn_close": "知道了",
    },
    "en": {
        "title": "Smart Player - Kirikiri Style",
        "menu_file": "File", "menu_open": "Open File...", "menu_add": "Add to Playlist...",
        "menu_exit": "Exit", "menu_screen": "Screen", "menu_full": "Fullscreen",
        "menu_size": "Window", "menu_ratio": "Aspect Ratio", "menu_lang": "Text Language",
        "menu_lang_zh": "简体中文", "menu_lang_en": "English", "menu_tools": "Tools",
        "menu_setting": "Settings", "menu_hotkey": "Hotkeys", "menu_help": "Help",
        "menu_about": "About", "menu_version": "Version Info",
        "btn_open": "Open", "btn_play": "▶️Play", "btn_pause": "⏸️Pause", "btn_stop": "⏹️Stop",
        "btn_add": "📄Add", "btn_clear": "🗑️Clear", "list_title": "🗒️Playlist",
        "status_ready": "Ready (PyAV backend)", "status_loaded": "Loaded: {}",
        "status_adding": "Added {} file(s)", "status_playing": "Playing: {}",
        "about_text": "Smart Player (PyAV backend)\nKIRIKIRI style\nv1.5.0",
        "setting_title": "Settings", "setting_vol_up": "Volume Up",
        "setting_vol_down": "Volume Down", "setting_vol_cur": "Current Volume: {}%",
        "setting_log_empty": "Local log: no log file yet",
        "setting_log_tip": "The log records file paths you played. It stays on this PC and is never uploaded.",
        "setting_del_log": "🗑️ Delete logs",
        "log_del_title": "Delete logs",
        "log_del_ask": "All log files created by this program will be deleted:\n\n{}\n\n"
                       "Total: {} file(s) / {}. This cannot be undone. Continue?",
        "log_del_done": "Logs purged: {} deleted / {} emptied, freed {}.",
        "log_del_cleared": "Some files were locked, so their content was wiped in place.",
        "log_del_none": "No log file created by this program was found.",
        "log_del_fail": "These files could not be deleted (maybe in use):\n{}",
        "log_del_note": "One purge record (without any file paths) is written to keep a trace of this action.",
        "hotkey_title": "Hotkey Reference", "hotkey_play": "Play", "hotkey_pause": "Pause",
        "hotkey_mute": "Mute", "hotkey_vol_up": "Volume Up", "hotkey_vol_down": "Volume Down",
        "ratio_auto": "Auto", "ratio_43": "4:3", "ratio_169": "16:9",
        "ratio_34": "3:4", "ratio_916": "9:16",
        "msg_ratio_set": "Aspect ratio set to: {}", "msg_muted": "Muted",
        "msg_unmuted": "Unmuted", "msg_vol_up": "Volume up: {}%",
        "msg_vol_down": "Volume down: {}%",
        "file_filter": "Video (*.mp4 *.avi *.mkv *.webm *.mpg);;"
                       "Audio (*.mp3 *.mp2 *.flac *.ogg *.wav)",
        "msg_unsupported": "Unsupported file type: {}",
        "audio_only": "♪ Audio Only",
        "err_title": "Cannot play",
        "err_body": "Non-standard video or audio stream detected. Please convert and retry.",
        "err_ext": "Unsupported file type: {}",
        "err_open": "Cannot open or file is broken: {}",
        "err_nostream": "No playable video/audio stream",
        "err_nodec": "Missing decoder for {}: {}",
        "err_oggvideo": "Unsupported video format (video inside Ogg, e.g. Theora): {}",
        "err_toobig": "Resolution too high: {}, above 1080p limit",
        "err_portrait": "Portrait video is not supported ({}); no 9:16 / 3:4 mode",
        "err_bitdepth": "High bit depth ({}) is beyond this software decoder",
        "err_bitrate": "Bitrate too high ({})",
        "err_multich": "{}-channel audio: only stereo is supported",
        "err_timeout": "Probe timed out: file may be broken (not necessarily unsupported)",
        "err_hint": "Unsupported: M3U8 / RMVB / WMV / FLV / Theora / Ogg video / UHD / 10bit；"
                    "MP1 / WMA / RA / MOD， lots of channels.",
        "err_vlc_head": "This file carries something my little decoder cannot chew. Try VLC:",
        "btn_vlc": "Get VLC", "btn_close": "OK",
    },
}

ERR_ARGS = {
    "err_nodec": 2, "err_toobig": 1, "err_portrait": 1, "err_bitdepth": 1,
    "err_bitrate": 1, "err_multich": 1, "err_ext": 1, "err_open": 1, "err_oggvideo": 1,
}


# ============================================================
# 纯音频占位图：与程序同目录的 Poweredby.png，底色 #C3C3C3
#   等比居中映射，窗口 / 分辨率变化时自动重算，不裁切不拉伸变形
# ============================================================
BRAND_FILE = "Poweredby.png"
BRAND_BG = "#C3C3C3"          # 纯音频占位区背景
BRAND_FG = "#3a3a3a"          # 图片缺失时回退文字的颜色
BRAND_FILL = 0.72             # 图片最多占视口 72%，四周留气口
_brand_cache = {}


def _res_dir():
    """资源目录：exe 版取 exe 所在目录，脚本版取脚本所在目录"""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))

def brand_path():
    """找 Poweredby.png，找不到返回空串（绝不因为缺图而崩）"""
    for d in (_res_dir(), _log_dir()):
        try:
            p = os.path.join(d, BRAND_FILE)
        except Exception:
            continue
        if os.path.isfile(p):
            return p
    return ""


def brand_geometry(pm_w, pm_h, view_w, view_h, fill=BRAND_FILL):
    """等比 + 居中 + 不裁切的目标显示尺寸（纯计算，可单测）"""
    vw = max(1, int(view_w)) if view_w and view_w > 0 else 1
    vh = max(1, int(view_h)) if view_h and view_h > 0 else 1
    box_w = max(1, int(vw * fill))
    box_h = max(1, int(vh * fill))
    if pm_w <= 0 or pm_h <= 0:
        return box_w, box_h
    scale = min(float(box_w) / float(pm_w), float(box_h) / float(pm_h))
    return max(1, int(round(pm_w * scale))), max(1, int(round(pm_h * scale)))


def load_brand_image():
    """加载原图一次，缩放交给窗口；换文件（mtime 变了）自动重读"""
    path = brand_path()
    if not path:
        klog("brand", "ERROR", "未找到 %s（应在程序同目录），回退文字提示"
             % BRAND_FILE)
        return None
    try:
        key = (path, os.path.getmtime(path))
    except Exception:
        key = (path, 0)
    if key in _brand_cache:
        return _brand_cache[key]
    pm = None
    try:
        pm = QPixmap(path)
        if pm.isNull():
            pm = None
    except Exception as e:
        klog("brand", "ERROR", "加载失败 %s：%s" % (rel_name(path), e))
        pm = None
    if pm is None:
        klog("brand", "ERROR", "图片不可用（可能不是有效 PNG）：%s" % rel_name(path))
    else:
        klog("brand", "INFO", "已加载 %s 原始 %dx%d"
             % (BRAND_FILE, pm.width(), pm.height()))
        _brand_cache.clear()
        _brand_cache[key] = pm
    return pm


# ============================================================
# 音频输出（sounddevice 回调驱动，延迟启动）
# ============================================================
class AudioPlayer(object):
    SAMPLE_RATE = 48000

    def __init__(self):
        self.stream = None
        self.buffer = []
        self.lock = threading.Lock()
        self.gate = PendingGate(40)          # ~40 chunk 领先量
        self.volume = 0.8
        self.paused = False
        self.played_samples = 0
        self.last_error = None
        self._silent_start = None
        self._paused_at = None
        self._pause_total = 0.0

    def ensure_stream(self):
        if self.stream is not None:
            return True
        try:
            self.stream = sd.OutputStream(
                samplerate=self.SAMPLE_RATE, channels=2, dtype="float32",
                callback=self._callback, blocksize=1024)
            self.stream.start()
            klog("audio", "INFO", "音频输出流已开启 samplerate=%s" % self.SAMPLE_RATE)
            return True
        except Exception as e:
            self.last_error = str(e)
            self.stream = None
            klog("audio", "ERROR", "音频输出流开启失败，转静音: %s" % e)
            return False

    def _callback(self, outdata, frames, time_info, status):
        with self.lock:
            if self.paused or not self.buffer:
                outdata[:] = 0.0
                return
            need, chunk = frames, []
            while need > 0 and self.buffer:
                buf = self.buffer[0]
                if len(buf) <= need:
                    chunk.append(buf)
                    need -= len(buf)
                    self.buffer.pop(0)
                    self.gate.release()
                else:
                    chunk.append(buf[:need])
                    self.buffer[0] = buf[need:]
                    need = 0
                    self.gate.release()
            if chunk:
                data = np.concatenate(chunk, axis=0)
            else:
                data = np.zeros((frames, 2), dtype="float32")
            if len(data) < frames:
                data = np.concatenate([data, np.zeros((frames - len(data), 2), "float32")])
            elif len(data) > frames:
                data = data[:frames]
            outdata[:] = data * self.volume
            self.played_samples += frames      # 只在真出声时推进主时钟

    def push(self, samples):
        with self.lock:
            self.buffer.append(samples)

    def is_live(self):
        """输出流真的在跑，闸门才会被回调释放；否则绝不能往闸门上挂"""
        return self.stream is not None

    def clock(self):
        if self.stream is None:
            # 无输出设备：用墙钟推进，否则进度条永远不动
            if self._silent_start is None:
                self._silent_start = time.time()
            now = time.time()
            running = now - self._silent_start - self._pause_total
            if self.paused and self._paused_at is not None:
                running -= (now - self._paused_at)
            return max(0.0, running)
        return self.played_samples / float(self.SAMPLE_RATE)

    def set_volume(self, v):
        self.volume = max(0.0, min(5.0, v))

    def set_pause(self, p):
        if p and not self.paused:
            self._paused_at = time.time()
        elif (not p) and self.paused and self._paused_at is not None:
            self._pause_total += time.time() - self._paused_at
            self._paused_at = None
        self.paused = p

    def clear(self):
        with self.lock:
            self.buffer.clear()
        self.gate.reset()
        self.played_samples = 0
        self._silent_start = None
        self._pause_total = 0.0
        self._paused_at = time.time() if self.paused else None

    def stop(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None


# ============================================================
# 解码 Worker：单槽帧 + 过期丢帧 + 音频独立容错
# ============================================================
class DecodeWorker(threading.Thread):
    def __init__(self, gen, file_path, start_time, audio, stop_evt, pause_evt,
                 frame_slot, target_ref, ratio_table, on_end, audio_only=False):
        super().__init__(daemon=True)
        self.gen = gen
        self.file_path = file_path
        self.start_time = start_time
        self.audio = audio
        self.stop_evt = stop_evt
        self.pause_evt = pause_evt
        self.frame_slot = frame_slot
        self.target_ref = target_ref
        self.ratio_table = ratio_table
        self.on_end = on_end
        self.audio_only = audio_only
        self.error = None
        self.played_any = False

    # ---------- 音频 ----------
    def _pump_audio(self, packet, a_stream, resampler):
        try:
            frames = list(packet.decode())
        except Exception as e:
            self.error = "audio: %s" % e
            return False                      # 降级为静音，不带走视频
        for frame in frames:
            if self.stop_evt.is_set():
                return False
            try:
                outs = list(resampler.resample(frame))
            except Exception as e:
                self.error = "resample: %s" % e
                return False
            for rf in outs:
                if not self._emit_audio(rf, a_stream):
                    return False
        return True

    def _emit_audio(self, rframe, a_stream):
        ch = audio_channels(a_stream.codec_context) or rframe.channels or 2
        try:
            arr = normalize_audio_array(rframe.to_ndarray(), ch)
        except Exception as e:
            self.error = "audio-shape: %s" % e
            return False
        if not self.audio.is_live():
            return True          # 静音模式：丢弃样本，不能挂在无人释放的闸门上
        if not self.audio.gate.wait(self.stop_evt):
            return False
        if self.stop_evt.is_set():
            return False
        self.audio.push(arr)
        return True

    # ---------- 视频 ----------
    def _emit_video(self, frame, v_stream, media_wall):
        pts = (frame.pts or 0) * float(v_stream.time_base)
        target = media_wall + pts
        now = time.time()
        if should_drop_frame(target, now):
            return True                       # 过期帧：不做 RGB 转换，直接丢
        tw, th = self.target_ref[0]
        try:
            if tw and th:
                rf = frame.reformat(width=tw, height=th, format="rgb24")
            else:
                rf = frame.reformat(format="rgb24")
            img = rf.to_ndarray()
        except Exception as e:
            self.error = "convert: %s" % e
            return True
        self.frame_slot[0] = (img, self.gen)
        self.played_any = True
        sleep = target - time.time()
        if sleep > 0:
            time.sleep(min(sleep, 0.05))
        return True

    def _wait_if_paused(self):
        while self.pause_evt.is_set() and not self.stop_evt.is_set():
            time.sleep(0.05)
        return not self.stop_evt.is_set()

    def run(self):
        container = None
        resampler = None
        klog("worker", "INFO", "run 启动 gen=%s file=%s start=%.2f audio_only=%s"
             % (self.gen, rel_name(self.file_path), self.start_time, self.audio_only))
        try:
            container = av.open(self.file_path)
            v_stream = None if self.audio_only else (
                container.streams.video[0] if container.streams.video else None)
            a_stream = container.streams.audio[0] if container.streams.audio else None
            if v_stream is not None:
                v_stream.thread_type = "AUTO"
                v_stream.thread_count = 4
            if a_stream is not None:
                resampler = av.AudioResampler(format="fltp", layout="stereo",
                                              rate=AudioPlayer.SAMPLE_RATE)
            klog("worker", "DEBUG", "v_stream=%s a_stream=%s"
                 % (v_stream.codec_context.name if v_stream else None,
                    a_stream.codec_context.name if a_stream else None))
            if v_stream is None and a_stream is None:
                return
            media_wall = time.time() - self.start_time

            if self.start_time > 0:
                klog("worker", "INFO", "执行 seek → %.2fs" % self.start_time)
                do_seek(container, self.start_time, v_stream or a_stream)

            streams = [s for s in (v_stream, a_stream) if s is not None]
            audio_alive = True
            for packet in container.demux(*streams):
                if self.stop_evt.is_set():
                    return
                if not self._wait_if_paused():
                    return
                if a_stream is not None and packet.stream == a_stream:
                    if audio_alive:
                        audio_alive = self._pump_audio(packet, a_stream, resampler)
                    continue
                if v_stream is None or packet.stream != v_stream:
                    continue
                try:
                    frames = list(packet.decode())
                except Exception as e:
                    self.error = "video: %s" % e
                    continue
                for fr in frames:
                    if self.stop_evt.is_set():
                        return
                    if not self._emit_video(fr, v_stream, media_wall):
                        return

            if resampler is not None and audio_alive:
                try:
                    for rf in resampler.resample(None):      # flush 尾音
                        self._emit_audio(rf, a_stream)
                except Exception:
                    pass

            wait_start = time.time()
            while not self.stop_evt.is_set():
                if not self.audio.buffer:
                    break
                if time.time() - wait_start > 30:
                    break
                time.sleep(0.1)

            klog("worker", "INFO", "run 结束 gen=%s error=%s played_any=%s"
                 % (self.gen, self.error, self.played_any))
            if not self.stop_evt.is_set() and self.on_end and self.played_any:
                self.on_end()
        except Exception as e:
            self.error = "decode: %s" % e
            klog("worker", "ERROR", "解码异常 gen=%s: %s" % (self.gen, e))
        finally:
            if container is not None:
                try:
                    container.close()
                except Exception:
                    pass


# ============================================================
# 主窗口
# ============================================================
class MediaPlayer(QMainWindow):
    def __init__(self):
        super().__init__()
        self.lang = "zh"
        self.ratio_table = dict(RATIO_TABLE_PORTRAIT if ENABLE_PORTRAIT
                                else RATIO_TABLE_LANDSCAPE)
        self.current_file = None
        self.is_playing = False
        self.volume = 80
        self.duration = 0.0
        self.start_time = 0.0
        self.pause_time = 0.0
        self.media_start = 0.0
        self.audio = AudioPlayer()
        self.muted = False
        self._prev_volume = self.volume
        self.aspect_ratio = "auto"
        self.hotkeys_enabled = True
        self.worker = None
        self.stop_evt = threading.Event()
        self.pause_evt = threading.Event()
        self.generation = 0
        self.is_audio_only = False
        self._brand_pixmap = None   # 非空 = 当前画面是 Poweredby.png 占位
        self._dragging = False
        self._frame_slot = [None]
        self._target_ref = [(0, 0)]

        self.setGeometry(100, 100, 1000, 700)
        self.setFocusPolicy(Qt.StrongFocus)
        icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.ico")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        self.setStyleSheet(self.get_win32_style())

        self.setup_menu()
        self.setup_ui()
        self.apply_language()

        self.frame_timer = QTimer()
        self.frame_timer.timeout.connect(self._poll_frame)
        self.frame_timer.start(30)

        self.progress_timer = QTimer()
        self.progress_timer.timeout.connect(self.update_progress)
        self.progress_timer.start(200)

    # --------------------------------------------------------
    def get_win32_style(self):
        return """
            QMainWindow { background-color: #ECE9D8; }
            QPushButton { background-color: #F0F0F0; border: 1px solid #A0A0A0;
                padding: 5px 10px; min-width: 60px;
                font-family: 'Segoe UI', 'Microsoft YaHei'; font-size: 11px; }
            QPushButton:hover { background-color: #E5E5E5; }
            QPushButton:pressed { background-color: #C0C0C0; }
            QSlider::groove:horizontal { border: 1px solid #999999; height: 6px;
                background: #E0E0E0; }
            QSlider::handle:horizontal { background: #C0C0C0; border: 1px solid #5c5c5c;
                width: 12px; margin: -4px 0; }
            QListWidget { background-color: #FFFFFF; border: 1px solid #A0A0A0;
                font-family: 'Segoe UI', 'Microsoft YaHei'; font-size: 11px; }
            QListWidget::item:selected { background-color: #C0C0C0; color: black; }
            QLabel { font-family: 'Segoe UI', 'Microsoft YaHei'; font-size: 11px; }
            QMenuBar { background-color: #F0F0F0; font-family: 'Segoe UI',
                'Microsoft YaHei'; font-size: 12px; }
            QMenuBar::item:selected { background-color: #C0C0C0; }
            QMenu { background-color: #F0F0F0; border: 1px solid #A0A0A0;
                font-family: 'Segoe UI', 'Microsoft YaHei'; font-size: 12px; }
            QMenu::item:selected { background-color: #C0C0C0; }
            QFrame#CodecBox { background-color: #D4D0C8; border: 1px solid #A0A0A0; }
            QLabel#CodecText { font-family: 'Consolas', 'Microsoft YaHei';
                font-size: 11px; color: #1a1a1a; padding: 3px 6px; }
        """

    # --------------------------------------------------------
    def setup_menu(self):
        menubar = self.menuBar()
        self.m_file = menubar.addMenu("")
        self.a_open = QAction("", self)
        self.a_open.triggered.connect(self.open_file)
        self.m_file.addAction(self.a_open)
        self.a_add = QAction("", self)
        self.a_add.triggered.connect(self.add_to_playlist)
        self.m_file.addAction(self.a_add)
        self.m_file.addSeparator()
        self.a_exit = QAction("", self)
        self.a_exit.triggered.connect(self.close)
        self.m_file.addAction(self.a_exit)

        self.m_screen = menubar.addMenu("")
        self.a_full = QAction("", self)
        self.a_full.triggered.connect(self.toggle_fullscreen)
        self.a_size = QAction("", self)
        self.a_size.triggered.connect(self.set_window_mode)
        self.m_ratio = QMenu("")
        self.ratio_actions = {}
        # 宽高比菜单项互斥单选（选中档位打钩，其余自动取消）
        self._ratio_group = QActionGroup(self)
        self._ratio_group.setExclusive(True)
        for key, label_key in (("auto", "ratio_auto"), ("4:3", "ratio_43"),
                               ("16:9", "ratio_169"), ("3:4", "ratio_34"),
                               ("9:16", "ratio_916")):
            if key not in self.ratio_table and key != "auto":
                continue
            act = QAction("", self)
            act.setCheckable(True)
            act.triggered.connect(lambda _=False, k=key: self.set_aspect_ratio(k))
            self._ratio_group.addAction(act)
            self.ratio_actions[key] = act
            self.m_ratio.addAction(act)
        self.m_screen.addAction(self.a_full)
        self.m_screen.addAction(self.a_size)
        self.m_screen.addMenu(self.m_ratio)

        self.m_lang = menubar.addMenu("")
        self.a_lang_zh = QAction("", self)
        self.a_lang_zh.triggered.connect(lambda: self.set_language("zh"))
        self.a_lang_en = QAction("", self)
        self.a_lang_en.triggered.connect(lambda: self.set_language("en"))
        self.m_lang.addAction(self.a_lang_zh)
        self.m_lang.addAction(self.a_lang_en)

        self.m_tools = menubar.addMenu("")
        self.a_setting = QAction("", self)
        self.a_setting.triggered.connect(self.show_settings)
        self.a_hotkey = QAction("", self)
        self.a_hotkey.triggered.connect(self.show_hotkeys)
        self.m_tools.addAction(self.a_setting)
        self.m_tools.addAction(self.a_hotkey)

        self.m_help = menubar.addMenu("")
        self.a_about = QAction("", self)
        self.a_about.triggered.connect(self.show_about)
        self.a_github = QAction("", self)
        self.a_github.triggered.connect(lambda: self.open_url(
            "https://github.com/bii20081Aztec/Pyav-Kirikiri"))
        self.m_help.addAction(self.a_about)
        self.m_help.addAction(self.a_github)

    # --------------------------------------------------------
    def setup_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(3, 3, 3, 3)
        outer.setSpacing(0)

        main_layout = QHBoxLayout()
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(5)

        left_panel = QWidget()
        left_panel.setMaximumWidth(250)
        left_layout = QVBoxLayout(left_panel)
        self.list_label = QLabel("")
        self.list_label.setAlignment(Qt.AlignCenter)
        self.list_label.setStyleSheet(
            "font-weight: bold; padding: 5px; background-color: #D4D0C8;")
        self.playlist = QListWidget()
        self.playlist.itemDoubleClicked.connect(self.play_selected)
        self.btn_add = QPushButton("")
        self.btn_clear = QPushButton("")
        self.btn_add.clicked.connect(self.add_to_playlist)
        self.btn_clear.clicked.connect(self.playlist.clear)

        left_layout.addWidget(self.list_label)
        left_layout.addWidget(self.playlist, 1)

        # ★ 红圈那块：实时显示当前文件的视频/音频格式
        self.codec_box = QFrame()
        self.codec_box.setObjectName("CodecBox")
        self.codec_box.setFixedHeight(52)
        cb_layout = QVBoxLayout(self.codec_box)
        cb_layout.setContentsMargins(0, 0, 0, 0)
        self.codec_label = QLabel("")
        self.codec_label.setObjectName("CodecText")
        self.codec_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        cb_layout.addWidget(self.codec_label)
        left_layout.addWidget(self.codec_box)

        left_layout.addWidget(self.btn_add)
        left_layout.addWidget(self.btn_clear)

        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(0, 0, 0, 0)
        self.video_label = QLabel()
        self.video_label.setStyleSheet(
            "background-color: black; border: 1px solid #A0A0A0;")
        self.clear_brand_placeholder()
        self.video_label.setMinimumHeight(400)
        self.video_label.setAlignment(Qt.AlignCenter)
        right_layout.addWidget(self.video_label, 1)

        controls = QHBoxLayout()
        self.btn_open = QPushButton("")
        self.btn_play = QPushButton("")
        self.btn_pause = QPushButton("")
        self.btn_stop = QPushButton("")
        self.btn_open.clicked.connect(self.open_file)
        self.btn_play.clicked.connect(self.play)
        self.btn_pause.clicked.connect(self.pause)
        self.btn_stop.clicked.connect(self.stop)
        self.time_slider = QSlider(Qt.Horizontal)
        self.time_slider.setRange(0, 1000)
        self.time_slider.sliderPressed.connect(self._slider_pressed)
        self.time_slider.sliderReleased.connect(self._slider_released)
        self.time_label = QLabel("00:00 / 00:00")
        self.time_label.setMinimumWidth(100)
        self.volume_slider = QSlider(Qt.Horizontal)
        self.volume_slider.setRange(0, 500)
        self.volume_slider.setValue(self.volume)
        self.volume_slider.setMaximumWidth(80)
        self.volume_slider.valueChanged.connect(self.set_volume)
        self.volume_label = QLabel("🔊 Vol")
        for wdg in (self.btn_open, self.btn_play, self.btn_pause, self.btn_stop):
            controls.addWidget(wdg)
        controls.addWidget(self.time_slider, 1)
        controls.addWidget(self.time_label)
        controls.addWidget(self.volume_label)
        controls.addWidget(self.volume_slider)
        right_layout.addLayout(controls)

        main_layout.addWidget(left_panel)
        main_layout.addWidget(right_panel, 1)
        outer.addLayout(main_layout, 1)

        self.bottom_bar = QWidget()
        self.bottom_bar.setFixedHeight(26)
        bar_layout = QHBoxLayout(self.bottom_bar)
        bar_layout.setContentsMargins(0, 0, 8, 0)
        self.bottom_text = QLabel("")
        bar_layout.addWidget(self.bottom_text)
        bar_layout.addStretch(1)
        outer.addWidget(self.bottom_bar)

    # --------------------------------------------------------
    def tr(self, key):
        return LANG.get(self.lang, LANG["zh"]).get(key, key)

    def err_text(self, key, detail):
        """把 probe 返回的 (key, detail) 组装成本地化一句话"""
        if key == "err_nodec":
            return self.tr(key).format(detail, "")
        return self.tr(key).format(detail)

    def set_language(self, lang):
        if lang in LANG:
            self.lang = lang
            self.apply_language()

    def apply_language(self):
        t = self.tr
        self.setWindowTitle(t("title"))
        self.setWindowIcon(QIcon(os.path.join(_res_dir(), "icon.ico")))

        for attr, key in (("m_file", "menu_file"), ("m_screen", "menu_screen"),
                          ("m_lang", "menu_lang"), ("m_tools", "menu_tools"),
                          ("m_help", "menu_help"), ("m_ratio", "menu_ratio")):
            obj = getattr(self, attr, None)
            if obj is not None:
                obj.setTitle(t(key))
        for attr, key in (("a_open", "menu_open"), ("a_add", "menu_add"),
                          ("a_exit", "menu_exit"), ("a_full", "menu_full"),
                          ("a_size", "menu_size"), ("a_lang_zh", "menu_lang_zh"),
                          ("a_lang_en", "menu_lang_en"), ("a_setting", "menu_setting"),
                          ("a_hotkey", "menu_hotkey"), ("a_about", "menu_about"),
                          ("a_github", "menu_version")):
            obj = getattr(self, attr, None)
            if obj is not None:
                obj.setText(t(key))
        for key, act in self.ratio_actions.items():
            act.setText(t("ratio_" + key.replace(":", "").replace("16:9", "169")
                          .replace("4:3", "43").replace("3:4", "34").replace("9:16", "916")))
        # 同步"画面→宽高比"菜单项的选中态（打钩到当前档位）
        self._refresh_ratio_buttons()
        for attr, key in (("btn_open", "btn_open"), ("btn_play", "btn_play"),
                          ("btn_pause", "btn_pause"), ("btn_stop", "btn_stop"),
                          ("btn_add", "btn_add"), ("btn_clear", "btn_clear"),
                          ("list_label", "list_title")):
            obj = getattr(self, attr, None)
            if obj is not None:
                obj.setText(t(key))
        self.bottom_text.setText(t("status_ready"))
        self._refresh_codec_label()

    # --------------------------------------------------------
    # 播放前探测 + 弹窗
    # --------------------------------------------------------
    def _show_unsupported(self, msg, file_path):
        klog("ui.err", "ERROR", "弹窗拒绝: %s | %s" % (rel_name(file_path), msg))
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(self.tr("err_title"))
        box.setText(self.tr("err_body"))
        box.setInformativeText("%s\n%s\n\n%s" % (msg, self.tr("err_vlc_head"),
                                                 self.tr("err_hint")))
        box.setDetailedText("%s\n%s\nPyAV %s" % (file_path, msg, av.__version__))
        b_vlc = box.addButton(self.tr("btn_vlc"), QMessageBox.ActionRole)
        box.addButton(self.tr("btn_close"), QMessageBox.RejectRole)
        box.exec_()
        if box.clickedButton() is b_vlc:
            self.open_url(VLC_URL)

    def _refresh_codec_label(self, info=None):
        if info is None:
            self.codec_label.setText("")
            return
        self.codec_label.setText(format_info_text(info.get("video"), info.get("audio")))

    # --------------------------------------------------------
    def _stop_decode(self):
        self.stop_evt.set()
        self.pause_evt.clear()
        w, self.worker = self.worker, None
        if w is not None and w.is_alive():
            w.join(2.0)
        self.audio.clear()
        self._frame_slot[0] = None

    def _start_decode(self, file_path, start_time=0.0):
        klog("decode.start", "INFO",
             "_start_decode file=%s start_time=%.2f" % (rel_name(file_path), start_time))
        # ★ 探测放在任何副作用之前：不通过就不动当前播放、不清屏
        ok, key, detail = probe_media_threaded(file_path, self.ratio_table)
        if not ok:
            klog("decode.start", "ERROR", "探测拒绝: %s %s" % (key, detail))
            msg = self.err_text(key, detail)
            self._show_unsupported(msg, file_path)
            self.bottom_text.setText(msg)
            return
        info = detail

        self._stop_decode()
        self.stop_evt.clear()
        self.generation += 1
        klog("decode.start", "INFO",
             "is_audio_only=%s duration=%.2f generation=%s"
             % (info["video"] is None, float(info.get("duration") or 0.0),
                self.generation))

        self.video_label.clear()
        self.video_label.setStyleSheet(
            "background-color: black; border: 1px solid #A0A0A0;")
        self.clear_brand_placeholder()
        self.video_label.setText("")
        self._frame_slot[0] = None

        self.duration = float(info.get("duration") or 0.0)
        self.is_audio_only = info["video"] is None
        self._refresh_codec_label(info)

        plan = cover_display_plan(info)
        if plan == "image":
            lw, lh = self.video_label.width(), self.video_label.height()
            cov = info.get("cover") or {}
            tw, th = fit_box(cov.get("width") or 16, cov.get("height") or 9,
                             lw, lh, self.ratio_table.get(self.aspect_ratio))
            img = extract_cover_frame(file_path, (tw, th))
            klog("cover", "INFO", "封面提取 %s target=%dx%d"
                 % ("成功" if img is not None else "失败", tw, th))
            if img is not None:
                self._frame_slot[0] = (img, self.generation)
            else:
                self.show_brand_placeholder()
        elif plan == "text":
            self.show_brand_placeholder()

        if not self.audio.ensure_stream():
            self.bottom_text.setText("音频设备不可用，将静音播放：%s" % self.audio.last_error)

        self.media_start = start_time
        self.start_time = time.time() - start_time
        self.is_playing = True
        self.audio.set_pause(False)
        self.audio.clear()
        self._update_target(info)

        self.worker = DecodeWorker(
            self.generation, file_path, start_time, self.audio,
            self.stop_evt, self.pause_evt, self._frame_slot,
            self._target_ref, self.ratio_table,
            lambda: QTimer.singleShot(0, self.on_media_end),
            audio_only=self.is_audio_only)
        self.worker.start()

    def _update_target(self, info=None):
        """按当前宽高比档位算出 worker 该输出多大的 RGB 帧"""
        info = info or getattr(self, "_last_info", None)
        lw, lh = self.video_label.width(), self.video_label.height()
        v = (info or {}).get("video") or {}
        ratio = self.ratio_table.get(self.aspect_ratio)
        w, h = fit_box(v.get("width", 16), v.get("height", 9), lw, lh, ratio)
        self._target_ref[0] = (w, h)

    # --------------------------------------------------------
    def _poll_frame(self):
        if not self.is_playing:
            return
        item = self._frame_slot[0]
        if item is None:
            return
        img, gen = item
        if gen != self.generation:          # 旧 worker 的帧，丢弃
            return
        data, w, h, stride = rgb_buffer(img)
        qimg = QImage(data, w, h, stride, QImage.Format_RGB888).copy()
        self.video_label.setPixmap(QPixmap.fromImage(qimg))

    # --------------------------------------------------------
    def open_file(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self, self.tr("menu_open"), "", self.tr("file_filter"))
        if not file_path:
            return
        if not self._ext_allowed(file_path):

            QMessageBox.warning(self, "拒绝", self.tr("msg_unsupported").format(file_path))
            return
        klog("ui.open", "INFO", "open_file 打开: %s" % rel_name(file_path))
        self.current_file = file_path
        self._start_decode(file_path, 0.0)
        self.bottom_text.setText(self.tr("status_loaded").format(os.path.basename(file_path)))
        items = [self.playlist.item(i).text() for i in range(self.playlist.count())]
        if file_path not in items:
            self.playlist.addItem(file_path)

    def _ext_allowed(self, path):
        return ext_allowed(os.path.splitext(path)[1])

    def add_to_playlist(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, self.tr("menu_add"), "", self.tr("file_filter"))
        added = 0
        for f in files:
            if self._ext_allowed(f):
                self.playlist.addItem(f)
                added += 1
        self.bottom_text.setText(self.tr("status_adding").format(added))

    def play_selected(self, item):
        file_path = item.text()
        if not os.path.exists(file_path):
            return
        if not self._ext_allowed(file_path):
            QMessageBox.warning(self, "拒绝", self.tr("msg_unsupported").format(file_path))
            return
        row = self.playlist.row(item)
        if row >= 0:
            self.playlist.setCurrentRow(row)      # 连播依赖当前行
        klog("ui.play", "INFO", "play_selected 播放: %s" % rel_name(file_path))
        self.current_file = file_path
        self._start_decode(file_path, 0.0)
        self.bottom_text.setText(
            self.tr("status_playing").format(os.path.basename(file_path)))

    def play(self):
        if self.current_file and not self.is_playing:
            self.is_playing = True
            self.pause_evt.clear()
            self.audio.set_pause(False)
            self.start_time = time.time() - self.pause_time
            if self.worker is None:
                self._start_decode(self.current_file, self.pause_time)

    def pause(self):
        if self.is_playing:
            self.is_playing = False
            self.pause_time = self.audio.clock() + self.media_start
            self.pause_evt.set()
            self.audio.set_pause(True)

    def stop(self):
        self.is_playing = False
        self._stop_decode()
        self.pause_time = 0.0
        self.video_label.clear()
        self.video_label.setStyleSheet(
            "background-color: black; border: 1px solid #A0A0A0;")
        self.clear_brand_placeholder()
        self.time_slider.setValue(0)
        self.time_label.setText("00:00 / 00:00")

    def _slider_pressed(self):
        self._dragging = True

    def _slider_released(self):
        self._dragging = False
        self.seek_released()

    def seek_released(self):
        """只在松手时 seek：sliderMoved 连续信号会开出几十个 worker"""
        if not self.current_file or self.duration <= 0:
            return
        target = clamp_seek_target(
            self.duration * self.time_slider.value() / 1000.0, self.duration)
        klog("ui.seek", "INFO", "拖动松手 seek→ %.2fs (slider=%d duration=%.2f)"
             % (target, self.time_slider.value(), self.duration))
        self._start_decode(self.current_file, target)

    def set_volume(self, value):
        self.volume = value
        self.audio.set_volume(value / 100.0)
        if self.muted and value > 0:
            self.muted = False

    # --------------------------------------------------------
    def update_progress(self):
        if progress_write_blocked(self.is_playing, self.duration, self._dragging):
            return
        elapsed = self.audio.clock() + self.media_start
        elapsed = 0.0 if elapsed < 0 else min(elapsed, self.duration)
        self.time_slider.blockSignals(True)
        self.time_slider.setValue(int(elapsed / self.duration * 1000))
        self.time_slider.blockSignals(False)
        cur = "%02d:%02d" % (int(elapsed) // 60, int(elapsed) % 60)
        tot = "%02d:%02d" % (int(self.duration) // 60, int(self.duration) % 60)
        self.time_label.setText("%s / %s" % (cur, tot))

    def on_media_end(self):
        row = self.playlist.currentRow()
        if 0 <= row < self.playlist.count() - 1:
            self.play_selected(self.playlist.item(row + 1))

    # --------------------------------------------------------
    def open_url(self, url):
        QDesktopServices.openUrl(QUrl(url))

    def show_about(self):
        QMessageBox.information(self, self.tr("menu_about"), self.tr("about_text"))

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def set_window_mode(self):
        if self.isFullScreen():
            self.showNormal()

    def _refresh_ratio_buttons(self):
        """把"画面→宽高比"菜单项的选中态同步到当前 aspect_ratio（互斥组自动取消其余）"""
        for key, act in getattr(self, "ratio_actions", {}).items():
            act.setChecked(key == self.aspect_ratio)

    def set_aspect_ratio(self, ratio):
        self.aspect_ratio = ratio
        self._update_target()
        self.bottom_text.setText(self.tr("msg_ratio_set").format(ratio))
        self._refresh_ratio_buttons()

    def show_brand_placeholder(self):
        """纯音频播放：显示同目录 Poweredby.png，取代原来的 Audio Only 文字"""
        pm = load_brand_image()
        if pm is None:
            self._brand_pixmap = None
            self.video_label.setText(self.tr("audio_only"))
            self.video_label.setStyleSheet(
                "background-color: %s; color: %s; "
                "border: 1px solid #A0A0A0; font-size: 24px;" % (BRAND_BG, BRAND_FG))
            return
        self._brand_pixmap = pm
        self.video_label.setText("")
        self.video_label.setStyleSheet(
            "background-color: %s; border: 1px solid #A0A0A0;" % BRAND_BG)
        self.apply_brand_scale()

    def apply_brand_scale(self):
        """按当前视口重算图片映射：等比 / 居中 / 留边，换显示器或拖窗口都跟得上"""
        if getattr(self, "_brand_pixmap", None) is None or not self.is_audio_only:
            return
        vw, vh = self.video_label.width(), self.video_label.height()
        if vw <= 0 or vh <= 0:          # 还没完成布局，等 resizeEvent 再算
            return
        pm = self._brand_pixmap
        tw, th = brand_geometry(pm.width(), pm.height(), vw, vh)
        try:
            scaled = pm.scaled(tw, th, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        except Exception as e:
            klog("brand", "ERROR", "缩放失败 %dx%d：%s" % (tw, th, e))
            return
        self.video_label.setPixmap(scaled)
        klog("brand", "DEBUG",
             "映射 原图 %dx%d / 视口 %dx%d → 显示 %dx%d（倍率 %.3f）"
             % (pm.width(), pm.height(), vw, vh, scaled.width(), scaled.height(),
                float(scaled.width()) / pm.width() if pm.width() else 0.0))

    def clear_brand_placeholder(self):
        self._brand_pixmap = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_target()
        self.apply_brand_scale()

    # --------------------------------------------------------
    def show_settings(self):
        from PyQt5.QtWidgets import QDialog
        dlg = QDialog(self)
        dlg.setWindowTitle(self.tr("setting_title"))
        dlg.setFixedSize(360, 470)
        layout = QVBoxLayout(dlg)
        vol_display = QLabel(self.tr("setting_vol_cur").format(self.volume))
        vol_display.setAlignment(Qt.AlignCenter)
        layout.addWidget(vol_display)
        style = "font-size: 13px; padding: 8px; min-width: 200px;"

        b1 = QPushButton(self.tr("setting_disable_hk"))
        b1.setStyleSheet(style)
        b1.clicked.connect(lambda: (setattr(self, "hotkeys_enabled", False),
                                    self.bottom_text.setText(self.tr("setting_hk_disabled"))))
        b2 = QPushButton(self.tr("setting_enable_hk"))
        b2.setStyleSheet(style)
        b2.clicked.connect(lambda: (setattr(self, "hotkeys_enabled", True),
                                    self.bottom_text.setText(self.tr("setting_hk_enabled"))))
        b3 = QPushButton(self.tr("setting_vol_up"))
        b3.setStyleSheet(style)
        b3.clicked.connect(self.volume_up)
        layout.addWidget(b1, alignment=Qt.AlignCenter)
        layout.addWidget(b2, alignment=Qt.AlignCenter)
        layout.addWidget(b3, alignment=Qt.AlignCenter)
        b4 = QPushButton(self.tr("setting_vol_down"))
        b4.setStyleSheet(style)
        b4.clicked.connect(self.volume_down)
        layout.addWidget(b4, alignment=Qt.AlignCenter)

        # ---- v1.4.1 日志管理：查看占用 + 删除本程序自己生成的日志 ----
        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setFrameShadow(QFrame.Sunken)
        layout.addWidget(sep)
        log_info = QLabel()
        log_info.setAlignment(Qt.AlignCenter)
        log_info.setWordWrap(True)
        log_info.setStyleSheet("font-size: 12px;")
        layout.addWidget(log_info)
        log_tip = QLabel(self.tr("setting_log_tip"))
        log_tip.setAlignment(Qt.AlignCenter)
        log_tip.setWordWrap(True)
        log_tip.setStyleSheet("font-size: 11px; color: #666666;")
        layout.addWidget(log_tip)
        b_log = QPushButton(self.tr("setting_del_log"))
        b_log.setStyleSheet(style + " background-color: #fdecea;")
        layout.addWidget(b_log, alignment=Qt.AlignCenter)

        def refresh_log_info():
            files = list_own_logs()
            if files:
                log_info.setText(self.tr("setting_log_info").format(
                    len(files), human_size(logs_total_size(files))))
            else:
                log_info.setText(self.tr("setting_log_empty"))

        b_log.clicked.connect(lambda: (self.purge_logs(), refresh_log_info()))
        refresh_log_info()

        b5 = QPushButton("OK")
        b5.clicked.connect(dlg.close)
        layout.addWidget(b5, alignment=Qt.AlignCenter)
        dlg.exec_()

    def purge_logs(self):
        """删除本程序自己生成的全部日志：先看清单，再二次确认，删完给出结果"""
        files = list_own_logs()
        if not files:
            QMessageBox.information(self, self.tr("log_del_title"), self.tr("log_del_none"))
            self.bottom_text.setText(self.tr("log_del_none"))
            return
        names = "\n".join("· " + os.path.basename(p) for p in files[:8])
        if len(files) > 8:
            names += "\n· …"
        ask = self.tr("log_del_ask").format(names, len(files),
                                           human_size(logs_total_size(files)))
        ask += "\n\n" + self.tr("log_del_note")
        if QMessageBox.question(self, self.tr("log_del_title"), ask,
                                QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No) != QMessageBox.Yes:
            return
        deleted, cleared, failed, freed = delete_own_logs()
        tip = self.tr("log_del_done").format(deleted, cleared, human_size(freed))
        if cleared:
            tip += "\n" + self.tr("log_del_cleared")
        if failed:
            tip += "\n" + self.tr("log_del_fail").format("\n".join(failed))
        self.bottom_text.setText(tip.replace("\n", " "))
        QMessageBox.information(self, self.tr("log_del_title"), tip)

    def show_hotkeys(self):
        from PyQt5.QtWidgets import QDialog
        dlg = QDialog(self)
        dlg.setWindowTitle(self.tr("hotkey_title"))
        dlg.setFixedSize(340, 280)
        layout = QVBoxLayout(dlg)
        for key, desc in (("P", self.tr("hotkey_play")), ("S", self.tr("hotkey_pause")),
                          ("M", self.tr("hotkey_mute")), ("U", self.tr("hotkey_vol_up")),
                          ("D", self.tr("hotkey_vol_down"))):
            row = QLabel("  %s    -    %s" % (key, desc))
            layout.addWidget(row)
        btn = QPushButton("OK")
        btn.clicked.connect(dlg.close)
        layout.addWidget(btn, alignment=Qt.AlignCenter)
        dlg.exec_()

    # --------------------------------------------------------

    def keyPressEvent(self, event):
        key = event.key()
        if self.hotkeys_enabled:
            if key == Qt.Key_P:
                self.play(); return
            if key == Qt.Key_S:
                self.pause(); return
            if key == Qt.Key_M:
                self.toggle_mute(); return
            if key == Qt.Key_U:
                self.volume_up(); return
            if key == Qt.Key_D:
                self.volume_down(); return
        if key == Qt.Key_Escape and self.isFullScreen():
            self.showNormal(); return
        super().keyPressEvent(event)

    def toggle_mute(self):
        if self.muted:
            self.muted = False
            self.audio.set_volume(self.volume / 100.0)
            self.bottom_text.setText(self.tr("msg_unmuted"))
        else:
            self.muted = True
            self.audio.set_volume(0.0)
            self.bottom_text.setText(self.tr("msg_muted"))

    def volume_up(self):
        self.volume = min(500, self.volume + 10)
        self.audio.set_volume(self.volume / 100.0)

    def volume_down(self):
        self.volume = max(0, self.volume - 10)
        self.audio.set_volume(self.volume / 100.0)
        if self.volume == 0:
            self.bottom_text.setText(self.tr("msg_muted"))

    def closeEvent(self, event):
        self.frame_timer.stop()
        self.progress_timer.stop()
        self._stop_decode()
        self.audio.stop()
        event.accept()


if __name__ == "__main__":
    _install_excepthooks()
    try:
        av.logging.set_level(av.logging.WARNING)
    except Exception:
        pass
    klog("boot", "INFO", "===== 大聪明播放器启动 LOG=%s LEVEL=%s 文件=%s ====="
         % (LOG_ENABLED, LOG_LEVEL, LOG_BASENAME))
    app = QApplication(sys.argv)
    window = MediaPlayer()
    window.show()
    sys.exit(app.exec_())
