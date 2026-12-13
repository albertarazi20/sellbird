"""Your offer and Your company, through the dashboard API, checked where they
land: the config file Sellbird reads (sellbird.local.yaml beside the tracked
template) and the proposal row in the database.

Every config read and write goes to a template copy in tmp_path; no model,
no network. Names and addresses are invented."""

import json

import httpx
import pytest

import sellbird.dashboard as dash
import sellbird.offer as offer_mod
from sellbird.brain import Brain
from tests.helpers.backend_api_outbound import (
    agent_client,
    point_config_at,
    read_yaml,
    template_copy,
)
from tests.helpers.db import execute, setting, snapshot

PROPOSED = "offer_proposed"


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """The tracked template, copied: the only config Sellbird finds."""
    folder = tmp_path / "checkout"
    folder.mkdir()
    return point_config_at(monkeypatch, template_copy(folder))


@pytest.fixture
def no_model(monkeypatch):
    """Brain.think answers from a list instead of running a CLI. Each call's
    prompt is kept."""
    calls: list[str] = []
    replies: list[str] = []

    async def think(self, prompt, *args, **kwargs):
        calls.append(prompt)
        return replies.pop(0) if replies else ""

    monkeypatch.setattr(Brain, "think", think)
    return {"calls": calls, "replies": replies}


def _propose(db, entry="A free roof check"):
    execute(
        db,
        "INSERT INTO settings (key, value) VALUES (?, ?)",
        (PROPOSED, json.dumps({"entry": entry, "why": "", "at": "2026-10-01T09:00:00+00:00"})),
    )


# ── POST /api/offer ──


def test_saving_the_offer_writes_the_local_file_and_leaves_the_template(
    env, env_client, config_file
):
    template = config_file.read_bytes()
    _propose(env["db"])
    r = env_client.post(
        "/api/offer",
        json={
            "entry": "  A free\n  roof   check  ",
            "ideas": ["A roof check", " ", "A gutter\nplan"],
        },
    )
    assert r.status_code == 200
    assert r.json() == {
        "success": True,
        "entry": "A free roof check",
        "message": "Saved. Every new first email ends with this offer.",
    }
    local = config_file.with_name("sellbird.local.yaml")
    assert config_file.read_bytes() == template  # the tracked template stays untrained
    saved = read_yaml(local)
    assert saved["product"]["offer"]["entry"] == "A free roof check"
    assert saved["product"]["offer"]["entry_ideas"] == ["A roof check", "A gutter plan"]
    assert saved["persona"] == read_yaml(config_file)["persona"]  # the whole config came along
    assert local.with_name("sellbird.local.yaml.bak").read_bytes() == template
    assert setting(env["db"], PROPOSED) is None  # the proposal it answered is gone
    assert env_client.get("/api/offer").json()["entry"] == "A free roof check"


def test_an_offer_is_one_line_of_at_most_300_characters(env, env_client, config_file):
    long_offer = "A free\nroof check " + "x" * 400
    assert env_client.post("/api/offer", json={"entry": long_offer}).json()["success"]
    entry = read_yaml(config_file.with_name("sellbird.local.yaml"))["product"]["offer"]["entry"]
    assert entry == ("A free roof check " + "x" * 400)[:300] and len(entry) == 300


def test_an_empty_offer_clears_it_in_the_local_file_only(env, env_client, config_file):
    local = config_file.with_name("sellbird.local.yaml")
    assert env_client.post("/api/offer", json={"entry": "A free roof check"}).json()["success"]
    before = local.read_bytes()
    template = config_file.read_bytes()
    r = env_client.post("/api/offer", json={"entry": "   "}).json()
    assert r == {
        "success": True,
        "entry": "",
        "message": "Saved. With no offer, first emails end with a question.",
    }
    assert read_yaml(local)["product"]["offer"]["entry"] == ""
    assert local.with_name("sellbird.local.yaml.bak").read_bytes() == before
    assert config_file.read_bytes() == template


