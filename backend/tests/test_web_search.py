"""使用真实 Agent 图和模拟模型/HTTP 验证联网生成，不消耗供应商额度。"""

import asyncio
import json
from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import Field

from app.core.config import Settings
from app.domain.outline import OutlineDraft, OutlinePage, WebSource
from app.domain.slide_draft import FlexSlideDraft, SlideDraft
from app.llm.base import OutlineGenerationInput, OutlineSourceSection, SlideGenerationInput
from app.llm.client import ResearchedOutput, StructuredChatClient, create_chat_model
from app.llm.deepseek import DeepSeekOutlineGenerator
from app.llm.errors import (
    InvalidModelOutputError,
    ResearchUnavailableError,
    WebSearchNotConfiguredError,
)
from app.llm.search_tools import SearchSession, WebSearchClient
from app.llm.slide import DeepSeekSlideGenerator

URL = "https://example.org/news/2026-10-12"
SOURCE = WebSource(
    url=URL,
    title="官方发布",
    content="2026年10月12日，甲机构发布乙项目，投入资金20亿元。",
    published_date="2026-10-12",
    retrieved_at="2026-10-28T12:00:00+08:00",
)
FIXED = {
    "blocks": [
        {"slot_id": "title", "type": "text", "text": "项目发布"},
        {"slot_id": "body", "type": "bullets", "items": [SOURCE.content]},
    ],
    "speaker_notes": "说明项目进展。",
}
FLEX = {
    "blocks": [
        {"id": "title", "type": "text", "text": "项目发布"},
        {"id": "body", "type": "bullets", "items": [SOURCE.content]},
    ],
    "layout_tree": {
        "id": "root",
        "type": "column",
        "children": [
            {"id": "l1", "type": "block", "block_id": "title"},
            {"id": "l2", "type": "block", "block_id": "body"},
        ],
    },
}
OUTLINE = {
    "pages": [
        {
            "title": "项目发布",
            "objective": "介绍项目进展",
            "key_points": [SOURCE.content, "项目投入20亿元"],
            "source_refs": [],
            "web_sources": [{"url": URL, "content": "模型不可信摘要"}],
            "layout_id": "bullets",
            "page_role": "content",
        }
    ]
}


class ScriptedModel(BaseChatModel):
    """模拟供应商响应，但由 LangChain 真正驱动工具执行与结果解析。"""

    script: list[Any]
    calls: list[Any] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted-search-test"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=[convert_to_openai_tool(t) for t in tools], **kwargs)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        index = len(self.calls)
        self.calls.append(messages)
        step = self.script[min(index, len(self.script) - 1)]
        if isinstance(step, AIMessage):
            response = step
        else:
            schema_tool = next(
                t
                for t in kwargs["tools"]
                if isinstance(t, dict)
                and t.get("function", {}).get("name", "").endswith("Response")
            )
            response = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": schema_tool["function"]["name"],
                        "args": step,
                        "id": f"final-{index}",
                    }
                ],
            )
        return ChatResult(generations=[ChatGeneration(message=response)])


def _call(name="web_search", **args):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": name,
                "args": args or {"query": "2026年10月新闻", "topic": "news"},
                "id": "search-call",
            }
        ],
    )


def _output(result, *, urls=None, **kwargs):
    return {"result": result, "source_urls": urls or [], **kwargs}


def _http_result(request):
    return httpx.Response(200, json={"results": [SOURCE.model_dump()]})


def _payload(**kwargs):
    return SlideGenerationInput(
        **{
            "deck_title": "今年10月新闻",
            "tone": "professional",
            "position": 1,
            "total_pages": 1,
            "page_title": "项目发布",
            "objective": "具体进展",
            "key_points": ["投入20亿元", "10月12日发布"],
            "layout_id": "bullets",
            "layout_mode": "fixed",
            **kwargs,
        }
    )


