"""Loopback HTTP transport for the booking example."""
from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from agentops_harness.domain import WriteRequest
from agentops_harness.errors import DomainError, ErrorClass
from agentops_harness.recovery import ReadBackResolver

from .domain import DOMAIN
from .world import RemoteBookingWorld


@contextmanager
def serve_booking(world: RemoteBookingWorld):
    """Run the example service on a private loopback port."""
    routes = {
        "/record": world.get_record,
        "/resource": world.get_resource,
        "/person": world.get_person,
        "/policies": world.search_policies,
        "/operation": world.get_operation,
        "/snapshot": world.snapshot_state,
        "/change": lambda **payload: world.apply_change(WriteRequest(**payload)),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            route = routes.get(self.path)
            if route is None:
                self.send_error(404)
                return
            args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            try:
                response = route(**args)
            except DomainError as error:
                if error.rule_id == "REMOTE-RESPONSE-LOST":
                    self.close_connection = True
                    return
                self.send_error(503)
                return
            data = json.dumps(response).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


class HttpBookingWorld:
    domain = DOMAIN

    def __init__(self, url: str):
        self.url = url
        self.resolver = ReadBackResolver()

    def _request(self, path: str, **payload):
        req = Request(self.url + path, data=json.dumps(payload).encode("utf-8"),
                      headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urlopen(req, timeout=3) as response:
                return json.load(response)
        except HTTPError as error:
            with error:
                raise DomainError(ErrorClass.TRANSIENT, "Booking service unavailable") from error

    def get_record(self, record_id: str):
        return self._request("/record", record_id=record_id)

    def get_resource(self, resource_id: str):
        return self._request("/resource", resource_id=resource_id)

    def get_person(self, person_id: str):
        return self._request("/person", person_id=person_id)

    def search_policies(self, query: str, limit: int = 5):
        return self._request("/policies", query=query, limit=limit)

    def get_operation(self, operation_id: str):
        return self._request("/operation", operation_id=operation_id)

    def snapshot_state(self, record_id: str):
        return self._request("/snapshot", record_id=record_id)

    def apply_change(self, req: WriteRequest):
        def committed_receipt(operation_id: str):
            op = self.get_operation(operation_id)
            if op and op["operation_id"] == operation_id and op["status"] == "committed":
                return {"ok": True, "operation": op, "result": op["result"],
                        "deduplicated": True}
            return None

        resolution = self.resolver.run(
            intent=req.operation_id, tool_name="apply_change", invoke=self._request,
            args=("/change",), kwargs=asdict(req), lookup_commit=committed_receipt,
        )
        if resolution.resolved:
            return resolution.result
        return {"ok": False, "error_class": ErrorClass.UNKNOWN.value, "retryable": False,
                "rule_id": "REMOTE-RESULT-UNKNOWN", "message": "写入结果未知，请人工核对"}
