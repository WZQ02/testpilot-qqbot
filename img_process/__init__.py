import requests
from bs4 import BeautifulSoup
from io import BytesIO

from PIL import Image, ImageDraw
import json
import os
import math
import random
import uuid
import feature_manager
import path_manager
import misc_manager
import asyncio
import bridge

from pixivpy3 import AppPixivAPI

import logging
from config_manager import ConfigManager

logger = logging.getLogger(__name__)

tokens_config = ConfigManager("json/tokens.json")
pix_rt = tokens_config.get("pixiv_refresh_token")

def download_img(url,path):
    try:
        resp = requests.get(url.replace("https://multimedia.nt.qq","http://multimedia.nt.qq"))
        resp.raise_for_status()  # Raise an exception for HTTP errors (4xx or 5xx)
        with open(path,"wb") as f:
            f.write(resp.content)
        logger.info(f"下载图片 {url} 到 {path}。")
        return 0
    except requests.exceptions.RequestException as e:
        logger.error(f"从 {url} 下载图片出错: {e}")
        return 1
    except IOError as e:
        logger.error(f"写入图片到 {path} 出错: {e}")
        return 1

# 踩踩背


async def ccb_image(url):
    wpath = "images/img_ccb/"
    # Download the image to be processed
    temp_bcb_path = wpath + "temp/bcb.jpg"
    download_img(url, temp_bcb_path)

    # Load images
    bg = Image.open(wpath + "ccb_bg.png")
    bcb = Image.open(temp_bcb_path).resize((540, 240))
    ccb_overlay = Image.open(wpath + "ccb.png").resize((int(656 * .7), int(762 * .7)))

    # Create a blank image with the same size as the background
    # Convert all images to RGBA to handle transparency correctly
    bg = bg.convert("RGBA")
    bcb = bcb.convert("RGBA")
    ccb_overlay = ccb_overlay.convert("RGBA")

    # Paste the background
    composed_image = Image.new("RGBA", bg.size)
    composed_image.paste(bg, (0, 0), bg)

    # Paste the 'bcb' image (being trampled) at the bottom
    # The original tkinter code had it at (270, 540) centered, which means top-left is (270-540/2, 540-240/2) = (0, 420)
    composed_image.paste(bcb, (0, bg.height - bcb.height), bcb)

    # Paste the 'ccb' image (elephant) at (334, 280) centered
    # This means top-left is (334 - ccb_overlay.width/2, 280 - ccb_overlay.height/2)
    ccb_x = 334 - ccb_overlay.width // 2
    ccb_y = 280 - ccb_overlay.height // 2
    composed_image.paste(ccb_overlay, (ccb_x, ccb_y), ccb_overlay)

    result_path = path_manager.nb_path() + "images/img_ccb/temp/result.png"
    composed_image.save(result_path, "PNG")

    return result_path

def getrandomxkcdlink(num):
    url = "https://c.xkcd.com/random/comic/"
    if num:
        url = "https://xkcd.com/"+str(num)
    try:
        res = requests.get(url)
        res.raise_for_status()
        con = res.text
        soup = BeautifulSoup(con, "lxml")
        imgur = ""
        title = ""
        id = 0
        for i in soup.find_all("div"):
            if i.get("id") == "comic":
                imgur = i.find_all("img")[0].get("src")
                title = i.find_all("img")[0].get("title")
        for i in soup.find_all("meta"):
            if i.get("property") == "og:url":
                id = i.get("content").split("/")[-2]
        logger.info(f"xkcd 漫画: {id} - {title}")
        return {"url":imgur,"id":id,"title":title}
    except requests.exceptions.RequestException as e:
        logger.error(f"从 {url} 获取漫画失败: {e}")
        return None
        
