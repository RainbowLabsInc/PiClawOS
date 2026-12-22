"""Regressionstests für die Funde der Debugging-Session vom 22.12.2026."""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from piclaw import config, ipc
from piclaw.agent_context import get_current_user_id, user_scope
from piclaw.agents.runner import SubAgentRunner
from piclaw.agents.sa_registry import SubAgentDef, SubAgentRegistry
from piclaw.agents.sa_tools import build_handlers as build_sa_handlers
from piclaw.llm.api import AnthropicBackend, _as_tool_args, _extract_text_tool_calls
from piclaw.llm.base import LLMResponse, Message, ToolCall, ToolDefinition
from piclaw.messaging.hub import MessagingHub
from piclaw.proactive import ProactiveRunner, _looks_ok, _run_direct_check
from piclaw.routines import RoutineRegistry
from piclaw.routines import build_handlers as build_routine_handlers
from piclaw.tools.homeassistant import HAConfig, HAEntity, HomeAssistantClient
from piclaw.tools.reminders import ReminderRunner, ReminderStore
from piclaw.tools.reminders import build_handlers as build_reminder_handlers
from piclaw.users import User


@pytest.fixture
def sa_env(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "piclaw.agents.sa_registry.SA_REGISTRY_FILE", tmp_path / "subagents.json"
    )
    monkeypatch.setattr(ipc, "IPC_DIR", tmp_path / "ipc")
    monkeypatch.setattr(ipc, "POLL_INTERVAL", 0.01)


@pytest.fixture
def two_users(monkeypatch):
    users = {
        uid: User(id=uid, name=uid, telegram_chat_id=f"chat-{uid}", role=role,
                  web_token="t", created_at="")
        for uid, role in (("anna", "user"), ("ben", "user"), ("chef", "admin"))
    }
    monkeypatch.setattr("piclaw.users.find_by_id", users.get)
    return users


def _runner(llm=None, tool_defs=(), handlers=None):
    return SubAgentRunner(
        registry=SubAgentRegistry(), llm=llm, tool_defs=list(tool_defs),
        handlers=handlers or {}, notify=None, memory_log=None, report_to_main=None,
    )


def _sa(**kw):
    base = dict(name="Test", description="", mission="alt", tools=[],
                schedule="interval:3600", notify=False)
    return SubAgentDef(**{**base, **kw})


# ── Sub-Agent-Registry: zwei Prozesse ─────────────────────────────


def test_daemon_mark_run_keeps_change_from_api(sa_env):
    api = SubAgentRegistry()
    aid = api.add(_sa())
    daemon = SubAgentRegistry()
    api.update(aid, mission="neu", schedule="cron:0 8 * * *")

    daemon.mark_run(aid, "ok")

    fresh = SubAgentRegistry().get(aid)
    assert fresh.mission == "neu"
    assert fresh.schedule == "cron:0 8 * * *"
    assert fresh.last_status == "ok"


def test_reload_updates_the_object_the_loop_holds(sa_env):
    api = SubAgentRegistry()
    aid = api.add(_sa())
    daemon = SubAgentRegistry()
    held = daemon.get(aid)
    api.update(aid, mission="neu")
    assert daemon.reload_agent(aid) is held
    assert held.mission == "neu"


def test_registry_summary_returns_text(sa_env):
    reg = SubAgentRegistry()
    reg.add(_sa())
    assert "Test" in reg.summary()


async def test_reload_trigger_restarts_loop_with_new_schedule(sa_env):
    daemon = _runner()
    api = _runner()
    api.delegate_to_daemon = True
    aid = api.registry.add(_sa(schedule="cron:0 7 * * *"))
    daemon.registry.reload_agent(aid)
    await daemon.start_agent(aid)
    first = daemon._tasks[aid]
    poll = asyncio.create_task(ipc.poll_triggers(daemon))
    try:
        api.registry.update(aid, schedule="cron:0 9 * * *")
        await api.apply_update(api.registry.get(aid))
        await asyncio.sleep(0.1)
        assert daemon._active_schedules[aid] == "cron:0 9 * * *"
        assert daemon._tasks[aid] is not first

        api.registry.update(aid, enabled=False)
        await api.apply_update(api.registry.get(aid))
        await asyncio.sleep(0.1)
        assert aid not in daemon._tasks
    finally:
        poll.cancel()
        await daemon.stop_all()


