# -*- coding: utf-8 -*-
"""
大聪明播放器 (PyAV / Kirikiri 风格) v1.4.0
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
"""

import sys
import os
import time
import threading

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
    try:
        c = av.open(file_path)
    except Exception as e:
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
                ok, key, det = check_video_spec(
                    w, h, cc.pix_fmt or "", br, ratio_table,
                    enforce_spec=not is_mpg)
                if not ok:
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
            ok, key, det = check_audio_spec(nm, ch)
            if not ok:
                return False, key, ("%s %s" % ("音频" if key != "err_multich" else "", det)).strip()
            info["audio"] = {"codec": nm, "channels": ch,
                             "bit_rate": int(cc.bit_rate or a.bit_rate or 0),
                             "sample_rate": int(cc.sample_rate or 0)}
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
    return out[0]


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
        "about_text": "大聪明播放器 (PyAV 后端)\nKIRIKIRI风格\nv1.4.0",
        "setting_title": "设置", "setting_vol_up": "增大音量", "setting_vol_down": "减小音量",
        "setting_vol_cur": "当前音量: {}%", "setting_disable_hk": "禁用快捷键",
        "setting_enable_hk": "启用快捷键", "setting_hk_enabled": "快捷键已启用",
        "setting_hk_disabled": "快捷键已禁用", "hotkey_title": "快捷键说明",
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
        "about_text": "Smart Player (PyAV backend)\nKIRIKIRI style\nv1.4.0",
        "setting_title": "Settings", "setting_vol_up": "Volume Up",
        "setting_vol_down": "Volume Down", "setting_vol_cur": "Current Volume: {}%",
        "setting_disable_hk": "Disable Hotkeys", "setting_enable_hk": "Enable Hotkeys",
        "setting_hk_enabled": "Hotkeys enabled", "setting_hk_disabled": "Hotkeys disabled",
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
            return True
        except Exception as e:
            self.last_error = str(e)
            self.stream = None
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
            if v_stream is None and a_stream is None:
                return
            media_wall = time.time() - self.start_time

            if self.start_time > 0:
                try:
                    container.seek(int(self.start_time * av.time_base),
                                   backward=True, stream=v_stream)
                except Exception:
                    pass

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

            if not self.stop_evt.is_set() and self.on_end:
                self.on_end()
        except Exception as e:
            self.error = "decode: %s" % e
            print("解码异常:", e, flush=True)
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
        self.time_slider.sliderReleased.connect(self.seek_released)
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
        self.setWindowIcon(QIcon("icon.ico"))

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
        # ★ 探测放在任何副作用之前：不通过就不动当前播放、不清屏
        ok, key, detail = probe_media_threaded(file_path, self.ratio_table)
        if not ok:
            msg = self.err_text(key, detail)
            self._show_unsupported(msg, file_path)
            self.bottom_text.setText(msg)
            return
        info = detail

        self._stop_decode()
        self.stop_evt.clear()
        self.generation += 1

        self.video_label.clear()
        self.video_label.setStyleSheet(
            "background-color: black; border: 1px solid #A0A0A0;")
        self.video_label.setText("")
        self._frame_slot[0] = None

        self.duration = float(info.get("duration") or 0.0)
        self.is_audio_only = info["video"] is None
        self._refresh_codec_label(info)

        if self.is_audio_only:
            self.video_label.setText(self.tr("audio_only"))
            self.video_label.setStyleSheet(
                "background-color: #1a1a2e; color: #e0e0e0; "
                "border: 1px solid #A0A0A0; font-size: 24px;")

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
        self.time_slider.setValue(0)
        self.time_label.setText("00:00 / 00:00")

    def seek_released(self):
        """只在松手时 seek：sliderMoved 连续信号会开出几十个 worker"""
        if not self.current_file or self.duration <= 0:
            return
        self._start_decode(self.current_file, self.duration * self.time_slider.value() / 1000.0)

    def set_volume(self, value):
        self.volume = value
        self.audio.set_volume(value / 100.0)
        if self.muted and value > 0:
            self.muted = False

    # --------------------------------------------------------
    def update_progress(self):
        if not self.is_playing or self.duration <= 0:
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

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_target()

    # --------------------------------------------------------
    def show_settings(self):
        from PyQt5.QtWidgets import QDialog
        dlg = QDialog(self)
        dlg.setWindowTitle(self.tr("setting_title"))
        dlg.setFixedSize(320, 260)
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
        b4 = QPushButton(self.tr("setting_vol_down"))
        b4.setStyleSheet(style)
        b4.clicked.connect(self.volume_down)
        b5 = QPushButton("OK")
        b5.clicked.connect(dlg.close)
        for b in (b1, b2, b3, b4, b5):
            layout.addWidget(b, alignment=Qt.AlignCenter)
        dlg.exec_()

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
    try:
        av.logging.set_level(av.logging.WARNING)
    except Exception:
        pass
    app = QApplication(sys.argv)
    window = MediaPlayer()
    window.show()
    sys.exit(app.exec_())