def getpixivimg(pid):
    papi = AppPixivAPI()
    papi.requests.proxies = {
        "http": misc_manager.misc_data["http_proxy"],
        "https": misc_manager.misc_data["http_proxy"]
    }
    try:
        papi.auth(refresh_token=pix_rt)
        detail = papi.illust_detail(pid)
        # 没有获取到图片
        if detail.illust == None:
            logger.warning(f"无法获取 Pixiv 图片信息 {pid}: {detail}")
            return 1
        # r18
        if detail.illust.sanity_level > 5 and not feature_manager.get("pixiv-r18"):
            logger.info(f"Blocked R18 Pixiv illustration for PID {pid}.")
            return 2
        url = detail.illust.image_urls.large
        if detail.illust.meta_single_page != None and detail.illust.meta_single_page.original_image_url != None:
            url = detail.illust.meta_single_page.original_image_url
        # fmt = str.split(url,".")[-1]
        fnm = str.split(url,"/")[-1]
        papi.download(url, path="images/pix/temp/", fname=fnm)
        path = "images/pix/temp/"+fnm
        logger.info(f"获取到 Pixiv 图片 {pid}.")
        return path
    except Exception as e:
        logger.error(f"无法获取 Pixiv 图片 {pid}: {e}")
        return 1

# ===== 红圈与箭头标注 =====
CIRCLE_RED = (230, 0, 0, 255)

def _normalize_box(box, width, height):
    """把 (x, y, w, h) 统一为像素框，兼容归一化、百分比和像素三种坐标。"""
    try:
        x, y, w, h = [float(v) for v in box]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x, y, w, h)):
        return None

    maxv = max(abs(x), abs(y), abs(w), abs(h))
    if maxv <= 1.0:
        pass
    elif (maxv <= 100 and width > 200 and height > 200
          and x + w <= 100.5 and y + h <= 100.5):
        x, y, w, h = x / 100, y / 100, w / 100, h / 100
    else:
        x, y, w, h = x / width, y / height, w / width, h / height

    x = max(0.0, min(x, 1.0))
    y = max(0.0, min(y, 1.0))
    w = min(w, 1.0 - x)
    h = min(h, 1.0 - y)
    if w <= 0.002 or h <= 0.002:
        return None
    return x * width, y * height, (x + w) * width, (y + h) * height

def _arrow_direction(cx, cy, width, height):
    """选择一条可用空间最大的方向，略微偏好向上，贴近常见标注习惯。"""
    best = (1.0, 0.0)
    best_score = -1.0
    for dx, dy in ((-1, -1), (1, -1), (-1, 1), (1, 1),
                   (-1, 0), (1, 0), (0, -1), (0, 1)):
        norm = math.hypot(dx, dy)
        ux, uy = dx / norm, dy / norm
        dists = []
        if ux > 0:
            dists.append((width - cx) / ux)
        elif ux < 0:
            dists.append(cx / -ux)
        if uy > 0:
            dists.append((height - cy) / uy)
        elif uy < 0:
            dists.append(cy / -uy)
        score = min(dists) * (1.15 if uy < 0 else 1.0)
        if score > best_score:
            best_score, best = score, (ux, uy)
    return best