def test_a_save_that_fails_keeps_the_proposal_and_the_file(env, env_client, config_file):
    local = config_file.with_name("sellbird.local.yaml")
    local.write_text("- not\n- a mapping\n", encoding="utf-8")
    _propose(env["db"])
    r = env_client.post("/api/offer", json={"entry": "A free roof check"})
    assert r.status_code == 500 and r.json()["success"] is False
    assert "sellbird.local.yaml" in r.json()["message"]
    assert local.read_text(encoding="utf-8") == "- not\n- a mapping\n"
    assert json.loads(setting(env["db"], PROPOSED))["entry"] == "A free roof check"


# ── POST and DELETE /api/offer/propose ──


def test_the_agent_proposes_an_offer_and_only_the_proposal_is_stored(
    env, env_client, config_file, tmp_path
):
    template = config_file.read_bytes()
    with agent_client(tmp_path / "data") as agent:
        r = agent.post(
            "/api/offer/propose",
            json={"entry": "  A free\nroof check ", "why": "x" * 900},
        )
        assert r.status_code == 200 and r.json()["ok"] is True
        first = json.loads(setting(env["db"], PROPOSED))
        assert first["entry"] == "A free roof check" and first["why"] == "x" * 500
        assert first["at"].startswith("20")
        assert agent.post("/api/offer/propose", json={"entry": "A gutter plan"}).json()["ok"]
    rows = env_client.get("/api/company").json()["offer"]["proposed"]
    assert rows["entry"] == "A gutter plan" and rows["why"] == ""  # replaced, one proposal
    assert config_file.read_bytes() == template  # nothing a first email uses changed
    assert not config_file.with_name("sellbird.local.yaml").exists()


@pytest.mark.parametrize("body", [{}, {"entry": "   "}, {"why": "because"}, {"entry": None}])
def test_a_proposal_without_an_offer_stores_nothing(env, env_client, body):
    r = env_client.post("/api/offer/propose", json=body)
    assert r.status_code == 400
    assert r.json() == {"ok": False, "message": "An offer is required."}
    assert setting(env["db"], PROPOSED) is None


def test_dismissing_the_proposal_is_yours_alone(env, env_client, tmp_path):
    _propose(env["db"])
    with agent_client(tmp_path / "data") as agent:
        assert agent.delete("/api/offer/propose").status_code == 403
    assert setting(env["db"], PROPOSED) is not None
    assert env_client.delete("/api/offer/propose").json() == {"success": True}
    assert setting(env["db"], PROPOSED) is None


# ── POST /api/offer/suggest ──


def test_suggestions_come_from_the_model_and_nothing_is_saved(
    env, env_client, config_file, no_model, tmp_path
):
    no_model["replies"].append(
        json.dumps(
            [
                {"offer": "A written plan for page one", "finding": "rank", "why": "Cheap yes."},
                {"offer": "", "finding": "empty offers are dropped"},
                "not an object",
                {"offer": "A homepage mockup", "finding": "site"},
                {"offer": "A gutter check"},
                {"offer": "A roof report"},
                {"offer": "One too many"},
            ]
        )
    )
    before = snapshot(env["db"])
    template = config_file.read_bytes()
    with agent_client(tmp_path / "data") as agent:
        r = agent.post("/api/offer/suggest")
    assert r.status_code == 200
    ideas = r.json()["ideas"]
    assert [i["offer"] for i in ideas] == [
        "A written plan for page one",
        "A homepage mockup",
        "A gutter check",
        "A roof report",
    ]
    assert ideas[0] == {
        "offer": "A written plan for page one",
        "finding": "rank",
        "why": "Cheap yes.",
    }
    assert "Your Product" in no_model["calls"][0]  # it was asked about this product
    assert snapshot(env["db"]) == before
    assert config_file.read_bytes() == template
    assert not config_file.with_name("sellbird.local.yaml").exists()


