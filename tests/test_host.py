"""A host that is not GitHub: it stores the items itself and reaches the engine as the program,
as the service and, with `KEEL_IMAGE` set, as the image. All must answer alike."""

from __future__ import annotations

import ast
import contextlib
import http.client
import io
import json
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from keel import serve
from keel.config import default_config
from keel.engine.decide import EVENTS, KNOWN_STATES, PARTS_LIMIT
from keel.schema import problems

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "cli" / "keel-engine"
PAGE = ROOT / "keel" / "engine" / "README.md"
IMAGE = os.environ.get("KEEL_IMAGE")
NOW = "2026-01-01T09:00:00Z"
# Text of a request that no answer may repeat.
MARK = "zzMARKzz"


def settings():
    config = default_config()
    config["accept"]["auto"] = True
    return config


def encoded(request):
    return json.dumps(request, ensure_ascii=False).encode()


def page_examples():
    text = PAGE.read_text(encoding="utf-8")
    return [json.loads(found) for found in re.findall(r"^```json\n(.*?)^```", text, re.M | re.S)]


class Program:
    """The engine as a program that runs once for each request."""

    def __init__(self, *command):
        self.command = command or (sys.executable, "-P", str(ENGINE))

    def run(self, call, body):
        return subprocess.run([*self.command, call], input=body, capture_output=True, check=False)

    def __call__(self, call, body):
        done = self.run(call, body)
        if done.returncode:
            raise AssertionError(done.stderr.decode(errors="replace"))
        return done.stdout