def draw_red_circle_arrow(image_path, box=None, output_path=None):
    """在图片上画一个红圈和一个指向圈内目标的红箭头。

    box: (x, y, w, h)，支持归一化/百分比/像素坐标；None 或无效时随机选位置。
    返回 (输出图片路径, 是否为随机位置)。
    """
    img = Image.open(image_path).convert("RGBA")
    width, height = img.size
    pixel_box = _normalize_box(box, width, height) if box else None
    random_mode = pixel_box is None

    if random_mode:
        short = min(width, height)
        rx = random.uniform(0.09, 0.16) * short
        ry = random.uniform(0.08, 0.15) * short
        cx = random.uniform(rx + 4, width - rx - 4) if width - rx - 4 > rx + 4 else width / 2
        cy = random.uniform(ry + 4, height - ry - 4) if height - ry - 4 > ry + 4 else height / 2
    else:
        x1, y1, x2, y2 = pixel_box
        pad = max(6, int(min(width, height) * 0.02))
        x1, y1, x2, y2 = x1 - pad, y1 - pad, x2 + pad, y2 + pad
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        rx, ry = max(10.0, (x2 - x1) / 2), max(10.0, (y2 - y1) / 2)

    # 保证椭圆完整落在画面内
    rx = max(6.0, min(rx, width * 0.48))
    ry = max(6.0, min(ry, height * 0.48))
    cx = min(max(cx, rx + 2), width - rx - 2)
    cy = min(max(cy, ry + 2), height - ry - 2)

    stroke = max(3, min(20, int(round(min(width, height) * 0.012))))
    draw = ImageDraw.Draw(img)
    draw.ellipse([cx - rx, cy - ry, cx + rx, cy + ry],
                 outline=CIRCLE_RED, width=stroke)

    # 箭头从圈外指向圈心
    ux, uy = _arrow_direction(cx, cy, width, height)
    dists = []
    if ux > 0:
        dists.append((width - cx - stroke) / ux)
    elif ux < 0:
        dists.append((cx - stroke) / -ux)
    if uy > 0:
        dists.append((height - cy - stroke) / uy)
    elif uy < 0:
        dists.append((cy - stroke) / -uy)
    clearance = max(0.0, min(dists)) if dists else 0.0
    if clearance > stroke * 2:
        length = min(max(rx, ry) * 2.6 + stroke * 2, clearance)
        start = (cx + ux * length, cy + uy * length)
        # 箭头尖端停在椭圆边缘附近，避免遮住圈内目标
        denom = math.hypot(ux / rx, uy / ry)
        edge_dist = 1 / denom if denom else max(rx, ry)
        tip_dist = min(edge_dist * 0.95, length * 0.9)
        tip = (cx + ux * tip_dist, cy + uy * tip_dist)
        head_len = max(stroke * 6.0, min(width, height) * 0.045)
        head_len = min(head_len, max(stroke * 2, (length - tip_dist) * 0.8))
        head_w = head_len * 0.85
        # 底边朝向箭头尾部，尖端朝向圈内
        base = (tip[0] + ux * head_len, tip[1] + uy * head_len)
        draw.line([start, base], fill=CIRCLE_RED,
                  width=max(2, int(round(stroke * 1.5))))
        px, py = -uy, ux
        draw.polygon([
            tip,
            (base[0] + px * head_w / 2, base[1] + py * head_w / 2),
            (base[0] - px * head_w / 2, base[1] - py * head_w / 2),
        ], fill=CIRCLE_RED)

    if output_path is None:
        os.makedirs("images/circle/temp", exist_ok=True)
        output_path = f"images/circle/temp/{uuid.uuid4().hex}.png"
    img.convert("RGB").save(output_path, "PNG")
    return output_path, random_mode

def _random_pixel_box(width, height, existing):
    """随机生成一个与已有圈尽量不重叠的像素框，返回 (box, (cx, cy, rx, ry))。"""
    short = min(width, height)
    last = None
    for _ in range(40):
        rx = random.uniform(0.09, 0.16) * short
        ry = random.uniform(0.08, 0.15) * short
        if width - 2 * rx - 4 <= 0 or height - 2 * ry - 4 <= 0:
            continue
        cx = random.uniform(rx + 4, width - rx - 4)
        cy = random.uniform(ry + 4, height - ry - 4)
        last = ((cx - rx, cy - ry, cx + rx, cy + ry), (cx, cy, rx, ry))
        if all(math.hypot(cx - ox, cy - oy) >= max(rx, ry) + max(orx, ory)
               for ox, oy, orx, ory in existing):
            return last
    if last:
        return last
    rx, ry = short * 0.12, short * 0.10
    return ((width / 2 - rx, height / 2 - ry, width / 2 + rx, height / 2 + ry),
            (width / 2, height / 2, rx, ry))

def _circle_geometry(pixel_box, width, height):
    x1, y1, x2, y2 = pixel_box
    pad = max(6, int(min(width, height) * 0.02))
    x1, y1, x2, y2 = x1 - pad, y1 - pad, x2 + pad, y2 + pad
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    rx, ry = max(10.0, (x2 - x1) / 2), max(10.0, (y2 - y1) / 2)

    # 保证椭圆完整落在画面内
    rx = max(6.0, min(rx, width * 0.48))
    ry = max(6.0, min(ry, height * 0.48))
    cx = min(max(cx, rx + 2), width - rx - 2)
    cy = min(max(cy, ry + 2), height - ry - 2)
    return cx, cy, rx, ry

