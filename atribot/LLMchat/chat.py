import datetime
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import replace
from logging import Logger
from typing import Coroutine, Dict, List

from atribot.common_utils import (
    AUDIO_EXTENSIONS,
    derive_chat_api_user_id,
    download_text,
    extract_json_from_text,
    refresh_image_download_url,
    url_to_audio_mp3,
    url_to_image_jpeg,
    url_to_video_mp4,
)
from atribot.core.atri_config import atriConfig
from atribot.core.cache.management_chat_example import ChatManager
from atribot.core.platform.onebot.message_event import OneBotMessageEvent
from atribot.core.platform.send_client import SendClientBase
from atribot.core.type.bot_types import MessageEventEnvelope
from atribot.core.type.chat_message_types import (
    FileMessageSegment,
    FileSegment,
    ImageSegment,
    MessageSegment,
    RecordSegment,
    ReplySegment,
    VideoSegment,
)
from atribot.core.type.context_types import Context, MessageBuilder
from atribot.core.type.onebot_event_types import GroupMessageEvent
from atribot.LLMchat.emoji_system import EmojiCore
from atribot.LLMchat.history_compaction import compact_history, history_threshold, history_tokens
from atribot.LLMchat.LLM_supervisor import (
    GenerationRequestSimplify,
    GenerationResponse,
    LLMCoordinator,
    LLMSRequestFailed,
)
from atribot.LLMchat.MCP.tool_calls import ToolCalls
from atribot.LLMchat.MCP.tool_model import ToolSet
from atribot.LLMchat.media_processor import MediaProcessor
from atribot.LLMchat.memory.memory_system import MemorySystem
from atribot.LLMchat.memory.user_info_system import UserSystem
from atribot.LLMchat.model_api.ai_connection_manager import LLMConnectionManager
from atribot.LLMchat.model_api.cache_probe import CacheStep, usage_cache_counts
from atribot.LLMchat.prepare_model_prompt import build_prompt
from atribot.LLMchat.skills.skills_manager import SkillsManager
from atribot.LLMchat.token_manage import TokenManager

TEXT_EXTENSIONS = {
    # 纯文本
    'txt', 'text', 'log', 'md', 'markdown', 'rst',
    # 配置文件
    'json', 'xml', 'yaml', 'yml', 'toml', 'ini', 'cfg', 'conf', 'properties',
    # 数据文件
    'csv', 'tsv', 'jsonl',
    # 文档
    'html', 'htm', 'css',
    # 编程语言
    'py', 'js', 'java', 'c', 'cpp', 'php', 'rb', 'kt', 'sh', 'bash', 'bat', 'cmd', 'ps1', 'sql',
}
IMAGE_EXTENSIONS = {
    'jpg', 'jpeg', 'png', 'gif', 'psd',
}


MESSAGE_DELAY = 1.5  # 多条消息间隔时间
MAX_SINGLE_MESSAGE_LENGTH = 4  # 分条发送长度阈值
LLM_COOLDOWN_THRESHOLD = 5 #间隔时间,防止多条消息同时发送
STRING_LENGTH_LIMIT = 500 #字符串长度限制
IMAGE_INLINE_MAX_KB = 1024 #图片内联 base64 前的压缩上限(KB)

JSON_RETRY_MAX = 2
"""模型回复无法解析为 JSON 时的重试次数(含首次请求共 JSON_RETRY_MAX+1 次)"""

JSON_FORMAT_REMINDER = (
    "你上一条回复不能被解析为 JSON,已被丢弃。请严格只输出一个合法的 JSON 对象,"
    '格式为 {"actions":[{"decision":"speak","reason":"...","content":"..."}]},'
    "decision 只能是 speak/silence/update 之一。不要输出纯文本、解释说明或任何 JSON 之外的内容。"
)
"""模型输出非 JSON 时回传给它的纠正提示"""

