"""Identity: the same person through two doors is one claimant, not two.

The take-rate is the whole product, so a claimant who wrote from an address once
and turns up as a bare name later must land on the same history.
"""

from app import claimants, db


def test_a_bare_name_lands_on_the_claimant_who_wrote_before(conn):
    first = claimants.upsert_claimant(
        conn, name="Tunde Bakare", email="tunde@northwind.example", relationship="cofounder"
    )
    second = claimants.upsert_claimant(conn, name="tunde bakare")

    assert second["id"] == first["id"]
    assert second["relationship"] == "cofounder"
    assert second["email"] == "tunde@northwind.example"
    assert conn.execute("SELECT COUNT(*) FROM claimants").fetchone()[0] == 1


def test_a_new_address_is_a_new_person_even_with_a_known_name(conn):
    known = claimants.upsert_claimant(conn, name="Sam Doe", email="sam@a.example")
    second = claimants.upsert_claimant(conn, name="Sam Doe", email="sam@b.example")

    assert second["id"] != known["id"]
    assert known["email"] == "sam@a.example"


def test_two_people_with_one_name_are_not_merged(conn):
    a = claimants.upsert_claimant(conn, name="Sam Doe", email="sam@a.example")
    b = claimants.upsert_claimant(conn, name="Sam Doe", email="sam@b.example")
    ambiguous = claimants.upsert_claimant(conn, name="Sam Doe")

    assert a["id"] != b["id"]
    assert ambiguous["id"] not in (a["id"], b["id"])
    assert conn.execute("SELECT COUNT(*) FROM claimants").fetchone()[0] == 3


def test_a_door_that_knows_the_handle_does_not_guess_by_name(conn):
    known = claimants.upsert_claimant(conn, name="Kola Martins", email="kola@talentloop.example")
    from_github = claimants.upsert_claimant(conn, name="Kola Martins", handle="github:kola-dev")

    assert from_github["id"] != known["id"]
    assert from_github["handle"] == "github:kola-dev"


def test_a_fresh_install_preapproves_nothing(conn):
    assert db.DEFAULT_SETTINGS["preapproved_categories"] == ""
