"""运行状态上报：每隔 REPORT_INTERVAL 秒向在线服务上报一次 bot 运行状态。

上报内容：
    {"status": {"state": "alive", "reason": "", "time_since_last_msg": 0,
                "added_groups": 0, "added_friends": 0}}

    state               alive=正常运行；fucked=QQ 号已下线且未恢复
    reason              fucked 时的原因：kicked_by_tencent / network_problems / unknown
    time_since_last_msg 距上一条消息的毫秒数
    added_groups        当前已加入的群聊数量
    added_friends       当前已添加的好友数量
"""
import asyncio
import logging
import time

import httpx
import nonebot
from nonebot import get_driver, on_message, on_notice
from nonebot.adapters.onebot.v11 import MessageEvent, NoticeEvent
from nonebot.adapters.onebot.v11.exception import ActionFailed
from nonebot.exception import NetworkError

logger = logging.getLogger(__name__)

REPORT_URL = "https://api.wzq02.top/tp-pub-svc/status-report"
REPORT_INTERVAL = 30          # 上报间隔（秒）
API_TIMEOUT = 10              # 查询群/好友/探活的超时（秒）

STATE_ALIVE = "alive"
STATE_FUCKED = "fucked"

_state = STATE_ALIVE          # 当前状态
_reason = ""                  # fucked 时的原因
_ever_connected = False       # 是否连上过 bot，避免启动阶段误报网络异常

_last_msg_at = None           # 最近一条消息的接收时刻（time.monotonic）
_group_count = 0              # 当前群聊数量
_friend_count = 0             # 当前好友数量

_report_task = None           # 保持后台任务引用，避免被垃圾回收

driver = get_driver()


def _pick_bot():
    """取当前已连接的 bot；没有则返回 None。"""
    bots = nonebot.get_bots()
    return next(iter(bots.values()), None)


async def _refresh_state():
    """返回 (state, reason)。处于 fucked 时借一次轻量接口探活，成功即视为已恢复。"""
    global _state, _reason, _ever_connected
    bot = _pick_bot()
    if bot is None:
        # 已判定被踢时保持原因不变，避免断连后把 kicked_by_tencent 覆盖成 network_problems
        if _state == STATE_FUCKED:
            if not _reason:
                _reason = "network_problems"
        elif _ever_connected:
            # 启动阶段还没连上时不算异常；连过之后断开视为网络异常
            _state, _reason = STATE_FUCKED, "network_problems"
        return _state, _reason
    _ever_connected = True
    if _state != STATE_FUCKED:
        return _state, _reason
    try:
        await asyncio.wait_for(bot.call_api("get_login_info"), timeout=API_TIMEOUT)
    except asyncio.TimeoutError:
        _reason = _reason or "network_problems"
        return _state, _reason
    except ActionFailed:
        # 接口有正常返回但失败，说明账号仍未恢复
        _reason = _reason or "unknown"
        return _state, _reason
    except NetworkError:
        _reason = _reason or "network_problems"
        return _state, _reason
    except Exception:
        # 原因不明时保留原有判断，不覆盖已知的下线原因
        _reason = _reason or "unknown"
        return _state, _reason
    _state, _reason = STATE_ALIVE, ""
    logger.info("status_report: QQ 号已恢复在线")
    return _state, _reason


async def _refresh_counts():
    """刷新群聊/好友数量；查询失败则保留上次的统计值。"""
    global _group_count, _friend_count
    bot = _pick_bot()
    if bot is None:
        return
    try:
        groups, friends = await asyncio.gather(
            asyncio.wait_for(bot.call_api("get_group_list"), timeout=API_TIMEOUT),
            asyncio.wait_for(bot.call_api("get_friend_list"), timeout=API_TIMEOUT),
        )
    except Exception as e:
        logger.warning(f"status_report: 查询群/好友列表失败 {type(e).__name__}: {e}")
        return
    _group_count = len(groups)
    _friend_count = len(friends)


async def build_payload() -> dict:
    """组装上报用的状态 JSON。"""
    state, reason = await _refresh_state()
    await _refresh_counts()
    since = 0 if _last_msg_at is None else int((time.monotonic() - _last_msg_at) * 1000)
    return {
        "status": {
            "state": state,
            "reason": reason,
            "time_since_last_msg": since,
            "added_groups": _group_count,
            "added_friends": _friend_count,
        }
    }


async def report_once():
    """立即上报一次状态，失败只记录日志，不抛异常。"""
    payload = await build_payload()
    try:
        # 状态上报是本机自身服务的探活，不走代理，避免代理故障造成误判
        async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
            resp = await client.post(REPORT_URL, json=payload)
        if resp.status_code != 200:
            logger.warning(f"status_report: 上报返回 HTTP {resp.status_code}")
    except Exception as e:
        logger.warning(f"status_report: 上报失败 {type(e).__name__}: {e}")


async def _report_loop():
    while True:
        await asyncio.sleep(REPORT_INTERVAL)
        await report_once()


@driver.on_startup
async def _start_report_loop():
    global _report_task
    _report_task = asyncio.create_task(_report_loop())
    logger.info(f"status_report: 已启动状态上报，间隔 {REPORT_INTERVAL} 秒")


# 记录所有入站消息的接收时刻（priority 尽量小，block=False 不影响其他 matcher）
msg_watch = on_message(priority=1, block=False)


@msg_watch.handle()
async def _mark_message(event: MessageEvent):
    global _last_msg_at
    _last_msg_at = time.monotonic()


# QQ 号被踢下线通知
offline_watch = on_notice(priority=1, block=False)


@offline_watch.handle()
async def _handle_notice(event: NoticeEvent):
    global _state, _reason
    if getattr(event, "notice_type", "") != "bot_offline":
        return
    _state, _reason = STATE_FUCKED, "kicked_by_tencent"
    logger.warning("status_report: 收到 bot_offline 通知，标记为已被踢下线")
