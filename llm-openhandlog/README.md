# llm-openhandlog – request log of the local LLM service

Every request to the llama.cpp server of `llama-jobs.service` (Qwen4 on the dell) is written to
`wagodb.llm_openhandlog`, with an English topic as index.

```
clients (qcode, scheduler, scripts) → :8082 llm_openhandlog_proxy.py → 127.0.0.1:8083 llama-server
                                              │
                                              └→ wagodb.llm_openhandlog (one row per HTTP request)
```

| File | Purpose |
|---|---|
| `llm_openhandlog_proxy.py` | Transparent proxy on 0.0.0.0:8082. Streams (SSE) pass through chunk by chunk. Stores start/end time, client, path, status, full raw request and response, and extracted prompt (last user message), answer, reasoning, tool calls, token counts. Database down → spool file, replayed later. Extra endpoint `POST /openhandlog/topic` (not logged). |
| `llm_openhandlog_topics.py` | Gives every row a topic (timer, every 2 min): rows without text → `Service: <method> <path>`, same prompt → same topic, else a general English label of 1–3 words from Qwen4 (e.g. `Weather`, `Python`, `Heat pump`). Waits for an idle LLM, at most 15 min. |
| `llm_openhandlog_review.py` | `list`, `topics`, `show ID`, `set ID "topic"`, `rename "old" "new"`. Corrected topics get `topic_source = 'user'` and are never overwritten. |

qcode shows the topic of the last turn in its prompt (`[Weather] ❯`) through `POST /openhandlog/topic`
and corrects it with `/topic NAME`.

## Install (dell)

```bash
sudo cp systemd/llama-jobs-listen.conf /etc/systemd/system/llama-jobs.service.d/listen.conf   # llama-server → 127.0.0.1:8083
sudo cp systemd/llm-openhandlog.service systemd/llm-openhandlog-topics.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl restart llama-jobs
sudo systemctl enable --now llm-openhandlog.service llm-openhandlog-topics.timer
```

The proxy creates the table on start. DB access: `~/.my.cnf` group `[wagodb]`. Direct requests to
127.0.0.1:8083 bypass the log (the topic labeller uses that on purpose).
