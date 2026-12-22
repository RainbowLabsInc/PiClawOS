"""
PiClaw OS – Multi-LLM Router
Selects the best LLM backend for each request based on:
  1. Task classification (tags from classifier)
  2. Backend tag overlap (from registry)
  3. Availability (API reachable, not in error state)
  4. Priority tiebreaking

Falls back to:
  - Next best backend if primary fails
  - Local Phi-3 Mini if all APIs fail / offline

Wraps existing SmartRouter for local/API switching.

Selection logic:
  request → classifier → [tag1, tag2, ...] → registry.find_by_tags()
      → sorted candidates → pick best available → call LLM

Override:
  The user can force a specific backend per-message:
    "@claude-sonnet how do I reverse a linked list?"
    "@local what services are running?"
"""

import asyncio
import copy
import logging
import re
import time
from pathlib import Path
from dataclasses import dataclass
from collections.abc import AsyncIterator

from piclaw.llm.base import LLMBackend, Message, ToolDefinition, LLMResponse
from piclaw.llm.registry import LLMRegistry, BackendConfig
from piclaw.llm.budget import (
    estimate_prompt_tokens,
    fit_request,
    parse_retry_after,
    parse_too_large,
)
from piclaw.llm.classifier import TaskClassifier, ClassificationResult
from piclaw.llm.toolfilter import filter_tools
from piclaw.llm.api import AnthropicBackend, OpenAIBackend
from piclaw.llm.local import LocalBackend, DEFAULT_MODEL_PATH

log = logging.getLogger("piclaw.llm.multirouter")

# Regex to detect explicit backend override: "@name message"
OVERRIDE_RE = re.compile(r"^@(\S+)\s+(.*)", re.DOTALL)

# After this many consecutive failures, mark a backend as degraded
FAILURE_THRESHOLD = 3
# Degraded backends are retried after this many seconds
DEGRADED_RETRY_S = 120

# Ziel für das lokale Modell. Es könnte mehr Kontext, aber die CPU des Pi
# braucht für 10k Prompt-Tokens Minuten und wird dabei heiß.
_LOCAL_BUDGET = 6000

# Minutenlimits (HTTP 429) sind nach Sekunden wieder frei. Sind alle Backends
# gesperrt, ist so langes Warten schneller als das lokale Modell.
_MAX_RATE_LIMIT_WAIT_S = 60

_RE_HTTP_STATUS = re.compile(r"\berror (\d{3})\b", re.IGNORECASE)


def _last_user_text(messages: list[Message]) -> str:
    """Inhalt der letzten User-Nachricht (leer, wenn keine da ist)."""
    for m in reversed(messages):
        if m.role == "user":
            return m.content or ""
    return ""


@dataclass
class BackendHealth:
    name: str
    consecutive_failures: int = 0
    last_failure: float = 0.0
    last_success: float = 0.0
    total_calls: int = 0
    total_errors: int = 0
    avg_latency_ms: float = 0.0

    @property
    def is_degraded(self) -> bool:
        if self.consecutive_failures < FAILURE_THRESHOLD:
            return False
        return (time.time() - self.last_failure) < DEGRADED_RETRY_S

    def record_success(self, latency_ms: float):
        self.consecutive_failures = 0
        self.last_success = time.time()
        self.total_calls += 1
        # Rolling average
        self.avg_latency_ms = self.avg_latency_ms * 0.8 + latency_ms * 0.2

    def record_failure(self):
        self.consecutive_failures += 1
        self.last_failure = time.time()
        self.total_errors += 1
        self.total_calls += 1