@pytest.mark.asyncio
async def test_tool_sanitizes_deduplicates_and_clamps_future_date():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "results": [
                    {"url": URL + "#heading", "content": "甲" * 2000},
                    {"url": URL, "content": "duplicate"},
                    {"url": "javascript:alert(1)", "content": "bad"},
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        search = WebSearchClient(http, api_key="secret-test-key")
        session = SearchSession(search, [], today=date(2026, 10, 28))
        result = json.loads(
            await session.tools()[0].ainvoke(
                {
                    "query": "新闻",
                    "start_date": "2026-10-01",
                    "end_date": "2026-10-31",
                }
            )
        )
    assert len(result["sources"]) == 1
    assert len(result["sources"][0]["content"]) == 1500
    assert result["sources"][0]["url"] == URL
    body = json.loads(requests[0].content)
    assert body["end_date"] == "2026-10-28"
    assert body["max_results"] == 5
    assert requests[0].headers["authorization"] == "Bearer secret-test-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 429, 500, "timeout"])
async def test_tool_errors_do_not_leak_credentials_or_vendor_body(status):
    def handler(request):
        if status == "timeout":
            raise httpx.ReadTimeout("secret-test-key", request=request)
        return httpx.Response(status, text="secret-test-key vendor details")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        session = SearchSession(
            WebSearchClient(http, api_key="secret-test-key"), [], today=date(2026, 10, 28)
        )
        result = await session.tools()[0].ainvoke({"query": "news"})
    assert "error" in json.loads(result)
    assert "secret-test-key" not in result
    assert not session.sources


@pytest.mark.asyncio
async def test_invalid_date_returns_tool_error_without_http():
    async with httpx.AsyncClient(transport=httpx.MockTransport(_http_result)) as http:
        session = SearchSession(WebSearchClient(http, api_key="k"), [], today=date(2026, 10, 28))
        tool = session.tools()[0]
        assert "error" in json.loads(await tool.ainvoke({"query": "news", "start_date": "bad"}))
        assert "error" in json.loads(
            await tool.ainvoke(
                {
                    "query": "news",
                    "start_date": "2026-11-01",
                }
            )
        )
    assert not session.sources


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "schema,result",
    [
        (OutlineDraft, OUTLINE),
        (SlideDraft, FIXED),
        (FlexSlideDraft, FLEX),
    ],
)
async def test_real_agent_executes_search_and_parses_all_schemas(schema, result):
    model = ScriptedModel(script=[_call(), _output(result, urls=[URL], needs_search=True)])
    async with httpx.AsyncClient(transport=httpx.MockTransport(_http_result)) as http:
        chat = StructuredChatClient(
            model=model,
            api_key="k",
            search=WebSearchClient(http, api_key="t"),
        )
        with patch("app.llm.client.beijing_today", return_value=date(2026, 10, 28)):
            draft, sources = await chat.complete_with_tools(
                schema,
                system="生成PPT",
                user="今年10月份主要新闻",
                purpose="测试",
                require_search=True,
            )
    assert isinstance(draft, schema)
    assert sources[0].content == SOURCE.content
    assert any(isinstance(m, ToolMessage) and URL in m.content for m in model.calls[1])
    assert "2026-10-28" in model.calls[0][0].content
    assert "禁止将未来事件" in model.calls[0][0].content


@pytest.mark.asyncio
async def test_search_limit_blocks_fifth_http_call():
    count = 0

    def handler(request):
        nonlocal count
        count += 1
        return _http_result(request)

    model = ScriptedModel(script=[_call() for _ in range(6)] + [_output(FIXED, urls=[URL])])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        chat = StructuredChatClient(
            model=model, api_key="k", search=WebSearchClient(http, api_key="t")
        )
        draft, _ = await chat.complete_with_tools(SlideDraft, system="", user="", purpose="测试")
    assert isinstance(draft, SlideDraft)
    assert count == 4


