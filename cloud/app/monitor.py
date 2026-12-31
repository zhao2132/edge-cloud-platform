"""Serve the live monitor and account management page from the cloud origin."""
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse


def install_monitor_routes(app: FastAPI, repo: Path) -> None:
    ui = repo / "apps" / "monitor"
    sdk = repo / "sdk" / "typescript" / "dist"
    files = {name: ui / name for name in ("index.html", "monitor.js", "monitor.css", "command-panel.js", "i18n.js")}
    files.update({f"sdk/{name}": sdk / name for name in ("index.js", "types.js", "stream.js")})
    management_files = {name: ui / name for name in (
        "manage.html", "management.css", "management.js", "api-keys.js", "unknown-commands.js", "i18n.js",
        "bike-prompt.js",
    )}
    headers = {
        "Cache-Control": "no-cache",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        ),
    }

    @app.get("/", include_in_schema=False)
    def landing():
        return RedirectResponse("/monitor/")

    @app.get("/monitor/{asset:path}", include_in_schema=False)
    def monitor(asset: str):
        path = files.get(asset or "index.html")
        if path is None:
            raise HTTPException(404, "Monitor asset not found")
        if not path.is_file() or (path == ui / "index.html" and not (sdk / "index.js").is_file()):
            return PlainTextResponse(
                "Monitor assets unavailable. From the repository root run:\n"
                "npm --prefix sdk/typescript ci && npm --prefix sdk/typescript run build\n",
                status_code=503, headers={"Cache-Control": "no-store"},
            )
        return send_asset(path)

    def send_asset(path: Path | None):
        if path is None or not path.is_file():
            raise HTTPException(404, "Page asset not found")
        mime = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}
        return FileResponse(path, media_type=mime[path.suffix], headers=headers)

    @app.get("/manage/{asset:path}", include_in_schema=False)
    def management(asset: str):
        return send_asset(management_files.get(asset or "manage.html"))