def _clearance(ux, uy, cx, cy, width, height, stroke):
    dists = []
    if ux > 0:
        dists.append((width - cx - stroke) / ux)
    elif ux < 0:
        dists.append((cx - stroke) / -ux)
    if uy > 0:
        dists.append((height - cy - stroke) / uy)
    elif uy < 0:
        dists.append((cy - stroke) / -uy)
    return max(0.0, min(dists)) if dists else 0.0

def _ray_circle_hit(cx, cy, ux, uy, ox, oy, radius):
    """射线从圈心向外，返回与障碍圆的最近交点距离；不相交或圆心在障碍内返回 None。"""
    dx, dy = cx - ox, cy - oy
    c = dx * dx + dy * dy - radius * radius
    if c < 0:
        return None
    b = dx * ux + dy * uy
    disc = b * b - c
    if disc < 0:
        return None
    t = -b - math.sqrt(disc)
    return t if t > 1 else None

def _arrow_span(rx, ry, stroke):
    """箭头（含尾部线段）的期望长度。"""
    return max(rx, ry) * 2.6 + stroke * 2

def _choose_arrow_direction(cx, cy, width, height, rx, ry, stroke, used_angles, obstacles):
    """优先从圈所在的一侧进入，避开其他圈，并尽量与已有箭头保持角度差。

    返回 (ux, uy, angle, free_len)，free_len 是该方向到边界或最近障碍圈的可用长度。
    """
    preferred = math.atan2(cy - height / 2, cx - width / 2)
    offsets = [0, 0.35, -0.35, 0.7, -0.7, 1.05, -1.05, 1.4, -1.4,
               1.75, -1.75, 2.1, -2.1, 2.45, -2.45, 2.8, -2.8, math.pi]
    candidates = []
    for off in offsets:
        angle = preferred + off
        ux, uy = math.cos(angle), math.sin(angle)
        clearance = _clearance(ux, uy, cx, cy, width, height, stroke)
        # 箭头不能穿过其他圈：可用长度取到最近障碍圈的距离
        free_len = clearance
        for ox, oy, orx, ory in obstacles:
            hit = _ray_circle_hit(cx, cy, ux, uy, ox, oy, max(orx, ory) + stroke)
            if hit is not None and hit < free_len:
                free_len = hit
        min_diff = min(
            (abs((angle - used + math.pi) % (2 * math.pi) - math.pi)
             for used in used_angles),
            default=math.pi,
        )
        candidates.append((free_len, abs(off), clearance, min_diff, angle, ux, uy))

    if not candidates:
        ux, uy = _arrow_direction(cx, cy, width, height)
        return ux, uy, math.atan2(uy, ux), max(rx, ry) * 2.0

    # 先保证箭头长度够用（不穿过其他圈），再保证与其他箭头方向不同
    need = max(rx, ry) * 1.6 + stroke * 2
    usable = [c for c in candidates if c[0] >= need]
    if not usable:
        longest = max(c[0] for c in candidates)
        usable = [c for c in candidates if c[0] >= longest - 1e-6]
    distinct = [c for c in usable if c[3] >= math.radians(40)]
    pool = distinct or usable
    # 离首选角度越近越好；同等条件下可用长度越大越好
    pool.sort(key=lambda c: (c[1], -c[0]))
    free_len, _, _, _, angle, ux, uy = pool[0]
    return ux, uy, angle, free_len

