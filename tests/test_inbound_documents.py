"""Tests for inbound document attachment ingestion, extraction, and quoted file resolution."""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace

import pytest

from adapters.windows_wechat.documents import (
    attach_inbound_document,
    extract_file_spec_from_xml,
    find_wechat_received_file,
)
from wechat_agent.config import AgentConfig
from wechat_agent.core.document_extract import extract_document_text, sanitize_doc_filename
from wechat_agent.core.preprocess import preprocess_inbound
from wechat_agent.core.session import SessionRuntime
from wechat_agent.core.tools import ToolRegistry
from wechat_agent.gateway.attachments import receive_documents
from wechat_agent.memory.context import build_user_message_for_llm
from wechat_agent.providers.base import LLMProvider, LLMResponse
from wechat_agent.storage.db import Database
from wechat_agent.types import Actor, InboundEvent, MediaAttachment, Scope


class _CaptureProvider(LLMProvider):
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def chat(self, *, instructions: str, messages: list[dict], tools=(), timeout_s: float = 30.0, session_key: str = "") -> LLMResponse:
        self.calls.append({"instructions": instructions, "messages": messages})
        return LLMResponse(content="已阅读文件正文并完成分析。")


def test_sanitize_and_receive_documents(tmp_path: Path):
    assert sanitize_doc_filename("resume.pdf") == ("resume.pdf", ".pdf", "application/pdf")
    assert sanitize_doc_filename("../../secret.txt") == ("secret.txt", ".txt", "text/plain")
    assert sanitize_doc_filename("malware.exe") is None

    # Valid PDF header accepted; fake PDF header rejected
    pdf_bytes = b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF"
    docs = receive_documents(
        {
            "fileBase64": base64.b64encode(pdf_bytes).decode(),
            "fileName": "demo.pdf",
            "quotedFileBase64": base64.b64encode(b"hello world").decode(),
            "quotedFileName": "notes.txt",
        },
        tmp_path,
    )
    assert [d.kind for d in docs] == ["file", "quoted_file"]
    assert docs[0].caption == "demo.pdf" and Path(docs[0].local_path).read_bytes() == pdf_bytes
    assert docs[1].caption == "notes.txt" and Path(docs[1].local_path).read_bytes() == b"hello world"

    bad = receive_documents(
        {"fileBase64": base64.b64encode(b"not a pdf").decode(), "fileName": "fake.pdf"},
        tmp_path,
    )
    assert bad == ()


def test_preprocess_recognizes_type_6_and_type_74_as_file():
    xml74 = (
        '<msg><appmsg><title><![CDATA[resume.pdf]]></title><type>74</type>'
        '<appattach><totallen>225800</totallen><fileext>pdf</fileext></appattach></appmsg></msg>'
    )
    parsed = preprocess_inbound(fallback_text="", raw_msg_type="文件/链接/卡片", raw_payload=xml74, has_media=False)
    assert parsed.msg_type == "file"
    assert "resume.pdf" in parsed.content


def test_build_user_message_extracts_doc_without_image_url_or_persisted_bloat(tmp_path: Path):
    p = tmp_path / "doc_1.txt"
    p.write_text("第一段：系统架构与性能优化。\n第二段：吞吐提升 35%。", encoding="utf-8")
    att = MediaAttachment(kind="quoted_file", mime="text/plain", local_path=str(p), caption="report.txt")
    ev = InboundEvent(
        event_id="e1", conversation_id="g@chatroom", is_group=True,
        sender_id="u1", sender_name="Alice", text="分析一下", media=(att,),
    )
    llm_msg, persisted = build_user_message_for_llm(ev, Scope("group", "group:g@chatroom", "g"), Actor("user", "u1", "Alice"))
    assert isinstance(llm_msg["content"], str)  # no image_url list for plain document
    assert '<untrusted_reference_context source="attached_file">' in llm_msg["content"]
    assert "吞吐提升 35%" in llm_msg["content"]
    assert "吞吐提升 35%" not in persisted["content"]
    assert "[引用文件] report.txt" in persisted["content"]


def test_extract_document_text_handles_gb18030_and_truncation(tmp_path: Path):
    p = tmp_path / "gb.txt"
    p.write_bytes("中文编码测试内容".encode("gb18030"))
    assert "中文编码测试内容" in extract_document_text(p, "gb.txt")

    big = tmp_path / "big.md"
    big.write_text("A" * 500, encoding="utf-8")
    out = extract_document_text(big, "big.md", max_chars=100)
    assert out.endswith("已截断）") and len(out) < 140


