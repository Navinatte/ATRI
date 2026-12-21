import asyncio
import json
from collections.abc import Mapping
from typing import Any, AsyncGenerator, Dict, List, overload

import aiohttp
from aiohttp.resolver import AsyncResolver

from atribot.common_utils.llm_request_headers import resolve_request_headers
from atribot.LLMchat.model_api.cache_probe import observe_post
from atribot.LLMchat.model_api.llm_types import ChatCompletionChunk
from atribot.LLMchat.model_api.model_api_basics import model_api_basics, sanitize_payload
from atribot.LLMchat.model_api.stream_processor import StreamProcessor, _extract_stream_error


class universal_ai_api(model_api_basics,StreamProcessor):
    """通用异步AI API"""
    
    def __init__(
        self, 
        api_key = "", 
        base_url = "https://api.deepseek.com/chat/completions", 
        tools = None,
        extra_headers: Mapping[str, Any] | None = None,
        send_user_id_in_body: bool = False,
    ):
        super().__init__(api_key=api_key, base_url=base_url, extra_headers=extra_headers)

        self.send_user_id_in_body = send_user_id_in_body
        """是否把 user_id 写入请求体

        user_id 不是 OpenAI 标准字段（标准字段是 user），多数网关会忽略它，
        部分网关（如 OpenCode 转发到 Google）会直接 400：
            user_id: cannot be represented by google
        因此默认不发送；仅在确认上游支持时通过 supplier_config 的
        ``"user_id_in_body": true`` 开启。缓存/会话隔离依赖的是
        x-opencode-session 请求头，与请求体无关。
        """
        
        self.headers = {
            'Accept': 'application/json',
            'Authorization': f'Bearer {api_key}'
        }
        """请求头"""
        
        self.base_url = base_url
        if tools:
            self.tools = tools
        else:
            self.tools = []
        """模型可能会调用的 tool 的列表。最多支持 128 个 function。"""
        self.client = None
        
    @classmethod
    async def create(
        cls,
        api_key: str,
        base_url: str,
        tools: list = None,
        extra_headers: Mapping[str, Any] | None = None,
        send_user_id_in_body: bool = False,
    ):
        """推荐初始化的方法"""
        instance = cls(
            api_key=api_key,
            base_url=base_url,
            tools=tools,
            extra_headers=extra_headers,
            send_user_id_in_body=send_user_id_in_body,
        )
        await instance.initialize()
        
        return instance
    
    async def initialize(self):
        """
        异步初始化方法
        """
        if self.client is None:
            self.client = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(
                limit=100,                  # 最大连接数
                limit_per_host=5,           # 单主机保持连接数
                force_close=False,          # 允许keepalive
                enable_cleanup_closed=True, # 自动清理关闭连接
                keepalive_timeout=20,       # keepalive超时
                resolver=AsyncResolver(
                    nameservers=['8.8.8.8', '8.8.4.4', '114.114.114.114'] #DNS相关
                )
            ),
            timeout=aiohttp.ClientTimeout(total=180, connect=20),  # 总超时设置
            headers=self.headers
        )
        
    async def close(self):
        """异步关闭客户端"""
        await self.client.close()

    def build_request_headers(
        self,
        user_id: str | int | None = None,
        headers: Mapping[str, Any] | None = None,
    ) -> Dict[str, str]:
        """生成本次请求的额外请求头

        Args:
            user_id: 请求侧 user_id，用于解析自定义头里的占位符
            headers: 调用方本次传入的覆盖值；同名覆盖配置值，None/空串表示移除

        Returns:
            Dict[str, str]: 额外的请求头；无自定义头时为空字典
        """
        return resolve_request_headers(
            self.extra_headers,
            user_id=user_id,
            overrides=headers,
        )

    async def _client_post(
        self,
        data:Dict,
        headers: Mapping[str, Any] | None = None,
        user_id: str | int | None = None,
    )->Dict:
        max_retries = 3
        retry_delay = 0.5
        data = sanitize_payload(data)
        request_headers = self.build_request_headers(user_id, headers) or None
        for attempt in range(max_retries):
            try:
                async with observe_post(self.log, data, request_headers, attempt) as observe, self.client.post(
                    self.base_url,
                    headers=request_headers,
                    json=data, 
                    # proxy='http://127.0.0.1:7890' # 代理
                ) as response:
                    try:
                        # self.log.debug(await response.text()) # 调试用
                        response_json: Dict = await response.json()
                    except aiohttp.ContentTypeError:
                        # 处理返回头不是 application/json 但内容是 json 的情况
                        response_json = json.loads(await response.text())

                    if observe:
                        observe(response_json)
                    if response.status != 200:
                        self.log.warning(f"API Error {response.status}: {response_json}")
                        response.raise_for_status()
                    
                    return response_json
                    
            except aiohttp.ClientResponseError as e:
                if 400 <= e.status < 500 and e.status != 429:
                    self.log.warning(f"client_post请求被拒绝(不重试): {e}")
                    raise
                self.log.warning(f"client_post内部请求(第 {attempt + 1} 次重试): {e}")
                if attempt == max_retries - 1:
                    raise
                await asyncio.sleep(retry_delay * attempt)
            except Exception as e:
                self.log.warning(f"client_post内部请求(第 {attempt + 1} 次重试): {e}")
                if attempt == max_retries - 1:
                    raise e
                await asyncio.sleep(retry_delay * attempt)
    
    async def client_post_stream(
        self,
        data: Dict,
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
        max_retries = 3
        retry_delay = 0.5
        data = sanitize_payload(data)
        request_headers = self.build_request_headers(user_id, headers) or None

        for attempt in range(max_retries):
            has_yielded = False
            
            try:
                async with observe_post(self.log, data, request_headers, attempt) as observe, self.client.post(
                    self.base_url,
                    headers=request_headers,
                    # proxy='http://127.0.0.1:7890', # 代理
                    json=data
                ) as response:
                    
                    if response.status != 200:
                        error_text = await response.text()
                        self.log.warning(f"Stream API Error (第 {attempt + 1} 次重试): {response.status} - {error_text}")
                        response.raise_for_status()
                        
                    async for line in response.content:
                        line = line.decode('utf-8').strip()
                        
                        if not line or line.startswith(":"):
                            continue
                        
                        if line.startswith("data: "):
                            json_str = line[6:]
                            
                            if json_str == "[DONE]":
                                break
                            
                            try:
                                chunk_json = json.loads(json_str)
                                if observe:
                                    observe(chunk_json)
                                if error := _extract_stream_error(chunk_json):
                                    self.log.error(
                                        f"上游在 HTTP {response.status} 的流式响应体内返回错误: "
                                        f"{json.dumps(error, ensure_ascii=False)[:800]}"
                                    )
                                yield chunk_json
                                has_yielded = True
                            except json.JSONDecodeError:
                                self.log.warning(f"JSON解析失败: {json_str}")
                                continue          
                    return                 
            
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if has_yielded:
                    self.log.exception(f"流式请求在传输中途中断: {e}。由于已传输部分数据，停止重试以防数据重复。")
                    raise e
                
                self.log.warning(f"流式请求连接错误 (第 {attempt + 1}/{max_retries} 次): {e}")
                
                if attempt == max_retries - 1:
                    raise e

                await asyncio.sleep(retry_delay * (attempt + 1))
            except Exception as e:
                self.log.exception(f"流式请求发生未知错误: {e}")
                raise e
    
    def _apply_user_id(self, payload: dict, user_id: str | int | None) -> None:
        """按开关把 user_id 写入请求体（不支持该字段的上游会返回 400）"""
        if self.send_user_id_in_body and user_id and "user_id" not in payload:
            payload["user_id"] = user_id

    async def generate_text_tools(
        self,
        model:str,
        messages:list,
        tools:list,
        user_id: str | None = None,
        headers: Mapping[str, Any] | None = None,
    ):
        payload = {
            "model": model,
            "messages": messages,
            'tools':tools,
            # 'response_format':response_format,
            **self.model_parameters
        }
        self._apply_user_id(payload, user_id)
    
        max_retries = 3
        base_delay = 0.5
        
        for attempt in range(max_retries + 1):

            ret = await self._client_post(payload, headers=headers, user_id=user_id)
            
            if ret.get('choices'):#fuck None return
                return ret
            else:
                if attempt < max_retries:
                    sleep_time = base_delay * (2 ** attempt)
                    await asyncio.sleep(sleep_time)
                else:
                    raise ValueError(f"LLM API请求为空，已重试 {max_retries} 次")

    async def generate_text_lightweight(
        self,
        model:str,
        messages:list,
        headers: Mapping[str, Any] | None = None,
        user_id: str | int | None = None,
    ):
        """请求生成文本,轻量参数,无工具调用,返回全部内容"""
        payload = {
            "model": model,
            "messages": messages,
        }
        self._apply_user_id(payload, user_id)
        return await self._client_post(payload, headers=headers, user_id=user_id)
    
    async def generate_json_ample(
        self,
        model,
        remainder,
        headers: Mapping[str, Any] | None = None,
        user_id: str | int | None = None,
    )->Dict:
        payload = {"model": model, **remainder}
        self._apply_user_id(payload, user_id)
        
        max_retries = 3
        base_delay = 0.5
        
        for attempt in range(max_retries + 1):

            ret = await self._client_post(payload, headers=headers, user_id=user_id)
                
            if ret.get('choices'):#fuck None return
                return ret
            else:
                if attempt < max_retries:
                    await asyncio.sleep(base_delay * (2 ** attempt))
                else:
                    raise ValueError(f"LLM API请求为空，已重试 {max_retries} 次")
        
    
    @overload
    async def generate_embedding_vector(
        self,
        model: str,
        input: str,
        dimensions: int = 1024,
        encoding: str = "float",
        headers: Mapping[str, Any] | None = None,
        user_id: str | int | None = None,
    ) -> List[float]: ...

    @overload
    async def generate_embedding_vector(
        self,
        model: str,
        input: list[str],
        dimensions: int = 1024,
        encoding: str = "float",
        headers: Mapping[str, Any] | None = None,
        user_id: str | int | None = None,
    ) -> List[List[float]]: ...

    async def generate_embedding_vector(
        self,
        model: str,
        input: list[str] | str,
        dimensions: int = 1024,
        encoding: str = "float",
        headers: Mapping[str, Any] | None = None,
        user_id: str | int | None = None,
    ) -> List[List[float]] | List[float]:
        """异步调用指定的嵌入模型，将输入的文本转换为向量表示。

        Args:
            model (str): 要使用的嵌入模型的编码
            input (str | list[str]): 需要进行向量化的文本内容。可以是单个字符串，或一个字符串列表。
            dimensions (int): 输出向量的维度。默认为 1024
            encoding (str): 向量的编码格式。默认为 "float"。
            headers: 覆盖的自定义请求头（同名覆盖配置值，None 移除）
            user_id: 请求侧 user_id，用于解析自定义头里的占位符

        Returns:
            单条 str 输入 -> List[float]（单个向量）
            多条 list[str] 输入 -> List[List[float]]（每个字符串对应一个向量）
        """
        payload = {
            "model": model,
            "input": input,
            "dimensions": dimensions,
            "encoding_format": encoding,
        }

        ret = await self._client_post(payload, headers=headers, user_id=user_id)

        try:
            vectors = self._parse_embedding_response(ret)
        except Exception as e:
            self.log.exception(f"不兼容的嵌入返回值错误:{e},原始data:{ret}")
            raise

        if isinstance(input, str):
            return vectors[0]
        return vectors

    def _parse_embedding_response(self, ret: Dict) -> List[List[float]]:
        """从不同供应商的返回格式中统一提取向量列表
        
        支持的格式:
        - OpenAI 标准:     {"data": [{"embedding": [...]}]}
        - DashScope 原生:  {"output": {"embeddings": [{"embedding": [...], "text_index": 0}]}}
        - Gemini 批量:     {"embeddings": [{"values": [...]}]}
        - Cohere:          {"embeddings": [[...], [...]]}
        - Gemini 单条:     {"embedding": {"values": [...]}}
        - 直接单向量:       {"embedding": [...]}
        """

        if "embedding" in ret:
            embedding = ret["embedding"]
            if isinstance(embedding, dict) and "values" in embedding:
                return [embedding["values"]]
            return [embedding]

        if ret.get("data"):
            first = ret["data"][0]
            if isinstance(first, dict) and "embedding" in first:
                return [item["embedding"] for item in ret["data"]]

        output = ret.get("output")
        if isinstance(output, dict) and output.get("embeddings"):
            embeddings = output["embeddings"]
            if isinstance(embeddings[0], dict) and "embedding" in embeddings[0]:
                return [item["embedding"] for item in embeddings]

        if "embeddings" in ret:
            embeddings = ret["embeddings"]
            if embeddings and isinstance(embeddings[0], dict) and "values" in embeddings[0]:
                return [item["values"] for item in embeddings]
            return embeddings

        raise ValueError("无法识别的嵌入返回格式")

    async def generate_json_ample_stream(
        self,
        model: str,
        remainder: dict,
        headers: Mapping[str, Any] | None = None,
        user_id: str | int | None = None,
    ) -> dict:
        payload = {"model": model, **remainder}
        self._apply_user_id(payload, user_id)
        return await self.process_stream_simple(
            self.client_post_stream(payload, headers=headers, user_id=user_id)
        )

