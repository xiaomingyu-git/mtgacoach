"""Run a loopback service owned by the Electron main process."""

import json
import os
import secrets
import sys
from threading import Thread
from wsgiref.simple_server import WSGIRequestHandler, make_server

from mtga_replay_coach.web_app import ThreadingWSGIServer, create_app


class DesktopServer(ThreadingWSGIServer):
    # Finish in-flight imports and exports before closing the server.
    daemon_threads = False


class DesktopRequestHandler(WSGIRequestHandler):
    timeout = 30

    def log_request(self, code="-", size="-"):
        pass


def main():
    token = os.environ.pop("REPLAYCOACH_DESKTOP_TOKEN").encode("ascii")
    app = create_app()
    app.card_art.warm_up()

    def authenticated_app(environ, start_response):
        supplied_token = environ.get("HTTP_X_REPLAYCOACH_TOKEN", "").encode("latin-1")
        if not secrets.compare_digest(supplied_token, token):
            start_response("403 Forbidden", [("Content-Type", "text/plain")])
            return [b"Forbidden"]
        return app(environ, start_response)

    with make_server(
        "127.0.0.1", 0, authenticated_app, DesktopServer, DesktopRequestHandler
    ) as server, app.live_import.running():
        def stop_when_parent_exits():
            sys.stdin.buffer.read()
            app.stop_ai_analysis()
            server.shutdown()

        Thread(target=stop_when_parent_exits, daemon=True).start()
        print(json.dumps({"port": server.server_port}), flush=True)
        server.serve_forever(poll_interval=0.2)


if __name__ == "__main__":
    main()
