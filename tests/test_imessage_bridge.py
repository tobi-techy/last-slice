"""The iMessage door, against synthetic databases.

Nothing here touches a real Messages database or a real network: the fixture
writes a chat.db with the columns macOS writes, including the typedstream blob
modern macOS uses instead of `text`, and the bridge posts to a throwaway HTTP
server that records what it was sent.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_bridge():
    spec = importlib.util.spec_from_file_location("imessage_bridge", ROOT / "tools" / "imessage_bridge.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bridge = _load_bridge()


# ------------------------------------------------------------------- fixtures


def typedstream_blob(text: str, preamble: bytes = b"\x00\x84\x01\x2b") -> bytes:
    """What macOS writes into message.attributedBody for a plain string.

    Header, class definitions for the attributed string, then the string
    instance: an NSString class reference, a short archiver preamble, the
    length-prefixed UTF-8 payload, and the end-of-object byte.
    """
    payload = text.encode("utf-8")
    if len(payload) < 0x80:
        length = bytes([len(payload)])
    elif len(payload) < 0x10000:
        length = b"\x81" + len(payload).to_bytes(2, "little")
    else:
        length = b"\x82" + len(payload).to_bytes(3, "little")
    header = b"\x04\x0bstreamtyped\x81\xe0\x03\x84\x01\x40"
    classes = (
        b"\x84\x84\x84\x19NSMutableAttributedString\x00"
        b"\x84\x84\x84\x19NSAttributedString\x00"
        b"\x84\x84\x84\x0fNSMutableString\x00"
        b"\x84\x84\x84\x08NSObject\x00"
    )
    instance = b"\x85\x92\x84\x01\x2b" + b"NSString" + preamble + length + payload + b"\x86\x84"
    return header + classes + instance


def write_chat_db(path: pathlib.Path, rows: list[dict]) -> pathlib.Path:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT, service TEXT);
        CREATE TABLE message (
            ROWID INTEGER PRIMARY KEY,
            guid TEXT,
            text TEXT,
            attributedBody BLOB,
            handle_id INTEGER,
            is_from_me INTEGER DEFAULT 0,
            date INTEGER,
            item_type INTEGER DEFAULT 0,
            associated_message_type INTEGER DEFAULT 0
        );
        """
    )
    handles = {}
    for row in rows:
        handle = row["handle"]
        if handle not in handles:
            handles[handle] = len(handles) + 1
            connection.execute(
                "INSERT INTO handle(ROWID, id, service) VALUES(?, ?, 'iMessage')", (handles[handle], handle)
            )
        connection.execute(
            "INSERT INTO message(ROWID, guid, text, attributedBody, handle_id, is_from_me, date, "
            "item_type, associated_message_type) VALUES(?, ?, ?, ?, ?, ?, ?, 0, 0)",
            (
                row["rowid"],
                row.get("guid", "guid-%s" % row["rowid"]),
                row.get("text"),
                row.get("attributed"),
                handles[handle] if handle else None,
                1 if row.get("is_from_me") else 0,
                row.get("date", 700000000),
            ),
        )
    connection.commit()
    connection.close()
    return path


@pytest.fixture()
def chat_db(tmp_path):
    rows = [
        {"rowid": 10, "handle": "+2348035550111", "text": "Can you look at my deck tonight?"},
        {"rowid": 11, "handle": "+14085550132", "text": None, "attributed": typedstream_blob("Can we do 15 minutes Thursday?")},
        {"rowid": 12, "handle": "+2348035550111", "is_from_me": True, "text": "I made this, ignore it"},
        {"rowid": 13, "handle": "+447700900123", "text": "Buying the last slice, obviously.", "date": 700000100},
    ]
    return write_chat_db(tmp_path / "chat.db", rows)


