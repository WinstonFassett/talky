#
# Copyright (c) 2026, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""In-process voice channel for talky's MCP server — ticket 58db.

This module is the heart of the "hot voice channel" refactor. It replaces
the old child-process-based voice path (``agent_ipc.py`` + ``agent.py`` +
``bot.py``), which spawned a separate pipecat process for every convo and
required ~12s of cold-start latency per ``start_convo``.

## Architecture

One ``VoiceChannel`` instance per MCP server process, held on the Starlette
app state. It owns:

- **Pre-warmed services** — STT provider + ``VoiceProfileSwitcher`` are
  instantiated once at lifespan startup so the "first connection" path is
  fast. Pipecat services have ``start()``/``stop()`` lifecycles tied to a
  pipeline, so the pre-warmed *instances* can't be reused across pipelines
  directly. Instead, pre-warming pulls model config / credentials into
  memory so that *new* instances created per connection construct in
  milliseconds rather than seconds.

- **Active pipeline task** — exactly one pipeline lives at a time, built
  on the ``on_connection`` callback from ``SmallWebRTCRequestHandler``
  when a browser peer arrives. The pipeline runs as an ``asyncio.Task`` on
  the MCP server's event loop. No ``multiprocessing.Process``.

- **User-speech queue** — an ``asyncio.Queue`` of transcribed user
  utterances, populated by the aggregator's ``on_user_turn_stopped``
  handler and drained by :meth:`VoiceChannel.listen`.

## Lifecycle events

| Event                          | What happens                                |
| ------------------------------ | ------------------------------------------- |
| Lifespan startup               | ``warmup()`` loads profile config / STT     |
| Browser POST /api/offer        | ``on_connection()`` → ``attach(conn)``      |
| ``attach()``                   | Build fresh pipeline, start asyncio task    |
| ``convo_speak(text)``          | :meth:`speak` queues ``LLMTextFrame``       |
| ``convo_listen()``             | :meth:`listen` awaits the speech queue      |
| Browser disconnect / reload    | Transport event → :meth:`_disconnect_cleanup` |
| ``detach()``                   | Cancel pipeline task, clear refs            |
| ``request_leave`` (agent exit) | :meth:`request_leave` — signoff + grace     |
| Lifespan shutdown              | :meth:`shutdown` — drain any pending work   |

## Intentional differences from the old ``PipecatMCPAgent``

- No ``_started`` flag. Liveness is read off the actual task state
  (``task.has_finished() / self._runner_task.done()``). This fixes the
  d5e6 reconnect-zombie pattern at the source — there's nothing to go
  stale.
- No ``_DISCONNECT_SENTINEL`` queue poisoning. ``listen()`` races the
  speech queue against a disconnect event directly.
- No child ``bot.py`` lookup. The pipeline is built in-process with an
  explicit function; ``pipecat.runner.run`` is not involved at all, so
  the sys.path bot-discovery bug (bb5a) cannot recur.
- STT / VoiceProfileSwitcher are constructed fresh per connection, not
  reused. Pipecat services' lifecycle is pipeline-bound — we learned
  from the 58db spike that reusing service instances across pipelines
  leaves them in a broken post-``stop()`` state. Pre-warming loads the
  heavy stuff into memory so fresh construction is near-free.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

from loguru import logger

