from abc import ABC, abstractmethod
from collections.abc import Mapping
from logging import Logger
from typing import Any, AsyncGenerator

from atribot.core.service_container import container
from atribot.LLMchat.model_api.llm_types import ChatCompletion, ChatCompletionChunk


def strip_unsupported_message_names(messages: list | None) -> list | None:
    """移除消息顶层的 ``name`` 字段

    Google Gemini 的原生 contents 只有 user/model 两种角色，不存在"具名参与者"。
    OpenAI 兼容层遇到 ``messages[i].name`` 会直接返回 400:
        {"message": "messages[76].name: google cannot preserve named
                     conversation participants"}
    OpenAI 规范中工具消息的 ``name`` 本就是可选的，结果匹配依赖 ``tool_call_id``，
    因此直接丢弃即可；其余字段（tool_calls、tool_call_id、reasoning_content 等）原样保留。

    Args:
        messages (list | None): OpenAI 格式的消息列表

    Returns:
        list | None: 去掉 ``name`` 后的消息列表；无需修改时返回原对象
    """
    if not isinstance(messages, list):
        return messages

    changed = False
    result = []
    for msg in messages:
        if isinstance(msg, dict) and "name" in msg:
            msg = {k: v for k, v in msg.items() if k != "name"}
            changed = True
        result.append(msg)
    return result if changed else messages


def _tool_call_id_from_function_call(tool_call: dict) -> str:
    """从工具名推导 tool_call id（在列表内去重）"""
    function = tool_call.get("function")
    if isinstance(function, dict) and function.get("name"):
        return f"call_{function['name']}"
    return ""


def normalize_tool_calls(tool_calls: list | None) -> list | None:
    """补齐 tool_calls 的必填字段 id / type

    部分供应商（如 STEP）在流式分片里会把 ``id``、``type`` 重复下发为空字符串，
    聚合后就会产出 ``{"id": "", "type": ""}``。而 OpenAI 规范要求
    ``tool_calls[i].id`` 非空、``tool_calls[i].type`` 必须为 ``"function"``，
    缺失会被上游直接拒绝:
        STEP:     {"message": "tool_calls.id and tool_calls.type are required"}
        DeepSeek: {"message": "... unknown variant ``, expected `function` ..."}
    因此这里统一补齐，保证任何供应商产出的历史都能回放。

    Args:
        tool_calls (list | None): tool_calls 列表

    Returns:
        list | None: 已补齐 id/type 的列表；无需修改时返回原对象
    """
    if not isinstance(tool_calls, list):
        return tool_calls

    result = []
    changed = False
    used_ids: set[str] = set()
    for index, tool_call in enumerate(tool_calls):
        if not isinstance(tool_call, dict):
            result.append(tool_call)
            continue

        original = tool_call
        if not tool_call.get("type"):
            tool_call = {**tool_call, "type": "function"}
        if not tool_call.get("id"):
            # 用工具名生成稳定 id，避免每轮变化导致历史无法复用
            base = _tool_call_id_from_function_call(tool_call) or "call_tool"
            fallback = base
            suffix = 0
            while fallback in used_ids:
                suffix += 1
                fallback = f"{base}_{suffix}"
            tool_call = {**tool_call, "id": fallback}

        if tool_call is not original:
            changed = True
        used_ids.add(tool_call.get("id", ""))
        result.append(tool_call)

    return result if changed else tool_calls


