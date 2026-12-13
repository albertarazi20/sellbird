"""The company register: every company, why it fits, why it wasn't contacted."""

from types import SimpleNamespace

import pytest

from sellbird.register import (
    build_register,
    company_status,
    dialable_phone,
    in_north_america,
    to_csv,
)

CO = {
    "id": "c1",
    "name": "Acme Forge",
    "domain": "acme.example",
    "industry": "forging company",
    "location": "Springfield",
    "website": "https://acme.example",
    "created_at": "2026-01-02 10:00",
    "source": "osm",
}


def p(email_status="verified", status="new", first="Nora", title="Managing Director"):
    return {
        "company_id": "c1",
        "first_name": first,
        "last_name": "Vale",
        "title": title,
        "email": "nora@acme.example",
        "email_status": email_status,
        "status": status,
    }


@pytest.mark.parametrize(
    "prospects,outbox,expect",
    [
        ([p()], [{"status": "sent"}], "Emailed"),
        ([p(status="replied")], [], "Replied"),
        ([p()], [{"status": "approved", "send_at": "2026-01-05T04:00"}], "Approved"),
        ([p()], [{"status": "pending_review"}], "Draft waiting"),
        ([p()], [], "Ready"),
        ([p("risky")], [], "Not contacted"),
        ([p("invalid")], [], "Not contacted"),
        ([p(status="lost")], [], "Not contacted"),
    ],
)
def test_status_follows_what_sellbird_did(prospects, outbox, expect):
    assert company_status(CO, prospects, outbox, [], [])[0] == expect


def test_reasons_say_why_nothing_went_out():
    assert "risky" in company_status(CO, [p("risky")], [], [], [])[1]
    assert "no valid email" in company_status(CO, [p("guess")], [], [], [])[1]
    form = [{"signal_code": "CONTACT_FORM_URL", "value_text": "https://acme.example/contact"}]
    why = company_status({**CO, "prospects_checked_at": "x"}, [], [], form, [])[1]
    assert "no named person" in why and "Contact form available" in why
    assert company_status(CO, [], [], [], [])[0] == "Not processed yet"


def test_risky_is_ready_when_you_send_to_risky():
    assert company_status(CO, [p("risky")], [], [], [], send_to_risky=True)[0] == "Ready"
    assert company_status(CO, [p("risky")], [], [], [])[0] == "Not contacted"


def test_an_opt_out_is_not_shown_as_emailed():
    status, why = company_status(CO, [p(status="opted_out")], [{"status": "sent"}], [], [])
    assert status == "Opted out" and "asked not to be emailed" in why


def test_do_not_contact_says_only_what_it_knows():
    assert company_status(CO, [], [], [], ["acme.example"])[1] == "On your do-not-contact list"


@pytest.mark.asyncio
async def test_register_reads_the_live_do_not_contact_list(monkeypatch):
    import sellbird.register as register

    monkeypatch.setattr(register, "live_do_not_contact", lambda config: ["acme.example"])
    from sellbird.config import ComplianceConfig

    config = SimpleNamespace(
        icp=SimpleNamespace(industries=[], titles=[], hiring_signals=[]),
        compliance=ComplianceConfig(),
    )

    async def query_db(sql, params=()):
        return [CO] if "FROM companies" in sql else []

    row = (await build_register(query_db, config))[0]
    assert row["status"] == "Excluded" and row["fit"] == 0


@pytest.mark.parametrize("closed", ["rejected", "failed", "cancelled"])
def test_a_queued_contact_whose_drafts_were_stopped_is_not_ready(closed):
    status, why = company_status(CO, [p(status="queued")], [{"status": closed}], [], [])
    assert status == "Not contacted" and "rejected or blocked" in why


def test_write_failed_says_so():
    status, why = company_status(CO, [p(status="write_failed")], [], [], [])
    assert status == "Not contacted" and "draft" in why.lower() and "not relevant" not in why


def test_every_contact_on_the_do_not_contact_list_is_excluded():
    assert company_status(CO, [p()], [], [], ["nora@acme.example"])[0] == "Excluded"
    gmail = {**CO, "domain": ""}
    person = {**p(), "email": "jo@gmail.example"}
    assert company_status(gmail, [person], [], [], ["gmail.example"])[0] == "Excluded"


def test_do_not_contact_is_excluded_first():
    assert company_status(CO, [p()], [{"status": "sent"}], [], ["acme.example"])[0] == "Excluded"


@pytest.mark.asyncio
async def test_register_keeps_companies_without_contacts_and_is_spreadsheet_safe():
    config = SimpleNamespace(
        icp=SimpleNamespace(
            industries=["forging company"], titles=["Managing Director"], hiring_signals=[]
        ),
        compliance=SimpleNamespace(do_not_contact=[]),
    )
    other = {**CO, "id": "c2", "name": '=HYPERLINK("x")', "domain": "beta.example", "website": ""}

    async def query_db(sql, params=()):
        if "FROM companies" in sql:
            return [CO, other]
        if "FROM prospects" in sql:
            return [p()]
        return []

    rows = await build_register(query_db, config)
    assert [r["company"] for r in rows] == ["Acme Forge", '=HYPERLINK("x")']  # best fit first
    assert rows[0]["why_selected"].startswith("Found via osm; sector: forging company")
    assert rows[1]["status"] == "Not processed yet" and rows[1]["website"] == "https://beta.example"
    assert "'=HYPERLINK" in to_csv(rows)


