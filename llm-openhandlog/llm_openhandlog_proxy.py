#!/usr/bin/env python3
"""Logging proxy in front of the llama.cpp server of llama-jobs.service.

It listens where the LLM service used to listen (0.0.0.0:8082) and forwards every request unchanged to the
real server (127.0.0.1:8083). Every request and its complete answer go into wagodb.llm_openhandlog:
start and end time, client, path, status, the full request and response bodies, and for completion calls
the extracted prompt, answer, reasoning, tool calls and token counts. Streaming answers (SSE) are passed
through chunk by chunk, so clients see no difference.

If the database cannot be reached, rows are kept in a spool file and written as soon as it is back.
The column topic is filled later by llm_openhandlog_topics.py (topic index ix_topic).

Extra endpoint (answered here, not forwarded, not logged): POST /openhandlog/topic {"prompt": "..."} returns the
English topic of that prompt and labels it with Qwen4 right away if it has none yet; {"prompt": ..., "set": "..."}
sets it (topic_source 'user'). qcode uses this to show the topic in its prompt and for /topic.

Environment: LISTEN_HOST, LISTEN_PORT, BACKEND_HOST, BACKEND_PORT. DB access: ~/.my.cnf group [wagodb].
"""
import hashlib
import http.client
import http.server
import json
import os
import queue
import sys
import threading
import time

import pymysql

import llm_openhandlog_topics as topics  # same directory

LISTEN = (os.environ.get("LISTEN_HOST", "0.0.0.0"), int(os.environ.get("LISTEN_PORT", "8082")))
BACKEND = (os.environ.get("BACKEND_HOST", "127.0.0.1"), int(os.environ.get("BACKEND_PORT", "8083")))
SPOOL = os.path.expanduser("~/.local/state/llm_openhandlog/spool.jsonl")
REJECTED = os.path.expanduser("~/.local/state/llm_openhandlog/rejected.jsonl")
MAX_TEXT = 12 * 1024 * 1024  # max_allowed_packet of the server is 16 MiB
HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "te", "trailer", "upgrade",
       "proxy-authenticate", "proxy-authorization"}

DDL = """CREATE TABLE IF NOT EXISTS llm_openhandlog (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  ts_start DATETIME(3) NOT NULL COMMENT 'request received',
  ts_end DATETIME(3) NULL COMMENT 'answer complete',
  ms INT UNSIGNED NULL,
  client VARCHAR(45) NULL,
  method VARCHAR(10) NOT NULL,
  path VARCHAR(500) NOT NULL,
  status SMALLINT NULL,
  stream TINYINT(1) NOT NULL DEFAULT 0,
  model VARCHAR(200) NULL,
  n_messages INT NULL,
  prompt MEDIUMTEXT NULL COMMENT 'last user message, or prompt of /completion',
  prompt_sha CHAR(40) NULL,
  answer LONGTEXT NULL,
  reasoning LONGTEXT NULL,
  tool_calls JSON NULL,
  finish_reason VARCHAR(40) NULL,
  prompt_tokens INT NULL,
  cached_tokens INT NULL,
  completion_tokens INT NULL,
  prompt_tok_s FLOAT NULL,
  gen_tok_s FLOAT NULL,
  topic VARCHAR(120) NULL COMMENT 'set by llm_openhandlog_topics.py',
  topic_ts DATETIME NULL,
  error VARCHAR(1000) NULL,
  request LONGTEXT NULL COMMENT 'raw request body',
  response LONGTEXT NULL COMMENT 'raw response body (SSE as sent)',
  KEY ix_ts (ts_start),
  KEY ix_topic (topic, ts_start),
  KEY ix_client (client, ts_start),
  KEY ix_path (path(60), ts_start),
  KEY ix_prompt_sha (prompt_sha)
) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='every request to the LLM service on the dell (llama-jobs), written by llm_openhandlog_proxy.py'"""