@pytest.mark.asyncio
async def test_parallel_tool_batch_also_respects_search_limit():
    count = 0

    def handler(request):
        nonlocal count
        count += 1
        return _http_result(request)

    batch = AIMessage(
        content="",
        tool_calls=[
            {"name": "web_search", "args": {"query": f"query-{i}"}, "id": f"search-{i}"}
            for i in range(6)
        ],
    )
    model = ScriptedModel(script=[batch, _output(FIXED, urls=[URL])])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        chat = StructuredChatClient(
            model=model, api_key="k", search=WebSearchClient(http, api_key="t")
        )
        await chat.complete_with_tools(SlideDraft, system="", user="", purpose="测试")
    assert count == 4


@pytest.mark.asyncio
async def test_runaway_model_is_bounded():
    model = ScriptedModel(script=[_call()])
    async with httpx.AsyncClient(transport=httpx.MockTransport(_http_result)) as http:
        chat = StructuredChatClient(
            model=model, api_key="k", search=WebSearchClient(http, api_key="t")
        )
        with pytest.raises(InvalidModelOutputError):
            await chat.complete_with_tools(SlideDraft, system="", user="", purpose="测试")
    assert len(model.calls) == 8


@pytest.mark.asyncio
async def test_missing_key_blocks_topic_news_but_allows_material_generation():
    model = ScriptedModel(script=[_output(FIXED)])
    chat = StructuredChatClient(model=model, api_key="k")
    with pytest.raises(WebSearchNotConfiguredError):
        await DeepSeekSlideGenerator(chat=chat).generate(_payload())
    assert not model.calls
    draft = await DeepSeekSlideGenerator(chat=chat).generate(
        _payload(
            deck_title="项目介绍",
            sections=[
                OutlineSourceSection(
                    ref="S1:1",
                    text=SOURCE.content,
                    locator="第1段",
                    level=0,
                )
            ],
        )
    )
    assert isinstance(draft, SlideDraft)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        _output(FIXED, needs_search=True),
        _output(None, failure_reason="No evidence", needs_search=True),
    ],
)
async def test_empty_evidence_cannot_silently_complete_news(result):
    model = ScriptedModel(script=[_call(), result])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"results": []}))
    ) as http:
        chat = StructuredChatClient(
            model=model, api_key="k", search=WebSearchClient(http, api_key="t")
        )
        with pytest.raises(ResearchUnavailableError):
            await chat.complete_with_tools(
                SlideDraft,
                system="",
                user="",
                purpose="测试",
                require_search=True,
            )


@pytest.mark.asyncio
async def test_unknown_tool_and_invalid_arguments_are_handled_by_agent():
    model = ScriptedModel(
        script=[
            _call("nonexistent", query="news"),
            _call(query=[]),
            _call(),
            _output(FIXED, urls=[URL]),
        ]
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_http_result)) as http:
        chat = StructuredChatClient(
            model=model, api_key="k", search=WebSearchClient(http, api_key="t")
        )
        draft, _ = await chat.complete_with_tools(SlideDraft, system="", user="", purpose="测试")
    assert isinstance(draft, SlideDraft)
    assert any(isinstance(m, ToolMessage) and m.status == "error" for m in model.calls[2])