def test_cli_writes_the_register(tmp_path, monkeypatch, capsys):
    import asyncio
    import sqlite3

    import sellbird.config as sellbird_config
    import sellbird.state as sellbird_state
    from sellbird.cli import cmd_companies
    from sellbird.state import StateManager

    db = tmp_path / "sellbird.db"
    asyncio.run(StateManager(db_path=str(db)).init_db())
    with sqlite3.connect(db) as c:
        c.execute(
            "INSERT INTO companies (id, name, domain, industry, location, phone) "
            "VALUES ('c1', 'Acme Forge', 'acme.example', 'forging company', 'Springfield', "
            "'+1 303-555-0142')"
        )
    monkeypatch.setattr(sellbird_state, "DB_PATH", db)
    monkeypatch.setattr(
        sellbird_config,
        "load_config",
        lambda *a, **k: SimpleNamespace(
            icp=SimpleNamespace(industries=["forging company"], titles=[], hiring_signals=[]),
            compliance=SimpleNamespace(do_not_contact=[]),
        ),
    )
    out = tmp_path / "register.csv"
    cmd_companies(SimpleNamespace(out=str(out)))
    text = out.read_text(encoding="utf-8-sig")
    assert "Acme Forge" in text and text.startswith("company,website,phone,")
    assert "Acme Forge,https://acme.example,(303) 555-0142," in text
    assert "1 companies" in capsys.readouterr().out


@pytest.mark.parametrize(
    "raw,in_us,shown",
    [
        ("+1 303-555-0142", False, "(303) 555-0142"),
        ("303.555.0142", True, "(303) 555-0142"),
        ("1 (303) 555 0142", True, "(303) 555-0142"),
        ("303/555-0142", True, "(303) 555-0142"),
        ("+1-303-555-0142;+1 720 555 0199", False, "(303) 555-0142; (720) 555-0199"),
        ("+1 303 555 0142 / +1 720 555 0199", False, "(303) 555-0142; (720) 555-0199"),
        ("+1 303 555 0142, (303) 555-0142", True, "(303) 555-0142"),
        # Not a valid North American number: left as written.
        ("+1 303 555 014", False, "+1 303 555 014"),
        ("303 155 0142", True, "303 155 0142"),
        # Outside North America, or no country to go on: left as written.
        ("303.555.0142", False, "303.555.0142"),
        ("303 555 0100", False, "303 555 0100"),
        ("+52 303 555 0100", True, "+52 303 555 0100"),
        ("+44 7946 0100", True, "+44 7946 0100"),
        ("Main 303 555 0142", True, "Main 303 555 0142"),
        ("+44 20 7946 0958", False, "+44 20 7946 0958"),
        ("303-555-0142 ext 12", True, "303-555-0142 ext 12"),
        ("555-0142", True, "555-0142"),
        ("", True, ""),
    ],
)
def test_the_phone_reads_the_way_a_caller_dials_it(raw, in_us, shown):
    assert dialable_phone(raw, in_us) == shown


@pytest.mark.parametrize(
    "location,expect",
    [
        ("Miami, FL", True),
        ("Toronto, ON", True),
        ("Austin, Texas, United States", True),
        ("Springfield", False),
        ("Ciudad de México, CDMX", False),
        ("İstanbul", False),
        ("", False),
    ],
)
def test_a_location_says_whether_a_bare_number_is_north_american(location, expect):
    assert in_north_america(location) is expect


@pytest.mark.asyncio
async def test_the_register_carries_each_companys_stored_phone():
    config = SimpleNamespace(
        icp=SimpleNamespace(industries=[], titles=[], hiring_signals=[]),
        compliance=SimpleNamespace(do_not_contact=[]),
    )
    abroad = {**CO, "id": "c2", "domain": "beta.example", "phone": "+44 20 7946 0958"}

    async def query_db(sql, params=()):
        if "FROM companies" in sql:
            return [
                {**CO, "phone": "+1 303 555 0142"},
                abroad,
                {**CO, "id": "c3"},
                {**CO, "id": "c4", "location": "Denver, CO", "phone": "303.555.0143"},
                {**CO, "id": "c5", "location": "Ciudad de México", "phone": "303 555 0100"},
            ]
        return []

    rows = {r["id"]: r for r in await build_register(query_db, config)}
    assert [rows[c]["phone"] for c in ("c1", "c2", "c3", "c4", "c5")] == [
        "(303) 555-0142",
        "+44 20 7946 0958",
        "",
        "(303) 555-0143",
        "303 555 0100",
    ]
    # A leading + would start a spreadsheet formula, so the CSV quotes it.
    assert ",'+44 20 7946 0958," in to_csv(list(rows.values()))


def test_cli_without_a_database_says_so(tmp_path, monkeypatch, capsys):
    import sellbird.state as sellbird_state
    from sellbird.cli import cmd_companies

    monkeypatch.setattr(sellbird_state, "DB_PATH", tmp_path / "missing.db")
    cmd_companies(SimpleNamespace(out=str(tmp_path / "x.csv")))
    assert "No database yet" in capsys.readouterr().out
    assert not (tmp_path / "x.csv").exists()
