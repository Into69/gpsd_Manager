import asyncio

from starlette.requests import Request


def test_version_in_title_bar(gm):
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""})
    page = asyncio.run(gm.index(request)).body.decode()
    assert f"<title>GPSD Manager {gm.__version__}</title>" in page
    assert f"v{gm.__version__}</span></h1>" in page
