"""One authenticated external voice connection, with explicitly owned turns.

Device capture, endpointing and playback remain local. No HA protocol or run
barrier is involved in these sessions. Sends are serialised and time bounded;
there is no unbounded audio/message queue.
"""

import asyncio
import base64
import contextlib
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import numpy as np
from aiohttp import web

import em_tts_audio
import em_speechgate
import em_turnclock

log = logging.getLogger("echomuse")
MAX_MESSAGE = 16 * 1024
MAX_CHUNK = 64 * 1024
MAX_SESSIONS = 32
MAX_URL = 2048
MAX_TEXT = 4096
MAX_ERROR = 512
MAX_PLAY_BYTES = 12 * 1024 * 1024
SEND_TIMEOUT = 2.0
INPUT_TIMEOUT = 20.0
TURN_TIMEOUT = 120.0


def _string(message, key, limit=128):
    value = message.get(key)
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ValueError(f"invalid {key}")
    return value


def _url(message):
    value = _string(message, "audioUrl", MAX_URL)
    parsed = urlsplit(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("audioUrl must be an HTTP(S) URL without credentials")
    return value


@dataclass
class Turn:
    device: object
    owner: object
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    response: object = None
    phase: str = "listening"
    reason: str = "cancelled"
    outcome: str = "error"
    audio_bytes: int = 0
    playback_ms: float = -1
    tts_bytes: int = 0
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    continue_conversation: bool = False
    feedback_active: bool = False
    feedback_request: str | None = None
    feedback_ids: set = field(default_factory=set)
    adaptive_endpoint: bool = False
    maximum_quiet: float = 1.0
    input_end: asyncio.Event = field(default_factory=asyncio.Event)
    last_speech_bytes: int = 0
    acknowledgement_request: str | None = None

    def message(self, kind, **values):
        return dict(type=kind, sessionId=self.session_id,
                    deviceId=self.device.device_id, **values)


@dataclass
class AcknowledgementWindow:
    request_id: str
    owner: object
    task: object = None
    acknowledged: bool = False
    started: bool = False


class ExternalVoiceBackend:
    def __init__(self):
        self.client = None
        self.ready = False
        self._send_lock = asyncio.Lock()
        self.turns = {}
        self.plays = {}
        self._play_callbacks = {}
        self._tone_callbacks = {}
        self._listen_callbacks = {}
        self.listens = {}
        self.get_device = lambda device_id: None
        self.persist = None

    def register_device(self, device_id, play, tone=None, listen=None):
        self._play_callbacks[device_id] = play
        if tone is not None:
            self._tone_callbacks[device_id] = tone
        if listen is not None:
            self._listen_callbacks[device_id] = listen

    def device_gone(self, device_id):
        self.cancel_voice_turn(device_id, reason="disconnect")
        self._play_callbacks.pop(device_id, None)
        self._tone_callbacks.pop(device_id, None)
        self._listen_callbacks.pop(device_id, None)

    def claim(self, client):
        if self.client is not None:
            return False
        self.client = client
        log.info("External voice backend connected")
        return True

    async def release(self, client):
        if self.client is not client:
            return
        # Keep the slot reserved through cleanup: a replacement socket must
        # never inherit a previous socket's sessions or playback tasks.
        self.ready = False
        turns = tuple(self.turns.values())
        for turn in turns:
            if turn.owner is client:
                self.cancel_voice_turn(turn.device.device_id, reason="disconnect")
        tasks = tuple(self.plays.values()) + tuple(window.task for window in self.listens.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*(asyncio.wait_for(t.finished.wait(), 5.0) for t in turns),
                             return_exceptions=True)
        self.client = None
        log.info("External voice backend disconnected")

    def has_turn(self, device_id):
        return any(t.device.device_id == device_id for t in self.turns.values())

    def can_serve_turn(self, device_id):
        return (self.ready and self.client is not None and not self.client.closed
                and not any(target == device_id for _, target in self.plays)
                and len(self.turns) + len(self.plays) < MAX_SESSIONS)

    async def send(self, owner, message):
        async def write():
            async with self._send_lock:
                if self.client is not owner or owner.closed:
                    raise ConnectionError("external backend disconnected")
                await owner.send_json(message)
        try:
            await asyncio.wait_for(write(), SEND_TIMEOUT)
        except (asyncio.TimeoutError, ConnectionError):
            if self.client is owner:
                self.ready = False
                close = getattr(owner, "close", None)
                if close is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(close(code=1011, message=b"Voice send failed"), SEND_TIMEOUT)
            raise

    def cancel_voice_turn(self, device_id, reason="cancelled", **unused):
        window = self.listens.get(device_id)
        if window is not None and window.task is not asyncio.current_task():
            window.task.cancel()
        for (_, target), task in tuple(self.plays.items()):
            if target == device_id:
                task.cancel()
        for turn in tuple(self.turns.values()):
            if turn.device.device_id == device_id and not turn.cancelled.is_set():
                turn.reason = {"barged": "barge_in", "muted": "mute"}.get(reason, reason)
                turn.cancelled.set()
                turn.device.cancel_event.set()

    async def trigger_voice_turn(self, device, on_thinking, post_turn_play,
                                 trigger_label="unknown", preroll_discard=0):
        wake = device.last_wake
        device.last_wake = None
        if not self.can_serve_turn(device.device_id):
            log.warning("[%s] External voice backend unavailable", device.device_id)
            return False
        if self.has_turn(device.device_id):
            raise RuntimeError("device already has an external turn")
        turn = Turn(device, self.client)
        if trigger_label == "acknowledgement":
            window = self.listens.get(device.device_id)
            if window is None or window.owner is not self.client:
                raise RuntimeError("acknowledgement window is closed")
            turn.acknowledgement_request = window.request_id
            wake = None
        turn.response = asyncio.get_running_loop().create_future()
        self.turns[turn.session_id] = turn
        started = time.monotonic()
        work = asyncio.create_task(self._run(turn, wake, trigger_label,
                                            preroll_discard, on_thinking, post_turn_play))
        cancel = asyncio.create_task(device.cancel_event.wait())
        aborted = asyncio.create_task(turn.cancelled.wait())
        try:
            done, _ = await asyncio.wait({work, cancel, aborted}, timeout=TURN_TIMEOUT,
                                         return_when=asyncio.FIRST_COMPLETED)
            if work in done and not device.cancel_event.is_set() and not turn.cancelled.is_set():
                await work
            else:
                if not done:
                    turn.reason = "timeout"
                elif device.barge_detected:
                    turn.reason = "barge_in"
                turn.cancelled.set()
                turn.outcome = "cancelled"
        except asyncio.CancelledError:
            turn.reason = "disconnect"
            turn.cancelled.set()
            raise
        except asyncio.TimeoutError:
            turn.reason = "timeout"
            turn.cancelled.set()
            turn.outcome = "timeout"
        except Exception as error:
            turn.reason = "failure"
            turn.cancelled.set()
            log.warning("[%s] External session %s failed during %s (%s)",
                        device.device_id, turn.session_id, turn.phase, type(error).__name__)
        finally:
            # Invalidate before any await. Late responses can never revive it.
            self.turns.pop(turn.session_id, None)
            feedback = self.plays.get((turn.feedback_request, device.device_id))
            if feedback is not None:
                feedback.cancel()
                await asyncio.gather(feedback, return_exceptions=True)
            for task in (work, cancel, aborted):
                task.cancel()
            await asyncio.gather(work, cancel, aborted, return_exceptions=True)
            if turn.cancelled.is_set():
                turn.outcome = {"barge_in": "barged", "mute": "muted"}.get(turn.reason, turn.outcome)
                with contextlib.suppress(Exception):
                    await device.send_control({"type": "speaker_flush"})
                with contextlib.suppress(Exception):
                    if turn.phase == "speaking" and turn.reason == "failure":
                        await self.send(turn.owner, turn.message("play_failed", message="playback failed"))
                    await self.send(turn.owner, turn.message("turn_cancel", reason=turn.reason))
            else:
                with contextlib.suppress(Exception):
                    await self.send(turn.owner, turn.message("turn_finished", outcome=turn.outcome))
            log.info("[%s] External session %s ended: %s", device.device_id,
                     turn.session_id, turn.reason if turn.cancelled.is_set() else turn.outcome)
            if self.persist is not None:
                wi = wake or {}
                record = dict(ts=time.time(), trigger=trigger_label,
                              wake_model=wi.get("model"), wake_score=wi.get("score"),
                              wake_threshold=wi.get("threshold"), noise_floor=wi.get("noise_floor"),
                              outcome=turn.outcome, total_ms=(time.monotonic() - started) * 1000,
                              audio_ms=turn.audio_bytes / 32, playback_ms=turn.playback_ms,
                              tts_bytes=turn.tts_bytes)
                try:
                    await self.persist(device, record)
                except Exception:
                    log.exception("[%s] External turn diagnostics failed", device.device_id)
                device.turn_history.append(record)
                device.last_turn_outcome = turn.outcome
            turn.finished.set()
        return (turn.continue_conversation and turn.outcome == "ok"
                and not turn.cancelled.is_set() and not device.cancel_event.is_set())

    async def _run(self, turn, wake, trigger, discard, on_thinking, play):
        info = dict(trigger="wakeword" if trigger.startswith("wakeword") else trigger,
                    audio=dict(sampleRate=16000, sampleWidth=2, channels=1, encoding="pcm_s16le"))
        if wake:
            for source, target in (("model", "wakeWord"), ("score", "wakeScore"),
                                   ("threshold", "wakeThreshold"), ("noise_floor", "noiseFloor")):
                if source in wake:
                    info[target] = wake[source]
        if turn.acknowledgement_request is not None:
            info["acknowledgementRequestId"] = turn.acknowledgement_request
        await self.send(turn.owner, turn.message("turn_start", **info))
        log.info("[%s] External session %s started: %s", turn.device.device_id, turn.session_id, trigger)
        reason = await asyncio.wait_for(self._input(turn, discard), INPUT_TIMEOUT)
        await self.send(turn.owner, turn.message("audio_end", reason=reason))
        log.info("[%s] External session %s input ended: %s", turn.device.device_id, turn.session_id, reason)
        if reason != "speech_end":
            turn.outcome = reason
            return
        turn.phase = "thinking"
        await on_thinking()
        message = await turn.response
        if message["type"] == "turn_acknowledgement":
            turn.outcome = "acknowledged" if message["acknowledged"] else "ignored"
            return
        if message["type"] == "turn_error":
            log.warning("[%s] External session %s error: %r", turn.device.device_id,
                        turn.session_id, message.get("message", "")[:MAX_ERROR])
            turn.outcome = "error"
            return
        turn.phase = "speaking"
        await self.send(turn.owner, turn.message("play_started"))
        log.info("[%s] External session %s playback started", turn.device.device_id, turn.session_id)
        playback_start = time.monotonic()
        async with contextlib.aclosing(em_tts_audio.stream(message["audioUrl"])) as chunks:
            count = await play(chunks)
        turn.playback_ms = (time.monotonic() - playback_start) * 1000
        turn.tts_bytes = count
        if turn.device.cancel_event.is_set() or turn.cancelled.is_set():
            return
        if not count:
            raise RuntimeError("response contained no playable audio")
        turn.outcome = "ok"
        turn.continue_conversation = message.get("continueConversation", False)
        await self.send(turn.owner, turn.message("play_finished"))

    async def _input(self, turn, discard):
        """Reuse EchoMuse's speech gate, local endpoint clock and ASR denoiser."""
        device = turn.device
        vad = em_speechgate.new_turn()
        gate = em_speechgate.SpeechGate() if vad is not None else None
        denoiser = None
        if getattr(device, "ns_asr", False):
            import em_ns
            if em_ns.available():
                try:
                    denoiser = em_ns.StreamingDenoiser()
                except Exception:
                    log.warning("[%s] NS init failed; streaming raw audio", device.device_id)
        started = time.monotonic()
        first_audio = first_speech = last_speech = None
        speech = False
        early_locked = False

        def audible(chunk):
            samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float64) / 32768
            rms = float(np.sqrt(np.mean(samples ** 2))) if samples.size else 0
            return rms >= max(3 * getattr(device, "noise_floor", 0.0), 0.004)

        capture = bytearray() if getattr(device, "save_utterances", False) else None
        device.last_utterance_pcm = None
        try:
            while True:
                if turn.input_end.is_set():
                    return "speech_end"
                now = time.monotonic()
                quiet, _ = em_turnclock.no_speech_verdict(now, started, first_audio, speech)
                if quiet:
                    return "no_speech_timeout"
                ended, _ = em_turnclock.ha_vad_stalled_verdict(
                    now, speech, False, first_speech, last_speech,
                    grace=0.0 if turn.adaptive_endpoint else em_turnclock.HA_VAD_GRACE,
                    fallback_silence=turn.maximum_quiet)
                if ended:
                    return "speech_end"
                try:
                    payload = await asyncio.wait_for(device.voice_queue.get(), 0.1)
                except asyncio.TimeoutError:
                    continue
                if payload is None or isinstance(payload, str):
                    return "no_speech_timeout" if payload == "vad_no_speech_timeout" else "speech_end"
                if not isinstance(payload, bytes) or len(payload) > MAX_CHUNK or len(payload) % 2:
                    raise ValueError("invalid microphone chunk")
                # Feedback is not user speech. Keep consuming capture without restarting
                # the microphone or feeding our own wake cue to the speech gate.
                if turn.feedback_active:
                    continue
                if discard:
                    discard -= 1
                    continue
                if first_audio is None:
                    first_audio = time.monotonic()
                frames = [payload]
                if gate is not None:
                    prob = await asyncio.to_thread(vad.prob, payload)
                    frames = gate.push(payload, prob)
                    if gate.open and not speech:
                        speech = True
                        await device.beam_lock()
                    elif not gate.open and not early_locked and audible(payload):
                        # Match the upstream beam assist. Only the gate may
                        # release PCM or suppress the no-speech timeout.
                        early_locked = True
                        await device.beam_lock()
                for payload in frames:
                    is_speech = audible(payload)
                    if is_speech:
                        last_speech = time.monotonic()
                        if first_speech is None:
                            first_speech = last_speech
                        if not speech:
                            speech = True
                            await device.beam_lock()
                    if denoiser is not None:
                        try:
                            payload = await asyncio.to_thread(denoiser.process, payload)
                        except Exception:
                            denoiser = None
                            log.warning("[%s] NS failed; streaming raw audio", device.device_id)
                    if capture is not None:
                        import em_recordings
                        room = em_recordings.MAX_UTTERANCE_BYTES - len(capture)
                        capture.extend(payload[:max(0, room)])
                    turn.audio_bytes += len(payload)
                    if is_speech:
                        turn.last_speech_bytes = turn.audio_bytes
                    await self.send(turn.owner, turn.message("audio", data=base64.b64encode(payload).decode("ascii")))
        finally:
            if capture:
                device.last_utterance_pcm = bytes(capture)

    async def handle(self, owner, message):
        if not isinstance(message, dict):
            raise ValueError("message must be an object")
        kind = _string(message, "type")
        device_id = _string(message, "deviceId")
        if kind in ("listen_for_acknowledgement", "stop_acknowledgement_listen"):
            if owner is not self.client or not self.ready:
                raise ValueError("external backend does not own this connection")
            request_id = _string(message, "requestId")
            window = self.listens.get(device_id)
            if kind == "stop_acknowledgement_listen":
                if window is not None and window.request_id == request_id and window.owner is owner:
                    window.task.cancel()
                return
            duration = message.get("durationMs")
            if type(duration) is not int or not 1 <= duration <= 30000:
                raise ValueError("invalid acknowledgement duration")
            import em_voice_backend
            device = self.get_device(device_id)
            if (em_voice_backend.name() != "external" or device is None
                    or getattr(device, "muted", False) or device_id not in self._listen_callbacks
                    or window is not None or device.voice_lock.locked() or self.has_turn(device_id)
                    or any(target == device_id for _, target in self.plays)
                    or len(self.turns) + len(self.plays) + len(self.listens) >= MAX_SESSIONS):
                await self.send(owner, dict(type="acknowledgement_listen_result", deviceId=device_id,
                                           requestId=request_id, status="rejected"))
                return
            window = AcknowledgementWindow(request_id, owner)
            self.listens[device_id] = window
            window.task = asyncio.create_task(self._listen(device, window, duration / 1000))
            window.task.add_done_callback(lambda done: self.listens.pop(device_id, None)
                                          if self.listens.get(device_id) is window else None)
            return
        if kind in ("turn_input_policy", "turn_input_end"):
            session_id = _string(message, "sessionId")
            turn = self.turns.get(session_id)
            if (turn is None or turn.owner is not owner or owner is not self.client
                    or turn.device.device_id != device_id
                    or turn.cancelled.is_set() or turn.device.cancel_event.is_set()):
                raise ValueError("unknown, stale or closed input session")
            if kind == "turn_input_policy":
                if turn.phase != "listening":
                    raise ValueError("input is no longer open")
                limit = message.get("maximumQuietMs")
                if type(limit) is not int or not 900 <= limit <= 2000:
                    raise ValueError("invalid input silence limit")
                turn.maximum_quiet = limit / 1000
                turn.adaptive_endpoint = True
                return
            observed = message.get("audioBytes")
            request_id = _string(message, "requestId")
            accepted = (turn.phase == "listening" and turn.adaptive_endpoint and not turn.feedback_active
                        and type(observed) is int
                        and 0 < turn.last_speech_bytes <= observed <= turn.audio_bytes)
            if accepted:
                turn.input_end.set()
            await self.send(owner, turn.message("input_end_result", requestId=request_id, accepted=accepted))
            return
        if kind == "set_volume":
            if owner is not self.client or not self.ready:
                raise ValueError("external backend does not own this connection")
            import math
            import em_volume
            import em_esphome
            request_id = _string(message, "requestId")
            volume = message.get("volume")
            device = self.get_device(device_id)
            valid = (type(volume) in (int, float) and math.isfinite(volume)
                     and 0 <= volume <= 1 and device is not None
                     and device_id in self._play_callbacks)
            if not valid:
                await self.send(owner, dict(type="volume_result", deviceId=device_id,
                                           requestId=request_id, status="rejected"))
                return
            level = em_volume.ha_volume_to_device(volume)
            server = em_esphome.get_server(device_id)
            if server is not None:
                server.output_mute.volume_set(level)
            await device.send_control(dict(type="volume_set", level=level))
            await self.send(owner, dict(type="volume_result", deviceId=device_id,
                                       requestId=request_id, status="sent"))
            return
        if kind == "tone":
            session_id = _string(message, "sessionId")
            request_id = _string(message, "requestId")
            turn = self.turns.get(session_id)
            key = (request_id, device_id)
            if (turn is None or turn.owner is not owner or turn.device.device_id != device_id
                    or turn.cancelled.is_set() or turn.device.cancel_event.is_set()
                    or turn.phase not in ("listening", "thinking") or turn.response.done()
                    or request_id in turn.feedback_ids or len(turn.feedback_ids) >= 64
                    or device_id not in self._tone_callbacks
                    or any(target == device_id for _, target in self.plays)):
                raise ValueError("unknown, stale or busy feedback session")
            url = _url(message)
            turn.feedback_active = True
            turn.feedback_request = request_id
            turn.feedback_ids.add(request_id)
            task = asyncio.create_task(self._tone(owner, key, turn, url))
            self.plays[key] = task
            def cleanup(done):
                if self.plays.get(key) is done:
                    self.plays.pop(key, None)
                if turn.feedback_request == request_id:
                    turn.feedback_active = False
                    turn.feedback_request = None
            task.add_done_callback(cleanup)
            return
        if kind in ("turn_response", "turn_error", "turn_cancel", "turn_acknowledgement"):
            session_id = _string(message, "sessionId")
            turn = self.turns.get(session_id)
            if (turn is None or turn.owner is not owner or turn.device.device_id != device_id
                    or turn.cancelled.is_set() or turn.device.cancel_event.is_set()):
                raise ValueError("unknown or stale session")
            if kind == "turn_cancel":
                self.cancel_voice_turn(device_id, reason="backend_cancel")
                return
            if turn.phase != "thinking" or turn.response.done():
                raise ValueError("session is not awaiting a response")
            if turn.feedback_active:
                raise ValueError("feedback playback is still active")
            if kind == "turn_acknowledgement":
                window = self.listens.get(device_id)
                acknowledged = message.get("acknowledged")
                if (window is None or window.owner is not owner
                        or turn.acknowledgement_request != window.request_id
                        or message.get("requestId") != window.request_id or type(acknowledged) is not bool):
                    raise ValueError("unknown or stale acknowledgement window")
                window.acknowledged = acknowledged
                turn.response.set_result(dict(type=kind, acknowledged=acknowledged))
                return
            if kind == "turn_response":
                _url(message)
                if not isinstance(message.get("continueConversation", False), bool):
                    raise ValueError("invalid continueConversation")
                if "text" in message and (not isinstance(message["text"], str) or len(message["text"]) > MAX_TEXT):
                    raise ValueError("invalid text")
            elif not isinstance(message.get("message", ""), str):
                raise ValueError("invalid error message")
            # Store only fields the controller needs, bounded independently.
            turn.response.set_result(dict(type=kind, audioUrl=message.get("audioUrl"),
                                          continueConversation=message.get("continueConversation", False),
                                          message=message.get("message", "")[:MAX_ERROR]))
            log.info("[%s] External session %s received %s", device_id, session_id, kind)
            return
        if kind not in ("play", "stop"):
            raise ValueError("unknown message type")
        request_id = _string(message, "requestId")
        key = (request_id, device_id)
        if kind == "stop":
            task = self.plays.get(key)
            if task is None:
                raise ValueError("unknown playback request")
            task.cancel()
            return
        import em_voice_backend
        if em_voice_backend.name() != "external":
            raise ValueError("external voice backend is not selected")
        device = self.get_device(device_id)
        if device is None or device_id not in self._play_callbacks:
            raise ValueError("device is not connected")
        if message.get("kind", "announcement") != "announcement":
            raise ValueError("only announcement playback is supported")
        url = _url(message)
        if (key in self.plays or any(target == device_id for _, target in self.plays)
                or device_id in self.listens
                or device.voice_lock.locked() or self.has_turn(device_id)
                or len(self.turns) + len(self.plays) >= MAX_SESSIONS):
            raise ValueError("device or backend busy")
        task = asyncio.create_task(self._play(owner, key, device, url))
        self.plays[key] = task
        # Cancellation before the coroutine first runs skips its finally.
        task.add_done_callback(lambda done: self.plays.pop(key, None)
                               if self.plays.get(key) is done else None)

    async def _listen(self, device, window, duration):
        status = dict(deviceId=device.device_id, requestId=window.request_id)
        reason = "timeout"

        async def opened():
            if not window.started:
                window.started = True
                await self.send(window.owner, dict(type="acknowledgement_listen_result", status="started", **status))

        try:
            async with asyncio.timeout(duration):
                while not window.acknowledged:
                    if getattr(device, "muted", False):
                        reason = "muted"
                        break
                    await self._listen_callbacks[device.device_id](opened)
                    if not window.started:
                        raise RuntimeError("microphone was not opened")
                    # Reopen after unrelated speech or the ordinary no-speech timeout,
                    # without extending the original window deadline.
                    await asyncio.sleep(0)
                if window.acknowledged:
                    reason = "acknowledged"
        except TimeoutError:
            pass
        except asyncio.CancelledError:
            reason = "cancelled"
        except Exception as error:
            reason = "failed"
            log.warning("[%s] Acknowledgement listening failed (%s)", device.device_id, type(error).__name__)
        finally:
            if self.listens.get(device.device_id) is window:
                self.listens.pop(device.device_id, None)
            with contextlib.suppress(Exception):
                if not window.started:
                    await self.send(window.owner, dict(type="acknowledgement_listen_result", status="rejected", **status))
                await self.send(window.owner, dict(type="acknowledgement_listen_finished", reason=reason, **status))

    async def _tone(self, owner, key, turn, url):
        status = dict(requestId=key[0], deviceId=key[1], sessionId=turn.session_id)
        try:
            async with asyncio.timeout(5):
                pcm = bytearray()
                async with contextlib.aclosing(em_tts_audio.stream(url)) as chunks:
                    async for chunk in chunks:
                        if len(pcm) + len(chunk) > 48000 * 2 * 3:
                            raise ValueError("feedback exceeds three seconds")
                        pcm.extend(chunk)
                if not pcm or turn.cancelled.is_set() or turn.device.cancel_event.is_set():
                    raise ValueError("feedback unavailable")
                await self.send(owner, dict(type="play_started", **status))
                if await self._tone_callbacks[turn.device.device_id](bytes(pcm)) is False:
                    raise RuntimeError("feedback cancelled")
                # Clear before acknowledging so the next cue/response can follow.
                turn.feedback_active = False
                turn.feedback_request = None
                self.plays.pop(key, None)
                await self.send(owner, dict(type="play_finished", **status))
        except asyncio.CancelledError:
            if turn.feedback_request == key[0]:
                turn.feedback_active = False
                turn.feedback_request = None
            self.plays.pop(key, None)
            with contextlib.suppress(Exception):
                await turn.device.send_control({"type": "speaker_flush"})
                await self.send(owner, dict(type="play_finished", reason="cancelled", **status))
        except Exception:
            if turn.feedback_request == key[0]:
                turn.feedback_active = False
                turn.feedback_request = None
            self.plays.pop(key, None)
            with contextlib.suppress(Exception):
                await turn.device.send_control({"type": "speaker_flush"})
                await self.send(owner, dict(type="play_failed", message="feedback failed", **status))
        finally:
            if turn.feedback_request == key[0]:
                turn.feedback_active = False
                turn.feedback_request = None
            if self.plays.get(key) is asyncio.current_task():
                self.plays.pop(key, None)

    async def _play(self, owner, key, device, url):
        status = dict(requestId=key[0], deviceId=key[1])
        try:
            async with asyncio.timeout(TURN_TIMEOUT), device.voice_lock:
                pcm = bytearray()
                async with contextlib.aclosing(em_tts_audio.stream(url)) as chunks:
                    async for chunk in chunks:
                        if len(pcm) + len(chunk) > MAX_PLAY_BYTES:
                            raise ValueError("announcement too long")
                        pcm.extend(chunk)
                if not pcm:
                    raise ValueError("announcement contained no audio")
                await self.send(owner, dict(type="play_started", **status))
                if await self._play_callbacks[device.device_id](bytes(pcm)) is False:
                    raise RuntimeError("announcement cancelled")
                await self.send(owner, dict(type="play_finished", **status))
        except asyncio.CancelledError:
            device.cancel_event.set()
            with contextlib.suppress(Exception):
                await device.send_control({"type": "speaker_flush"})
            with contextlib.suppress(Exception):
                await self.send(owner, dict(type="play_finished", reason="cancelled", **status))
        except Exception as error:
            log.warning("[%s] External announcement %s failed (%s)",
                        device.device_id, key[0], type(error).__name__)
            with contextlib.suppress(Exception):
                await device.send_control({"type": "speaker_flush"})
            with contextlib.suppress(Exception):
                await self.send(owner, dict(type="play_failed", message="playback failed", **status))
        finally:
            self.plays.pop(key, None)

    async def websocket(self, request, controller_version, voice_backend):
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=MAX_MESSAGE)
        # Reserve synchronously before prepare() yields: simultaneous upgrades
        # cannot both win. A failed upgrade also releases its reservation.
        if not self.claim(ws):
            raise web.HTTPConflict(reason="External voice backend already connected")
        try:
            await ws.prepare(request)
            await self.send(ws, dict(type="hello", protocolVersion=1,
                                     controllerVersion=controller_version, voiceBackend=voice_backend,
                                     feedbackPlayback=True, volumeControl=True,
                                     adaptiveEndpointing=True, acknowledgementListening=True))
            self.ready = True
            async for incoming in ws:
                if incoming.type != web.WSMsgType.TEXT:
                    if incoming.type in (web.WSMsgType.CLOSE, web.WSMsgType.ERROR):
                        break
                    await self.send(ws, dict(type="protocol_error", message="JSON text required"))
                    continue
                try:
                    message = json.loads(incoming.data)
                    await self.handle(ws, message)
                except (ValueError, TypeError, KeyError):
                    # Never echo raw JSON, credentials, audio, or supplied URLs.
                    log.warning("External voice message rejected")
                    await self.send(ws, dict(type="protocol_error", message="invalid message or stale request"))
        finally:
            await self.release(ws)
        return ws


backend = ExternalVoiceBackend()
