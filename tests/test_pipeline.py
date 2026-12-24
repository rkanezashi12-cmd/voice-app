"""共通処理（入口3種）を偽物の外部サービスで通しで確かめる。"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from app.errors import ExternalServiceError
from app.pipeline.process import ProcessRequest, build_source, run_process
from app.runtime import Runtime
from app.services.audio import AudioSegment
from tests.conftest import F, FakeCrm, FakeLlm, FakeRecall, FakeStorage, FakeTasks, S, make_settings

RECALL_TRANSCRIPT = [
    {"participant": {"id": 1, "name": "山田（当社）"}, "words": [{"text": "本日は"}, {"text": "ありがとうございます。"}]},
    {"participant": {"id": 2, "name": "佐藤様"}, "words": [{"text": "治具の"}, {"text": "見積を"}, {"text": "お願いします。"}]},
]  # fmt: skip


def meeting_record(**extra: Any) -> dict[str, Any]:
    return {
        F.account: {"id": "a1", "name": "カスタマー株式会社"},
        F.start_at: "2026-09-28T10:00:00+09:00",
        F.status: S.reserved,
        F.meeting_type: "オンライン",
        **extra,
    }


def bot_request(**extra: Any) -> ProcessRequest:
    return ProcessRequest(client_id="default", source="recall_bot", bot_id="bot-1", **extra)


# ---- 入口A：ボット ----


async def test_bot_flow_updates_crm_once_and_deletes_media(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall, llm: FakeLlm
) -> None:
    crm.add(F.module, "5001", meeting_record())
    crm.add(
        "Glossary",
        "g1",
        {"Name": "マルサン木型", "Misrecognitions": "丸三木型、まるさん", "Term_Type": "社名"},
    )
    recall.add_bot("bot-1", "5001", transcript=RECALL_TRANSCRIPT)

    outcome = await run_process(runtime, bot_request(), final_attempt=False)

    assert outcome.status == "done"
    writes = crm.writes_to("5001")
    assert writes[0] == {F.status: S.transcribing, F.error_message: None}
    assert len(writes) == 2, "途中経過1回＋結果1回"
    final = writes[1]
    assert final[F.status] == S.done
    assert (
        final[F.transcript]
        == "山田（当社）: 本日はありがとうございます。\n佐藤様: 治具の見積をお願いします。"
    )
    assert final[F.transcript_2] is None
    assert final[F.summary] == "新型治具の見積を依頼された。"
    assert final[F.issues] == "・段取り替えに時間がかかる"
    assert final[F.next_actions].startswith("・見積書を送る（担当: 当社、期限: 2026-10-03）")
    assert final[F.due_date] == "2026-10-01", "次のアクションのうち最も早い期日"
    assert final[F.budget] == "300万円程度"
    assert final[F.error_message] is None
    assert recall.deleted_bot_media == ["bot-1"]
    # 用語辞書が補正のプロンプトに入る
    correct_call = next(c for c in llm.calls if c["task"] == "correct")
    assert "マルサン木型" in correct_call["parts"][0].text
    assert "丸三木型" in correct_call["parts"][0].text
    assert "取引先: カスタマー株式会社" in correct_call["parts"][0].text


async def test_bot_flow_is_not_processed_twice(runtime: Runtime, crm: FakeCrm, recall: FakeRecall) -> None:
    crm.add(F.module, "5001", meeting_record())
    recall.add_bot("bot-1", "5001", transcript=RECALL_TRANSCRIPT)
    await run_process(runtime, bot_request(), final_attempt=False)
    writes_before = len(crm.writes)

    outcome = await run_process(runtime, bot_request(), final_attempt=False)

    assert outcome.status == "skipped"
    assert len(crm.writes) == writes_before
    assert recall.deleted_bot_media == ["bot-1", "bot-1"], "削除だけはやり直す"


async def test_waits_for_recall_transcript(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall, tasks: FakeTasks
) -> None:
    crm.add(F.module, "5001", meeting_record())
    recall.add_bot("bot-1", "5001", transcript=None)

    outcome = await run_process(runtime, bot_request(), final_attempt=False)

    assert outcome.status == "waiting"
    assert recall.transcript_requests == [
        ("rec-1", {"provider": {"recallai_async": {"language_code": "ja"}}})
    ]
    queued = tasks.enqueued[0]
    assert queued["payload"]["wait_count"] == 1
    assert queued["delay_seconds"] == 120
    assert crm.writes_to("5001") == [{F.status: S.transcribing, F.error_message: None}]

    # 2回目の確認では依頼し直さず、途中経過も書かない
    outcome = await run_process(runtime, bot_request(wait_count=1), final_attempt=False)
    assert outcome.status == "waiting"
    assert len(recall.transcript_requests) == 1
    assert len(crm.writes_to("5001")) == 1
    assert tasks.enqueued[1]["payload"]["wait_count"] == 2


async def test_gives_up_waiting_after_limit(runtime: Runtime, crm: FakeCrm, recall: FakeRecall) -> None:
    crm.add(F.module, "5001", meeting_record())
    recall.add_bot("bot-1", "5001", transcript=None)
    outcome = await run_process(runtime, bot_request(wait_count=30), final_attempt=False)
    assert outcome.status == "failed"
    assert crm.record("5001")[F.status] == S.failed


async def test_bot_without_recording_keeps_join_failed(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall
) -> None:
    crm.add(F.module, "5001", meeting_record(**{F.status: S.join_failed}))
    recall.add_bot("bot-1", "5001", recording_id=None)
    outcome = await run_process(runtime, bot_request(), final_attempt=False)
    assert outcome.status == "failed"
    assert crm.writes == [], "「参加失敗」を上書きしない"


async def test_failure_after_join_failed_with_recording_is_written(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall, llm: FakeLlm
) -> None:
    """「参加失敗」の後でも録音があれば処理する。その後の失敗は「文字起こし中」のまま残さず「失敗」と書く。"""
    crm.add(F.module, "5001", meeting_record(**{F.status: S.join_failed}))
    recall.add_bot("bot-1", "5001", transcript=RECALL_TRANSCRIPT)
    llm.fail = ExternalServiceError("gemini", "quota", status=429, retryable=True)

    outcome = await run_process(runtime, bot_request(), final_attempt=True)

    assert outcome.status == "failed"
    record = crm.record("5001")
    assert record[F.status] == S.failed
    assert "gemini" in record[F.error_message]


# ---- 失敗時 ----


async def test_retryable_error_does_not_write_failure_until_last_attempt(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall, llm: FakeLlm
) -> None:
    crm.add(F.module, "5001", meeting_record())
    recall.add_bot("bot-1", "5001", transcript=RECALL_TRANSCRIPT)
    llm.fail = ExternalServiceError("gemini", "quota", status=429, retryable=True)

    outcome = await run_process(runtime, bot_request(), final_attempt=False)
    assert outcome.status == "retry"
    assert crm.record("5001")[F.status] == S.transcribing

    outcome = await run_process(runtime, bot_request(), final_attempt=True)
    assert outcome.status == "failed"
    record = crm.record("5001")
    assert record[F.status] == S.failed
    assert "gemini" in record[F.error_message]
    assert recall.deleted_bot_media == [], "失敗時は再処理できるよう音声を残す（既定）"


async def test_permanent_error_is_written_immediately(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall
) -> None:
    crm.add(F.module, "5001", meeting_record())
    recall.add_bot("bot-1", "5001", transcript=[])
    outcome = await run_process(runtime, bot_request(), final_attempt=False)
    assert outcome.status == "failed"
    assert "空でした" in crm.record("5001")[F.error_message]


async def test_missing_record_is_reported(runtime: Runtime, crm: FakeCrm, recall: FakeRecall) -> None:
    recall.add_bot("bot-1", "9999", transcript=RECALL_TRANSCRIPT)
    outcome = await run_process(runtime, bot_request(), final_attempt=False)
    assert outcome.status == "failed"
    assert crm.writes_to("9999")[-1][F.status] == S.failed


async def test_media_delete_failure_is_retried(runtime: Runtime, crm: FakeCrm, recall: FakeRecall) -> None:
    crm.add(F.module, "5001", meeting_record())
    recall.add_bot("bot-1", "5001", transcript=RECALL_TRANSCRIPT)
    recall.fail_delete = ExternalServiceError("recall", "unavailable", status=503, retryable=True)
    outcome = await run_process(runtime, bot_request(), final_attempt=False)
    assert outcome.status == "retry"
    assert crm.record("5001")[F.status] == S.done, "結果は保存済み"
    recall.fail_delete = None
    outcome = await run_process(runtime, bot_request(), final_attempt=False)
    assert outcome.status == "skipped"
    assert recall.deleted_bot_media == ["bot-1"]


async def test_long_transcript_is_split_and_truncated(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall, caplog: pytest.LogCaptureFixture
) -> None:
    long_text = [
        {"participant": {"name": "話者"}, "words": [{"text": f"{i:05d}" + "あ" * 90}]} for i in range(800)
    ]
    # 同じ話者が続くとまとめられるので、話者を交互にする
    for i, seg in enumerate(long_text):
        seg["participant"]["name"] = "山田" if i % 2 else "佐藤"
    crm.add(F.module, "5001", meeting_record())
    recall.add_bot("bot-1", "5001", transcript=long_text)
    with caplog.at_level(logging.WARNING):
        outcome = await run_process(runtime, bot_request(), final_attempt=False)
    assert outcome.status == "done"
    final = crm.writes_to("5001")[-1]
    assert len(final[F.transcript]) <= 32000
    assert len(final[F.transcript_2]) <= 32000
    assert final[F.transcript_2].endswith("文字）")
    assert "（以降省略：全体" in final[F.transcript_2]
    assert any(r.getMessage() == "transcript.truncated" for r in caplog.records)


# ---- 入口B：対面録音 ----


async def test_web_recording_flow(
    runtime: Runtime,
    crm: FakeCrm,
    storage: FakeStorage,
    llm: FakeLlm,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crm.add(F.module, "6001", meeting_record(**{F.meeting_type: "対面"}))
    session = "1727488500123-a-abc123"
    for seq in range(3):
        storage.objects[f"recordings/default/6001/{session}/{seq:06d}.m4a"] = b"audio"
    seen: dict[str, Any] = {}

    async def fake_prepare(
        sessions: list[Any], download: Any, workdir: Any, **kwargs: Any
    ) -> list[AudioSegment]:
        seen["sessions"] = sessions
        seen["kwargs"] = kwargs
        return [AudioSegment(0, 0.0, 1200.0, b"mp3-1"), AudioSegment(1, 1200.0, 1500.0, b"mp3-2")]

    monkeypatch.setattr("app.services.audio.prepare_segments", fake_prepare)
    llm.transcribe_outputs = ["話者A: 前半です。\n話者B: はい。", "話者A: 後半です。"]

    outcome = await run_process(
        runtime,
        ProcessRequest(client_id="default", source="web_recording", record_id="6001"),
        final_attempt=False,
    )

    assert outcome.status == "done"
    assert [c.seq for c in seen["sessions"][0].chunks] == [0, 1, 2]
    assert seen["kwargs"]["segment_seconds"] == 1200
    final = crm.writes_to("6001")[-1]
    assert final[F.transcript] == "話者A: 前半です。\n話者B: はい。\n話者A: 後半です。"
    assert storage.objects == {}, "文字起こしに使った音声は消す"
    transcribe_calls = [c for c in llm.calls if c["task"] == "transcribe"]
    assert len(transcribe_calls) == 2
    assert transcribe_calls[0]["model"] == "gemini-test-audio"
    assert transcribe_calls[1]["parts"][1].data == b"mp3-2"
    assert "前の区間の末尾" in transcribe_calls[1]["parts"][0].text, (
        "話者ラベルをそろえるため前区間の末尾を渡す"
    )
    assert not [c for c in llm.calls if c["task"] == "correct"], (
        "対面録音は文字起こしの時点で用語辞書を使うので、全文を書き直す補正は省く（費用を抑える）"
    )


async def test_web_recording_can_be_corrected_again(
    runtime: Runtime,
    crm: FakeCrm,
    storage: FakeStorage,
    llm: FakeLlm,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime.settings = make_settings(correct_gemini_transcripts=True)
    crm.add(F.module, "6002", meeting_record(**{F.meeting_type: "対面"}))
    storage.objects["recordings/default/6002/1727488500123-a-abc123/000000.m4a"] = b"audio"

    async def fake_prepare(
        sessions: list[Any], download: Any, workdir: Any, **kwargs: Any
    ) -> list[AudioSegment]:
        return [AudioSegment(0, 0.0, 60.0, b"mp3")]

    monkeypatch.setattr("app.services.audio.prepare_segments", fake_prepare)
    llm.transcribe_outputs = ["話者A: 本日は丸三木型さんの件でお伺いしました。"]
    llm.replace = {"丸三木型": "マルサン木型"}

    outcome = await run_process(
        runtime,
        ProcessRequest(client_id="default", source="web_recording", record_id="6002"),
        final_attempt=False,
    )

    assert outcome.status == "done"
    assert [c["task"] for c in llm.calls] == ["transcribe", "correct", "summarize"]
    assert crm.writes_to("6002")[-1][F.transcript] == "話者A: 本日はマルサン木型さんの件でお伺いしました。"


async def test_web_recording_without_audio_fails(runtime: Runtime, crm: FakeCrm) -> None:
    crm.add(F.module, "6001", meeting_record())
    outcome = await run_process(
        runtime,
        ProcessRequest(client_id="default", source="web_recording", record_id="6001"),
        final_attempt=False,
    )
    assert outcome.status == "failed"
    assert "録音データが見つかりません" in crm.record("6001")[F.error_message]


# ---- 入口C：デスクトップ ----


async def test_desktop_flow_creates_record_without_account(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall
) -> None:
    recall.uploads["upload-1"] = {"id": "upload-1", "metadata": {"owner_id": "9001"}, "recording_id": "rec-9"}
    recall.add_recording("rec-9", RECALL_TRANSCRIPT)
    outcome = await run_process(
        runtime,
        ProcessRequest(client_id="default", source="recall_desktop", sdk_upload_id="upload-1"),
        final_attempt=False,
    )
    assert outcome.status == "done"
    kind, _module, _record_id, data = crm.writes[-1]
    assert kind == "upsert"
    assert data[F.status] == S.no_account
    assert data[F.recall_id] == "upload-1"
    assert data[F.owner] == {"id": "9001"}
    assert data[F.capture_method] == "デスクトップ"
    assert data[F.name].endswith("オンライン商談")
    assert recall.deleted_recordings == ["rec-9"]


async def test_desktop_flow_for_unknown_upload_writes_nothing(runtime: Runtime, crm: FakeCrm) -> None:
    """Recall.ai に無いアップロード（ダッシュボードのテスト送信の例など）では、CRM に記録を作らない。"""
    outcome = await run_process(
        runtime,
        ProcessRequest(client_id="default", source="recall_desktop", sdk_upload_id="example-upload"),
        final_attempt=True,
    )
    assert outcome.status == "failed"
    assert crm.writes == []


async def test_desktop_flow_updates_linked_record(runtime: Runtime, crm: FakeCrm, recall: FakeRecall) -> None:
    crm.add(F.module, "7001", {F.recall_id: "upload-1", F.status: S.transcribing, F.account: {"id": "a1"}})
    recall.uploads["upload-1"] = {"id": "upload-1", "metadata": {}, "recording": {"id": "rec-9"}}
    recall.add_recording("rec-9", RECALL_TRANSCRIPT)
    outcome = await run_process(
        runtime,
        ProcessRequest(client_id="default", source="recall_desktop", sdk_upload_id="upload-1"),
        final_attempt=False,
    )
    assert outcome.status == "done"
    assert outcome.record_id == "7001"
    assert crm.record("7001")[F.status] == S.done
    assert [w[0] for w in crm.writes] == ["update", "update"]


async def test_web_recording_keeps_audio_when_the_client_is_dry_run(
    runtime: Runtime, storage: FakeStorage
) -> None:
    """クライアントの dry_run（2つ目のクライアントは true で始める）なら、サービス全体が書き込みでも音声を消さない。"""
    cs = runtime.client_services("default")
    cs.config = cs.config.model_copy(update={"dry_run": True})
    name = "recordings/default/6001/s/000000.m4a"
    storage.objects[name] = b"audio"
    source = await build_source(
        runtime, cs, ProcessRequest(client_id="default", source="web_recording", record_id="6001")
    )
    source.loaded = [name]  # 文字起こしに使った音声
    await source.cleanup()
    assert storage.objects, "音声は残す"
    cs.config = cs.config.model_copy(update={"dry_run": False})
    source = await build_source(
        runtime, cs, ProcessRequest(client_id="default", source="web_recording", record_id="6001")
    )
    source.loaded = [name]  # 文字起こしに使った音声
    await source.cleanup()
    assert not storage.objects


# ---- 全文の添付ファイル（クライアントの features.transcript_attachment） ----


def enable_attachment(runtime: Runtime) -> None:
    cs = runtime.client_services("default")
    features = cs.config.features.model_copy(update={"transcript_attachment": True})
    cs.config = cs.config.model_copy(update={"features": features})


async def test_full_transcript_is_attached_after_the_report(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall
) -> None:
    long_text = [
        {"participant": {"name": "山田" if i % 2 else "佐藤"}, "words": [{"text": f"{i:05d}" + "あ" * 90}]}
        for i in range(800)
    ]
    enable_attachment(runtime)
    crm.add(F.module, "5001", meeting_record())
    recall.add_bot("bot-1", "5001", transcript=long_text)
    outcome = await run_process(runtime, bot_request(), final_attempt=False)
    assert outcome.status == "done"
    final = crm.writes_to("5001")[-1]
    assert final[F.transcript_2].endswith("。全文は添付ファイル）"), "項目には、全文がどこにあるかを書く"
    assert len(crm.attachments) == 1
    module, record_id, filename, content = crm.attachments[0]
    assert (module, record_id) == (F.module, "5001")
    assert filename == "文字起こし全文_2026-09-28.txt"
    text = content.decode("utf-8")
    assert text.startswith("﻿佐藤: 00000")
    assert "00799" in text, "項目に入りきらない末尾も添付には入る"
    assert len(text) > 64000


async def test_attachment_is_off_by_default(runtime: Runtime, crm: FakeCrm, recall: FakeRecall) -> None:
    crm.add(F.module, "5001", meeting_record())
    recall.add_bot("bot-1", "5001", transcript=RECALL_TRANSCRIPT)
    await run_process(runtime, bot_request(), final_attempt=False)
    assert crm.attachments == [], "マルサン木型（default）など、使わないクライアントでは添付しない"


async def test_attachment_failure_keeps_the_report(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall, caplog: pytest.LogCaptureFixture
) -> None:
    enable_attachment(runtime)
    crm.fail_attach = ExternalServiceError("zoho_crm", "scope", status=401, code="OAUTH_SCOPE_MISMATCH")
    crm.add(F.module, "5001", meeting_record())
    recall.add_bot("bot-1", "5001", transcript=RECALL_TRANSCRIPT)
    with caplog.at_level(logging.WARNING):
        outcome = await run_process(runtime, bot_request(), final_attempt=False)
    assert outcome.status == "done", "日報は書けているので、処理は完了のまま（やり直さない）"
    assert crm.writes_to("5001")[-1][F.status] == S.done
    assert any(r.getMessage() == "transcript.attachment_failed" for r in caplog.records)


# ---- ボットの補正を省く（クライアントの features.skip_bot_correction） ----


async def test_bot_correction_can_be_skipped_and_glossary_goes_to_summary(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall, llm: FakeLlm
) -> None:
    cs = runtime.client_services("default")
    features = cs.config.features.model_copy(update={"skip_bot_correction": True})
    cs.config = cs.config.model_copy(update={"features": features})
    crm.add(F.module, "5001", meeting_record())
    crm.add("Glossary", "g1", {"Name": "マルサン木型", "Misrecognitions": "丸三木型", "Term_Type": "社名"})
    recall.add_bot("bot-1", "5001", transcript=RECALL_TRANSCRIPT)
    outcome = await run_process(runtime, bot_request(), final_attempt=False)
    assert outcome.status == "done"
    assert not [c for c in llm.calls if c["task"] == "correct"], "補正は呼ばない"
    summarize = next(c for c in llm.calls if c["task"] == "summarize")
    assert "丸三木型" in summarize["parts"][0].text, "用語辞書を要約に渡す"
    final = crm.writes_to("5001")[-1]
    assert final[F.transcript].startswith("山田（当社）: 本日はありがとうございます。"), (
        "全文は Recall.ai のまま"
    )


async def test_bot_is_corrected_by_default_and_summary_has_no_glossary(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall, llm: FakeLlm
) -> None:
    crm.add(F.module, "5001", meeting_record())
    crm.add("Glossary", "g1", {"Name": "マルサン木型", "Misrecognitions": "丸三木型", "Term_Type": "社名"})
    recall.add_bot("bot-1", "5001", transcript=RECALL_TRANSCRIPT)
    await run_process(runtime, bot_request(), final_attempt=False)
    assert [c for c in llm.calls if c["task"] == "correct"], (
        "マルサン木型（default）などは今までどおり補正する"
    )
    summarize = next(c for c in llm.calls if c["task"] == "summarize")
    assert "丸三木型" not in summarize["parts"][0].text


# ---- 録音中に処理してしまったとき（2026-12-24） ----

REC = "recordings/default/6010/1727488500123-a-abc123"


def _prepare_by_chunks(monkeypatch: pytest.MonkeyPatch, seen: list[int], after: Any = None) -> None:
    async def fake_prepare(sessions: list[Any], download: Any, workdir: Any, **_: Any) -> list[AudioSegment]:
        seen.extend(c.seq for s in sessions for c in s.chunks)
        if after:
            after()
        return [AudioSegment(0, 0.0, 60.0, b"mp3")]

    monkeypatch.setattr("app.services.audio.prepare_segments", fake_prepare)


def _web(record_id: str, **kwargs: Any) -> ProcessRequest:
    return ProcessRequest(client_id="default", source="web_recording", record_id=record_id, **kwargs)


async def test_audio_arriving_during_processing_is_kept(
    runtime: Runtime, crm: FakeCrm, storage: FakeStorage, llm: FakeLlm, monkeypatch: pytest.MonkeyPatch
) -> None:
    crm.add(F.module, "6010", meeting_record(**{F.meeting_type: "対面"}))
    storage.objects[f"{REC}/000000.m4a"] = b"audio"
    seen: list[int] = []
    _prepare_by_chunks(monkeypatch, seen, lambda: storage.objects.update({f"{REC}/000001.m4a": b"late"}))
    assert (await run_process(runtime, _web("6010"), final_attempt=False)).status == "done"
    assert list(storage.objects) == [f"{REC}/000001.m4a"], "処理のあとに届いた音声は消さない"
    # 「足りないまま完了」で処理済みとして飛ばしても、文字起こししていない音声は消さない
    assert (await run_process(runtime, _web("6010"), final_attempt=False)).status == "skipped"
    assert list(storage.objects) == [f"{REC}/000001.m4a"]


async def test_append_joins_late_audio_to_the_saved_transcript(
    runtime: Runtime, crm: FakeCrm, storage: FakeStorage, llm: FakeLlm, monkeypatch: pytest.MonkeyPatch
) -> None:
    crm.add(
        F.module,
        "6010",
        meeting_record(**{F.meeting_type: "対面", F.status: "完了", F.transcript: "話者A: 前半です。"}),
    )
    storage.soft_deleted = {f"{REC}/{n:06d}.m4a": b"old" for n in (0, 1)}
    storage.objects[f"{REC}/000002.m4a"] = b"late"
    seen: list[int] = []
    _prepare_by_chunks(monkeypatch, seen)
    llm.transcribe_outputs = ["話者B: 後半です。"]
    outcome = await run_process(runtime, _web("6010", append=True, restore_from_seq=1), final_attempt=False)
    assert outcome.status == "done"
    assert seen == [1, 2], "戻すのは指定した連番以降だけ"
    assert crm.writes_to("6010")[-1][F.transcript] == "話者A: 前半です。\n話者B: 後半です。"
    summarize = next(c for c in llm.calls if c["task"] == "summarize")
    text = "".join(p.text for p in summarize["parts"])
    assert "前半です。" in text and "後半です。" in text, "要約は全体で作り直す"
    assert storage.objects == {}


async def test_append_needs_a_complete_saved_transcript(
    runtime: Runtime, crm: FakeCrm, storage: FakeStorage
) -> None:
    text = "話者A: 前半\n（以降省略：全体70,000文字）"
    crm.add(F.module, "6010", meeting_record(**{F.status: "完了", F.transcript: text}))
    storage.objects[f"{REC}/000002.m4a"] = b"late"
    outcome = await run_process(runtime, _web("6010", append=True), final_attempt=True)
    assert outcome.status == "failed"
    assert storage.objects, "音声は残す"
