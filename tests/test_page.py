"""The page and its script belong together: neither may name something that the other lacks."""

import asyncio
import re
from pathlib import Path

import pytest
from starlette.requests import Request

WEB = Path(__file__).parent.parent / "web"


@pytest.fixture
def page(gm):
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""})
    return asyncio.run(gm.index(request)).body.decode()


SCRIPT = (WEB / "app.js").read_text(encoding="utf-8")


def test_elements_exist_once(page):
    ids = re.findall(r'\bid="([\w-]+)"', page)
    assert len(ids) == len(set(ids))
    assert set(re.findall(r"\$\('([\w-]+)'\)", SCRIPT)) <= set(ids)
    assert set(re.findall(r'href="#i-(\w+)"', page)) <= {i[2:] for i in ids if i.startswith("i-")}


def test_actions_exist(page):
    listed = SCRIPT[SCRIPT.index("const ACTIONS"):]
    listed = listed[:listed.index("};")]
    for name in set(re.findall(r'data-(?:do|change)="(\w+)"', page + SCRIPT)):
        assert re.search(rf"\b{name}\b", listed), name


def test_values_have_a_place(page):
    places = set(re.findall(r'data-v="([\w-]+)"', page))
    assert set(re.findall(r"\bshow(?:Badge)?\('([\w-]+)'", SCRIPT)) <= places


def test_paths_exist(gm):
    paths = {route.path for route in gm.app.routes}
    for path in re.findall(r"(?:api\('(?:GET|POST)', |send\()'([\w/-]+)'", SCRIPT):
        assert "/api/" + path in paths, path


def test_nothing_comes_from_the_internet(page):
    style = (WEB / "app.css").read_text(encoding="utf-8")
    assert not re.findall(r'(?:src|href)="(?:https?:)?//|url\(|@import', page + style)