async def test_stop_then_immediate_start(sa_env):
    r = _runner()
    aid = r.registry.add(_sa(schedule="cron:0 7 * * *"))
    await r.start_agent(aid)
    await r.stop_agent(aid)
    await r.start_agent(aid)
    await asyncio.sleep(0.05)  # Done-Callback des alten Tasks läuft jetzt
    assert aid in r._tasks and not r._tasks[aid].done()
    await r.stop_all()


async def test_sub_agent_loop_sends_tool_calls_and_runs_as_owner(sa_env):
    seen = {}

    async def tool(**_):
        seen["user"] = get_current_user_id()
        return "42"

    llm = MagicMock()
    call = ToolCall(id="c1", name="probe", arguments={})
    llm.chat = AsyncMock(side_effect=[
        LLMResponse(content="", tool_calls=[call], finish_reason="tool_calls"),
        LLMResponse(content="fertig", tool_calls=[], finish_reason="stop"),
    ])
    r = _runner(llm, [ToolDefinition("probe", "", {"type": "object"})], {"probe": tool})
    await r._scoped_agentic_loop(_sa(tools=["probe"], owner_id="anna"))
    assert seen["user"] == "anna"
    history = llm.chat.await_args_list[1].args[0]
    assert any(m.role == "assistant" and m.tool_calls == [call] for m in history)


async def test_agent_tools_respect_ownership(sa_env, two_users):
    r = _runner()
    r.registry.add(_sa(name="AnnasAgent", owner_id="anna"))
    r.registry.add(_sa(name="SystemAgent"))
    h = build_sa_handlers(r.registry, r)
    with user_scope("ben"):
        assert "nicht gefunden" in await h["agent_update"](name="AnnasAgent", mission="x")
        assert "Admin" in await h["agent_update"](name="SystemAgent", mission="x")
    with user_scope("anna"):
        assert "Nicht änderbar" in await h["agent_update"](name="AnnasAgent", privileged=True)
        assert "aktualisiert" in await h["agent_update"](name="AnnasAgent", mission="x")
    with user_scope("chef"):
        assert "aktualisiert" in await h["agent_update"](name="SystemAgent", mission="x")
    assert r.registry.get("AnnasAgent").privileged is False


# ── LLM-Backends ──────────────────────────────────────────────────


def _anthropic():
    return AnthropicBackend("k", "m", 0.7, 100, 5)


def test_anthropic_history_has_tool_use_and_grouped_results():
    calls = [ToolCall("a", "x", {"p": 1}), ToolCall("b", "y", None)]
    _, conv = _anthropic()._split([
        Message(role="user", content="hi"),
        Message(role="assistant", content="", tool_calls=calls),
        Message(role="tool", content="1", tool_call_id="a"),
        Message(role="tool", content="2", tool_call_id="b"),
        Message(role="assistant", content=""),
        Message(role="user", content="weiter"),
    ])
    assert [m["role"] for m in conv] == ["user", "assistant", "user", "user"]
    assert [b["type"] for b in conv[1]["content"]] == ["tool_use", "tool_use"]
    assert conv[1]["content"][1]["input"] == {}
    assert [b["tool_use_id"] for b in conv[2]["content"]] == ["a", "b"]


class _Resp:
    def __init__(self, status, body):
        self.status, self._body = status, body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def text(self):
        return str(self._body)

    async def json(self):
        return self._body


async def test_anthropic_retries_without_temperature():
    sent = []
    replies = [_Resp(400, "`temperature` is deprecated for this model"),
               _Resp(200, {"content": []}), _Resp(200, {"content": []})]

    def post(url, headers, json):
        sent.append("temperature" in json)
        return replies.pop(0)

    b = _anthropic()
    await b._post(SimpleNamespace(post=post), {"temperature": 1})
    await b._post(SimpleNamespace(post=post), {"temperature": 1})
    assert sent == [True, False, False]


async def test_anthropic_other_errors_are_raised():
    s = SimpleNamespace(post=lambda *a, **k: _Resp(401, "bad key"))
    with pytest.raises(RuntimeError, match="401"):
        await _anthropic()._post(s, {"temperature": 1})