def repair_tool_call_history(messages: list | None) -> list | None:
    """补齐 assistant 侧 tool_calls 的 id/type，并修复 tool 消息的 tool_call_id

    上游在流式分片里把 ``id``/``type`` 清空后，assistant 侧的 id 会被补齐成
    ``call_<tool_name>``，但对应 tool 消息的 ``tool_call_id`` 仍然是空串，
    两边就对不上了。这里按出现顺序把同名的 tool 消息重新连接到对应的 tool_call。

    Args:
        messages (list | None): OpenAI 格式的消息列表

    Returns:
        list | None: 修复后的消息列表；无需修改时返回原对象
    """
    if not isinstance(messages, list):
        return messages

    changed = False
    result = []
    # 工具名 -> 尚未被 tool 消息认领的 id 队列
    pending: dict[str, list[str]] = {}
    unclaimed: list[str] = []

    for msg in messages:
        if not isinstance(msg, dict):
            result.append(msg)
            continue

        if msg.get("role") == "assistant" and isinstance(msg.get("tool_calls"), list):
            tool_calls = normalize_tool_calls(msg["tool_calls"])
            if tool_calls is not msg["tool_calls"]:
                msg = {**msg, "tool_calls": tool_calls}
                changed = True
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    continue
                name = (tool_call.get("function") or {}).get("name") or ""
                call_id = tool_call.get("id") or ""
                pending.setdefault(name, []).append(call_id)
                unclaimed.append(call_id)

        elif msg.get("role") == "tool" and not msg.get("tool_call_id"):
            name = msg.get("name") or ""
            candidates = pending.get(name) or []
            fallback = candidates.pop(0) if candidates else (unclaimed.pop(0) if unclaimed else "")
            if fallback:
                msg = {**msg, "tool_call_id": fallback}
                changed = True

        result.append(msg)

    return result if changed else messages


def repair_thinking_tool_history(messages: list | None) -> list | None:
    """为带 tool_calls 的 assistant 消息补齐 ``reasoning_content``

    DeepSeek 等推理模型在 thinking 模式下要求工具调用轮次的思考内容必须回传，
    缺少该字段（而不是空串）会直接 400:
        {"message": "The `reasoning_content` in the thinking mode must be
                     passed back to the API."}
    实测显式传空串即可通过，因此这里只在字段缺失时补 ``""``，
    已有的思考内容不会被覆盖。

    Args:
        messages (list | None): OpenAI 格式的消息列表

    Returns:
        list | None: 补齐后的消息列表；无需修改时返回原对象
    """
    if not isinstance(messages, list):
        return messages

    changed = False
    result = []
    for msg in messages:
        if (
            isinstance(msg, dict)
            and msg.get("role") == "assistant"
            and msg.get("tool_calls")
            and "reasoning_content" not in msg
        ):
            msg = {**msg, "reasoning_content": ""}
            changed = True
        result.append(msg)
    return result if changed else messages


def sanitize_payload(data: dict) -> dict:
    """清洗请求体，抹掉不被上游兼容层支持的字段

    处理顺序很重要：先修复 tool_call 关联（需要工具 ``name`` 做匹配），
    再剥离 ``name``。

    Args:
        data (dict): 请求体

    Returns:
        dict: 清洗后的请求体（原地更新，返回同一对象）
    """
    if isinstance(data, dict) and "messages" in data:
        messages = repair_tool_call_history(data["messages"])
        messages = repair_thinking_tool_history(messages)
        data["messages"] = strip_unsupported_message_names(messages)
    return data