class ChatBasics(ABC):
    """聊天基类"""

    def __init__(
        self,
        llm_supervisor: LLMCoordinator,
        media_processor: MediaProcessor,
        llm_supplier: LLMConnectionManager,
        memory_system: MemorySystem,
        token_manager: TokenManager,
        chat_manager: ChatManager,
        skills_manager: SkillsManager,
        user_system: UserSystem,
        emoji_core: EmojiCore,
        tool_calls_mgr: ToolCalls,
        config: atriConfig,
        log: Logger,
    ):
        self.model_api_supervisor: LLMCoordinator = llm_supervisor
        self.media_processor: MediaProcessor = media_processor
        self.supplier: LLMConnectionManager = llm_supplier
        self.memory_system: MemorySystem = memory_system
        self.token_manager: TokenManager = token_manager
        self.chat_manager: ChatManager = chat_manager
        self.skills: SkillsManager = skills_manager
        self.user_system: UserSystem = user_system
        self.emoji_core: EmojiCore = emoji_core
        self.tool_calls: ToolCalls = tool_calls_mgr
        self.config: atriConfig = config
        self.log: Logger = log
        self.build_prompt = build_prompt()
        # Opt in independently. Leave existing history and tool policy intact by default.
        self._history_high = history_threshold(config.ai_chat)
        self._align_speech = (
            config.model.connect.user_global_context
            and config.ai_chat.get("cache_align_speech_schema") is True
        )
        
        self.template_request_simplify :GenerationRequestSimplify
        """构建请求缓存"""

    def _cache_step(self, uid: str, scene: str, context: Context) -> CacheStep:
        return CacheStep(uid, scene, self.config.model.connect.supplier, history_tokens(context.messages))

    def _prepare_round_toolset(self) -> ToolSet | None:
        """为当前对话轮次创建独立的工具集合副本

        Returns:
            本轮独立的工具集合副本；模板无工具集合时返回 None
        """
        template_toolset = self.template_request_simplify.tool_json
        return (
            template_toolset.copy() if template_toolset is not None else None
        )

    @staticmethod
    def _parse_response_json(reply_text: List[str]) -> tuple[Dict[str, List[Dict]] | None, str]:
        """把模型回复文本解析成 ``{"actions": [...]}`` 结构

        模型偶尔会无视 JSON 约束直接输出纯文本（如 ``[CQ:reply,...]哇呀…``），
        此时 :func:`extract_json_from_text` 会原样返回字符串,需要回传纠错提示重试。

        Args:
            reply_text: 模型本次返回的各段文本

        Returns:
            tuple: ``(解析结果, 原始文本)``;解析失败时第一项为 None,第二项用于日志与回传
        """
        raw_text = "".join(reply_text)
        actions: List[Dict] = []
        for piece in reply_text:
            if not piece:
                continue
            parsed = extract_json_from_text(piece)
            if isinstance(parsed, dict):
                nested = parsed.get("actions")
                if isinstance(nested, list):
                    actions.extend(a for a in nested if isinstance(a, dict))
                else:
                    actions.append(parsed)
            # 同一段文本可能既含 JSON 又含闲聊,这里只认能解析出的 dict

        if not actions:
            return None, raw_text
        return {"actions": actions}, raw_text

    @staticmethod
    def _append_json_reminder(
        request: GenerationRequestSimplify, reminder: str
    ) -> GenerationRequestSimplify:
        """在增量消息末尾追加一条纠错提示,用于让模型重新输出合法 JSON

        Args:
            request: 本次请求
            reminder: 回传给模型的错误说明

        Returns:
            GenerationRequestSimplify: 追加提示后的新请求
        """
        increment = list(request.increment_messages or [])
        increment.append({"role": "user", "content": reminder})
        return replace(request, increment_messages=increment)

    @staticmethod
    def _log_cache_hit(uid: str, response, log) -> None:
        """打印本轮前缀缓存命中率

        兼容旧日志，只代表最终响应。统计完整请求请使用 cache_http 事件。

        Args:
            uid: 本轮请求标识
            response: 模型返回
            log: 日志对象
        """
        metadata = getattr(response, "metadata", None) or {}
        prompt_tokens = metadata.get("prompt_tokens") or 0
        cached, _total, _source = usage_cache_counts(metadata)
        if not prompt_tokens or cached is None:
            return
        log.info(
            f"[{uid}]前缀缓存命中 {cached}/{prompt_tokens} = {cached / prompt_tokens:.2%}",
            extra={"file_only": True},  # 终端已按 HTTP 请求显示，保留旧文件日志供历史对照。
        )

    @staticmethod
    def _cache_hit_tokens(response) -> int | None:
        """取本次响应命中的缓存 token 数；未上报或口径不一致时返回 None。"""
        metadata = getattr(response, "metadata", None) or {}
        cached, _total, source = usage_cache_counts(metadata)
        return cached if source == "usage" else None

    def _static_system_prompt(self, preset_name: str) -> str:
        """组装跨轮不变的静态 system 段(挂在人设后,供前缀缓存命中)

        组成(顺序固定): 待发现工具提示 + skills 提示

        注意: 决策提示(group_static_context/private_static_context)刻意 不 放在这里。
        它内嵌了群号/用户号,私聊与各群聊之间互不相同;而 user_global_context 打开时
        私聊和群聊共用同一个上下文,场景一交替 system 前缀就在 <context> 处断掉,
        缓存收益被历史长度稀释。改放到增量消息末尾,使 system 全场景逐字节一致。

        Args:
            preset_name: 工具预设名(group_chat/private_chat),决定待发现工具提示

        Returns:
            str: 静态 system 文本
        """
        parts: list[str] = []
        if deferred_prompt := self.tool_calls.get_deferred_tools_prompt(preset_name):
            parts.append(deferred_prompt)
        parts.append(self.skills.prompt)
        return "".join(parts)

    @abstractmethod
    async def step(self) -> None:
        """主的聊天逻辑处理的全流程"""

    @abstractmethod
    async def prompt_structure(self) -> None:
        """模型的提示词构建"""

    @abstractmethod
    async def send_reply_message_separator(self) -> None:
        """模型响应结束最终回复的阶段"""

    @abstractmethod
    async def trigger_internal_thought(
        self,
        custom_prompt: str,
        event: GroupMessageEvent,
        send_client:SendClientBase = None,
    ) -> None:
        """系统内部触发思考的入口"""

    async def update_conduct(self, response_json: Dict, event: MessageEventEnvelope) -> None:
        """更新用户信息（通用）"""
        self.log.info(f"LLM决定更新用户信息理由:{response_json.get('reason')}")

        if user_id := response_json.get("user_id"):
            user_id = int(user_id)
        else:
            user_id = event.user_id

        if await self.user_system.update_user_info(
            user_id=user_id,
            current_info=await self.user_system.get_user_info(user_id),
            new_info_json=response_json.get("update_field"),
        ):
            self.log.info(f"用户信息更新成功!user_id:{user_id}")
        else:
            self.log.info(f"用户信息无变化无需更新!user_id:{user_id}")

    async def silence_conduct(self, response_json: Dict, event: MessageEventEnvelope) -> None:
        """保持沉默（通用）"""
        self.log.info(f"LLM决定静默理由:{response_json.get('reason')}")

    async def _resolve_image_url(
        self,
        segment: ImageSegment,
        send_client: SendClientBase | None,
    ) -> str | None:
        """解析可用于模型请求的图片 URL

        QQ 图片 CDN 链接的 ``rkey`` 签名有时效性,过期后中转服务器无法下载。
        优先通过 OneBot ``get_image`` API 以 file_id 刷新一张新鲜链接,
        确保中转能直接 fetch;刷新失败返回 ``None``,由调用方降级为文本描述。

        Args:
            segment: 图片消息段(需含 url 与 file_name/file_id)
            send_client: 发送客户端,用于刷新链接;为 None 时无法刷新

        Returns:
            新鲜可用的 http(s) 图片 URL;无法刷新返回 None
        """
        url = segment.url or (segment.file.file if segment.file else None)
        if not url or not (url.startswith("http://") or url.startswith("https://")):
            return None
        return await refresh_image_download_url(
            file_id=segment.file_name,
            send_client=send_client,
            log=self.log,
        )

    async def append_image_base64(
        self,
        message_builder: MessageBuilder,
        segment: ImageSegment,
        send_client: SendClientBase | None,
    ) -> bool:
        """下载图片并以 base64 内联进上下文,失败返回 False

        不能把 QQ CDN 链接直接交给模型:该链接形如
        ``https://multimedia.nt.qq.com.cn/download?appid=..&fileid=..``,
        一是路径无图片扩展名且带 query,网关的 image_url 校验会直接拒绝
        (``Invalid image,please use correct url or base64``);
        二是上游抓不到该链接(``Cannot fetch content from the provided URL``)。
        因此这里先本地下载并统一转码为 JPEG base64,与音频/视频的处理保持一致。

        Args:
            message_builder: 目标消息构建器
            segment: 图片消息段
            send_client: 发送客户端,用于刷新可能过期的下载链接

        Returns:
            bool: 成功内联返回 True;链接不可用或下载/转码失败返回 False,由调用方降级
        """
        new_url = await self._resolve_image_url(segment, send_client)
        if not new_url:
            return False

        converted = await url_to_image_jpeg(
            new_url,
            max_size_kb=IMAGE_INLINE_MAX_KB,
            file_name=segment.file_name,
        )
        if converted is None:
            self.log.warning(f"图片下载或转码失败,降级为文本描述: {new_url}")
            return False

        message_builder.add_image_base64(converted.data, converted.mime)
        return True

    async def append_message_segments_prompt(
        self,
        event: MessageEventEnvelope,
        message_builder: MessageBuilder,
        including_pictures: bool,
        including_audios: bool = False,
        including_videos: bool = False,
    ) -> None:
        """为当前用户输入附加结构化的消息片段"""
        segments = event.event.segments
        Segment = segments[0] if segments else None
        # 群身份 role(owner/admin/member)仅群消息 sender 携带,私聊 sender 无此字段;
        # nickname 个别实现可能缺失,回退为 QQ 号避免 KeyError 炸断整条处理链
        group_role = event.event.sender.get("role")
        nickname = event.event.sender.get("nickname") or str(event.user_id)
        message_builder.add_text(
            f"最新用户消息:\n<MESSAGE>"
            f"<user_id>{event.user_id}</user_id>"
            f"<nick_name>{nickname}</nick_name>"
            f"<group_role>{group_role or 'friend'}</group_role>"
            f"<time>{time.strftime('%Y-%m-%d %H:%M:%S')}</time>\n"
            f"<message_id>{event.event.message_id}</message_id>"
            "<user_message>"
        )

        if including_pictures:
            async def dispose_img(message: ImageSegment):
                """图片转 base64 内联(网关不接受 QQ CDN 直链),失败降级为文本描述"""
                if await self.append_image_base64(message_builder, message, event.send_client):
                    return
                if message.text_description or message.summary:
                    desc = message.text_description or message.summary
                    message_builder.add_text(f"[CQ:image,summary:{desc}]")
                else:
                    message_builder.add_text("[CQ:image,summary=图片已过期无法识别]")
        else:
            async def dispose_img(message: ImageSegment):
                if message.text_description:
                    desc = message.text_description
                else:
                    new_url = await self._resolve_image_url(message, event.send_client)
                    if new_url:
                        desc = await self.media_processor.image_to_text(new_url)
                    else:
                        desc = "图片已过期无法识别"
                    message.text_description = desc
                    self.log.info(f"图像识别文本结果:{desc}")
                message_builder.add_text(f"[CQ:image,summary:{desc}]")

        if including_audios:
            async def dispose_audio(segment: RecordSegment) -> None:
                audio_url = segment.url or segment.file.file
                result = await url_to_audio_mp3(audio_url, segment.file_name)
                if result is not None:
                    message_builder.add_audio(result.data, result.fmt)
                else:
                    self.log.warning("音频下载失败，降级为文本识别")
                    if segment.text_description:
                        desc = segment.text_description
                    else:
                        desc = await self.media_processor.audio_to_text(audio_url)
                        segment.text_description = desc
                    self.log.info(f"音频识别文本结果:{desc}")
                    message_builder.add_text(f"[CQ:record,summary:{desc}]")
        else:
            async def dispose_audio(segment: RecordSegment) -> None:
                audio_url = segment.url or segment.file.file
                if segment.text_description:
                    desc = segment.text_description
                else:
                    desc = await self.media_processor.audio_to_text(audio_url)
                    segment.text_description = desc
                    self.log.info(f"音频识别文本结果:{desc}")
                message_builder.add_text(f"[CQ:record,summary:{desc}]")

        if including_videos:
            async def dispose_video(segment: VideoSegment) -> None:
                video_url = segment.url or segment.file.file
                result = await url_to_video_mp4(video_url, segment.file_name)
                if result is not None:
                    message_builder.add_video_base64(result.data, result.mime)
                else:
                    message_builder.add_text(f"[CQ:video,file={segment.file_name or 'unknown'},summary=视频已过期无法识别]")
        else:
            async def dispose_video(segment: VideoSegment) -> None:
                video_url = segment.url or segment.file.file
                if segment.text_description:
                    desc = segment.text_description
                else:
                    desc = await self.media_processor.video_to_text(video_url)
                    segment.text_description = desc
                    self.log.info(f"视频识别文本结果:{desc}")
                message_builder.add_text(f"[CQ:video,summary:{desc}]")

        async def append_segments(segments:List[MessageSegment]) -> None:
            for segment in segments:
                if isinstance(segment, FileMessageSegment):
                    if isinstance(segment, ImageSegment):
                        await dispose_img(segment)
                        continue
                    if isinstance(segment, RecordSegment):
                        await dispose_audio(segment)
                        continue
                    if isinstance(segment, VideoSegment):
                        await dispose_video(segment)
                        continue
                    if isinstance(segment, FileSegment):
                        if segment.file_name and (file_extension := segment.file_name.split('.')[-1].lower()):
                            if file_extension in IMAGE_EXTENSIONS:
                                await dispose_img(segment)
                                continue
                            elif file_extension in AUDIO_EXTENSIONS:
                                # 音频文件伪装成语音段,复用 dispose_audio 处理链路
                                try:
                                    await dispose_audio(RecordSegment(
                                        file=segment.file,
                                        file_name=segment.file_name,
                                        url=segment.url,
                                        path=segment.path,
                                        file_size=segment.file_size,
                                    ))
                                except Exception as e:
                                    self.log.warning(f"音频文件处理失败,降级为文件名提示: {e}")
                                    message_builder.add_text(segment.__str__())
                                continue
                            elif file_extension in TEXT_EXTENSIONS:
                                message_builder.add_text(f"[CQ:file,file={segment.file_name},content={await download_text(segment.url)}]")
                                continue
                            
                message_builder.add_text(segment.__str__())

        quote_message = None

        if isinstance(Segment, ReplySegment):
            if quote_message := await event.send_client.get_msg_details(Segment.message_id):
                message_builder.add_text("<引用消息段>")
            else:
                message_builder.add_text("<引用消息段>[引用消息解析失败]</引用消息段>")

        if quote_message:
            # 首先声明被引用者身份,让模型能区分引用的是谁的消息(而不是猜成发送者自己)
            quoted_ev = quote_message.event
            quoted_sender = quoted_ev.sender if hasattr(quoted_ev, "sender") else {}
            quoted_uid = getattr(quoted_ev, "user_id", None)
            quoted_nick = quoted_sender.get("nickname") or (str(quoted_uid) if quoted_uid else "未知")
            quoted_role = quoted_sender.get("role")
            quoted_time = quoted_ev._fmt_time() if hasattr(quoted_ev, "_fmt_time") else ""
            message_builder.add_text(
                f"被引用消息 发送者:<user_id>{quoted_uid}</user_id>"
                f"<nick_name>{quoted_nick}</nick_name>"
                f"<group_role>{quoted_role or 'friend'}</group_role>"
                f"<time>{quoted_time}</time>\n"
            )
            await append_segments(quote_message.event.segments)
            message_builder.add_text("</引用消息段>")
            await append_segments(event.event.segments[1:])
        else:
            await append_segments(event.event.segments)

        message_builder.add_text("</user_message></MESSAGE>")

        if (
            len(event.event.pure_text) >= 2
            and (memory := [
                (
                    f"user:{r[0]}",
                    f"group:{r[1]}",
                    datetime.datetime.fromtimestamp(r[2]).strftime("%Y-%m-%d %H:%M:%S"),
                    r[2],
                    f"可信度:{r[3]}",
                )
                for r in await self.memory_system.query_user_recently_memory(
                    user_id=event.user_id,
                    text=event.event.pure_text,
                    limit=10,
                )
            ])
        ):
            message_builder.add_text(
                f"以下是可能相关的最近记忆片段:<recent_memory_snippet>{memory}</recent_memory_snippet>"
            )


