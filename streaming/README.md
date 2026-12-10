# Streaming: new jobs within minutes (Kafka)

The daily batch tells me about a new job the next morning. This path finds it within about
15 minutes, for the companies marked `tier: A` in `config/companies.yaml` (now Crusoe, OpenAI,
Anthropic and Databricks; add `tier: A` to watch more).

```
job boards ──poll every 15 min──▶ stream-poll ──events──▶ Kafka topic job-postings (3 partitions)
                                    (producer)                  │
                                                                ├─▶ stream-alerts (group "alerts"):
                                                                │     macOS notification for new
                                                                │     jobs that fit
                                                                └─▶ stream-delta (Spark Structured
                                                                      Streaming): posting_events +
                                                                      live_postings Delta tables
```

Runs on the laptop: free, no Databricks compute, about 1 GB of memory while up.

## Run it

```
pip install -e ".[stream]"
docker compose -f streaming/docker-compose.yml up -d
jobradar stream-poll            # terminal 1: checks every 15 minutes
jobradar stream-alerts          # terminal 2: alerts on new jobs that fit
```

Third terminal, for the Delta tables (needs Java 17+: `brew install openjdk@17`, then follow
brew's note to put it on your PATH):

```
pip install -e ".[stream-spark]"
jobradar stream-delta                    # a micro-batch every 30 seconds; Ctrl+C to stop
jobradar stream-delta --show             # what the tables hold
```

The first start downloads Spark's Kafka connector (about a minute). `--available-now` processes
what is in the topic and stops, the same trigger the daily Bronze step uses on Databricks.

Redpanda Console at http://localhost:8088 shows the topic, each message and each consumer
group's position (lag): Topics → job-postings → Messages. Each row is one event; the key is
the posting, so every event for a job lands on the same partition, in order. Click a row's
arrow to see the full JSON. `jobradar stream-poll --once --dry-run` prints events without
Kafka.

![Redpanda Console: the job-postings topic with a posted and a closed event](../docs/images/redpanda-topic.png)

Stop with `docker compose -f streaming/docker-compose.yml down` (the data volume stays).

## Without the laptop: "just posted" emails from AWS

The Kafka path only runs while the Mac is on. The same change detection also runs on AWS:
the watchdog Lambda checks the tier A boards every 15 minutes and emails new jobs that fit,
with its own state in DynamoDB, one item per company (independent of the laptop's). Setup and
checks: runbook 8c.

## Design decisions

| Decision | Why |
|---|---|
| Poll, then stream | Greenhouse and Ashby don't push updates for public boards, so the source is polled; everything after the poller is event-driven. |
| First check of a company reports nothing | Otherwise starting the poller would alert on every job already up (2,686 on the first run). |
| Event key = `posting_key` | All events for one posting go to one partition, so `posted` is always read before `closed`. |
| Producer: idempotence on, `acks=all` | A retried send can't write an event twice; an acknowledged event is safe on the broker. |
| Poller saves its memory only after Kafka confirms delivery | If the broker is down, the change is sent on the next round instead of being lost. |
| A board that fails is skipped, not treated as empty | A 503 must not look like every job closing. |
| Alerts commit offsets after handling, and dedupe on `event_id` | At-least-once delivery from Kafka, exactly-once alerts. |
| Each reader keeps its own position | The alerts use consumer group "alerts"; Spark keeps its Kafka offsets in its checkpoint. Either can be stopped or replayed without affecting the other. |
| Two Delta tables | `posting_events`: every event, append-only (history). `live_postings`: one current row per posting, kept by MERGE. |
| Exactly once into Delta | Offsets are saved in the checkpoint before a batch runs, so a crash replays the same batch; the append carries `txnAppId` + `txnVersion` (the batch id), so Delta skips a batch it already committed. |
| Newest event wins | The MERGE only applies an event newer than the row's `last_event_at`, so a late or replayed event can't move a job back. |
| A job reappearing with an old first-published date is marked `relisted` | Dec 7: a Databricks role first posted Dec 4 came back on the board and was announced as new; now the alert says "Re-listed (first posted Dec 4)". |
| Same parser as the lakehouse | A posting's key matches silver and gold (`source:posting_id`). |
