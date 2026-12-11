#!/usr/bin/env python3
"""Fills the topic column of wagodb.llm_openhandlog (topic index ix_topic).

Run by llm-openhandlog-topics.timer. Every row gets a topic: requests without text get 'Service: <method> <path>',
the others an English label from Qwen4. It waits for an idle LLM (at most TOPIC_BACKLOG_MIN minutes), asks the
backend directly (127.0.0.1:8083, so these requests are not logged themselves) for a short topic label
and reuses known labels. Requests with the same prompt (e.g. the steps of one agent turn) get the label
of the first one without asking again, a reviewed label (topic_source 'user') first.
Reviewed labels are never overwritten: only rows with topic IS NULL are touched. Review: llm_openhandlog_review.py.
"""
import json
import os
import re
import sys
import urllib.request

import pymysql

BACKEND = "http://127.0.0.1:%s" % os.environ.get("BACKEND_PORT", "8083")
BATCH = int(os.environ.get("TOPIC_BATCH", "15"))
BACKLOG_MIN = int(os.environ.get("TOPIC_BACKLOG_MIN", "15"))  # label even while busy after this


def idle():
    try:
        with urllib.request.urlopen(BACKEND + "/slots", timeout=5) as r:
            return not any(s.get("is_processing") for s in json.load(r))
    except Exception:
        return False


def label(prompt, answer, known):
    task = ("Give this request to a language model a general topic of 1 to 3 words in English, whatever the "
            "language of the request: the broad subject area, e.g. 'Weather', 'Python', 'Heat pump', 'Databases', "
            "'Websites', 'Information theory'. No places, names, numbers or details (not 'Weather Lenggries', "
            "only 'Weather'), and never the form of the request (not 'Question', 'Request', 'Test'). "
            "Return a known topic if it is the same subject area. "
            "Output only the label.\n\n"
            "Known labels:\n%s\n\nRequest:\n%s\n\nStart of the answer:\n%s"
            % ("\n".join(known) or "(none yet)", prompt[:3000], (answer or "")[:800]))
    body = {"messages": [{"role": "user", "content": task}], "max_tokens": 24, "temperature": 0,
            "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(BACKEND + "/v1/chat/completions", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        text = json.load(r)["choices"][0]["message"].get("content") or ""
    text = text.split("</think>")[-1].strip()
    line = next((l for l in text.splitlines() if l.strip()), "")
    line = re.sub(r"^(label|topic|thema)\s*:\s*", "", line.strip(), flags=re.I)
    return line.strip(" \"'`*#.:-")[:120] or None


def known_labels(c):
    c.execute("SELECT topic FROM llm_openhandlog WHERE topic IS NOT NULL AND topic_source <> 'path' GROUP BY topic "
              "ORDER BY MAX(topic_source = 'user') DESC, MAX(topic_ts) DESC LIMIT 80")
    return [r[0] for r in c.fetchall()]


def topic_for_sha(c, sha):
    """Topic of a prompt: the stored one, else a new label from Qwen4 (stored for all rows of the prompt).
    Returns (topic, source) or (None, None) if no row has this prompt."""
    c.execute("SELECT topic, topic_source FROM llm_openhandlog WHERE prompt_sha = %s AND topic IS NOT NULL "
              "ORDER BY topic_source = 'user' DESC, id DESC LIMIT 1", (sha,))
    r = c.fetchone()
    if r:
        c.execute("UPDATE llm_openhandlog SET topic = %s, topic_ts = NOW(), topic_source = 'copy' "
                  "WHERE prompt_sha = %s AND topic IS NULL", (r[0], sha))
        return r[0], r[1]
    c.execute("SELECT MAX(prompt), MAX(LEFT(answer, 800)) FROM llm_openhandlog WHERE prompt_sha = %s", (sha,))
    prompt, answer = c.fetchone()
    if prompt is None:
        return None, None
    t = label(prompt, answer, known_labels(c)) or "Unclear"
    c.execute("UPDATE llm_openhandlog SET topic = %s, topic_ts = NOW(), topic_source = 'qwen' "
              "WHERE prompt_sha = %s AND topic IS NULL", (t, sha))
    return t, "qwen"


def main():
    db = pymysql.connect(read_default_file=os.path.expanduser("~/.my.cnf"), read_default_group="wagodb",
                         charset="utf8mb4", autocommit=True, connect_timeout=5)
    c = db.cursor()
    # requests without text (GET /props, /health, /v1/models ...): topic from the path, nothing to classify
    c.execute("UPDATE llm_openhandlog SET topic = LEFT(CONCAT('Service: ', method, ' ', SUBSTRING_INDEX(path, '?', 1)), 120), "
              "topic_ts = NOW(), topic_source = 'path' WHERE topic IS NULL AND prompt_sha IS NULL")
    by_path = c.rowcount
    # same prompt as an already labelled request: copy the label, a reviewed one first
    copied = 0
    for src in ("a2.topic_source = 'user'", "a2.topic_source <> 'user'"):
        c.execute("UPDATE llm_openhandlog a JOIN (SELECT prompt_sha, MAX(topic) topic FROM llm_openhandlog a2 "
                  "WHERE a2.topic IS NOT NULL AND a2.prompt_sha IS NOT NULL AND " + src + " GROUP BY prompt_sha) b "
                  "ON b.prompt_sha = a.prompt_sha SET a.topic = b.topic, a.topic_ts = NOW(), a.topic_source = 'copy' "
                  "WHERE a.topic IS NULL")
        copied += c.rowcount
    known = known_labels(c)
    c.execute("SELECT MIN(id), prompt_sha, MAX(prompt), MAX(LEFT(answer, 800)), "
              "TIMESTAMPDIFF(MINUTE, MIN(ts_start), NOW()) FROM llm_openhandlog "
              "WHERE topic IS NULL AND prompt_sha IS NOT NULL GROUP BY prompt_sha ORDER BY MIN(id) LIMIT %s", (BATCH,))
    done = 0
    for _id, sha, prompt, answer, age_min in c.fetchall():
        # wait for an idle LLM, but never longer than BACKLOG_MIN: every request gets a topic
        if not idle() and (age_min or 0) < BACKLOG_MIN:
            break
        try:
            t = label(prompt or "", answer, known)
        except Exception as e:
            print("label failed for id %s: %s" % (_id, e), file=sys.stderr)
            break
        t = t or "Unclear"
        c.execute("UPDATE llm_openhandlog SET topic = %s, topic_ts = NOW(), topic_source = 'qwen' "
                  "WHERE prompt_sha = %s AND topic IS NULL", (t, sha))
        done += 1
        if t not in known:
            known.insert(0, t)
    print("path %d, copied %d, labelled %d prompts" % (by_path, copied, done))


if __name__ == "__main__":
    main()
