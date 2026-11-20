"""Loopback CRM stub for real, signed webhook deliveries."""
import argparse
import hashlib
import hmac
import json
import os
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock
from uuid import UUID

ENVELOPE = {"schema_version", "event_id", "event_type", "tenant_id", "occurred_at", "data"}
FIELDS = {"booking_id", "public_number", "revision", "service", "status", "visit_day", "allocations",
          "start_at", "end_at", "total_amount", "prepay_amount", "currency", "amount_unit"}
RESOURCE_FIELDS = {"visit_type", "resource_ids"}
ALLOCATION = {"resource", "start", "end", "buffer_end"}
EVENTS = {"booking.created", "booking.confirmed", "booking.cancelled", "booking.rescheduled"}


class Inbox:
    def __init__(self):
        self._events = {}
        self._bookings = {}
        self._lock = Lock()

    def accept(self, event, identity):
        tenant = event["tenant_id"]
        event_key = tenant, event["event_id"]
        data = event["data"]
        booking_key = tenant, data["booking_id"]
        with self._lock:
            if event_key in self._events:
                if self._events[event_key] != identity:
                    return 409
                return 200
            self._events[event_key] = identity
            old = self._bookings.get(booking_key)
            if old is None or data["revision"] > old["revision"]:
                self._bookings[booking_key] = data
            return 200

    def bookings(self):
        with self._lock:
            return [row.copy() for row in self._bookings.values()]


def valid(event, headers):
    if not isinstance(event, dict) or set(event) != ENVELOPE:
        return False
    data = event["data"]
    if (not isinstance(data, dict) or set(data) not in (FIELDS, FIELDS | RESOURCE_FIELDS)
            or event["schema_version"] != 1 or event["event_type"] not in EVENTS
            or event["event_id"] != headers.get("X-Event-Id") or event["tenant_id"] != headers.get("X-Tenant-Id")
            or not isinstance(event["tenant_id"], str) or not event["tenant_id"]
            or type(data["revision"]) is not int or data["revision"] < 1
            or type(data["public_number"]) is not int or data["public_number"] < 1):
        return False
    try:
        UUID(event["event_id"])
        UUID(data["booking_id"])
    except (ValueError, AttributeError, TypeError):
        return False
    strings = ("service", "status", "visit_day", "currency", "amount_unit")
    if any(not isinstance(data[key], str) for key in strings):
        return False
    if "visit_type" in data and (data["visit_type"] not in ("bathhouse", "cottage", "joint")
                                 or not isinstance(data["resource_ids"], list)
                                 or any(key not in ("bathhouse", "cottage") for key in data["resource_ids"])):
        return False
    if any(data[key] is not None and not isinstance(data[key], str) for key in ("start_at", "end_at")):
        return False
    if any(data[key] is not None and type(data[key]) is not int for key in ("total_amount", "prepay_amount")):
        return False
    return isinstance(data["allocations"], list) and all(
        isinstance(item, dict) and set(item) == ALLOCATION and all(isinstance(v, str) for v in item.values())
        for item in data["allocations"]
    )


def make_server(port, secret, *, cert=None, key=None):
    inbox = Inbox()
    shared = secret.encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            if self.path != "/webhooks":
                self.send_response(404)
                self.end_headers()
                return
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                size = 0
            if not 0 < size <= 65536:
                self.send_response(413)
                self.end_headers()
                return
            body = self.rfile.read(size)
            expected = ("sha256=" + hmac.new(shared, body, hashlib.sha256).hexdigest()).encode()
            supplied = self.headers.get("X-Signature-256", "").encode()
            if not hmac.compare_digest(expected, supplied):
                status = 401
            else:
                try:
                    event = json.loads(body)
                    status = inbox.accept(event, hashlib.sha256(body).digest()) if valid(event, self.headers) else 422
                except (ValueError, TypeError):
                    status = 422
            self.send_response(status)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    if cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    return server, inbox


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8088)
    parser.add_argument("--cert")
    parser.add_argument("--key")
    args = parser.parse_args()
    if bool(args.cert) != bool(args.key):
        parser.error("--cert and --key are required together")
    server, _ = make_server(args.port, os.environ["B2B_WEBHOOK_SECRET"], cert=args.cert, key=args.key)
    with server:
        server.serve_forever()


if __name__ == "__main__":
    main()
