import asyncio
import re
from dataclasses import dataclass, field
from logging import Logger
from typing import Any, Dict, List

from mcp.types import BlobResourceContents, CallToolResult, TextResourceContents

from atribot.core.service_container import container
from atribot.core.type.bot_types import MessageEventEnvelope
from atribot.core.type.context_types import (
    Context,
    MessageBuilder,
    ToolCallsStopIteration,
    ToolSearchRequested,
)
from atribot.LLMchat.MCP.tool_calls import ToolCalls
from atribot.LLMchat.MCP.tool_model import ToolSet
from atribot.LLMchat.media_processor import MediaProcessor
from atribot.LLMchat.model_api.ai_connection_manager import LLMConnectionManager
from atribot.LLMchat.model_api.cache_probe import CacheStep, trace_call
from atribot.LLMchat.model_api.model_api_basics import model_api_basics
from atribot.LLMchat.model_api.reasoning_details import extract_reasoning_details
from atribot.LLMchat.model_api.stream_processor import UpstreamStreamError


@dataclass(slots=True)
class GenerationResponse():
    """响应后再更新状态"""

    model: str
    """响应模型名称"""
    messages: List[Dict[str, Any]] = field(default_factory=list)
    """新增上下文"""
    reply_text: List[str] = field(default_factory=list)
    """未合并模型回复的文本"""
    reasoning_content: List[str] = field(default_factory=list)
    """未合并的推理模型的思考过程"""
    metadata: Dict[str, Any] = field(default_factory=dict)
    """可选的额外数据,如果有值可能包含:
        {
            'prompt_tokens': 358,
            'completion_tokens': 78,
            'total_tokens': 436,
            'prompt_tokens_details': {'cached_tokens': 320},
            'prompt_cache_hit_tokens': 320,
            'prompt_cache_miss_tokens': 38
        }
    """
    
    
@dataclass(slots=True)
class GenerationRequest():
    """请求响应"""
    
    model: str
    """模型名称"""
    new_message: str
    """最新一条需要回答的聊天内容"""
    messages: List[Dict[str, Any]]
    """聊天历史"""
    supplier_name:str = ""
    """供应商"""
    model_api:model_api_basics|None = None
    """模型的api实例"""
    prompt: str = ""
    """嵌入上下文的模型输出内容提示"""
    image_url_list: List[str] = None
    """如果有有的话会加入响应"""
    system_review:bool = False
    """prompt嵌入时是否单独使用system而不是采用直接拼接"""
    tool_json: ToolSet | None = None
    """可供模型调用工具集合"""
    parameter: Dict = None
    """模型参数"""
    generation_response: GenerationResponse|None = None
    """
    从上次错误继承来未完成返回值\n
    如果是调用工具时出现api响应错误时重试的时候这个会有值\n
    如果是初始请求则为None
    """
    message_data: MessageEventEnvelope = None
    """触发此次请求的事件对象,工具调用时自动注入到声明了 message_data 参数的本地工具函数"""
    visual_sense: bool = False
    """当前模型是否支持图像输入，工具返回图片时决定直接传图还是降级为文字描述"""
    audio_sense: bool = False
    """当前模型是否支持音频输入，工具返回音频时决定直接传递还是降级转文字"""
    user_id: str | None = None
    """请求体中的 user_id,用于供应商侧的内容安全 / KVCache / 调度隔离"""
    headers: dict[str, str] | None = None
    """自定义请求头（同名覆盖，值为 None/空串表示移除）"""

