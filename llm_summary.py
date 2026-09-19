"""LLM 汇总层：把统计结果与群聊原文整理成提示词，调用 AstrBot 的模型接口。

只负责“准备素材 + 调用 + 解析”，不碰数据库与消息发送，便于单元测试。
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any

REPORT_SYSTEM_PROMPT = """你是 AstrBot 群聊机器人的运营分析助手。你会收到一段时间内的机器人调用统计，
需要写成一份给机器人主人看的中文分析报告。

硬性要求：
1. 只使用给定素材里的数字，禁止编造数据；素材没提到的维度不要写。
2. 报告用 Markdown，二级标题用「## 」，可以加粗关键数字。
3. 必须包含以下小节：总体结论、群聊使用差异、亮点、风险与异常、优化建议。
4. 「优化建议」要给 3-5 条可执行动作（改触发词、改提示词、限制频率、补功能等），
   每条写清楚「做什么 + 预期收益」，不要写空话套话。
5. 语气专业克制，不要客套开场白，不要复述本文要求。
6. 全文控制在 900 字以内。"""

DIGEST_SYSTEM_PROMPT = """你是群聊机器人（bot）的产品复盘助手。你会收到一段群聊原文剧本，
其中标注了哪些消息点名触发了 bot、哪些是 bot 的回复。

你的任务是站在「帮助机器人主人优化 bot」的角度精读这段对话，重点识别：
- 明确的 bug、异常、报错、超时、无响应、答非所问；
- 群友对 bot 的抱怨、吐槽、疑问、功能请求或使用困惑；
- 群友的夸奖与正面反馈（这说明功能有效）；
- 被反复提到的功能或场景（可能是真实需求）。