def test_adapter_extract_and_attach_direct_and_quoted_file(tmp_path: Path, monkeypatch):
    # Prepare fake xwechat_files tree
    docs_dir = tmp_path / "Documents" / "xwechat_files" / "wxid_bot_1234" / "msg" / "file" / "2026-12"
    docs_dir.mkdir(parents=True)
    sample = docs_dir / "sample-report.pdf"
    content = b"%PDF-1.4\nhello sample pdf\n%%EOF"
    sample.write_bytes(content)

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    quote_xml = (
        '<msg><appmsg><title>@Bot 分析一下</title><type>57</type>'
        '<refermsg><type>49</type><svrid>1968237873732630607</svrid>'
        '<displayname>UserA</displayname>'
        f'<content>&lt;msg&gt;&lt;appmsg&gt;&lt;title&gt;sample-report.pdf&lt;/title&gt;&lt;type&gt;6&lt;/type&gt;'
        f'&lt;appattach&gt;&lt;totallen&gt;{len(content)}&lt;/totallen&gt;&lt;/appattach&gt;&lt;/appmsg&gt;&lt;/msg&gt;'
        '</content></refermsg></appmsg></msg>'
    )
    assert extract_file_spec_from_xml(quote_xml) == ("quoted_file", "sample-report.pdf", len(content))
    found = find_wechat_received_file("sample-report.pdf", expected_size=len(content), account="wxid_bot")
    assert found == sample

    payload: dict = {}
    assert attach_inbound_document(payload, quote_xml, account="wxid_bot") is True
    assert payload["quotedFileName"] == "sample-report.pdf"
    assert base64.b64decode(payload["quotedFileBase64"]) == content


def test_session_end_to_end_quoted_stored_file_reaches_llm(tmp_path: Path):
    cfg = AgentConfig(
        data_dir=tmp_path / "data",
        personas_dir=Path(__file__).resolve().parents[1] / "personas",
        skills_dir=Path(__file__).resolve().parents[1] / "skills",
        default_persona="assistant",
    )
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.media_dir.mkdir(parents=True, exist_ok=True)
    db = Database(cfg.data_dir / "agent.db")
    provider = _CaptureProvider()
    rt = SessionRuntime(config=cfg, db=db, provider=provider, registry=ToolRegistry())
    try:
        rt.set_group_enabled("room@chatroom", True, display_name="TestRoom")
        doc_path = cfg.media_dir / "doc_abc.txt"
        doc_path.write_text("项目经历：负责大模型训练集群通信优化，MFU 提升 18%。", encoding="utf-8")

        # 1. User A drops a file (ambient, no @mention)
        file_xml = (
            '<msg><appmsg><title>resume.txt</title><type>6</type>'
            '<appattach><totallen>80</totallen><fileext>txt</fileext></appattach></appmsg></msg>'
        )
        ev1 = InboundEvent(
            event_id="evt-file-1", conversation_id="room@chatroom", is_group=True,
            sender_id="u_a", sender_name="UserA", text="[文件] resume.txt",
            mentioned=False, group_name="TestRoom", server_msg_id="9001", account_id="bot_acct",
            raw_msg_type="文件/链接/卡片", raw_payload=file_xml,
            media=(MediaAttachment(kind="file", mime="text/plain", local_path=str(doc_path),
                                   media_id="doc_abc", caption="resume.txt"),),
        )
        res1 = rt.handle_event(ev1)
        assert res1.accepted

        # 2. User B quotes that file and @mentions bot (without re-uploading file)
        quote_xml = (
            '<msg><appmsg><title>@assistant 分析一下</title><type>57</type>'
            '<refermsg><type>49</type><svrid>9001</svrid><displayname>UserA</displayname>'
            '<content>&lt;msg&gt;&lt;appmsg&gt;&lt;title&gt;resume.txt&lt;/title&gt;&lt;type&gt;6&lt;/type&gt;'
            '&lt;/appmsg&gt;&lt;/msg&gt;</content></refermsg></appmsg></msg>'
        )
        ev2 = InboundEvent(
            event_id="evt-quote-2", conversation_id="room@chatroom", is_group=True,
            sender_id="u_b", sender_name="UserB", text="@assistant 分析一下",
            mentioned=True, group_name="TestRoom", server_msg_id="9002", account_id="bot_acct",
            raw_msg_type="文件/链接/卡片", raw_payload=quote_xml,
        )
        res2 = rt.handle_event(ev2)
        assert res2.accepted and not res2.ambient_only
        assert provider.calls, "Expected LLM turn to run"
        last_user = provider.calls[-1]["messages"][-1]["content"]
        assert "MFU 提升 18%" in str(last_user)
    finally:
        db.close()
