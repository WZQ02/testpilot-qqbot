from nonebot import on_command
from nonebot.adapters.onebot.v11 import Message, Event, Bot, MessageEvent, GroupMessageEvent, PrivateMessageEvent, MessageSegment
from nonebot.exception import FinishedException
from nonebot.params import CommandArg
import feature_manager
import plugins.test1
import path_manager
import os
import json
import re
import asyncio
import time
import requests

# 临时目录
TEMP_REL = "images/convert/"
TEMP_BF = path_manager.bf_path() + TEMP_REL  # QQ看到的路径
TEMP_NB = path_manager.nb_path() + TEMP_REL  # nonebot看到的路径

# 视频/音频后缀集合
VIDEO_EXTS = {".mp4", ".avi", ".mov", ".flv", ".mkv", ".wmv", ".webm", ".m4v"}
AUDIO_EXTS = {".mp3", ".aac", ".wav", ".m4a", ".flac", ".ogg", ".wma", ".opus"}

# 小程序卡片无法识别时的提示
UNKNOWN_CARD_MSG = "这是哪来的小程序，没见过喵"


def to_message(rep) -> Message:
    """把 get_reply_content 返回值（dict 列表或字符串）统一转换为 Message。"""
    if isinstance(rep, str):
        return Message(rep)
    if isinstance(rep, list):
        segs = []
        for item in rep:
            if isinstance(item, dict):
                segs.append(MessageSegment(item.get("type", ""), item.get("data", {})))
            else:
                segs.append(item)
        return Message(segs)
    return Message(rep)


# CQ码转义
def escape_cq_value(value):
    return (value.replace('&', '&amp;')
                 .replace('[', '&#91;')
                 .replace(']', '&#93;')
                 .replace(',', '&#44;'))


async def get_file_url(bot: Bot, data: dict) -> str:
    """从 CQ:file 段获取本地可访问路径或 URL。
    优先调用 NapCat 的 get_file API 取 url；失败则回退到段自带 url/file。
    """
    file_id = data.get("file_id") or data.get("file")
    if file_id:
        try:
            info = await bot.call_api("get_file", file_id=file_id)
            if info:
                if info.get("file"):
                    return info["file"]
                if info.get("url"):
                    return info["url"]
        except Exception as e:
            print(f"convert: get_file 调用失败：{e}")
    return data.get("url") or data.get("file") or ""


def download_to_local(url: str, local_name: str) -> bool:
    """下载 URL 到本地临时目录，返回是否成功。"""
    try:
        os.makedirs(TEMP_NB, exist_ok=True)
        local_path = TEMP_NB + local_name
        # QQ 多媒体 URL 替换为内网域名，提高下载成功率
        resp = requests.get(url.replace("https://multimedia.nt.qq", "http://multimedia.nt.qq"),
                            stream=True, timeout=60)
        if resp.status_code != 200:
            return False
        with open(local_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024):
                if chunk:
                    f.write(chunk)
        return True
    except Exception as e:
        print(f"convert: 下载失败 {url}：{e}")
        return False


