import asyncio
import json
import logging
import math
import os
import re
import uuid

import aiohttp
from PIL import Image, ImageDraw, ImageFont, ImageOps
from nonebot import on_command
from nonebot.adapters.onebot.v11 import Bot, Event, Message, MessageEvent
from nonebot.exception import FinishedException
from nonebot.params import CommandArg

import feature_manager
import img_process
import misc_manager
import path_manager
import plugins.actual_deepseek as ds
import plugins.test1

logger = logging.getLogger(__name__)

API_URL = "https://api.animetrace.com/v1/search"
TEMP_DIR_REL = "images/anime_trace/"
MAX_RESULTS = 10          # 单张图最多展示的角色数
MAX_UPLOAD_SIDE = 2000    # 上传前最长边限制
MAX_UPLOAD_BYTES = 4 * 1024 * 1024

BOX_PINK = (244, 162, 199, 255)
BOX_ORANGE = (240, 160, 30, 255)
WHITE = (255, 255, 255, 255)
LABEL_ALPHA = 235

STATUS_TEXT = {
    17701: "图片太大了，换张小一点的图片试试吧！",
    17702: "识别服务器繁忙，请稍后再试。",
    17704: "识别服务正在维护中，请稍后再试。",
    17705: "图片格式不支持，换个格式试试吧。",
    17706: "识别失败，请重试。",
    17707: "识别服务内部错误，请稍后再试。",
    17708: "图片中的人物太多了，先裁剪一下再试吧！",
    17722: "图片下载失败，请重新发送图片。",
    17728: "今日识别额度已用完，明天再来吧。",
    17731: "使用人数过多，请稍后再试。",
}

INTRO_SYSTEM = "你是一位熟悉 ACGN 作品的助手，擅长用简洁客观的中文介绍角色。"


async def _download(url, path):
    """下载图片到本地（QQ 图片是本地缓存 URL，必须下载后上传）。"""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, img_process.download_img, url, path)


def _prepare_image(source_path, upload_path):
    """修正方向、转 RGB、必要时缩小，并压缩为可上传的 JPEG。"""
    with Image.open(source_path) as im:
        img = ImageOps.exif_transpose(im).convert("RGB")
    width, height = img.size
    scale = min(1.0, MAX_UPLOAD_SIDE / max(width, height))
    if scale < 1.0:
        img = img.resize(
            (max(1, int(width * scale)), max(1, int(height * scale))),
            Image.LANCZOS,
        )
    quality = 92
    img.save(upload_path, "JPEG", quality=quality)
    while os.path.getsize(upload_path) > MAX_UPLOAD_BYTES and quality > 60:
        quality -= 10
        img.save(upload_path, "JPEG", quality=quality)
    return img


async def _request_trace(image_path):
    """调用 AnimeTrace 识别接口，返回 (data, error_message)。"""
    # proxy = misc_manager.misc_data.get("http_proxy", "") or None
    proxy = None
    timeout = aiohttp.ClientTimeout(total=60)
    status = 0
    raw = ""
    try:
        form = aiohttp.FormData()
        with open(image_path, "rb") as fh:
            form.add_field("file", fh, filename="image.jpg", content_type="image/jpeg")
            form.add_field("is_multi", "1")
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(API_URL, data=form, proxy=proxy) as response:
                    status = response.status
                    raw = await response.text()
    except Exception as e:
        logger.error(f"AnimeTrace 请求失败：{e}")
        return None, "识别服务连接失败，请稍后再试。"

    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        logger.error(f"AnimeTrace 返回非 JSON（HTTP {status}）：{raw[:200]}")
        return None, "识别服务返回异常，请稍后再试。"

    code = payload.get("code")
    data = payload.get("data")
    if isinstance(data, list) and data:
        return data, None
    if code in (0, 17720):
        return [], None

    message = STATUS_TEXT.get(code)
    if message is None:
        message = f"识别失败（错误码 {code}），请稍后再试。"
    logger.warning(f"AnimeTrace 错误：HTTP {status} code={code} payload={payload}")
    return None, message


