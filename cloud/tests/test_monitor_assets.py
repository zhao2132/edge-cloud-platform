from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.monitor import install_monitor_routes


def test_headless_cloud_can_run_without_browser_build(tmp_path):
    app = FastAPI()
    install_monitor_routes(app, tmp_path)
    client = TestClient(app)
    assert client.get("/monitor/").status_code == 503
    assert client.get("/monitor/sdk/index.js").status_code == 503
    assert client.get("/monitor/.env").status_code == 404


def test_monitor_serves_only_browser_modules(tmp_path):
    ui = tmp_path / "apps/monitor"
    sdk = tmp_path / "sdk/typescript/dist"
    ui.mkdir(parents=True)
    sdk.mkdir(parents=True)
    (ui / "index.html").write_text("<title>Monitor</title>")
    (sdk / "index.js").write_text("export const v = 1;")
    (ui / "unrelated.txt").write_text("private")
    app = FastAPI()
    install_monitor_routes(app, tmp_path)
    client = TestClient(app)
    assert client.get("/").text == "<title>Monitor</title>"
    assert "javascript" in client.get("/monitor/sdk/index.js").headers["content-type"]
    assert client.get("/monitor/unrelated.txt").status_code == 404


def test_management_is_available_without_building_the_consumer_sdk(tmp_path):
    ui = tmp_path / "apps/monitor"
    ui.mkdir(parents=True)
    (ui / "manage.html").write_text("<title>Management</title>")
    (ui / "management.js").write_text("export {};")
    (ui / "management.css").write_text("body { margin: 0; }")
    app = FastAPI()
    install_monitor_routes(app, tmp_path)
    client = TestClient(app)
    response = client.get("/manage/")
    assert response.text == "<title>Management</title>"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert "javascript" in client.get("/manage/management.js").headers["content-type"]
    assert "text/css" in client.get("/manage/management.css").headers["content-type"]
    assert client.get("/manage/.env").status_code == 404


def test_language_module_is_shared_by_both_pages(tmp_path):
    ui = tmp_path / "apps/monitor"
    ui.mkdir(parents=True)
    (ui / "i18n.js").write_text("export const supported = ['zh-CN', 'en-US'];")
    app = FastAPI()
    install_monitor_routes(app, tmp_path)
    client = TestClient(app)
    live = client.get("/monitor/i18n.js")
    management = client.get("/manage/i18n.js")
    assert live.status_code == management.status_code == 200
    assert live.content == management.content
    assert "javascript" in live.headers["content-type"]