@pytest.mark.parametrize("raw", [None, "null", "", "[1]", [1], "kaputt"])
def test_tool_args_are_always_a_dict(raw):
    assert _as_tool_args(raw) == {}


def test_text_tool_call_with_null_args():
    tools = [ToolDefinition("t", "", {})]
    calls = _extract_text_tool_calls('{"name": "t", "parameters": null}', tools)
    assert calls[0].arguments == {}


# ── Haupt-Agent ───────────────────────────────────────────────────


@pytest.fixture
def agent(sa_env):
    from piclaw.agent import Agent

    return Agent(config.PiClawConfig())


async def test_web_chat_runs_more_than_one_tool(agent):
    step = {"n": 0}

    async def chat(messages, tools=None):
        step["n"] += 1
        calls = [ToolCall(f"c{step['n']}", "probe", {})] if step["n"] <= 2 else []
        return LLMResponse(content="" if calls else "fertig", tool_calls=calls,
                           finish_reason="stop")

    agent.llm = MagicMock(chat=chat)
    agent.memory = MagicMock(enrich=AsyncMock(side_effect=lambda m: m), after_turn=AsyncMock())
    agent._handlers["probe"] = AsyncMock(return_value="ok")
    reply = await agent._run_internal("rechne bitte etwas aus", on_token=AsyncMock())
    assert reply == "fertig"
    assert agent._handlers["probe"].await_count == 2


async def test_worker_survives_cancelled_request(agent):
    started = asyncio.Event()

    async def slow(text, history, on_token):
        if text == "erste":
            started.set()
            await asyncio.sleep(0.05)
        return text

    agent._run_internal = slow
    worker = asyncio.create_task(agent._worker_loop())
    first = asyncio.create_task(agent.run("erste"))
    await started.wait()
    first.cancel()
    assert await asyncio.wait_for(agent.run("zweite"), 2) == "zweite"
    worker.cancel()


async def test_notify_is_late_bound(agent, monkeypatch):
    sent = []
    agent._telegram_send = sent.append
    alert = SimpleNamespace(id="1", severity="info", category="x", message="m", detail="")
    import piclaw.agents.orchestration as orch
    monkeypatch.setattr(orch, "get_unsent_alerts", lambda: [alert])
    monkeypatch.setattr(orch, "get_unsent_reports", lambda: [])
    monkeypatch.setattr(orch, "mark_alert_sent", lambda _id: None)
    assert "Forwarded 1" in await agent._handlers["watchdog_forward"]()
    assert len(sent) == 1


def test_late_tools_retry_until_runner_exists(agent, monkeypatch, tmp_path):
    from piclaw import proactive

    monkeypatch.setattr(proactive, "_runner", None)
    agent._register_late_tools()
    assert "routine_list" not in agent._handlers
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(proactive, "_runner", None)
    proactive.create_runner(agent.cfg, None, agent.llm, agent)
    agent._register_late_tools()
    agent._register_late_tools()
    assert "routine_list" in agent._handlers
    assert sum(t.name == "routine_list" for t in agent._tool_defs) == 1


def test_intent_parsing(agent):
    mp = agent._detect_marketplace_intent
    assert mp("suche fahrrad auf ebay in berlin bis 50 km")["max_price"] is None
    assert mp("suche fahrrad auf ebay bis 80 euro")["max_price"] == 80
    mon = agent._detect_monitor_intent("überwache ebay nach raspberry pi 5")
    assert mon["platforms"] == ["ebay"]
    assert agent._detect_cron_agent_intent(
        "erstelle einen agenten der täglich um 25:99 uhr die temperatur meldet") is None


def test_prompt_names_an_existing_tool(agent):
    from piclaw.agent import BASE_CAPABILITIES

    assert "shell_exec" not in BASE_CAPABILITIES
    assert "shell" in agent._handlers


# ── Konfiguration ─────────────────────────────────────────────────


