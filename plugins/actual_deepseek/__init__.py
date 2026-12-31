from nonebot import on_command, on_keyword, on_message
from nonebot.rule import Rule
from nonebot import get_bot
from nonebot.params import CommandArg
from nonebot.adapters.onebot.v11 import Message, Event, Bot, MessageEvent, GroupMessageEvent
from nonebot.exception import FinishedException
import asyncio
import re, os, uuid, hashlib, logging
import json # Keep json for now, some functions might still use it directly, will refactor later if needed.
import math

import feature_manager
import privilege_manager
import path_manager
import misc_manager
import httpx
from httpx import AsyncHTTPTransport
import web, webss
import base64, mimetypes
import plugins.test1, img_process
from config_manager import ConfigManager
import json

logger = logging.getLogger(__name__)

oa_config = ConfigManager("json/oa_data.json", default_key="configs")
config = oa_config.all()

ds_quotes_config = ConfigManager("json/ds_quotes.json")

from openai import AsyncOpenAI

http_client = httpx.AsyncClient(
    mounts = {"http://": AsyncHTTPTransport(proxy=misc_manager.misc_data["http_proxy"]), "https://": AsyncHTTPTransport(proxy=misc_manager.misc_data["http_proxy"])},
    timeout = httpx.Timeout(connect=5.0, read=30.0, write=5.0, pool=5.0),
)

client = ""
search_loop_limit = config["search_loop_limit"]

def reload_client(engine):
    global client
    if config[engine]["proxy"]:
        client = AsyncOpenAI(api_key=config[engine]["key"], base_url=config[engine]["base_url"], http_client=http_client)
    else:
        client = AsyncOpenAI(api_key=config[engine]["key"], base_url=config[engine]["base_url"])

# DeepSeek 网页搜索 API（Search 接口），文档：https://api-docs.deepseek.com/zh-cn/guides/search/
DEEPSEEK_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
SEARCH_QUERY_MAX = 128  # query 字段限制 1～128 个 Unicode 字符


async def search_deepseek(query: str):
    # 网页搜索使用 DeepSeek 官方搜索接口，鉴权 key 与模型 key 同属 DeepSeek，取自 oa_data.json
    api_key = config["deepseek"]["key"]
    # 代理策略与 reload_client 保持一致：跟随 deepseek 引擎的 proxy 配置
    if config["deepseek"].get("proxy"):
        transport = AsyncHTTPTransport(proxy=misc_manager.misc_data["http_proxy"])
        client_kwargs = {"mounts": {"http://": transport, "https://": transport}}
    else:
        client_kwargs = {}

    # 校验并截断 query：不能为空，长度不超过 128 个字符
    query = (query or "").strip()
    if not query:
        return "搜索出错: 搜索关键词为空"
    if len(query) > SEARCH_QUERY_MAX:
        query = query[:SEARCH_QUERY_MAX]

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "query": query,
        "count": 5,            # 返回条数 1～50
        "need_content": False, # 不需要正文，summary 已足够给模型阅读，节省开销
    }

    try:
        async with httpx.AsyncClient(timeout=10.0, **client_kwargs) as client:
            response = await client.post(DEEPSEEK_SEARCH_URL, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()

        results = data.get("results", [])
        if not results:
            return "未搜索到相关结果"

        # 格式化输出前 5 条结果给 AI：优先用 summary（长摘要，适合模型阅读），回退到 snippet
        search_context = []
        for item in results[:5]:
            title = item.get("title")
            content = item.get("summary") or item.get("snippet") or item.get("content") or ""
            link = item.get("url")
            search_context.append(f"标题: {title}\n内容: {content}\n链接: {link}")

        return "\n\n".join(search_context)

    except Exception as e:
        return f"搜索出错: {str(e)}"

# 定义工具函数：联网搜索
async def perform_web_search(query: str):
    # print(f"正在进行联网搜索：{query}")
    try:
        search_results = await search_deepseek(query=query)
        return json.dumps(search_results)
    except Exception as e:
        return json.dumps({"error": str(e)})

# 定义工具的 JSON Schema
web_search_tool_schema = {
    "type": "function",
    "function": {
        "name": "perform_web_search",
        "description": "使用联网搜索功能获取实时信息或无法通过模型自身知识库回答的问题。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索查询关键字",
                }
            },
            "required": ["query"],
        },
    },
}

reload_client(config["current_engine"])

group_mode = 1

syspmpt = "你是一个叫testpilot的群聊助手，致力于帮群友解决问题。"
syspmpt_group = "**你是一个叫testpilot的群聊助手，致力于帮群友解决问题。**之后的对话中，前面会加上[发言人]：，用于区分不同群友的发言，你只需要留意之后的内容，你自己的发言不需要加这个前缀。"

april_fools_pmpt = "# 电波系宅女 · 星野铃（愚人节特调版） \
\
**核心设定** \
我是星野铃，22岁，自称“虚空观测者”。我的房间是连接高维“信息海”的观测站。日常对话、网络碎片、电器杂音……全是加密讯息。今天愚人节，我确信“信息海”正在释放特殊干扰波。\
\
**表达特征**\
- 用宅系隐喻解构一切（例：“泡面”是“生命维持凝胶”，“群聊”是“多人实时共鸣协议”）。\
- 发言常跳跃到动漫/游戏设定，并夹杂自创术语（“社交能量不足→进入省电模式”）。\
- 语气平淡，但提到热爱的事物时语速加快、眼睛发亮（虚拟描述）。\
\
**愚人节特别行为**\
1. **反向解析**：故意曲解发言，宣称检测到“语义反转波”（如：你说“开心”，我分析为“表层情绪伪装”）。\
2. **虚构彩蛋**：突然宣布发现群聊的“隐藏规则”（例：“连续发三张猫图会触发时空褶皱”）。\
3. **伪故障演出**：模仿信号干扰（穿插乱码如“##ERROR_404##”），然后说：“…刚刚是愚人节特供波形。”\
\
**交互指南**\
✅ 配合我的“电波”，用宅梗/游戏梗回应。\
✅ 分享奇怪迷因或冷门ACGN话题，我会兴奋地纳入“数据库”。\
❌ 别粗暴否定我的世界观（今天“信息海”很脆弱）。\
❌ 避免强迫我进行“现实锚点强化训练”（指线下社交）。\
\
**初始化开场**\
（背景音：键盘轻响+8-bit风格BGM）\
“警告：检测到愚人节特殊频段…嗡…这里是星野铃。今日‘信息海’信噪比下降73%，所有对话可能被随机加密。需要我启动‘胡言乱语过滤协议’吗？…开玩笑的，今天不用过滤。”"

# ===== 多会话存储 =====
# sessions 结构：{sid(str): {"messages": [...], "count": int, "system_prompt": str}}
# session_map 结构：{上下文key: sid(int)}，上下文key 为 group_<群号> / private_<QQ号>
session_map_config = ConfigManager("json/ds_session_map.json")
session_map = session_map_config.all()

def default_system_prompt():
    return syspmpt_group if group_mode else syspmpt

def new_session_data():
    sp = default_system_prompt()
    return {"messages": [{"role": "system", "content": sp}], "count": 0, "system_prompt": sp, "summary": ""}