@pytest.mark.parametrize("reply", ["", "no json here", "[]", '{"ideas": []}'])
def test_no_usable_suggestion_is_a_502(env, env_client, config_file, no_model, reply):
    no_model["replies"].append(reply)
    r = env_client.post("/api/offer/suggest")
    assert r.status_code == 502
    assert r.json() == {"error": "Sellbird couldn't come up with offers just now. Try again."}


# ── POST /api/offer/preview ──


@pytest.mark.parametrize("body", [{}, {"entry": " \n "}, {"entry": None}])
def test_a_preview_needs_an_offer_and_calls_no_model(env, env_client, config_file, no_model, body):
    r = env_client.post("/api/offer/preview", json=body)
    assert r.status_code == 400
    assert r.json() == {"ok": False, "message": "Write an offer first."}
    assert no_model["calls"] == []


def test_a_preview_with_nobody_to_write_to_says_so(env, env_client, config_file, no_model):
    before = snapshot(env["db"])
    r = env_client.post("/api/offer/preview", json={"entry": "A free roof check"}).json()
    assert r["ok"] is False and r["message"].startswith("No prospects with company facts yet.")
    assert no_model["calls"] == []
    assert snapshot(env["db"]) == before


def test_a_preview_writes_with_the_cleaned_offer_and_saves_nothing(
    env, env_client, config_file, monkeypatch
):
    seen = {}

    async def preview(brain, state, config, entry):
        seen.update(entry=entry, db=state.db_path, offer=config.product.offer.entry)
        return {"ok": True, "to": "Pat Example", "subject": "Your roof", "body": "Hi Pat"}

    monkeypatch.setattr(offer_mod, "preview_email", preview)
    before = snapshot(env["db"])
    template = config_file.read_bytes()
    r = env_client.post("/api/offer/preview", json={"entry": " A free\n\nroof check " + "x" * 400})
    assert r.json() == {"ok": True, "to": "Pat Example", "subject": "Your roof", "body": "Hi Pat"}
    assert seen["entry"] == ("A free roof check " + "x" * 400)[:300]
    assert seen["db"] == str(env["db"])
    assert seen["offer"] == ""  # the saved offer is not touched by a preview
    assert snapshot(env["db"]) == before
    assert config_file.read_bytes() == template
    assert not config_file.with_name("sellbird.local.yaml").exists()


def test_a_failed_preview_is_a_502(env, env_client, config_file, monkeypatch):
    async def broken(brain, state, config, entry):
        raise RuntimeError("model went away")

    monkeypatch.setattr(offer_mod, "preview_email", broken)
    r = env_client.post("/api/offer/preview", json={"entry": "A free roof check"})
    assert r.status_code == 502
    assert r.json() == {"ok": False, "message": "The preview failed. Try again."}


# ── POST /api/company ──


def test_a_company_section_is_saved_to_the_local_file(env, env_client, config_file):
    template = config_file.read_bytes()
    r = env_client.post(
        "/api/company",
        json={"section": "persona", "fields": {"name": " Pat Example ", "role": "Owner"}},
    )
    assert r.json() == {"success": True, "message": "Saved. New emails use it from the next draft."}
    local = config_file.with_name("sellbird.local.yaml")
    saved = read_yaml(local)
    assert saved["persona"]["name"] == "Pat Example" and saved["persona"]["role"] == "Owner"
    assert saved["persona"]["tone"] == read_yaml(config_file)["persona"]["tone"]  # not sent: kept
    assert saved["icp"] == read_yaml(config_file)["icp"]
    assert local.with_name("sellbird.local.yaml.bak").read_bytes() == template
    assert config_file.read_bytes() == template
    assert env_client.get("/api/company").json()["persona"]["name"] == "Pat Example"


def test_the_booking_link_goes_under_the_product_offer(env, env_client, config_file):
    assert env_client.post("/api/offer", json={"entry": "A free roof check"}).json()["success"]
    r = env_client.post(
        "/api/company",
        json={"section": "offer", "fields": {"booking_url": "https://book.example.com/pat"}},
    )
    assert r.json()["success"] is True
    offer = read_yaml(config_file.with_name("sellbird.local.yaml"))["product"]["offer"]
    assert offer["booking_url"] == "https://book.example.com/pat"
    assert offer["entry"] == "A free roof check"


