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
                                                                └─▶ Spark Structured Streaming
                                                                      into Delta (step 2)
```

Runs on the laptop: free, no Databricks compute, about 1 GB of memory while up.

## Run it

```
pip install -e ".[stream]"
docker compose -f streaming/docker-compose.yml up -d
jobradar stream-poll            # terminal 1: checks every 15 minutes
jobradar stream-alerts          # terminal 2: alerts on new jobs that fit
```

Redpanda Console at http://localhost:8088 shows the topic, each message and each consumer
group's position (lag). `jobradar stream-poll --once --dry-run` prints events without Kafka.
Stop with `docker compose -f streaming/docker-compose.yml down` (the data volume stays).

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
| Own consumer group per reader | Alerts and the Delta stream each keep their own position and can be replayed independently. |
| A job reappearing with an old first-published date is marked `relisted` | Dec 7: a Databricks role first posted Dec 4 came back on the board and was announced as new; now the alert says "Re-listed (first posted Dec 4)". |
| Same parser as the lakehouse | A posting's key matches silver and gold (`source:posting_id`). |
