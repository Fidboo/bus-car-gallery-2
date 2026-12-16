"""The owner can write a description for each topic page."""
import json
import re

from conftest import login
from test_multi_album import _db, _image


def _tagged(conn, title, tags):
    iid = _image(conn, title)
    conn.execute("UPDATE images SET tags = ? WHERE id = ?", (tags, iid))
    conn.commit()
    return iid


def _token(c):
    with c.session_transaction() as s:
        return s["_csrf"]


def test_owner_writes_a_description_visitors_see_it(appmod):
    conn = _db(appmod)
    for i in range(4):
        _tagged(conn, f"Volvo B10M {i}", "Arriva, Volvo B10M")
    conn.close()
    appmod._topic_cache.clear()
    visitor = appmod.app.test_client()
    page = visitor.get("/tag/arriva").get_data(as_text=True)
    assert "topic-text" not in page and "Add a description" not in page      # nothing to see, no edit box

    owner = appmod.app.test_client()
    login(owner)
    assert "Add a description for this topic" in owner.get("/tag/arriva").get_data(as_text=True)
    text = "Arriva ran many routes around Aalborg.\nMostly Volvo B10M.\n\nThe photos <b>cover</b> 2005-2020."
    r = owner.post("/tag/arriva/text", data={"csrf_token": _token(owner), "body": text})
    assert r.status_code == 302 and r.headers["Location"].endswith("/tag/arriva")

    page = visitor.get("/tag/arriva").get_data(as_text=True)
    assert "<p>Arriva ran many routes around Aalborg.<br>Mostly Volvo B10M.</p>" in page
    assert "The photos &lt;b&gt;cover&lt;/b&gt; 2005-2020." in page          # shown as text, never as HTML
    assert '<meta name="description" content="Arriva ran many routes around Aalborg. Mostly' in page
    ld = [json.loads(x) for x in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)]
    assert any(d.get("@type") == "CollectionPage" and d["name"] == "Arriva" for d in ld)
    assert "Edit the description" in owner.get("/tag/arriva").get_data(as_text=True)

    # emptying the box removes it
    owner.post("/tag/arriva/text", data={"csrf_token": _token(owner), "body": "   "})
    assert "topic-text" not in visitor.get("/tag/arriva").get_data(as_text=True)


def test_only_the_owner_can_write_and_only_for_real_topics(appmod):
    conn = _db(appmod)
    _tagged(conn, "Bus", "Movia")
    conn.close()
    appmod._topic_cache.clear()
    visitor = appmod.app.test_client()
    r = visitor.post("/tag/movia/text", data={"body": "spam"})
    assert r.status_code in (302, 400)                      # refused (not logged in / no form token)
    conn = appmod.get_db()
    assert conn.execute("SELECT COUNT(*) FROM topic_texts").fetchone()[0] == 0
    conn.close()
    owner = appmod.app.test_client()
    login(owner)
    assert owner.post("/tag/no-such-topic/text", data={"csrf_token": _token(owner), "body": "x"}).status_code == 404
    long = "x" * 9000
    owner.post("/tag/movia/text", data={"csrf_token": _token(owner), "body": long})
    conn = appmod.get_db()
    assert len(conn.execute("SELECT body FROM topic_texts").fetchone()[0]) == appmod.MAX_TOPIC_TEXT
    conn.close()


def test_tags_page_lists_biggest_topics_without_text_for_the_owner(appmod):
    conn = _db(appmod)
    for i in range(6):
        _tagged(conn, f"A{i}", "Big topic, Small topic" if i < 3 else "Big topic")
    conn.close()
    appmod._topic_cache.clear()
    owner = appmod.app.test_client()
    login(owner)
    html = owner.get("/tags").get_data(as_text=True)
    box = html[html.index("Topics waiting for a description"):html.index('class="topic-letters"')]
    assert box.index("Big topic") < box.index("Small topic") and "0 written so far" in box
    owner.post("/tag/big-topic/text", data={"csrf_token": _token(owner), "body": "About the big topic."})
    box = owner.get("/tags").get_data(as_text=True)
    box = box[box.index("Topics waiting for a description"):box.index('class="topic-letters"')]
    assert "Big topic" not in box and "1 written so far" in box
    assert "Topics waiting" not in appmod.app.test_client().get("/tags").get_data(as_text=True)