@dataclass(slots=True)
class GenerationRequestSimplify():
    """请求响应"""
    
    model: str
    """模型名称"""
    messages: List[Dict[str, Any]]
    """模型聊天的历史上下文"""
    supplier_name:str = ""
    """供应商"""
    increment_messages:List[Dict[str, Any]]|None = None
    """增量上下文""" 
    model_api:model_api_basics|None = None
    """模型的api实例"""
    tool_json: ToolSet | None = None
    """可供模型调用工具集合"""
    parameter: Dict = None
    """模型参数"""
    generation_response: GenerationResponse|None = None
    """
    从上次错误继承来未完成返回值\n
    如果是调用工具时出现api响应错误时重试的时候这个会有值\n
    如果是初始请求则为None
    """
    message_data: MessageEventEnvelope = None
    """触发此次请求的事件对象,工具调用时自动注入到声明了 message_data 参数的本地工具函数"""
    visual_sense: bool = False
    """当前模型是否支持图像输入，工具返回图片时决定直接传图还是降级为文字描述"""
    audio_sense: bool = False
    """当前模型是否支持音频输入，工具返回音频时决定直接传递还是降级转文字"""
    user_id: str | None = None
    """请求体中的 user_id,用于供应商侧的内容安全 / KVCache / 调度隔离"""
    headers: dict[str, str] | None = None
    """覆盖 supplier_config.json 的自定义请求头（同名覆盖，值为 None/空串表示移除）"""
    cache_step: CacheStep | None = None
    align_speech_schema: bool = False

class LLMSRequestFailed(Exception):
    """LLM请求失败异常
    
    可能是网络问题，也可能是请求参数问题
    """
    
    def __init__(
        self, 
        exception: Exception, 
        response: GenerationResponse = None,
        custom_message: str = ""
    ):
        """
        Args:
            exception: 原始异常对象
            response: 执行到一半的返回值
            custom_message: 自定义错误消息，如不提供则使用默认格式
        """
        self.response = response
        self.exception = exception
        self.custom_message = custom_message
        
        if custom_message:
            display_message = custom_message
        else:
            display_message = f"LLM请求失败: {str(exception)}"
            
        super().__init__(display_message)
    
    def __str__(self):
        """字符串表示，包含详细上下文信息"""
        base_message = super().__str__()
        return base_message
    
    @property
    def original_exception_type(self) -> str:
        """获取原始异常类型"""
        return type(self.exception).__name__
    
    def get_response(self) -> GenerationResponse|None:
        """获取中断的状态信息属性"""
        return self.response