def _pick_results(data):
    """每个检测框只取第一个候选角色，最多 MAX_RESULTS 个。"""
    picked = []
    for item in data:
        if len(picked) >= MAX_RESULTS:
            break
        if not isinstance(item, dict):
            continue
        candidates = item.get("character") or []
        if not isinstance(candidates, list) or not candidates:
            continue
        first = candidates[0]
        if not isinstance(first, dict):
            continue
        name = " ".join(str(first.get("character") or "").split())
        work = " ".join(str(first.get("work") or "").split())
        if not name:
            continue
        box = item.get("box")
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        try:
            box = [float(v) for v in box]
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in box):
            continue
        x1, y1, x2, y2 = box
        if x1 >= x2 or y1 >= y2 or x2 <= 0 or y2 <= 0 or x1 >= 1 or y1 >= 1:
            continue
        picked.append({
            "box": box,
            "not_confident": bool(item.get("not_confident")),
            "character": name,
            "work": work or "未知作品",
        })
    # 按画面从左到右编号，和常见的标注习惯保持一致
    picked.sort(key=lambda r: (round(r["box"][0], 2), round(r["box"][1], 2)))
    return picked


def _text_mask(text, target_height):
    """用 Pillow 内置位图字体生成文字蒙版，再放大到目标高度。

    不依赖系统字体文件：部分环境下 FreeType 加载系统字体可能异常。
    """
    font = ImageFont.load_default()
    bbox = font.getbbox(text)
    text_w, text_h = max(1, bbox[2] - bbox[0]), max(1, bbox[3] - bbox[1])
    mask = Image.new("L", (text_w + 2, text_h + 2), 0)
    ImageDraw.Draw(mask).text((1 - bbox[0], 1 - bbox[1]), text, font=font, fill=255)
    scale = max(1, int(round(target_height / text_h)))
    return mask.resize((mask.width * scale, mask.height * scale), Image.LANCZOS)


def _pixel_box(box, width, height):
    x1, y1, x2, y2 = box
    return (
        max(0, min(width - 1, int(round(x1 * width)))),
        max(0, min(height - 1, int(round(y1 * height)))),
        max(0, min(width - 1, int(round(x2 * width)))),
        max(0, min(height - 1, int(round(y2 * height)))),
    )


def _annotate(img, results, output_path):
    """在图片上画检测框和编号；not_confident 的框使用橙黄色并加问号。"""
    img = img.convert("RGBA")
    width, height = img.size
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    stroke = max(3, min(16, int(round(min(width, height) * 0.01))))
    text_height = max(16, min(72, int(round(min(width, height) * 0.065))))

    for index, item in enumerate(results, 1):
        color = BOX_ORANGE if item["not_confident"] else BOX_PINK
        x1, y1, x2, y2 = _pixel_box(item["box"], width, height)
        if x2 - x1 < 2 or y2 - y1 < 2:
            continue
        draw.rectangle([x1, y1, x2, y2], outline=color, width=stroke)

        text = f"{index}?" if item["not_confident"] else str(index)
        mask = _text_mask(text, text_height)
        pad_x = max(4, int(text_height * 0.28))
        pad_y = max(2, int(text_height * 0.16))
        label_w = mask.width + pad_x * 2
        label_h = mask.height + pad_y * 2
        label_x = min(max(0, x1), max(0, width - label_w))
        label_y = min(max(0, y1), max(0, height - label_h))

        draw.rectangle(
            [label_x, label_y, label_x + label_w, label_y + label_h],
            fill=color[:3] + (LABEL_ALPHA,),
        )
        white = Image.new("RGBA", mask.size, WHITE)
        overlay.paste(white, (label_x + pad_x, label_y + pad_y), mask)

    Image.alpha_composite(img, overlay).convert("RGB").save(output_path, "PNG")