@pytest.fixture()
def addressbook(tmp_path):
    root = tmp_path / "AddressBook"
    root.mkdir()
    connection = sqlite3.connect(root / "AddressBook-v22.abcddb")
    connection.executescript(
        """
        CREATE TABLE ZABCDRECORD (Z_PK INTEGER PRIMARY KEY, ZFIRSTNAME TEXT, ZLASTNAME TEXT,
                                  ZNICKNAME TEXT, ZORGANIZATION TEXT);
        CREATE TABLE ZABCDPHONENUMBER (Z_PK INTEGER PRIMARY KEY, ZOWNER INTEGER, ZFULLNUMBER TEXT);
        CREATE TABLE ZABCDEMAILADDRESS (Z_PK INTEGER PRIMARY KEY, ZOWNER INTEGER, ZADDRESS TEXT);
        """
    )
    connection.execute("INSERT INTO ZABCDRECORD VALUES(1, 'Tunde', 'Bakare', NULL, NULL)")
    connection.execute("INSERT INTO ZABCDPHONENUMBER VALUES(1, 1, '+234 803 555 0111')")
    connection.execute("INSERT INTO ZABCDEMAILADDRESS VALUES(1, 1, 'tunde@bakare.dev')")
    connection.commit()
    connection.close()
    return root