class Service:
    """The engine over the network."""

    def __init__(self, port):
        self.port = port

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        with contextlib.closing(connection):
            connection.request(method, path, body, headers or {})
            found = connection.getresponse()
            return found.status, found.read()

    def __call__(self, call, body):
        status, data = self.request("POST", f"/{call}", body)
        if status != 200:
            raise AssertionError(f"{status}: {data!r}")
        return data

    def raw(self, data):
        """Send bytes as they are, and read all that comes back."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=60) as sock:
            sock.sendall(data)
            return b"".join(iter(lambda: sock.recv(65536), b""))


@contextlib.contextmanager
def served():
    """`keel-engine serve` in a process of its own, which must write nothing but its address."""
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(
            [sys.executable, "-P", str(ENGINE), "serve", "127.0.0.1:0"],
            stdout=subprocess.PIPE,
            stderr=errors,
        )
        try:
            line = process.stdout.readline().decode().strip()
            found = re.fullmatch(r"listening on http://127\.0\.0\.1:(\d+)", line)
            if not found:
                raise AssertionError(f"the service did not start: {line!r}")
            yield Service(int(found[1]))
        finally:
            process.terminate()
            code = process.wait(timeout=20)
            process.stdout.close()
        errors.seek(0)
        written = errors.read()
    if written or (os.name != "nt" and code):  # Windows cannot ask a process to end
        raise AssertionError(f"the service ended with {code}: {written!r}")


def docker(*args):
    done = subprocess.run(["docker", *args], capture_output=True, encoding="utf-8", check=False)
    if done.returncode:
        raise AssertionError(done.stderr)
    return done.stdout.strip()


@contextlib.contextmanager
def image_served():
    """The image with its default command."""
    box = docker("run", "--detach", "--read-only", "--publish", "127.0.0.1::8080", IMAGE)
    try:
        port = int(docker("port", box, "8080").splitlines()[0].rsplit(":", 1)[1])
        service = Service(port)
        for _ in range(100):
            try:
                service.request("GET", "/health")
                break
            except (OSError, http.client.HTTPException):
                time.sleep(0.1)
        yield service
        health = json.loads(docker("inspect", "-f", "{{json .Config.Healthcheck.Test}}", box))
        docker("exec", box, *health[1:])
        docker("stop", box)
        ended = docker("inspect", "-f", "{{.State.ExitCode}}", box)
        if ended != "0":
            raise AssertionError(f"the image ended with {ended}: {docker('logs', box)}")
    finally:
        docker("rm", "--force", box)


@contextlib.contextmanager
def every_way():
    """Each way into the engine, by name."""
    with served() as service:
        ways = {"program": Program(), "service": service}
        if not IMAGE:
            yield ways
            return
        run = ("docker", "run", "--rm", "-i", "--network", "none", "--read-only", IMAGE)
        with image_served() as image_service:
            yield {**ways, "image": Program(*run), "image service": image_service}


class Host:
    """An application with a store of its own, in memory."""

    def __init__(self, test, way):
        self.test, self.way = test, way
        self.items, self.answers = {}, []

    def call(self, call, request):
        data = self.way(call, encoded(request))
        self.answers.append(data)
        return json.loads(data)

    def send(self, item, event, state, *actions, **start):
        """Send `event` about `item` and store what comes back, then check the new state and the
        actions, each written as its kind or as `kind:stage`."""
        record = self.items.get(item)
        request = {"event": {"now": NOW, **event}, "config": settings()}
        if record:
            request["state"] = record["state"]
        else:
            request.update(item=item, **start)
        found = self.call("step", request)
        old = record["state"]["revision"] if record else 0
        self.test.assertIn(found["state"]["revision"], (old, old + 1), "a write on an old revision")
        self.items[item] = found
        done = [":".join(filter(None, (a["kind"], a.get("stage")))) for a in found["actions"]]
        self.test.assertEqual((found["state"]["state"], done), (state, list(actions)), event)
        return found["state"]

    def resumed(self, item):
        """What the engine says is next for `item` once its wait is over."""
        config = {"autopilot": {"enabled": False, "max_parallel": 1}}
        stored = [{"item": key, "state": record["state"]} for key, record in self.items.items()]
        request = {"now": "2026-01-01T10:00:00Z", "items": stored, "config": config}
        [step] = self.call("next", request)["next"]
        self.test.assertEqual(step["item"], item)
        return step["event"]


def command(name, **fields):
    return {"type": "command", "command": name, "at": NOW, **fields}


def planned(**fields):
    """A whole plan, as the schema of the stage asks for it."""
    mechanism = {"problem": "p", "today": "a", "action": "improve", "kind": "logic", "how": "h"}
    plan = {"status": "ready", "summary": "Sửa", "mechanisms": [mechanism], "profile": ""}
    lists = ("changes", "assumptions", "questions", "implementation_notes", "protected", "parts")
    return {"type": "plan_done", "plan": {**dict.fromkeys(lists, []), **plan, **fields}}


def round_done(version):
    return {"type": "round_done", "status": "done", "change": "đổi-1", "version": version}


def verified(version, passed=True, verdict="approve", findings=()):
    return {
        "type": "verify_done",
        "version": version,
        "checksPassed": passed,
        "review": {
            "verdict": verdict,
            "summary": "Đã xem",
            "findings": list(findings),
            "mechanisms": [{"problem": "p", "solved_by": "a"}],
        },
        "reviewComplete": True,
        "protected": [],
    }


def failed(kind, **fields):
    return {"type": "error", "errorKind": kind, "message": "Lỗi", **fields}


CHECK = "run_checks_and_review"


def story(test, host):
    """The life of a few items, with the state and the actions after each step."""
    item, title = "DỰ-ÁN/1", "Sửa lỗi đăng nhập 🐛"
    send = host.send
    state = send(item, command("plan"), "planning", "run_agent:plan", title=title)
    test.assertEqual((state["item"], state["title"], state["partOf"]), (item, title, None))
    # A person asked for the plan, so it waits for their yes.
    send(item, {**planned(), "autopilot": True}, "awaiting_approval")
    note = "Giữ API cũ"
    send(item, command("go", note=note), "working", "run_agent:implement")
    send(item, failed("usage_limit", stage="implement"), "working")
    send(item, host.resumed(item), "working", "run_agent:implement")
    test.assertEqual(host.items[item]["actions"][0]["note"], note)
    send(item, round_done("v1"), "checking", CHECK)
    send(item, verified("v1", passed=False), "fixing", "run_agent:fix")
    send(item, round_done("v2"), "checking", CHECK)
    blocking = [{"severity": "blocking", "title": "Sai", "location": "a:1", "body": "b"}]
    review = verified("v2", verdict="request_changes", findings=blocking)
    state = send(item, review, "fixing", "run_agent:fix")
    test.assertEqual((state["fixRounds"], state["lastFindings"]), (2, blocking))
    send(item, round_done("v3"), "checking", CHECK)
    send(item, verified("v3"), "accepting", "accept")
    send(item, {"type": "moved", "conflicts": True}, "fixing", "run_agent:fix")
    send(item, round_done("v4"), "checking", CHECK)
    state = send(item, failed("transient", stage="review"), "checking")  # a lost run
    wait = {"kind": "retry", "until": "2026-01-01T09:15:00Z", "stage": "review"}
    test.assertEqual((state["wait"], state["note"]), (wait, note))
    send(item, host.resumed(item), "reviewing", CHECK)
    state = send(item, failed("usage_limit", stage="review"), "reviewing")
    wait = (state["wait"]["kind"], state["wait"]["until"])
    test.assertEqual(wait, ("usage_limit", "2026-01-01T09:30:00Z"))
    send(item, host.resumed(item), "reviewing", CHECK)
    send(item, verified("v4"), "accepting", "accept")
    state = send(item, {"type": "accepted"}, "accepted")
    test.assertEqual((state["version"], state["wait"]), ("v4", None))

    whole, title = "задача-2", "Большая работа"
    send(whole, command("plan"), "planning", "run_agent:plan", title=title)
    parts = [{"title": "Часть 1", "body": "a", "needs": []}]
    parts.append({"title": "Часть 2", "body": "b", "needs": [1]})
    send(whole, planned(parts=parts), "needs_person", "notify")
    state = send(whole, command("split"), "split", "create_parts")
    # What `create_parts` asks of the host: items of their own, whose ids the whole one keeps.
    for number, part in enumerate(state["plan"]["parts"], 1):
        child = f"{whole}.{number}"
        state["parts"].append(child)
        start = {"title": part["title"], "partOf": whole}
        found = send(child, command("go"), "working", "run_agent:implement", **start)
        test.assertEqual((found["partOf"], found["title"]), (whole, part["title"]))
    test.assertEqual(host.items[whole]["state"]["parts"], [f"{whole}.1", f"{whole}.2"])

    send(f"{whole}.2", {"type": "closed"}, "closed")  # dropped
    state = host.items[f"{whole}.2"]["state"]
    send(f"{whole}.2", round_done("late"), "closed")
    test.assertEqual(host.items[f"{whole}.2"]["state"], state)


PROMPT = {"stage": "plan", "context": {"title": "Sửa lỗi 🐛", "body": "b"}}


class HostTests(unittest.TestCase):
    def test_every_way_into_the_engine_answers_a_host_alike(self):
        with every_way() as ways:
            answers = {}
            for name, way in ways.items():
                with self.subTest(way=name):
                    host = Host(self, way)
                    story(self, host)
                    host.call("next", page_examples()[2])
                    host.call("prompt", PROMPT)
                    answers[name] = host.answers
                    told = json.loads(host.answers[-1])
                    self.assertIn(PROMPT["context"]["title"], told["prompt"])
                    # A host that writes its own prompts gets the same standard and form.
                    self.assertIn(told["standard"], told["prompt"])
                    self.assertEqual(problems(planned()["plan"], told["schema"]), [])
            for name, found in answers.items():
                with self.subTest(way=name):
                    self.assertEqual(found, answers["program"])

    def test_the_examples_of_the_page_are_true(self):
        step, stepped, asked, following = page_examples()
        with every_way() as ways:
            for name, way in ways.items():
                with self.subTest(way=name):
                    self.assertEqual(json.loads(way("step", encoded(step))), stepped)
                    self.assertEqual(json.loads(way("next", encoded(asked))), following)

    def test_the_page_names_every_event_state_and_action(self):
        source = (ROOT / "keel" / "engine" / "decide.py").read_text(encoding="utf-8")
        actions = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if getattr(key, "value", None) == "kind" and isinstance(value, ast.Constant):
                        actions.add(value.value)
        self.assertIn("accept", actions)
        text = PAGE.read_text(encoding="utf-8")
        for name in (*EVENTS, *KNOWN_STATES, *actions):
            with self.subTest(name=name):
                self.assertIn(f"`{name}`", text)
        self.assertIn(f"2 to {PARTS_LIMIT} parts", text)


def refused_requests():
    """A call and a body that the engine does not take, with what its sentence says."""
    good = page_examples()[0]
    event = good["event"]

    def step(**changes):
        return "step", encoded({**good, **changes})

    def following(item=None, **autopilot):
        settings = {"autopilot": {"enabled": True, "max_parallel": 1, **autopilot}}
        return "next", encoded({"items": [{"item": 1, **(item or {})}], "config": settings})

    deep = b'{"stage": "plan", "context": ' + b"[" * 100_000 + b"]" * 100_000 + b"}"
    return [
        ("step", f'{{"{MARK}": '.encode(), "not JSON: line 1, column"),
        ("step", b"\xff" + MARK.encode(), "not UTF-8"),
        ("prompt", deep, "nested too deeply"),
        ("step", encoded([MARK]), "request must be an object"),
        (*step(event={**event, "type": MARK}), "request.event.type must be one of 'command'"),
        (*step(event={**event, "command": MARK}), "request.event.command must be one of"),
        (*step(event={"type": "plan_done", "plan": MARK}), "request.event.plan must be an object"),
        (*step(event={"type": "plan_done", "plan": {MARK: 1}}), "plan.mechanisms is missing"),
        (*step(event=planned(mechanisms=[{"action": MARK}])), "action must be one of 'improve'"),
        (*step(event={"type": "round_done", "status": MARK}), "status must be one of 'done'"),
        (*step(event=verified("v", verdict=MARK)), "review.verdict must be one of 'approve'"),
        (*step(event={"type": "refused"}), "request.event.message is missing"),
        (*step(event={"type": "verify_done"}), "request.event.protected is missing"),
        (*step(config={**settings(), "accept": {"auto": MARK}}), "accept.auto must be a boolean"),
        (*step(config={}), "request.config.usage_limit is missing"),
        (*step(title=7, item=[MARK]), "request.item must be an integer or a string"),
        (*step(partOf=[MARK]), "request.partOf must be an integer or a string or null"),
        (*step(state={"state": MARK}), "request.state.state must be one of 'new'"),
        (*step(event={**event, "note": {MARK: 1}}), "request.event.note must be a string"),
        (*following({"item": [MARK]}), "item must be an integer or a string"),
        (*following({"held": MARK}), "held must be a boolean"),
        (*following({"state": {"state": MARK}}), "state.state must be one of 'new'"),
        (*following({"event": {"type": MARK}}), "event.type must be one of 'command'"),
        (*following(max_parallel=MARK), "max_parallel must be an integer"),
        # Past the checks, where an exception would quote it.
        ("prompt", encoded({"stage": MARK, "context": {}}), "request.stage must be one of"),
        ("prompt", encoded({"stage": "plan", "context": MARK}), "context must be an object"),
        ("prompt", encoded({"stage": "plan", "context": {"checks": [MARK]}}), "could not answer"),
    ]


class RefusalTests(unittest.TestCase):
    def assert_refusal(self, found, status, about=""):
        self.assertEqual(found[0], status, found)
        self.assertEqual(list(json.loads(found[1])), ["error"])
        self.assertIn(about, json.loads(found[1])["error"])
        self.assertNotIn(MARK.encode(), found[1])

    def test_the_program_and_the_service_refuse_alike(self):
        with served() as service:
            for call, body, about in refused_requests():
                with self.subTest(about=about):
                    found = service.request("POST", f"/{call}", body)
                    self.assert_refusal(found, 400, about)
                    done = Program().run(call, body)
                    self.assertEqual((done.returncode, done.stdout), (1, b""))
                    said = done.stderr.decode().strip()
                    self.assertEqual(said, json.loads(found[1])["error"])

    def test_the_service_refuses_what_it_cannot_take(self):
        with served() as service:
            self.assertEqual(service.request("GET", "/health"), (200, b'{"status": "ok"}\n'))
            self.assert_refusal(service.request("GET", f"/{MARK}"), 404)
            self.assert_refusal(service.request("POST", f"/step/{MARK}", MARK.encode()), 404)
            self.assert_refusal(service.request("GET", f"/step?{MARK}"), 405)
            self.assert_refusal(service.request("POST", "/health", MARK.encode()), 405)
            self.assert_refusal(service.request("PUT", "/step", MARK.encode()), 405)
            self.assert_refusal(service.request(MARK, "/prompt"), 405)
            chunks = service.request("POST", "/step", iter([MARK.encode()]))
            self.assert_refusal(chunks, 411)
            large = MARK.encode() + b" " * serve.BODY_LIMIT
            self.assert_refusal(service.request("POST", "/step", large), 413)
            head = "POST /step HTTP/1.1\r\n"
            raw = {
                411: f"{head}X: {MARK}\r\n\r\n",
                400: f"{head}Content-Length: {MARK}\r\n\r\n",
            }
            for status, sent in [*raw.items(), (400, f"{MARK} {MARK} {MARK}\r\n\r\n")]:
                with self.subTest(sent=sent):
                    found = service.raw(sent.encode())
                    self.assertTrue(found.startswith(f"HTTP/1.0 {status} ".encode()), found)
                    self.assertNotIn(MARK.encode(), found)

    def test_a_half_sent_request_holds_up_no_other(self):
        body = encoded(PROMPT)
        with served() as service:
            with socket.create_connection(("127.0.0.1", service.port), timeout=60) as sock:
                head = f"POST /prompt HTTP/1.0\r\nContent-Length: {len(body)}\r\n\r\n"
                sock.sendall(head.encode() + body[:5])
                whole = service("prompt", body)
                sock.sendall(body[5:])
                late = b"".join(iter(lambda: sock.recv(65536), b""))
            self.assertTrue(late.endswith(b"\r\n\r\n" + whole), late[:200])

    def test_a_sender_that_trickles_ends(self):
        """Each piece comes in time, but all of them do not."""
        with mock.patch.object(serve, "SECONDS", 1), serve.Server(("127.0.0.1", 0)) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.05,))
            thread.start()
            try:
                head = b"POST /step HTTP/1.0\r\nContent-Length: 1000\r\n\r\n"
                # In the body the sender learns why, in the request line it is just cut off.
                for sent, answered in ((head, b"HTTP/1.0 408 "), (b"POST /st", b"")):
                    with self.subTest(sent=sent):
                        start, found = time.monotonic(), self.trickle(server, sent)
                        self.assertEqual(found[: len(answered) or None], answered)
                        self.assertLess(time.monotonic() - start, 10)
            finally:
                server.shutdown()
                thread.join()

    def trickle(self, server, sent):
        with socket.create_connection(server.server_address, timeout=0.2) as sock:
            sock.sendall(sent)
            for _ in range(100):
                try:
                    return sock.recv(65536)
                except ConnectionError:  # cut off with a byte still on its way
                    return b""
                except TimeoutError:
                    with contextlib.suppress(OSError):
                        sock.sendall(b"x")
        self.fail("the request never ended")

    def test_a_sender_that_breaks_off_leaves_no_report(self):
        # Closing with no time to linger resets the connection.
        linger = struct.pack("hh" if os.name == "nt" else "ii", 1, 0)
        head = b"POST /step HTTP/1.0\r\n"
        with serve.Server(("127.0.0.1", 0)) as server:
            for sent in (b"POST /st", head, head + b"Content-Length: 9\r\n\r\nx"):
                with self.subTest(sent=sent):
                    with socket.create_connection(server.server_address, timeout=60) as sock:
                        # Accepted first: not every system hands out a connection that was reset.
                        accepted = server.get_request()
                        sock.sendall(sent)
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                    # Answered in this thread, so that all it writes is there when it returns.
                    with contextlib.redirect_stderr(io.StringIO()) as written:
                        server.process_request_thread(*accepted)
                    self.assertEqual(written.getvalue(), "")

    def test_the_service_needs_an_address_to_listen_on(self):
        """A port alone would listen to everyone."""
        for address in ("8080", ":8080", "127.0.0.1", "127.0.0.1:99999"):
            with self.subTest(address=address):
                command = [sys.executable, "-P", str(ENGINE), "serve", address]
                done = subprocess.run(command, capture_output=True, check=False, timeout=60)
                self.assertEqual((done.returncode, done.stdout), (1, b""))