async def _generate_intros(results):
    """单次批量请求 AI，为每个角色生成约 30 字介绍，返回 {编号: 介绍}。"""
    try:
        engine = ds.config["current_engine"]
        models = ds.config[engine].get("models") or []
        if not models:
            return {}
        model_index = ds.chat_model_index(False)
        model = models[min(model_index, len(models) - 1)]

        listing = "\n".join(
            f"{i}. 角色：{r['character']}；作品：{r['work']}"
            for i, r in enumerate(results, 1)
        )
        prompt = (
            "请为下面每个角色各写一句约80个字的中文介绍。要求：客观简洁，不剧透关键剧情，"
            "不要重复角色名和作品名，不要使用列表符号。\n"
            "严格按「编号|介绍」的格式逐行输出，不要输出任何其他内容：\n" + listing
        )
        resp = await ds.client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": INTRO_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            stream=False,
            timeout=60,
        )
        text = resp.choices[0].message.content or ""
    except Exception as e:
        logger.error(f"AnimeTrace 人物介绍生成失败：{e}")
        return {}

    intros = {}
    for line in text.splitlines():
        matched = re.match(r"^\s*(\d+)\s*[|｜]\s*(.+?)\s*$", line)
        if not matched:
            continue
        index = int(matched.group(1))
        if 1 <= index <= len(results):
            intros[index] = matched.group(2)
    return intros


def _build_text(results, intros):
    blocks = []
    for index, item in enumerate(results, 1):
        number = f"{index}?" if item["not_confident"] else str(index)
        lines = [f"【{number}】 {item['character']}（{item['work']}）"]
        intro = intros.get(index)
        if intro:
            lines.append(intro)
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _reply_id(event):
    for seg in event.original_message:
        if seg.type == "reply":
            return seg.data.get("id")
    return event.message_id


async def _extract_image_url(args, event, bot):
    for seg in args:
        if seg.type == "image":
            return seg.data.get("url", "")
    reply_content = await plugins.test1.get_reply_content(event.original_message, bot)
    if reply_content:
        for seg in reply_content:
            if seg.get("type") == "image":
                return seg.get("data", {}).get("url", "")
    return ""


trace = on_command(
    "trace",
    aliases={"animetrace", "识别角色", "角色识别", "她是谁", "他是谁"},
    priority=10,
    block=True,
)


@trace.handle()
async def handle_function(args: Message = CommandArg(), bot: Bot = Bot, event: MessageEvent = Event):
    if not feature_manager.can_use("anitrace", event.get_user_id()):
        raise FinishedException

    img_url = await _extract_image_url(args, event, bot)
    if not img_url:
        await trace.finish("请提供要识别的图片！用法：/trace [图片] 或 [回复图片] /trace")

    temp_dir_abs = path_manager.nb_path() + TEMP_DIR_REL
    os.makedirs(temp_dir_abs, exist_ok=True)
    token = uuid.uuid4().hex
    source_abs = f"{temp_dir_abs}source_{token}.img"
    upload_abs = f"{temp_dir_abs}upload_{token}.jpg"
    marked_abs = f"{temp_dir_abs}marked_{token}.png"
    marked_rel = f"{TEMP_DIR_REL}marked_{token}.png"

    if await _download(img_url, source_abs) != 0:
        await trace.finish("图片下载失败，请重新发送图片后再试。")

    try:
        img = _prepare_image(source_abs, upload_abs)
    except Exception as e:
        logger.error(f"AnimeTrace 图片处理失败：{e}")
        await trace.finish("图片格式不支持，换张图试试吧。")

    data, error = await _request_trace(upload_abs)
    if error:
        await trace.finish(error)
    if not data:
        await trace.finish("没有识别到角色，换张图试试吧！")

    results = _pick_results(data)
    if not results:
        await trace.finish("没有识别到角色，换张图试试吧！")

    intros = {}
    if feature_manager.get("anitrace_charintro"):
        intros = await _generate_intros(results)

    _annotate(img, results, marked_abs)
    for path in (source_abs, upload_abs):
        try:
            os.remove(path)
        except OSError:
            pass
    text = _build_text(results, intros)

    await trace.finish(
        Message(
            f"[CQ:reply,id={_reply_id(event)}]"
            f"[CQ:image,file=file:///{path_manager.bf_path()}{marked_rel}]\n{text}"
        )
    )