class LLMCoordinator():
    """获取LLM响应的主类,面向openAI的格式"""
    
    def __init__(self):
        self.supplier = container.get_by_type(LLMConnectionManager)
        self.tool_management = container.get_by_type(ToolCalls)
        self.log: Logger = container.get_by_type(Logger).getChild("LLMCoord")
        self._media_processor = container.get_by_type(MediaProcessor)
        
    async def step(self, request:GenerationRequest)->GenerationResponse:
        """对于GenerationRequest的主处理函数

        Args:
            request (GenerationRequest): 输入

        Returns:
            GenerationResponse: 输出
        """ 
        increase_context = self.get_init_context(request)
            
        model_api = request.model_api or (self.supplier.get_filtration_connection(
            supplier_name=request.supplier_name,
            model_name=request.model,
        )[0]).connection_object

        #中断继续
        if request.generation_response is not None:
            return await self.resume_step(request,model_api,increase_context)
                
        api_reply, assistant_message, content = await self._get_assistant_message_with_retry(
            request = request,
            increase_context  = increase_context,
            model_api  = model_api
        )
        return await self._handle_assistant_message(
            request = request,
            api_reply = api_reply,
            assistant_message = assistant_message,
            content = content,
            increase_context = increase_context,
            model_api = model_api
        )
        

    async def run(self, request:GenerationRequestSimplify)->GenerationResponse:
        """对于GenerationRequest的主处理函数,运行后产生结果,中间会处理工具掉用

        Args:
            request (GenerationRequest): 输入

        Returns:
            GenerationResponse: 输出
        """ 
        increase_context = Context(messages = request.increment_messages[:])#浅拷贝一个应该够用了
        
        model_api = request.model_api or (self.supplier.get_filtration_connection(
            supplier_name=request.supplier_name,
            model_name=request.model,
        )[0]).connection_object

        #中断继续
        if request.generation_response is not None:
            return await self.resume_step(request,model_api,increase_context)
        
        api_reply, assistant_message, content = await self._get_assistant_message_with_retry(
            request = request,
            increase_context  = increase_context,
            model_api  = model_api
        )
        return await self._handle_assistant_message(
            request = request,
            api_reply = api_reply,
            assistant_message = assistant_message,
            content = content,
            increase_context = increase_context,
            model_api = model_api
        )

    
    async def resume_step(
        self, 
        request :GenerationRequest|GenerationRequestSimplify, 
        model_api :model_api_basics, 
        increase_context: Context
    )->GenerationResponse:
        """从中断继续请求

        Args:
            request (GenerationRequest): 输入
            model_api (model_api_basics): 模型api实例
            increase_context (Context): 新增上下文

        Returns:
            GenerationResponse: 返回
        """
        self.log.debug("从中断继续请求!")
        
        for msg in request.generation_response.messages: 
            if msg['role'] in ['assistant','tool']:
                increase_context.messages.append(msg)
        
        api_reply,assistant_message, content = await self._get_assistant_message_with_retry(
            request = request,
            increase_context  = increase_context,
            model_api  = model_api
        )
        return await self._handle_assistant_message(
            request = request,
            api_reply = api_reply,
            assistant_message = assistant_message,
            content = content,
            increase_context = increase_context,
            model_api = model_api
        )


    async def _handle_assistant_message(
        self,
        request: GenerationRequest|GenerationRequestSimplify,
        api_reply: Dict[str, Any],
        assistant_message: Dict[str, Any],
        content: str|None,
        increase_context: Context,
        model_api: model_api_basics
    ) -> GenerationResponse:
        """统一处理助手消息中的工具调用与普通回复分支"""
        if tool_calls := assistant_message.get('tool_calls'):
            increase_context.add_assistant_tool_message(
                content,
                tool_calls = tool_calls,
                reasoning_content = assistant_message.get("reasoning_content"),
                reasoning_details = extract_reasoning_details(assistant_message)
            )

            return await self.tool_calls_while(
                request = request,
                tool_calls = tool_calls,
                assistant_message = assistant_message,
                increase_context = increase_context,
                model_api = model_api
            )
            
        # increase_context.messages.append(assistant_message)
        increase_context.add_assistant_message(
            content = assistant_message.get("content",""),
            reasoning_content = assistant_message.get("reasoning_content"),
            extra_content = assistant_message.get("extra_content"),
            reasoning_details = extract_reasoning_details(assistant_message)
         )
        
        return self._update_response(
            GenerationResponse(
                model = request.model,
                messages = increase_context.messages,
                metadata = api_reply.get("usage") or {}
            ),
            assistant_message
        )
        
       
    async def tool_calls_while(
        self, 
        request:GenerationRequest|GenerationRequestSimplify, 
        tool_calls: list,
        assistant_message:dict, 
        increase_context:Context, 
        model_api:model_api_basics
    )->GenerationResponse:
        """处理模型有工具调用的情况

        Args:
            request (GenerationRequest): 输入
            tool_calls (list): 调用的工具list
            assistant_message (dict): 模型上一次返回
            increase_context (Context): 新增的上下文部分
            model_api (model_api_basics): api响应实例

        Returns:
            GenerationResponse: 返回
        """
        self.log.debug("模型进入工具调用!")
        
        response = request.generation_response or GenerationResponse(model = request.model)
        recent_round_snapshots: list[frozenset[tuple[tuple[str, str], str]]] = []
        
        for _ in range(10):#防止无限循环调用
            
            self._update_response(response, assistant_message)

            # 无进展死循环检测:最近3轮的(签名,结果)快照完全一致才判定
            if len(recent_round_snapshots) >= 3:
                last3 = recent_round_snapshots[-3:]
                if last3[0] == last3[1] == last3[2]:
                    sample = ", ".join(
                        f"{sig[0]}({sig[1][:60]})"
                        for sig, _ in sorted(last3[2], key=lambda x: x[0][0])[:3]
                    )
                    self.log.warning(
                        f"连续3轮工具调用签名与结果完全相同({sample}),"
                        "判定为无进展死循环,提前结束本轮工具循环"
                    )
                    response.messages = increase_context.messages
                    return response
            

            for tool_call in tool_calls:#可能一次里面调用多少工具 
                
                try:
                    function = tool_call['function']
                    tool_name = function['name']
                    tool_input = function['arguments']

                    tool_output = await self._dispatch_tool(request, tool_name, tool_input)
                    if isinstance(tool_output, CallToolResult):
                        tool_output = await self._format_mcp_result_rich(tool_output, request.visual_sense, request.audio_sense)
                    else:
                        tool_output = str(tool_output)

                except ToolSearchRequested as e:
                    tool_output = self._handle_tool_search_request(request, e)

                except ToolCallsStopIteration:
                    increase_context.add_tool_message(tool_name,tool_call['id'],tool_output)
                    self.log.info("模型主动结束工具调用!")
                    response.messages = increase_context.messages
                    return response

                except Exception as e:
                    text = f"调用工具发生错误。\nErrors:{e}"
                    self.log.error(text,exc_info=True)
                    tool_output = text

                self.log.debug(f"工具调用输出:{tool_output}")
                
                # 截断防止有的工具返回过长的结果
                if isinstance(tool_output, str):
                    tool_output = tool_output[:20000]
                elif isinstance(tool_output, list):
                    for part in tool_output:
                        if part.get("type") == "text":
                            part["text"] = part["text"][:20000]

                increase_context.add_tool_message(
                    tool_name,
                    tool_call['id'],
                    tool_output,
                )
            
            # 记录本轮快照: 每个工具调用的(签名, 结果)对
            round_snapshot: list[tuple[tuple[str, str], str]] = []
            for tool_call in tool_calls:
                try:
                    sig = (tool_call['function']['name'], tool_call['function'].get('arguments', ''))
                except (KeyError, TypeError):
                    continue
                result_preview = ""
                # 从增量上下文尾部找对应的 tool 消息取结果预览
                for msg in reversed(increase_context.messages):
                    if msg.get("role") == "tool" and msg.get("tool_call_id") == tool_call.get('id'):
                        result_content = msg.get("content", "")
                        result_preview = result_content if isinstance(result_content, str) else str(result_content)
                        break
                round_snapshot.append((sig, result_preview[:200]))
            if round_snapshot:
                recent_round_snapshots.append(frozenset(round_snapshot))
                if len(recent_round_snapshots) > 6:
                    recent_round_snapshots.pop(0)

            try:
                api_reply,assistant_message, content = await self._get_assistant_message_with_retry(
                    request = request,
                    increase_context  = increase_context,
                    model_api  = model_api
                )
            except Exception as e:
                response.messages = increase_context.messages
                raise LLMSRequestFailed(e, response)
            
            response.metadata = api_reply.get("usage") or {}
                
            if tool_calls := assistant_message.get('tool_calls'):
                increase_context.add_assistant_tool_message(
                    content,
                    tool_calls,
                    reasoning_content = assistant_message.get("reasoning_content"),
                    reasoning_details = extract_reasoning_details(assistant_message)
                )
            else:
                increase_context.add_assistant_message(
                    content = content,
                    reasoning_content = assistant_message.get("reasoning_content"),
                    extra_content = assistant_message.get("extra_content"),
                    reasoning_details = extract_reasoning_details(assistant_message)
                )
                break
        else:
            self.log.warning(
                "工具调用循环已达上限(10轮)仍未产出正文回复,"
                f"最后一条assistant消息字段: {sorted(assistant_message.keys())}, "
                "本轮reply_text可能为空"
            )
        
        self.log.debug("工具调用结束!")
        
        response.messages = increase_context.messages
        
        return self._update_response(response, assistant_message)
    
    def _handle_tool_search_request(
        self,
        request: GenerationRequest | GenerationRequestSimplify,
        search_req: ToolSearchRequested,
    ) -> str:
        """处理 tool_search 的发现请求：搜索待发现工具并启用至本轮 request.tool_json

        命中工具加入本轮 request.tool_json 后，后续 API 请求（get_chat_json 每次
        重新读取 request.tool_json）会自动携带其完整 schema，因此 LLM 可在本轮内直接调用。

        Args:
            request: 当前请求（其 tool_json 为本轮独立副本）
            search_req: tool_search 抛出的发现请求

        Returns:
            给 LLM 的回执文本
        """
        if request.tool_json is None:
            return "本轮对话未启用工具发现机制，无法启用新工具。"

        preset_name = request.tool_json.name
        try:
            matched = self.tool_management.enable_deferred_tools(
                preset_name=preset_name,
                query=search_req.query,
                limit=search_req.limit,
                target_toolset=request.tool_json,
            )
        except Exception as e:
            self.log.exception(f"tool_search 处理失败: {e}")
            return f"tool_search 处理失败: {e}"

        if not matched:
            return (
                f"未在待发现工具中找到匹配 '{search_req.query}' 的工具。"
                "可尝试其他关键词，或查看<带发现执行工具>列表中的工具名。"
            )

        lines = [
            f"找到 {len(matched)} 个匹配工具，已临时加入本轮可用工具"
            "（仅本轮有效，下一轮对话自动还原）:"
        ]
        lines += [f"- {t.name}: {t.description}" for t in matched]
        lines.append("如需使用，请直接调用对应工具。")
        return "\n".join(lines)

    @staticmethod
    def get_init_context(request:GenerationRequest)->Context:
        """获取初始上下文"""
        increase_context = Context()
            
        if request.system_review:
            increase_context.add_system_message(request.prompt)
            base_message = request.new_message
        else:
            base_message = request.prompt + request.new_message

        if request.image_url_list:
            increase_context.add_img_message("user", base_message, request.image_url_list)
        else:
            increase_context.add_user_message(base_message)
        
        return increase_context

    def _update_response(self, response: GenerationResponse, assistant_message: Dict) -> GenerationResponse:
        """更新response"""
        
        if explicit_reasoning := assistant_message.get("reasoning_content"):
            response.reasoning_content.append(explicit_reasoning)
            
        if cleaned_content := assistant_message.get("content") or "":
            response.reply_text.append(cleaned_content)
            
        return response

    
    async def _format_mcp_result_rich(
        self,
        result: CallToolResult,
        visual_sense: bool,
        audio_sense: bool = False,
    ) -> str | list:
        """将 MCP 工具执行结果格式化，支持全类型 ContentBlock 多模态处理

        Args:
            result: MCP 工具返回值
            visual_sense: 当前模型是否支持图像输入
            audio_sense: 当前模型是否支持音频输入

        Returns:
            纯文本(str) 或 多模态内容列表(list)
        """
        builder = MessageBuilder("tool")
        builder.add_text(f"[{'ERROR' if result.isError else 'SUCCESS'}]")

        for block in result.content: 
            if block.type == "text":#TextContent
                builder.add_text(block.text)

            elif block.type == "image":#ImageContent
                await self._handle_image_block(block.data, block.mimeType, visual_sense, builder)

            elif block.type == "audio":#AudioContent
                await self._handle_audio_block(block.data, block.mimeType, audio_sense, builder)

            elif block.type == "resource":  # EmbeddedResource
                res = block.resource
                uri = str(getattr(res, "uri", "unknown"))
                mime = str(getattr(res, "mimeType", "") or "")
                if isinstance(res, TextResourceContents) and res.text:
                    header = f"[Resource: {uri}]" + (f" ({mime})" if mime else "")
                    builder.add_text(f"{header}\n{res.text}")
                else:
                    # BlobResourceContents
                    blob = str(getattr(res, "blob", "") or "") if isinstance(res, BlobResourceContents) else ""
                    if not mime:
                        mime = "application/octet-stream"
                    if blob and mime.startswith("image/"):
                        await self._handle_image_block(blob, mime, visual_sense, builder, label=f"Resource({uri})")
                    elif blob and mime.startswith("audio/"):
                        await self._handle_audio_block(blob, mime, audio_sense, builder, label=f"Resource({uri})")
                    else:
                        builder.add_text(f"[Resource: {uri} - {mime}]")

            elif block.type == "resource_link":  # ResourceLink
                uri = str(getattr(block, "uri", "unknown"))
                name = str(getattr(block, "name", "") or "")
                description = str(getattr(block, "description", "") or "")
                mime = str(getattr(block, "mimeType", "") or "")
                display = name or uri
                lines = [f"[ResourceLink:{display}]"]
                if name and uri != name:
                    lines.append(f"URI:{uri}")
                if description:
                    lines.append(f"描述:{description}")
                if mime:
                    lines.append(f"类型:{mime}")
                builder.add_text("\n".join(lines))

        if result.structuredContent:
            builder.add_text(str(result.structuredContent))

        return builder.build_content()

    async def _handle_image_block(
        self,
        data: str,
        mime: str,
        visual_sense: bool,
        builder: MessageBuilder,
        label: str = "",
    ) -> None:
        """处理一块图片数据:visual_sense 时直传，否则降级为文字描述"""
        if visual_sense:
            builder.add_image_base64(data, mime)
        else:
            tag = f"图片{f'({label})' if label else ''}"
            try:
                desc = await self._media_processor.image_to_text(f"data:{mime};base64,{data}")
                builder.add_text(f"[{tag}描述: {desc}]")
            except Exception as e:
                self.log.warning(f"工具返回{tag}降级描述失败: {e}")
                builder.add_text(f"[{tag}: {mime}]")

    async def _handle_audio_block(
        self,
        data: str,
        mime: str,
        audio_sense: bool,
        builder: MessageBuilder,
        label: str = "",
    ) -> None:
        """处理一块音频数据"""
        if audio_sense:
            fmt = mime.split("/")[-1] if "/" in mime else mime
            builder.add_audio(data, fmt)
        else:
            tag = f"音频{f'({label})' if label else ''}"
            try:
                desc = await self._media_processor.audio_to_text(f"data:{mime};base64,{data}")
                builder.add_text(f"[{tag}转文字:{desc}]")
            except Exception as e:
                self.log.warning(f"工具返回{tag}降级转文字失败:{e}")
                builder.add_text(f"[{tag}:{mime}]")

    @staticmethod
    def format_mcp_result(result: CallToolResult) -> str:
        """将 MCP 工具执行结果格式化为纯文本字符串（文本降级版本）

        Args:
            result: MCP 工具执行结果

        Returns:
            包含格式化状态和内容的字符串
        """
        parts = [f"[{'ERROR' if result.isError else 'SUCCESS'}]"]

        for block in result.content:
            if block.type == "text":
                parts.append(block.text)

            elif block.type in ("image", "audio"):
                parts.append(f"[{block.type.capitalize()}: {block.mimeType}]")

            elif block.type == "resource":
                res = block.resource
                uri = getattr(res, "uri", "unknown")
                if hasattr(res, "text") and res.text:
                    parts.append(f"[Resource: {uri}]\n{res.text}")
                else:
                    mime = getattr(res, "mimeType", "application/octet-stream")
                    parts.append(f"[Resource: {uri} - {mime}]")

            elif block.type == "resource_link":
                parts.append(f"[Link: {getattr(block, 'uri', 'unknown')}]")

        if result.structuredContent:
            parts.append(str(result.structuredContent))

        return "\n".join(parts)
    

    async def _get_assistant_message_with_retry(
        self,
        request: GenerationRequest|GenerationRequestSimplify,
        increase_context: Context,
        model_api: model_api_basics,
        max_retries: int = 5
    ) -> tuple[Dict,Dict,str|None]:
        """获取模型回复，包含重试机制
        
        Args:
            request (GenerationRequest): 生成请求
            increase_context (Context): 上下文
            model_api (model_api_basics): 模型API实例
            max_retries (int): 最大重试次数
        
        Returns:
            tuple[Dict,Dict,str|None]: 响应原始消息体还有整个助手消息体和助手文本(如果有的话)组成的Tuple
        
        Raises:
            ValueError: 当空回复次数超过阈值时抛出
        """
        last_error: Exception | None = None
        upstream_failures = 0
        # 上游流式错误（inference_failed 等）单次约 25s，若在本模型上重试 5 次会卡满 2 分钟。
        # 备用 api 通常 2s 内即可给出回复，因此这类错误只重试一次就交给 fallback。
        max_upstream_retries = 2
        # 重试之间固定等待：上游过载时连续打请求只会加剧问题，留出恢复窗口
        retry_interval = 5
        for attempt in range(max_retries):
            try:
                messages = increase_context.get_messages()
                with trace_call(request, messages, attempt):
                    api_reply = await self.get_chat_json(
                        request=request, messages=messages, model_api=model_api
                    )
            except UpstreamStreamError as e:
                last_error = e
                upstream_failures += 1
                self.log.warning(
                    f"上游流式错误 (第 {upstream_failures}/{max_upstream_retries} 次) "
                    f"model={getattr(request, 'model', '?')} → {e}"
                )
                if upstream_failures >= max_upstream_retries:
                    self.log.warning("上游流式错误已达上限，放弃当前模型，交由备用 api 处理")
                    break
                self.log.info(f"等待 {retry_interval}s 后重试")
                await asyncio.sleep(retry_interval)
                continue
            
            self.log.debug(f"模型返回:{api_reply}")
            
            assistant_message:Dict = api_reply['choices'][0]['message']
            content = assistant_message.get('content')
            
            if content:
                return api_reply,assistant_message, content
            elif assistant_message.get("tool_calls"):
                return api_reply,assistant_message, None

            # 空回复会静默重试，此前不留任何痕迹，导致只在上游看到 inference_failed
            # 而本地日志一片空白。这里记录关键字段以便定位是"上游错误"还是"模型确实沉默"。
            choices = api_reply.get("choices") or [{}]
            self.log.warning(
                f"模型返回空回复 (第 {attempt + 1}/{max_retries} 次) "
                f"model={getattr(request, 'model', '?')} "
                f"finish_reason={choices[0].get('finish_reason')!r} "
                f"usage={api_reply.get('usage')!r} "
                f"assistant_keys={list(assistant_message.keys())}"
            )
            if attempt < max_retries - 1:
                # 上游过载时连续重试只会加剧问题，留出恢复窗口
                self.log.info(f"等待 {retry_interval}s 后重试")
                await asyncio.sleep(retry_interval)

        if last_error is not None:
            raise last_error
        raise ValueError(f"在{max_retries}次尝试后仍未能获取有效回复")
    
    
    @staticmethod
    def extract_thought(text):
        """
        提取字符串中被<thought></thought>标签包裹的内容，并返回去掉标签后的文本
        
        Args:
            text: 输入的文本字符串
            
        Returns:
            tuple: (thought_content, cleaned_text)
                - thought_content: 提取的thought内容，没有则返回空字符串
                - cleaned_text: 去掉<thought></thought>标签后的文本
        """
        if match:= re.search(r'<thought>(.*?)</thought>', text, re.DOTALL):
            thought_content = match.group(1)
            cleaned_text = re.sub(r'<thought>.*?</thought>', '', text, flags=re.DOTALL)
            return thought_content, cleaned_text
        else:
            return "", text
    
    async def _dispatch_tool(self, request, name, arguments):
        # The registry is global. Only the original per-round preset grants execution.
        if isinstance(request, GenerationRequestSimplify):
            allowed = request.tool_json.get_tool(name) if request.tool_json else None
            if not allowed or not allowed.active:
                raise PermissionError("当前场景不允许使用此工具，请直接回复。")
            if name == "send_speech_message" and not getattr(request.message_data, "group_id", None):
                raise PermissionError("语音工具仅限群聊。")
        return await self.tool_management.calls(name, arguments, request.message_data)

    def _chat_schemas(self, request):
        allowed = request.tool_json
        if allowed is None:
            return None
        if not getattr(request, "align_speech_schema", False):
            return self.tool_management.get_openai(toolset=allowed)
        # Add exactly one known declaration on the wire, never add it to the execution preset.
        speech = "send_speech_message"
        group = self.tool_management.resolve_toolset(preset="group_chat")
        private = self.tool_management.resolve_toolset(preset="private_chat")
        group_names = set(group.names())
        private_names = set(private.names())
        if (group_names != private_names | {speech}
                or speech in private_names or not private_names
                or set(allowed.names()) not in (private_names, group_names)):
            return self.tool_management.get_openai(toolset=allowed)
        schemas = self.tool_management.get_openai(toolset=group)
        result = []
        for spec in sorted(schemas, key=lambda item: item["function"]["name"]):
            fn = spec["function"]
            if fn["name"] == speech:
                fn = {**fn, "description": "仅限群聊。私聊禁止调用。" + fn.get("description", "")}
                spec = {**spec, "function": fn}
            result.append(spec)
        return result

    async def get_chat_json(
        self,
        request:GenerationRequest|GenerationRequestSimplify, 
        messages:List[Dict[str, Any]], 
        model_api:model_api_basics
    )->Dict:
        """发起向api的请求

        Args:
            request (GenerationRequest | GenerationRequestSimplify): _description_
            messages (List[Dict[str, Any]]): 消息的新增部分
            model_api (model_api_basics): _description_

        Returns:
            Dict: 请求回的json
        """
        tools = self._chat_schemas(request)
        if request.parameter:
            parameter = {
                "messages": request.messages + messages, 
                "tools":  tools,
                **request.parameter
            }
            # 携带工具时剥离 response_format:
            # Gemini 系模型经 OpenAI 兼容层/json_object 模式会与 function calling 冲突,
            # 实测工具参数被损坏(如 user_id=0)且模型陷入反复调工具不产出正文的死循环,
            # 10轮耗尽后 reply_text 为空(表现为静默空回复)。
            # 文本回复的 JSON 提取由 extract_json_from_text 兜底(支持markdown围栏/混杂文本/修复解析),
            # 因此仅在无工具调用的请求上保留 json_object 约束。
            if tools and "response_format" in parameter:
                parameter.pop("response_format")
                self.log.debug("已移除response_format(携带工具的请求不使用json_object模式)")

            if request.parameter.get('stream'):
                return await model_api.generate_json_ample_stream(
                    model = request.model,
                    remainder = parameter,
                    headers = request.headers,
                    user_id = request.user_id,
                )
            
            return await model_api.generate_json_ample(
                model = request.model,
                remainder = parameter,
                headers = request.headers,
                user_id = request.user_id,
            )
        else:
            return await model_api.generate_text_tools(
                model = request.model,
                messages = request.messages + messages, 
                tools = tools,
                user_id = request.user_id,
                headers = request.headers,
            )