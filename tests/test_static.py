import hashlib
import json
import os
import re
import shutil
import subprocess

import pytest

from push_site import __version__
from push_site.app import STATIC
from tests.helpers import payload, signed


def run_js(functions, script):
    """What `script` prints, as JSON, after these functions of app.js."""
    if not shutil.which("node") and "CI" not in os.environ:  # on CI its tests fail, so none is silently left out
        pytest.skip("needs node")
    js = (STATIC / "app.js").read_text()
    source = [re.search(rf"^(async )?function {name}\(.*?^}}", js, re.M | re.S)[0] for name in functions]
    result = subprocess.run(["node", "--input-type=module", "-e", "\n".join([*source, script])],
                            capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


async def test_manifest_and_icons(site):
    resp = await site.get("/manifest.webmanifest")
    assert resp.status == 200 and resp.content_type == "application/manifest+json"
    manifest = json.loads(await resp.text())
    assert manifest["display"] == "standalone" and manifest["start_url"] == "/"
    for icon in manifest["icons"]:
        resp = await site.get(icon["src"])
        assert resp.status == 200 and resp.content_type == "image/png"
        assert "default-src 'self'" in resp.headers["Content-Security-Policy"]
        assert "camera=()" in resp.headers["Permissions-Policy"]


async def test_static_files_cannot_escape_their_directory(site):
    for path in ("/static/../app.py", "/static/%2e%2e/app.py", "/static/..%2fapp.py"):
        assert (await site.get(path)).status in (403, 404), path


async def test_service_worker_is_served_from_the_root_uncached(site):
    resp = await site.get("/sw.js")
    assert resp.status == 200 and resp.content_type == "text/javascript"
    assert resp.headers["Cache-Control"] == "no-cache"
    assert "showNotification" in await resp.text()


async def test_page_and_its_assets(site):
    resp = await site.get("/")
    assert resp.status == 200 and resp.content_type == "text/html"
    html = await resp.text()
    assert "<script>" not in html and "style=" not in html  # the CSP allows neither inline
    for path, kind in (("/static/app.js", "application/javascript"), ("/static/app.css", "text/css")):
        resp = await site.get(path)
        assert resp.status == 200 and kind in resp.content_type.replace("text/javascript", "application/javascript")
        assert resp.headers["Cache-Control"] == "no-cache"


async def test_versions_are_only_shown_once_signed_in(site):
    await site.post("/ingest", **signed(payload(monitor_version="1.1.0")))
    html = await (await site.get("/")).text()
    assert __version__ not in html and "1.1.0" not in html and "{{" not in html
    assert html.index('id="app"') < html.index('id="version"')


async def test_page_shows_the_monitors_health(site):
    html = await (await site.get("/")).text()
    assert 'id="status-health"' in html


def test_what_the_page_says_of_health_and_versions():
    shown = run_js(["healthText", "showVersion", "loadStatus", "statusFailed", "showApp"], """
      let siteVersion = "", statusReceived = null, signedIn, reply, beamRow, instrumentRow;
      const nodes = {}, document = { activeElement: { dataset: {} } };
      const $ = (id) => nodes[id] ??= { classList: { add() {}, toggle() {} } };
      const api = async () => reply, clock = String, updateRows = () => {}, pollStatus = () => {};
      const loadTopics = async () => {}, refreshPush = loadTopics, loadPrefs = loadTopics, loadFeed = loadTopics;
      const load = async (beam, stale) => {
        reply = { status: { beams: [], instruments: [], mcr: { news: "" }, health: { beam }, monitor_version: "1.4.0" },
                  received_at: 0, age: 0, stale };
        await loadStatus();
        return [$("status-health").textContent, $("status-health").hidden];
      };
      await showApp({ label: "", version: "2.1.0" });
      const versions = [$("version").textContent];
      const loaded = [await load("error", false), await load("connected", false), await load("error", true)];
      versions.push($("version").textContent);
      await load("error", false);
      statusFailed({});
      console.log(JSON.stringify({
        health: [["connected", "connected"], ["disconnected", "connected"], ["reconnecting", "connected"],
                 ["connected", "error"], ["error", "error"], ["connected", "disabled"]]
          .map(([beam, mcr]) => healthText({ beam, mcr })).concat(healthText({})),
        diamond: [["connected", "error"], ["disconnected", "connected"], ["error", "reconnecting"], ["connected", "unknown"]]
          .map(([beam, diamond]) => healthText({ beam, diamond })),
        versions, loaded, hidden: $("status-health").hidden,
      }));
    """)
    beam = "The monitor has lost its beam and instrument data, so it can't send beam or run notifications until that's back."
    mcr = "The monitor can't read the MCR news."
    assert shown["health"] == ["", beam, beam, mcr, f"{beam} {mcr}", "", ""]
    diamond = "The monitor has lost its Diamond beam data, so it can't send Diamond notifications until that's back."
    assert shown["diamond"] == [diamond, beam, f"{beam} {diamond}", ""]
    assert shown["loaded"] == [[beam, False], ["", True], ["", True]]  # down, healthy and stale
    assert shown["versions"] == ["ISIS Push Site v2.1.0", "ISIS Push Site v2.1.0 · ISIS Beam Monitor v1.4.0"]
    assert shown["hidden"] is True  # once the site can't be reached


def test_a_beams_current_is_shown_in_its_unit():
    shown = run_js(["beamRow", "powerClass"], """
      const el = (tag, props, ...children) => children.join(""), sparkline = () => "";
      const beam = { name: "TS1", current: 152.34, power: "high", since: null };
      console.log(JSON.stringify([beam, { ...beam, unit: "mA" }].map(beamRow)));
    """)
    assert [row.split()[-2:] for row in shown] == [["152.3", "µA"], ["152.3", "mA"]]


def test_a_beams_mode_is_shown_after_its_since_if_it_has_one():
    shown = run_js(["beamRow", "powerClass"], """
      const el = (tag, props, ...children) => props.textContent ?? children.join(""), sparkline = () => "";
      const time = () => "12:00";
      const beam = { name: "Diamond", current: 300.1, power: "high", since: "x", unit: "mA" };
      console.log(JSON.stringify([beam, { ...beam, mode: null }, { ...beam, mode: "User" },
                                  { ...beam, mode: "<b>", since: null }].map(beamRow)));
    """)
    without = "Diamondhigh 300.1 mA since 12:00"
    assert shown == [without, without, f"{without} · mode: User", "Diamondhigh 300.1 mA · mode: <b>"]


def test_the_page_loads_and_saves_the_quiet_hours_switches():
    saved = run_js(["loadPrefs", "savePrefs"], """
      const TIMEZONE = "Europe/London", topics = [], nodes = {}, document = { querySelectorAll: () => [] };
      const $ = (id) => nodes[id] ??= { replaceChildren() {} }, el = () => {};
      let stored;
      const api = async (method, path, body) => body ? void (stored = body) : stored;
      const quiet = { start: "22:00", end: "07:00", timezone: TIMEZONE, warnings_only: true }, saved = [];
      for (const chosen of [{}, { monitor: true }, { monitor: false }]) {
        stored = { topics: [], quiet: { ...quiet, ...chosen } };
        await loadPrefs();
        await savePrefs({ preventDefault() {} });
        saved.push(stored.quiet);
      }
      console.log(JSON.stringify(saved));
    """)
    quiet = {"start": "22:00", "end": "07:00", "timezone": "Europe/London", "warnings_only": True}
    assert saved == [{**quiet, "monitor": on} for on in (True, True, False)]  # on if it was never chosen


def test_the_page_saves_which_topics_it_showed():
    saved = run_js(["savePrefs"], """
      const boxes = [{ value: "TS1", checked: true }, { value: "Monitor", checked: false }], TIMEZONE = "UTC";
      const document = { querySelectorAll: (which) => which === "input[name=topic]" ? boxes : null };
      const $ = () => ({}), api = async (method, path, body) => console.log(JSON.stringify(body));
      await savePrefs({ preventDefault() {} });
    """)
    assert saved == {"topics": ["TS1"], "offered": ["TS1", "Monitor"], "quiet": None}


async def test_the_quiet_hours_switches_are_on_until_chosen(site):
    html = await (await site.get("/")).text()
    for name in ("quiet-warnings", "quiet-monitor"):
        box = re.search(rf'<input type="checkbox" id="{name}"([^>]*)>', html)
        assert box and box[1].split() == ["checked"]


async def test_feed_tabs_come_from_the_topics_not_the_markup(site):
    html = await (await site.get("/")).text()
    js = await (await site.get("/static/app.js")).text()
    assert 'id="tabs"' in html and 'type="radio"' not in html
    assert '"/api/topics"' in js and "showTab" in js


async def test_page_has_a_status_section_that_polls_the_status(site):
    html = await (await site.get("/")).text()
    js = await (await site.get("/static/app.js")).text()
    assert 'id="status"' in html and html.index('id="status"') < html.index('id="prefs"')  # at the top
    assert '"/api/status"' in js and "createElementNS" in js  # the sparkline is built, not inline markup


async def test_the_assets_urls_change_with_their_contents(site):
    html = await (await site.get("/")).text()
    assets = [await (await site.get(f"/static/{name}")).read() for name in ("app.js", "app.css")]
    release = hashlib.sha256(b"".join(assets)).hexdigest()[:12]
    assert f'href="/static/app.css?v={release}"' in html and f'src="/static/app.js?v={release}"' in html
    assert (await site.get(f"/static/app.js?v={release}")).status == 200
