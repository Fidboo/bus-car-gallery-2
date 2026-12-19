"""What Google gets for old duplicate / search addresses, and no template filler text."""
import re

from test_multi_album import _db, _image


def test_empty_search_redirects_to_the_clean_page(appmod):
    c = appmod.app.test_client()
    r = c.get("/category/bus?q=&page=3")
    assert r.status_code == 301 and r.headers["Location"].endswith("/category/bus?page=3")
    r = c.get("/category/bus?q=")
    assert r.status_code == 301 and r.headers["Location"].endswith("/category/bus")
    assert c.get("/albums?q=%20").status_code == 301


def test_real_search_pages_are_noindex(appmod):
    conn = _db(appmod)
    _image(conn, "Scania 748")
    conn.close()
    c = appmod.app.test_client()
    for url in ("/category/bus?q=748", "/albums?q=trip"):
        assert '<meta name="robots" content="noindex, follow">' in c.get(url).get_data(as_text=True), url
    assert 'name="robots"' not in c.get("/category/bus").get_data(as_text=True)


def test_photo_page_has_no_template_filler_and_clean_canonical(appmod):
    conn = _db(appmod)
    iid = _image(conn, "2008' MAN Lion's Coach")
    conn.execute("UPDATE images SET caption = 'Aalborg busstation', tags = 'MAN, coach' WHERE id = ?", (iid,))
    conn.commit()
    conn.close()
    c = appmod.app.test_client()
    html = c.get(f"/image/{iid}?album=53", follow_redirects=True).get_data(as_text=True)
    assert "is one of" not in html and "a personal collection of vehicle photos" not in html.split("<body")[0]
    assert '<meta name="description" content="Aalborg busstation">' in html
    canon = re.search(r'<link rel="canonical" href="([^"]+)"', html).group(1)
    assert canon.endswith(f"/image/{iid}-2008-man-lion-s-coach") and "?" not in canon