@pytest.mark.asyncio
async def test_outline_sources_are_canonical_and_survive_roundtrip():
    model = ScriptedModel(script=[_call(), _output(OUTLINE)])
    async with httpx.AsyncClient(transport=httpx.MockTransport(_http_result)) as http:
        chat = StructuredChatClient(
            model=model, api_key="k", search=WebSearchClient(http, api_key="t")
        )
        outline = await DeepSeekOutlineGenerator(chat=chat).generate(
            OutlineGenerationInput(
                title="今年10月新闻",
                tone="professional",
                page_count=1,
            )
        )
    page = OutlinePage(**outline.pages[0].model_dump())
    restored = OutlinePage.model_validate_json(page.model_dump_json())
    assert restored.web_sources[0].content == SOURCE.content
    assert restored.web_sources[0].content != "模型不可信摘要"
    assert (
        OutlinePage(
            **{k: v for k, v in page.model_dump().items() if k != "web_sources"}
        ).web_sources
        == []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,result", [("fixed", FIXED), ("flex", FLEX)])
async def test_slide_reuses_outline_sources_and_saves_citations(mode, result):
    model = ScriptedModel(script=[_output(result, urls=[URL])])
    chat = StructuredChatClient(model=model, api_key="k")
    draft = await DeepSeekSlideGenerator(chat=chat).generate(
        _payload(
            layout_mode=mode,
            web_sources=[SOURCE],
        )
    )
    assert URL in draft.speaker_notes
    assert SOURCE.content in model.calls[0][-1].content
    assert len(model.calls) == 1


@pytest.mark.asyncio
async def test_unsearched_url_is_rejected():
    chat = StructuredChatClient(
        model=ScriptedModel(script=[_output(FIXED, urls=["https://made-up.invalid/"])]),
        api_key="k",
    )
    with pytest.raises(InvalidModelOutputError):
        await chat.complete_with_tools(SlideDraft, system="", user="", purpose="测试")


@pytest.mark.asyncio
async def test_invalid_citation_is_returned_to_agent_for_correction():
    model = ScriptedModel(
        script=[
            _output(FIXED, urls=["https://made-up.invalid/"]),
            _output(FIXED, urls=[URL]),
        ]
    )
    chat = StructuredChatClient(model=model, api_key="k")
    draft, sources = await chat.complete_with_tools(
        SlideDraft,
        system="",
        user="",
        purpose="测试",
        sources=[SOURCE],
    )
    assert isinstance(draft, SlideDraft)
    assert sources == [SOURCE]
    assert len(model.calls) == 2
    assert any(
        isinstance(message, ToolMessage) and "Available URLs" in message.content
        for message in model.calls[1]
    )


@pytest.mark.asyncio
async def test_missing_citations_with_available_evidence_are_corrected_by_agent():
    model = ScriptedModel(script=[_output(FIXED), _output(FIXED, urls=[URL])])
    chat = StructuredChatClient(model=model, api_key="k")
    draft, sources = await chat.complete_with_tools(
        SlideDraft,
        system="",
        user="",
        purpose="测试",
        sources=[SOURCE],
        require_search=True,
    )
    assert isinstance(draft, SlideDraft)
    assert sources == [SOURCE]
    assert len(model.calls) == 2


@pytest.mark.asyncio
async def test_shared_search_client_keeps_concurrent_sessions_isolated():
    async with httpx.AsyncClient(transport=httpx.MockTransport(_http_result)) as http:
        search = WebSearchClient(http, api_key="k")
        first = SearchSession(search, [], today=date(2026, 10, 28))
        second = SearchSession(search, [], today=date(2026, 10, 28))
        await asyncio.gather(first.tools()[0].ainvoke({"query": "news"}), asyncio.sleep(0))
        assert first.resolve([URL])
        with pytest.raises(InvalidModelOutputError):
            second.resolve([URL])


@pytest.mark.asyncio
@pytest.mark.parametrize("thinking", [False, True])
async def test_agent_explicitly_disables_deepseek_thinking_without_mutating_shared_model(thinking):
    model = create_chat_model(Settings(llm_api_key="k", llm_thinking_enabled=thinking))
    original = model.extra_body
    response = ResearchedOutput[SlideDraft](result=SlideDraft.model_validate(FIXED))
    with patch(
        "app.llm.client.create_agent",
        return_value=SimpleNamespace(
            ainvoke=AsyncMock(return_value={"structured_response": response})
        ),
    ) as factory:
        await StructuredChatClient(model=model, api_key="k").complete_with_tools(
            SlideDraft,
            system="",
            user="",
            purpose="测试",
        )
    assert factory.call_args.kwargs["model"].extra_body["thinking"] == {"type": "disabled"}
    assert model.extra_body == original