@pytest.mark.parametrize(
    "body, message",
    [
        ({"section": "pricing", "fields": {"tier": "gold"}}, "Not saved: 'pricing' can't be"),
        ({"section": "persona", "fields": {"age": "40"}}, "Not saved: can't edit age here."),
        ({"section": "product", "fields": {"name": "  "}}, "Not saved: the product name can't"),
        (
            {"section": "product", "fields": {"objection_responses": "too pricey"}},
            "Not saved: expected a list of objections and answers.",
        ),
    ],
)
def test_a_refused_company_save_changes_no_config(env, env_client, config_file, body, message):
    template = config_file.read_bytes()
    r = env_client.post("/api/company", json=body)
    assert r.status_code == 400 and r.json()["message"].startswith(message)
    assert config_file.read_bytes() == template
    assert not config_file.with_name("sellbird.local.yaml").exists()


def test_a_refused_company_save_leaves_no_local_file_behind(env, env_client, config_file):
    r = env_client.post("/api/company", json={"section": "product", "fields": {"name": " "}})
    assert r.status_code == 400
    # sellbird.local.yaml wins over sellbird.yaml once it exists, so a refused
    # save must not create one: later edits to sellbird.yaml would stop counting.
    assert not config_file.with_name("sellbird.local.yaml").exists()


@pytest.mark.parametrize(
    "body", [{}, {"section": "persona"}, {"section": "persona", "fields": {}}, {"fields": []}]
)
def test_a_company_save_with_nothing_in_it_is_refused(env, env_client, config_file, body):
    r = env_client.post("/api/company", json=body)
    assert r.status_code == 400 and r.json() == {"success": False, "message": "Nothing to save."}
    assert not config_file.with_name("sellbird.local.yaml").exists()


# ── POST /api/settings/test-instantly ──


@pytest.fixture
def instantly(monkeypatch):
    """Instantly's API, answered here. ``answer`` is a status code or an exception."""
    seen: list[httpx.Request] = []
    state = {"answer": 200}
    real = httpx.AsyncClient

    def handler(request):
        seen.append(request)
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return httpx.Response(state["answer"], json={"items": []})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    return {"seen": seen, "state": state}


def test_a_working_instantly_key_is_checked_and_nothing_saved(env, env_client, instantly):
    before = snapshot(env["db"])
    r = env_client.post("/api/settings/test-instantly", json={"api_key": "inst-key-1"})
    assert r.json() == {"success": True, "message": "Connected to Instantly."}
    [request] = instantly["seen"]
    assert request.method == "GET"
    assert str(request.url) == "https://api.instantly.ai/api/v2/accounts"
    assert request.headers["Authorization"] == "Bearer inst-key-1"
    assert snapshot(env["db"]) == before
    assert not dash.ENV_FILE.exists()


def test_a_refused_instantly_key_says_what_came_back(env, env_client, instantly):
    instantly["state"]["answer"] = 401
    r = env_client.post("/api/settings/test-instantly", json={"api_key": "inst-key-1"})
    assert r.json() == {"success": False, "message": "API returned 401. Check your key."}


def test_an_unreachable_instantly_says_the_connection_failed(env, env_client, instantly):
    instantly["state"]["answer"] = httpx.ConnectError("no route to host")
    r = env_client.post("/api/settings/test-instantly", json={"api_key": "inst-key-1"}).json()
    assert r["success"] is False and r["message"].startswith("Connection failed:")


@pytest.mark.parametrize("body", [{}, {"api_key": ""}, {"api_key": None}])
def test_no_instantly_key_calls_nobody(env, env_client, instantly, body):
    r = env_client.post("/api/settings/test-instantly", json=body)
    assert r.json() == {"success": False, "message": "No API key provided."}
    assert instantly["seen"] == []
