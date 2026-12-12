"""Exercise the fork's v1 socket through a real controller and a private FakeEcho."""

import asyncio
import base64
import struct

import aiohttp

from harness import FRAME_BYTES, wait_for
from test_voice_turn import SPEECH, _reply, _turn_row, room


def test_private_wake_external_backend_with_ha_connected(scenario):
    async def body(ctl):
        async with room(ctl) as (echo, ha, tts):
            headers = {"Authorization": f"Bearer {ctl.admin_token()}"}
            async with aiohttp.ClientSession(f"http://127.0.0.1:{ctl.api_port}", headers=headers) as client:
                async with client.patch("/api/system/config", json={"voiceBackend": "external"}) as res:
                    assert res.status == 200, await res.text()
                async with client.ws_connect("/api/voice") as ws:
                    hello = await ws.receive_json(timeout=5)
                    assert hello["protocolVersion"] == 1 and hello["voiceBackend"] == "external"
                    assert hello["feedbackPlayback"] and hello["adaptiveEndpointing"]
                    assert hello["acknowledgementListening"]
                    sid = await echo.wake(SPEECH)
                    start = await ws.receive_json(timeout=5)
                    assert start["type"] == "turn_start" and start["deviceId"] == echo.device_id
                    ids = {key: start[key] for key in ("deviceId", "sessionId")}
                    audio = bytearray()
                    async with asyncio.timeout(10):
                        while True:
                            msg = await ws.receive_json()
                            assert ids.items() <= msg.items()
                            if msg["type"] == "audio_end":
                                assert msg["reason"] == "speech_end"
                                break
                            assert msg["type"] == "audio"
                            audio.extend(base64.b64decode(msg["data"], validate=True))
                    assert any(audio)
                    # A private v1 grant closes before the response. Late
                    # microphone frames on the separate data socket must not
                    # reach the external peer after input has ended.
                    await wait_for(lambda: echo.closed(sid), 5, "private grant to close")
                    late_frame = b"\x07" + struct.pack(">IH", sid, 65500) + SPEECH[:FRAME_BYTES]
                    await echo._data.send(late_frame)
                    pcm, url = _reply(tts)
                    await ws.send_json(dict(ids, type="turn_response", audioUrl=url, text="Test reply"))
                    for kind in ("play_started", "play_finished", "turn_finished"):
                        msg = await ws.receive_json(timeout=15)
                        assert ids.items() <= msg.items() and msg["type"] == kind
                        if kind == "play_started":
                            await echo._data.send(late_frame)
                    assert echo.closed(sid) and not ha.starts
                    assert echo.voice_eos == 1 and echo.voice.startswith(pcm)
                    assert (await _turn_row(ctl, echo, 1))["outcome"] == "ok"

    scenario(body)
