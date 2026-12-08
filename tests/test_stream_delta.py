"""Kafka -> Delta with real Spark and Delta, on hand-made Kafka batches (no broker needed).

Skipped where pyspark isn't installed (CI); run locally with the `stream-spark` extra and
Java 17+. Each batch goes straight into the foreachBatch sink, which is exactly what the stream
does with each micro-batch.
"""

import json
from datetime import datetime

import pytest

pytest.importorskip("pyspark")
pytest.importorskip("delta")

from jobradar.stream.delta_sink import DeltaSink, parse, spark_session  # noqa: E402
from jobradar.stream.events import CLOSED, POSTED, event_id  # noqa: E402


@pytest.fixture(scope="module")
def spark():
    s = spark_session("jobradar-test", kafka=False)
    yield s
    s.stop()


def kafka_rows(spark, events, start_offset=0):
    """Rows shaped like Spark's Kafka source: value (bytes), partition, offset, timestamp."""
    rows = []
    for i, (kind, key, at, title) in enumerate(events):
        value = {
            "event_id": event_id(kind, key), "event": kind, "posting_key": key,
            "company": "openai", "company_name": "OpenAI", "title": title,
            "location": "San Francisco, CA", "url": f"https://x/{key}", "observed_at": at,
            "first_published": "2026-12-01T00:00:00+00:00", "relisted": kind == POSTED and
            key == "ashby:a" and at > "2026-12-08T15",
        }  # fmt: skip
        rows.append((json.dumps(value).encode(), 0, start_offset + i, datetime(2026, 12, 8)))
    df = spark.createDataFrame(
        rows, "value BINARY, partition INT, offset LONG, timestamp TIMESTAMP"
    )
    return parse(df)


def live(spark, sink):
    return {r.posting_key: r for r in spark.read.format("delta").load(sink.live_path).collect()}


def events_count(spark, sink):
    return spark.read.format("delta").load(sink.events_path).count()


def test_events_once_live_rows_newest_wins(spark, tmp_path):
    sink = DeltaSink(tmp_path)
    t0 = "2026-12-08T14:00:00+00:00"
    b0 = kafka_rows(spark, [(POSTED, "ashby:a", t0, "Data Engineer"),
                            (POSTED, "ashby:b", t0, "ML Engineer")])  # fmt: skip
    sink(b0, 0)
    assert events_count(spark, sink) == 2
    assert {k: r.is_open for k, r in live(spark, sink).items()} == {
        "ashby:a": True,
        "ashby:b": True,
    }

    sink(b0, 0)  # a crash after commit replays the same batch id: Delta skips the append
    assert events_count(spark, sink) == 2

    b1 = kafka_rows(spark, [(CLOSED, "ashby:a", "2026-12-08T14:30:00+00:00", "Data Engineer"),
                            # late: an older event for b arrives after a newer one was applied
                            (POSTED, "ashby:b", "2026-12-08T13:00:00+00:00", "Old title")],
                    start_offset=2)  # fmt: skip
    sink(b1, 1)
    rows = live(spark, sink)
    assert rows["ashby:a"].is_open is False and rows["ashby:a"].closed_at is not None
    assert rows["ashby:b"].title == "ML Engineer"  # the late event didn't overwrite it
    assert events_count(spark, sink) == 4  # the history still has every event

    b2 = kafka_rows(spark, [(POSTED, "ashby:a", "2026-12-08T16:00:00+00:00", "Data Engineer")],
                    start_offset=4)  # fmt: skip
    sink(b2, 2)
    a = live(spark, sink)["ashby:a"]
    assert a.is_open is True and a.closed_at is None and a.relisted is True  # back, re-listed


def test_one_row_per_posting_even_with_two_events_in_a_batch(spark, tmp_path):
    sink = DeltaSink(tmp_path)
    t0, t1 = "2026-12-08T14:00:00+00:00", "2026-12-08T14:15:00+00:00"
    both = kafka_rows(spark, [(POSTED, "ashby:c", t0, "AI Engineer"),
                              (CLOSED, "ashby:c", t1, "AI Engineer")])  # fmt: skip
    sink(both, 0)
    rows = live(spark, sink)
    assert len(rows) == 1 and rows["ashby:c"].is_open is False
    assert events_count(spark, sink) == 2


def test_older_events_without_relisted_count_as_not_relisted(spark):
    value = {"event_id": "x", "event": POSTED, "posting_key": "ashby:d", "company": "openai",
             "observed_at": "2026-12-07T20:00:00+00:00"}  # fmt: skip
    df = spark.createDataFrame(
        [(json.dumps(value).encode(), 0, 0, datetime(2026, 12, 7))],
        "value BINARY, partition INT, offset LONG, timestamp TIMESTAMP",
    )
    assert parse(df).collect()[0].relisted is False
