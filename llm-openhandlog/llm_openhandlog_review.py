#!/usr/bin/env python3
"""Review the topics that Qwen4 gave the requests in wagodb.llm_openhandlog.

  llm_openhandlog_review.py list [--days N] [--topic TEXT] [--all]   one line per prompt (newest first)
  llm_openhandlog_review.py topics [--days N]                        topics with counts
  llm_openhandlog_review.py show ID                                  prompt, answer start and topic of one request
  llm_openhandlog_review.py set ID "new topic"                       change the topic of this prompt (all its rows)
  llm_openhandlog_review.py rename "old topic" "new topic"           change a topic everywhere (merge two topics)

Topics are English. qcode shows the topic of the last turn in its prompt and sets it with /topic.
Changed topics get topic_source = 'user'; llm_openhandlog_topics.py never overwrites them and prefers them
as known labels, so Qwen4 learns the corrected names. 'list' hides the 'Service: ...' rows unless --all.
DB access: ~/.my.cnf group [wagodb].
"""
import argparse
import os

import pymysql


def db():
    return pymysql.connect(read_default_file=os.path.expanduser("~/.my.cnf"), read_default_group="wagodb",
                           charset="utf8mb4", autocommit=True, connect_timeout=5)


def one_line(text, n):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


def cmd_list(c, a):
    where = ["ts_start >= NOW() - INTERVAL %s DAY"]
    args = [a.days]
    if not a.all:
        where.append("(topic_source IS NULL OR topic_source <> 'path')")
    if a.topic:
        where.append("topic LIKE %s")
        args.append("%" + a.topic + "%")
    c.execute("SELECT MIN(id), MIN(ts_start), COUNT(*), MAX(topic), MAX(topic_source), MAX(COALESCE(prompt, path)) "
              "FROM llm_openhandlog WHERE " + " AND ".join(where) +
              " GROUP BY COALESCE(prompt_sha, CONCAT('id', id)) ORDER BY MIN(id) DESC LIMIT %s", args + [a.limit])
    for _id, ts, n, topic, src, prompt in c.fetchall():
        print("%6d  %s  %3d×  %-28s %-5s %s" % (_id, ts.strftime("%m-%d %H:%M"), n, one_line(topic or "(offen)", 28),
                                                 src or "", one_line(prompt, 70)))


def cmd_topics(c, a):
    c.execute("SELECT topic, COUNT(*), COUNT(DISTINCT prompt_sha), MAX(ts_start), GROUP_CONCAT(DISTINCT topic_source) "
              "FROM llm_openhandlog WHERE ts_start >= NOW() - INTERVAL %s DAY GROUP BY topic "
              "ORDER BY MAX(ts_start) DESC", (a.days,))
    print("%-40s %6s %7s  %-11s %s" % ("topic", "rows", "prompts", "last", "source"))
    for topic, n, prompts, last, src in c.fetchall():
        print("%-40s %6d %7d  %s %s" % (one_line(topic or "(offen)", 40), n, prompts, last.strftime("%m-%d %H:%M"), src or ""))


def cmd_show(c, a):
    c.execute("SELECT id, ts_start, client, path, status, topic, topic_source, prompt, LEFT(answer, 1500) "
              "FROM llm_openhandlog WHERE id = %s", (a.id,))
    r = c.fetchone()
    if not r:
        raise SystemExit("no request with id %s" % a.id)
    print("id %s  %s  %s  %s  status %s\ntopic: %s (%s)\n\n--- prompt\n%s\n\n--- answer (start)\n%s"
          % (r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7] or "", r[8] or ""))


def cmd_set(c, a):
    c.execute("SELECT prompt_sha, topic FROM llm_openhandlog WHERE id = %s", (a.id,))
    r = c.fetchone()
    if not r:
        raise SystemExit("no request with id %s" % a.id)
    sha, old = r
    if sha:
        c.execute("UPDATE llm_openhandlog SET topic = %s, topic_ts = NOW(), topic_source = 'user' WHERE prompt_sha = %s",
                  (a.topic, sha))
    else:
        c.execute("UPDATE llm_openhandlog SET topic = %s, topic_ts = NOW(), topic_source = 'user' WHERE id = %s",
                  (a.topic, a.id))
    print("%d rows: %r -> %r" % (c.rowcount, old, a.topic))


def cmd_rename(c, a):
    c.execute("UPDATE llm_openhandlog SET topic = %s, topic_ts = NOW(), topic_source = 'user' WHERE topic = %s",
              (a.new, a.old))
    print("%d rows: %r -> %r" % (c.rowcount, a.old, a.new))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("list")
    s.add_argument("--days", type=int, default=7)
    s.add_argument("--topic")
    s.add_argument("--limit", type=int, default=50)
    s.add_argument("--all", action="store_true", help="also the 'Service: ...' rows")
    s = sub.add_parser("topics")
    s.add_argument("--days", type=int, default=30)
    s = sub.add_parser("show")
    s.add_argument("id", type=int)
    s = sub.add_parser("set")
    s.add_argument("id", type=int)
    s.add_argument("topic")
    s = sub.add_parser("rename")
    s.add_argument("old")
    s.add_argument("new")
    a = p.parse_args()
    with db() as conn, conn.cursor() as c:
        {"list": cmd_list, "topics": cmd_topics, "show": cmd_show, "set": cmd_set, "rename": cmd_rename}[a.cmd](c, a)


if __name__ == "__main__":
    main()
