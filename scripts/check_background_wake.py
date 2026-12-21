"""Probe the real app-server against a loopback Responses fixture, without credentials."""

import argparse
from contextlib import contextmanager
import http.server
import json
import os
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time


@contextmanager
def fixture(binary, home, arguments):
    requests = []

    class Responses(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(request)
            number = len(requests)
            if number == 2 and (home / "busy").exists():
                deadline = time.monotonic() + 15
                while not (home / "respond").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
            if number == 1:
                item = dict(type="function_call", name="exec_command",
                            call_id="watch", arguments=json.dumps(arguments))
            else:
                item = dict(type="message", role="assistant",
                            content=[dict(type="output_text", text="done")])
            response_id = f"resp_{number}"
            events = [
                dict(type="response.created", response=dict(id=response_id)),
                dict(type="response.output_item.done", item=item),
                dict(type="response.completed",
                     response=dict(id=response_id, status="completed", output=[])),
            ]
            body = "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with http.server.HTTPServer(("127.0.0.1", 0), Responses) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        (home / "config.toml").write_text(
            'model="gpt-5.4"\nmodel_provider="fixture"\n'
            '[model_providers.fixture]\nname="Fixture"\nwire_api="responses"\n'
            f'base_url="http://127.0.0.1:{server.server_port}/v1"\n'
        )
        with subprocess.Popen(
            [binary, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, cwd=home, env=dict(PATH=os.defpath, HOME=str(home), CODEX_HOME=str(home))
        ) as process:
            try:
                yield process, requests
            finally:
                (home / "release").touch()
                process.terminate()
                server.shutdown()


def probe(binary, scenario, expected_feature):
    inline = scenario == "inline"
    notify = scenario != "ordinary"
    wake = notify and not inline and scenario != "cancel"
    code = 7 if scenario == "failure" else 0
    cmd = "printf 'RESULT_%s' finished"
    if not inline:
        cmd = f"while [ ! -e release ]; do sleep 0.05; done; {cmd}; exit {code}"
    args = dict(cmd=cmd, login=False)
    if notify:
        args["run_in_background"] = True
    else:
        args["yield_time_ms"] = 250

    with tempfile.TemporaryDirectory(dir="/var/tmp") as tmp, fixture(
        binary, Path(tmp), args
    ) as (process, requests):
        messages = queue.Queue()
        history = []

        def read():
            for line in process.stdout:
                messages.put(json.loads(line))

        threading.Thread(target=read, daemon=True).start()

        def wait(predicate, timeout=25):
            deadline = time.monotonic() + timeout
            while True:
                event = messages.get(timeout=max(0, deadline - time.monotonic()))
                history.append(event)
                if "error" in event or event.get("method") == "error":
                    raise RuntimeError(event)
                if predicate(event):
                    return event

        def rpc(number, method, **params):
            process.stdin.write(json.dumps(dict(id=number, method=method, params=params)) + "\n")
            process.stdin.flush()
            return wait(lambda e: e.get("id") == number)["result"]

        def turns():
            return [e["params"] for e in history if e.get("method") == "turn/completed"]

        def command_done(e):
            return (e.get("method") == "item/completed"
                    and e["params"]["item"]["type"] == "commandExecution")

        rpc(1, "initialize", clientInfo=dict(name="probe", version="1"),
            capabilities=dict(experimentalApi=True))
        thread = rpc(2, "thread/start", cwd=tmp, sandbox="read-only",
                     approvalPolicy="never")["thread"]["id"]
        busy = scenario == "busy"
        if busy:
            (Path(tmp) / "busy").touch()
        rpc(3, "turn/start", threadId=thread, input=[dict(type="text", text="probe")])
        if busy:
            deadline = time.monotonic() + 15
            while len(requests) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
        else:
            wait(lambda e: bool(turns()))
        assert len(requests) == 2, len(requests)
        tools = json.dumps(requests[0]["tools"])
        assert ("run_in_background" in tools) == expected_feature
        if inline:
            # Even a shell builtin can miss the first yield on a loaded host.
            # Only a real session handle permits a later, single completion.
            first, = [item["output"] for item in requests[1]["input"]
                      if item["type"] == "function_call_output" and item.get("call_id") == "watch"]
            if "Process running with session ID " in first:
                assert "RESULT_finished" not in first
                wake = True
            else:
                assert "RESULT_finished" in first
        if not inline:
            assert not any(command_done(e) for e in history)
            if scenario == "cancel":
                entry, = rpc(4, "thread/backgroundTerminals/list", threadId=thread)["data"]
                rpc(5, "thread/backgroundTerminals/terminate",
                    threadId=thread, processId=entry["processId"])
            (Path(tmp) / "release").touch()
        if not any(command_done(e) for e in history):
            wait(command_done)
        command, = [e["params"]["item"] for e in history if command_done(e)]
        if scenario != "cancel":
            assert command["exitCode"] == code and "RESULT_finished" in command["aggregatedOutput"]
        if wake:
            if busy:
                (Path(tmp) / "respond").touch()
            wait(lambda e: len(requests) >= 3 and e.get("method") == "turn/completed")
            result, = [item for item in requests[2]["input"]
                       if item["type"] == "function_call_output" and not item.get("call_id")
                       and item.get("name") == "exec_command"]
            assert "RESULT_finished" in str(result) and f"exited with code {code}" in str(result)
            assert not any("RESULT_finished" in str(item) for item in requests[2]["input"]
                           if item.get("role") == "user")
        try:
            wait(lambda e: e.get("method") == "turn/started", timeout=1)
        except queue.Empty:
            pass
        else:
            raise AssertionError("unexpected extra turn")
        assert len(requests) == 2 + wake
        assert sum(map(command_done, history)) == 1
        assert len(turns()) == 1 + wake
        assert all(t["threadId"] == thread and t["turn"]["status"] == "completed" for t in turns())
        if scenario == "success":
            snapshot = rpc(6, "thread/read", threadId=thread, includeTurns=True)["thread"]
            resumed = rpc(7, "thread/resume", threadId=thread)["thread"]
            page = rpc(8, "thread/turns/list", threadId=thread, itemsView="full",
                       sortDirection="asc")["data"]
            for turn in page:
                turn.pop("metadata", None)
            assert snapshot["turns"] == resumed["turns"] == page and len(page) == 2
        print(f"{scenario}: {len(turns())} turn(s), {len(requests)} model requests", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--baseline", action="store_true")
    options = parser.parse_args()
    for case in (["ordinary"] if options.baseline else
                 ["ordinary", "success", "failure", "inline", "cancel", "busy"]):
        probe(options.binary.resolve(), case, not options.baseline)