class Recorder(BaseHTTPRequestHandler):
    received: list[dict] = []
    status: int = 200

    def do_POST(self):  # noqa: N802 - the stdlib spelling
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        Recorder.received.append(
            {"path": self.path, "body": body, "token": self.headers.get("X-Last-Slice-Token")}
        )
        payload = json.dumps(
            {"ok": True, "claim_id": 42, "score": 63.9, "verdict": "borderline", "status": "held"}
        ).encode()
        self.send_response(Recorder.status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # keep pytest output clean
        pass


@pytest.fixture()
def server():
    Recorder.received = []
    Recorder.status = 200
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:%d" % httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


# --------------------------------------------------------------------- tests


def test_plain_text_rows_are_read_with_their_sender(chat_db):
    connection = bridge.open_readonly(chat_db)
    try:
        inbound = bridge.read_new(connection, 0)
    finally:
        connection.close()

    assert [(message.rowid, message.handle) for message in inbound] == [
        (10, "+2348035550111"),
        (11, "+14085550132"),
        (13, "+447700900123"),
    ]
    assert inbound[0].text == "Can you look at my deck tonight?"


def test_attributed_body_only_rows_are_decoded(chat_db):
    connection = bridge.open_readonly(chat_db)
    try:
        inbound = bridge.read_new(connection, 0)
    finally:
        connection.close()

    by_rowid = {message.rowid: message.text for message in inbound}
    assert by_rowid[11] == "Can we do 15 minutes Thursday?"


def test_a_message_sent_by_me_is_never_filed(chat_db):
    connection = bridge.open_readonly(chat_db)
    try:
        inbound = bridge.read_new(connection, 0)
    finally:
        connection.close()

    assert 12 not in {message.rowid for message in inbound}
    assert all("ignore it" not in message.text for message in inbound)


def test_the_watermark_survives_a_restart(chat_db, server, tmp_path):
    state = tmp_path / "state" / "watermark.json"
    first = bridge.Bridge(db_path=chat_db, state_path=state, base_url=server, addressbook=tmp_path / "none")
    assert first.poll() == 3
    assert json.loads(state.read_text())["rowid"] == 13

    second = bridge.Bridge(db_path=chat_db, state_path=state, base_url=server, addressbook=tmp_path / "none")
    assert second.poll() == 0
    assert len(Recorder.received) == 3


def test_only_messages_past_the_watermark_are_posted(chat_db, server, tmp_path):
    state = tmp_path / "watermark.json"
    state.write_text(json.dumps({"rowid": 11}))
    one = bridge.Bridge(db_path=chat_db, state_path=state, base_url=server, addressbook=tmp_path / "none")
    assert one.poll() == 1
    assert [message["body"]["text"] for message in Recorder.received] == ["Buying the last slice, obviously."]


def test_a_message_is_posted_in_the_shape_the_intake_already_accepts(chat_db, server, tmp_path):
    bridge_under_test = bridge.Bridge(
        db_path=chat_db,
        state_path=tmp_path / "watermark.json",
        base_url=server,
        token="demo-token",
        addressbook=tmp_path / "none",
    )
    bridge_under_test.poll()

    first = Recorder.received[0]
    assert first["path"] == "/api/intake/manual"
    assert first["token"] == "demo-token"
    assert first["body"] == {
        "name": "+2348035550111",
        "text": "Can you look at my deck tonight?",
        "relationship": "",
        "source": "imessage",
    }


def test_a_contact_name_replaces_the_raw_handle(chat_db, server, addressbook, tmp_path):
    bridge_under_test = bridge.Bridge(
        db_path=chat_db,
        state_path=tmp_path / "watermark.json",
        base_url=server,
        addressbook=addressbook,
    )
    bridge_under_test.poll()

    assert Recorder.received[0]["body"]["name"] == "Tunde Bakare"
    assert Recorder.received[1]["body"]["name"] == "+14085550132"


def test_a_missing_address_book_degrades_to_the_handle(chat_db, tmp_path):
    contacts = bridge.ContactBook(tmp_path / "does-not-exist")
    assert contacts.get("+2348035550111") == "+2348035550111"


def test_an_undelivered_message_is_retried_not_skipped(chat_db, server, tmp_path):
    Recorder.status = 500
    state = tmp_path / "watermark.json"
    bridge_under_test = bridge.Bridge(
        db_path=chat_db, state_path=state, base_url=server, addressbook=tmp_path / "none"
    )
    assert bridge_under_test.poll() == 0
    assert not state.exists()

    Recorder.status = 200
    assert bridge_under_test.poll() == 3
    assert len(Recorder.received) > 3
    assert json.loads(state.read_text())["rowid"] == 13


def test_a_missing_database_is_a_logged_line_not_a_crash(tmp_path):
    bridge_under_test = bridge.Bridge(
        db_path=tmp_path / "nope" / "chat.db",
        state_path=tmp_path / "watermark.json",
        base_url="http://127.0.0.1:1",
        addressbook=tmp_path / "none",
    )
    assert bridge_under_test.poll() == 0


def test_the_database_is_opened_read_only(chat_db, tmp_path):
    connection = bridge.open_readonly(chat_db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("INSERT INTO handle(ROWID, id, service) VALUES(99, 'x', 'iMessage')")
    finally:
        connection.close()


def test_dry_run_posts_nothing(chat_db, server, tmp_path, capsys):
    state = tmp_path / "watermark.json"
    bridge_under_test = bridge.Bridge(
        db_path=chat_db, state_path=state, base_url=server, dry_run=True, addressbook=tmp_path / "none"
    )
    assert bridge_under_test.poll() == 0
    assert Recorder.received == []

    printed = capsys.readouterr().out
    assert "dry run: rowid=10" in printed
    assert "Can you look at my deck tonight?" in printed
    assert json.loads(state.read_text())["rowid"] == 13


def test_long_text_uses_the_two_byte_length_tag():
    body = "x" * 400
    assert bridge.decode_attributed_body(typedstream_blob(body)) == body


def test_a_decoder_tolerates_a_different_preamble():
    blob = typedstream_blob("Thursday at four works", preamble=b"\x01\x94\x84\x01\x2b")
    assert bridge.decode_attributed_body(blob) == "Thursday at four works"


def test_a_row_without_decodable_text_is_skipped(tmp_path):
    path = write_chat_db(
        tmp_path / "chat.db",
        [
            {"rowid": 1, "handle": "+15550100", "text": None, "attributed": b"\x04\x0bstreamtyped\x00"},
            {"rowid": 2, "handle": "+15550101", "text": "real message"},
        ],
    )
    connection = bridge.open_readonly(path)
    try:
        inbound = bridge.read_new(connection, 0)
    finally:
        connection.close()

    assert [message.rowid for message in inbound] == [2]


def test_the_environment_sets_the_url_and_paths(monkeypatch, tmp_path, chat_db):
    monkeypatch.setenv("LAST_SLICE_URL", "https://example.invalid")
    monkeypatch.setenv("IMESSAGE_DB", str(chat_db))
    monkeypatch.setenv("IMESSAGE_STATE", str(tmp_path / "state.json"))
    monkeypatch.setenv("LAST_SLICE_TOKEN", "abc")

    built = bridge.build_bridge(bridge.parse_args(["--once"]))

    assert built.base_url == "https://example.invalid"
    assert built.db_path == chat_db
    assert built.state_path == tmp_path / "state.json"
    assert built.token == "abc"