class model_api_basics(ABC):
    """LLM api 基类"""
    
    model_parameters = {
        'stream': False,#是否流式输出如果设置为 True，将会以 SSE(server-sent events)的形式以流式发送消息增量消息流以 data: [DONE] 结尾

        # 'frequency_penalty': 1.5,#介于 -2.0 和 2.0 之间的数字如果该值为正，那么新 token 会根据其在已有文本中的出现频率受到相应的惩罚，降低模型重复相同内容的可能性

        # 'presence_penalty':0.5, #介于 -2.0 和 2.0 之间的数字如果该值为正，那么新 token 会根据其是否已在已有文本中出现受到相应的惩罚，从而增加模型谈论新主题的可能性

        #'top_p':0.4,#作为调节采样温度的替代方案，模型会考虑前 top_p 概率的 token 的结果所以 0.1 就意味着只有包括在最高 10% 概率中的 token 会被考虑
        
        'temperature': 0.5,#采样温度，介于 0 和 2 之间更高的值，如 0.8，会使输出更随机，而更低的值，如 0.2，会使其更加集中和确定
        # #不建议同时对'top_p','temperature'进行修改 

        'max_tokens': 8192,#介于 1 到 8192 间的整数，限制一次请求中模型生成 completion 的最大 token 数输入 token 和输出 token 的总长度受模型的上下文长度的限制

        'reasoning_effort':'high',
        #推理努力程度，值可以是 "low", "medium", "high", "extreme"
        #停用思考功能，可以将 reasoning_effort 设置为 "none"
        #默认值为 "medium"更高的推理努力程度通常会导致更准确和详细的回答，但也可能需要更多的计算资源和时间
        # "extra_body": {
        #     "google": {
        #         "thinking_config": {
        #             "thinking_budget": 800,
        #             "include_thoughts": True
        #         }
        #     }
        # }
        #谷歌模型的openai兼容.思考总结是模型原始思考的合成版本，可帮助您深入了解模型的内部推理过程
        #请注意，思考预算适用于模型的原始想法，而不适用于想法摘要
        
        'tool_choice': "auto",#控制模型调用 tool 的行为
        # # none 意味着模型不会调用任何 tool，而是生成一条消息
        # # auto 意味着模型可以选择生成一条消息或调用一个或多个 tool
        # # required 意味着模型必须调用一个或多个 tool
        # # 好像只有DS有
        # # 通过 {"type": "function", "function": {"name": "my_function"}} 指定特定 tool，会强制模型调用该 tool
        
        # 'stop': None
        #一个 string 或最多包含 16 个 string 的 list，在遇到这些词时，API 将停止生成更多的 token

        # 'response_format': { 
        #     "type": "text"
        # },
        #响应格式
        #设置为 { "type": "json_object" } 以启用 JSON 模式
        # 注意: 使用 JSON 模式时，你还必须通过系统或用户消息指示模型生成 JSON
        # 否则，模型可能会生成不断的空白字符，直到生成达到令牌限制，从而导致请求长时间运行并显得“卡住”
    }
    """模型参数"""
    
    def __init__(self, 
            api_key = "", 
            base_url = "",
            extra_headers: Mapping[str, Any] | None = None,
            **kwargs
        ):
        super().__init__(**kwargs)
        try:
            self.log: Logger = container.get_by_type(Logger).getChild("ModelAPI")
        except Exception:
            import logging
            logging.basicConfig(level=logging.INFO)
            self.log = logging.getLogger("atri-bot.ModelAPI")
        
        self.base_url = base_url
        self.api_key = api_key
        self.extra_headers: dict[str, Any] = dict(extra_headers or {})
        """配置的自定义请求头"""
    
    @abstractmethod
    async def close(self):
        """异步关闭客户端"""
        ...

    @abstractmethod
    async def client_post_stream(
        self,
        data: dict,
        headers: Mapping[str, Any] | None = None,
        user_id: str | int | None = None,
    ) -> AsyncGenerator[ChatCompletionChunk]:
        """
        底层流式请求方法,返回支持的Server-Sent Events (SSE) 协议包裹的 JSON 数据
        
        Args:
            data (Dict): 请求体参数
            headers: 覆盖的自定义请求头（同名覆盖配置值，None 移除）
            user_id: 请求侧 user_id，用于解析自定义头里的占位符
            
        Yields:
            Dict: 原始的 chunk json 数据
        """
        ...

    @abstractmethod
    async def generate_text_tools(
        self,
        model:str,
        messages:list,
        tools:list,
        user_id: str | None = None,
        headers: Mapping[str, Any] | None = None,
    )->ChatCompletion:
        """请求生成文本，全量默认参数

        Args:
            model (str): 模型
            messages (list): 上下文
            tools (list): 可使用工具
            user_id (str | None): 请求体的 user_id,供应商侧隔离用
            headers (Mapping[str, Any] | None): 覆盖的自定义请求头

        Returns:
            dict: 原消息json
        """
        ...
    
    @abstractmethod
    async def generate_json_ample(
        self,
        model:str,
        remainder:dict,
        headers: Mapping[str, Any] | None = None,
        user_id: str | int | None = None,
    )->ChatCompletion:
        """向发起请求,获取json,参数自定

        Args:
            model (str): 模型名称
            remainder (dict): 其他参数
            headers (Mapping[str, Any] | None): 覆盖的自定义请求头
            user_id (str | int | None): 请求侧 user_id,用于解析自定义头占位符

        Returns:
            dict: 原消息json
        """
        ...
    
    @abstractmethod
    async def generate_json_ample_stream(
        self,
        model: str,
        remainder: dict,
        headers: Mapping[str, Any] | None = None,
        user_id: str | int | None = None,
    ) -> ChatCompletion:
        """向发起请求,获取json,参数自定,但是是以流式的方法处理数据，流式接受完成后返回总数据

        Args:
            model (str): 模型名称
            remainder (dict): 其他参数
            headers: 覆盖的自定义请求头
            user_id: 请求侧 user_id,用于解析自定义头占位符

        Returns:
            dict: 处理后兼容非流式的json数据
        """
        ...
    
    def alter_parameters(self, parameters:str, value:float|bool|dict):
        """修改模型单个默认参数"""
        self.model_parameters[parameters] = value
        
    def update_parameters(self, new_parameters: dict):
        """用新字典更新久参数字典"""
        self.model_parameters |= new_parameters
    
    async def request_fetch_primary(self, model:str, messages:list[dict] ,tools:list, temperature:int = 0.3)->dict:
        """向发起请求，返回主要内容

        Args:
            model (str): 模型
            messages (list[dict]): 上下文
            tools (list): 可使用工具
            temperature (int, optional): 模型温度. Defaults to 0.3.

        Returns:
            dict: 处理过的字典
        """
        data = await self.generate_json_ample(
            model, 
            remainder = {
                'messages': messages,
                'tools': tools,
                'temperature' : temperature,
                'tool_choice': "auto", #有的模型要开启这个才能调用工具
                'stream': False
                # "reasoning_effort": "high",
                # "extra_body": {
                #     "google": {
                #         "thinking_config": {
                #             "include_thoughts": True
                #         }
                #     }
                # }
            }
        )
        try:
            return data['choices'][0]['message']
        except EOFError:
            raise ValueError(data)

    async def generate_image(
        self,
        model: str,
        prompt: str,
        response_format: str = "b64_json",
        n: int = 1,
        size: str | None = None,
        quality: str | None = None,
        style: str | None = None,
        extra_body: dict | None = None,
        background: str | None = None,
        output_format: str | None = None,
        output_compression: int | None = None,
        **kwargs,
    ) -> list[str]:
        """调用图像生成接口(open_ai兼容)，返回图片数据列表

        Args:
            model: 图像生成模型名称
            prompt: 描述目标图像内容的文本提示词
            response_format: 返回图片的格式，可选值为 b64_json 或 url,默认 b64_json
            n: 本次请求生成的图片数量，默认为 1
            size: 图片尺寸
            quality: 图片质量
            style: 图片风格
            extra_body: 一些额外的参数
            background: 图片背景
            output_format: 输出图片格式
                可选: "png" | "jpeg" | "webp"
            output_compression: 输出图片压缩率 0-100(仅webp/jpeg 时有效)
            **kwargs: 传递给底层 API 的其他额外参数

        Returns:
            长度为 n 的字符串列表当 response_format="b64_json" 时，
            列表元素为 Base64 编码的图片字符串；当 response_format="url"
            时，列表元素为可直接访问的图片 URL

        Raises:
            ValueError: 当 API 返回错误或响应格式不符合预期时抛出
        """
        remainder: dict = {
            "prompt": prompt,
            "response_format": response_format,
            "n": n,
            **kwargs
        }
        if size is not None:
            remainder["size"] = size
        if quality is not None:
            remainder["quality"] = quality
        if style is not None:
            remainder["style"] = style
        if background is not None:
            remainder["background"] = background
        if extra_body is not None:
            remainder["extra_body"] = extra_body
        if output_format is not None:
            remainder["output_format"] = output_format
        if output_compression is not None:
            remainder["output_compression"] = output_compression

        data = await self.generate_json_ample(model, remainder=remainder)
        try:
            items = data["data"]
            if response_format == "url":
                return [item["url"] for item in items]
            return [item["b64_json"] for item in items]
        except (KeyError, TypeError):
            raise ValueError(data)

    def __str__(self):
        return f"<model_api,url:{self.base_url}>"