async def run_ffmpeg(*args) -> int:
    """调用 ffmpeg，返回 returncode。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            # stderr 包含 ffmpeg banner 和具体错误，输出完整内容便于诊断
            print(f"convert: ffmpeg 失败 (rc={proc.returncode})：\n{stderr.decode('utf-8', errors='ignore')}")
        return proc.returncode or 0
    except Exception as e:
        print(f"convert: 调用 ffmpeg 异常：{e}")
        return -1


async def parse_card_json(raw: str):
    """解析 JSON 卡片，返回 (title, desc, url) 或 None。"""
    try:
        obj = json.loads(raw) if isinstance(raw, str) else raw
        meta = obj.get("meta") or {}
        if not meta:
            return None
        # 取第一个子键（news/music/qq 等）
        sub = next(iter(meta.values())) if meta else {}
        if not isinstance(sub, dict):
            return None
        title = sub.get("title") or sub.get("name") or ""
        desc = sub.get("desc") or sub.get("summary") or ""
        url = (sub.get("qqdocurl") or sub.get("url")
               or sub.get("jumpUrl") or "")
        if not (title and url):
            return None
        return title, desc, url
    except Exception:
        return None


async def parse_card_xml(raw: str):
    """解析 XML/应用卡片，返回 (title, desc, url) 或 None。"""
    try:
        title_m = re.search(r'<title>(.*?)</title>', raw, re.S)
        summary_m = re.search(r'<summary>(.*?)</summary>', raw, re.S)
        # 尝试多种 url 形式：url='...'、url="..."、<url>...</url>
        url_m = (re.search(r"url='([^']+)'", raw)
                 or re.search(r'url="([^"]+)"', raw)
                 or re.search(r'<url>(.*?)</url>', raw, re.S))
        title = title_m.group(1).strip() if title_m else ""
        desc = summary_m.group(1).strip() if summary_m else ""
        url = url_m.group(1).strip() if url_m else ""
        if not (title and url):
            return None
        return title, desc, url
    except Exception:
        return None


convert = on_command("convert", aliases={"转换", "转"}, priority=10, block=True)


# ============ 指定目标格式的转换 ============
UNSUPPORTED_MSG = "抱歉喵！本bot不支持跨格式互转喵！"
UNKNOWN_MSG = "这是什么格式？我不认识喵"
BUSY_MSG = "且慢！正在为上一个人转换……"

AUDIO_TARGETS = {"mp3", "ogg", "m4a"}
TARGET_ALIASES = {
    "mp3": "mp3", "ogg": "ogg", "m4a": "m4a",
    "gif": "gif", "mp4": "mp4",
    "魔丸": "mowan", "mowan": "mowan",
}
# 目标音频格式对应的编码器
AUDIO_CODECS = {"mp3": "libmp3lame", "m4a": "aac", "ogg": "libvorbis"}

AUDIO_MAX_DURATION = 15 * 60      # 音频时长上限（秒）
VIDEO_MAX_LONG_SIDE = 1920        # 视频长边上限
VIDEO_MAX_SHORT_SIDE = 1080       # 视频短边上限
VIDEO_MAX_FPS = 60                # 视频帧率上限
VIDEO_MAX_DURATION = 5 * 60       # 视频时长上限（秒）

# 同一时间只处理一个转换任务
_convert_lock = asyncio.Lock()


def parse_target(text: str):
    """把指令参数归一化为目标格式；空参数返回 None，无法识别也返回 None。"""
    return TARGET_ALIASES.get((text or "").strip().lower())


def audio_bitrate(channels: int) -> str:
    """每声道 64k。"""
    return f"{max(1, int(channels or 1)) * 64}k"


async def run_ffprobe(*args) -> str:
    """调用 ffprobe，返回 stdout 文本；失败返回空串。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        return out.decode("utf-8", errors="ignore")
    except Exception as e:
        print(f"convert: 调用 ffprobe 异常：{e}")
        return ""


def _parse_fps(stream: dict) -> float:
    for key in ("avg_frame_rate", "r_frame_rate"):
        val = (stream or {}).get(key) or ""
        if "/" in val:
            num, _, den = val.partition("/")
            try:
                den_f = float(den)
                if den_f:
                    return float(num) / den_f
            except ValueError:
                continue
        else:
            try:
                return float(val)
            except ValueError:
                continue
    return 0.0


async def probe_media(path: str):
    """探测媒体信息，失败返回 None。"""
    raw = await run_ffprobe("-print_format", "json", "-show_format", "-show_streams", path)
    if not raw.strip():
        return None
    try:
        info = json.loads(raw)
    except Exception:
        return None
    streams = info.get("streams") or []
    fmt = info.get("format") or {}
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    try:
        duration = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "duration": duration,
        "has_audio": audio is not None,
        "has_video": video is not None,
        "width": int((video or {}).get("width") or 0),
        "height": int((video or {}).get("height") or 0),
        "fps": _parse_fps(video or {}),
        "channels": int((audio or {}).get("channels") or 1),
        "video_codec": ((video or {}).get("codec_name") or "").lower(),
        "audio_codec": ((audio or {}).get("codec_name") or "").lower(),
    }


async def count_frames(path: str) -> int:
    """统计动图帧数：优先用 PIL（ffmpeg 部分版本不支持动图 webp 的 ANIM/ANMF 块）。"""
    def _pil_count():
        try:
            from PIL import Image
            with Image.open(path) as im:
                return int(getattr(im, "n_frames", 1))
        except Exception:
            return 0

    n = await asyncio.to_thread(_pil_count)
    if n > 0:
        return n
    raw = await run_ffprobe("-count_frames", "-select_streams", "v:0",
                            "-show_entries", "stream=nb_read_frames",
                            "-print_format", "json", path)
    try:
        streams = (json.loads(raw) or {}).get("streams") or []
        return int(streams[0].get("nb_read_frames") or 0)
    except Exception:
        return 0