def test_config_migrates_allowlist_and_keeps_sections(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", path)
    path.write_text(
        '[shell]\nallowlist = ["ls", "d", "powerof"]\n'
        "[proactive]\ntemp_warn_c = 70\n"
        "[hardware]\nfan_enabled = true\nfan_pin = 18\n"
        '[eigenes]\nwert = "bleibt"\n'
    )
    cfg = config.load()
    assert cfg.shell.allowlist == ["ls", "df", "poweroff"]
    assert cfg.proactive.temp_warn_c == 70
    config.save(cfg)
    again = config.load()
    assert (again.hardware.fan_enabled, again.hardware.fan_pin) == (True, 18)
    assert "bleibt" in path.read_text()


# ── Routinen / Proaktiv ───────────────────────────────────────────


@pytest.fixture
def proactive_runner(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    hub = MagicMock(send_all=AsyncMock(), send_to=AsyncMock(),
                    send_to_user=AsyncMock(return_value=True))
    agent = MagicMock(spec=["run"])
    agent.run = AsyncMock(return_value="Antwort")
    return ProactiveRunner(config.PiClawConfig(), hub, None, agent)


async def test_agent_prompt_routine_reaches_owner(proactive_runner):
    r = proactive_runner.registry.create_custom(
        "x", "0 7 * * *", "agent_prompt", {"prompt": "p"}, owner_id="anna")
    assert await proactive_runner.execute_routine(r) == "Antwort"
    proactive_runner.agent.run.assert_awaited_once_with("p", user_id="anna")
    proactive_runner.hub.send_to_user.assert_awaited_once_with("anna", "Antwort")
    proactive_runner.hub.send_all.assert_not_awaited()


@pytest.mark.parametrize("text,ok", [
    ("Alles in Ordnung, keine Warnung.", True),
    ("Kein Problem gefunden", True),
    ("Es gibt ein Problem", False),
    ("Keine Fehler, aber die Disk ist voll", False),
])
def test_looks_ok(text, ok):
    assert _looks_ok(text) is ok


async def test_ha_state_check(monkeypatch):
    client = MagicMock(get_state=AsyncMock(return_value=HAEntity("lock.tuer", "locked", {})))
    monkeypatch.setattr("piclaw.tools.homeassistant.get_client", lambda: client)
    params = {"check_type": "ha_state", "entity_id": "lock.tuer", "expected_state": "locked"}
    assert await _run_direct_check(params, "r") == ""
    client.get_state.return_value = HAEntity("lock.tuer", "unlocked", {})
    assert "unlocked" in await _run_direct_check(params, "r")
    client.get_state.return_value = None
    assert await _run_direct_check(params, "r") == ""


async def test_routine_tools_validate_and_check_rights(proactive_runner, two_users):
    reg: RoutineRegistry = proactive_runner.registry
    h = build_routine_handlers(reg, proactive_runner)
    assert "Cron" in await h["routine_create"](name="a", cron="99 7 * * *", action="notify", message="m")
    assert "Unbekannte Aktion" in await h["routine_create"](name="a", cron="0 7 * * *", action="tanzen")
    await h["routine_create"](name="b", cron="0 7 * * *", action="ha_scene", scene_id="scene.x")
    assert reg.get("b").params == {"scene_id": "scene.x"}
    with user_scope("anna"):
        assert "Admin" in await h["routine_enable"](name="morning_briefing")
        await h["routine_create"](name="annas", cron="0 7 * * *", action="notify", message="m")
    with user_scope("ben"):
        assert "nicht gefunden" in await h["routine_run_now"](name="annas")
    with user_scope("chef"):
        assert "aktiviert" in await h["routine_enable"](name="morning_briefing")


# ── Reminder ──────────────────────────────────────────────────────


def _iso(**delta):
    return (datetime.now() + timedelta(**delta)).isoformat()


async def test_reminder_goes_to_its_owner_only(tmp_path):
    store = ReminderStore(tmp_path / "r.json")
    h = build_reminder_handlers(store)
    with user_scope("anna"):
        await h["reminder_create"](text="Milch", when=_iso(hours=1))
    with user_scope("ben"):
        assert "Keine offenen" in await h["reminder_list"]()
        assert "Kein Reminder" in await h["reminder_cancel"](id_or_text="Milch")
    hub = MagicMock(send_to_user=AsyncMock(return_value=True))
    await ReminderRunner(store, hub)._fire(store.all()[0])
    hub.send_to_user.assert_awaited_once_with("anna", "🔔 Reminder: Milch")
    assert store.all() == []


async def test_undelivered_reminder_is_retried(tmp_path):
    store = ReminderStore(tmp_path / "r.json")
    r = store.add("x", _iso(minutes=-1))
    hub = MagicMock(send_to=AsyncMock(return_value=False))
    runner = ReminderRunner(store, hub)
    await runner._fire(r)
    await runner._fire(r)  # Wartezeit läuft noch
    assert hub.send_to.await_count == 1
    assert len(store.all()) == 1
    old = store.add("alt", _iso(days=-2))
    await runner._fire(old)
    assert [i.text for i in store.all()] == ["x"]


async def test_recurring_reminder_fires_once_after_downtime(tmp_path):
    store = ReminderStore(tmp_path / "r.json")
    r = store.add("x", _iso(days=-3), recurrence="daily")
    store.mark_fired(r)
    assert datetime.fromisoformat(store.all()[0].due_at) > datetime.now()


async def test_reminder_accepts_timezone_and_rejects_bad_recurrence(tmp_path):
    store = ReminderStore(tmp_path / "r.json")
    h = build_reminder_handlers(store)
    when = (datetime.now().astimezone() + timedelta(hours=1)).isoformat()
    await h["reminder_create"](text="tz", when=when)
    assert datetime.fromisoformat(store.all()[0].due_at).tzinfo is None
    assert store.due_now() == []
    assert "Ungültige Wiederholung" in await h["reminder_create"](
        text="x", when=when, recurrence="ab und zu")


async def test_hub_reports_delivery():
    hub = MessagingHub()
    assert await hub.send_all("x") is False
    adapter = MagicMock(send=AsyncMock(return_value=False))
    adapter.name = "telegram"
    hub._adapters = [adapter]
    assert await hub.send_to("telegram", "x") is False
    adapter.send.return_value = None
    assert await hub.send_to("telegram", "x") is True


# ── Home Assistant ────────────────────────────────────────────────


async def test_ha_covers_use_cover_services():
    c = HomeAssistantClient(HAConfig(token="t"))
    c.call_service = AsyncMock(return_value=True)
    await c.turn_on("cover.rollo")
    await c.turn_off("cover.rollo")
    await c.turn_off("light.flur")
    assert [a.args[1] for a in c.call_service.await_args_list] == [
        "open_cover", "close_cover", "turn_off"]


async def test_emergency_off_uses_real_client_signature():
    from piclaw.tools import network_security

    c = HomeAssistantClient(HAConfig(token="t"))
    calls = []

    async def call_service(domain, service, entity_id=None, data=None):
        calls.append((domain, service, entity_id))
        return len(calls) == 1

    c.call_service = call_service
    off = network_security.build_handlers(ha_client=c)["emergency_network_off"]
    assert "✅" in await off(reason="r", confirm=True)
    assert calls == [("switch", "turn_off", "switch.modem")]
    assert "noch verbunden" in await off(reason="r", confirm=True)


async def test_daemon_passes_two_argument_ha_callback(monkeypatch):
    """HA ruft callback(channel, message) auf – der Daemon muss das annehmen."""
    from piclaw import daemon

    hub = MagicMock(send_all=AsyncMock())
    monkeypatch.setattr("piclaw.messaging.build_hub", lambda cfg: hub)

    async def fake_start(notify_callback=None):
        await notify_callback("all", "🔥 RAUCH")

    monkeypatch.setattr("piclaw.tools.homeassistant.start", fake_start)

    class _Stop(Exception):
        pass

    def no_agent(cfg):
        raise _Stop

    monkeypatch.setattr(daemon, "Agent", no_agent)
    with pytest.raises(_Stop):
        await daemon._daemon_main()
    hub.send_all.assert_awaited_once_with("🔥 RAUCH")


# ── Verschiedenes ─────────────────────────────────────────────────


async def test_sensor_add_matches_schema(tmp_path, monkeypatch):
    from piclaw.hardware import tools
    from piclaw.hardware.sensors import ALL_TYPES

    reg = MagicMock(get=MagicMock(return_value=None))
    monkeypatch.setattr(tools, "_get_registry", lambda: reg)
    out = await tools.HANDLERS["sensor_add"](name="s", type=list(ALL_TYPES)[0])
    assert "registered" in out


def test_camera_detection_ignores_modes(monkeypatch):
    from piclaw.hardware import camera

    out = ("Available cameras\n-----------------\n"
           "0 : imx708 [4608x2592 10-bit RGGB] (/base/soc/i2c0mux/imx708@1a)\n"
           "    Modes: 'SRGGB10_CSI2P' : 1536x864 [120.13 fps]\n")

    def run(cmd, **_):
        if cmd[0] == "rpicam-hello":
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        raise FileNotFoundError

    monkeypatch.setattr(camera.subprocess, "run", run)
    cams = camera.detect_cameras()
    assert [(c.index, c.resolution) for c in cams] == [(0, (4608, 2592))]


def test_fan_uses_configured_range():
    from piclaw.hardware.thermal import _calc_fan_duty

    assert _calc_fan_duty(55, 60, 80) == 0
    assert _calc_fan_duty(70, 60, 80) == 50
    assert _calc_fan_duty(80, 60, 80) == 100


async def test_updater_reports_pip_failure(tmp_path, monkeypatch):
    from pathlib import Path

    from piclaw.tools import updater

    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

    async def fake_run(cmd, timeout=120):
        if "git diff" in cmd:
            return 1, ""
        if "install -e" in cmd:
            return 1, "No matching distribution"
        return 0, "Fast-forward" if "git pull" in cmd else ""

    monkeypatch.setattr(updater, "_run", fake_run)
    out = await updater.system_update(target="piclaw", cfg=config.UpdaterConfig())
    assert "NICHT aktualisiert" in out and "No matching distribution" in out


# ── REST-API ──────────────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch, two_users):
    import contextlib

    from fastapi.testclient import TestClient

    import piclaw.api as api_mod
    from piclaw.auth import require_auth

    @contextlib.asynccontextmanager
    async def noop(app):
        yield

    monkeypatch.setattr(api_mod.app.router, "lifespan_context", noop)
    who = {"id": "ben"}
    api_mod.app.dependency_overrides[require_auth] = lambda: two_users[who["id"]]
    yield api_mod, TestClient(api_mod.app), who
    api_mod.app.dependency_overrides.clear()


def test_subagent_routes_check_ownership(client, sa_env, monkeypatch):
    api_mod, http, who = client
    r = _runner()
    r.delegate_to_daemon = True
    r.registry.add(_sa(name="AnnasAgent", owner_id="anna"))
    r.registry.add(_sa(name="Monitor_Netzwerk"))
    monkeypatch.setattr(api_mod, "_agent", SimpleNamespace(sa_runner=r, sa_registry=r.registry))
    assert http.post("/api/subagents/AnnasAgent/stop").status_code == 404
    assert http.post("/api/subagents/Monitor_Netzwerk/run").status_code == 403
    who["id"] = "anna"
    assert http.post("/api/subagents/AnnasAgent/stop").status_code == 200
    who["id"] = "chef"
    assert http.post("/api/subagents/Monitor_Netzwerk/stop").status_code == 403


def test_whatsapp_verify_reads_dotted_params(client, monkeypatch):
    api_mod, http, _ = client
    adapter = MagicMock(verify_webhook=AsyncMock(side_effect=lambda m, t, c: c))
    adapter.name = "whatsapp"
    monkeypatch.setattr(api_mod, "_hub", SimpleNamespace(_adapters=[adapter]))
    resp = http.get("/webhook/whatsapp", params={
        "hub.mode": "subscribe", "hub.verify_token": "v", "hub.challenge": "123"})
    assert resp.text == "123"
    adapter.verify_webhook.assert_awaited_once_with("subscribe", "v", "123")


def test_chat_raw_answers_without_tools(client, monkeypatch):
    api_mod, http, _ = client
    llm = MagicMock(chat=AsyncMock(return_value=LLMResponse("kurz", [], "stop")))
    monkeypatch.setattr(api_mod, "_agent", SimpleNamespace(llm=llm))
    assert http.post("/api/chat_raw", json={"prompt": "p"}).json() == {"reply": "kurz"}
    assert len(llm.chat.await_args.args) == 1