class GroupChat(ChatBasics):
    """处理群聊天"""

    def __init__(
        self,
        llm_supervisor: LLMCoordinator,
        media_processor: MediaProcessor,
        llm_supplier: LLMConnectionManager,
        memory_system: MemorySystem,
        token_manager: TokenManager,
        chat_manager: ChatManager,
        skills_manager: SkillsManager,
        user_system: UserSystem,
        emoji_core: EmojiCore,
        tool_calls_mgr: ToolCalls,
        config: atriConfig,
        log: Logger,
    ):
        super().__init__(
            llm_supervisor=llm_supervisor,
            media_processor=media_processor,
            llm_supplier=llm_supplier,
            memory_system=memory_system,
            token_manager=token_manager,
            chat_manager=chat_manager,
            skills_manager=skills_manager,
            user_system=user_system,
            emoji_core=emoji_core,
            tool_calls_mgr=tool_calls_mgr,
            config=config,
            log=log,
        )
        model_supplier = self.supplier.connections[
            self.config.model.connect.supplier
        ]
        model_name = self.config.model.connect.model_name
        self.model_api = model_supplier.connection_object
        model_information_dict = model_supplier.model_dict[model_name]
        self.visual_sense = model_information_dict.get("visual_sense", False)
        self.audio_sense = model_information_dict.get("audio_sense", False)
        self.video_sense = model_information_dict.get("video_sense", False)
        self.emoji_file_dict = self.emoji_core.emoji_file_dict
        
        self.api_order: list[dict[str, str]] = self.config.model.standby_model
        """备用api调用list"""
        
        self.template_request_simplify = GenerationRequestSimplify(
            model_api=self.model_api,
            model=model_name,
            parameter=self.config.model.chat_parameter,
            messages=None,
            tool_json=self.tool_calls.resolve_toolset(preset="group_chat"),
            visual_sense=self.visual_sense,
            audio_sense=self.audio_sense,
        )
        
        self.decision_function:Dict[str,Coroutine[Dict]] = {
            "speak" : self.reply_conduct,
            "update" : self.update_conduct,
            "silence" : self.silence_conduct,
            # "use_tools" : self.use_tools_conduct,
        }
        
        self._user_global_context: bool = bool(self.config.model.connect.user_global_context)
        if self._user_global_context:
            self.get_context = lambda group_id,user_id : self.chat_manager.get_private_context(user_id)
        else:
            self.get_context = lambda group_id,user_id : self.chat_manager.get_group_context(group_id)
        
    async def step(
        self,
        event: MessageEventEnvelope,
        prompt: str,
        group_id: int,
    ) -> None:
        """群聊天用的json处理版的加强版本,会携带消息中图片的位置信息"""
        
        user_id = event.user_id
        uid: str = uuid.uuid4().hex
        
        self.log.info(f"[{uid}]群LLM聊天json处理")

        await event.send_client.set_msg_emoji_like(
            message_id = event.event.message_id,
            # emoji_id = 183 #表情:我最可爱
            emoji_id = 66 #爱心❤
        )
        
        message_builder: MessageBuilder = await self.prompt_structure(
            event=event,
            prompt=prompt,
            group_id=group_id,
            user_id=user_id,
            including_pictures=self.visual_sense,
            including_audios=self.audio_sense,
            including_videos=self.video_sense,
        )
        
        round_toolset = self._prepare_round_toolset()
        
        original_context:Context = await self.get_chat_context(
            group_id = group_id,
            user_id = user_id
        )#以前决策的上下文
        
        request: GenerationRequestSimplify = replace(
            self.template_request_simplify,
            cache_step=self._cache_step(uid, "group", original_context),
            align_speech_schema=self._align_speech,
            increment_messages=[message_builder.build()],
            messages=original_context.get_messages(
                inject_text=self._static_system_prompt("group_chat")
            ),
            message_data=event,
            tool_json=round_toolset,
            user_id=derive_chat_api_user_id(group_id, user_id, self._user_global_context),
        )
        
        response = await self._request_model_with_fallback_(
            request = request, 
            event = event,
            prompt = prompt, 
            uid = uid
        )

        self.log.info(f"[{uid}]模型返回json_list:\n{"".join(response.reply_text)}")

        parsed_json, raw_text = self._parse_response_json(response.reply_text)

        # 模型无视 JSON 约束直接输出纯文本时,把错误回传给模型重试
        for attempt in range(1, JSON_RETRY_MAX + 1):
            if parsed_json is not None:
                break
            self.log.warning(
                f"[{uid}]返回json解析不正确(第{attempt}次重试):{raw_text[:200]}"
            )
            request = self._append_json_reminder(request, JSON_FORMAT_REMINDER)
            response = await self._request_model_with_fallback_(
                request = request,
                event = event,
                prompt = prompt,
                uid = uid,
            )
            parsed_json, raw_text = self._parse_response_json(response.reply_text)
            self.log.info(f"[{uid}]重试后模型返回:\n{raw_text}")

        async def execute_response_json(response_json:dict):
            if decision := response_json.get("decision"):
                
                if fun := self.decision_function.get(decision):
                    
                    await fun(response_json, event)
                    
                else:
                    self.log.error(f"[{uid}]无效decision:{response_json}")
                
            else:
                self.log.error(f"[{uid}]返回json错误:{response_json}")

        if parsed_json is not None:
            for response_json in parsed_json["actions"]:
                await execute_response_json(response_json)
        else:
            # 重试耗尽仍无法解析,记录以便排查(不再静默丢弃)
            self.log.error(
                f"[{uid}]返回json解析不正确(已重试{JSON_RETRY_MAX}次),原始回复:{raw_text[:500]}"
            )

        #存储更新等,因为直接返回的是那个对象所以可以直接改变,虽然中途会有其他协程拿到这个对象改变数值但是不应堵塞其他携程的聊天
        original_context.add_user_message(f"{prompt}\n最新用户消息:{event.llm_formatted_message}")
        original_context.extend(
            [msg for msg in response.messages if msg["role"] in ["assistant", "tool"]]
        )
        
        if response.reasoning_content:
            self.log.info(f"[{uid}]推理内容:\n{"".join(response.reasoning_content)}")
        
        self.log.info(f"[{uid}]结束json处理!")
        
        if total_tokens := response.metadata.get("total_tokens"):
            original_context.total_tokens = total_tokens#更新tiken计数
            self._log_cache_hit(uid, response, self.log)
            try:
                await self.token_manager.record_token_usage(
                    user_id=event.user_id,
                    group_id=event.group_id,
                    prompt_tokens=response.metadata.get("prompt_tokens", 0),
                    completion_tokens=response.metadata.get("completion_tokens", 0),
                    total_tokens=total_tokens,
                    model_name=response.model,
                    cached_tokens=self._cache_hit_tokens(response)
                )
            except Exception as e:
                self.log.error(f"[{uid}]记录token使用失败: {e}")
        else:
            original_context.total_tokens = original_context.count_estimate_tokens()
        
        if self._history_high:
            await compact_history(original_context, self._history_high, self.memory_system.summarize_context, self.log, uid)
        elif truncated_context := original_context.record_validity_check():
            try:
                if summarize_context := await self.memory_system.summarize_context(str(truncated_context)):
                    original_context.messages.insert(
                        0,
                        {"role": "assistant", "content":  summarize_context[:3000]}#简单做一个限制让这个不要太长
                    )
                    self.log.info(f"[{uid}]聊天上下文总结完成{user_id}消息:{summarize_context}")
                else:
                    self.log.info(f"[{uid}]聊天上下文总结{user_id}消息为none")
            except Exception as e:
                self.log.exception(f"[{uid}]聊天上下文信息总结出现了错误:{e}")

    async def trigger_internal_thought(
        self,
        custom_prompt: str,
        event: OneBotMessageEvent,
        send_client: SendClientBase = None,
    ) -> None:
        """系统内部触发思考的入口

        Args:
            custom_prompt: 触发提示词
            event: OneBotMessageEvent
            send_client: 发送客户端，必须传入
        """
        uid: str = uuid.uuid4().hex
        self.log.info(f"[{uid}]群LLM事件通知触发处理")

        group_id = event.group_id
        user_id = event.user_id or None

        message_builder = MessageBuilder()

        await self.chat_manager.add_group_messages_builder(
            group_id=group_id,
            builder=message_builder,
            including_pictures=self.visual_sense,
            including_audios=self.audio_sense,
            including_videos=self.video_sense,
            send_client=event.send_client,
        )
        # 待发现工具/skills 已前置到 system(见下方 group_static_system 组装)
        # 决策提示内嵌群号,放增量消息以保持 system 跨场景一致(前缀缓存)
        message_builder.add_text(
            self.build_prompt.group_static_context(
                group_id=group_id,
                else_prompt=self.emoji_core.prompt,
            )
        )
        
        prompt = custom_prompt
        if user_id:
            prompt += (
                f"\n触发定时消息用户:<user_id>{user_id}</user_id>"
                f"<current_user_info>{await self.user_system.get_user_info(user_id)}</current_user_info>"
            )
        
        message_builder.add_text(
            self.build_prompt.trigger_prompt(prompt)
        )

        if user_id:
            #如果一个user触发了定时，那么应该在他的上下文消息里
            original_context = await self.get_chat_context(
                group_id = group_id,
                user_id = user_id
            )
        else:
            # 群级上下文:取其 chat_context(Context),并注入群聊静态 system 段
            group_context = await self.chat_manager.get_group_context(group_id)
            original_context = group_context.chat_context

        group_static_system = self._static_system_prompt("group_chat")

        round_toolset = self._prepare_round_toolset()

        request: GenerationRequestSimplify = replace(
            self.template_request_simplify,
            cache_step=self._cache_step(uid, "scheduled", original_context),
            align_speech_schema=self._align_speech,
            increment_messages=[message_builder.build()],
            messages=original_context.get_messages(inject_text=group_static_system),
            message_data=event,
            tool_json=round_toolset,
            user_id=derive_chat_api_user_id(group_id, user_id, self._user_global_context),
        )
        
        response = await self._request_model_with_fallback_(
            request = request, 
            event = event,
            prompt = prompt, 
            uid = uid
        )

        self.log.info(f"[{uid}]模型返回json_list:\n{"".join(response.reply_text)}")

        parsed_json, raw_text = self._parse_response_json(response.reply_text)

        for attempt in range(1, JSON_RETRY_MAX + 1):
            if parsed_json is not None:
                break
            self.log.warning(
                f"[{uid}]返回json解析不正确(第{attempt}次重试):{raw_text[:200]}"
            )
            request = self._append_json_reminder(request, JSON_FORMAT_REMINDER)
            response = await self._request_model_with_fallback_(
                request=request,
                event=event,
                prompt=prompt,
                uid=uid,
            )
            parsed_json, raw_text = self._parse_response_json(response.reply_text)
            self.log.info(f"[{uid}]重试后模型返回:\n{raw_text}")

        if parsed_json is not None:
            for action in parsed_json["actions"]:
                action: dict[str, str | int]
                if decision := action.get("decision"):
                    if fun := self.decision_function.get(decision):
                        await fun(action, event)
                    else:
                        self.log.error(f"[{uid}]无效decision:{action}")
                else:
                    self.log.error(f"[{uid}]返回json错误:{action}")
        else:
            self.log.error(
                f"[{uid}]返回json解析不正确(已重试{JSON_RETRY_MAX}次),原始回复:{raw_text[:500]}"
            )

        original_context.add_user_message(prompt)
        original_context.extend(
            [msg for msg in response.messages if msg["role"] in ["assistant", "tool"]]
        )
        
        if response.reasoning_content:
            self.log.info(f"[{uid}]推理内容:\n{"".join(response.reasoning_content)}")
        
        self.log.info(f"[{uid}]结束json处理!")
        
        if total_tokens := response.metadata.get("total_tokens"):
            original_context.total_tokens = total_tokens#更新tiken计数
            self._log_cache_hit(uid, response, self.log)
            try:
                await self.token_manager.record_token_usage(
                    user_id=event.user_id,
                    group_id=event.group_id,
                    prompt_tokens=response.metadata.get("prompt_tokens", 0),
                    completion_tokens=response.metadata.get("completion_tokens", 0),
                    total_tokens=total_tokens,
                    model_name=response.model,
                    cached_tokens=self._cache_hit_tokens(response)
                )
            except Exception as e:
                self.log.error(f"[{uid}]记录token使用失败: {e}")
        else:
            original_context.total_tokens = original_context.count_estimate_tokens()
            
        if self._history_high:
            await compact_history(original_context, self._history_high, self.memory_system.summarize_context, self.log, uid)
        elif truncated_context := original_context.record_validity_check():
            try:
                if summarize_context := await self.memory_system.summarize_context(str(truncated_context)):
                    original_context.messages.insert(
                        0,
                        {"role": "assistant", "content":  summarize_context[:3000]}#简单做一个限制让这个不要太长
                    )
                    self.log.info(f"[{uid}]聊天上下文总结完成{user_id}消息:{summarize_context}")
                else:
                    self.log.info(f"[{uid}]聊天上下文总结{user_id}消息为none")
            except Exception as e:
                self.log.exception(f"[{uid}]聊天上下文信息总结出现了错误:{e}")

    
    async def prompt_structure(
        self,
        event: MessageEventEnvelope,
        prompt: str,
        group_id: int,
        user_id: int,
        including_pictures: bool = False,
        including_audios: bool = False,
        including_videos: bool = False,
    ) -> MessageBuilder:
        """构建提示结构

        Args:
            event: 当前传入的聊天消息事件
            prompt: 主要的决策提示文本
            group_id: 当前群组ID
            user_id: 当前用户ID
            including_pictures: 目标模型是否能够接收图像
            including_audios: 目标模型是否能够接收音频
            including_videos: 目标模型是否能够接收视频

        Returns:
            MessageBuilder: 包含组装好的提示负载的构建器
        """
        message_builder = MessageBuilder()

        await self.chat_manager.add_group_messages_builder(
            group_id=group_id,
            builder=message_builder,
            including_pictures=including_pictures,
            including_audios=including_audios,
            including_videos=including_videos,
            send_client=event.send_client,
            exclude_message_id=event.event.message_id,
        )
        # 待发现工具/skills 已前置到 system(_static_system_prompt),增量消息不再携带
        # 决策提示内嵌群号,放这里可让 system 跨群/跨私聊保持逐字节一致(前缀缓存)
        message_builder.add_text(
            self.build_prompt.group_static_context(
                group_id=group_id,
                else_prompt=self.emoji_core.prompt,
            )
        )

        await self.append_message_segments_prompt(
            event,
            message_builder,
            including_pictures,
            including_audios,
            including_videos,
        )
        message_builder.add_text(
            f"<current_user_info>{await self.user_system.get_user_info(user_id)}</current_user_info>"
        )
        message_builder.add_text(
            self.build_prompt.trigger_prompt(prompt)
        )

        return message_builder

    async def append_message_segments_prompt(
        self, 
        event: MessageEventEnvelope,
        message_builder: MessageBuilder,
        including_pictures: bool,
        including_audios: bool = False,
        including_videos: bool = False,
    ) -> None:
        """为当前用户输入附加结构化的消息片段

        Args:
            event: 当前传入的聊天消息事件
            message_builder: 用于附加内容的提示构建器
            including_pictures: 目标模型是否能够接收图像
            including_audios: 目标模型是否能够接收音频
            including_videos: 目标模型是否能够接收视频
        """
        
        Segment = event.event.segments[0] if event.event.segments else None

        message_builder.add_text(
            f"最新用户消息:\n<MESSAGE>"
            f"<user_id>{event.user_id}</user_id>"
            f"<nick_name>{event.event.sender['nickname']}</nick_name>"
            f"<group_role>{event.event.sender['role']}</group_role>"
            f"<time>{time.strftime('%Y-%m-%d %H:%M:%S')}</time>\n"
            f"<message_id>{event.event.message_id}</message_id>"
            "<user_message>"
        )
        
        if including_pictures:
            async def dispose_img(message:ImageSegment):
                """图片转 base64 内联(网关不接受 QQ CDN 直链),失败降级为文本描述"""
                if await self.append_image_base64(message_builder, message, event.send_client):
                    return
                if message.text_description or message.summary:
                    desc = message.text_description or message.summary
                    message_builder.add_text(f"[CQ:image,summary:{desc}]")
                else:
                    message_builder.add_text("[CQ:image,summary=图片已过期无法识别]")
        else:
            async def dispose_img(message:ImageSegment):
                """交给其他模型识别图像转换文字"""
                if message.text_description:
                    desc = message.text_description
                else:
                    new_url = await self._resolve_image_url(message, event.send_client)
                    if new_url:
                        desc = await self.media_processor.image_to_text(new_url)
                    else:
                        desc = "图片已过期无法识别"
                    message.text_description = desc
                    self.log.info(f"输入图片描述:{desc}]")
                message_builder.add_text(f"[CQ:image,summary:{desc}]")

        if including_audios:
            async def dispose_audio(segment: RecordSegment) -> None:
                """直接将音频以 mp3 base64 嵌入，下载失败时降级为文本识别"""
                audio_url = segment.url or segment.file.file
                result = await url_to_audio_mp3(audio_url, segment.file_name)
                if result is not None:
                    message_builder.add_audio(result.data, result.fmt)
                else:
                    self.log.warning("音频下载失败，降级为文本识别")
                    if segment.text_description:
                        desc = segment.text_description
                    else:
                        desc = await self.media_processor.audio_to_text(audio_url)
                        segment.text_description = desc
                    message_builder.add_text(f"[CQ:record,summary:{desc}]")
        else:
            async def dispose_audio(segment: RecordSegment) -> None:
                """交给其他模型将音频转为文字"""
                audio_url = segment.url or segment.file.file
                if segment.text_description:
                    desc = segment.text_description
                else:
                    desc = await self.media_processor.audio_to_text(audio_url)
                    segment.text_description = desc
                    self.log.info(f"音频识别:{desc}]")
                message_builder.add_text(f"[CQ:record,summary:{desc}]")

        if including_videos:
            async def dispose_video(segment: VideoSegment) -> None:
                """将视频转为 mp4 base64,下载失败时降级为文本描述"""
                video_url = segment.url or segment.file.file
                result = await url_to_video_mp4(video_url, segment.file_name)
                if result is not None:
                    message_builder.add_video_base64(result.data, result.mime)
                else:
                    message_builder.add_text(f"[CQ:video,file={segment.file_name or 'unknown'},summary=视频已过期无法识别]")
        else:
            async def dispose_video(segment: VideoSegment) -> None:
                """交给其他模型将视频转为文字"""
                video_url = segment.url or segment.file.file
                if segment.text_description:
                    desc = segment.text_description
                else:
                    desc = await self.media_processor.video_to_text(video_url)
                    segment.text_description = desc
                    self.log.info(f"视频识别结果:{desc}")
                message_builder.add_text(f"[CQ:video,summary:{desc}]")

        async def append_segments(segments) -> None:
            """用来统一处理对各种不同类型的消息段的加入"""
            for segment in segments:
                if isinstance(segment, FileMessageSegment):
                    if isinstance(segment, ImageSegment):
                        await dispose_img(segment)
                        continue
                    if isinstance(segment, RecordSegment):
                        await dispose_audio(segment)
                        continue
                    if isinstance(segment, VideoSegment):
                        await dispose_video(segment)
                        continue
                    if isinstance(segment, FileSegment):
                        if segment.file_name and (file_extension := segment.file_name.split('.')[-1].lower()):
                            if file_extension in IMAGE_EXTENSIONS:
                                await dispose_img(segment)
                                continue
                            elif file_extension in AUDIO_EXTENSIONS:
                                # 音频文件伪装成语音段,复用 dispose_audio 处理链路
                                try:
                                    await dispose_audio(RecordSegment(
                                        file=segment.file,
                                        file_name=segment.file_name,
                                        url=segment.url,
                                        path=segment.path,
                                        file_size=segment.file_size,
                                    ))
                                except Exception as e:
                                    self.log.warning(f"音频文件处理失败,降级为文件名提示: {e}")
                                    message_builder.add_text(segment.__str__())
                                continue
                            elif file_extension in TEXT_EXTENSIONS:
                                message_builder.add_text(f"[CQ:file,file={segment.file_name},content={await download_text(segment.url)}]")
                                continue
                
                message_builder.add_text(segment.__str__())
        
        quote_message = None
        
        if isinstance(Segment,ReplySegment):
            if quote_message := await event.send_client.get_msg_details(Segment.message_id):
                message_builder.add_text("<引用消息段>")
        
        if quote_message:
            # 首先声明被引用者身份,让模型能区分引用的是谁的消息(而不是猜成发送者自己)
            quoted_ev = quote_message.event
            quoted_sender = quoted_ev.sender if hasattr(quoted_ev, "sender") else {}
            quoted_uid = getattr(quoted_ev, "user_id", None)
            quoted_nick = quoted_sender.get("nickname") or (str(quoted_uid) if quoted_uid else "未知")
            quoted_role = quoted_sender.get("role")
            quoted_time = quoted_ev._fmt_time() if hasattr(quoted_ev, "_fmt_time") else ""
            message_builder.add_text(
                f"被引用消息 发送者:<user_id>{quoted_uid}</user_id>"
                f"<nick_name>{quoted_nick}</nick_name>"
                f"<group_role>{quoted_role or 'friend'}</group_role>"
                f"<time>{quoted_time}</time>\n"
            )
            await append_segments(quote_message.event.segments)
            
            message_builder.add_text("</引用消息段>")
            
            await append_segments(event.event.segments[1:])

        else:
            await append_segments(event.event.segments)
        
        message_builder.add_text("</user_message></MESSAGE>")
        
        if memory := [
            (
                f"user:{r[0]}",
                f"group:{r[1]}",
                datetime.datetime.fromtimestamp(r[2]).strftime("%Y-%m-%d %H:%M:%S"),
                r[2],
                f"可信度:{r[3]}"
            ) 
            for r in await self.memory_system.query_recently_memory(
                text = event.event.pure_text,
                limit = 10
            )
        ] if len(event.event.pure_text) >= 5 else False:#文本长度要大于一个值不然大概率没什么意义
            message_builder.add_text(f"以下是可能相关的最近记忆片段:<recent_memory_snippet>{memory}</recent_memory_snippet>")
    
    async def reply_conduct(self, response_json:Dict, event:MessageEventEnvelope)->None:
        
        self.log.info(f"LLM决定回复消息理由:{response_json.get("reason")}")
        group_id = event.group_id
        
        chat_condition =await self.chat_manager.get_group_LLM_decision_parameters(group_id)
        
        #更新参数
        since = chat_condition.get_seconds_since_llm_time()
        await chat_condition.update_last_time()
        
        await self.send_reply_message_separator(
            chat_text_list = response_json.get("content",[]),
            message_id = response_json.get("reply_message_id"),
            group_id = group_id,
            since_llm = since,
            send_client=event.send_client,
        )
    
    async def use_tools_conduct(self, response_json:Dict, event:MessageEventEnvelope)->None:
        self.log.info(f"LLM决定调用工具理由:{response_json.get("reason")}")

    async def _request_model_with_fallback_(
        self,
        request: GenerationRequestSimplify,
        event: MessageEventEnvelope,
        prompt: str,
        uid: str
    ) -> GenerationResponse:
        """尝试模型请求,失败时自动降级到配置的备用API

        Args:
            request (GenerationRequestSimplify): 请求体
            event (MessageEventEnvelope): 原始消息事件
            prompt (str): 响应提示词
            uid (str): 唯一响应的标识

        Returns:
            GenerationResponse: 回复
        """
        try:
            return await self.model_api_supervisor.run(request)

        except LLMSRequestFailed as e:
            self.log.exception(f"[{uid}]群聊天调用工具中途出现了错误:{e}\n尝试备用api!")
            request.generation_response = e.get_response()
            
        except Exception as e:
            self.log.exception(f"[{uid}]群聊天出现了错误:{e}\n尝试备用api!")
            
        opposite_structure_increment_messages = None
        request.model_api = None
        request.parameter = { #一个绝大多数模型可用的通用配置
            "temperature":0.1,
            "top_p":0.9,
            "max_tokens": 8192,
            "tool_choice": "auto"
        }
        
        for parameter in self.api_order:
            
            supplier = parameter["supplier"]
            model_name = parameter["model_name"]
            self.log.info(f"正在使用备用api,来自{parameter}")

            model_info = self.supplier.get_model_information(supplier, model_name)
            visual_sense: bool = model_info.get("visual_sense", False)
            audio_sense: bool = model_info.get("audio_sense", False)

            if visual_sense == self.visual_sense:#只考虑图像的情况
                new_request = replace(
                    request,
                    model=model_name,
                    supplier_name=supplier,
                    visual_sense=visual_sense,
                    audio_sense=audio_sense,
                )
            else:
                if not opposite_structure_increment_messages:
                    #没有缓存重新构建消息
                    message_builder = await self.prompt_structure(
                        event=event,
                        prompt=prompt,
                        group_id=event.group_id,
                        user_id=event.user_id,
                        including_pictures=visual_sense,
                    )
                    
                    opposite_structure_increment_messages = [message_builder.build()]

                new_request = replace(
                    request,
                    model=model_name,
                    supplier_name=supplier,
                    increment_messages=opposite_structure_increment_messages,
                    visual_sense=visual_sense,
                    audio_sense=audio_sense,
                )

            try:
                return await self.model_api_supervisor.run(new_request)
            except Exception as e:
                self.log.error(f"[{uid}]备用api{parameter}出现了错误!:{e}")

        self.log.error(f"[{uid}]所有备用api出现错误!")
        raise ValueError(f"[{uid}]所有备用api出现错误!出现这个错误请联系管理员！不要再尝试使用了")


    async def get_chat_context(self, group_id:int, user_id:int)->Context:
        """获取需要的聊天

        Args:
            group_id (int): 群号
            user_id (int): 用户id

        Returns:
            Context: 上下文
        """
        return (await self.get_context(group_id,user_id)).chat_context
    
    async def send_reply_message_separator(
        self,
        chat_text_list: List[str] | str,
        group_id: int,
        since_llm: float,
        message_id: int = None,
        send_client:SendClientBase = None,
    ) -> None:
        """发送群文本消息，支持表情标签

        Args:
            chat_text_list (List[str]): 要解析发送的文本list
            group_id (int): 群号
            message_id (int): 回复引用消息的id
            since_llm (float): 距离上一次llm发言时间
            send_client: SendClientBase 发送客户端，必须传入
        """

        if not chat_text_list:
            return

        if (
            since_llm >= LLM_COOLDOWN_THRESHOLD 
            and len(chat_text_list) <= MAX_SINGLE_MESSAGE_LENGTH
            and len("".join(chat_text_list)) <= STRING_LENGTH_LIMIT
            # or MESSAGE_DELIMITER in chat_text
        ):
            #分条发送
            await self.emoji_core.send_list_with_emoji_fallback(
                text_list=chat_text_list,
                emoji_dict=self.emoji_file_dict,
                send_func=lambda msg: send_client.send_group_msg(group_id, msg),
                reply_id=message_id,
                delay=MESSAGE_DELAY,
            )
            return

        else:
            #合并发送
            text = chat_text_list if isinstance(chat_text_list, str) else "\n".join(chat_text_list)
            await self.emoji_core.send_with_emoji_fallback(
                text=text,
                emoji_dict=self.emoji_file_dict,
                send_func=lambda msg: send_client.send_group_msg(group_id, msg),
                reply_id=message_id,
            )
            return