def video_exceeds_limit(info: dict) -> bool:
    """长边 >1920、短边 >1080、帧率 >60 或时长 >5 分钟。"""
    w, h = info.get("width") or 0, info.get("height") or 0
    long_side, short_side = max(w, h), min(w, h)
    if long_side > VIDEO_MAX_LONG_SIDE or short_side > VIDEO_MAX_SHORT_SIDE:
        return True
    if (info.get("fps") or 0) > VIDEO_MAX_FPS:
        return True
    return (info.get("duration") or 0) > VIDEO_MAX_DURATION


async def localize_source(bot: Bot, seg_type: str, data: dict, tag: str):
    """把被回复消息里的媒体落到本地，返回本地路径；失败返回 None。"""
    if seg_type == "file":
        src = await get_file_url(bot, data)
    else:
        src = data.get("url") or data.get("file") or ""
    if not src:
        return None
    src = str(src)
    if src.startswith("file://"):
        src = src[7:]
        if re.match(r"^/[A-Za-z]:", src):
            src = src[1:]
    if src.startswith("http"):
        ext = os.path.splitext(src.split("?")[0])[1].lower()
        local_name = f"{tag}_in{ext}"
        ok = await asyncio.to_thread(download_to_local, src, local_name)
        return TEMP_NB + local_name if ok else None
    if os.path.exists(src):
        return src
    return None


def scale_filter(max_w: int, max_h: int) -> str:
    """保持宽高比、限制在 max_w x max_h 内，竖屏自动交换长短边。"""
    w = f"'if(gt(iw,ih),min({max_w},iw),min({max_h},iw))'"
    h = f"'if(gt(iw,ih),min({max_h},ih),min({max_w},ih))'"
    return (f"scale=w={w}:h={h}:force_original_aspect_ratio=decrease"
            ":force_divisible_by=2")


async def conv_audio(in_path: str, target: str, channels: int, out_name: str):
    """转成指定音频格式，返回输出路径；失败返回 None。"""
    out_path = TEMP_NB + out_name
    rc = await run_ffmpeg("-i", in_path, "-vn",
                          "-c:a", AUDIO_CODECS[target],
                          "-b:a", audio_bitrate(channels), out_path)
    return out_path if rc == 0 and os.path.exists(out_path) else None


