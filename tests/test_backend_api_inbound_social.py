"""The dashboard's social routes, each checked against the database: which
playbooks are on, drafting a post, and moving it through approve, edit, skip
and posted.

The rules under test (docs/social.md, sellbird/social.py, CLAUDE.md): every
playbook starts off and only you switch one; a post is drafted only from a
playbook that is on, for one of its platforms, inside the platform's length
and the cap on posts waiting; it waits until you approve it, and the
approved text is the text; only an approved post can be marked posted; the
agent can read and draft and record that an approved post went out, but can
never switch a playbook, approve, edit or skip. Sellbird posts nothing, so no
test reaches a social network. Every name and link here is made up.

tests/test_social.py covers the playbook files and the same rules one level
down; these tests go through the routes and read the rows they write."""

from datetime import UTC, datetime, timedelta

import pytest

from sellbird import social
from sellbird.paths import PROJECT_ROOT
from tests.helpers.backend_api_inbound import agent_calls, isolate
from tests.helpers.db import actions, count, one, rows, snapshot

SHIPPED = PROJECT_ROOT / "skills"
BOOK = "finished_work"  # shipped: LinkedIn, Facebook, Instagram
ANY_PLATFORM = "customer_questions"  # shipped: LinkedIn, Facebook, Instagram, X


@pytest.fixture
def db(client, agent, tmp_path, monkeypatch):
    """Your dashboard (``client``) and the agent's key (``agent``) on one
    throwaway database. Playbooks are read from an empty skills folder of
    yours in tmp_path, then the shipped ones, never from a real home."""
    isolate(monkeypatch, tmp_path)
    yours = tmp_path / "skills"
    yours.mkdir()
    monkeypatch.setattr(social, "_folders", lambda: [yours, SHIPPED])
    return client.db_path


def switch(client, key=BOOK, active=True):
    r = client.post(f"/api/social/playbooks/{key}", json={"active": active})
    assert r.status_code == 200, r.text
    return r.json()