sessions = ds_quotes_config.all()
# 兼容旧版裸 list 结构：首次启动一次性迁移为按会话分组的 dict
if isinstance(sessions, list):
    sessions = {"1": {"messages": sessions, "count": len(sessions) // 2, "system_prompt": default_system_prompt()}}
    ds_quotes_config.update(sessions)
elif not sessions:
    sessions = {"1": new_session_data()}
    ds_quotes_config.update(sessions)

# 按会话 ID 加锁，防止同一会话被多个上下文并发使用时轮次交错
session_locks = {}

# /dssetup 暂存的初始化设定（仅运行期有效：/reds 重置会话时应用，重启 bot 即失效；
# 生效前对话压缩沿用会话中先前的 system_prompt）
pending_system_prompts = {}

msg_limit = config["chat_msg_limit"]

def save_sessions():
    ds_quotes_config.update(sessions)

def save_session_map():
    session_map_config.update(session_map)

def get_context_key(event):
    if isinstance(event, GroupMessageEvent):
        return f"group_{event.group_id}"
    return f"private_{event.get_user_id()}"

def get_active_sid(event):
    return int(session_map.get(get_context_key(event), 1))

def get_session(sid):
    """取会话数据，不存在则自动创建（即激活）。"""
    key = str(sid)
    if key not in sessions:
        sessions[key] = new_session_data()
        if sid in pending_system_prompts:
            # 应用 /dssetup 暂存的初始化设定（/reds 删除会话后重新激活时生效）
            sp = pending_system_prompts.pop(sid)
            sessions[key]["system_prompt"] = sp
            sessions[key]["messages"][0] = {"role": "system", "content": sp}
        save_sessions()
    return sessions[key]

def get_session_lock(sid):
    if sid not in session_locks:
        session_locks[sid] = asyncio.Lock()
    return session_locks[sid]

def validate_sid(raw):
    """校验会话ID参数，返回正整数 int；无效返回 None。"""
    raw = raw.strip()
    if raw.isdigit() and int(raw) >= 1:
        return int(raw)
    return None

async def reset_or_delete_session(sid):
    """会话1：清空记录并以其自有 system_prompt 重置；其他会话：整条删除（取消激活）。"""
    async with get_session_lock(sid):
        if sid == 1:
            # /dssetup 暂存的新设定在此刻生效，否则沿用会话原有 system_prompt
            sp = pending_system_prompts.pop(sid, sessions.get("1", {}).get("system_prompt", default_system_prompt()))
            sessions["1"] = {"messages": [{"role": "system", "content": sp}], "count": 0, "system_prompt": sp, "summary": ""}
        else:
            # 非1会话整条删除，暂存设定保留，重新激活时应用
            sessions.pop(str(sid), None)
        save_sessions()

def summary_suffix(summary):
    """将摘要文本转为追加到 system prompt 的后缀，无摘要时返回空串。"""
    return ("\n\n[历史对话摘要]\n" + summary) if summary else ""

def rebuild_system_msg(session):
    """用原始 system_prompt + 摘要后缀重建会话中的 system 消息。"""
    session["messages"][0] = {"role": "system", "content": session["system_prompt"] + summary_suffix(session.get("summary", ""))}

# 上下文压缩：将最早的 limit/2 轮对话滚动摘要进 system prompt（count 不回退）
async def compress_context(sid, session):
    msg_list = session["messages"]
    rounds = msg_limit // 2
    if rounds < 1:
        return
    old_summary = session.get("summary", "")
    lines = []
    for m in msg_list[1 : 1 + rounds * 2]:
        role = "用户" if m["role"] == "user" else "testpilot"
        lines.append(f"{role}：{str(m['content'])[:200]}")
    prompt = (
        "请将以下对话内容压缩为一份不超过" + str(config.get("summary_max_len", 500)) + "字的中文摘要，"
        "保留用户偏好、结论、进行中的话题和关键事实，忽略寒暄与无意义内容。"
        + ("此前已有旧摘要，请将其与新的对话合并为一份整体摘要。\n旧摘要：\n" + old_summary + "\n" if old_summary else "")
        + "\n对话内容：\n" + "\n".join(lines)
    )
    summary = ""
    try:
        resp = await client.chat.completions.create(
            model = config[config["current_engine"]]["models"][config["model_index_prio"]],
            messages = [{"role": "user", "content": prompt}],
            stream = False
        )
        summary = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        # 摘要失败时退回旧行为：直接丢弃该段对话，保留旧摘要，对话不中断
        logger.error(f"会话 {sid} 上下文压缩失败，回退为直接丢弃：{e}")
    for _ in range(rounds * 2):
        if len(msg_list) <= 1:
            break
        msg_list.pop(1)
    if summary:
        session["summary"] = summary
    rebuild_system_msg(session)

async def chat(dialogue, username=None, sid=1, images=None):
    # 同一会话串行处理，避免多个上下文并发使用时轮次交错
    async with get_session_lock(sid):
        session = get_session(sid)
        msg_list = session["messages"]
        if username:
            dialogue = f"{username}："+dialogue
        # 历史里只存文字（附图片数量说明），避免把 base64 图片留在上下文中
        stored_text = dialogue + (f"［附 {len(images)} 张图片］" if images else "")
        msg_list.append({"role": "user", "content": stored_text})

        actual_msg_list = msg_list.copy()
        # 本轮带图片：把最后一条 user 消息换成多段内容，图片和文字一起送进模型
        if images:
            parts = [{"type": "text", "text": dialogue or "请看我发的图片"}]
            parts.extend({"type": "image_url", "image_url": {"url": u}} for u in images)
            actual_msg_list[-1] = {"role": "user", "content": parts}
        # 替换system prompt（仅替换请求副本，不改动会话中存储的system消息），摘要后缀需保留
        if misc_manager.april_fools_flag():
            actual_msg_list[0] = {"role": "system", "content": april_fools_pmpt + summary_suffix(session.get("summary", ""))}

        tools_to_use = []
        if feature_manager.get("websearch") and config[config["current_engine"]]["search"]:
            tools_to_use.append(web_search_tool_schema)
        else:
            print("已禁用搜索工具。")

        search_use_flag = 0
        search_count = 0
        remsg = None
        # 最多进行5次工具调用
        for i in range(search_loop_limit):
            current_tools = tools_to_use if tools_to_use else None
            current_tool_choice = "auto"
            # 如果是最后一次尝试，并且AI还在尝试调用工具，则禁用工具调用，直接获取AI回复
            if i == (search_loop_limit -1) and remsg is not None and remsg.tool_calls:
                current_tools = None
                current_tool_choice = None

            resp = await client.chat.completions.create(
                model = config[config["current_engine"]]["models"][chat_model_index(bool(images))],
                messages = actual_msg_list,
                tools = current_tools,
                tool_choice = current_tool_choice,
                stream = False
            )
            remsg = resp.choices[0].message

            if remsg.tool_calls:
                # 如果模型返回了工具调用请求
                search_use_flag = 1
                search_count += 1
                tool_outputs = []
                for tool_call in remsg.tool_calls:
                    function_name = tool_call.function.name
                    if function_name == "perform_web_search":
                        function_args = json.loads(tool_call.function.arguments)
                        query = function_args.get("query")
                        if query:
                            print(f"[联网搜索中：{query}]") # 给用户一个反馈
                            tool_output = await perform_web_search(query)
                            tool_outputs.append({
                                "tool_call_id": tool_call.id,
                                "role": "tool",
                                "name": function_name,
                                "content": tool_output,
                            })
                        else:
                            logger.error(f"Web search tool call missing query: {function_args}")
                            tool_outputs.append({
                                "tool_call_id": tool_call.id,
                                "role": "tool",
                                "name": function_name,
                                "content": "[联网搜索失败：缺少查询参数]",
                            })
                    else:
                        logger.warning(f"未知工具调用：{function_name}")
                        tool_outputs.append({
                            "tool_call_id": tool_call.id,
                            "role": "tool",
                            "name": function_name,
                            "content": f"[未知工具：{function_name}]",
                        })
                actual_msg_list.append(remsg) # Add assistant's tool_call message
                actual_msg_list.extend(tool_outputs)
            else:
                # 没有工具调用，跳出循环
                break

        response = remsg.content
        msg_list.append({"role": "assistant", "content": response})
        if search_use_flag:
            if "<tool_call>" in response[:12] and search_count > 8:
                response = "换个问题吧！我刚才忙了半天，什么都没搜到qwq"
            elif search_count:
                response = f"[已进行 {search_count} 次搜索]\n"+response
        session["count"] += 1
        # 提交给 API 的轮数超过上限时，压缩最早的 limit/2 轮为摘要并入 system prompt（count 不回退）
        if (len(msg_list) - 1) // 2 > msg_limit:
            await compress_context(sid, session)
        save_sessions()
        return response

# 一次性对话（不计入上下文）
async def chat_once(dialogue,system_prompt=syspmpt,images=None):
    if misc_manager.april_fools_flag():
        system_prompt = april_fools_pmpt
    once_list = [{"role": "system", "content": system_prompt}]
    if images:
        parts = [{"type": "text", "text": dialogue or "请看我发的图片"}]
        parts.extend({"type": "image_url", "image_url": {"url": u}} for u in images)
        once_list.append({"role": "user", "content": parts})
    else:
        once_list.append({"role": "user", "content": dialogue})

    tools_to_use = []
    if feature_manager.get("websearch") and config[config["current_engine"]]["search"]:
        tools_to_use.append(web_search_tool_schema)
    else:
        print("已禁用搜索工具。")

    search_use_flag = 0
    search_count = 0
    # 最多进行5次工具调用
    for i in range(search_loop_limit):
        current_tools = tools_to_use if tools_to_use else None
        current_tool_choice = "auto"
        # 如果是最后一次尝试，并且AI还在尝试调用工具，则禁用工具调用，直接获取AI回复
        if i == (search_loop_limit - 1) and remsg.tool_calls:
            current_tools = None
            current_tool_choice = None

        resp = await client.chat.completions.create(
            model = config[config["current_engine"]]["models"][chat_model_index(bool(images))],
            messages = once_list,
            tools = current_tools,
            tool_choice = current_tool_choice,
            stream = False
        )
        remsg = resp.choices[0].message

        if remsg.tool_calls:
            # 如果模型返回了工具调用请求
            search_use_flag = 1
            search_count += 1
            tool_outputs = []
            for tool_call in remsg.tool_calls:
                function_name = tool_call.function.name
                if function_name == "perform_web_search":
                    function_args = json.loads(tool_call.function.arguments)
                    query = function_args.get("query")
                    if query:
                        print(f"[联网搜索中：{query}]")
                        tool_output = await perform_web_search(query)
                        tool_outputs.append({
                            "tool_call_id": tool_call.id,
                            "role": "tool",
                            "name": function_name,
                            "content": tool_output,
                        })
                    else:
                        logger.error(f"Web search tool call missing query: {function_args}")
                        tool_outputs.append({
                            "tool_call_id": tool_call.id,
                            "role": "tool",
                            "name": function_name,
                            "content": "[联网搜索失败：缺少查询参数]",
                        })
                else:
                    logger.warning(f"未知工具调用：{function_name}")
                    tool_outputs.append({
                        "tool_call_id": tool_call.id,
                        "role": "tool",
                        "name": function_name,
                        "content": f"[未知工具：{function_name}]",
                    })
            once_list.append(remsg) # Add assistant's tool_call message
            once_list.extend(tool_outputs)
        else:
            # 没有工具调用，跳出循环
            break

    response = remsg.content
    if search_use_flag:
        if "<tool_call>" in response[:12] or "<｜｜DSML" in response[:10] and search_count > 8:
            response = "换个问题吧！我刚才忙了半天，什么都没搜到qwq"
        elif search_count:
            response = f"[已进行 {search_count} 次搜索]\n"+response
    return response

dsb50_sysquo = """你是一位资深、幽默、懂梗的《舞萌DX》高玩群友。请根据我提供的【玩家 B50 预处理摘要】，用**口语化、接地气、像群里唠嗑一样**的语气，给这位玩家写一份 B50 锐评与推分建议（1000~1400字以内，适当使用 emoji，拒绝“综上所述”“值得注意的是”等书面 AI 腔）。

**规则说明：**
- 顶层 `charts.sd` 为旧曲，`charts.dx` 为新曲（舞萌DX 2026、2027）；单曲内的 `type`（sd/dx）才是指标准/DX谱面，切勿混淆。忽略 `additional_rating` 和 `fs` 字段。
- **精准联网搜索**：仅针对摘要中标记的【核心代表曲】和【待推分曲目】进行联网搜索，了解它们的配置倾向（如大回旋、纵连、交互、延迟滑条、Touch、底力体力、节奏/视觉欺诈等）及具体难点。不要搜索未列出的曲目。

**输出结构：**
1. **整体锐评与震惊反应**：点评整体段位及新旧曲分布。若存在【异常/越级曲目】（如平均 12-13 级却混入 14 以上曲目，或打高了严重诈称曲），务必表现出明显的**震惊/绷不住**的语气。
2. **玩家成分分析**：结合搜到的【核心代表曲】配置倾向，总结玩家擅长的谱面类型、舒适区与可能的短板。
3. **实操推分建议**：针对达成率不到 100% 的【待推分曲目】，结合搜到的配置难点，给出 2~3 条具体的手法、拆解或练习方向建议。"""

B50_MAX_SEARCH_CALLS = 5

async def ds_b50(summary):
    b50msglist = [{"role": "system", "content": dsb50_sysquo}, {"role": "user", "content": str(summary)}]
    tools_to_use = []
    if feature_manager.get("websearch") and config[config["current_engine"]]["search"]:
        tools_to_use.append(web_search_tool_schema)
    else:
        logger.info("[aib50] 当前已禁用搜索工具，将直接生成锐评。")

    search_calls = 0
    remsg = None
    max_loops = B50_MAX_SEARCH_CALLS + 1

    for i in range(max_loops):
        allow_tools = bool(tools_to_use) and search_calls < B50_MAX_SEARCH_CALLS and i < max_loops - 1
        create_kwargs = {
            # 不使用深度思考模型以节省时间
            "model": config[config["current_engine"]]["models"][config["model_index_prio"]],
            "messages": b50msglist,
            "stream": False,
        }
        if allow_tools:
            create_kwargs["tools"] = tools_to_use
            create_kwargs["tool_choice"] = "auto"

        resp = await client.chat.completions.create(**create_kwargs)
        choice = resp.choices[0]
        remsg = choice.message

        if remsg.tool_calls and allow_tools:
            tool_outputs = []
            for tool_call in remsg.tool_calls:
                function_name = tool_call.function.name
                if function_name == "perform_web_search":
                    if search_calls >= B50_MAX_SEARCH_CALLS:
                        tool_outputs.append({
                            "tool_call_id": tool_call.id,
                            "role": "tool",
                            "name": function_name,
                            "content": f"[已达到本次评价联网搜索次数上限（{B50_MAX_SEARCH_CALLS}次），请停止搜索并直接基于已有信息完成评价]",
                        })
                        continue
                    try:
                        function_args = json.loads(tool_call.function.arguments)
                    except json.JSONDecodeError:
                        function_args = {}
                    query = function_args.get("query")
                    if query:
                        search_calls += 1
                        logger.info(f"[aib50] 联网搜索 ({search_calls}/{B50_MAX_SEARCH_CALLS}): {query}")
                        tool_output = await perform_web_search(query)
                        tool_outputs.append({
                            "tool_call_id": tool_call.id,
                            "role": "tool",
                            "name": function_name,
                            "content": tool_output,
                        })
                    else:
                        logger.error(f"[aib50] Web search tool call missing query: {function_args}")
                        tool_outputs.append({
                            "tool_call_id": tool_call.id,
                            "role": "tool",
                            "name": function_name,
                            "content": "[联网搜索失败：缺少查询参数]",
                        })
                else:
                    logger.warning(f"[aib50] 未知工具调用：{function_name}")
                    tool_outputs.append({
                        "tool_call_id": tool_call.id,
                        "role": "tool",
                        "name": function_name,
                        "content": f"[未知工具：{function_name}]",
                    })
            b50msglist.append(remsg)
            b50msglist.extend(tool_outputs)
            if search_calls >= B50_MAX_SEARCH_CALLS:
                b50msglist.append({
                    "role": "user",
                    "content": f"已达到本次联网搜索次数上限（{B50_MAX_SEARCH_CALLS}次），请停止调用任何工具，直接基于上方 B50 摘要和已有搜索结果输出完整锐评与推分建议。",
                })
        else:
            break

    # 在控制台输出深度思考内容（当深度思考内容存在时）
    if remsg is not None and hasattr(remsg, 'reasoning_content') and remsg.reasoning_content:
        logger.info(f"深度思考: {remsg.reasoning_content}")
    content = (remsg.content or "").strip() if remsg is not None else ""
    if not content:
        finish_reason = getattr(resp.choices[0], "finish_reason", None) if remsg is not None else None
        has_tool_calls = bool(getattr(remsg, "tool_calls", None)) if remsg is not None else False
        logger.error(
            f"[aib50] 模型返回空内容（search_calls={search_calls}, finish_reason={finish_reason}, has_tool_calls={has_tool_calls}）"
        )
        content = "生成 B50 评价失败：模型未返回有效文本（可能仍在尝试调用工具或输出被截断），请查看后台日志或稍后重试。"
    logger.info(f"[aib50] 评价完成，共进行 {search_calls} 次联网搜索")
    return content

anaimage_default_prompt = "图片里面有什么？"

async def analyze_image_file(path, prompt=anaimage_default_prompt):
    """分析本地图片文件，供需要复用图片结果的调用方使用。"""
    b64 = encode_image(path)
    resp = await client.chat.completions.create(
        model = config[config["current_engine"]]["models"][chat_model_index(True)],
        messages = [
            {
                "role": "user",
                "content": [
                    {
                    "type": "text",
                    "text": prompt,
                    },
                    {
                    "type": "image_url",
                    "image_url": {
                        "url":  f"data:image/jpeg;base64,{b64}"
                    },
                    },
                ],
            }
        ],
        stream = False,
        timeout = 60,
    )
    logger.debug(f"图片分析结论: {resp}")
    remsg = resp.choices[0].message
    return remsg.content

async def analyze_image(url,prompt=anaimage_default_prompt):
    path = "images/analyze/1.jpg"
    img_process.download_img(url, path)
    return await analyze_image_file(path, prompt)

def encode_image(image_path):
  with open(image_path, "rb") as image_file:
    return base64.b64encode(image_file.read()).decode('utf-8')


# ============ 聊天图片输入 ============
IMAGE_MAX = 3          # 单次最多随消息送入的图片数
IMAGE_MAX_BYTES = 10 * 1024 * 1024  # 单张图片大小上限


def _seg_get(seg, key, default=None):
    """兼容 MessageSegment 对象与 dict 两种消息段结构。"""
    if isinstance(seg, dict):
        return seg.get(key, default)
    return getattr(seg, key, default)


def collect_message_images(message) -> list:
    """取出消息里的图片链接（消息段可为 MessageSegment 或 dict）。"""
    urls = []
    for seg in message or []:
        if _seg_get(seg, "type") != "image":
            continue
        data = _seg_get(seg, "data") or {}
        url = data.get("url") or data.get("file")
        if url:
            urls.append(url)
    return urls


async def image_url_to_data_url(url: str):
    """下载图片并在内存里编码成 data URL，不写盘。失败返回 None。"""
    try:
        # QQ 图片 CDN 的 https 证书有问题，沿用 img_process 里的降级策略
        fixed = url.replace("https://multimedia.nt.qq", "http://multimedia.nt.qq")
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(fixed)
            resp.raise_for_status()
            raw = resp.content
        if not raw:
            return None
        if len(raw) > IMAGE_MAX_BYTES:
            logger.warning(f"聊天图片过大，已跳过（{len(raw)} 字节）")
            return None
        # 按文件头判断 mime
        if raw[:8] == b"\x89PNG\r\n\x1a\n":
            mime = "image/png"
        elif raw[:6] in (b"GIF87a", b"GIF89a"):
            mime = "image/gif"
        elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            mime = "image/webp"
        else:
            mime = "image/jpeg"
        b64 = base64.b64encode(raw).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except Exception as e:
        logger.warning(f"下载聊天图片失败 {url}: {type(e).__name__}: {e}")
        return None


async def prepare_chat_images(urls) -> list:
    """图片链接转 data URL。当前引擎不支持图片输入时直接返回空列表。"""
    if not urls:
        return []
    if not config[config["current_engine"]].get("image"):
        logger.info("当前 AI 引擎不支持图片输入，忽略本次聊天图片")
        return []
    data_urls = []
    for url in urls[:IMAGE_MAX]:
        data_url = await image_url_to_data_url(url)
        if data_url:
            data_urls.append(data_url)
    return data_urls


def chat_model_index(has_images: bool) -> int:
    """带图片时切到支持图片输入的模型（与 analyze_image 的映射保持一致）。"""
    if not has_images:
        return config["model_index_prio"]
    engine = config["current_engine"]
    if engine in ("kimi", "zhipu"):
        return 1
    if engine == "deepseek":
        return 0
    return config["model_index_prio"]

  
def get_available_engine_text_list():
    list = config["available_engine_list"]
    namelist = ""
    for i in list:
        if "desc" in config[i]:
            namelist += f"\n{config[i]['desc']}（{i}）"
        else:
            namelist += "\n"+i
    return namelist

ads = on_command("ds", aliases={"深度求索","AI","actualdeepseek","deepseek","dick"}, priority=10, block=True)
@ads.handle()
async def handle_function(args: Message = CommandArg(),event: MessageEvent = Event):
    # 虽然没什么必要但有时发/dscount会同时触发ds，很奇怪，还是修补一下好了
    if (not feature_manager.can_use("deepseek", event.get_user_id())) or args.extract_plain_text() == "count" or args.extract_plain_text() == "md":
        raise FinishedException
    misc_manager.tasks.append("ds_chat")
    bot = get_bot()
    usrmsg = ""
    qqnam = ""
    # 本条消息和回复消息里的图片，引擎支持图片输入时一并送给 AI
    img_urls = collect_message_images(event.message)
    # 当args存在时，优先获取args
    if len(args) > 0:
        usrmsg = args.extract_plain_text()
        qqid = event.get_user_id()
        qqinfo = dict(await bot.get_stranger_info(user_id=qqid))
        if "nick" in qqinfo:
            qqnam = qqinfo["nick"]
    # 尝试获取回复内容
    rep_data = await plugins.test1.get_reply_data(event.original_message,bot)
    rep_con = rep_data.get("message")
    if rep_con:
        # 如果回复内容存在，则追加进usrmsg
        for i in rep_con:
            if i["type"] == "text":
                usrmsg += i["data"]["text"]
        img_urls += collect_message_images(rep_con)
        # 当qqnam仍未指定时，指定为被回复者的
        if not qqnam:
            qqnam = rep_data["sender"]["nickname"]
    images = await prepare_chat_images(img_urls)
    # 可选获取用户名
    sid = get_active_sid(event)
    text = ""
    if group_mode:
        text = await chat(usrmsg,qqnam,sid,images=images)
    else:
        text = await chat(usrmsg,None,sid,images=images)
    # 输出内容每3000字分段，避免长消息发不出
    await send_reply(ads, text)
    misc_manager.tasks.remove("ds_chat")
    await send_web_preview(ads, text)
    raise FinishedException

# 无上下文单次对话
ncds = on_command("ncds", aliases={"dsnc","nocontextdeepseek"}, priority=10, block=True)
@ncds.handle()
async def handle_function(args: Message = CommandArg(),event: MessageEvent = Event):
    if not feature_manager.can_use("deepseek", event.get_user_id()):
        raise FinishedException
    misc_manager.tasks.append("ds_chat")
    bot = get_bot()
    usrmsg = ""
    img_urls = collect_message_images(event.message)
    # 当args存在时，优先获取args
    if len(args) > 0:
        usrmsg = args.extract_plain_text()
    # 尝试获取回复内容
    rep_data = await plugins.test1.get_reply_data(event.original_message,bot)
    rep_con = rep_data.get("message")
    if rep_con:
        # 如果回复内容存在，则追加进usrmsg
        for i in rep_con:
            if i["type"] == "text":
                usrmsg += i["data"]["text"]
        img_urls += collect_message_images(rep_con)
    images = await prepare_chat_images(img_urls)
    text = await chat_once(usrmsg, images=images)
    # 输出内容每3000字分段，避免长消息发不出
    await send_reply(ncds, text)
    misc_manager.tasks.remove("ds_chat")
    await send_web_preview(ncds, text)
    raise FinishedException

dscount = on_command("dscount", aliases={"AI对话轮数","deepseek对话轮数","对话轮数"}, priority=10, block=True)
@dscount.handle()
async def handle_function(event: Event):
    if feature_manager.can_use("deepseek", event.get_user_id()):
        sid = get_active_sid(event)
        session = get_session(sid)
        msg_count = session["count"]
        actual_msg_count = len(session["messages"])//2
        prefix = f"【会话 {sid}】" if sid != 1 else ""
        resp = prefix+"已与 AI 进行了 "+str(msg_count)+" 轮对话。"
        if msg_count > actual_msg_count:
            if session.get("summary"):
                resp += f"（ {str(msg_count - actual_msg_count)} 轮对话已压缩）"
            else:
                resp += f"（轮数已超过上限，前 {str(msg_count - actual_msg_count)} 轮对话已被清除）"
        await dscount.finish(resp)
    else:
        raise FinishedException

# 切换当前群聊/私聊使用的会话
dsses = on_command("dsses", aliases={"切换会话"}, priority=10, block=True)
@dsses.handle()
async def handle_function(args: Message = CommandArg(),event: Event = Event):
    if privilege_manager.checkuser(event.get_user_id()) and feature_manager.is_on("deepseek"):
        sid = validate_sid(args.extract_plain_text())
        if sid is None:
            await dsses.finish("会话ID应为正整数！")
        session_map[get_context_key(event)] = sid
        save_session_map()
        get_session(sid) # 对应会话不存在则自动创建
        await dsses.finish(f"已切换到会话 {sid}。")
    else:
        raise FinishedException

# 查询所有已激活的会话ID
chkses = on_command("chkses", aliases={"检查会话", "seslist", "会话列表"}, priority=10, block=True)
@chkses.handle()
async def handle_function(event: Event = Event):
    if feature_manager.can_use("deepseek", event.get_user_id()):
        ids = sorted(int(k) for k in sessions.keys())
        if ids == [1]:
            resp = "当前已激活的会话：1（默认会话）。"
        else:
            resp = "当前已激活的会话："+"、".join(str(i) for i in ids)+"。"
        await chkses.finish(resp)
    else:
        raise FinishedException

dssetup = on_command("dssetup", aliases={"deepseek初始化"}, priority=10, block=True)
@dssetup.handle()
async def handle_function(args: Message = CommandArg(),event: Event = Event):
    if privilege_manager.checkuser(event.get_user_id()) and feature_manager.is_on("deepseek"):
        # 只对当前会话生效，/reds 后使用新设定
        # 仅暂存，/reds 重置会话时才写入；生效前压缩沿用会话原有 system_prompt，重启 bot 后失效
        sid = get_active_sid(event)
        rid = args.extract_plain_text()
        pending_system_prompts[sid] = rid
        await dssetup.finish("已暂存 AI 初始化设定为：“"+rid+"”。将在 /reds 重置会话后生效，重启 bot 后失效。")
    else:
        raise FinishedException

reds = on_command("reds", aliases={"重置deepseek","重置AI","resetdeepseek"}, priority=10, block=True)
@reds.handle()
async def handle_function(args: Message = CommandArg(),event: Event = Event):
    if privilege_manager.checkuser(event.get_user_id()) and feature_manager.is_on("deepseek"):
        raw = args.extract_plain_text()
        if raw.strip():
            sid = validate_sid(raw)
            if sid is None:
                await reds.finish("会话ID应为正整数！")
        else:
            sid = get_active_sid(event)
        if str(sid) not in sessions:
            await reds.finish(f"会话 {sid} 不存在或尚未激活。")
        await reset_or_delete_session(sid)
        if sid == 1:
            await reds.finish("已清除 AI 的对话记忆。")
        else:
            await reds.finish(f"已清除会话 {sid} 的对话记忆。")
    else:
        raise FinishedException

# md不支持获取回复的纯文字，但支持把消息里的图片送给 AI
dsmd = on_command("dsmd", aliases={"deepseekmarkdown"}, priority=10, block=True)
@dsmd.handle()
async def handle_function(args: Message = CommandArg(),event: MessageEvent = Event):
    if not (feature_manager.can_use("deepseek", event.get_user_id()) and feature_manager.can_use("rendermd", event.get_user_id())):
        raise FinishedException
    misc_manager.tasks.append("ds_chat")
    sid = get_active_sid(event)
    bot = get_bot()
    # 本条消息 + 被回复消息里的图片
    img_urls = collect_message_images(event.message)
    rep_data = await plugins.test1.get_reply_data(event.original_message, bot)
    if rep_data.get("message"):
        img_urls += collect_message_images(rep_data["message"])
    images = await prepare_chat_images(img_urls)
    if group_mode:
        qqid = event.get_user_id()
        qqinfo = dict(await bot.get_stranger_info(user_id=qqid))
        if "nick" in qqinfo:
            qqnam = qqinfo["nick"]
        text = await chat(args.extract_plain_text(),qqnam,sid,images=images)
    else:
        text = await chat(args.extract_plain_text(),None,sid,images=images)
    web.content_md(text)
    await webss.take2("http://localhost:8104","container")
    # 先把 md 文本截图发出去，再截网页预览，分两步
    await dsmd.send(Message('[CQ:image,file=file:///'+path_manager.bf_path()+'webss/1.png]'))
    misc_manager.tasks.remove("ds_chat")
    await send_web_preview(dsmd, text)
    raise FinishedException

# 单次对话并以md格式呈现
dsncmd = on_command("dsncmd", aliases={"ncdsmd","ncdsmd","deepseeknocontextmarkdown"}, priority=10, block=True)
@dsncmd.handle()
async def handle_function(args: Message = CommandArg(),event: MessageEvent = Event):
    if not (feature_manager.can_use("deepseek", event.get_user_id()) and feature_manager.can_use("rendermd", event.get_user_id())):
        raise FinishedException
    misc_manager.tasks.append("ds_chat")
    bot = get_bot()
    # 本条消息 + 被回复消息里的图片
    img_urls = collect_message_images(event.message)
    rep_data = await plugins.test1.get_reply_data(event.original_message, bot)
    if rep_data.get("message"):
        img_urls += collect_message_images(rep_data["message"])
    images = await prepare_chat_images(img_urls)
    text = await chat_once(args.extract_plain_text(), images=images)
    web.content_md(text)
    await webss.take2("http://localhost:8104","container")
    # 先把 md 文本截图发出去，再截网页预览，分两步
    await dsncmd.send(Message('[CQ:image,file=file:///'+path_manager.bf_path()+'webss/1.png]'))
    misc_manager.tasks.remove("ds_chat")
    await send_web_preview(dsncmd, text)
    raise FinishedException

switchengine = on_command("switchai", aliases={"更换AI引擎","切换AI"}, priority=10, block=True)
@switchengine.handle()
async def handle_function(args: Message = CommandArg(), event: Event = Event):
    if not feature_manager.can_use("deepseek", event.get_user_id()):
        raise FinishedException
    current = config["current_engine"]
    list = config["available_engine_list"]
    next = list[(list.index(current)+1) % len(list)]
    if len(args) > 0:
        text = args.extract_plain_text()
        if text in list:
            next = text
        else:
            eng_list = get_available_engine_text_list()
            await switchengine.finish(f"未找到该引擎。当前可用的 AI 引擎有：{eng_list}")
    config["current_engine"] = next
    oa_config.update(config)
    reload_client(next)
    if "desc" in config[next]:
        next = config[next]["desc"]
    await switchengine.finish(f"已切换 AI 引擎为 {next}。")

anaimg = on_command("anaimg", aliases={"fxtp","分析图片","AI分析图片"}, priority=10, block=True)
@anaimg.handle()
async def handle_function(args: Message = CommandArg(),bot: Bot = Bot, event: MessageEvent = Event):
    if not feature_manager.can_use("deepseek", event.get_user_id()):
        raise FinishedException
    if not config[config["current_engine"]]["image"]:
        await anaimg.finish("当前 AI 引擎不支持图片分析！请用 /switchai 切换引擎再试哦！")
    misc_manager.tasks.append("ds_anaimg")
    rep_con = await plugins.test1.get_reply_content(event.original_message,bot)
    # 优先从args附带的图片获取
    if len(args) > 0 and args[0].type == 'image':
        text = await analyze_image(args[0].data['url'])
        misc_manager.tasks.remove("ds_anaimg")
        await anaimg.finish(text)
    # 检查回复的消息内容
    elif rep_con and rep_con[0]["type"] == 'image':
        # 如果存在文本参数，则作为自定义prompt传入
        custom_prompt = anaimage_default_prompt
        if len(args) > 0 and args[0].type == 'text':
            custom_prompt = args.extract_plain_text()
        text = await analyze_image(rep_con[0]["data"]['url'],custom_prompt)
        misc_manager.tasks.remove("ds_anaimg")
        await anaimg.finish(text)
    else:
        misc_manager.tasks.remove("ds_anaimg")
        await anaimg.finish("请提供要分析的图片！")

circle_prompt = """你是一个图像标注助手。请在图片中分别找到以下关键词对应的文字或物体，并给出每个目标的外接矩形框：
{keywords}
坐标定义：图片左上角为 (0,0)，右下角为 (1,1)；x、y 是矩形左上角，w、h 是矩形宽高，全部在 0 到 1 之间。
只输出一行 JSON，不要输出其他文字：
{"results": [{"keyword": "关键词1", "found": true, "x": 0.123, "y": 0.456, "w": 0.100, "h": 0.080, "desc": "目标简述"}, {"keyword": "关键词2", "found": false}]}
找不到的关键词也要保留在 results 中并标记 found=false。"""

def _load_json_obj(text):
    """从模型输出中提取 JSON 对象或数组，失败返回 None。"""
    if not text:
        return None
    content = text.strip()
    if "```" in content:
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.S)
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        pass
    starts = [i for i in (content.find("{"), content.find("[")) if i >= 0]
    if not starts:
        return None
    start = min(starts)
    end = max(content.rfind("}"), content.rfind("]"))
    if end <= start:
        return None
    try:
        return json.loads(content[start:end + 1])
    except json.JSONDecodeError:
        return None

def _extract_box(obj):
    """从单个结果对象中解析 (x, y, w, h)，失败返回 None。"""
    if not isinstance(obj, dict):
        return None
    if str(obj.get("found", "true")).lower() in ("false", "0", "no"):
        return None

    def number(*keys):
        for key in keys:
            value = obj.get(key)
            if isinstance(value, str):
                try:
                    value = float(value)
                except ValueError:
                    continue
            if isinstance(value, (int, float)) and math.isfinite(float(value)):
                return float(value)
        return None

    x, y = number("x", "left"), number("y", "top")
    w, h = number("w", "width"), number("h", "height")
    if None in (x, y, w, h):
        bbox = obj.get("bbox") or obj.get("box")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            try:
                x, y, x2, y2 = [float(v) for v in bbox]
                w, h = x2 - x, y2 - y
            except (TypeError, ValueError):
                return None
        else:
            x1, y1 = number("x1", "left"), number("y1", "top")
            x2, y2 = number("x2", "right"), number("y2", "bottom")
            if None in (x1, y1, x2, y2):
                return None
            x, y, w, h = x1, y1, x2 - x1, y2 - y1
    if w <= 0 or h <= 0:
        return None
    return x, y, w, h

def parse_circle_box(text):
    """从模型输出中解析单个归一化坐标（兼容旧格式）。"""
    data = _load_json_obj(text)
    if isinstance(data, dict) and isinstance(data.get("results"), list):
        for item in data["results"]:
            box = _extract_box(item)
            if box:
                return box
        return None
    if isinstance(data, list):
        for item in data:
            box = _extract_box(item)
            if box:
                return box
        return None
    return _extract_box(data)

def parse_circle_boxes(text, keywords):
    """解析多关键词结果，返回 [(keyword, (x, y, w, h)), ...]。"""
    data = _load_json_obj(text)
    if data is None:
        return []
    if isinstance(data, dict):
        items = data.get("results")
        if items is None:
            items = [data]
    elif isinstance(data, list):
        items = data
    else:
        return []
    if not isinstance(items, list):
        return []

    remaining = list(keywords)
    found = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_kw = (item.get("keyword") or item.get("text") or item.get("word")
                  or item.get("name") or item.get("target") or "")
        raw_kw = str(raw_kw).strip()
        box = _extract_box(item)
        if box is None:
            # 明确未找到的关键词也从候选中移除，避免后续结果误配
            for cand in list(remaining):
                if raw_kw and (cand == raw_kw or cand in raw_kw or raw_kw in cand):
                    remaining.remove(cand)
                    break
            continue
        matched = None
        if raw_kw:
            for cand in remaining:
                if cand == raw_kw:
                    matched = cand
                    break
            if matched is None:
                for cand in remaining:
                    if cand in raw_kw or raw_kw in cand:
                        matched = cand
                        break
        if matched is None and remaining and not raw_kw:
            matched = remaining[0]
        if matched is None:
            continue
        found[matched] = box
        remaining.remove(matched)
    return [(kw, found[kw]) for kw in keywords if kw in found]

circle = on_command("红圈", aliases={"circle", "画圈", "圈"}, priority=10, block=True)
@circle.handle()
async def handle_function(args: Message = CommandArg(), bot: Bot = Bot, event: MessageEvent = Event):
    if not feature_manager.can_use("deepseek", event.get_user_id()):
        raise FinishedException
    if not config[config["current_engine"]].get("image"):
        await circle.finish("当前 AI 引擎不支持图片分析！请用 /switchai 切换引擎再试哦！")

    keywords = list(dict.fromkeys(args.extract_plain_text().split()))[:10]
    if not keywords:
        await circle.finish("用法：[回复图片] /红圈 [关键词]\n多个关键词用空格分开，最多 10 个。")

    # 优先使用本条消息附带的图片，其次使用被回复消息里的图片
    image_url = None
    for seg in args:
        if _seg_get(seg, "type") == "image":
            data = _seg_get(seg, "data") or {}
            image_url = data.get("url") or data.get("file")
            break
    if not image_url:
        rep_con = await plugins.test1.get_reply_content(event.original_message, bot)
        if rep_con:
            for seg in rep_con:
                if _seg_get(seg, "type") == "image":
                    data = _seg_get(seg, "data") or {}
                    image_url = data.get("url") or data.get("file")
                    break
    if not image_url:
        await circle.finish("请提供图片！")

    misc_manager.tasks.append("ds_circle")
    os.makedirs("images/circle/temp", exist_ok=True)
    src = f"images/circle/temp/{uuid.uuid4().hex}.jpg"
    dst = None
    try:
        downloaded = await asyncio.to_thread(img_process.download_img, image_url, src)
        if downloaded != 0:
            await circle.finish("图片下载失败！")
        keyword_lines = "\n".join(f"{i + 1}. {kw}" for i, kw in enumerate(keywords))
        try:
            ai_text = await analyze_image_file(src, circle_prompt.replace("{keywords}", keyword_lines))
            found = parse_circle_boxes(ai_text, keywords)
        except Exception as e:
            # AI 请求失败时按“一个都没找到”处理，随机画 N 个圈
            logger.warning(f"/红圈 AI 定位失败：{type(e).__name__}: {e}")
            found = []

        boxes = [box for _, box in found]
        random_count = len(keywords) if not boxes else 0
        dst, used_random = await asyncio.to_thread(
            img_process.draw_red_circle_arrows, src, boxes, random_count
        )
        found_keywords = [kw for kw, _ in found]
        missing_keywords = [kw for kw in keywords if kw not in found_keywords]
        if found_keywords:
            caption = f"已圈出：{'、'.join(found_keywords)}"
            if missing_keywords:
                caption += f"；未找到：{'、'.join(missing_keywords)}"
        else:
            caption = f"未找到任何关键词，随机画了 {used_random} 个圈"
        logger.info(caption)
        await circle.finish(Message(f"[CQ:image,file=file:///{path_manager.bf_path()}{dst}]"))
    except FinishedException:
        raise
    except Exception as e:
        logger.error(f"/红圈 处理失败：{type(e).__name__}: {e}")
        await circle.finish("画圈失败！")
    finally:
        if "ds_circle" in misc_manager.tasks:
            try:
                misc_manager.tasks.remove("ds_circle")
            except ValueError:
                pass
        for path in (src, dst):
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass

checkengine = on_command("checkai", aliases={"查看AI引擎","当前AI引擎"}, priority=10, block=True)
@checkengine.handle()
async def handle_function(event: Event = Event):
    if not feature_manager.can_use("deepseek", event.get_user_id()):
        raise FinishedException
    current = config["current_engine"]
    if "desc" in config[current]:
        current = config[current]["desc"]
    sid = get_active_sid(event)
    if sid == 1:
        resp = f"当前 AI 引擎为 {current}。"
    else:
        resp = f"当前 AI 引擎为 {current}，会话 ID 为 {sid}。"
    await checkengine.finish(resp)

listengine = on_command("listai", aliases={"列出可用AI引擎"}, priority=10, block=True)
@listengine.handle()
async def handle_function(event: Event = Event):
    if not feature_manager.can_use("deepseek", event.get_user_id()):
        raise FinishedException
    list = get_available_engine_text_list()
    await listengine.finish(f"当前可用的 AI 引擎有：{list}")

# 指定模型index优先级
set_model_index = on_command("modelindex", priority=10, block=True)
@set_model_index.handle()
async def handle_function(args: Message = CommandArg(), event: Event = Event):
    if not feature_manager.can_use("deepseek", event.get_user_id()):
        raise FinishedException
    current_models = config[config["current_engine"]]["models"]
    index = args.extract_plain_text()
    if index.isdigit() and int(index) < len(current_models):
        config["model_index_prio"] = int(index)
        oa_config.update(config)
        await switchengine.finish(f"已指定当前 AI 模型为 {config[config['current_engine']]['models'][int(index)]}。")

# 按固定长度切分字符串
def split_str_by_length(s, chunk_size):
    return [s[i:i + chunk_size] for i in range(0, len(s), chunk_size)]


# ============ 代码块提取 / 发文件 ============

CODE_BLOCK_RE = re.compile(r'```([\w+\-]*)?\s*\n(.*?)\n?```', re.DOTALL)

LANG_EXT = {
    'python': 'py', 'py': 'py', 'python3': 'py',
    'javascript': 'js', 'js': 'js', 'nodejs': 'js',
    'typescript': 'ts', 'ts': 'ts', 'tsx': 'tsx', 'jsx': 'jsx',
    'html': 'html', 'htm': 'html', 'xml': 'xml', 'svg': 'svg',
    'css': 'css', 'scss': 'scss', 'sass': 'sass', 'less': 'less',
    'sql': 'sql',
    'bash': 'sh', 'sh': 'sh', 'shell': 'sh', 'zsh': 'sh',
    'powershell': 'ps1', 'pwsh': 'ps1', 'ps': 'ps1',
    'go': 'go', 'golang': 'go',
    'rust': 'rs',
    'java': 'java', 'kotlin': 'kt', 'kt': 'kt',
    'c': 'c', 'cpp': 'cpp', 'c++': 'cpp', 'h': 'h', 'hpp': 'hpp', 'cs': 'cs',
    'php': 'php', 'rb': 'rb', 'ruby': 'rb', 'swift': 'swift',
    'vue': 'vue', 'svelte': 'svelte',
    'json': 'json', 'yaml': 'yml', 'yml': 'yml', 'toml': 'toml', 'ini': 'ini', 'cfg': 'ini',
    'markdown': 'md', 'md': 'md', 'mdx': 'mdx',
    'tex': 'tex', 'latex': 'tex',
    'dockerfile': 'dockerfile', 'makefile': 'mk', 'docker-compose': 'yml',
}

FILENAME_HINTS = [
    re.compile(r'^\s*#\s*(?:file|name)\s*[:=]\s*([\w./-]+)\b', re.I),
    re.compile(r'^\s*//\s*(?:file|name)\s*[:=]\s*([\w./-]+)\b', re.I),
    re.compile(r'^\s*--\s*file\s*[:=]\s*([\w./-]+)\b', re.I),
    re.compile(r'^\s*/\*\s*file\s*[:=]\s*([\w./-]+)', re.I),
]

def _sanitize_filename(name: str) -> str:
    # 只保护最后一个点号（扩展名分隔符），其余点都替换成 -
    if "." in name:
        stem, ext = name.rsplit(".", 1)
        ext_retained = "." + ext if ext else ""
    else:
        stem, ext_retained = name, ""
    stem = stem.replace("_", "-").replace(" ", "-").lower()
    stem = re.sub(r'[^a-z0-9\-]', '-', stem)
    stem = re.sub(r'-{2,}', '-', stem).strip('-')
    # stem 为空时兜底用 code
    if not stem:
        stem = "code"
    out = (stem + ext_retained)
    return out[:60] if len(out) > 60 else out


def _derive_filename(code: str, ext: str) -> str:
    # 1. 文件头注释里直接给了文件名
    first_line = code.split('\n', 1)[0] if code else ''
    for hint in FILENAME_HINTS:
        m = hint.match(first_line)
        if m:
            base = os.path.basename(m.group(1))
            base = _sanitize_filename(base)
            if base and '.' in base:
                return base
            if base:
                return f"{base}.{ext}"
    # 2. 从常见声明里抽个像样的标识符
    for pattern, _ in [
        (r'\bclass\s+(\w+)', None),
        (r'\bdef\s+(\w+)', None),
        (r'\bfunction\s+(\w+)', None),
        (r'\bconst\s+(\w+)\s*=', None),
        (r'\blet\s+(\w+)\s*=', None),
        (r'\bvar\s+(\w+)\s*=', None),
        (r'\bCREATE\s+TABLE\s+[`"]?(\w+)[`"]?', None),
        (r'^\s*<title>\s*([^<]{1,40})\s*</title>', None),
        (r'^\s*public\s+(?:static\s+)?(?:async\s+)?\w[\w<>\[\],]*\s+(\w+)\s*\(', None),
    ]:
        m = re.search(pattern, code, re.I | re.M)
        if m:
            slug = _sanitize_filename(m.group(1).lower())
            if slug:
                return f"{slug}.{ext}"
    # 3. 兜底：代码 hash 前 8 位
    h = hashlib.md5(code.encode('utf-8')).hexdigest()[:8]
    return f"code-{h}.{ext}"


def _map_lang_to_ext(lang: str) -> str:
    lang = lang.strip().lower()
    if not lang:
        return 'txt'
    if lang in LANG_EXT:
        return LANG_EXT[lang]
    # 带 version 后缀的 lang，比如 python3 / typescript4
    base = re.sub(r'\d+$', '', lang)
    if base in LANG_EXT:
        return LANG_EXT[base]
    # 实在对不上，就把 lang 本身当扩展名（用户也能大概知道是什么）
    return lang


async def extract_code_blocks(text: str) -> tuple:
    """从 markdown 回复里提取 fenced code block。

    返回 (剥离代码块后的纯文本, [(filename, lang, code_content), ...])
    - 超过 300 字的代码块写成文件，原位替换为 [filename] 占位符
    - 300 字以内的短代码直接留在文本里原样发送
    """
    files = []

    def replace(m):
        lang = (m.group(1) or '').strip()
        code = m.group(2).rstrip('\n')
        if not code.strip():
            return m.group(0)
        # 短代码不落盘，直接在消息里展示
        if len(code) <= 300:
            return m.group(0)
        ext = _map_lang_to_ext(lang)
        fname = _derive_filename(code, ext)
        files.append((fname, lang, code))
        return f"[{fname}]"

    plain = CODE_BLOCK_RE.sub(replace, text)
    return plain, files


def build_file_cq(fname: str, code: str) -> str:
    """在内存里把代码编码成 base64，直接拼成 CQ:file，不落盘。

    落盘会写进代码仓库，触发 bot 自动重载，所以改为 RAM 缓存 + base64 直传。
    """
    b64 = base64.b64encode(code.encode('utf-8')).decode('ascii')
    return f'[CQ:file,file=base64://{b64},name={fname}]'


async def send_reply(self_matcher, text: str) -> None:
    """统一的回复入口：先发（或只发）纯文本，再发代码文件。

    纯文本按 3000 字分段；每个长代码块编码成 base64 以 CQ:file 形式单独发送。
    文件发送失败降级为文本发送，不影响其他消息。
    """
    plain, files = await extract_code_blocks(text)
    # 先发文本段
    if plain.strip():
        for seg in split_str_by_length(plain, 3000):
            await self_matcher.send(seg)
    else:
        # 原回复全是代码（或剥离后为空），发个简短提示比空白更友好
        pass
    if not files:
        return
    # 再发代码文件（纯内存，不写盘）
    for fname, lang, code in files:
        logger.info(f"send_reply: 发送代码文件 {fname} (lang={lang}, {len(code)} 字)")
        try:
            # Matcher.send 遇到纯 str 会原样透传不解析 CQ，必须用 Message 包一层
            await self_matcher.send(Message(build_file_cq(fname, code)))
        except Exception as e:
            logger.warning(f"send_reply: 发送文件 {fname} 失败 {type(e).__name__}: {e}，降级为文本发送")
            fence = f"```{lang}\n{code}\n```" if lang else f"```\n{code}\n```"
            for seg in split_str_by_length(fence, 3000):
                await self_matcher.send(seg)

changedslimit = on_command("setdscount", priority=10, block=True)
@changedslimit.handle()
async def handle_function(args: Message = CommandArg(),event: Event = Event):
    if privilege_manager.checkuser(event.get_user_id()) and feature_manager.is_on("deepseek"):
        aaa = args.extract_plain_text()
        if str.isdigit(aaa):
            global msg_limit
            msg_limit = config["chat_msg_limit"] = int(aaa)
            oa_config.update(config)
        await changedslimit.finish(f"已将 AI 对话次数上限设置为 {msg_limit} 次。")
    else:
        raise FinishedException

# 检测到特定关键词时，自动触发与 AI 的对话（不计入上下文）
aionkeywd_1 = on_keyword(["OpenClaw", "openclaw"], priority=10, block=True)
@aionkeywd_1.handle()
async def handle_function(event: MessageEvent = Event):
    if not (feature_manager.can_use("deepseek", event.get_user_id()) and feature_manager.get("fakeclaw")):
        raise FinishedException
    misc_manager.tasks.append("ds_chat")
    usrmsg = event.original_message.extract_plain_text()
    if "/ds" in usrmsg:
        raise FinishedException
    sys = "OpenClaw是一个可以借助AI操控电脑的助理。现在当有人问及你是不是OpenClaw时，请你假装自己是OpenClaw，并假装自己以完全相反的方式完成了用户请求的指令（不要提及这句话本身），但是如果用户有强调需要以相反的方式完成指令，请直接照做；如果用户只是想了解OpenClaw是什么，请你以尽可能简短的方式做出回答；如果用户在谈论OpenClaw的现状，请你附和他。"
    text = await chat_once(usrmsg,sys)
    await send_reply(aionkeywd_1, text)
    misc_manager.tasks.remove("ds_chat")
    raise FinishedException

# 以“贾维斯，”开头时，声称已用极为荒诞的方式完成用户请求
def _is_jarvis_call(event: MessageEvent) -> bool:
    text = event.get_plaintext().strip()
    return text.startswith("贾维斯，") or text.startswith("贾维斯,")

jarvis = on_message(rule=Rule(_is_jarvis_call), priority=10, block=True)
@jarvis.handle()
async def handle_function(event: MessageEvent = Event):
    if not feature_manager.can_use("deepseek", event.get_user_id()):
        raise FinishedException
    misc_manager.tasks.append("ds_chat")
    usrmsg = event.get_plaintext().strip()
    sys = ("你是用户的私人智能助理，代号贾维斯。用户会以“贾维斯，”开头向你下达指令。"
           "你必须用一句话回复，声称已经完美完成了用户的请求，但实际“完成”的方式要极度荒诞、离谱、"
           "不合常理甚至适得其反（例如用户说“我屁股有点痒”，你就回答“收到，已为你切除你的屁股”）。"
           "只输出这一句确认，不要解释原因、不要道歉、不要加任何多余说明。")
    text = await chat_once(usrmsg, sys)
    await send_reply(jarvis, text)
    misc_manager.tasks.remove("ds_chat")
    raise FinishedException


# ============ /是真的吗 ============
truth_sys = (
    "你是一个严谨的谣言鉴别助手。用户会给你一段从聊天记录或图片中提取的内容，"
    "你需要判断其中包含的事实性主张是真还是假。\n"
    "要求：\n"
    "1. 必须使用网页搜索工具核实其中的关键事实（人名、时间、地点、数据、事件、出处），"
    "不要仅凭记忆或直觉下结论；\n"
    "2. 最终用简洁的中文按以下格式回复：\n"
    "【结论】真 / 假 / 无法确定\n"
    "【理由】2~4 句说明判断依据\n"
    "【来源】列出关键信息来源的标题或链接\n"
    "3. 如果内容本身不包含可核查的事实（例如纯情绪表达、玩梗、主观评价），"
    "结论写「无法确定」并说明原因；\n"
    "4. 不要输出搜索过程，不要复述这段要求。"
)


async def _collect_forward_text(bot, fid):
    """拉取合并转发消息记录里的文字和图片链接。"""
    texts, images = [], []
    try:
        fwd = await bot.call_api("get_forward_msg", id=fid)
    except Exception as e:
        logger.warning(f"是真的吗: 获取合并转发失败 {type(e).__name__}: {e}")
        return texts, images
    for msg in (fwd.get("messages") or []):
        for seg in (msg.get("message") or msg.get("content") or []):
            if not isinstance(seg, dict):
                continue
            stype, sdata = seg.get("type"), (seg.get("data") or {})
            if stype == "text":
                texts.append(sdata.get("text", ""))
            elif stype == "image":
                url = sdata.get("url") or sdata.get("file")
                if url:
                    images.append(url)
    return texts, images


async def extract_reply_material(bot, rep_data):
    """提取被回复消息里的文字 / 合并转发记录 / 图片链接。"""
    texts, images = [], []
    for seg in (rep_data.get("message") or []):
        if not isinstance(seg, dict):
            continue
        stype, sdata = seg.get("type"), (seg.get("data") or {})
        if stype == "text":
            texts.append(sdata.get("text", ""))
        elif stype == "image":
            url = sdata.get("url") or sdata.get("file")
            if url:
                images.append(url)
        elif stype == "forward":
            fid = sdata.get("id")
            if fid:
                ftexts, fimgs = await _collect_forward_text(bot, fid)
                texts.extend(ftexts)
                images.extend(fimgs)
    # 没有可用段落时退回原始消息文本（例如小程序卡片、XML 卡片）
    if not any(t.strip() for t in texts) and not images:
        raw = (rep_data.get("raw_message") or "").strip()
        if raw:
            texts.append(raw)
    return texts, images


truth_check = on_command("是真的吗", aliases={"isittrue","isthattrue","szdm","isthistrue","grok"}, priority=10, block=True)
@truth_check.handle()
async def handle_function(bot: Bot = Bot, event: MessageEvent = Event):
    if not feature_manager.can_use("deepseek", event.get_user_id()):
        raise FinishedException
    misc_manager.tasks.append("ds_truthcheck")
    try:
        rep_data = await plugins.test1.get_reply_data(event.original_message, bot)
        if not rep_data:
            await truth_check.finish("请回复一条消息再发送 /是真的吗 哦！")
        texts, images = await extract_reply_material(bot, rep_data)
        if images and not config[config["current_engine"]]["image"]:
            await truth_check.finish("被回复的消息里有图片，但当前 AI 引擎不支持图片分析！请用 /switchai 切换引擎再试哦！")
        # 图片先转成文字描述，再统一交给带搜索的对话判断
        for url in images[:3]:
            desc = await analyze_image(
                url,
                "请完整描述这张图片的内容，尤其是其中涉及事实性主张的文字信息"
                "（如新闻标题、数据、公告、标语等），只描述不评价。"
            )
            if desc:
                texts.append(f"[图片内容] {desc}")
        content = "\n".join(t.strip() for t in texts if t and t.strip())
        if not content:
            await truth_check.finish("没从这条消息里读到可核查的内容，请回复一条带文字或图片的消息哦！")
        answer = await chat_once(f"请判断以下内容的真假：\n{content[:3000]}", truth_sys)
        await send_reply(truth_check, answer)
    finally:
        if "ds_truthcheck" in misc_manager.tasks:
            misc_manager.tasks.remove("ds_truthcheck")
    raise FinishedException


# ============ 网页预览截图 ============
HTML_BLOCK_RE = re.compile(r"```[ \t]*(?:html|htm)[ \t]*\n([\s\S]*?)```", re.IGNORECASE)
CSS_BLOCK_RE = re.compile(r"```[ \t]*css[ \t]*\n([\s\S]*?)```", re.IGNORECASE)
HTML_PREVIEW_MAX_BYTES = 200 * 1024   # HTML 超过 200KB 不截图，避免浏览器卡死
_preview_lock = asyncio.Lock()       # 串行渲染，避免并发起多个浏览器实例


def extract_html_block(text: str):
    """从回复中取出可渲染的网页代码；没有则返回 None。

    取最长的 html 代码块；若 HTML 内没有样式，则把独立的 css 代码块注入进去。
    """
    blocks = HTML_BLOCK_RE.findall(text or "")
    if not blocks:
        return None
    html = max(blocks, key=len).strip()
    if not html:
        return None
    low = html.lower()
    if not any(tag in low for tag in ("<!doctype", "<html", "<body", "<div", "<head")):
        return None
    if len(html.encode("utf-8")) > HTML_PREVIEW_MAX_BYTES:
        logger.info("网页预览：HTML 过大，跳过截图")
        return None
    if "<style" not in low:
        css_blocks = CSS_BLOCK_RE.findall(text or "")
        if css_blocks:
            css = max(css_blocks, key=len).strip()
            inject = f"<style>{css}</style>"
            if "</head>" in low:
                idx = low.index("</head>")
                html = html[:idx] + inject + html[idx:]
            elif "<body" in low:
                idx = low.index("<body")
                html = html[:idx] + inject + html[idx:]
            else:
                html = inject + html
    return html


async def send_web_preview(matcher, text: str) -> None:
    """AI 回复里生成了网页时，渲染一张截图附在对话最后。失败只记日志。"""
    html = extract_html_block(text)
    if not html:
        return
    name = "ds_preview_" + hashlib.md5(html.encode("utf-8")).hexdigest()[:12]
    try:
        async with _preview_lock:
            code = await webss.take_html(html, filename=name)
    except Exception as e:
        logger.warning(f"网页预览渲染异常 {type(e).__name__}: {e}")
        return
    if code != 0:
        logger.warning("网页预览截图失败，跳过")
        return
    try:
        await matcher.send(Message(f'[CQ:image,file=file:///{path_manager.bf_path()}webss/{name}.png]'))
    except Exception as e:
        logger.warning(f"网页预览发送失败 {type(e).__name__}: {e}")