async def conv_to_mp4(in_path: str, info: dict, out_name: str):
    """转 mp4：libx264 + aac，crf27，preset fast，≤1280x720，帧率 ≤30。"""
    vf = scale_filter(1280, 720)
    if (info.get("fps") or 0) > 30:
        vf += ",fps=30"
    args = ["-i", in_path, "-vf", vf, "-c:v", "libx264", "-crf", "27",
            "-preset", "fast", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
    if info.get("has_audio"):
        args += ["-c:a", "aac", "-b:a", audio_bitrate(info.get("channels"))]
    else:
        args.append("-an")
    out_path = TEMP_NB + out_name
    rc = await run_ffmpeg(*args, out_path)
    return out_path if rc == 0 and os.path.exists(out_path) else None


async def conv_to_gif(in_path: str, info: dict, out_name: str):
    """转 gif：≤480x480，帧率 ≤15，超过 30 秒只取前 30 秒。"""
    out_path = TEMP_NB + out_name
    filter_complex = (f"[0:v]fps=15,{scale_filter(480, 480)},"
                      "split[a][b];[a]palettegen[p];[b][p]paletteuse")
    args = ["-i", in_path, "-filter_complex", filter_complex, "-loop", "0"]
    if (info.get("duration") or 0) > 30:
        args += ["-t", "30"]
    rc = await run_ffmpeg(*args, out_path)
    return out_path if rc == 0 and os.path.exists(out_path) else None


async def conv_to_mowan(in_path: str, info: dict, out_name: str):
    """魔丸：libx265+libopus，crf45，≤160x90，5fps，音轨 16k 单声道。"""
    vf = scale_filter(160, 90) + ",fps=5"
    args = ["-i", in_path, "-vf", vf, "-c:v", "libx265", "-crf", "45",
            "-preset", "fast", "-tag:v", "hvc1", "-pix_fmt", "yuv420p"]
    if info.get("has_audio"):
        args += ["-c:a", "libopus", "-b:a", "16k", "-ac", "1"]
    else:
        args.append("-an")
    out_path = TEMP_NB + out_name
    rc = await run_ffmpeg(*args, out_path)
    return out_path if rc == 0 and os.path.exists(out_path) else None


def _load_webp_frames(in_path: str):
    """用 PIL 读取动图 webp 的所有帧，返回 (宽, 高, 帧率, RGB 帧列表)。"""
    from PIL import Image

    frames, durations = [], []
    with Image.open(in_path) as im:
        for i in range(int(getattr(im, "n_frames", 1))):
            im.seek(i)
            frames.append(im.convert("RGB").copy())
            durations.append(im.info.get("duration") or 100)
    if not frames:
        raise ValueError("动图没有可用帧")
    w, h = frames[0].size
    # yuv420p 要求偶数尺寸，裁掉多出的 1 像素
    w2, h2 = w - (w % 2), h - (h % 2)
    if (w2, h2) != (w, h):
        frames = [f.crop((0, 0, w2, h2)) for f in frames]
    avg_ms = sum(durations) / len(durations)
    fps = 1000 / avg_ms if avg_ms > 0 else 10
    return w2, h2, max(1.0, min(fps, 60.0)), frames


async def _webp_to_mp4(in_path: str, out_path: str) -> bool:
    """动图 webp 转 mp4：PIL 解帧后通过管道喂给 ffmpeg，不落中间文件。"""
    try:
        w, h, fps, frames = await asyncio.to_thread(_load_webp_frames, in_path)
    except Exception as e:
        print(f"convert: 解析动图 webp 失败：{e}")
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
            "-s", f"{w}x{h}", "-r", f"{fps:.3f}", "-i", "-",
            "-c:v", "libx264", "-crf", "23", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", "-an", out_path,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as e:
        print(f"convert: 启动 ffmpeg 失败：{e}")
        return False

    def _feed():
        try:
            for frame in frames:
                proc.stdin.write(frame.tobytes())
            proc.stdin.close()
        except Exception as e:
            print(f"convert: 写入 webp 帧失败：{e}")

    stderr_task = asyncio.create_task(proc.stderr.read())
    await asyncio.to_thread(_feed)
    stderr = await stderr_task
    rc = await proc.wait()
    if rc != 0:
        print(f"convert: webp→mp4 失败 (rc={rc})：\n{stderr.decode('utf-8', errors='ignore')}")
    return rc == 0 and os.path.exists(out_path)


async def conv_anim_to_mp4(in_path: str, out_name: str):
    """动图转 mp4：libx264、crf23、yuv420p（尺寸补偶数）。"""
    out_path = TEMP_NB + out_name
    if os.path.splitext(in_path)[1].lower() == ".webp":
        return out_path if await _webp_to_mp4(in_path, out_path) else None
    rc = await run_ffmpeg("-i", in_path,
                          "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                          "-c:v", "libx264", "-crf", "23", "-pix_fmt", "yuv420p",
                          "-movflags", "+faststart", "-an", out_path)
    return out_path if rc == 0 and os.path.exists(out_path) else None


async def handle_with_target(bot: Bot, event: MessageEvent, rep_con: list, target: str):
    """带目标格式的转换分支。"""
    seg = rep_con[0]
    seg_type = seg.get("type", "")
    data = seg.get("data", {}) or {}
    tag = f"m{getattr(event, 'message_id', int(time.time()))}"

    # 源类型粗筛（最终以 ffprobe 的实际流为准）
    file_ext = ""
    if seg_type == "file":
        file_name = data.get("file_name") or data.get("name") or data.get("file") or "file"
        file_ext = os.path.splitext(str(file_name))[1].lower()
    is_audio_src = seg_type == "record" or (seg_type == "file" and file_ext in AUDIO_EXTS)
    is_video_src = seg_type == "video" or (seg_type == "file" and file_ext in VIDEO_EXTS)
    is_image_src = seg_type == "image"
    if not (is_audio_src or is_video_src or is_image_src):
        await convert.finish(UNKNOWN_MSG)

    in_path = await localize_source(bot, seg_type, data, tag)
    if not in_path:
        await convert.finish("文件下载失败，链接可能已过期喵")
    info = await probe_media(in_path)
    if not info:
        await convert.finish(UNKNOWN_MSG)

    # ====== 动图 ======
    if is_image_src:
        codec = info.get("video_codec") or ""
        frames = await count_frames(in_path) if codec in ("gif", "webp") else 0
        if not (codec in ("gif", "webp") and frames >= 2):
            await convert.finish(UNKNOWN_MSG)
        if target == "gif":
            # 直接转发原始动图
            origin = data.get("url") or data.get("file") or ""
            if origin:
                await convert.finish(Message(f'[CQ:image,file={escape_cq_value(str(origin))}]'))
            await convert.finish(Message(f'[CQ:image,file=file:///{escape_cq_value(in_path)}]'))
        if target != "mp4":
            await convert.finish(UNSUPPORTED_MSG)
        out_name = f"{tag}_anim.mp4"
        out_path = await conv_anim_to_mp4(in_path, out_name)
        if not out_path:
            await convert.finish("转换失败，详情见控制台日志喵")
        await convert.finish(Message(f'[CQ:video,file=file:///{escape_cq_value(TEMP_BF + out_name)}]'))

    # ====== 音频（统一的音频编码分支，视频抽音轨也走这里）======
    if not info.get("has_video"):
        if target not in AUDIO_TARGETS:
            await convert.finish(UNSUPPORTED_MSG)
        if (info.get("duration") or 0) > AUDIO_MAX_DURATION:
            await convert.finish("音频太长了，我转不动喵")
        out_name = f"{tag}_audio.{target}"
        out_path = await conv_audio(in_path, target, info.get("channels"), out_name)
        if not out_path:
            await convert.finish("音频转换失败，详情见控制台日志喵")
        await convert.finish(Message(
            f'[CQ:file,file=file:///{escape_cq_value(TEMP_BF + out_name)},name=audio.{target}]'))

    # ====== 视频 ======
    if video_exceeds_limit(info):
        await convert.finish("视频太大太长了，我转不动喵")
    if target in AUDIO_TARGETS:
        out_name = f"{tag}_audio.{target}"
        out_path = await conv_audio(in_path, target, info.get("channels"), out_name)
        if not out_path:
            await convert.finish("音频转换失败，详情见控制台日志喵")
        await convert.finish(Message(
            f'[CQ:file,file=file:///{escape_cq_value(TEMP_BF + out_name)},name=audio.{target}]'))
    if target == "mp4":
        out_name = f"{tag}_video.mp4"
        out_path = await conv_to_mp4(in_path, info, out_name)
        if not out_path:
            await convert.finish("视频转换失败，详情见控制台日志喵")
        await convert.finish(Message(f'[CQ:video,file=file:///{escape_cq_value(TEMP_BF + out_name)}]'))
    if target == "gif":
        out_name = f"{tag}_video.gif"
        out_path = await conv_to_gif(in_path, info, out_name)
        if not out_path:
            await convert.finish("动图转换失败，详情见控制台日志喵")
        await convert.finish(Message(f'[CQ:image,file=file:///{escape_cq_value(TEMP_BF + out_name)}]'))
    if target == "mowan":
        out_name = f"{tag}_mowan.mp4"
        out_path = await conv_to_mowan(in_path, info, out_name)
        if not out_path:
            await convert.finish("转换失败，详情见控制台日志喵")
        await convert.finish(Message(f'[CQ:video,file=file:///{escape_cq_value(TEMP_BF + out_name)}]'))
    await convert.finish(UNSUPPORTED_MSG)


@convert.handle()
async def handle_function(bot: Bot = Bot, event: MessageEvent = Event, args: Message = CommandArg()):
    if not feature_manager.can_use("convert", event.get_user_id()):
        raise FinishedException

    rep_con = await plugins.test1.get_reply_content(event.original_message, bot)
    if not rep_con:
        await convert.finish("媒体转换用法：[回复消息] /convert [mp3|ogg|m4a|gif|mp4|魔丸]")
    if not isinstance(rep_con, list) or len(rep_con) == 0:
        await convert.finish(rep_con if isinstance(rep_con, str) else to_message(rep_con))

    # 带目标格式：走新的转换分支
    raw_arg = args.extract_plain_text().strip()
    if raw_arg:
        target = parse_target(raw_arg)
        if target is None:
            await convert.finish(UNSUPPORTED_MSG)
        if _convert_lock.locked():
            await convert.finish(BUSY_MSG)
        async with _convert_lock:
            await handle_with_target(bot, event, rep_con, target)
        raise FinishedException

    seg = rep_con[0]
    seg_type = seg.get("type", "")
    data = seg.get("data", {})

    # ====== 1. CQ:file ======
    if seg_type == "file":
        # NapCat 字段不统一：file_name 缺失时 file 字段常含原始文件名
        file_name = (data.get("file_name") or data.get("name")
                     or data.get("file") or "file")
        ext = os.path.splitext(file_name)[1].lower()
        # 取本地路径或 URL
        src = await get_file_url(bot, data)

        # 视频后缀 → 以 CQ:video 发送
        if ext in VIDEO_EXTS:
            if not src:
                await convert.finish("无法获取该视频文件，可能已过期。")
            # 若是 URL 需下载到本地再发（NapCat CQ:video 需本地路径）
            if src.startswith("http"):
                local_name = f"video{ext}"
                if not download_to_local(src, local_name):
                    await convert.finish("视频下载失败，链接可能已过期。")
                await convert.finish(Message(f'[CQ:video,file={escape_cq_value(TEMP_BF + local_name)}]'))
            else:
                # 本地绝对路径，直接用
                await convert.finish(Message(f'[CQ:video,file={escape_cq_value(src)}]'))

        # 音频后缀 → 转 m4a 后以 CQ:record 发送
        if ext in AUDIO_EXTS:
            if not src:
                await convert.finish("无法获取该音频文件，可能已过期。")
            # 下载到本地
            local_in = f"audio_in{ext}"
            if src.startswith("http"):
                if not download_to_local(src, local_in):
                    await convert.finish("音频下载失败，链接可能已过期。")
                in_path = TEMP_NB + local_in
            else:
                in_path = src
            # 检查输入文件
            if not os.path.exists(in_path):
                await convert.finish(f"音频文件访问失败：{in_path}")
            in_size = os.path.getsize(in_path)
            if in_size == 0:
                await convert.finish("下载的音频文件为空，链接可能已失效。")
            print(f"convert: 音频转换输入 {in_path} ({in_size} bytes)")
            # 转 m4a（NapCat 接受作为 record）
            out_name = "audio_out.m4a"
            out_path = TEMP_NB + out_name
            rc = await run_ffmpeg("-i", in_path, "-ar", "44100", "-ac", "1",
                                  "-b:a", "64k", "-codec:a", "aac", "-vn", out_path)
            if rc != 0 or not os.path.exists(out_path):
                await convert.finish("音频转换失败！")
            await convert.finish(Message(f'[CQ:record,file={escape_cq_value(TEMP_BF + out_name)}]'))

        # 其他文件后缀 → 原样返回
        await convert.finish("这是什么格式？我不认识喵")

    # ====== 2. CQ:video → CQ:file ======
    if seg_type == "video":
        url = data.get("url") or ""
        file = data.get("file") or ""
        src = url or file
        if not src:
            await convert.finish("无法获取该视频，可能已过期。")
        # 下载到本地
        local_name = "video.mp4"
        if src.startswith("http"):
            if not download_to_local(src, local_name):
                await convert.finish("视频下载失败，链接可能已过期。")
        else:
            # 已经是本地路径，复制到临时目录统一处理
            try:
                import shutil
                os.makedirs(TEMP_NB, exist_ok=True)
                shutil.copy(src, TEMP_NB + local_name)
            except Exception as e:
                print(f"convert: 复制本地视频失败：{e}")
                await convert.finish("视频文件访问失败。")
        # 以 CQ:file 发送
        await convert.finish(Message(f'[CQ:file,file={escape_cq_value(TEMP_BF + local_name)}]'))

    # ====== 3. CQ:mface / CQ:face → 普通图片 ======
    if seg_type in ("mface", "face"):
        img_url = data.get("url") or ""
        if not img_url:
            await convert.finish("表情包图片不可用。")
        # 优先直接转发 url，失败再下载
        try:
            await convert.finish(Message(f'[CQ:image,file={escape_cq_value(img_url)}]'))
        except Exception:
            local_name = "emoji.jpg"
            if download_to_local(img_url, local_name):
                await convert.finish(Message(f'[CQ:image,file=file:///{escape_cq_value(TEMP_BF + local_name)}]'))
            await convert.finish("表情包图片下载失败。")

    # ====== 4. CQ:record → MP3 文件 ======
    if seg_type == "record":
        url = data.get("url") or ""
        file = data.get("file") or ""
        src = url or file
        if not src:
            await convert.finish("无法获取该语音，可能已过期。")
        # 下载到本地（源文件无扩展名，用 .amr 占位）
        local_in = "voice_in.amr"
        if src.startswith("http"):
            if not download_to_local(src, local_in):
                await convert.finish("语音下载失败，链接可能已过期。")
        else:
            try:
                import shutil
                os.makedirs(TEMP_NB, exist_ok=True)
                shutil.copy(src, TEMP_NB + local_in)
            except Exception as e:
                print(f"convert: 复制本地语音失败：{e}")
                await convert.finish("语音文件访问失败。")
        in_path = TEMP_NB + local_in
        # 检查输入文件
        if not os.path.exists(in_path):
            await convert.finish(f"语音文件访问失败：{in_path}")
        in_size = os.path.getsize(in_path)
        if in_size == 0:
            await convert.finish("下载的语音文件为空，链接可能已失效。")
        print(f"convert: 语音转换输入 {in_path} ({in_size} bytes)")
        out_name = "voice.mp3"
        out_path = TEMP_NB + out_name
        rc = await run_ffmpeg("-i", in_path, "-codec:a", "libmp3lame", "-q:a", "2", out_path)
        if rc != 0 or not os.path.exists(out_path):
            await convert.finish("语音转换失败，详情见控制台日志。")
        await convert.finish(Message(f'[CQ:file,file={escape_cq_value(TEMP_BF + out_name)}]'))

    # ====== 5. CQ:json / CQ:app 小程序卡片 ======
    if seg_type in ("json", "app"):
        raw = data.get("data") or data.get("content") or ""
        parsed = await parse_card_json(raw) if seg_type == "json" else await parse_card_xml(raw)
        if not parsed:
            await convert.finish(UNKNOWN_CARD_MSG)
        title, desc, url = parsed
        if desc:
            await convert.finish(f"{title}\n{desc}\n{url}")
        await convert.finish(f"{title}\n{url}")

    # ====== 6. 其他类型 → 原样返回 ======
    await convert.finish("这是什么格式？我不认识喵")


# ============ /trim 无损切片 ============
TRIM_USAGE = "用法：[回复视频] /trim [开头时间] [结束时间]，例如 /trim 114 514 或 /trim 5:14 67:14"
TRIM_MAX_BYTES = 300 * 1024 * 1024       # 原视频体积上限
TRIM_EXTS = {".mp4", ".mkv", ".flv"}     # 允许切片的视频文件后缀
NOT_VIDEO_MSG = "你好，本bot目前只能切片视频哦"
# 可以直接 copy 进 mp4 容器的编码
MP4_VIDEO_CODECS = {"h264", "hevc", "mpeg4", "av1"}
MP4_AUDIO_CODECS = {"aac", "mp3", "ac3", "eac3", "alac", "opus"}


def parse_time_token(tok: str) -> float:
    """把 '114' / '5:14' / '1:05:14' 解析成秒数；无效返回 None。"""
    tok = (tok or "").strip()
    if not tok:
        return None
    parts = tok.split(":")
    if len(parts) > 3:
        return None
    total = 0.0
    for p in parts:
        if not re.fullmatch(r"\d+(\.\d+)?", p):
            return None
        total = total * 60 + float(p)
    return total


def format_seconds(sec: float) -> str:
    """秒数格式化成 分:秒（用于兜底提示）。"""
    sec = max(0, int(sec))
    return f"{sec // 60}:{sec % 60:02d}"


def mp4_codec_compatible(info: dict) -> bool:
    """视频/音频编码是否能直接 copy 进 mp4。"""
    if (info.get("video_codec") or "") not in MP4_VIDEO_CODECS:
        return False
    if info.get("has_audio"):
        if (info.get("audio_codec") or "") not in MP4_AUDIO_CODECS:
            return False
    return True


def _download_limited_sync(url: str, local_path: str, max_bytes: int) -> str:
    """下载到本地，超过 max_bytes 立即中止。返回 ok / too_large / fail。"""
    try:
        os.makedirs(TEMP_NB, exist_ok=True)
        fixed = url.replace("https://multimedia.nt.qq", "http://multimedia.nt.qq")
        resp = requests.get(fixed, stream=True, timeout=60)
        if resp.status_code != 200:
            resp.close()
            return "fail"
        length = resp.headers.get("Content-Length") or ""
        if length.isdigit() and int(length) > max_bytes:
            resp.close()
            return "too_large"
        total = 0
        too_large = False
        with open(local_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    too_large = True
                    break
                f.write(chunk)
        resp.close()
        if too_large:
            try:
                os.remove(local_path)
            except OSError:
                pass
            return "too_large"
        return "ok"
    except Exception as e:
        print(f"convert: 切片下载失败 {url}：{e}")
        return "fail"


async def localize_video_limited(bot: Bot, seg_type: str, data: dict, tag: str):
    """定位视频到本地并限制体积。返回 (status, path)，status 为 ok/too_large/fail。"""
    if seg_type == "file":
        src = await get_file_url(bot, data)
    else:
        src = data.get("url") or data.get("file") or ""
    if not src:
        return "fail", None
    src = str(src)
    if src.startswith("file://"):
        src = src[7:]
        if re.match(r"^/[A-Za-z]:", src):
            src = src[1:]
    if src.startswith("http"):
        ext = os.path.splitext(src.split("?")[0])[1].lower() or ".mp4"
        local_name = f"{tag}_trim_in{ext}"
        status = await asyncio.to_thread(
            _download_limited_sync, src, TEMP_NB + local_name, TRIM_MAX_BYTES)
        return (status, TEMP_NB + local_name if status == "ok" else None)
    if not os.path.exists(src):
        return "fail", None
    try:
        if os.path.getsize(src) > TRIM_MAX_BYTES:
            return "too_large", None
    except OSError:
        return "fail", None
    return "ok", src


async def trim_video(in_path: str, start: float, duration: float, out_name: str):
    """无损切片：-c copy 重封装为 mp4，返回输出路径；失败返回 None。

    不加 -avoid_negative_ts，否则 mkv 源的时间戳偏移会让输出时长多出一截。
    """
    out_path = TEMP_NB + out_name
    rc = await run_ffmpeg(
        "-ss", f"{start:.3f}", "-i", in_path, "-t", f"{duration:.3f}",
        "-map", "0:v:0", "-map", "0:a:0?",
        "-c", "copy", "-movflags", "+faststart", out_path,
    )
    if rc != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        return None
    return out_path


trim = on_command("trim", aliases={"切片", "视频切片"}, priority=10, block=True)


@trim.handle()
async def handle_trim(bot: Bot = Bot, event: MessageEvent = Event, args: Message = CommandArg()):
    if not feature_manager.can_use("convert", event.get_user_id()):
        raise FinishedException

    # 参数解析
    tokens = args.extract_plain_text().split()
    if len(tokens) != 2:
        await trim.finish(TRIM_USAGE)
    start, end = (parse_time_token(t) for t in tokens)
    if start is None or end is None or end <= start:
        await trim.finish(TRIM_USAGE)

    # 被回复的消息必须是视频或视频文件
    rep_con = await plugins.test1.get_reply_content(event.original_message, bot)
    if not rep_con or not isinstance(rep_con, list) or len(rep_con) == 0:
        await trim.finish(NOT_VIDEO_MSG)
    seg = rep_con[0]
    seg_type = seg.get("type", "")
    data = seg.get("data", {}) or {}
    file_ext = ""
    if seg_type == "file":
        file_name = data.get("file_name") or data.get("name") or data.get("file") or "file"
        file_ext = os.path.splitext(str(file_name))[1].lower()
    if not (seg_type == "video" or (seg_type == "file" and file_ext in TRIM_EXTS)):
        await trim.finish(NOT_VIDEO_MSG)

    if _convert_lock.locked():
        await trim.finish(BUSY_MSG)
    async with _convert_lock:
        tag = f"m{getattr(event, 'message_id', int(time.time()))}"
        status, in_path = await localize_video_limited(bot, seg_type, data, tag)
        if status == "too_large":
            await trim.finish("视频太大了，你自己剪去吧！")
        if status != "ok" or not in_path:
            await trim.finish("视频下载失败，链接可能已过期喵")

        info = await probe_media(in_path)
        if not info or not info.get("has_video"):
            await trim.finish(NOT_VIDEO_MSG)
        duration_total = info.get("duration") or 0
        if duration_total and start >= duration_total:
            await trim.finish(f"开头时间超过了视频总时长（{format_seconds(duration_total)}）喵")
        if not mp4_codec_compatible(info):
            await trim.finish("你的视频格式疑似有点小众独特了……")

        # 结束时间超出总时长时截到片尾
        cut_end = min(end, duration_total) if duration_total else end
        out_name = f"{tag}_trim.mp4"
        out_path = await trim_video(in_path, start, cut_end - start, out_name)
        if not out_path:
            await trim.finish("切片失败，可能是关键帧间隔太大或视频损坏喵")
        await trim.finish(Message(f'[CQ:video,file=file:///{escape_cq_value(TEMP_BF + out_name)}]'))