class PrivateChat(ChatBasics):
    """处理私聊天"""

    def __init__(
        self,
        llm_supervisor: LLMCoordinator,
        media_processor: MediaProcessor,
        llm_supplier: LLMConnectionManager,
        memory_system: MemorySystem,
        token_manager: TokenManager,
        chat_manager: ChatManager,
        skills_manager: SkillsManager,
        user_system: UserSystem,
        emoji_core: EmojiCore,
        tool_calls_mgr: ToolCalls,
        config: atriConfig,
        log: Logger,
    ):
        super().__init__(
            llm_supervisor=llm_supervisor,
            media_processor=media_processor,
            llm_supplier=llm_supplier,
            memory_system=memory_system,
            token_manager=token_manager,
            chat_manager=chat_manager,
            skills_manager=skills_manager,
            user_system=user_system,
            emoji_core=emoji_core,
            tool_calls_mgr=tool_calls_mgr,
            config=config,
            log=log,
        )

        model_supplier = self.supplier.connections[
            self.config.model.connect.supplier
        ]
        model_name = self.config.model.connect.model_name
        self.model_api = model_supplier.connection_object
        model_information_dict = model_supplier.model_dict[model_name]
        self.visual_sense = model_information_dict.get("visual_sense", False)
        self.audio_sense = model_information_dict.get("audio_sense", False)
        self.video_sense = model_information_dict.get("video_sense", False)
        self.emoji_file_dict = self.emoji_core.emoji_file_dict

        self.api_order: list[dict[str, str]] = self.config.model.standby_model

        self.template_request_simplify = GenerationRequestSimplify(
            model_api=self.model_api,
            model=model_name,
            parameter=self.config.model.chat_parameter,
            messages=None,
            tool_json=self.tool_calls.resolve_toolset(preset="private_chat"),
            visual_sense=self.visual_sense,
            audio_sense=self.audio_sense,
        )

    async def step(self, event: MessageEventEnvelope, prompt: str) -> None:
        """私聊 LLM 处理全流程"""
        user_id = event.user_id
        uid: str = uuid.uuid4().hex

        self.log.info(f"[{uid}]私聊LLM聊天json处理 user:{user_id}")

        message_builder: MessageBuilder = await self.prompt_structure(
            event=event,
            prompt=prompt,
            user_id=user_id,
            including_pictures=self.visual_sense,
            including_audios=self.audio_sense,
            including_videos=self.video_sense,
        )

        private_context_obj = await self.chat_manager.get_private_context(user_id)
        original_context: Context = private_context_obj.chat_context

        round_toolset = self._prepare_round_toolset()

        request: GenerationRequestSimplify = replace(
            self.template_request_simplify,
            cache_step=self._cache_step(uid, "private", original_context),
            align_speech_schema=self._align_speech,
            increment_messages=[message_builder.build()],
            messages=original_context.get_messages(
                inject_text=self._static_system_prompt("private_chat")
            ),
            message_data=event,
            tool_json=round_toolset,
            user_id=derive_chat_api_user_id(None, user_id, True),
        )

        response = await self._request_model_with_fallback_private_(
            request=request,
            event=event,
            prompt=prompt,
            uid=uid,
        )

        self.log.info(f"[{uid}]私聊模型返回json_list:\n{''.join(response.reply_text)}")

        parsed_json, raw_text = self._parse_response_json(response.reply_text)

        for attempt in range(1, JSON_RETRY_MAX + 1):
            if parsed_json is not None:
                break
            self.log.warning(
                f"[{uid}]返回json解析不正确(第{attempt}次重试):{raw_text[:200]}"
            )
            request = self._append_json_reminder(request, JSON_FORMAT_REMINDER)
            response = await self._request_model_with_fallback_private_(
                request=request,
                event=event,
                prompt=prompt,
                uid=uid,
            )
            parsed_json, raw_text = self._parse_response_json(response.reply_text)
            self.log.info(f"[{uid}]重试后模型返回:\n{raw_text}")

        if parsed_json is not None:
            for action in parsed_json["actions"]:
                action: dict[str, str | int]
                if decision := action.get("decision"):
                    if decision == "speak":
                        await self._private_speak_conduct(action, event)
                    elif decision == "update":
                        await self.update_conduct(action, event)
                    elif decision == "silence":
                        await self.silence_conduct(action, event)
                    else:
                        self.log.error(f"[{uid}]无效decision:{action}")
                else:
                    self.log.error(f"[{uid}]返回json错误:{action}")
        else:
            self.log.error(
                f"[{uid}]返回json解析不正确(已重试{JSON_RETRY_MAX}次),原始回复:{raw_text[:500]}"
            )

        original_context.add_user_message(f"{prompt}\n{event.llm_formatted_message}")
        original_context.extend(
            [msg for msg in response.messages if msg["role"] in ["assistant", "tool"]]
        )

        if response.reasoning_content:
            self.log.info(f"[{uid}]推理内容:\n{''.join(response.reasoning_content)}")

        self.log.info(f"[{uid}]私聊json处理结束!")

        if total_tokens := response.metadata.get("total_tokens"):
            original_context.total_tokens = total_tokens
            self._log_cache_hit(uid, response, self.log)
            try:
                await self.token_manager.record_token_usage(
                    user_id=event.user_id,
                    group_id=event.group_id,
                    prompt_tokens=response.metadata.get("prompt_tokens", 0),
                    completion_tokens=response.metadata.get("completion_tokens", 0),
                    total_tokens=total_tokens,
                    model_name=response.model,
                    cached_tokens=self._cache_hit_tokens(response)
                )
            except Exception as e:
                self.log.error(f"[{uid}]记录token使用失败: {e}")
        else:
            original_context.total_tokens = original_context.count_estimate_tokens()

        if self._history_high:
            await compact_history(original_context, self._history_high, self.memory_system.summarize_context, self.log, uid)
        elif truncated_context := original_context.record_validity_check():
            try:
                if summarize_context := await self.memory_system.summarize_context(str(truncated_context)):
                    original_context.messages.insert(
                        0,
                        {"role": "assistant", "content": summarize_context[:3000]},
                    )
                    self.log.info(f"[{uid}]私聊上下文总结完成 user:{user_id} 消息:{summarize_context}")
                else:
                    self.log.info(f"[{uid}]私聊上下文总结为none user:{user_id}")
            except Exception as e:
                self.log.exception(f"[{uid}]私聊上下文信息总结出现了错误:{e}")

    async def trigger_internal_thought(
        self,
        custom_prompt: str,
        user_id: int,
        group_id: int | None = None,
    ) -> None:
        """系统内部触发思考的入口"""
        raise ValueError("未实现~")

    async def prompt_structure(
        self,
        event: MessageEventEnvelope,
        prompt: str,
        user_id: int,
        including_pictures: bool,
        including_audios: bool = False,
        including_videos: bool = False,
    ) -> MessageBuilder:
        """构建私聊提示结构"""
        message_builder = MessageBuilder()

        await self.append_message_segments_prompt(
            event,
            message_builder,
            including_pictures,
            including_audios,
            including_videos,
        )
        # 待发现工具/skills 已前置到 system(_static_system_prompt),增量消息不再携带
        # 决策提示内嵌用户号,放这里可让 system 跨群/跨私聊保持逐字节一致(前缀缓存)
        message_builder.add_text(
            self.build_prompt.private_static_context(
                user_id=user_id,
                else_prompt=self.emoji_core.prompt,
            )
        )
        message_builder.add_text(
            f"<current_user_info>{await self.user_system.get_user_info(user_id)}</current_user_info>"
        )
        message_builder.add_text(
            self.build_prompt.trigger_prompt(prompt)
        )
        return message_builder

    async def _private_speak_conduct(self, response_json: Dict, event: MessageEventEnvelope) -> None:
        """发送消息决定"""
        self.log.info(f"私聊LLM决定回复 理由:{response_json.get('reason')}")
        await self.send_reply_message_separator(
            chat_text_list=response_json.get("content", []),
            user_id=event.user_id,
            send_client=event.send_client,
            reply_message_id=response_json.get("reply_message_id"),
        )

    async def send_reply_message_separator(
        self,
        chat_text_list: List[str],
        user_id: int,
        send_client:SendClientBase = None,
        reply_message_id: int | None = None,
    ) -> None:
        """发送私聊文本消息，支持表情标签与引用回复"""

        if not chat_text_list:
            return

        # 引用回复:首段消息拼 reply 段后发送(与群聊 send_group_reply_msg 语义对齐)
        if reply_message_id is not None:
            await send_client.send_private_msg(
                user_id=user_id,
                message=[
                    {"type": "reply", "data": {"id": reply_message_id}},
                    {"type": "text", "data": {"text": chat_text_list[0]}},
                ],
            )
            chat_text_list = list(chat_text_list[1:])
            if not chat_text_list:
                return

        if (
            len(chat_text_list) <= MAX_SINGLE_MESSAGE_LENGTH
            and len("".join(chat_text_list)) <= STRING_LENGTH_LIMIT
        ):
            await self.emoji_core.send_list_with_emoji_fallback(
                text_list=chat_text_list,
                emoji_dict=self.emoji_file_dict,
                send_func=lambda msg: send_client.send_private_msg(user_id=user_id, message=msg),
                delay=MESSAGE_DELAY,
            )
        else:
            await self.emoji_core.send_with_emoji_fallback(
                text="\n".join(chat_text_list),
                emoji_dict=self.emoji_file_dict,
                send_func=lambda msg: send_client.send_private_msg(user_id=user_id, message=msg),
            )

    async def _request_model_with_fallback_private_(
        self,
        request: GenerationRequestSimplify,
        event: MessageEventEnvelope,
        prompt: str,
        uid: str,
    ) -> GenerationResponse:
        """尝试模型请求,失败时自动降级到配置的备用API"""
        try:
            return await self.model_api_supervisor.run(request)
        except LLMSRequestFailed as e:
            self.log.exception(f"[{uid}]私聊调用出现错误:{e}\n尝试备用api!")
            request.generation_response = e.get_response()
        except Exception as e:
            self.log.exception(f"[{uid}]私聊出现了错误:{e}\n尝试备用api!")

        opposite_structure_increment_messages = None
        request.model_api = None
        request.parameter = {
            "temperature": 0.1,
            "top_p": 0.9,
            "max_tokens": 8192,
            "tool_choice": "auto",
        }

        for parameter in self.api_order:
            supplier = parameter["supplier"]
            model_name = parameter["model_name"]
            self.log.info(f"[{uid}]私聊正在使用备用api: {parameter}")

            model_info = self.supplier.get_model_information(supplier, model_name)
            visual_sense: bool = model_info.get("visual_sense", False)
            audio_sense: bool = model_info.get("audio_sense", False)

            if visual_sense == self.visual_sense:
                new_request = replace(
                    request,
                    model=model_name,
                    supplier_name=supplier,
                    visual_sense=visual_sense,
                    audio_sense=audio_sense,
                )
            else:
                if not opposite_structure_increment_messages:
                    message_builder = await self.prompt_structure(
                        event=event,
                        prompt=prompt,
                        user_id=event.user_id,
                        including_pictures=visual_sense,
                    )
                    opposite_structure_increment_messages = [message_builder.build()]

                new_request = replace(
                    request,
                    model=model_name,
                    supplier_name=supplier,
                    increment_messages=opposite_structure_increment_messages,
                    visual_sense=visual_sense,
                    audio_sense=audio_sense,
                )

            try:
                return await self.model_api_supervisor.run(new_request)
            except Exception as e:
                self.log.error(f"[{uid}]私聊备用api{parameter}出现了错误!:{e}")

        self.log.error(f"[{uid}]私聊所有备用api出现错误!")
        raise ValueError(f"[{uid}]私聊所有备用api出现错误!")