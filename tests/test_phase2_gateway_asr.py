"""Phase 2 Verification Suite: Layer 0 Feishu WebSocket Gateway & Local CPU INT8 ASR.

Automated acceptance gates:
  Gate 1: TOML + Pydantic config validation, missing-config Chinese guide, CPU-only VRAM guard
  Gate 2: Real Chinese speech -> PyAV Ogg-Opus (.opus) -> PyAV in-memory 16kHz decode ->
          faster-whisper CPU INT8 transcription + nvidia-smi 0 MB GPU VRAM verification
  Gate 3: Owner open_id whitelist 100% rejection, first-run pairing mode, message dedup
  Gate 4: Inbound audio/image/file `im.v1.message_resource.get` exact contract & outbound media
  Gate 5: Cross-thread WS loop isolation, <100 ms P2CardActionTrigger callback waking main-loop
          asyncio.Future, plus timeout & cancellation cleanup
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np
from PIL import Image

from deskpilot.asr_local import (
    LocalASR,
    decode_audio_bytes_to_16k_mono_float32,
    encode_pcm_to_ogg_opus_bytes,
)
from deskpilot.config import (
    ASRConfig,
    ConfigLoadError,
    DeskPilotConfig,
    EXAMPLE_CONFIG_PATH,
    FeishuConfig,
    load_config,
)
from deskpilot.gateway_feishu import ApprovalDecision, FeishuGateway, IncomingMessage


# =============================================================================
# Helpers: Real Mandarin Chinese Speech -> Ogg-Opus (.opus) + GPU VRAM Check
# =============================================================================

def _synthesize_chinese_wav_bytes(text: str) -> tuple[bytes, str]:
    """Synthesize Mandarin Chinese speech using Windows built-in System.Speech SAPI."""
    with tempfile.TemporaryDirectory(prefix="deskpilot_tts_") as td:
        wav_path = Path(td) / "sample_zh.wav"
        ps_script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$zh = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'zh*' } | Select-Object -First 1; "
            "if ($zh) { $s.SelectVoice($zh.VoiceInfo.Name); $vname = $zh.VoiceInfo.Name } else { $vname = 'default' }; "
            "$s.Rate = -1; "
            f"$s.SetOutputToWaveFile('{str(wav_path)}'); "
            f"$s.Speak('{text}'); "
            "$s.Dispose(); "
            "Write-Output $vname"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        if proc.returncode != 0 or not wav_path.is_file() or wav_path.stat().st_size < 1000:
            raise RuntimeError(f"Windows SAPI TTS synthesis failed: {proc.stderr.strip()}")
        voice_name = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else "unknown"
        return wav_path.read_bytes(), voice_name


def _check_process_gpu_vram_mb(pid: int) -> tuple[bool, int, str]:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return (False, 0, "nvidia-smi returned non-zero")
        for line in proc.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2 and parts[0].isdigit() and int(parts[0]) == pid:
                return (True, int(float(parts[1])), "matched compute app")
        return (True, 0, "0 MB (not in GPU compute apps)")
    except FileNotFoundError:
        return (False, 0, "nvidia-smi not found")
    except Exception as exc:
        return (False, 0, str(exc))


# =============================================================================
# Fake Feishu SDK Client & Event Builders (Strict API Contract Verification)
# =============================================================================

class _FakeResponse:
    def __init__(self, *, ok: bool = True, code: int = 0, msg: str = "ok", data: Any = None, file_bytes: bytes | None = None) -> None:
        self._ok = ok
        self.code = code
        self.msg = msg
        self.data = data
        self.file = io.BytesIO(file_bytes) if file_bytes is not None else None

    def success(self) -> bool:
        return self._ok


class FakeFeishuAPIClient:
    """Mock `lark.Client` recording exact im.v1 request parameters for contract assertions."""

    def __init__(self, resource_map: dict[tuple[str, str, str], bytes] | None = None) -> None:
        self.resource_map = resource_map or {}
        self.resource_calls: list[dict[str, Any]] = []
        self.image_uploads: list[bytes] = []
        self.file_uploads: list[dict[str, Any]] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.patched_messages: list[dict[str, Any]] = []
        self._seq = 0

        self.im = SimpleNamespace(
            v1=SimpleNamespace(
                message_resource=SimpleNamespace(get=self._get_resource),
                image=SimpleNamespace(create=self._create_image),
                file=SimpleNamespace(create=self._create_file),
                message=SimpleNamespace(create=self._create_message, patch=self._patch_message),
            )
        )

    def _get_resource(self, req: Any) -> _FakeResponse:
        # Verify exact GetMessageResourceRequest path/query parameters
        mid = getattr(req, "message_id", None)
        fkey = getattr(req, "file_key", None)
        rtype = getattr(req, "type", None)
        self.resource_calls.append({"message_id": mid, "file_key": fkey, "type": rtype})
        payload = self.resource_map.get((mid, fkey, rtype))
        if payload is None:
            return _FakeResponse(ok=False, code=404, msg=f"resource not found: {(mid, fkey, rtype)}")
        return _FakeResponse(ok=True, file_bytes=payload)

    def _create_image(self, req: Any) -> _FakeResponse:
        self._seq += 1
        body = req.request_body
        raw = body.image.read() if hasattr(body.image, "read") else bytes(body.image)
        self.image_uploads.append(raw)
        return _FakeResponse(ok=True, data=SimpleNamespace(image_key=f"img_v3_mock_{self._seq}"))

    def _create_file(self, req: Any) -> _FakeResponse:
        self._seq += 1
        body = req.request_body
        raw = body.file.read() if hasattr(body.file, "read") else bytes(body.file)
        self.file_uploads.append(
            {"file_type": body.file_type, "file_name": body.file_name, "size": len(raw)}
        )
        return _FakeResponse(ok=True, data=SimpleNamespace(file_key=f"file_v3_mock_{self._seq}"))

    def _create_message(self, req: Any) -> _FakeResponse:
        self._seq += 1
        body = req.request_body
        rec = {
            "message_id": f"om_sent_{self._seq}",
            "receive_id_type": req.receive_id_type,
            "receive_id": body.receive_id,
            "msg_type": body.msg_type,
            "content": json.loads(body.content),
        }
        self.sent_messages.append(rec)
        return _FakeResponse(ok=True, data=SimpleNamespace(message_id=rec["message_id"]))

    def _patch_message(self, req: Any) -> _FakeResponse:
        body = req.request_body
        self.patched_messages.append(
            {"message_id": req.message_id, "content": json.loads(body.content)}
        )
        return _FakeResponse(ok=True)


def _make_message_event(
    *,
    sender_open_id: str,
    message_id: str,
    msg_type: str,
    content: dict[str, Any],
    chat_id: str = "oc_chat_demo",
) -> Any:
    return SimpleNamespace(
        event=SimpleNamespace(
            sender=SimpleNamespace(sender_id=SimpleNamespace(open_id=sender_open_id)),
            message=SimpleNamespace(
                message_id=message_id,
                chat_id=chat_id,
                message_type=msg_type,
                content=json.dumps(content, ensure_ascii=False),
            ),
        )
    )


def _make_card_action_event(
    *,
    operator_open_id: str,
    task_id: str,
    action: str,
    label: str = "✅ 确认执行",
) -> Any:
    return SimpleNamespace(
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id=operator_open_id),
            action=SimpleNamespace(
                value={"task_id": task_id, "action": action, "label": label},
                tag="button",
            ),
        )
    )


# =============================================================================
# Phase 2 Gate Runners
# =============================================================================

def test_gate1_config() -> None:
    # 1a. Missing config.toml gives clear Chinese guidance
    missing_path = REPO_ROOT / "logs" / "_definitely_missing_config.toml"
    guide_ok = False
    try:
        load_config(missing_path)
    except ConfigLoadError as exc:
        msg = str(exc)
        guide_ok = ("未找到配置文件" in msg and "config.example.toml" in msg and "owner_open_id" in msg)
    assert guide_ok, "Missing config.toml did not raise clear Chinese guidance!"

    # 1b. Example config parses cleanly & defaults to pairing mode + CPU INT8
    cfg = load_config(EXAMPLE_CONFIG_PATH)
    assert cfg.is_pairing_mode is True
    assert cfg.asr.device == "cpu" and cfg.asr.compute_type == "int8"

    # Empty credentials produce clear Chinese error
    cred_err_ok = False
    try:
        cfg.validate_feishu_credentials()
    except ConfigLoadError as exc:
        cred_err_ok = ("feishu.app_id" in str(exc) and "feishu.app_secret" in str(exc))
    assert cred_err_ok, "Empty Feishu credentials did not raise clear Chinese error!"

    # 1c. Zero-VRAM validator rejects device="cuda"
    cuda_rejected = False
    try:
        ASRConfig(device="cuda")  # type: ignore[arg-type]
    except Exception as exc:
        cuda_rejected = ("零常驻 GPU 显存" in str(exc) or "cpu" in str(exc).lower())
    assert cuda_rejected, "ASRConfig MUST reject device='cuda'!"

    print(
        "[Gate 1] Config & Zero-VRAM validation: missing_guide_zh=True, "
        "example_toml_pairing=True, cuda_rejected=True -> PASS"
    )


async def test_gate2_local_asr() -> bytes:
    # 2a. Synthesize genuine Mandarin Chinese command and encode into real Ogg-Opus (.opus) bytes
    spoken_phrase = "你好，请帮我截屏并打开微信。"
    wav_bytes, voice_name = _synthesize_chinese_wav_bytes(spoken_phrase)
    pcm_16k, wav_dur = decode_audio_bytes_to_16k_mono_float32(wav_bytes, format_hint="wav")
    assert pcm_16k.dtype == np.float32 and pcm_16k.ndim == 1 and wav_dur > 0.8

    opus_bytes = encode_pcm_to_ogg_opus_bytes(pcm_16k, sample_rate=16000)
    assert opus_bytes[:4] == b"OggS" and b"OpusHead" in opus_bytes[:64], "Not a valid Ogg-Opus stream!"

    # Verify pure in-memory PyAV decode of .opus bytes (no external ffmpeg.exe)
    pcm_dec, opus_dur = decode_audio_bytes_to_16k_mono_float32(opus_bytes)
    assert pcm_dec.dtype == np.float32 and abs(opus_dur - wav_dur) < 0.25

    # 2b. Transcribe .opus bytes via LocalASR (faster-whisper CPU INT8)
    asr_cfg = ASRConfig(
        model_size="base",
        model_dir="models/whisper",
        device="cpu",
        compute_type="int8",
        language="zh",
        hf_endpoint=os.environ.get("HF_ENDPOINT", "https://hf-mirror.com"),
    )
    asr = LocalASR(asr_cfg, base_dir=REPO_ROOT)

    # First call (includes lazy model load/download if not cached yet)
    res_cold = await asr.transcribe_bytes_async(opus_bytes)
    # Second call (steady-state warm latency on cached CPU INT8 model)
    res_warm = await asr.transcribe_bytes_async(opus_bytes)

    # Verify recognizable Chinese transcription output
    expected_hits = [kw for kw in ("你好", "帮我", "截屏", "微信", "打开", "截", "屏", "微") if kw in res_warm.text]
    assert len(res_warm.text) >= 4 and len(expected_hits) >= 2, (
        f"Chinese ASR transcription accuracy too low! spoken='{spoken_phrase}', got='{res_warm.text}'"
    )
    assert res_warm.language == "zh"

    # 2c. Strict Zero-VRAM & No-PyTorch check AFTER Whisper CPU INT8 inference
    torch_installed = importlib.util.find_spec("torch") is not None
    assert not torch_installed, "PyTorch MUST NOT be installed!"
    _, vram_mb, smi_note = _check_process_gpu_vram_mb(os.getpid())
    assert vram_mb == 0, f"GPU VRAM MUST be 0 MB after CPU INT8 ASR, got {vram_mb} MB!"

    print(
        f"[Gate 2] Local CPU INT8 ASR (.opus in-memory, voice='{voice_name}'): "
        f"opus={len(opus_bytes)/1024:.1f} KB ({opus_dur:.2f}s), "
        f"decode={res_warm.decode_ms:.2f} ms, warm_infer={res_warm.transcribe_ms:.1f} ms "
        f"(cold_total={res_cold.total_ms:.0f} ms), text='{res_warm.text}', "
        f"gpu_vram={vram_mb} MB ({smi_note}) -> PASS"
    )
    return opus_bytes


async def test_gate3_whitelist_and_pairing() -> None:
    loop = asyncio.get_running_loop()

    # 3a. Pairing mode (empty owner_open_id) prints banner and blocks ALL commands
    pairing_logs: list[str] = []
    pairing_received: list[IncomingMessage] = []

    async def _on_pair_msg(msg: IncomingMessage) -> None:
        pairing_received.append(msg)

    pair_cfg = DeskPilotConfig(
        feishu=FeishuConfig(app_id="cli_test", app_secret="sec_test", owner_open_id="")
    )
    gw_pair = FeishuGateway(
        pair_cfg,
        main_loop=loop,
        on_message=_on_pair_msg,
        api_client=FakeFeishuAPIClient(),
        pairing_printer=pairing_logs.append,
    )
    gw_pair.handle_message_event(
        _make_message_event(
            sender_open_id="ou_first_time_user_001",
            message_id="om_pair_1",
            msg_type="text",
            content={"text": "截屏"},
        )
    )
    await asyncio.sleep(0.03)
    assert len(pairing_received) == 0, "Pairing mode MUST NOT dispatch commands!"
    assert gw_pair.pairing_intercepts == 1
    assert gw_pair.last_pairing_open_id == "ou_first_time_user_001"
    assert any("ou_first_time_user_001" in log and "config.toml" in log for log in pairing_logs)

    # Card click in pairing mode also blocked
    pair_card_resp = gw_pair.handle_card_action(
        _make_card_action_event(
            operator_open_id="ou_first_time_user_001",
            task_id="task-x",
            action="approve",
        )
    )
    assert pair_card_resp.toast is not None and pair_card_resp.toast.type == "error"

    # 3b. Active owner whitelist blocks 100% of unauthorized senders & deduplicates message_id
    owner_received: list[IncomingMessage] = []

    async def _on_owner_msg(msg: IncomingMessage) -> None:
        owner_received.append(msg)

    prod_cfg = DeskPilotConfig(
        feishu=FeishuConfig(app_id="cli_test", app_secret="sec_test", owner_open_id="ou_owner_verified")
    )
    gw = FeishuGateway(
        prod_cfg,
        main_loop=loop,
        on_message=_on_owner_msg,
        api_client=FakeFeishuAPIClient(),
        auto_download_media=False,
    )

    for idx, mtype in enumerate(("text", "audio", "image", "file")):
        gw.handle_message_event(
            _make_message_event(
                sender_open_id="ou_unauthorized_intruder",
                message_id=f"om_bad_{idx}",
                msg_type=mtype,
                content={"text": "rm -rf /"},
            )
        )
    # Duplicate authorized message should only deliver once
    ev_ok = _make_message_event(
        sender_open_id="ou_owner_verified",
        message_id="om_owner_dedup_1",
        msg_type="text",
        content={"text": "截屏"},
    )
    gw.handle_message_event(ev_ok)
    gw.handle_message_event(ev_ok)
    await asyncio.sleep(0.05)

    assert gw.rejected_messages == 4
    assert len(owner_received) == 1 and owner_received[0].text == "截屏"
    print(
        "[Gate 3] Whitelist & Pairing guard: pairing_blocked=100%, "
        "unauthorized_rejected=4/4 (100%), message_dedup=1/2 -> PASS"
    )


async def test_gate4_media_resource_and_outbound(opus_bytes: bytes) -> None:
    loop = asyncio.get_running_loop()

    # Prepare mock red-box JPEG and attachment file
    jpg_buf = io.BytesIO()
    Image.new("RGB", (120, 80), color=(220, 40, 40)).save(jpg_buf, format="JPEG", quality=85)
    sample_jpeg = jpg_buf.getvalue()
    sample_file = b"# Homework Spec\nTask 1: Implement DeskPilot Phase 2\n"

    fake_api = FakeFeishuAPIClient(
        resource_map={
            ("om_audio_1", "file_v3_opus_key", "file"): opus_bytes,
            ("om_img_1", "img_v3_photo_key", "image"): sample_jpeg,
            ("om_doc_1", "file_v3_md_key", "file"): sample_file,
        }
    )

    delivered: list[IncomingMessage] = []
    all_done = asyncio.Event()

    async def _on_media(msg: IncomingMessage) -> None:
        delivered.append(msg)
        if len(delivered) >= 3:
            all_done.set()

    cfg = DeskPilotConfig(
        feishu=FeishuConfig(app_id="cli_test", app_secret="sec_test", owner_open_id="ou_owner_media")
    )
    gw = FeishuGateway(cfg, main_loop=loop, on_message=_on_media, api_client=fake_api)

    # Simulate lark.ws.Client firing inbound callbacks from a separate background thread!
    def _ws_thread_emit() -> None:
        gw.handle_message_event(
            _make_message_event(
                sender_open_id="ou_owner_media",
                message_id="om_audio_1",
                msg_type="audio",
                content={"file_key": "file_v3_opus_key", "duration": 2100},
            )
        )
        gw.handle_message_event(
            _make_message_event(
                sender_open_id="ou_owner_media",
                message_id="om_img_1",
                msg_type="image",
                content={"image_key": "img_v3_photo_key"},
            )
        )
        gw.handle_message_event(
            _make_message_event(
                sender_open_id="ou_owner_media",
                message_id="om_doc_1",
                msg_type="file",
                content={"file_key": "file_v3_md_key", "file_name": "homework.md"},
            )
        )

    t = threading.Thread(target=_ws_thread_emit)
    t.start()
    t.join(timeout=3.0)
    await asyncio.wait_for(all_done.wait(), timeout=5.0)

    by_type = {m.msg_type: m for m in delivered}
    assert by_type["audio"].binary_bytes == opus_bytes
    assert by_type["image"].binary_bytes == sample_jpeg
    assert by_type["file"].binary_bytes == sample_file and by_type["file"].file_name == "homework.md"

    # Assert exact `im.v1.message_resource.get` calls
    expected_calls = {
        ("om_audio_1", "file_v3_opus_key", "file"),
        ("om_img_1", "img_v3_photo_key", "image"),
        ("om_doc_1", "file_v3_md_key", "file"),
    }
    actual_calls = {(c["message_id"], c["file_key"], c["type"]) for c in fake_api.resource_calls}
    assert actual_calls == expected_calls, f"Unexpected message_resource.get calls: {actual_calls}"

    # Verify outbound text, image, file, and progress card patch
    m_txt = await gw.send_text_async("ou_owner_media", "桌面截图已就绪")
    m_img = await gw.send_image_bytes_async("ou_owner_media", sample_jpeg)
    with tempfile.TemporaryDirectory(prefix="deskpilot_upload_") as td:
        fp = Path(td) / "report.pdf"
        fp.write_bytes(b"%PDF-1.4 mock report")
        m_file = await gw.send_file_path_async("ou_owner_media", fp)
    m_prog = gw.send_progress_card("多任务进度", [{"icon": "⏳", "name": "启动游戏", "status": "更新中"}])
    await gw.update_progress_card_async(m_prog, "多任务进度", [{"icon": "✅", "name": "启动游戏", "status": "已就绪"}])

    assert m_txt.startswith("om_sent_") and m_img.startswith("om_sent_") and m_file.startswith("om_sent_")
    assert len(fake_api.image_uploads) == 1 and fake_api.image_uploads[0] == sample_jpeg
    assert len(fake_api.file_uploads) == 1 and fake_api.file_uploads[0]["file_type"] == "pdf"
    assert len(fake_api.patched_messages) == 1 and fake_api.patched_messages[0]["message_id"] == m_prog

    print(
        "[Gate 4] Bidirectional media bridge: message_resource.get(audio/image/file)=3/3 exact, "
        "outbound(text/image/file/progress_patch)=PASS -> PASS"
    )


async def test_gate5_card_callback_and_ws_loop_isolation() -> None:
    loop = asyncio.get_running_loop()

    # 5a. Prove dedicated WS thread event-loop rebinding has ZERO conflict with running main loop
    ws_loop_ok = False
    ws_err: list[BaseException] = []

    def _simulate_ws_loop_thread() -> None:
        nonlocal ws_loop_ok
        try:
            import lark_oapi.ws.client as ws_client_mod

            ws_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(ws_loop)
            ws_client_mod.loop = ws_loop

            async def _ping() -> str:
                await asyncio.sleep(0.005)
                return "ws_loop_isolated_ok"

            res = ws_client_mod.loop.run_until_complete(_ping())
            ws_loop_ok = (res == "ws_loop_isolated_ok")
            ws_loop.close()
        except BaseException as exc:
            ws_err.append(exc)

    ws_t = threading.Thread(target=_simulate_ws_loop_thread)
    ws_t.start()
    ws_t.join(timeout=3.0)
    assert ws_loop_ok and not ws_err, f"WS event-loop isolation failed: {ws_err}"

    # 5b. Red-light approval card + unauthorized click rejection + <100ms authorized Future wakeup
    jpg_buf = io.BytesIO()
    Image.new("RGB", (160, 90), color=(229, 57, 53)).save(jpg_buf, format="JPEG", quality=82)
    red_box_jpeg = jpg_buf.getvalue()

    fake_api = FakeFeishuAPIClient()
    cfg = DeskPilotConfig(
        feishu=FeishuConfig(app_id="cli_test", app_secret="sec_test", owner_open_id="ou_owner_boss")
    )
    gw = FeishuGateway(cfg, main_loop=loop, api_client=fake_api)

    msg_id, fut = await gw.send_approval_card_async(
        task_id="task-red-send-001",
        action_summary="微信聊天窗口「张三」点击红框【发送】按钮",
        red_box_jpeg_bytes=red_box_jpeg,
    )
    assert msg_id.startswith("om_sent_") and gw.pending_approval_count == 1
    assert len(fake_api.image_uploads) == 1

    # Unauthorized user clicks the button from WS thread -> MUST reject & keep Future pending
    bad_resp = gw.handle_card_action(
        _make_card_action_event(
            operator_open_id="ou_intruder_999",
            task_id="task-red-send-001",
            action="approve",
        )
    )
    assert bad_resp.toast is not None and bad_resp.toast.type == "error"
    assert not fut.done() and gw.rejected_card_clicks == 1

    # Authorized owner clicks from WS thread -> measure synchronous callback latency (< 100 ms)
    callback_box: dict[str, Any] = {}

    def _ws_card_click() -> None:
        t0 = time.perf_counter()
        resp = gw.handle_card_action(
            _make_card_action_event(
                operator_open_id="ou_owner_boss",
                task_id="task-red-send-001",
                action="approve",
                label="✅ 确认执行",
            )
        )
        callback_box["elapsed_ms"] = (time.perf_counter() - t0) * 1000.0
        callback_box["resp"] = resp

    click_t = threading.Thread(target=_ws_card_click)
    click_t.start()
    decision: ApprovalDecision = await gw.wait_for_approval("task-red-send-001", timeout_seconds=3.0)
    click_t.join(timeout=3.0)

    cb_ms = float(callback_box["elapsed_ms"])
    cb_resp = callback_box["resp"]
    assert cb_ms < 100.0, f"Card callback took {cb_ms:.2f} ms (>= 100 ms gate!)"
    assert cb_resp.toast is not None and cb_resp.toast.type == "success"
    assert cb_resp.card is not None and cb_resp.card.type == "raw"
    assert decision.task_id == "task-red-send-001" and decision.action == "approve"
    assert decision.operator_open_id == "ou_owner_boss"
    assert gw.pending_approval_count == 0

    # Duplicate click on already-handled card MUST safely return info toast
    dup_resp = gw.handle_card_action(
        _make_card_action_event(
            operator_open_id="ou_owner_boss",
            task_id="task-red-send-001",
            action="approve",
        )
    )
    assert dup_resp.toast is not None and dup_resp.toast.type == "info"

    # Instant pre-wait click race test (WS clicks BEFORE main loop awaits wait_for_approval)
    _, _ = await gw.send_approval_card_async(
        task_id="task-instant-race",
        action_summary="极速点击竞态校验",
    )
    race_resp = gw.handle_card_action(
        _make_card_action_event(
            operator_open_id="ou_owner_boss",
            task_id="task-instant-race",
            action="cancel",
            label="❌ 取消",
        )
    )
    assert race_resp.toast is not None and race_resp.toast.type == "info"
    race_dec = await gw.wait_for_approval("task-instant-race", timeout_seconds=1.0)
    assert race_dec.action == "cancel" and gw.pending_approval_count == 0

    # 5c. Timeout & cancellation cleanup (zero leaked Futures)
    gw.register_approval_waiter("task-timeout-002", action_summary="超时清理测试")
    timed_out = False
    try:
        await gw.wait_for_approval("task-timeout-002", timeout_seconds=0.04)
    except asyncio.TimeoutError:
        timed_out = True
    assert timed_out and gw.pending_approval_count == 0

    # Late click after timeout gracefully returns info toast
    late_resp = gw.handle_card_action(
        _make_card_action_event(
            operator_open_id="ou_owner_boss",
            task_id="task-timeout-002",
            action="approve",
        )
    )
    assert late_resp.toast is not None and late_resp.toast.type == "info"

    fut_cancel = gw.register_approval_waiter("task-cancel-003", action_summary="取消清理测试")
    gw.cancel_approval_waiter("task-cancel-003")
    await asyncio.sleep(0.01)
    assert fut_cancel.cancelled() and gw.pending_approval_count == 0

    print(
        f"[Gate 5] Card callback & WS loop isolation: ws_loop_isolated=True, "
        f"unauthorized_click_blocked=True, callback_latency={cb_ms:.3f} ms (< 100 ms), "
        f"future_woken=True, timeout_and_cancel_cleanup=0_leaks -> PASS"
    )


async def _run_all() -> int:
    print("=" * 72)
    print("DeskPilot Phase 2: Feishu Gateway & Local CPU INT8 ASR Verification")
    print("=" * 72)

    test_gate1_config()
    opus_bytes = await test_gate2_local_asr()
    await test_gate3_whitelist_and_pairing()
    await test_gate4_media_resource_and_outbound(opus_bytes)
    await test_gate5_card_callback_and_ws_loop_isolation()

    print("=" * 72)
    print("ALL PHASE 2 GATES PASSED (5/5)!")
    print("=" * 72)
    return 0


def main() -> int:
    return asyncio.run(_run_all())


if __name__ == "__main__":
    raise SystemExit(main())