硬性要求：
1. 引用原文时用「」标出，尽量保留群友原话，不要凭空归纳。
2. 如果无法确定某句吐槽是否针对 bot，要写明「疑似」，不要当成事实。
3. 区分「确认的问题」与「可能的猜测」。
4. 报告用 Markdown，二级标题用「## 」。
5. 必须包含：复盘结论、确认的问题清单、群友反馈与需求、亮点、优先级优化清单。
6. 「优先级优化清单」按 P0/P1/P2 分级，每条写明「问题现象 + 建议动作 + 涉及功能」。
7. 不要复述本文要求，不要客套开场白。"""

_HEADING = re.compile(r"^#{1,4}\s*(?P<title>.+?)\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.、)])\s+(?P<body>.+?)\s*$")
_INLINE_MARK = re.compile(r"[*_`]+")


@dataclass
class LlmResult:
    """一次 LLM 调用的结果。"""

    ok: bool = False
    text: str = ""
    provider_id: str = ""
    model: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    duration_ms: int = 0
    attempts: int = 0

    def fallback_reason(self) -> str:
        if self.ok:
            return ""
        return self.error or "模型未返回内容"


def strip_inline_markdown(text: str) -> str:
    """去掉加粗/斜体/行内代码标记，便于写入 Word。"""
    return _INLINE_MARK.sub("", str(text)).strip()


def parse_markdown_sections(text: str) -> list[dict[str, Any]]:
    """把 LLM 返回的 Markdown 解析成报告章节结构。

    返回元素形如 ``{"heading": str, "paras": [str], "bullets": [str]}``。
    """
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] = {"heading": "", "paras": [], "bullets": []}
    in_code = False

    for raw_line in str(text or "").splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        heading = _HEADING.match(stripped)
        if heading:
            if current["paras"] or current["bullets"]:
                sections.append(current)
            current = {
                "heading": strip_inline_markdown(heading.group("title")),
                "paras": [],
                "bullets": [],
            }
            continue
        if not stripped:
            continue
        bullet = _BULLET.match(line)
        if bullet:
            current["bullets"].append(strip_inline_markdown(bullet.group("body")))
            continue
        current["paras"].append(strip_inline_markdown(stripped))

    if current["paras"] or current["bullets"]:
        sections.append(current)
    return [item for item in sections if item["paras"] or item["bullets"]]


def build_report_prompt(
    *,
    stats_overview: str,
    group_table: str,
    extra_tables: str,
    focus: list[str] | None = None,
) -> str:
    """拼装“调用汇总报告”的用户提示词。"""
    parts = [
        "以下是本次统计范围内的机器人使用数据。",
        "",
        "【总体数据】",
        stats_overview or "（无）",
        "",
        "【群聊明细】",
        group_table or "（无）",
    ]
    if extra_tables:
        parts += ["", "【其他维度】", extra_tables]
    if focus:
        parts += [
            "",
            "【主人额外希望关注的点】",
            "、".join(focus),
            "请在报告里对以上关注点单独给出结论。",
        ]
    parts += ["", "请按系统要求输出中文 Markdown 报告。"]
    return "\n".join(parts)


def build_digest_prompt(
    *,
    label: str,
    group_label: str,
    focus: list[str],
    evidence: list[str],
    transcript: str,
    stats_overview: str = "",
    truncated: bool = False,
) -> str:
    """拼装“群聊复盘”的用户提示词。"""
    parts = [
        f"时间范围：{label}",
        f"群聊范围：{group_label}",
    ]
    if focus:
        parts.append("主人希望重点关注：" + "、".join(focus))
    if stats_overview:
        parts += ["", "【调用统计概览】", stats_overview]
    if evidence:
        parts += ["", "【关键词命中摘录（已按关注点提取）】", "\n\n".join(evidence)]
    parts += [
        "",
        "【群聊原文剧本】",
        transcript or "（该区间没有可用原文）",
    ]
    if truncated:
        parts.append("（原文因长度限制被截断，只覆盖了区间内最近的部分消息。）")
    parts += [
        "",
        "请按系统要求输出中文 Markdown 复盘报告，所有结论都要能追溯到上面的原文。",
    ]
    return "\n".join(parts)


class LlmSummarizer:
    """封装 AstrBot 的 ``context.llm_generate`` 调用，带重试与日志回调。"""

    def __init__(
        self,
        *,
        provider_id: str = "",
        timeout: float = 120.0,
        max_retries: int = 2,
        logger: Any = None,
        debug: bool = False,
    ) -> None:
        self.provider_id = (provider_id or "").strip()
        self.timeout = max(5.0, float(timeout))
        self.max_retries = max(0, min(int(max_retries), 5))
        self.logger = logger
        self.debug = debug

    def _log(self, level: str, message: str, *args: Any) -> None:
        if self.logger is None:
            return
        if level == "debug" and not self.debug:
            return
        handler = getattr(self.logger, level, None)
        if callable(handler):
            handler(f"[analysis] {message}", *args)

    async def resolve_provider(self, context: Any, umo: str) -> str:
        """确定使用的模型：优先配置，其次当前会话模型。"""
        if self.provider_id:
            return self.provider_id
        getter = getattr(context, "get_current_chat_provider_id", None)
        if not callable(getter):
            return ""
        try:
            return str(await getter(umo=umo) or "")
        except Exception as exc:  # noqa: BLE001
            self._log("warning", "获取当前会话模型失败：%r", exc)
            return ""

    async def summarize(
        self,
        context: Any,
        *,
        system_prompt: str,
        prompt: str,
        umo: str = "",
        task: str = "report",
    ) -> LlmResult:
        """调用模型生成汇总文本，失败时返回 ok=False 的结果而不是抛异常。"""
        generate = getattr(context, "llm_generate", None)
        if not callable(generate):
            return LlmResult(ok=False, error="当前 AstrBot 未提供 llm_generate 接口")

        provider_id = await self.resolve_provider(context, umo)
        if not provider_id:
            return LlmResult(ok=False, error="没有可用的聊天模型，请在插件配置里指定汇总模型")

        started = time.monotonic()
        last_error = ""
        attempts = 0
        for attempt in range(self.max_retries + 1):
            attempts = attempt + 1
            try:
                response = await asyncio.wait_for(
                    generate(
                        chat_provider_id=provider_id,
                        prompt=prompt,
                        system_prompt=system_prompt,
                    ),
                    timeout=self.timeout,
                )
            except asyncio.TimeoutError:
                last_error = f"模型请求超时（{self.timeout:.0f} 秒）"
                self._log("warning", "%s 超时，第 %d 次尝试", task, attempts)
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                self._log("warning", "%s 调用失败（第 %d 次）：%r", task, attempts, exc)
            else:
                text = _extract_text(response)
                if text:
                    return LlmResult(
                        ok=True,
                        text=text,
                        provider_id=provider_id,
                        model=str(getattr(response, "model", "") or ""),
                        usage=_extract_usage(response),
                        duration_ms=int((time.monotonic() - started) * 1000),
                        attempts=attempts,
                    )
                last_error = "模型返回了空内容"
                self._log("warning", "%s 返回空内容（第 %d 次）", task, attempts)

            if attempt < self.max_retries:
                await asyncio.sleep(min(2.0 * (attempt + 1), 6.0))

        return LlmResult(
            ok=False,
            provider_id=provider_id,
            error=last_error or "模型调用失败",
            duration_ms=int((time.monotonic() - started) * 1000),
            attempts=attempts,
        )


def _extract_text(response: Any) -> str:
    """兼容 LLMResponse 与纯字符串返回。"""
    text = getattr(response, "completion_text", None)
    if text is None:
        text = getattr(response, "text", None)
    if text is None and isinstance(response, str):
        text = response
    return str(text or "").strip()


def _extract_usage(response: Any) -> dict[str, Any]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return {}
    if isinstance(usage, dict):
        return dict(usage)
    return {
        key: getattr(usage, key)
        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        if hasattr(usage, key)
    }