class MultiLLMRouter(LLMBackend):
    """
    Drop-in LLMBackend that intelligently routes to the best available backend.
    Replaces SmartRouter when the registry has multiple entries.
    """

    def __init__(self, registry: LLMRegistry, global_cfg):
        self.registry = registry
        self.global_cfg = global_cfg

        # Instantiated backends cache (lazy)
        self._instances: dict[str, LLMBackend] = {}
        self._health: dict[str, BackendHealth] = {}

        # Local fallback – prefer cfg.llm.model if it looks like a path
        _model_path = DEFAULT_MODEL_PATH
        if global_cfg and global_cfg.llm.backend == "local" and global_cfg.llm.model:
            _candidate = Path(global_cfg.llm.model)
            if _candidate.suffix in (".gguf", ".bin") or _candidate.is_absolute():
                _model_path = _candidate
        self._local = LocalBackend(
            model_path=_model_path,
            n_ctx=12288,
            n_threads=4,
        )
        self._local_loaded = False

        # Classifier uses the fastest available backend
        self._classifier: TaskClassifier | None = None

        self._boot_complete = asyncio.Event()

    # ── Boot ──────────────────────────────────────────────────────

    async def boot(self):
        """Initialize backends and classifier."""
        log.info("MultiLLMRouter booting…")

        # Wenn das konfigurierte Backend nicht mit dem gespeicherten übereinstimmt
        # (z.B. nach piclaw setup von openai → ollama), Registry zurücksetzen
        if self.registry._backends:
            configured_backend = self.global_cfg.llm.backend if self.global_cfg else None
            registered_providers = {b.provider for b in self.registry.list_all()}
            if configured_backend and configured_backend not in registered_providers:
                log.info(
                    "Backend-Wechsel erkannt (%s → %s) – Registry wird zurückgesetzt",
                    registered_providers, configured_backend,
                )
                self.registry.clear()

        # Bootstrap registry from global config if empty
        self.registry.bootstrap_from_config(self.global_cfg)
        # Note: ensure_nvidia_backend() wird nicht automatisch aufgerufen.
        # Users add additional backends via 'piclaw setup' or 'piclaw llm add'.

        # Build health trackers
        for b in self.registry.list_enabled():
            self._health[b.name] = BackendHealth(name=b.name)

        # Classifier mit Pattern-only initialisieren.
        # LLM-Stage (Stage 2) würde das primäre Backend für Klassifikation nutzen,
        # was eine zirkuläre Abhängigkeit erzeugt: das Backend, das wir auswählen wollen,
        # wird zur Auswahl dieses Backends genutzt. Bei hoher Last verstärkt sich das.
        # Pattern-Matching reicht für >95% aller Anfragen aus (HA, Marketplace, allgemein).
        self._classifier = TaskClassifier(llm_for_classification=None)

        # Kein Boot-Preload mehr. Vorheriges Verhalten (preload via
        # create_background_task) hielt die ~2.4 GB Gemma-mmap-Pages in
        # beiden Prozessen (piclaw-api + piclaw-agent) 24/7 resident und
        # führte unter Groq-Rate-Limit-Backlog zu mmap-Page-Thrashing
        # (D-state folio_wait_bit_common, OOM-Risiko) auf dem 8-GB-Pi 5.
        # Lazy-Load via LocalBackend.chat()/stream_chat() reicht – der
        # Fallback-Pfad in _call_with_fallback / stream_chat triggert
        # _load() automatisch beim ersten Bedarf. Erst-Lade-Latenz
        # (~30-60 s) trifft nur, wenn alle Cloud-Backends gleichzeitig
        # ausfallen – ein seltener Pfad, der die ständige Speicherlast
        # nicht rechtfertigt.

        self._boot_complete.set()
        backends = [b.name for b in self.registry.list_enabled()]
        log.info("MultiLLMRouter ready. Backends: %s", backends)

    async def _preload_local(self):
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self._local._load)
            self._local_loaded = True
            log.info("Local fallback model loaded.")
        except Exception as e:
            log.warning("Local model preload failed: %s", e)

    # ── Instance factory ──────────────────────────────────────────

    def _get_instance(self, cfg: BackendConfig) -> LLMBackend:
        """Get or create a backend instance. Invalidates cache if registry changed."""
        # Wenn Backend nicht mehr in Registry (gelöscht) → Cache bereinigen, kein rekursiver Aufruf
        if cfg.name not in self.registry._backends:
            self._instances.pop(cfg.name, None)
            # Kein rekursiver Aufruf – cfg ist veraltet, Caller muss neues cfg holen
            raise ValueError(f"Backend '{cfg.name}' ist nicht mehr in der Registry")
        if cfg.name in self._instances:
            # Prüfen ob Config noch aktuell ist (Priorität/Model könnte sich geändert haben)
            cached_cfg = self.registry._backends.get(cfg.name)
            if cached_cfg and (cached_cfg.model != cfg.model or cached_cfg.priority != cfg.priority):
                log.info("Backend '%s' config changed – invalidating cache", cfg.name)
                del self._instances[cfg.name]
            else:
                return self._instances[cfg.name]

        # Resolve API key: use backend-specific or fall back to global
        api_key = cfg.api_key or self.global_cfg.llm.api_key
        base_url = cfg.base_url

        kw = dict(
            api_key=api_key,
            model=cfg.model,
            base_url=base_url,
            temperature=cfg.temperature,
            max_tokens=cfg.max_tokens,
            timeout=cfg.timeout,
        )

        if cfg.provider == "anthropic":
            instance = AnthropicBackend(**kw)
        elif cfg.provider in ("openai", "ollama"):
            # Ollama is OpenAI-compatible
            if cfg.provider == "ollama" and not base_url:
                kw["base_url"] = "http://localhost:11434/v1"
                kw["api_key"] = kw["api_key"] or "ollama"
            # Ollama auf Pi 5 (CPU-only) braucht bei 3B Modellen 2-4 Minuten
            # → Timeout großzügig auf 300s setzen
            if cfg.provider == "ollama":
                kw["timeout"] = max(kw.get("timeout", 60), 300)
            instance = OpenAIBackend(**kw)
        elif cfg.provider == "local":
            instance = self._local
        else:
            raise ValueError(f"Unknown provider: {cfg.provider}")

        self._instances[cfg.name] = instance
        return instance

    def _get_fastest_instance(self) -> LLMBackend | None:
        """Return the highest-priority enabled backend for quick classification calls."""
        backends = self.registry.list_enabled()
        if not backends:
            return None
        return self._get_instance(backends[0])

    # ── Routing logic ─────────────────────────────────────────────

    def _check_override(
        self, messages: list[Message]
    ) -> tuple[str | None, list[Message]]:
        """
        Check if the last user message starts with @backend-name.
        Returns (backend_name_or_None, messages_without_prefix).
        """
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].role == "user":
                m = OVERRIDE_RE.match(messages[i].content)
                if m:
                    name, rest = m.group(1), m.group(2)
                    new_messages = list(messages)
                    new_messages[i] = Message(
                        role="user",
                        content=rest,
                        tool_call_id=messages[i].tool_call_id,
                        tool_name=messages[i].tool_name,
                    )
                    return name, new_messages
                break
        return None, messages

    async def _select_backend(
        self, messages: list[Message]
    ) -> tuple[BackendConfig, ClassificationResult]:
        """Select the best backend for the given messages."""
        user_text = _last_user_text(messages)

        # Classify the task
        t_classify = time.time()
        classification = await self._classifier.classify(user_text)
        classify_ms = int((time.time() - t_classify) * 1000)
        log.info(
            f"Task classified as {classification.tags} "
            f"(confidence={classification.confidence:.2f}, method={classification.method})"
        )

        # Telemetry: classify-Phase (Obs.3)
        try:
            from piclaw.metrics import record_routing_event
            record_routing_event(
                "classify",
                reason=classification.method,
                latency_ms=classify_ms,
                classifier_tag=",".join(classification.tags),
                classifier_conf=float(classification.confidence),
            )
        except Exception:
            pass  # Telemetrie darf nie crashen

        # Find matching backends
        #
        # Sonderfall method="default": der Classifier hat GAR NICHTS erkannt und
        # liefert das Platzhalter-Tag ["general"]. Das ist kein Capability-
        # Signal – würde man danach per Tag-Overlap suchen, gewinnt immer ein
        # zufällig "general"-getaggtes Backend, während höher priorisierte
        # Backends ohne "general"-Tag nie drankommen. Bei echtem Nicht-Wissen
        # ist die konfigurierte Priorität die bessere Entscheidungsgrundlage.
        if classification.method == "default":
            candidates = self.registry.list_enabled()
            log.debug(
                "Classifier had no signal (method=default) – "
                "selecting by priority instead of tag overlap"
            )
        else:
            candidates = self.registry.find_by_tags(classification.tags, min_overlap=1)

        # ── Thermal routing: if Pi is hot, deprioritise local backends ──────
        # Graduierte Stufen statt boolean hard cut:
        #   COOL  – kein Eingriff, freie Wahl
        #   WARM  – cloud bevorzugen, local bleibt ein gleichberechtigter Kandidat
        #   HOT   – cloud_pref True → cloud nach vorn sortiert, local nach hinten
        #   CRIT  – local_ok False → local rausfiltern (sofern cloud verfügbar)
        try:
            from piclaw.hardware.thermal import (
                local_inference_allowed,
                get_thermal_state,
                ThermalState,
            )

            _thermal_ok = local_inference_allowed()
            _thermal_state = get_thermal_state()
            if not _thermal_ok and _thermal_state:
                log.info(
                    "Thermal routing: local disabled "
                    f"({_thermal_state.temp_c:.1f}°C), forcing cloud backends"
                )
                cloud_candidates = [b for b in candidates if b.provider != "local"]
                if cloud_candidates:
                    candidates = cloud_candidates
            elif _thermal_state and _thermal_state.cloud_pref:
                # HOT: cloud first, local last
                log.debug(
                    f"Thermal routing: {_thermal_state.temp_c:.1f}°C "
                    "– preferring cloud backends"
                )
                candidates = sorted(
                    candidates, key=lambda b: (b.provider == "local", -b.priority)
                )
            elif (
                _thermal_state
                and _thermal_state.state == ThermalState.WARM
            ):
                # WARM: leichter Cloud-Bias, aber local bleibt im Pool.
                # Stable sort: cloud kommt vor local bei gleicher Priorität.
                log.debug(
                    f"Thermal routing: {_thermal_state.temp_c:.1f}°C "
                    "(WARM) – slight cloud bias"
                )
                candidates = sorted(
                    candidates, key=lambda b: (b.provider == "local", -b.priority)
                )
        except Exception as _e:
            log.warning(
                "thermal routing check failed: %s", _e
            )  # thermal module not available – proceed normally
        # ────────────────────────────────────────────────────────────────────

        # Filter out degraded backends (unless they're all degraded)
        available = [
            b
            for b in candidates
            if not self._health.get(b.name, BackendHealth(b.name)).is_degraded
        ]
        if not available:
            available = candidates  # try degraded ones as last resort before local

        # Pick first available
        if available:
            return available[0], classification

        # No match: use highest-priority general backend
        general = self.registry.find_by_tags(["general"])
        if general:
            return general[0], classification

        # Absolute fallback: first enabled backend
        all_enabled = self.registry.list_enabled()
        if all_enabled:
            return all_enabled[0], classification

        # Kein Backend in Registry → lokales Modell nur wenn explizit konfiguriert
        if self.global_cfg and self.global_cfg.llm.backend == "local":
            if self._local.model_path.exists():
                log.warning("Keine Backends konfiguriert – nutze lokales Modell direkt")
                local_cfg = BackendConfig(
                    name="local-fallback",
                    provider="local",
                    model=str(self._local.model_path),
                    api_key="",
                    tags=["general"],
                    priority=1,
                )
                return local_cfg, classification

        raise RuntimeError("No LLM backends configured or available.")

    # ── LLMBackend interface ──────────────────────────────────────

    async def chat(
        self,
        messages: list[Message],
        tools: list[ToolDefinition] | None = None,
        stream: bool = False,
    ) -> LLMResponse:
        await self._boot_complete.wait()

        # Check for explicit @backend override
        override_name, messages = self._check_override(messages)

        if override_name:
            cfg = self.registry.get(override_name)
            if not cfg:
                # Try partial match
                matches = [
                    b
                    for b in self.registry.list_enabled()
                    if override_name.lower() in b.name.lower()
                ]
                cfg = matches[0] if matches else None
            if not cfg:
                return LLMResponse(
                    content=f"❌ Unknown backend: '{override_name}'. "
                    f"Available: {[b.name for b in self.registry.list_enabled()]}",
                    tool_calls=[],
                    finish_reason="error",
                )
            classification = ClassificationResult(
                tags=cfg.tags, confidence=1.0, method="override"
            )
        else:
            cfg, classification = await self._select_backend(messages)

        # Add routing note to system context (debug mode)
        messages = self._inject_routing_note(messages, cfg, classification)

        # Tool-Set auf den erkannten Intent eindampfen. Muss VOR
        # _call_with_fallback passieren, damit auch estimate_prompt_tokens()
        # und der max_input_tokens-Skip mit der reduzierten Größe rechnen.
        tools = filter_tools(tools, classification.tags, _last_user_text(messages))

        # Try selected backend, fall back on failure
        return await self._call_with_fallback(cfg, messages, tools, classification)

    async def _call_with_fallback(
        self,
        primary: BackendConfig,
        messages: list[Message],
        tools,
        classification: ClassificationResult,
        tried: set | None = None,
    ) -> LLMResponse:
        """Try primary backend, then iterate through fallbacks – no recursion."""
        if tried is None:
            tried = set()

        # Build ordered candidate list:
        #   1. primary backend (tag-matched, highest priority)
        #   2. other tag-matched candidates
        #   3. all remaining enabled API backends (so e.g. HA failover reaches general backends)
        # Wave 3.2: extra_api wird auch nach is_degraded gefiltert. Vorher
        # konnte ein 429-gesperrtes Backend in der Fallback-Kette landen,
        # dort zwar via rate_limited-Skip oben übersprungen werden, aber
        # jeder Skip schickte ohnehin eine sinnlose Health-Probe-Anfrage.
        candidates_by_tag = self.registry.find_by_tags(classification.tags)
        tag_names = {b.name for b in candidates_by_tag}
        extra_api = [
            b
            for b in self.registry.list_enabled()
            if b.provider != "local"
            and b.name != primary.name
            and b.name not in tag_names
            and not self._health.get(b.name, BackendHealth(b.name)).is_degraded
        ]
        ordered = (
            [primary]
            + [b for b in candidates_by_tag if b.name != primary.name]
            + extra_api
        )

        # Telemetry: select-Phase (Obs.3) — welche Reihenfolge wurde gewählt?
        try:
            from piclaw.metrics import record_routing_event
            record_routing_event(
                "select",
                backend=primary.name,
                reason="primary",
                attempted=[c.name for c in ordered],
                classifier_tag=",".join(classification.tags),
                classifier_conf=float(classification.confidence),
            )
        except Exception:
            pass

        last_exc: Exception | None = None
        attempt_names: list[str] = []
        # (Wartezeit, Backend, Request) für Backends mit kurzem Minutenlimit
        waiting: list[tuple[float, BackendConfig, tuple]] = []
        _prompt_tokens = estimate_prompt_tokens(messages, tools)
        for cfg in ordered:
            if cfg.name in tried:
                continue
            # Skip rate-limited backends
            _monitor_health = self._get_monitor_health(cfg.name)
            if _monitor_health and _monitor_health.get("rate_limited"):
                log.debug("Skipping rate-limited backend '%s'", cfg.name)
                tried.add(cfg.name)
                continue

            # Bekanntes Budget: Request passend machen, statt das Backend zu
            # überspringen – sonst bliebe oft nur das lokale Modell.
            _budget = getattr(cfg, "max_input_tokens", 0)
            request = (messages, tools, cfg.max_tokens)
            if _budget:
                fitted = fit_request(*request, _budget)
                if fitted is None:
                    log.info(
                        "Skipping '%s': Prompt ~%d Tokens passt nicht in Budget %d",
                        cfg.name, _prompt_tokens, _budget,
                    )
                    tried.add(cfg.name)
                    continue
                request = fitted

            tried.add(cfg.name)
            attempt_names.append(cfg.name)
            t_start = time.time()
            try:
                instance = self._get_instance(cfg)
            except ValueError as e:
                log.warning("Backend '%s' not available: %s", cfg.name, e)
                last_exc = e
                continue

            try:
                resp = await self._chat_within_budget(instance, cfg, request)
                latency_ms = int((time.time() - t_start) * 1000)
                self._health.setdefault(cfg.name, BackendHealth(cfg.name)).record_success(
                    latency_ms
                )
                log.info("Response from '%s' (%sms)", cfg.name, latency_ms)
                self._report_to_monitor("success", cfg.name)
                # Telemetry: erfolgreicher call + final
                try:
                    from piclaw.metrics import record_routing_event
                    record_routing_event(
                        "call",
                        backend=cfg.name,
                        reason="success",
                        latency_ms=latency_ms,
                    )
                    record_routing_event(
                        "final",
                        backend=cfg.name,
                        reason=(
                            "primary" if cfg.name == primary.name
                            else "fallback"
                        ),
                        attempted=attempt_names,
                        latency_ms=latency_ms,
                    )
                except Exception:
                    pass
                return resp
            except Exception as e:
                latency_ms = int((time.time() - t_start) * 1000)
                self._health.setdefault(cfg.name, BackendHealth(cfg.name)).record_failure()
                log.warning("Backend '%s' failed: %s", cfg.name, e)
                self._report_to_monitor("error", cfg.name, self._extract_error_code(e), str(e))
                last_exc = e
                if self._extract_error_code(e) == 429:
                    wait = parse_retry_after(str(e))
                    if wait is not None and wait <= _MAX_RATE_LIMIT_WAIT_S:
                        waiting.append((wait, cfg, request))
                # Telemetry: gescheiterter call
                try:
                    from piclaw.metrics import record_routing_event
                    record_routing_event(
                        "call",
                        backend=cfg.name,
                        reason="error",
                        latency_ms=latency_ms,
                        extra={"err": str(e)[:200],
                               "code": self._extract_error_code(e)},
                    )
                except Exception:
                    pass

        if waiting:
            wait, cfg, request = min(waiting, key=lambda w: w[0])
            log.info("Minutenlimit erreicht – warte %.0fs auf '%s'", wait + 1, cfg.name)
            await asyncio.sleep(wait + 1)
            t_start = time.time()
            try:
                resp = await self._chat_within_budget(
                    self._get_instance(cfg), cfg, request
                )
                latency_ms = int((time.time() - t_start) * 1000)
                self._health.setdefault(
                    cfg.name, BackendHealth(cfg.name)
                ).record_success(latency_ms)
                self._report_to_monitor("success", cfg.name)
                log.info("Response from '%s' (%sms)", cfg.name, latency_ms)
                return resp
            except Exception as e:
                log.warning("Backend '%s' failed after waiting: %s", cfg.name, e)
                last_exc = e

        # All API backends exhausted → local fallback
        if primary.provider != "local":
            log.warning("All API backends failed, using local model.")
            try:
                from piclaw.metrics import record_routing_event
                record_routing_event(
                    "final",
                    backend="local",
                    reason="local-fallback-all-api-failed",
                    attempted=attempt_names,
                )
            except Exception:
                pass
            fitted = fit_request(messages, tools, 1024, _LOCAL_BUDGET)
            if fitted:
                messages, tools, _ = fitted
            return await self._local.chat(messages, tools=tools)

        if last_exc:
            raise last_exc
        raise RuntimeError("No LLM backends available.")

    async def _chat_within_budget(
        self, instance: LLMBackend, cfg: BackendConfig, request: tuple
    ) -> LLMResponse:
        """Ruft das Backend auf und verkleinert den Request bei HTTP 413.

        Die Meldung nennt Limit und gezählte Größe. Daraus lässt sich ableiten,
        wie weit unsere Schätzung danebenliegt; ein zweiter Versuch genügt so
        fast immer.
        """
        for attempt in range(3):
            messages, tools, max_tokens = request
            target = instance
            if max_tokens != cfg.max_tokens:
                # Kopie: parallele Requests teilen sich die Instanz
                target = copy.copy(instance)
                target.max_tokens = max_tokens
            try:
                return await target.chat(messages, tools=tools)
            except Exception as e:
                sizes = parse_too_large(str(e))
                if attempt == 2 or not sizes or self._extract_error_code(e) != 413:
                    raise
                limit, requested = sizes
                estimated = estimate_prompt_tokens(messages, tools) + max_tokens
                budget = int(limit * min(1.0, estimated / max(requested, 1)) * 0.95)
                smaller = fit_request(messages, tools, max_tokens, budget)
                if smaller is None or smaller == request:
                    raise
                log.info(
                    "'%s': Request zu groß (%d > %d) – verkleinert, neuer Versuch",
                    cfg.name, requested, limit,
                )
                request = smaller
                self._report_to_monitor("error", cfg.name, 413, str(e))
                # Der Monitor läuft nur im Daemon. Im API-Prozess muss der
                # Router das Limit selbst speichern, sonst kostet jede Anfrage
                # wieder einen abgelehnten Versuch.
                known = self.registry.get(cfg.name)
                if known and known.max_input_tokens != limit:
                    self.registry.update(cfg.name, max_input_tokens=limit)
        raise AssertionError("unreachable")

    def _extract_error_code(self, error: Exception) -> int:
        """Extrahiert HTTP Status-Code aus Exception."""
        err_str = str(error)
        # Status aus "… API error 413: …" zuerst: Zahlen im Meldungstext
        # ("Requested 9429") sind keine Statuscodes.
        m = _RE_HTTP_STATUS.search(err_str)
        if m and int(m.group(1)) in (404, 410, 413, 429, 503):
            return int(m.group(1))
        if "429" in err_str:
            return 429
        # 413 muss VOR dem generischen 500-Fallback erkannt werden, sonst
        # zählt ein "Request too large" als Ausfall und der Health-Monitor
        # deaktiviert nach drei Versuchen ein völlig gesundes Backend.
        if "413" in err_str:
            return 413
        if "404" in err_str:
            return 404
        # 410 "Gone" = Modell ausgemustert (NVIDIA NIM End-of-Life). Muss
        # eigenstaendig durchgereicht werden, damit der Health-Monitor den
        # Auto-Repair anwirft statt das Backend als 500er stillzulegen.
        if "410" in err_str:
            return 410
        # 503 = Provider ausgelastet, kein Ausfall des Backends.
        if "503" in err_str:
            return 503
        if "401" in err_str or "403" in err_str:
            return 401
        if "timeout" in err_str.lower():
            return 408
        return 500

    def _report_to_monitor(self, event: str, backend_name: str,
                           error_code: int = 0, error_msg: str = ""):
        """Meldet Ereignisse an den Health Monitor (wenn vorhanden)."""
        try:
            from piclaw.llm.health_monitor import get_monitor
            monitor = get_monitor()
            if monitor:
                if event == "success":
                    monitor.report_success(backend_name)
                elif event == "error":
                    monitor.report_error(backend_name, error_code, error_msg)
        except Exception as _e:
            log.warning("Health monitor report for '%s' (event=%s) failed: %s",
                        backend_name, event, _e)

    def _get_monitor_health(self, backend_name: str) -> dict | None:
        """Fragt den Health Monitor nach dem Status eines Backends."""
        try:
            from piclaw.llm.health_monitor import get_monitor
            monitor = get_monitor()
            if monitor:
                status = monitor.status_dict()
                return status.get(backend_name)
        except Exception as _e:
            log.warning("_get_monitor_health for '%s' failed: %s", backend_name, _e)
        return None

    async def stream_chat(
        self,
        messages: list[Message],
        tools: list[ToolDefinition] | None = None,
    ) -> AsyncIterator[str]:
        await self._boot_complete.wait()
        override_name, messages = self._check_override(messages)

        if override_name:
            cfg = self.registry.get(override_name)
            if not cfg:
                yield f"❌ Unknown backend: '{override_name}'"
                return
            classification = ClassificationResult(
                tags=cfg.tags, confidence=1.0, method="override"
            )
        else:
            cfg, classification = await self._select_backend(messages)

        messages = self._inject_routing_note(messages, cfg, classification)
        instance = self._get_instance(cfg)

        # Wave 3.1: Partial-Response-Buffer. Wir sammeln die Tokens, während
        # wir sie an den Consumer durchleiten, damit wir bei einem Mid-Stream-
        # Crash dem nächsten Backend den begonnenen Text als Assistant-Kontext
        # mitgeben können ("hier hat das vorherige Modell aufgehört, bitte
        # naht-los weiter"). Speicher-Overhead ist begrenzt (typische Antwort
        # <10KB), CPU-Overhead ist eine String-Concat pro Token.
        tokens_yielded = 0
        partial_buf: list[str] = []
        try:
            it = instance.stream_chat(messages, tools=tools)
            while True:
                try:
                    token = await anext(it)
                except StopAsyncIteration:
                    break
                tokens_yielded += 1
                partial_buf.append(token)
                yield token
        except Exception as e:
            log.warning(
                "Stream from '%s' failed after %d tokens: %r",
                cfg.name,
                tokens_yielded,
                e,
            )

            if cfg.provider == "local" or cfg.name == "local-fallback":
                # Local-only setup: kein API-Fallback möglich, nur Fehler-Info.
                if tokens_yielded == 0:
                    yield f"\n\n❌ LLM Fehler: {str(e)}"
                return

            # Fallback-Kandidaten zusammenstellen (degraded rausfiltern – Wave 3.2)
            tried_names = {cfg.name}
            api_candidates = [
                b for b in self.registry.list_enabled()
                if b.name not in tried_names
                and b.provider != "local"
                and not self._health.get(b.name, BackendHealth(b.name)).is_degraded
            ]

            # Mid-stream: User sieht bereits Teil-Antwort, also visible notice
            # + Continuation-Prompt für den nächsten Backend.
            if tokens_yielded > 0:
                partial = "".join(partial_buf)
                yield "\n\n⚠️ Verbindung zum Backend abgebrochen – Fortsetzung…\n\n"
                continue_messages = list(messages) + [
                    Message(role="assistant", content=partial),
                    Message(
                        role="user",
                        content="[automated] Deine Antwort wurde durch einen "
                                "Verbindungsfehler abgeschnitten. Bitte fahre "
                                "nahtlos fort, wo du aufgehört hast – ohne "
                                "Wiederholung des bisherigen Texts.",
                    ),
                ]
            else:
                # Pre-stream: kein User-sichtbarer Output, normaler Fallback
                continue_messages = messages
                log.warning("Switching to fallback after pre-stream failure")

            for next_api in api_candidates:
                tried_names.add(next_api.name)
                log.info(
                    "Streaming fallback (%s): trying '%s'",
                    "continuation" if tokens_yielded > 0 else "fresh",
                    next_api.name,
                )
                try:
                    instance2 = self._get_instance(next_api)
                    async for token in instance2.stream_chat(continue_messages, tools=tools):
                        yield token
                    return
                except Exception as _e2:
                    log.warning("Streaming fallback '%s' failed: %r", next_api.name, _e2)

            # Alle API-Backends erschöpft → lokales Modell als letzter Ausweg
            yield "\n\n⚠️ Cloud-APIs nicht erreichbar – lokales Modell übernimmt…\n\n"
            try:
                async for token in self._local.stream_chat(continue_messages):
                    yield token
            except Exception as _le:
                log.error("Local fallback stream failed: %r", _le)
                yield (f"\n\n❌ Lokales Modell nicht verfügbar: {str(_le)}\n"
                       "Bitte herunterladen: piclaw model download")

    async def health_check(self) -> bool:
        # Für lokales Backend: Datei vorhanden?
        if self.global_cfg and self.global_cfg.llm.backend == "local":
            return self._local.model_path.exists()
        # Für Ollama: Service erreichbar?
        if self.global_cfg and self.global_cfg.llm.backend == "ollama":
            try:
                import aiohttp
                base = (self.global_cfg.llm.base_url or "http://localhost:11434").rstrip("/")
                async with aiohttp.ClientSession() as s:
                    async with s.get(f"{base}/api/tags", timeout=aiohttp.ClientTimeout(total=3)) as r:
                        return r.status == 200
            except Exception:
                return False
        return bool(self.registry.list_enabled()) or self._local_loaded

    # ── Helper ────────────────────────────────────────────────────

    def _inject_routing_note(
        self,
        messages: list[Message],
        cfg: BackendConfig,
        classification: ClassificationResult,
    ) -> list[Message]:
        """Routing-Notiz in den System-Prompt injizieren (nur bei mehreren Backends)."""
        if len(self.registry.list_enabled()) <= 1:
            return messages  # kein Copy wenn nichts zu tun
        if not messages or messages[0].role != "system":
            return messages  # kein System-Prompt – nichts zu modifizieren
        note = (
            f"[Routing: backend={cfg.name}, "
            f"task={','.join(classification.tags)}, "
            f"method={classification.method}]"
        )
        # Nur ersten Message ersetzen – minimale Kopie statt list(messages)
        return [
            Message(role="system", content=messages[0].content + f"\n{note}")
        ] + messages[1:]

    # ── Status ────────────────────────────────────────────────────

    def get_status_dict(self) -> dict:
        backends = []
        for b in self.registry.list_all():
            h = self._health.get(b.name, BackendHealth(b.name))
            backends.append(
                {
                    "name": b.name,
                    "provider": b.provider,
                    "model": b.model,
                    "tags": b.tags,
                    "priority": b.priority,
                    "enabled": b.enabled,
                    "degraded": h.is_degraded,
                    "errors": h.total_errors,
                    "calls": h.total_calls,
                    "avg_ms": round(h.avg_latency_ms),
                }
            )
        return {
            "mode": "multi-llm",
            "backends": backends,
            "local_loaded": self._local_loaded,
            "all_tags": self.registry.all_tags(),
        }

    # ── SmartRouter compatibility (for Watchdog + existing code) ──

    def get_status(self):
        return self.get_status_dict()