def _draw_circle_and_arrow(draw, width, height, geometry, stroke, direction, free_len=None):
    cx, cy, rx, ry = geometry
    draw.ellipse([cx - rx, cy - ry, cx + rx, cy + ry],
                 outline=CIRCLE_RED, width=stroke)

    # 箭头从圈外指向圈心
    ux, uy = direction
    dists = []
    if ux > 0:
        dists.append((width - cx - stroke) / ux)
    elif ux < 0:
        dists.append((cx - stroke) / -ux)
    if uy > 0:
        dists.append((height - cy - stroke) / uy)
    elif uy < 0:
        dists.append((cy - stroke) / -uy)
    clearance = max(0.0, min(dists)) if dists else 0.0
    if free_len is not None:
        clearance = min(clearance, max(0.0, free_len - stroke * 1.5))
    if clearance > stroke * 2:
        # 箭头尖端停在椭圆边缘附近，避免遮住圈内目标
        denom = math.hypot(ux / rx, uy / ry)
        edge_dist = 1 / denom if denom else max(rx, ry)
        tip_dist = min(edge_dist * 0.95, clearance * 0.9)
        head_len = max(stroke * 6.0, min(width, height) * 0.045)
        head_len = min(head_len, max(stroke * 2, clearance - tip_dist))
        if clearance - tip_dist < stroke * 2:
            # 可用长度不足，只画圈不画箭头
            return
        length = min(max(rx, ry) * 2.6 + stroke * 2, clearance)
        start = (cx + ux * length, cy + uy * length)
        tip = (cx + ux * tip_dist, cy + uy * tip_dist)
        head_w = head_len * 0.85
        # 底边朝向箭头尾部，尖端朝向圈内
        base = (tip[0] + ux * head_len, tip[1] + uy * head_len)
        draw.line([start, base], fill=CIRCLE_RED,
                  width=max(2, int(round(stroke * 1.5))))
        px, py = -uy, ux
        draw.polygon([
            tip,
            (base[0] + px * head_w / 2, base[1] + py * head_w / 2),
            (base[0] - px * head_w / 2, base[1] - py * head_w / 2),
        ], fill=CIRCLE_RED)

def draw_red_circle_arrows(image_path, boxes=None, random_count=0, output_path=None):
    """在一张图上画多个红圈和箭头。

    boxes: list[(x, y, w, h)]，支持归一化/百分比/像素坐标，无效项会被忽略。
    random_count: 没有任何有效坐标时随机绘制的圈数；为 0 时按 boxes 数量兜底。
    返回 (输出图片路径, 随机绘制的圈数)。
    """
    img = Image.open(image_path).convert("RGBA")
    width, height = img.size
    pixel_boxes = []
    for box in boxes or []:
        pixel_box = _normalize_box(box, width, height)
        if pixel_box:
            pixel_boxes.append(pixel_box)

    used_random = 0
    if not pixel_boxes:
        count = random_count if random_count > 0 else len(boxes or [])
        existing = []
        for _ in range(max(0, count)):
            pixel_box, meta = _random_pixel_box(width, height, existing)
            existing.append(meta)
            pixel_boxes.append(pixel_box)
            used_random += 1

    stroke = max(3, min(20, int(round(min(width, height) * 0.012))))
    draw = ImageDraw.Draw(img)
    geometries = [_circle_geometry(pixel_box, width, height) for pixel_box in pixel_boxes]
    used_angles = []
    for index, (cx, cy, rx, ry) in enumerate(geometries):
        obstacles = [g for j, g in enumerate(geometries) if j != index]
        ux, uy, angle, free_len = _choose_arrow_direction(
            cx, cy, width, height, rx, ry, stroke, used_angles, obstacles
        )
        used_angles.append(angle)
        _draw_circle_and_arrow(draw, width, height, (cx, cy, rx, ry), stroke,
                               (ux, uy), free_len)

    if output_path is None:
        os.makedirs("images/circle/temp", exist_ok=True)
        output_path = f"images/circle/temp/{uuid.uuid4().hex}.png"
    img.convert("RGB").save(output_path, "PNG")
    return output_path, used_random

# 图片放大（调用realesrgan）
async def img4x():
    if path_manager.pat_list["sys_env"] == "win":
        proc = await asyncio.create_subprocess_exec("W:/soft/av_tools/realesrgan-ncnn-vulkan-20220424-windows/realesrgan-ncnn-vulkan.exe", "-i", path_manager.nb_path()+"images/upscale/source.jpg", "-o", path_manager.nb_path()+"images/upscale/result.png")
        await proc.wait()
    else:
        bridge.upscale_image()
    return