COLS = ["ts_start", "ts_end", "ms", "client", "method", "path", "status", "stream", "model", "n_messages",
        "prompt", "prompt_sha", "answer", "reasoning", "tool_calls", "finish_reason", "prompt_tokens",
        "cached_tokens", "completion_tokens", "prompt_tok_s", "gen_tok_s", "error", "request", "response"]
INSERT = "INSERT INTO llm_openhandlog (%s) VALUES (%s)" % (", ".join(COLS), ", ".join(["%s"] * len(COLS)))


def stamp(t):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) + ".%03d" % int((t % 1) * 1000)


def cut(text):
    if text is None or len(text) <= MAX_TEXT:
        return text
    return text[:MAX_TEXT] + "\n... [%d chars cut by llm_openhandlog]" % (len(text) - MAX_TEXT)


def text_of(content):
    """Message content as text: a string, or the text parts of a list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return None


def extract(row, req_body, resp_body, ctype):
    """Fills the readable columns from the request and response bodies."""
    try:
        req = json.loads(req_body) if req_body else None
    except ValueError:
        req = None
    if isinstance(req, dict):
        row["model"] = str(req["model"])[:200] if req.get("model") else None
        row["stream"] = 1 if req.get("stream") else 0
        msgs = req.get("messages")
        if isinstance(msgs, list):
            row["n_messages"] = len(msgs)
            for m in reversed(msgs):
                if isinstance(m, dict) and m.get("role") == "user":
                    row["prompt"] = text_of(m.get("content"))
                    break
        elif isinstance(req.get("prompt"), str):
            row["prompt"] = req["prompt"]
        elif req.get("prompt") is not None or req.get("input") is not None:
            row["prompt"] = json.dumps(req.get("prompt", req.get("input")), ensure_ascii=False)
    if row.get("prompt"):
        row["prompt"] = cut(row["prompt"])
        row["prompt_sha"] = hashlib.sha1(row["prompt"].encode("utf-8", "replace")).hexdigest()

    text = resp_body.decode("utf-8", "replace")
    events = []
    if "event-stream" in ctype or text.lstrip().startswith("data:"):
        for line in text.splitlines():
            if line.startswith("data:"):
                d = line[5:].strip()
                if d and d != "[DONE]":
                    try:
                        events.append(json.loads(d))
                    except ValueError:
                        pass
    elif "json" in ctype:
        try:
            events = [json.loads(text)]
        except ValueError:
            pass

    answer, reasoning, calls = [], [], {}
    for ev in events:
        if not isinstance(ev, dict):
            continue
        for ch in ev.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            d = ch.get("delta") or ch.get("message") or {}
            if isinstance(d.get("content"), str):
                answer.append(d["content"])
            if isinstance(d.get("reasoning_content"), str):
                reasoning.append(d["reasoning_content"])
            for tc in d.get("tool_calls") or []:
                e = calls.setdefault(tc.get("index", len(calls)), {"id": "", "name": "", "arguments": ""})
                e["id"] = e["id"] or tc.get("id") or ""
                fn = tc.get("function") or {}
                e["name"] += fn.get("name") or ""
                e["arguments"] += fn.get("arguments") or ""
            if isinstance(ch.get("text"), str):  # /v1/completions
                answer.append(ch["text"])
            if ch.get("finish_reason"):
                row["finish_reason"] = str(ch["finish_reason"])[:40]
        if "choices" not in ev and isinstance(ev.get("content"), str):  # native /completion
            answer.append(ev["content"])
            if ev.get("stop_type"):
                row["finish_reason"] = str(ev["stop_type"])[:40]
        t, u = ev.get("timings"), ev.get("usage")
        if isinstance(t, dict):
            row["prompt_tokens"] = t.get("prompt_n")
            row["cached_tokens"] = t.get("cache_n")
            row["completion_tokens"] = t.get("predicted_n")
            row["prompt_tok_s"] = t.get("prompt_per_second")
            row["gen_tok_s"] = t.get("predicted_per_second")
        elif isinstance(u, dict) and row.get("prompt_tokens") is None:
            row["prompt_tokens"] = u.get("prompt_tokens")
            row["completion_tokens"] = u.get("completion_tokens")
    if answer:
        row["answer"] = cut("".join(answer))
    if reasoning:
        row["reasoning"] = cut("".join(reasoning))
    if calls:
        row["tool_calls"] = json.dumps([calls[k] for k in sorted(calls)], ensure_ascii=False)


class Writer(threading.Thread):
    """Writes rows from a queue; on database trouble they go to the spool file."""

    def __init__(self):
        super().__init__(daemon=True)
        self.q = queue.Queue()
        self.db = None
        self.retry_at = 0.0
        os.makedirs(os.path.dirname(SPOOL), exist_ok=True)

    def connect(self):
        if self.db is not None:
            return self.db
        if time.time() < self.retry_at:
            return None
        try:
            self.db = pymysql.connect(read_default_file=os.path.expanduser("~/.my.cnf"), read_default_group="wagodb",
                                      charset="utf8mb4", autocommit=True, connect_timeout=5,
                                      read_timeout=60, write_timeout=60)
            with self.db.cursor() as c:
                c.execute(DDL)
            self.replay()
        except Exception as e:
            print("db connect failed: %s" % e, file=sys.stderr, flush=True)
            self.db, self.retry_at = None, time.time() + 30
        return self.db

    def insert(self, row):
        with self.db.cursor() as c:
            c.execute(INSERT, [row.get(k) for k in COLS])

    def replay(self):
        if not os.path.exists(SPOOL):
            return
        work = SPOOL + ".replay"
        os.replace(SPOOL, work)
        rest = []
        with open(work, encoding="utf-8") as f:
            lines = f.read().splitlines()
        for i, line in enumerate(lines):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            try:
                self.insert(row)
            except pymysql.err.OperationalError:
                rest = lines[i:]  # connection problem: keep the rest
                break
            except Exception as e:  # this row itself is bad: keep it aside, go on
                with open(REJECTED, "a", encoding="utf-8") as r:
                    r.write(json.dumps({"error": str(e), "row": row}, ensure_ascii=False) + "\n")
        if rest:
            with open(SPOOL, "a", encoding="utf-8") as f:
                f.write("\n".join(rest) + "\n")
        os.remove(work)
        print("replayed spool, %d rows left" % len(rest), file=sys.stderr, flush=True)

    def spool(self, row):
        with open(SPOOL, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def run(self):
        while True:
            row = self.q.get()
            for attempt in range(2):
                if attempt:
                    self.retry_at = 0.0  # one immediate reconnect after a lost connection
                if self.connect() is None:
                    continue
                try:
                    self.insert(row)
                    break
                except pymysql.err.OperationalError as e:
                    print("insert failed: %s" % e, file=sys.stderr, flush=True)
                    try:
                        self.db.close()
                    except Exception:
                        pass
                    self.db = None
                except Exception as e:
                    print("row rejected: %s" % e, file=sys.stderr, flush=True)
                    with open(REJECTED, "a", encoding="utf-8") as r:
                        r.write(json.dumps({"error": str(e), "row": row}, ensure_ascii=False) + "\n")
                    break
            else:
                self.spool(row)


WRITER = Writer()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "llm-openhandlog"

    def log_message(self, fmt, *args):
        pass

    def read_body(self):
        if self.headers.get("Content-Length"):
            return self.rfile.read(int(self.headers["Content-Length"]))
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            parts = []
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return b"".join(parts)
                parts.append(self.rfile.read(size))
                self.rfile.readline()
        return None

    def topic_endpoint(self):
        code, out = 200, {}
        try:
            req = json.loads(self.read_body() or b"{}")
            prompt = cut(text_of(req.get("prompt")) or "")
            if not prompt:
                raise ValueError("prompt missing")
            sha = hashlib.sha1(prompt.encode("utf-8", "replace")).hexdigest()
            db = pymysql.connect(read_default_file=os.path.expanduser("~/.my.cnf"), read_default_group="wagodb",
                                 charset="utf8mb4", autocommit=True, connect_timeout=5)
            try:
                with db.cursor() as c:
                    if req.get("set"):
                        t = " ".join(str(req["set"]).split())[:120]
                        c.execute("UPDATE llm_openhandlog SET topic = %s, topic_ts = NOW(), topic_source = 'user' "
                                  "WHERE prompt_sha = %s", (t, sha))
                        out = {"topic": t, "source": "user", "rows": c.rowcount}
                    else:
                        deadline = time.time() + 3  # the row of the last request may still be in the write queue
                        while True:
                            t, src = topics.topic_for_sha(c, sha)
                            if t or time.time() > deadline:
                                break
                            time.sleep(0.2)
                        out = {"topic": t, "source": src}
            finally:
                db.close()
        except ValueError as e:
            code, out = 400, {"error": str(e)}
        except Exception as e:
            code, out = 500, {"error": "%s: %s" % (type(e).__name__, e)}
        data = json.dumps(out, ensure_ascii=False).encode()
        self.send_response_only(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def proxy(self):
        if self.command == "POST" and self.path.split("?")[0] == "/openhandlog/topic":
            return self.topic_endpoint()
        t0 = time.time()
        row = {"ts_start": stamp(t0), "client": self.client_address[0], "method": self.command,
               "path": self.path[:500], "stream": 0}
        body = self.read_body()
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in HOP and k.lower() not in ("host", "content-length")}
        headers["Host"] = "%s:%d" % BACKEND
        if body is not None:
            headers["Content-Length"] = str(len(body))
        conn = http.client.HTTPConnection(*BACKEND, timeout=None)
        chunks, ctype, sent_head = [], "", False
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            row["status"] = resp.status
            ctype = (resp.getheader("Content-Type") or "").lower()
            chunked = (resp.getheader("Content-Length") is None and self.command != "HEAD"
                       and resp.status not in (204, 304) and not 100 <= resp.status < 200)
            self.send_response_only(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() in HOP or (chunked and k.lower() == "content-length"):
                    continue
                self.send_header(k, v)
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            sent_head = True
            while True:
                data = resp.read1(65536)
                if not data:
                    break
                chunks.append(data)
                if chunked:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                else:
                    self.wfile.write(data)
                self.wfile.flush()
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError) as e:
            row["error"] = "client disconnected: %s" % e
            self.close_connection = True
        except Exception as e:
            row["error"] = ("%s: %s" % (type(e).__name__, e))[:1000]
            self.close_connection = True
            if not sent_head:
                row["status"] = 502
                msg = json.dumps({"error": {"code": 502, "message": "llm_openhandlog: backend: %s" % e}}).encode()
                try:
                    self.send_response_only(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(msg)))
                    self.end_headers()
                    self.wfile.write(msg)
                except OSError:
                    pass
        finally:
            conn.close()
        t1 = time.time()
        row["ts_end"], row["ms"] = stamp(t1), int((t1 - t0) * 1000)
        resp_body = b"".join(chunks)
        try:
            extract(row, body, resp_body, ctype)
        except Exception as e:  # never lose the raw data because of a parse problem
            row["error"] = ((row.get("error") or "") + " extract: %s" % e)[:1000]
        row["request"] = cut(body.decode("utf-8", "replace")) if body else None
        row["response"] = cut(resp_body.decode("utf-8", "replace")) if resp_body else None
        WRITER.q.put(row)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = proxy


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = True


if __name__ == "__main__":
    WRITER.connect()  # create the table and replay the spool before the first request
    WRITER.start()
    print("llm_openhandlog: %s:%d -> %s:%d" % (LISTEN + BACKEND), file=sys.stderr, flush=True)
    Server(LISTEN, Handler).serve_forever()