def draft(
    who, body="Before and after on Maple Court.", *, playbook=BOOK, platform="linkedin", **more
):
    r = who.post(
        "/api/social/posts", json={"playbook": playbook, "platform": platform, "body": body, **more}
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def act(who, post_id, action, **body):
    return who.post(f"/api/social/posts/{post_id}/{action}", json=body)


def post_row(db, post_id):
    return one(db, "SELECT * FROM social_posts WHERE id = ?", (post_id,))


def just_now(stamp):
    """A time stamp written in the last minute (stored as naive UTC)."""
    moment = datetime.fromisoformat(stamp).replace(tzinfo=UTC)
    return timedelta(0) <= datetime.now(UTC) - moment < timedelta(minutes=1)


# ── Switching a playbook: POST /api/social/playbooks/{key} ──


def test_switching_a_playbook_on_and_off_is_stored_and_logged_as_yours(db, client):
    assert count(db, "social_playbooks") == 0  # every playbook starts off
    assert switch(client) == {"success": True, "key": BOOK, "active": True}
    on = one(db, "SELECT * FROM social_playbooks")
    assert (on["key"], on["active"]) == (BOOK, 1) and on["updated_at"]
    # The key is matched however it is typed, and stays one row.
    assert switch(client, BOOK.upper(), active=False)["key"] == BOOK
    assert [(r["key"], r["active"]) for r in rows(db, "SELECT * FROM social_playbooks")] == [
        (BOOK, 0)
    ]
    assert actions(db, "social_playbook_switched") == [
        ("social_playbook_switched", "user", {"playbook": BOOK, "on": True}),
        ("social_playbook_switched", "user", {"playbook": BOOK, "on": False}),
    ]
    assert client.get(f"/api/social/playbooks/{BOOK}").json()["active"] is False


@pytest.mark.parametrize(
    "key",
    [
        "no_such_book",
        "email_frameworks",  # a skills file, but not a playbook
        "social_finished_work",  # the file's name, not the playbook's key
    ],
)
def test_a_playbook_that_does_not_exist_can_be_neither_switched_nor_read(db, client, key):
    before = snapshot(db)
    switched = client.post(f"/api/social/playbooks/{key}", json={"active": True})
    assert switched.status_code == 404 and switched.json()["success"] is False
    assert client.get(f"/api/social/playbooks/{key}").status_code == 404
    assert snapshot(db) == before


def test_the_agent_can_switch_a_playbook_neither_on_nor_off(db, client, agent):
    refused_on = agent.post(f"/api/social/playbooks/{BOOK}", json={"active": True})
    assert refused_on.status_code == 403 and refused_on.json()["error"] == "user_only"
    assert count(db, "social_playbooks") == 0
    switch(client)
    before = snapshot(db)
    assert agent.post(f"/api/social/playbooks/{BOOK}", json={"active": False}).status_code == 403
    assert snapshot(db) == before
    assert one(db, "SELECT active FROM social_playbooks WHERE key = ?", (BOOK,)) == {"active": 1}
    assert len(actions(db, "social_playbook_switched")) == 1  # yours only
    assert agent_calls(db) == [("POST", f"/api/social/playbooks/{BOOK}", 403)] * 2


# ── Drafting: POST /api/social/posts ──


def test_a_draft_is_stored_waiting_with_who_wrote_it(db, client, agent):
    switch(client)
    mine = draft(
        client,
        "  Before and after on Maple Court.  ",
        platform=" LinkedIn ",
        media_note="  " + "Photo of the new porch. " * 20,
    )
    theirs = draft(agent, "Same porch, morning light.", platform="instagram")
    stored = {r["id"]: r for r in rows(db, "SELECT * FROM social_posts")}
    assert set(stored) == {mine, theirs}
    fields = ("playbook", "platform", "body", "status", "drafted_by", "posted_url")
    assert {k: stored[mine][k] for k in fields} == {
        "playbook": BOOK,
        "platform": "linkedin",
        "body": "Before and after on Maple Court.",
        "status": "pending_review",
        "drafted_by": "you",
        "posted_url": "",
    }
    note = stored[mine]["media_note"]
    assert len(note) == social.MAX_MEDIA_NOTE and note.startswith("Photo of the new porch.")
    assert (stored[mine]["approved_at"], stored[mine]["posted_at"]) == (None, None)
    assert just_now(stored[mine]["created_at"])
    assert {k: stored[theirs][k] for k in ("platform", "status", "drafted_by", "media_note")} == {
        "platform": "instagram",
        "status": "pending_review",
        "drafted_by": "agent",
        "media_note": "",
    }
    assert actions(db, "social_post_drafted") == [
        ("social_post_drafted", "user", {"playbook": BOOK, "platform": "linkedin"}),
        ("social_post_drafted", "agent", {"playbook": BOOK, "platform": "instagram"}),
    ]


@pytest.mark.parametrize(
    ("post", "says"),
    [
        ({"playbook": ANY_PLATFORM, "platform": "x", "body": "Hi"}, "is off"),
        ({"playbook": "no_such_book", "platform": "linkedin", "body": "Hi"}, "no such playbook"),
        ({"platform": "linkedin", "body": "Hi"}, "no such playbook"),
        ({"playbook": BOOK, "platform": "x", "body": "Hi"}, "is for LinkedIn"),
        ({"playbook": BOOK, "platform": "tiktok", "body": "Hi"}, "platform is one of"),
        ({"playbook": BOOK, "platform": "", "body": "Hi"}, "platform is one of"),
        ({"playbook": BOOK, "platform": "linkedin", "body": "   "}, "empty"),
        ({"playbook": BOOK, "platform": "linkedin"}, "empty"),
        ({"playbook": BOOK, "platform": "instagram", "body": "a" * 2201}, "2201 characters"),
        ({"playbook": BOOK, "platform": "linkedin", "body": "a" * 3001}, "3001 characters"),
    ],
)
def test_a_draft_that_breaks_a_rule_is_refused_and_stores_nothing(db, client, agent, post, says):
    switch(client)
    before = snapshot(db)
    for who in (client, agent):
        r = who.post("/api/social/posts", json=post)
        assert r.status_code == 409 and r.json()["success"] is False, r.text
        assert says in r.json()["message"]
    assert snapshot(db) == before
    assert count(db, "social_posts") == 0


def test_a_post_may_be_as_long_as_its_platform_allows_and_no_longer(db, client, agent):
    switch(client, ANY_PLATFORM)
    at_limit = "a" * social.LIMITS["x"]
    post = draft(agent, f"  {at_limit}  ", playbook=ANY_PLATFORM, platform="x")
    assert post_row(db, post)["body"] == at_limit  # the spaces around it don't count
    over = agent.post(
        "/api/social/posts",
        json={"playbook": ANY_PLATFORM, "platform": "x", "body": at_limit + "a"},
    )
    assert over.status_code == 409
    assert count(db, "social_posts") == 1


def test_drafting_stops_while_too_many_wait_and_starts_again_once_one_is_handled(
    db, client, agent, monkeypatch
):
    monkeypatch.setattr(social, "MAX_WAITING", 2)
    switch(client)
    first, _ = draft(client, "One"), draft(agent, "Two")
    full = agent.post(
        "/api/social/posts", json={"playbook": BOOK, "platform": "linkedin", "body": "Three"}
    )
    assert full.status_code == 409 and "2 posts are already waiting" in full.json()["message"]
    assert count(db, "social_posts") == 2 and len(actions(db, "social_post_drafted")) == 2
    # An approved post no longer waits, so there is room again.
    assert act(client, first, "approve").status_code == 200
    third = draft(agent, "Three")
    assert post_row(db, third)["status"] == "pending_review"
    assert count(db, "social_posts", "status = 'pending_review'") == 2


# ── Approving: POST /api/social/posts/{id}/approve ──


def test_approving_moves_a_waiting_post_once_and_stamps_when(db, client):
    switch(client)
    post = draft(client)
    r = act(client, post, "approve")
    assert r.status_code == 200 and r.json()["status"] == "approved"
    row = post_row(db, post)
    assert row["status"] == "approved" and just_now(row["approved_at"])
    assert row["body"] == "Before and after on Maple Court." and row["posted_at"] is None
    assert actions(db, "social_post_approved") == [
        ("social_post_approved", "user", {"platform": "linkedin"})
    ]
    before = snapshot(db)
    assert act(client, post, "approve").status_code == 409  # only once
    assert act(client, "no-such-post", "approve").status_code == 409
    assert snapshot(db) == before


def test_approving_with_your_edit_stores_the_text_you_approved(db, client):
    switch(client, ANY_PLATFORM)
    post = draft(client, "Do you fix gutters in winter?", playbook=ANY_PLATFORM, platform="x")
    before = snapshot(db)
    for edit in ("a" * 281, "   "):  # too long for X; nothing at all
        assert act(client, post, "approve", body=edit).status_code == 409
    assert snapshot(db) == before
    assert post_row(db, post)["status"] == "pending_review"
    assert act(client, post, "approve", body="  Yes, in any dry week.  ").status_code == 200
    row = post_row(db, post)
    assert (row["status"], row["body"]) == ("approved", "Yes, in any dry week.")
    assert row["approved_at"]


# ── Editing: POST /api/social/posts/{id}/edit ──


def test_only_a_waiting_posts_words_can_be_edited(db, client):
    switch(client)
    post = draft(client, "First words.")
    r = act(client, post, "edit", body="  Better words.  ")
    assert r.json() == {"success": True, "status": "pending_review"}
    row = post_row(db, post)
    assert (row["status"], row["body"], row["approved_at"]) == (
        "pending_review",
        "Better words.",
        None,
    )
    for bad in ("", "a" * 3001):
        assert act(client, post, "edit", body=bad).status_code == 409
        assert post_row(db, post)["body"] == "Better words."
    assert act(client, "no-such-post", "edit", body="Words").status_code == 409
    # Once approved, the approved text is the text.
    act(client, post, "approve")
    approved = post_row(db, post)
    refused = act(client, post, "edit", body="A later change.")
    assert refused.status_code == 409
    assert post_row(db, post) == approved


# ── Skipping: POST /api/social/posts/{id}/skip ──


def test_a_post_can_be_skipped_while_waiting_or_approved_and_never_after(db, client, agent):
    switch(client)
    waiting, approved, posted = draft(client, "One"), draft(client, "Two"), draft(client, "Three")
    for post in (approved, posted):
        act(client, post, "approve")
    assert act(agent, posted, "posted", url="https://social.example/p/3").status_code == 200
    for post in (waiting, approved):
        assert act(client, post, "skip").json() == {"success": True, "status": "skipped"}
        assert post_row(db, post)["status"] == "skipped"
    before = snapshot(db)
    for post in (waiting, posted, "no-such-post"):
        assert act(client, post, "skip").status_code == 409
    # A skipped post can't come back as approved or posted either.
    assert act(client, approved, "approve").status_code == 409
    assert act(agent, approved, "posted", url="https://social.example/p/2").status_code == 409
    assert snapshot(db) == before
    assert post_row(db, posted)["status"] == "posted"


# ── Marking posted: POST /api/social/posts/{id}/posted ──


def test_only_an_approved_post_is_marked_posted_and_only_once(db, client, agent):
    switch(client)
    post = draft(agent)
    before = snapshot(db)
    for who in (agent, client):
        r = act(who, post, "posted", url="https://social.example/p/9")
        assert r.status_code == 409 and "pending review" in r.json()["message"]
    assert act(agent, "no-such-post", "posted").status_code == 409
    assert snapshot(db) == before
    act(client, post, "approve")
    r = act(agent, post, "posted", url=" https://social.example/p/9 ")
    assert r.json() == {"success": True, "status": "posted"}
    row = post_row(db, post)
    assert (row["status"], row["posted_url"]) == ("posted", "https://social.example/p/9")
    assert just_now(row["posted_at"]) and row["approved_at"]
    assert actions(db, "social_post_posted") == [
        ("social_post_posted", "agent", {"platform": "linkedin"})
    ]
    after = snapshot(db)
    assert act(client, post, "posted", url="https://social.example/p/10").status_code == 409
    assert snapshot(db) == after


@pytest.mark.parametrize(
    "url", ["javascript:alert(1)", "ftp://social.example/p/1", "social.example/p/1", "https://"]
)
def test_a_link_to_the_post_must_be_a_web_address(db, client, agent, url):
    switch(client)
    post = draft(client)
    act(client, post, "approve")
    before = snapshot(db)
    r = act(agent, post, "posted", url=url)
    assert r.status_code == 409 and "web address" in r.json()["message"]
    assert snapshot(db) == before
    assert post_row(db, post)["status"] == "approved"


def test_you_can_mark_a_post_posted_without_a_link_and_a_long_link_is_cut(db, client):
    switch(client)
    plain, linked = draft(client, "One"), draft(client, "Two")
    for post in (plain, linked):
        act(client, post, "approve")
    assert act(client, plain, "posted").json()["success"] is True
    long_link = "https://social.example/p/" + "a" * 600
    assert act(client, linked, "posted", url=long_link).json()["success"] is True
    assert [
        (r["id"], r["status"], r["posted_url"])
        for r in rows(db, "SELECT * FROM social_posts ORDER BY rowid")
    ] == [
        (plain, "posted", ""),
        (linked, "posted", long_link[:500]),
    ]
    assert [who for _, who, _ in actions(db, "social_post_posted")] == ["user", "user"]


# ── What the agent may not do, and actions that don't exist ──


def test_the_agent_can_never_approve_edit_or_skip_a_post(db, client, agent):
    switch(client)
    waiting, approved = draft(agent, "One"), draft(agent, "Two")
    act(client, approved, "approve")
    before = snapshot(db)
    tried = [(waiting, "approve"), (waiting, "edit"), (waiting, "skip"), (approved, "skip")]
    for post, action in tried:
        r = act(agent, post, action, body="The agent's own words.")
        assert r.status_code == 403 and r.json()["error"] == "user_only"
    assert snapshot(db) == before
    assert [post_row(db, p)["status"] for p in (waiting, approved)] == [
        "pending_review",
        "approved",
    ]
    assert agent_calls(db)[-4:] == [
        ("POST", f"/api/social/posts/{post}/{action}", 403) for post, action in tried
    ]


@pytest.mark.parametrize("action", ["delete", "nonsense", "post"])
def test_an_action_that_does_not_exist_changes_nothing(db, client, agent, action):
    switch(client)
    post = draft(client)
    before = snapshot(db)
    assert act(client, post, action).status_code == 404
    assert act(agent, post, action).status_code == 403
    assert snapshot(db) == before
    assert post_row(db, post)["status"] == "pending_review"


# ── What the Social screen reads: GET /api/social and /api/social/playbooks/{key} ──


def test_the_social_screen_lists_posts_by_where_they_stand_and_writes_nothing(db, client, agent):
    switch(client)
    first, second = draft(client, "One"), draft(agent, "Two", platform="facebook")
    approved, posted, skipped = draft(client, "Three"), draft(client, "Four"), draft(client, "Five")
    for post in (approved, posted):
        act(client, post, "approve")
    act(client, posted, "posted", url="https://social.example/p/4")
    act(client, skipped, "skip")
    before = snapshot(db)
    for who in (client, agent):
        data = who.get("/api/social").json()
        books = {b["key"]: b for b in data["playbooks"]}
        assert books[BOOK]["active"] is True
        assert not any(b["active"] for k, b in books.items() if k != BOOK)
        assert all("text" not in b for b in books.values())  # the full text is one GET away
        assert [p["id"] for p in data["waiting"]] == [first, second]  # oldest first
        assert [p["id"] for p in data["approved"]] == [approved]
        assert {p["id"] for p in data["recent"]} == {posted, skipped}
        assert data["waiting"][1]["platform_label"] == "Facebook"
        assert data["waiting"][0]["playbook_name"] == "Finished work"
        assert data["limits"] == social.LIMITS and data["max_waiting"] == social.MAX_WAITING
    assert snapshot(db) == before


def test_a_playbook_of_your_own_shows_up_off_and_replaces_a_shipped_one(db, client, tmp_path):
    yours = tmp_path / "skills"
    (yours / "social_shop_news.md").write_text(
        "---\nname: Shop news\nplatforms: linkedin, x\ncadence: Weekly\n"
        "summary: What changed in the shop\n---\n# Shop news\n\nSay what changed.\n",
        encoding="utf-8",
    )
    (yours / "social_proof.md").write_text(
        "---\nname: Our proof\nplatforms: x\n---\n# Our proof\n\nQuote them exactly.\n",
        encoding="utf-8",
    )
    books = {b["key"]: b for b in client.get("/api/social").json()["playbooks"]}
    assert books["shop_news"]["active"] is False and books["shop_news"]["platforms"] == [
        "linkedin",
        "x",
    ]
    assert books["proof"]["name"] == "Our proof"
    switch(client, "shop_news")
    switch(client, "proof")
    post = draft(client, "New hours from Monday.", playbook="shop_news", platform="x")
    assert (post_row(db, post)["playbook"], post_row(db, post)["platform"]) == ("shop_news", "x")
    # Yours says X only, so the shipped one's LinkedIn no longer applies.
    refused = client.post(
        "/api/social/posts",
        json={"playbook": "proof", "platform": "linkedin", "body": "A customer said..."},
    )
    assert refused.status_code == 409 and "is for X" in refused.json()["message"]
    assert count(db, "social_posts") == 1
    assert {r["key"] for r in rows(db, "SELECT key FROM social_playbooks WHERE active = 1")} == {
        "shop_news",
        "proof",
    }