# Only a turn interrupted this recently is resumed after a restart (WIN-536).
INTERRUPTED_TURN_MAX_AGE_SECS = 30 * 60
# A browser that left mid-turn ends that turn this long after, unless the daemon is stopping.
PEER_LEFT_CLEAR_DELAY_SECS = 5.0
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import (
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    OutputAudioRawFrame,
    UserStartedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.service_switcher import ServiceSwitcherStrategyManual
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_response_universal import (
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.turns.user_stop.speech_timeout_user_turn_stop_strategy import (
    SpeechTimeoutUserTurnStopStrategy,
)
from pipecat.turns.user_turn_strategies import UserTurnStrategies

from talky.convos import default_store
from talky.convos.session import ConvoSession, native_session_id_of
from talky.convos.transcript_sink import (
    ConvoAssistantTranscriptProcessor,
    TalkyUserTranscriptProcessor,
)
from talky.server.agent_ext import AgentExtensionLLMService
from talky.server.event_bus import event_bus
from talky.server.lazy_switcher import LazyLLMSwitcher
from talky.server.mcp_driver import MCPDriverLLMService
from talky.server.turn import TalkyUserTurnDetector, UserTurnTextFrame


def _resolve_backend_adapter_class(pm: Any, backend_name: str) -> Any:
    """Resolve the Backend Adapter class for a Backend without instantiating.

    See UBIQUITOUS_LANGUAGE.md. Used by the build loop to call ``status()``
    before deciding whether to construct a Live Adapter.
    """
    backend = pm.get_llm_backend(backend_name)
    if backend is None:
        raise ValueError(f"backend {backend_name!r} not configured")
    module_path = ".".join(backend.service_class.split(".")[:-1])
    class_name = backend.service_class.split(".")[-1]
    llm_module = importlib.import_module(module_path)
    return getattr(llm_module, class_name)


def _instantiate_llm_backend(pm: Any, backend_name: str, resume: Optional[str] = None) -> Any:
    """Build a fresh LLM service instance for the named backend.

    ``resume`` (a convo's native session id, WIN-534) is passed to backends
    whose constructor takes ``resume=``; it wins over talky-args.json.
    """
    import json as _json
    from pathlib import Path as _Path

    backend = pm.get_llm_backend(backend_name)
    if backend is None:
        raise ValueError(f"backend {backend_name!r} not configured")

    config = dict(backend.config or {})

    # One-shot startup config: read ~/.talky/run/talky-args.json if present.
    # Only inject resume into backends whose constructor accepts it; delete the
    # file only after successful injection so it survives to the right backend.
    startup_path = _Path.home() / ".talky" / "run" / "talky-args.json"
    _startup_resume: str | None = None
    _startup_cwd: str | None = None
    _startup_bypass_permissions: bool = False
    if startup_path.exists():
        try:
            startup = _json.loads(startup_path.read_text())
            resume_cfg = startup.get("resume") or {}
            if resume_cfg.get("backend") == backend_name:
                _startup_resume = resume_cfg.get("session_id")
                _startup_cwd = resume_cfg.get("cwd")
            _startup_bypass_permissions = bool(startup.get("bypass_permissions", False))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Failed to read talky-args.json: {e}")

    module_path = ".".join(backend.service_class.split(".")[:-1])
    class_name = backend.service_class.split(".")[-1]
    llm_module = importlib.import_module(module_path)
    cls = getattr(llm_module, class_name)

    import inspect as _inspect
    sig = _inspect.signature(cls.__init__).parameters

    if _startup_bypass_permissions and "permission_mode" in sig:
        config["permission_mode"] = "bypassPermissions"
        logger.warning("claude: bypass_permissions=true from talky-args.json — skipping all permission checks")

    if resume and "resume" in sig:
        config["resume"] = resume
    elif _startup_resume:
        if "resume" in sig:
            config["resume"] = _startup_resume
            if _startup_cwd and "cwd" in sig:
                config["cwd"] = _startup_cwd
            try:
                startup_path.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass

    return cls(**config)


class VoiceChannel:
    """A single in-process voice pipeline with speak/listen operations.

    One instance per MCP server process. Attach a WebRTC connection, then
    call :meth:`speak` / :meth:`listen` to drive it. Only one pipeline is
    active at a time — if a second connection arrives while the first is
    live, the new one replaces the old one (last-writer-wins semantics).
    """

    # Internal profile name for the MCPDriverLLMService null passthrough.
    MCP_DRIVER_PROFILE = "__mcp__"

    def __init__(
        self,
        idle_ttl_seconds: Optional[float] = None,
        request_leave_grace_seconds: float = 4.0,
    ) -> None:
        """Construct an unwarmed channel.

        Args:
            idle_ttl_seconds: Teardown delay once the room transitions
                to empty (no browser peer). ``None`` means infinity —
                preserve legacy behavior. Ticket 0c5d.
            request_leave_grace_seconds: Grace window for
                ``request_leave`` to wait on user speech before actually
                leaving. User-configured, not agent-controlled. Ticket
                0b80 / follow-up rip.
        """
        self._idle_ttl_seconds: Optional[float] = idle_ttl_seconds
        self._request_leave_grace_seconds: float = request_leave_grace_seconds
        self._ttl_task: Optional[asyncio.Task] = None

        # Pre-warmed state (populated by warmup())
        self._warm = False
        self._warm_profile_name: Optional[str] = None
        self._warm_voice_prompt: Optional[str] = None

        # Active pipeline state (populated by attach(), cleared by detach())
        self._transport: Optional[SmallWebRTCTransport] = None
        self._pipeline_task: Optional[PipelineTask] = None
        # Set when the daemon itself is stopping: only then is a turn left
        # mid-way "interrupted by a restart" and resumed on the next start.
        self._shutting_down = False
        self._runner: Optional[PipelineRunner] = None
        self._runner_task: Optional[asyncio.Task] = None
        self._voice_switcher: Optional[Any] = None  # VoiceProfileSwitcher
        # Pre-connect voice selection. When the user picks a voice profile
        # before a pipeline exists, we remember it here and apply it on the
        # next build. Mirrors the LLM soft-switch in switch_to_profile().
        self._pending_voice_profile: Optional[str] = None

        # LLM switcher + profile → service map (populated by attach()).
        self._llm_switcher: Optional[Any] = None  # LLMSwitcher
        self._llm_services: dict[str, Any] = {}  # profile name → LLMService
        # Backends are started on first switch (WIN-556); the lock keeps two
        # concurrent switches from starting the same one twice.
        self._backend_start_lock = asyncio.Lock()
        # backend → live resume plan, for a resume_convo whose backend wasn't
        # started yet; applied when _ensure_backend starts it.
        self._deferred_resumes: dict[str, dict] = {}
        self._active_profile: Optional[str] = None
        # WIN-579: the selected Talky profile survives idle teardown and daemon restart.
        self._active_profile = self._load_persisted_profile()

        # Speech buffer — written by MCPDriverLLMService, drained by listen()
        self._user_speech_queue: asyncio.Queue[Any] = asyncio.Queue()

        # WIN-534: one ConvoSession per call (pipeline build); its record is
        # created on the first real turn. _pending_resume is set by
        # resume_convo() when no call is live and applied at the next build.
        self._convo_store = default_store()
        self._convo_session: Optional[ConvoSession] = None
        self._assistant_sink: Optional[ConvoAssistantTranscriptProcessor] = None
        self._pending_resume: Optional[dict] = None
        # WIN-536: a turn that a previous daemon process died mid-way through.
        # Found at startup; replayed (with a turnResumed notice) once its convo
        # is bound again after the client reconnects.
        self._interrupted_replay: Optional[dict] = None
        self._pending_interrupted_replay: Optional[str] = None
        self._detect_interrupted_turn()
        event_bus.add_listener(self._on_bus_event)

        # Speech-onset sentinel — set when VAD detects the user started
        # speaking, cleared on pipeline teardown. Used by request_leave
        # to detect speech ONSET during the grace window rather than
        # waiting for a completed utterance. Ticket 0b80 bug fix.
        self._user_speaking: asyncio.Event = asyncio.Event()

        # Disconnect sentinel — signals listen() callers when the peer goes away
        self._disconnected: asyncio.Event = asyncio.Event()

        # Attach lock — prevents two concurrent connections from racing to build
        # a pipeline on top of each other.
        self._attach_lock: asyncio.Lock = asyncio.Lock()

        # Health state per backend — populated by _health_poll_loop.
        self._health: dict[str, bool] = {}
        self._health_task: Optional[asyncio.Task] = None

        # Backend Status per backend — populated by _build_and_start_pipeline
        # via each Backend Adapter's static `status()`. Orthogonal to _health.
        # See UBIQUITOUS_LANGUAGE.md.
        # Shape: {backend_name: {"status": BackendStatus, "reason": str}}.
        self._backend_status: dict[str, dict] = {}

        # Voice Provider Status — STT/TTS equivalent (ticket 4b1c). Populated
        # during warmup via talky.shared.voice_status; refreshed on each
        # _bootstrap_tts_services call. Shape:
        # {"<kind>:<provider>": {"status": str, "reason": str}}.
        self._voice_provider_status: dict[str, dict] = {}

    # ── warmup ──────────────────────────────────────────────────────────────

    def warmup(self) -> None:
        """Pre-load profile config / voice prompt so per-connection construction
        is fast. Safe to call multiple times.
        """
        if self._warm:
            return

        t0 = time.monotonic()
        from talky.shared.profile_manager import get_profile_manager

        pm = get_profile_manager()
        self._warm_profile_name = pm.get_default_voice_profile()
        vp = pm.get_voice_profile(self._warm_profile_name)
        if vp is None:
            raise RuntimeError(
                f"Default voice profile '{self._warm_profile_name}' not found. "
                "Run `talky config` to create one."
            )

        # Lazy import so the channel module can be imported without the full
        # voice-prompt module loaded.
        try:
            from talky.config.voice_prompts import VOICE_PROMPT

            self._warm_voice_prompt = VOICE_PROMPT
        except ImportError:
            self._warm_voice_prompt = None

        # Backend Status — populate here so the picker has it before any
        # browser peer connects (SSE init carries `backendStatus`). Cheap:
        # each adapter's `status()` is a pure config/install check, no
        # network. See UBIQUITOUS_LANGUAGE.md.
        self._refresh_backend_status(pm)

        # Voice Provider Status — STT/TTS parallel (ticket 4b1c).
        self._refresh_voice_provider_status()

        # Preload the local TTS model so the first pipeline build never blocks
        # the event loop on a multi-hundred-MB model download/load (WIN-536):
        # a daemon that says it's ready should be ready. Per-build services
        # re-load the onnx session (fast once the file is cached); the slow
        # part — the download — happens here, before we serve anything.
        try:
            vp = pm.get_voice_profile(self._warm_profile_name)
            if vp is not None and getattr(vp, "tts_provider", None):
                from talky.shared.service_factory import create_tts_service_from_config

                create_tts_service_from_config(
                    vp.tts_provider,
                    voice_id=vp.tts_voice,
                    skip_aggregator_types=["tool_start", "tool_end", "thinking", "info", "error", "muted"],
                )
                logger.info(f"VoiceChannel: preloaded TTS model for {vp.tts_provider} ({vp.tts_voice})")
        except Exception as e:  # noqa: BLE001 — never block startup on a preload
            logger.warning(f"VoiceChannel: TTS preload failed (will load at first connect): {e}")

        self._warm = True
        elapsed_ms = (time.monotonic() - t0) * 1000
        logger.info(
            f"VoiceChannel warm (profile={self._warm_profile_name}, {elapsed_ms:.0f}ms)"
        )

    def _refresh_backend_status(self, pm: Any) -> None:
        """Recompute Backend Status for every Backend. Idempotent, cheap."""
        from talky.backends import BackendStatus

        statuses: dict[str, dict] = {
            self.MCP_DRIVER_PROFILE: {"status": BackendStatus.READY.value, "reason": ""},
        }
        for backend_name in pm.list_llm_backends().keys():
            try:
                cls = _resolve_backend_adapter_class(pm, backend_name)
            except Exception as e:  # noqa: BLE001
                statuses[backend_name] = {
                    "status": BackendStatus.BLOCKED.value,
                    "reason": f"could not resolve adapter class: {e}",
                }
                continue
            status_fn = getattr(cls, "status", None)
            if status_fn is None:
                statuses[backend_name] = {"status": BackendStatus.READY.value, "reason": ""}
                continue
            try:
                bs, reason = status_fn()
            except Exception as e:  # noqa: BLE001
                statuses[backend_name] = {
                    "status": BackendStatus.BLOCKED.value,
                    "reason": f"status() raised: {e}",
                }
                continue
            statuses[backend_name] = {"status": bs.value, "reason": reason}
        self._backend_status = statuses

    # ── status ──────────────────────────────────────────────────────────────

    def is_live(self) -> bool:
        """True iff a pipeline is currently running.

        Checks the task and pipeline state directly. Does not trust a flag —
        see the d5e6 post-mortem in ``tickets/spike-notes/architecture-coherence.md``.
        """
        if self._pipeline_task is None:
            return False
        if self._pipeline_task.has_finished():
            return False
        if self._runner_task is not None and self._runner_task.done():
            return False
        return True

    def status(self) -> dict:
        """Return channel state for debugging / introspection."""
        ttl_pending = self._ttl_task is not None and not self._ttl_task.done()
        return {
            "warm": self._warm,
            "live": self.is_live(),
            "voice_profile": self._warm_profile_name,
            "active_llm_profile": self._active_profile,
            "available_llm_profiles": sorted(self._llm_services.keys()) if self._llm_services else [],
            "queue_depth": self._user_speech_queue.qsize(),
            "disconnected": self._disconnected.is_set(),
            "idle_ttl_seconds": self._idle_ttl_seconds,
            "idle_ttl_pending": ttl_pending,
            "is_empty": self._is_empty(),
        }

    def backend_status(self) -> dict[str, dict]:
        """Return Backend Status per backend — see UBIQUITOUS_LANGUAGE.md.

        Populated by ``_build_and_start_pipeline`` from each Backend
        Adapter's static ``status()``. Empty before the first pipeline
        build. Shape: ``{backend_name: {"status": str, "reason": str}}``.
        """
        return dict(self._backend_status)

    def voice_provider_status(self) -> dict[str, dict]:
        """Return Voice Provider Status per STT/TTS provider (ticket 4b1c).

        Keys are ``"<kind>:<provider>"`` (e.g. ``"tts:cartesia"``). The
        picker uses this to gray out voice profiles whose providers are
        Installable / Misconfigured / Blocked. Shape parallels
        ``backend_status()``.
        """
        return dict(self._voice_provider_status)

    def _refresh_voice_provider_status(self) -> None:
        """Recompute Voice Provider Status. Cheap; safe to call repeatedly."""
        try:
            from talky.shared.voice_status import all_voice_provider_status

            self._voice_provider_status = all_voice_provider_status()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"VoiceChannel: voice_provider_status refresh failed: {e}")
            self._voice_provider_status = {}

    # ── room occupancy & TTL ────────────────────────────────────────────────

    def _is_empty(self) -> bool:
        """Room occupancy check: empty iff no browser peer is attached.

        Drives idle-TTL scheduling (ticket 0c5d). Previously also gated
        on "joined agents" state (3f12 phase 1), but that data structure
        was ripped because it had no user requirement behind it — the
        TTL depends entirely on whether a user (browser peer) is in the
        room.
        """
        return not self.is_live()

    def _schedule_ttl_if_empty(self) -> None:
        """Start the idle teardown timer if the room is empty and TTL is set.

        No-op if:
          - TTL is disabled (``_idle_ttl_seconds`` is None — infinity)
          - a timer is already scheduled
          - the room is not empty

        Safe to call repeatedly.
        """
        if self._idle_ttl_seconds is None:
            return
        if self._ttl_task is not None and not self._ttl_task.done():
            return
        if not self._is_empty():
            return
        self._ttl_task = asyncio.create_task(self._ttl_countdown())

    def _cancel_ttl(self) -> None:
        """Cancel any pending idle TTL timer. Safe to call repeatedly."""
        if self._ttl_task is not None and not self._ttl_task.done():
            self._ttl_task.cancel()
        self._ttl_task = None

    async def _ttl_countdown(self) -> None:
        """Sleep for the TTL interval, then tear down the room.

        Cancelled by ``_cancel_ttl`` (e.g. on rejoin or browser attach)
        before it fires.
        """
        try:
            assert self._idle_ttl_seconds is not None  # checked by caller
            await asyncio.sleep(self._idle_ttl_seconds)
            # Re-check occupancy before tearing down — the room could
            # have filled up during the sleep window if _cancel_ttl
            # raced us.
            if not self._is_empty():
                logger.debug(
                    "VoiceChannel: idle TTL fired but room is no longer empty — skipping teardown"
                )
                return
            logger.info(
                f"VoiceChannel: idle TTL fired after {self._idle_ttl_seconds}s — tearing down empty room"
            )
            await self.detach()
        except asyncio.CancelledError:
            logger.debug("VoiceChannel: idle TTL cancelled before fire")
            raise

    def join_convo(self) -> dict:
        """Check in to the conversation.

        Returns channel status so the caller can verify the pipeline is
        live, inspect the active profile, etc. No state mutation — the
        old room-membership set was ripped because it had no user
        requirement behind it (speculative 3f12 phase 1 data structure).
        Kept as a tool because agents still want an explicit "I'm here"
        ritual before they start driving the conversation.
        """
        return self.status()

    async def request_leave(self) -> dict:
        """Politely announce intent to leave the convo. Ticket 0b80.

        Flow:
            1. Play the active profile's signoff phrase via TTS (if any).
            2. Play the descending-beep audio cue (ticket 6b60 problem A).
            3. Wait for the configured grace window (user-controlled,
               not agent-controlled — see ``_request_leave_grace_seconds``).
            4. If the user speaks during the grace window, return
               ``{"left": False, "user_interrupted": True, "text": ...}``
               and the caller should resume the conversation.
            5. Otherwise return ``{"left": True, ...}`` and the caller
               is expected to stop driving.

        No state is mutated on the channel — "leaving" is an agent-side
        behavior (stop calling convo_speak / convo_listen). The channel
        only orchestrates the signoff ritual and reports whether the
        user objected.

        Grace window is configured via
        ``TALKY_REQUEST_LEAVE_GRACE_SECS`` env var /
        ``room.request_leave_grace_seconds`` in ``~/.talky/settings.yaml``.
        A value of ``0`` disables the ceremony entirely.
        """
        if not self.is_live():
            return {
                "left": True,
                "user_interrupted": False,
                "reason": "pipeline not live",
            }

        grace = self._request_leave_grace_seconds
        if grace <= 0:
            return {
                "left": True,
                "user_interrupted": False,
                "reason": "grace disabled (grace_seconds <= 0)",
            }

        # 1. Signoff phrase (skipped for MCP driver — agent supplies its own voice).
        signoff = self._signoff_for_profile(self._active_profile)
        if signoff:
            try:
                await self.speak(signoff)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"VoiceChannel.request_leave: signoff speak failed: {e}")

        # 2. Descending-beep cue. Always played, even for MCP driver
        #    (the beep is the cue that tells the user somebody is leaving).
        try:
            from talky.shared.audio_cues import stop_cue_pcm

            await self._inject_cue(stop_cue_pcm())
        except Exception as e:  # noqa: BLE001
            logger.warning(f"VoiceChannel.request_leave: cue inject failed: {e}")

        # 3. Grace window — detect speech ONSET, not a completed utterance.
        #
        # The old approach raced listen() (which waits for a full
        # transcribed turn) against the grace timeout. If the user
        # started speaking at second 3 of a 4-second window but the
        # turn took 3 seconds to transcribe, the timeout won and the
        # system left while the user was mid-sentence. Bug confirmed
        # live on 2026-04-09.
        #
        # New approach: race _user_speaking (set on VAD speech onset)
        # against the timeout. If the user makes ANY sound during the
        # grace window, wait for their full utterance with no timeout.
        self._user_speaking.clear()
        onset_task = asyncio.create_task(self._user_speaking.wait())
        disc_task = asyncio.create_task(self._disconnected.wait())
        try:
            done, _ = await asyncio.wait(
                {onset_task, disc_task},
                timeout=grace,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for t in (onset_task, disc_task):
                if not t.done():
                    t.cancel()

        if disc_task in done:
            # Peer disconnected during grace — nothing to do, leave.
            logger.debug("VoiceChannel.request_leave: peer disconnected during grace")
            return {
                "left": True,
                "user_interrupted": False,
                "grace_seconds": grace,
            }

        if onset_task in done:
            # User started speaking — wait for the full utterance,
            # no timeout. They spoke up; we owe them the floor.
            logger.info("VoiceChannel.request_leave: speech onset detected during grace — waiting for full utterance")
            try:
                spoken = await self.listen()
                logger.info(
                    f"VoiceChannel.request_leave: user interrupted ({spoken.get('text', '')!r}) — staying"
                )
                return {
                    "left": False,
                    "user_interrupted": True,
                    "text": spoken.get("text", ""),
                }
            except RuntimeError as e:
                logger.debug(f"VoiceChannel.request_leave: listen raised after onset: {e}")
                return {
                    "left": True,
                    "user_interrupted": False,
                    "grace_seconds": grace,
                }

        # Timeout — no speech onset at all. Leave.
        return {
            "left": True,
            "user_interrupted": False,
            "grace_seconds": grace,
        }

    # ── persisted Talky profile selection (WIN-579) ─────────────────────────

    @staticmethod
    def _state_path() -> Path:
        from talky.shared.profile_manager import get_profile_manager

        return get_profile_manager().config_dir / "state.json"

    def _persist_profile(self, profile_name: str) -> None:
        """Remember the selected Talky profile on disk (``~/.talky/state.json``)."""
        try:
            path = self._state_path()
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({**self._read_state(), "active_profile": profile_name}))
            tmp.replace(path)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"VoiceChannel: could not persist profile {profile_name!r}: {e}")

    def _read_state(self) -> dict:
        try:
            data = json.loads(self._state_path().read_text())
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001 — missing or unreadable: start fresh
            return {}

    # ── barge-in mode (SWE-825) ─────────────────────────────────────────────

    def steer_mode(self) -> str:
        """"steer" (talking over a reply only silences it) or "interrupt" (it also stops the run)."""
        return "interrupt" if self._read_state().get("steer_mode") == "interrupt" else "steer"

    def set_steer_mode(self, mode: str) -> None:
        path = self._state_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({**self._read_state(), "steer_mode": mode}))
        tmp.replace(path)
        for svc in self._llm_services.values():
            if hasattr(svc, "set_steer_mode"):
                svc.set_steer_mode(mode)

    def steer_mode_supported(self, profile_name: Optional[str] = None) -> bool:
        """Does the profile's Backend (default: the active one) have a steer/interrupt setting?"""
        from talky.shared.profile_manager import get_profile_manager

        backend = self._backend_of(profile_name or self._active_profile)
        entry = get_profile_manager().get_llm_backend(backend) if backend else None
        if entry is None:
            return False
        try:
            module, _, cls = entry.service_class.rpartition(".")
            return hasattr(getattr(importlib.import_module(module), cls), "set_steer_mode")
        except Exception:  # noqa: BLE001 — optional SDK not installed
            return False

    def _load_persisted_profile(self) -> Optional[str]:
        """The persisted Talky profile if it still exists, else None.

        Also queues that profile's voice (if it sets one) for the next build.
        """
        try:
            from talky.shared.profile_manager import get_profile_manager

            data = json.loads(self._state_path().read_text())
            name = data.get("active_profile") if isinstance(data, dict) else None
            pm = get_profile_manager()
            tp = pm.get_talky_profile(name) if name else None
            if tp is None:
                return None
            if tp.voice_profile and pm.get_voice_profile(tp.voice_profile):
                self._pending_voice_profile = tp.voice_profile
            return name
        except Exception:  # noqa: BLE001
            return None

    def _remember_profile(self, profile_name: str, announce: bool) -> str:
        # Only manual picker/API switches persist; agent joins (announce=False) and
        # the MCP passthrough are transient.
        if announce and profile_name != self.MCP_DRIVER_PROFILE:
            self._persist_profile(profile_name)
        return profile_name

    async def _apply_profile_voice(self, profile_name: str) -> None:
        """Apply the Talky profile's ``voice_profile`` (if it sets one); else leave voice as-is."""
        from talky.shared.profile_manager import get_profile_manager

        tp = get_profile_manager().get_talky_profile(profile_name)
        if not tp or not tp.voice_profile:
            return
        try:
            await self.switch_voice(tp.voice_profile)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"VoiceChannel: profile {profile_name!r} voice {tp.voice_profile!r} not applied: {e}"
            )

    def available_profiles(self) -> list[str]:
        """List of profile names the channel will accept for ``switch_to_profile``.

        Works whether or not a pipeline is live — reads from the profile
        manager directly so a user can preselect a profile before the
        browser is open. Includes talky profile names (which may overlap
        with LLM backend names).
        """
        from talky.shared.profile_manager import get_profile_manager

        try:
            pm = get_profile_manager()
            # Union of talky profile names and LLM backend names.
            names = set(pm.list_talky_profiles().keys()) | set(pm.list_llm_backends().keys())
        except Exception:  # noqa: BLE001
            names = set()
        return [self.MCP_DRIVER_PROFILE, *sorted(names)]

    async def switch_to_profile(self, profile_name: str, *, announce: bool = True) -> None:
        """Flip the active LLM profile.

        If a pipeline is live, queues a ``ManuallySwitchServiceFrame`` to
        flip routing inside the LLMSwitcher. If no pipeline is live yet,
        just stores the desired profile on the channel; the next pipeline
        build will auto-apply it (Phase 2 restore path). Either way,
        ``_active_profile`` is updated.

        ``announce``: when True (default), speak the profile's
        ``announcement`` cue ("Pi channel"). Callers triggered by
        an *agent joining* (e.g. /ws/agent) should pass ``announce=False``
        so the agent owns its own greeting via the TTS stream. Ticket e540.

        Raises ``ValueError`` if the profile isn't known.
        """
        if profile_name not in self.available_profiles():
            raise ValueError(
                f"unknown profile {profile_name!r}; available: {self.available_profiles()}"
            )

        # Install any missing deps for this backend before switching.
        # If the dep was just installed it won't be importable until restart —
        # we install it now so the *next* daemon start works, and warn the user.
        try:
            from talky.shared.dependency_installer import (
                _check_extra_installed,
                get_llm_backend_extra,
                install_extra_no_reexec,
            )
            from talky.shared.profile_manager import get_profile_manager
            pm = get_profile_manager()
            # Resolve talky profile → llm_backend name, then look up the extra.
            tp = pm.get_talky_profile(profile_name)
            backend_name = (tp.llm_backend if tp else None) or profile_name
            extra = get_llm_backend_extra(backend_name)
            if extra:
                already_installed = _check_extra_installed(extra)
                if not already_installed:
                    ok = install_extra_no_reexec(extra)
                    if ok:
                        logger.warning(
                            f"Deps for {profile_name!r} installed — restart the daemon: talky kill && talky daemon"
                        )
                    else:
                        logger.warning(f"Could not install deps for {profile_name!r} (extra: {extra!r})")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Dep check for {profile_name!r} failed: {e}")

        if not self.is_live() or self._pipeline_task is None:
            # Soft path: no live pipeline. Store the desired profile and
            # let the next build apply it.
            self._active_profile = self._remember_profile(profile_name, announce)
            logger.info(
                f"VoiceChannel: profile {profile_name!r} stored as desired "
                "(no live pipeline — will apply on next browser connect)"
            )
            await self._apply_profile_voice(profile_name)
            await self._emit_profile_changed(profile_name)
            return

        # Live path: queue the switch frame.
        # Talky profile names map to backend names — resolve before lookup.
        from talky.shared.profile_manager import get_profile_manager as _gpm
        _pm = _gpm()
        _tp = _pm.get_talky_profile(profile_name)
        service_key = (_tp.llm_backend if _tp and _tp.llm_backend else None) or profile_name
        service = await self._ensure_backend(service_key)
        if service is None:
            raise ValueError(
                f"profile {profile_name!r} valid but its backend {service_key!r} could not be started"
            )

        from pipecat.frames.frames import ManuallySwitchServiceFrame

        await self._pipeline_task.queue_frames([ManuallySwitchServiceFrame(service=service)])
        self._active_profile = self._remember_profile(profile_name, announce)
        logger.info(f"VoiceChannel: active profile → {profile_name!r}")
        await self._apply_profile_voice(profile_name)
        await self._emit_profile_changed(profile_name)

        if self._convo_session is not None:
            self._convo_session.set_active(
                backend=service_key,
                profile=profile_name,
                native_id_reader=lambda svc=service: native_session_id_of(svc),
            )

        # System announcement on manual picker switches only (tickets 8c9d, e540).
        # Agent-join paths pass announce=False — the agent owns its own greeting
        # via the extension's TTS stream.
        if announce:
            announcement = self._announcement_for_profile(profile_name)
            if announcement:
                if self._convo_session is not None:
                    self._convo_session.ignore_assistant(announcement)
                try:
                    await self.speak(announcement)
                    logger.info(f"VoiceChannel: announced {announcement!r}")
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"VoiceChannel: announcement failed for {profile_name!r}: {e}")

    def _build_backend(self, pm: Any, backend_name: str, resume: Optional[str] = None) -> Any:
        """Instantiate a Ready backend, or return None (and mark it Blocked)."""
        from talky.backends import BackendStatus

        entry = self._backend_status.get(backend_name)
        status_str = entry.get("status") if entry else None
        if status_str != BackendStatus.READY.value:
            logger.info(
                f"VoiceChannel: skipping backend {backend_name!r} "
                f"({status_str}): {entry.get('reason') if entry else 'no status'}"
            )
            return None
        try:
            svc = _instantiate_llm_backend(pm, backend_name, resume=resume)
            if hasattr(svc, "set_steer_mode"):
                svc.set_steer_mode(self.steer_mode())
            return svc
        except Exception as e:  # noqa: BLE001
            logger.warning(f"VoiceChannel: skipping backend {backend_name!r}: {e}")
            self._backend_status[backend_name] = {
                "status": BackendStatus.BLOCKED.value,
                "reason": f"construction failed: {e}",
            }
            return None

    async def _ensure_backend(self, backend_name: str, *, wait_started: bool = False) -> Any:
        """Return the live pipeline's service for ``backend_name``, starting it if needed.

        Only the active profile's backend is built with the pipeline; any
        other is built and added to the running switcher here, the first time
        it's needed, and then stays for the rest of the call (WIN-556).
        Returns None if the backend isn't configured, isn't Ready, or no
        pipeline is live. Frames routed through the switcher queue behind the
        backend's start, so a profile switch doesn't wait for it (an agent
        spawn can outlast the CLI's HTTP timeout); ``wait_started`` is for
        callers that hand the service frames directly.
        """
        svc = await self._ensure_backend_added(backend_name)
        if svc is not None and wait_started and isinstance(self._llm_switcher, LazyLLMSwitcher):
            if not await self._llm_switcher.wait_started(svc):
                return None
        return svc

    async def _ensure_backend_added(self, backend_name: str) -> Any:
        svc = self._llm_services.get(backend_name)
        if svc is not None:
            return svc
        async with self._backend_start_lock:
            svc = self._llm_services.get(backend_name)
            if svc is not None:
                return svc
            if not self.is_live() or not isinstance(self._llm_switcher, LazyLLMSwitcher):
                return None
            from talky.shared.profile_manager import get_profile_manager

            pm = get_profile_manager()
            if pm.get_llm_backend(backend_name) is None:
                return None
            self._refresh_backend_status(pm)
            plan = self._deferred_resumes.pop(backend_name, None)
            native = plan.get("native_session_id") if plan else None
            svc = self._build_backend(pm, backend_name, resume=native)
            if svc is None:
                return None
            logger.info(f"VoiceChannel: starting backend {backend_name!r} on first use")
            switcher, services = self._llm_switcher, self._llm_services
            if not await switcher.add_llm(svc):
                return None
            if self._llm_switcher is not switcher:
                return None  # the pipeline was torn down while it started
            services[backend_name] = svc
            # A resume_convo may have deferred a plan while this was starting;
            # it's too late for a native resume, so replay that one.
            late = self._deferred_resumes.pop(backend_name, None)
            if late is not None:
                plan, native = late, None
            if plan is not None and not native:
                self._apply_replay(svc, {**plan, "replay": True})
            return svc

    async def _emit_profile_changed(self, profile_name: str) -> None:
        """Push a profileChanged event to the SSE bus."""
        from talky.server.event_bus import event_bus

        await event_bus.emit("profileChanged", {
            "type": "llm",
            "profile": profile_name,
        })

    # ── voice profiles ───────────────────────────────────────────────────────

    def voices_info(self) -> list[dict]:
        """Return available voice profiles with current selection.

        Works without a live pipeline — reads from config. Each entry also
        carries ``ttsStatus`` / ``sttStatus`` ({"status", "reason"}) from
        the Voice Provider Status map so the picker can gray out / surface
        reasons for non-Ready profiles (ticket 4b1c).
        """
        from talky.shared.profile_manager import get_profile_manager

        try:
            pm = get_profile_manager()
            if self._voice_switcher:
                current = self._voice_switcher.current_profile
            else:
                current = self._pending_voice_profile or pm.get_default_voice_profile() or None
            vps = self._voice_provider_status
            out = []
            for name, _desc in pm.list_voice_profiles().items():
                p = pm.get_voice_profile(name)
                if p is None:
                    continue
                # Pretty TTS string: "provider · voice" if both, else provider.
                if p.tts_voice:
                    tts = f"{p.tts_provider} · {p.tts_voice}"
                else:
                    tts = p.tts_provider
                # Pretty STT string: "provider · model" if both, else provider.
                if p.stt_model:
                    stt = f"{p.stt_provider} · {p.stt_model}"
                else:
                    stt = p.stt_provider
                tts_status = vps.get(f"tts:{p.tts_provider}", {"status": "ready", "reason": ""})
                stt_status = vps.get(f"stt:{p.stt_provider}", {"status": "ready", "reason": ""})
                ready = tts_status["status"] == "ready" and stt_status["status"] == "ready"
                out.append(
                    {
                        "name": name,
                        "description": p.description,
                        "active": name == current,
                        "tts": tts,
                        "stt": stt,
                        "provider": p.tts_provider,
                        "ttsStatus": tts_status,
                        "sttStatus": stt_status,
                        "ready": ready,
                    }
                )
            return out
        except Exception:  # noqa: BLE001
            return []

    async def switch_voice(self, profile_name: str) -> None:
        """Switch the active voice profile.

        If a pipeline is live, delegates to the VoiceProfileSwitcher.
        If no pipeline exists yet, stores the choice on the channel and
        the next pipeline build will boot directly into it. Mirrors the
        LLM soft-switch in ``switch_to_profile``.

        Raises ``ValueError`` if the profile is unknown.
        """
        from talky.shared.profile_manager import get_profile_manager

        pm = get_profile_manager()
        profile = pm.get_voice_profile(profile_name)
        if profile is None:
            raise ValueError(
                f"unknown voice profile {profile_name!r}"
            )

        # On-demand install for STT/TTS extras (ticket 4b1c). Mirror of the
        # LLM backend pattern in switch_to_profile(): if either provider
        # used by this voice profile is Installable, try to install the
        # extra now. The dep won't be importable until the daemon restarts —
        # warn the user and refuse the switch so they don't get a silent
        # failure.
        try:
            from talky.backends import BackendStatus
            from talky.shared.dependency_installer import install_extra_no_reexec
            from talky.shared.voice_status import (
                get_voice_provider_extra,
                voice_provider_status,
            )

            for kind, prov in (("tts", profile.tts_provider), ("stt", profile.stt_provider)):
                bs, reason = voice_provider_status(kind, prov)
                if bs is BackendStatus.INSTALLABLE:
                    extra = get_voice_provider_extra(kind, prov)
                    if extra:
                        logger.info(
                            f"VoiceChannel.switch_voice: installing extra {extra!r} for {kind} {prov!r}"
                        )
                        ok = install_extra_no_reexec(extra)
                        if ok:
                            raise ValueError(
                                f"Installed extra {extra!r} for {kind} provider {prov!r}. "
                                "Restart the daemon to use it: talky kill && talky daemon"
                            )
                        else:
                            raise ValueError(
                                f"Could not install extra {extra!r} for {kind} provider {prov!r}: {reason}"
                            )
                elif bs is not BackendStatus.READY:
                    raise ValueError(
                        f"Voice profile {profile_name!r} {kind} provider {prov!r} is {bs.value}: {reason}"
                    )
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(f"VoiceChannel.switch_voice: provider status check failed: {e}")

        if not self.is_live() or self._voice_switcher is None:
            self._pending_voice_profile = profile_name
            logger.info(
                f"VoiceChannel: voice profile {profile_name!r} stored as desired "
                "(no live pipeline — will apply on next browser connect)"
            )
            from talky.server.event_bus import event_bus
            await event_bus.emit("voiceChanged", {"profile": profile_name})
            return

        current = pm.get_voice_profile(self._voice_switcher.current_profile)
        if current is None:
            raise RuntimeError("current voice profile not found")

        if profile.tts_provider == current.tts_provider:
            # Same provider — just change voice on existing service.
            svc = self._voice_switcher.tts_service_map.get(current.tts_provider)
            if svc and hasattr(svc, "set_voice"):
                svc.set_voice(profile.tts_voice)
            else:
                raise RuntimeError(f"TTS service for {current.tts_provider} doesn't support set_voice")
        else:
            # Cross-provider — switch via ServiceSwitcher frame.
            new_svc = self._voice_switcher.tts_service_map.get(profile.tts_provider)
            if new_svc is None:
                raise ValueError(f"TTS service for {profile.tts_provider} not available")
            if hasattr(new_svc, "set_voice"):
                new_svc.set_voice(profile.tts_voice)
            from pipecat.frames.frames import ManuallySwitchServiceFrame
            assert self._pipeline_task is not None  # guarded by is_live() above
            await self._pipeline_task.queue_frames([ManuallySwitchServiceFrame(service=new_svc)])

        self._voice_switcher.current_profile = profile_name
        logger.info(f"VoiceChannel: voice profile → {profile_name!r}")

        from talky.server.event_bus import event_bus
        await event_bus.emit("voiceChanged", {
            "profile": profile_name,
        })

    # ── talky profiles ──────────────────────────────────────────────────────

    def profiles_info(self) -> list[dict]:
        """Return talky profiles with metadata + health.

        Works without a live pipeline — reads from config. Each entry:
        ``{"name": str, "label": str, "description": str, "active": bool,
        "healthy": bool | None, "backend": str, "model": str | None}``.

        MCP Mode is prepended as a synthetic entry (it's the raw
        receiving state, not a talky profile).
        """
        from talky.shared.profile_manager import get_profile_manager

        active = self._active_profile
        voices = {v["name"]: v for v in self.voices_info()}
        profiles: list[dict] = [
            {
                "name": self.MCP_DRIVER_PROFILE,
                "label": "MCP Mode",
                "description": "External agent drives the conversation",
                "active": active == self.MCP_DRIVER_PROFILE,
                "healthy": self._health.get(self.MCP_DRIVER_PROFILE),
            },
        ]
        try:
            pm = get_profile_manager()
            for name, desc in pm.list_talky_profiles().items():
                # Health is keyed by the underlying LLM backend name,
                # which may differ from the talky profile name. Fall
                # back to the profile name itself for the lookup.
                tp = pm.get_talky_profile(name)
                backend_name = (tp.llm_backend if tp and tp.llm_backend else name)
                backend_cfg = pm.get_llm_backend(backend_name)
                model = (backend_cfg.config or {}).get("model") if backend_cfg else None
                profiles.append({
                    "name": name,
                    "label": name,
                    "description": desc,
                    "active": active == name,
                    "healthy": self._health.get(backend_name),
                    "backend": backend_name,
                    "model": model if isinstance(model, str) else None,
                    "voice_profile": tp.voice_profile if tp else None,
                    "voice": voices.get(tp.voice_profile) if tp and tp.voice_profile else None,
                })
        except Exception:  # noqa: BLE001
            pass
        return profiles

    # ── health polling ──────────────────────────────────────────────────────

    def start_health_polling(self, interval: float = 30.0) -> None:
        """Launch background health polling. Call once at lifespan startup."""
        if self._health_task is not None:
            return
        self._health_task = asyncio.ensure_future(self._health_poll_loop(interval))

    async def _health_poll_loop(self, interval: float) -> None:
        """Periodically probe each configured backend and emit healthChanged."""
        from talky.server.event_bus import event_bus

        while True:
            try:
                for name in self.available_profiles():
                    healthy = await self._check_backend_health(name)
                    prev = self._health.get(name)
                    self._health[name] = healthy
                    if prev != healthy:
                        await event_bus.emit("healthChanged", {
                            "backend": name,
                            "healthy": healthy,
                        })
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                logger.debug("Health poll iteration failed", exc_info=True)
            await asyncio.sleep(interval)

    async def _check_backend_health(self, name: str) -> bool:
        """Probe a single backend. Returns True if reachable."""
        if name == self.MCP_DRIVER_PROFILE:
            return True

        # AgentExtensionLLMService health = whether an extension is connected.
        svc = self._llm_services.get(name)
        if isinstance(svc, AgentExtensionLLMService):
            return svc.connected

        from talky.shared.profile_manager import get_profile_manager

        try:
            pm = get_profile_manager()
            backend = pm.get_llm_backend(name)
            if backend is None:
                return False

            # Quick TCP connect check to the backend's gateway/endpoint.
            url = self._backend_url(name, backend)
            if url is None:
                return True  # No URL to check — assume healthy.

            return await self._tcp_probe(url)
        except Exception:  # noqa: BLE001
            return False

    def _backend_url(self, name: str, backend: Any) -> Optional[str]:
        """Extract the gateway/endpoint URL from a backend config."""
        config = getattr(backend, "config", {}) or {}
        # Backends store their URL under various keys.
        for key in ("gateway_url", "endpoint", "url", "base_url"):
            if key in config and config[key]:
                return config[key]
        return None

    @staticmethod
    async def _tcp_probe(url: str, timeout: float = 3.0) -> bool:
        """Try a TCP connect to the host:port in a URL."""
        import urllib.parse

        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or "localhost"
        port = parsed.port
        if port is None:
            port = 443 if parsed.scheme in ("https", "wss") else 80

        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
                timeout=timeout,
            )
            writer.close()
            await writer.wait_closed()
            return True
        except Exception:  # noqa: BLE001
            return False

    def _announcement_for_profile(self, profile_name: str) -> Optional[str]:
        """Look up the optional system announcement for a profile.

        Impersonal cue spoken on *manual* picker-initiated profile switches
        ("Pi channel"). Not a greeting from the agent — see ticket e540.

        Returns ``None`` for the MCP driver profile, for unknown profiles,
        or for profiles without an ``announcement`` field. Tickets 8c9d, e540.
        """
        if profile_name == self.MCP_DRIVER_PROFILE:
            return None
        try:
            from talky.shared.profile_manager import get_profile_manager

            pm = get_profile_manager()
            tp = pm.get_talky_profile(profile_name)
            backend_name = (tp.llm_backend if tp and tp.llm_backend else None) or profile_name
            backend = pm.get_llm_backend(backend_name)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"VoiceChannel: could not read backend for announcement lookup: {e}")
            return None
        if backend is None:
            return None
        return getattr(backend, "announcement", None)

    def _signoff_for_profile(self, profile_name: Optional[str]) -> Optional[str]:
        """Look up the optional fixed-string signoff phrase for a profile.

        Returns ``None`` for the MCP driver profile (agent-driven — the
        agent supplies its own voice), for unknown profiles, or for
        profiles without a ``signoff`` field. Ticket 0b80.
        """
        if profile_name is None or profile_name == self.MCP_DRIVER_PROFILE:
            return None
        try:
            from talky.shared.profile_manager import get_profile_manager

            backend = get_profile_manager().get_llm_backend(profile_name)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"VoiceChannel: could not read backend for signoff lookup: {e}")
            return None
        if backend is None:
            return None
        return getattr(backend, "signoff", None)

    async def _inject_cue(self, pcm: bytes, sample_rate: int = 16000) -> None:
        """Queue a raw-PCM audio cue into the live pipeline and wait for it.

        Used by request_leave to play a descending-beep cue before the
        agent actually departs. No-op if the pipeline isn't live. Ticket 6b60.
        """
        if not self.is_live() or self._pipeline_task is None:
            return
        from talky.shared.audio_cues import audio_cues_enabled, cue_duration_s

        if not audio_cues_enabled():
            return
        frame = OutputAudioRawFrame(
            audio=pcm,
            sample_rate=sample_rate,
            num_channels=1,
        )
        await self._pipeline_task.queue_frames([frame])
        # Let the frame actually play out before the caller tears anything
        # down. Duration of the cue plus a small buffer for transport latency.
        await asyncio.sleep(cue_duration_s() + 0.1)

    @staticmethod
    def _backend_of(profile_name: Optional[str]) -> Optional[str]:
        from talky.shared.profile_manager import get_profile_manager

        tp = get_profile_manager().get_talky_profile(profile_name) if profile_name else None
        return (tp.llm_backend if tp and tp.llm_backend else None) or profile_name

    async def stop_work(self) -> None:
        """The user asked to cancel, not just silence: stop the Backend's run if it can outlive a barge-in."""
        # Only the Backend being talked to: work left running on another one was not what they meant.
        backend = self._backend_of(self._active_profile)
        stop = getattr(self._llm_services.get(backend) if backend else None, "stop_work", None)
        if callable(stop):
            await stop()

    async def interrupt(self) -> bool:
        """Cancel in-flight/queued TTS without disconnecting.

        Queues a single ``InterruptionFrame`` into the live pipeline — the
        exact frame the VAD path ultimately produces when the user starts
        speaking. It flushes the TTS aggregator and tells the output
        transport to drop buffered audio mid-utterance. Unlike a real
        speech-onset interruption it does NOT synthesize
        ``UserStartedSpeakingFrame`` / ``UserStoppedSpeakingFrame`` — this is
        a "stop talking, I didn't say anything" signal, used by the browser
        Stop button on the bot-speaking bar.

        Returns True if the frame was queued, False if no pipeline is live.
        """
        if not self.is_live() or self._pipeline_task is None:
            return False
        await self._pipeline_task.queue_frames([InterruptionFrame()])
        return True

    # ── attach / detach ─────────────────────────────────────────────────────

    async def attach(self, connection: SmallWebRTCConnection) -> None:
        """Build and start a pipeline for the given WebRTC connection.

        Called from the ``on_connection`` callback passed to
        ``SmallWebRTCRequestHandler.handle_web_request``. If a pipeline is
        already running, it's torn down first (last-writer-wins).
        """
        async with self._attach_lock:
            # A browser peer is arriving — cancel any pending idle TTL
            # from the empty state we're leaving (ticket 0c5d).
            self._cancel_ttl()

            if self.is_live():
                logger.info("VoiceChannel.attach: tearing down previous pipeline first")
                # A replaced peer (reload, or a new client before ICE noticed the
                # old one left) keeps the room's profile, same as a disconnect.
                await self._teardown_locked(preserve_active_profile=True)

            # Fresh sentinel + queue per connection so leftover state from
            # the previous session can't leak into this one.
            self._disconnected = asyncio.Event()
            self._user_speech_queue = asyncio.Queue()

            await self._build_and_start_pipeline(connection)

            # Notify SSE clients that the pipeline is now live so
            # pickers can re-fetch (voice active flag only resolves
            # once the VoiceProfileSwitcher exists).
            try:
                from talky.server.event_bus import event_bus

                await event_bus.emit("peerConnected", {
                    "profiles": self.profiles_info(),
                    "voices": self.voices_info(),
                    "live": True,
                })
            except Exception:  # noqa: BLE001
                pass

    async def detach(self) -> None:
        """Tear down the active pipeline and clear profile state.

        Explicit detach clears the pipeline and the saved active
        profile. Contrast with the browser-disconnect path, which keeps
        the active profile so the next browser connection can restore
        it.

        No longer exposed as an MCP tool (the old ``end_convo`` was
        removed in ticket 0b80). Still called by the lifespan shutdown
        hook and the idle-TTL countdown.
        """
        # Cancel any pending idle-TTL timer first so it can't race with
        # the teardown (and can't try to call detach() recursively).
        self._cancel_ttl()
        async with self._attach_lock:
            await self._teardown_locked(preserve_active_profile=False)

    async def _disconnect_cleanup(self, transport: Any = None) -> None:
        """Tear down the pipeline but preserve the active profile.

        Triggered by the transport's ``on_client_disconnected`` event
        when the browser peer goes away. The next ``attach()`` will
        rebuild a fresh pipeline and restore the saved profile.

        The room is now empty (browser peer is gone) — schedule the
        idle-TTL teardown (ticket 0c5d).
        """
        async with self._attach_lock:
            if transport is not None and transport is not self._transport:
                # A replaced peer's disconnect can arrive after the new call is
                # up; tearing down here would kill the new call.
                logger.info("VoiceChannel: ignoring disconnect from a replaced peer")
                return
            if not self._shutting_down and self._convo_session is not None:
                # The browser left mid-turn while the daemon keeps running: the
                # turn ends with this call. It wasn't interrupted by a restart,
                # so the next daemon start must not resume it (WIN-536). Cleared
                # a moment later: a daemon that is itself stopping (the peer
                # drops during its shutdown) never gets there, keeping the marker.
                session = self._convo_session

                def _clear() -> None:
                    if not self._shutting_down:
                        session.mark_turn_complete()

                asyncio.get_running_loop().call_later(PEER_LEFT_CLEAR_DELAY_SECS, _clear)
            await self._teardown_locked(preserve_active_profile=True)
            # Schedule TTL inside the lock so a concurrent attach() that
            # already holds or is waiting on the lock will see the cancel
            # call in its own attach() path and not race with us.
            self._schedule_ttl_if_empty()

    async def _teardown_locked(self, preserve_active_profile: bool = False) -> None:
        """Cancel the pipeline task. Caller must hold ``_attach_lock``.

        Args:
            preserve_active_profile: If True, keep ``_active_profile``
                so the next ``attach()`` can restore it. Used when the
                browser peer disconnects but the room should survive
                (ticket 3f12 phase 2). If False (explicit detach /
                shutdown), the profile is cleared too.
        """
        self._disconnected.set()
        self._user_speaking.clear()
        # The pipeline is cancelled below without a closing frame reaching the
        # assistant sink, so persist any half-spoken reply now.
        if self._assistant_sink is not None:
            self._assistant_sink.flush()
        if self._convo_session is not None:
            self._convo_session.shutdown()
            if (
                preserve_active_profile
                and self._convo_session.convo_id  # a record, or one bound but not yet spoken in
                and self._pending_resume is None  # an explicit resume wins
            ):
                # Reload / reconnect: the next pipeline's backends start blank,
                # so continue this convo there (natively when possible).
                # Target is resolved at the next build: the profile may change in between.
                self._pending_resume = {
                    "convo_id": self._convo_session.convo_id,
                    "follow_active": True,
                    "expires_at": time.monotonic() + self.PENDING_RESUME_TTL_SECS,
                }
        self._assistant_sink = None
        self._convo_session = None
        task = self._pipeline_task
        runner_task = self._runner_task
        self._pipeline_task = None
        self._runner_task = None
        self._transport = None
        self._voice_switcher = None
        self._llm_switcher = None
        # Per-pipeline LLM service instances can't be reused across rebuilds
        # (pipecat services are pipeline-bound), so clear them regardless.
        self._llm_services = {}
        self._deferred_resumes = {}

        if not preserve_active_profile:
            self._active_profile = self._load_persisted_profile()
        # If preserving: _active_profile stays as the "desired profile"
        # that the next attach() will switch back to.

        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.debug(f"VoiceChannel teardown: task cancel raised {e!r}")
        if runner_task is not None and not runner_task.done():
            runner_task.cancel()
            try:
                await runner_task
            except (asyncio.CancelledError, Exception):
                pass

    # ── convo resume (WIN-534) ──────────────────────────────────────────────

    # A pending resume left unclaimed this long is dropped, so an unrelated call
    # hours later starts fresh instead of appending to an old convo.
    PENDING_RESUME_TTL_SECS = 30 * 60

    def _resume_plan(self, convo_id: str, profile: Optional[str], *, dead_link: Optional[str] = None) -> dict:
        rec = self._convo_store.get(convo_id)
        if rec is None:
            raise ValueError(f"convo {convo_id!r} not found")
        from talky.shared.profile_manager import get_profile_manager

        target_profile = profile or rec.profile
        tp = get_profile_manager().get_talky_profile(target_profile)
        target_backend = (tp.llm_backend if tp and tp.llm_backend else None) or target_profile
        native = None if dead_link else rec.links().get(target_backend)
        return {
            "hold_link": bool(dead_link),
            "convo_id": rec.id,
            "profile": target_profile,
            "backend": target_backend,
            "native_session_id": native,
            "replay": native is None,
            "turns": [{"role": t.role, "content": t.content} for t in self._convo_store.read_transcript(rec.id)],
            "expires_at": time.monotonic() + self.PENDING_RESUME_TTL_SECS,
        }

    def _take_pending_resume(self) -> Optional[dict]:
        pending, self._pending_resume = self._pending_resume, None
        if pending is None:
            return None
        if time.monotonic() > pending["expires_at"]:
            logger.info(f"VoiceChannel: pending resume of {pending['convo_id']} expired — starting fresh")
            return None
        if pending.get("follow_active"):
            try:
                return self._resume_plan(pending["convo_id"], self._active_profile or self.MCP_DRIVER_PROFILE, dead_link=pending.get("dead_link"))
            except Exception as e:  # noqa: BLE001 — never block a browser from connecting
                logger.warning(f"VoiceChannel: dropping pending resume of {pending['convo_id']}: {e}")
                return None
        return pending

    def new_convo(self) -> None:
        """Make the next turn start a fresh convo instead of continuing one."""
        self._pending_resume = None
        if self._convo_session is not None:
            if self._assistant_sink is not None:
                self._assistant_sink.fence()  # what was being said belongs to the chat being left
            self._convo_session.start_fresh()
            # A live-attachable backend (T3) keeps its native session id across start_fresh();
            # clear it so the next turn launches a new session instead of reusing the old one.
            live_svc = self._llm_services.get(self._convo_session.backend)
            if live_svc is not None and getattr(live_svc, "live_attach", False) and callable(getattr(live_svc, "set_resume", None)):
                live_svc.set_resume(None)
                # Also when nothing was bound yet: a first message may still be launching its thread.
                abandon = getattr(live_svc, "abandon_turn", None)
                if callable(abandon):
                    abandon()
            # Backends that bind a session inside their bridge (Claude, Hermes; WIN-584) expose new_session().
            elif live_svc is not None and callable(getattr(live_svc, "new_session", None)):
                live_svc.new_session()
        logger.info("VoiceChannel: next turn starts a new convo")
        self._emit_convo_changed(None, "current", "idle")

    def current_convo(self) -> Optional[dict]:
        """The convo the next turn lands in: the live call's, else a pending resume's.

        ``None`` means the next turn opens a new record.
        """
        session = self._convo_session
        if session is not None and session.convo_id:
            return {"id": session.convo_id, "status": session.status, "live": self.is_live()}
        if session is None and self._pending_resume is not None:
            if time.monotonic() <= self._pending_resume["expires_at"]:
                return {"id": self._pending_resume["convo_id"], "status": "idle", "live": False}
        return None

    def _emit_convo_changed(self, convo_id: Optional[str], reason: str, status: str = "idle") -> None:
        """SSE ``convoChanged`` so the session list updates by itself (WIN-535)."""
        cur = self.current_convo()
        if cur and convo_id == cur["id"] and reason in ("updated", "current"):
            status = cur["status"]  # a rename doesn't make a working convo idle
        data = {"id": convo_id, "reason": reason, "status": status, "current": cur["id"] if cur else None}
        try:
            asyncio.get_running_loop().create_task(event_bus.emit("convoChanged", data))
        except RuntimeError:
            pass  # no loop (unit tests): nobody is listening

    def _on_bus_event(self, ev: Any) -> None:
        if ev.type == "backendError" and self._convo_session is not None:
            self._convo_session.set_failed()

    # ── interrupted-turn resume (WIN-536) ────────────────────────────────

    def _detect_interrupted_turn(self) -> None:
        """Find the turn a previous daemon process died mid-way through.

        The convo's ``in_progress`` marker is set when a user turn is
        received and cleared when its reply completes; a marker still set
        at startup means the daemon died mid-turn. The newest such convo is
        resumed once its session is bound again; older stale markers clear.
        """
        try:
            interrupted = self._convo_store.find_interrupted()
        except Exception as e:  # noqa: BLE001 — a corrupt store must not block startup
            logger.warning(f"VoiceChannel: interrupted-turn scan failed: {e}")
            return
        # A turn cut off long ago (the browser closed mid-turn, then the daemon
        # restarted hours later) is not one to resume: replaying it whenever
        # that session is next opened would surprise the user.
        cutoff = time.time() - INTERRUPTED_TURN_MAX_AGE_SECS
        for rec in [r for r in interrupted if r.last_active_at < cutoff]:
            try:
                self._convo_store.set_in_progress(rec.id, False)
            except Exception:  # noqa: BLE001
                pass
        interrupted = [r for r in interrupted if r.last_active_at >= cutoff]
        if not interrupted:
            return
        for rec in interrupted[1:]:
            try:
                self._convo_store.set_in_progress(rec.id, False)
            except Exception:  # noqa: BLE001
                pass
        newest = interrupted[0]
        text = ""
        try:
            for turn in reversed(self._convo_store.read_transcript(newest.id)):
                if turn.role == "user":
                    text = turn.content
                    break
        except Exception:  # noqa: BLE001
            text = ""
        if not text:
            return
        self._interrupted_replay = {
            "convo_id": newest.id,
            "backend": newest.backend,
            "profile": newest.profile,
            "text": text,
        }
        logger.info(f"VoiceChannel: found interrupted turn in {newest.id} — will resume on reconnect")

    def _maybe_resume_interrupted_turn(self, convo_id: str) -> None:
        """Once the interrupted convo is bound again, replay its turn.

        When no peer is connected yet (the resume was applied at pipeline
        build), the replay waits for ``on_connected`` so the frames reach
        the browser instead of a dead transport.
        """
        if self._interrupted_replay is None or self._interrupted_replay["convo_id"] != convo_id:
            return
        if not self.is_live():
            self._pending_interrupted_replay = convo_id
            return
        replay = self._interrupted_replay
        self._interrupted_replay = None
        self._pending_interrupted_replay = None
        try:
            asyncio.get_running_loop().create_task(self._resume_interrupted_turn(replay))
        except RuntimeError:
            pass  # no running loop (unit tests)

    async def _resume_interrupted_turn(self, replay: dict) -> None:
        """Tell the client the turn is being resumed, then re-run it on its backend."""
        logger.info(f"VoiceChannel: resuming interrupted turn {replay['convo_id']} on {replay['backend']}")
        svc = await self._ensure_backend(replay["backend"], wait_started=True)
        if svc is None:
            logger.warning(f"VoiceChannel: {replay['backend']} not loaded — interrupted turn not replayed")
            return
        if self._active_profile != replay["profile"]:
            try:
                await self.switch_to_profile(replay["profile"], announce=False)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"VoiceChannel: interrupted-turn profile switch failed: {e}")
        # Only claim the turn is resuming once the replay can actually run.
        # Over the call itself (ordered with the replayed frames; the browser's
        # SSE stream may still be reconnecting after the restart), and on the
        # bus for anything else listening.
        if self._pipeline_task is not None:
            from pipecat.processors.frameworks.rtvi import RTVIServerMessageFrame

            await self._pipeline_task.queue_frames(
                [RTVIServerMessageFrame(data={"type": "turnResumed", "convo_id": replay["convo_id"]})]
            )
        await event_bus.emit("turnResumed", {"convo_id": replay["convo_id"]})
        try:
            # A replay is a user turn re-run: the user processor skips it (replay=True),
            # so the transcript doesn't duplicate the message the user already sent.
            await svc.process_frame(UserTurnTextFrame(text=replay["text"], replay=True), FrameDirection.DOWNSTREAM)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"VoiceChannel: interrupted-turn replay failed: {e}")

    def resume_convo(self, convo_id: str, profile: Optional[str] = None, *, dead_link: Optional[str] = None) -> dict:
        """Continue a saved convo, optionally on a different profile.

        Applied at the next pipeline build: native resume (same backend + a
        stored native session id) via the backend's ``resume=``, otherwise a
        transcript replay via ``set_history``. If a call is live, its already-
        running backend can't switch sessions, so the transcript is replayed
        into it now; the plan also stays pending for the next build, since a
        peer that just left still reads as live until ICE gives up. The caller
        switches the profile afterwards.
        """
        plan = self._resume_plan(convo_id, profile, dead_link=dead_link)
        if self.is_live() and self._convo_session is not None:
            live_svc = self._llm_services.get(plan["backend"])
            if live_svc is None and plan["backend"] != self.MCP_DRIVER_PROFILE:
                # Not started yet (WIN-556): the switch the caller makes next
                # starts it, natively resumed or with this replay applied.
                self._deferred_resumes[plan["backend"]] = plan
            elif getattr(live_svc, "live_attach", False) and callable(getattr(live_svc, "set_resume", None)):
                # The backend can re-point a running call: aim it at the convo's native
                # session (or none, so the next message starts a fresh one) and drop any
                # queued preamble that was meant for the previous session.
                native = plan["native_session_id"]
                # Re-opening the chat already in the call, before its thread id was saved,
                # must not unbind it: that drops the reply and launches a second thread.
                if native or plan["convo_id"] != self._convo_session.convo_id:
                    live_svc.set_resume(native)
                    if callable(getattr(live_svc, "set_history", None)):
                        live_svc.set_history([] if native else plan["turns"])
            else:
                self._apply_replay(live_svc, {**plan, "replay": True})
            self._leave_current_convo(plan["convo_id"])
            self._convo_session.bind(plan["convo_id"])
            self._convo_session.hold_link = plan["hold_link"]
            # A daemon restart mid-turn: once this convo is bound again, replay the turn.
            self._maybe_resume_interrupted_turn(plan["convo_id"])
            # Not a snapshot: the live call keeps adding turns (and may get a new
            # native id), so the next build re-reads the record.
            self._pending_resume = {"convo_id": plan["convo_id"], "follow_active": True, "dead_link": dead_link, "expires_at": plan["expires_at"]}
            when = "live"
        else:
            self._pending_resume = plan
            when = "next_call"
        how = "native" if plan["native_session_id"] else f"replay {len(plan['turns'])} turns"
        logger.info(f"VoiceChannel: resume convo {plan['convo_id']} on {plan['profile']} ({how}, {when})")
        self._emit_convo_changed(plan["convo_id"], "current", "idle")
        return {
            "convo_id": plan["convo_id"],
            "profile": plan["profile"],
            "backend": plan["backend"],
            "native_session_id": plan["native_session_id"],
            "replay_turns": 0 if plan["native_session_id"] else len(plan["turns"]),
            "applied": when,
            "notice": dead_link,
        }

    async def open_convo(self, convo_id: str, profile: Optional[str] = None) -> dict:
        """Open a saved chat: bind it AND make the live pipeline run its backend (WIN-582).

        ``resume_convo`` only rebinds the session; without the profile switch the old backend (a T3
        thread) keeps answering into the new chat and re-tags its record. All-or-nothing: if the chat's
        backend can't run, nothing is bound and the caller gets a ``RuntimeError`` to show.
        """
        plan = self._resume_plan(convo_id, profile)
        live = self.is_live() and self._convo_session is not None
        backend = plan["backend"]
        if live and backend != self.MCP_DRIVER_PROFILE and backend not in self._llm_services:
            from talky.backends import BackendStatus
            from talky.shared.profile_manager import get_profile_manager

            self._refresh_backend_status(get_profile_manager())
            entry = self._backend_status.get(backend) or {}
            if entry.get("status") != BackendStatus.READY.value:
                raise RuntimeError(f"can't open this chat: {backend} isn't available ({entry.get('reason') or 'not configured'})")
        dead = await self._dead_link_notice(convo_id, plan)
        if backend == "t3" and plan["native_session_id"] and not dead:
            # Replies that landed in T3 while this chat was not the live one (a quick switch abandons the in-flight turn):
            # pull them in before binding, because GET /api/convos/<id> skips the sync for the live chat (WIN-587).
            from talky.backends.t3_threads import sync_convo

            await sync_convo(self._convo_store, convo_id)
        result = self.resume_convo(convo_id, profile, dead_link=dead)
        if plan["profile"] != self._active_profile:
            try:
                await self.switch_to_profile(plan["profile"])
            except Exception as e:  # noqa: BLE001 -- e.g. the backend failed to construct
                # Don't leave the chat bound to a backend that isn't running it: the old backend would answer
                # into it. The next turn opens a fresh chat instead.
                self._deferred_resumes.pop(backend, None)
                if self._convo_session is not None:
                    self._convo_session.start_fresh()
                raise RuntimeError(f"can't open this chat: {e}") from e
        return result

    async def _dead_link_notice(self, convo_id: str, plan: dict) -> Optional[str]:
        """Why the chat's native session can't be resumed (archived/deleted/missing), else ``None`` (WIN-584).

        An unreachable T3 or an unreadable store is not proof of death, so those return ``None``.
        """
        native, backend = plan["native_session_id"], plan["backend"]
        if not native:
            return None
        try:
            if backend == "t3":
                from talky.backends.t3_threads import thread_state

                state = await thread_state(native)
                bad = state if state not in (None, "ok") else None
            elif backend in ("claude-code", "hermes"):
                from talky.backends.native_sessions import link_state

                bad = await asyncio.to_thread(link_state, backend, native)
                bad = bad if bad not in (None, "ok") else None
            else:
                return None
        except Exception as e:  # noqa: BLE001 -- can't tell: keep the link and try it
            logger.warning(f"VoiceChannel: link check for {convo_id} failed: {e}")
            return None
        if bad is None:
            return None
        if backend == "t3" and bad == "missing":
            bad = "archived or deleted"  # a real T3 drops both from its shell snapshot
        label = {"t3": "T3 thread", "claude-code": "Claude session", "hermes": "Hermes session"}[backend]
        logger.warning(f"VoiceChannel: chat {convo_id} links {backend} session {native} which is {bad}")
        return (
            f"The linked {label} is {bad}, so this chat can't continue it. "
            f"Continuing from Talky's saved transcript instead; the link is kept."
        )

    def _leave_current_convo(self, next_convo_id: str) -> None:
        """Opening another chat mid-call: nothing the old chat's backend still says may reach the new one (WIN-582).

        Persists the half-spoken reply into the old convo (and fences off the rest of it), stops the old backend's in-flight turn
        (a T3 poll loop would otherwise keep pushing its "working" cue and reply text into whatever
        convo is bound next) and cuts the bot's speech.
        """
        session = self._convo_session
        if session is None or session.convo_id == next_convo_id:
            return
        if self._assistant_sink is not None:
            self._assistant_sink.fence()
        old = self._llm_services.get(session.backend)
        abandon = getattr(old, "abandon_turn", None)
        if callable(abandon):
            abandon()
        try:
            asyncio.get_running_loop().create_task(self.interrupt())
        except RuntimeError:
            pass  # no loop (unit tests)

    @staticmethod
    def _convos_enabled(pm: Any) -> bool:
        settings = getattr(pm, "settings", None) or {}
        return bool((settings.get("convos") or {}).get("enabled", True))

    @staticmethod
    def _apply_replay(service: Any, pending: dict) -> None:
        if not pending.get("replay") or not pending.get("turns"):
            return
        if service is None:
            logger.warning(f"VoiceChannel: {pending['backend']} isn't loaded in this pipeline — replay skipped")
            return
        set_history = getattr(service, "set_history", None)
        if not callable(set_history):
            logger.warning(f"VoiceChannel: {pending['backend']} has no set_history — replay skipped")
            return
        set_history(pending["turns"])
        logger.info(f"VoiceChannel: replayed {len(pending['turns'])} turns into {pending['backend']}")

    # ── speak / listen ──────────────────────────────────────────────────────

    async def speak(self, text: str) -> None:
        """Queue ``text`` to be spoken by the TTS half of the active pipeline.

        Raises ``RuntimeError`` if no pipeline is attached. Does not wait for
        the audio to play on the peer.
        """
        if not self.is_live() or self._pipeline_task is None:
            raise RuntimeError(
                "VoiceChannel.speak called with no active pipeline. "
                "Call start_convo() first, or wait for the browser to connect."
            )

        await self._pipeline_task.queue_frames(
            [
                LLMFullResponseStartFrame(),
                LLMTextFrame(text=text),
                LLMFullResponseEndFrame(),
            ]
        )

    async def listen(self) -> dict:
        """Wait for at least one user utterance and return it.

        Blocks until either (a) an utterance arrives on the speech queue, or
        (b) the WebRTC peer disconnects (raises ``RuntimeError``). After the
        first utterance, drains any additional already-buffered utterances.

        If MCP mode is not currently active (another profile is driving),
        blocks until MCP mode is restored before listening. This lets an
        MCP agent call listen() after handing off to another profile and
        automatically resume when it gets control back.

        Returns a dict with ``text`` (combined string) and ``segments`` (list
        of per-utterance dicts with ``text`` and ``timestamp``).
        """
        if not self.is_live():
            raise RuntimeError(
                "VoiceChannel.listen called with no active pipeline. "
                "Call start_convo() first and connect the browser."
            )

        # If another profile is active, wait for MCP mode to come back.
        if self._active_profile != self.MCP_DRIVER_PROFILE:
            logger.info(
                f"VoiceChannel.listen: waiting for MCP mode "
                f"(currently {self._active_profile!r})"
            )
            from talky.server.event_bus import event_bus

            async with event_bus.subscribe() as queue:
                while self._active_profile != self.MCP_DRIVER_PROFILE:
                    try:
                        await asyncio.wait_for(queue.get(), timeout=2.0)
                        # profileChanged events update _active_profile via
                        # switch_to_profile, so just re-check the loop condition.
                    except asyncio.TimeoutError:
                        # Check disconnect while waiting.
                        if self._disconnected.is_set():
                            raise RuntimeError(
                                "WebRTC peer disconnected while waiting for MCP mode"
                            )
                        continue

            logger.info("VoiceChannel.listen: MCP mode restored, listening")

        # Race the speech queue against the disconnect event so a browser
        # reload doesn't leave us blocked forever (this is the d5e6 fix
        # re-expressed at the right layer).
        first_task = asyncio.create_task(self._user_speech_queue.get())
        disc_task = asyncio.create_task(self._disconnected.wait())
        try:
            done, pending = await asyncio.wait(
                {first_task, disc_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for t in (first_task, disc_task):
                if not t.done():
                    t.cancel()

        if disc_task in done and first_task not in done:
            raise RuntimeError("WebRTC peer disconnected during listen()")

        # Both tasks may have completed simultaneously; if first_task raised
        # (e.g. CancelledError on rapid disconnect), treat it as a disconnect.
        try:
            first = first_task.result()
        except Exception as e:
            raise RuntimeError(f"WebRTC peer disconnected during listen(): {e}") from e
        segments = [first]

        # Drain whatever else was buffered (non-blocking).
        while not self._user_speech_queue.empty():
            try:
                segments.append(self._user_speech_queue.get_nowait())
            except asyncio.QueueEmpty:
                break

        combined = " ".join(seg["text"] for seg in segments if seg.get("text"))
        return {"text": combined, "segments": segments}

    # ── shutdown ────────────────────────────────────────────────────────────

    async def shutdown(self) -> None:
        """Lifespan-shutdown hook. Tears down any active pipeline."""
        self._shutting_down = True
        await self.detach()
        logger.info("VoiceChannel shutdown complete")

    # ── pipeline construction ──────────────────────────────────────────────

    async def _build_and_start_pipeline(
        self, connection: SmallWebRTCConnection
    ) -> None:
        """Build a fresh pipeline bound to ``connection`` and start it.

        Assumes ``_attach_lock`` is held by the caller.
        """
        if not self._warm:
            self.warmup()

        from talky.server.voice_switcher import VoiceProfileSwitcher
        from talky.shared.profile_manager import get_profile_manager
        from talky.shared.service_factory import create_stt_service_from_config

        t0 = time.monotonic()

        pm = get_profile_manager()
        # Honor a pre-connect voice selection if set, else use default.
        profile_name = self._pending_voice_profile or pm.get_default_voice_profile()
        vp = pm.get_voice_profile(profile_name)
        if vp is None:
            if self._pending_voice_profile:
                logger.warning(
                    f"Pending voice profile {profile_name!r} disappeared — falling back to default"
                )
                self._pending_voice_profile = None
                profile_name = pm.get_default_voice_profile()
                vp = pm.get_voice_profile(profile_name)
            if vp is None:
                raise RuntimeError(f"Voice profile '{profile_name}' disappeared")
        # Consume the pending selection — it's now the active one.
        self._pending_voice_profile = None

        # Voice Provider Status gate (ticket 4b1c). Refresh first because
        # an on-demand install or credential drop could have changed state
        # since warmup. If the *active* profile's STT or TTS isn't Ready,
        # bail with a structured error — the picker already surfaces the
        # status, so the user knows why.
        self._refresh_voice_provider_status()
        from talky.backends import BackendStatus as _VBS

        vps = self._voice_provider_status
        tts_st = vps.get(f"tts:{vp.tts_provider}", {"status": _VBS.READY.value, "reason": ""})
        stt_st = vps.get(f"stt:{vp.stt_provider}", {"status": _VBS.READY.value, "reason": ""})
        if tts_st["status"] != _VBS.READY.value:
            raise RuntimeError(
                f"Voice profile {profile_name!r} TTS provider {vp.tts_provider!r} "
                f"is {tts_st['status']}: {tts_st['reason']}"
            )
        if stt_st["status"] != _VBS.READY.value:
            raise RuntimeError(
                f"Voice profile {profile_name!r} STT provider {vp.stt_provider!r} "
                f"is {stt_st['status']}: {stt_st['reason']}"
            )

        # STT, fresh per pipeline (modules are already loaded).
        stt = create_stt_service_from_config(vp.stt_provider, model=vp.stt_model)

        # LLMSwitcher slot (= Backend Switcher in our vocabulary, see
        # UBIQUITOUS_LANGUAGE.md): MCPDriver first (default active) then only
        # the Backend this call needs right now — the active profile's (plus a
        # pending resume's). Every other Backend is built and started the
        # first time a switch targets it (``_ensure_backend``, WIN-556), so a
        # call doesn't spawn every configured agent process. Non-Ready
        # backends are skipped. See ticket 8fbe.
        self._refresh_backend_status(pm)

        mcp_driver = MCPDriverLLMService(user_speech_queue=self._user_speech_queue)
        llm_services: list = [mcp_driver]
        profile_map: dict[str, Any] = {
            self.MCP_DRIVER_PROFILE: mcp_driver,
        }

        pending = self._take_pending_resume()
        self._deferred_resumes = {}

        build_profile = self._active_profile or self.MCP_DRIVER_PROFILE
        _tp_build = pm.get_talky_profile(build_profile) if build_profile else None
        build_backend = (_tp_build.llm_backend if _tp_build and _tp_build.llm_backend else None) or build_profile
        wanted = {build_backend}
        if pending is not None:
            wanted.add(pending["backend"])

        for backend_name in pm.list_llm_backends().keys():
            if backend_name not in wanted:
                continue
            native = pending.get("native_session_id") if pending and pending["backend"] == backend_name else None
            svc = self._build_backend(pm, backend_name, resume=native)
            if svc is None:
                continue
            llm_services.append(svc)
            profile_map[backend_name] = svc

        llm_switcher = LazyLLMSwitcher(llms=llm_services, strategy_type=ServiceSwitcherStrategyManual)
        logger.info(
            f"VoiceChannel: LLMSwitcher ready — profiles={list(profile_map.keys())}, "
            f"active={self.MCP_DRIVER_PROFILE} (other backends start on first switch)"
        )

        # Pong responder — echo a JSON pong on the data channel whenever
        # the client sends a "ping". The client tracks pong arrival to
        # detect server death faster than ICE can. Sent as JSON so the
        # client's handleMessage doesn't error on parse. Ticket 6b60.
        #
        # We can't register a second @_pc.on("datachannel") handler
        # because pipecat's connection already consumed that event by
        # the time _build_and_start_pipeline runs. Instead, add a
        # second on("message") listener to the data channel after it's
        # been assigned by the connection's own datachannel handler.
        # Poll briefly for _data_channel to appear (it's set async
        # when the browser creates the channel).
        async def _setup_pong_responder():
            for _ in range(50):  # wait up to 5s
                dc = getattr(connection, "_data_channel", None)
                if dc is not None:
                    @dc.on("message")
                    def _reply_pong(message):
                        if isinstance(message, str) and message.startswith("ping"):
                            try:
                                dc.send('{"type":"pong"}')
                            except Exception:  # noqa: BLE001
                                pass
                    logger.info("VoiceChannel: pong responder attached to data channel")
                    return
                await asyncio.sleep(0.1)
            logger.warning("VoiceChannel: pong responder timed out waiting for data channel")

        asyncio.create_task(_setup_pong_responder())

        # Transport bound to the browser's WebRTC connection.
        transport = SmallWebRTCTransport(
            webrtc_connection=connection,
            params=TransportParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
            ),
        )

        # VoiceProfileSwitcher owns TTS via a ServiceSwitcher. Task is bound
        # after PipelineTask is constructed because the switcher needs a task
        # reference for ManuallySwitchServiceFrame routing.
        voice_switcher = VoiceProfileSwitcher(profile_name, pm, task=None)
        tts_switcher = voice_switcher.get_service_switcher()

        # Turn detector — ticket 76a3. Reuses LLMUserAggregator's VAD +
        # turn controller + transcription aggregation machinery, but
        # emits a lightweight UserTurnTextFrame instead of accumulating
        # an LLMContext. Carries the c1a2 fix (SpeechTimeoutUserTurnStop
        # instead of the smart-turn ML analyzer). No assistant aggregator
        # — talky's backends don't consume bot response history.
        turn_detector = TalkyUserTurnDetector(
            params=LLMUserAggregatorParams(
                user_turn_strategies=UserTurnStrategies(
                    stop=[SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=1.0)]
                ),
                vad_analyzer=SileroVADAnalyzer(),
            ),
        )

        if pending is not None:
            self._apply_replay(profile_map.get(pending["backend"]), pending)
        session = ConvoSession(
            self._convo_store,
            enabled=self._convos_enabled(pm),
            backend=build_backend,
            profile=build_profile,
            resume_into=pending["convo_id"] if pending else None,
            hold_link=bool(pending and pending.get("hold_link")),
            native_id_reader=lambda svc=profile_map.get(build_backend): native_session_id_of(svc),
            on_change=self._emit_convo_changed,
        )
        # A daemon restart mid-turn, resumed through a pending plan: replay the
        # turn once the peer connects (the build path defers to on_connected).
        if pending is not None:
            self._maybe_resume_interrupted_turn(pending["convo_id"])
        assistant_sink = ConvoAssistantTranscriptProcessor(session)
        self._convo_session = session
        self._assistant_sink = assistant_sink

        pipeline_steps: list = [
            transport.input(),
            stt,
            turn_detector,
            TalkyUserTranscriptProcessor(session),
            llm_switcher,
            tts_switcher,
            assistant_sink,
            transport.output(),
        ]

        pipeline = Pipeline(pipeline_steps)

        # 9e7d fix: disable pipecat's default 5-minute idle timeout so the
        # session doesn't self-cancel when the user steps away.
        pipeline_task = PipelineTask(
            pipeline,
            params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
            idle_timeout_secs=None,
            cancel_on_idle_timeout=False,
        )
        voice_switcher.set_task(pipeline_task)

        # RTVI voice-switcher handlers removed — voice profile switching
        # is now REST+SSE (ticket 2ed2). The VoiceProfileSwitcher instance
        # is still used for its TTS ServiceSwitcher and profile tracking;
        # the channel's switch_voice() method drives it via REST.

        # Transport lifecycle → channel lifecycle.
        @transport.event_handler("on_client_connected")
        async def on_connected(transport, client):  # noqa: ANN001, ARG001
            elapsed_ms = (time.monotonic() - t0) * 1000
            logger.info(f"VoiceChannel: client connected ({elapsed_ms:.0f}ms to build)")
            # A restart mid-turn resumed through the pipeline build: now that the
            # peer is here, replay the interrupted turn (WIN-536).
            self._maybe_resume_interrupted_turn(self._pending_interrupted_replay or "")

        # Browser app-messages → channel actions. The client sends these via
        # the Pipecat JS `sendClientMessage(type, data)` over the WebRTC data
        # channel; SmallWebRTC routes any non-signalling JSON to this handler.
        #
        # `sendClientMessage` wraps the payload in an RTVI envelope:
        #   {label: "rtvi-ai", type: "client-message", id, data: {t: <type>, d: <data>}}
        # so the real message type is at `data.t`, NOT top-level `type`
        # (which is the constant "client-message"). We read `data.t` and fall
        # back to top-level `type` to also accept a plain {type: ...} message.
        #
        # Today the only message is the bot-speaking-bar Stop button, which
        # cancels in-flight TTS by queuing one InterruptionFrame (the same
        # frame a VAD speech-onset produces). Riding the existing data channel
        # keeps the signal on the same connection as the audio.
        @transport.event_handler("on_app_message")
        async def on_app_message(transport, message, sender=None):  # noqa: ANN001, ARG001
            msg_type = None
            if isinstance(message, dict):
                data = message.get("data")
                if isinstance(data, dict) and data.get("t"):
                    msg_type = data.get("t")
                else:
                    msg_type = message.get("type")
            if msg_type == "interrupt":
                logger.info("VoiceChannel: interrupt requested via app-message")
                detail = data.get("d") if isinstance(data, dict) else None
                if isinstance(detail, dict) and detail.get("cancel"):
                    # Stop first, so an interrupt-mode barge-in can't let a queued run start in between;
                    # but don't keep talking while a slow T3 answers.
                    await asyncio.wait({asyncio.create_task(self.stop_work())}, timeout=1.0)
                await self.interrupt()

        @transport.event_handler("on_client_disconnected")
        async def on_disconnected(transport, client):  # noqa: ANN001, ARG001
            logger.info("VoiceChannel: client disconnected — tearing down pipeline, preserving active profile")
            # Phase 2 (3f12): tear down the pipeline when the peer goes
            # away, but preserve the active profile so the next attach()
            # can restore it. Pipecat services can't be reused across
            # pipeline rebuilds, so the pipeline itself has to be rebuilt
            # — but from the user's perspective, closing and reopening
            # the browser should feel seamless.
            asyncio.create_task(self._disconnect_cleanup(transport))

        # Speech-onset handler — sets _user_speaking when VAD detects
        # the user started talking. Used by request_leave to detect
        # speech during the grace window without waiting for a full
        # transcribed utterance. Ticket 0b80 bug fix.
        #
        # UserStartedSpeakingFrame is a pipeline frame, not a transport
        # event — must be caught via the pipeline task's upstream filter,
        # not via transport.event_handler (which silently ignores unknown
        # event names).
        pipeline_task.add_reached_upstream_filter((UserStartedSpeakingFrame,))

        @pipeline_task.event_handler("on_frame_reached_upstream")
        async def on_user_speaking(task, frame):  # noqa: ANN001, ARG001
            if isinstance(frame, UserStartedSpeakingFrame):
                self._user_speaking.set()

        # NB: No on_user_turn_stopped handler here.
        # Speech queue writes are handled by MCPDriverLLMService via
        # UserTurnTextFrame (ticket 76a3). Audio cues on turn-stop were
        # removed per ticket b5ee — they're only wanted in the
        # walkie-talkie `ask` path.

        # Remember the profile the room had before (possibly from a
        # previous pipeline that got torn down on disconnect). Default
        # to MCP_DRIVER if none saved.
        desired_profile = self._active_profile or self.MCP_DRIVER_PROFILE

        # Commit to state *before* starting the runner so anything the runner
        # emits immediately is visible via is_live().
        self._transport = transport
        self._pipeline_task = pipeline_task
        self._voice_switcher = voice_switcher
        self._llm_switcher = llm_switcher
        self._llm_services = profile_map
        self._active_profile = self.MCP_DRIVER_PROFILE  # will be re-set below
        self._runner = PipelineRunner(handle_sigint=False)
        self._runner_task = asyncio.create_task(self._runner.run(pipeline_task))

        # If the room had a non-default profile active before the disconnect,
        # switch back to it on this new pipeline. Fire-and-forget — the switch
        # frame will be processed as soon as the runner picks it up.
        # Resolve talky profile name → backend name for profile_map lookup.
        # Pass the original desired_profile (talky name) to restore so
        # _active_profile stays consistent with talky profile names.
        _tp = pm.get_talky_profile(desired_profile) if desired_profile else None
        resolved_profile = (_tp.llm_backend if _tp and _tp.llm_backend else None) or desired_profile
        if desired_profile != self.MCP_DRIVER_PROFILE and resolved_profile in profile_map:
            # Wait for the pipeline's StartFrame to propagate through every
            # processor before queuing the profile switch + announcement.
            # Pipecat's on_pipeline_started fires exactly when the pipeline
            # is ready to flow frames — no magic sleep needed.
            @pipeline_task.event_handler("on_pipeline_started")
            async def _restore_on_started(_task, _frame):  # noqa: ARG001
                try:
                    await self.switch_to_profile(desired_profile)
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"VoiceChannel: could not restore profile {desired_profile!r}: {e}")

        # Add a done callback so a crashed runner flips us back to "not live"
        # cleanly, instead of leaving stale refs.
        def _on_runner_done(t: asyncio.Task) -> None:
            if t is not self._runner_task:
                return  # superseded by a newer attach
            if t.cancelled():
                logger.debug("VoiceChannel: runner task cancelled")
            elif t.exception() is not None:
                logger.error(f"VoiceChannel: runner task failed: {t.exception()}")
            else:
                logger.info("VoiceChannel: runner task finished cleanly")
            self._disconnected.set()

        self._runner_task.add_done_callback(_on_runner_done)

        build_ms = (time.monotonic() - t0) * 1000
        logger.info(f"VoiceChannel: pipeline built and running in {build_ms:.0f}ms")
