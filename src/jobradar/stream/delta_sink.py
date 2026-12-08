"""Spark Structured Streaming from Kafka into Delta: the stream's history and live state.

    jobradar stream-delta                 # runs until stopped, a micro-batch every 30 seconds
    jobradar stream-delta --available-now # process what's in the topic, then stop
    jobradar stream-delta --show          # print what the tables hold

A second reader of the job-postings topic, independent of the alerts: Spark keeps its own
position (Kafka offsets) in its checkpoint, so it can be stopped, restarted or replayed without
affecting the alerts consumer group, and vice versa. It writes two Delta tables on the laptop
(data/stream/delta/ by default):

    posting_events   every event once: an append-only history (bronze-like)
    live_postings    one current row per posting (silver-like), kept by MERGE

Exactly once, end to end:
  - the Kafka offsets of each micro-batch are recorded in the checkpoint before it runs, so a
    crash replays the same batch, never a different one;
  - the append to posting_events carries txnAppId + txnVersion (= the batch id), so Delta skips
    a batch it has already committed (idempotent writes);
  - the MERGE into live_postings is idempotent by design, and only applies an event that is
    newer than what the row already holds, so a late or replayed event never moves a job back.

Needs Java 17+ and the `stream-spark` extra (pyspark, delta-spark); the Kafka connector is
fetched by Spark on first start. Nothing here touches Databricks.
"""

from __future__ import annotations

from pathlib import Path

from jobradar.stream.events import TOPIC

SPARK_VERSION = "4.0.1"
KAFKA_PACKAGE = f"org.apache.spark:spark-sql-kafka-0-10_2.13:{SPARK_VERSION}"
APP_ID = "jobradar-stream-delta"

# The JSON in each Kafka message (jobradar.stream.events.PostingEvent), as a Spark DDL schema.
EVENT_SCHEMA = (
    "event_id STRING, event STRING, posting_key STRING, company STRING, company_name STRING, "
    "title STRING, location STRING, url STRING, observed_at STRING, first_published STRING, "
    "relisted BOOLEAN"
)


def spark_session(app: str = APP_ID, kafka: bool = True):
    """A local Spark session with Delta (and the Kafka connector when reading Kafka)."""
    from delta import configure_spark_with_delta_pip
    from pyspark.sql import SparkSession

    builder = (
        SparkSession.builder.appName(app)
        .master("local[2]")
        .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
        .config(
            "spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog"
        )  # fmt: skip
        .config("spark.sql.shuffle.partitions", "4")
        .config("spark.ui.enabled", "false")
    )
    extra = [KAFKA_PACKAGE] if kafka else []
    return configure_spark_with_delta_pip(builder, extra_packages=extra).getOrCreate()


def parse(kafka_df):
    """Kafka rows (key, value, partition, offset, timestamp) -> one typed row per event."""
    from pyspark.sql import functions as F

    return (
        kafka_df.select(
            F.from_json(F.col("value").cast("string"), EVENT_SCHEMA).alias("e"),
            F.col("partition").alias("kafka_partition"),
            F.col("offset").alias("kafka_offset"),
            F.col("timestamp").alias("kafka_timestamp"),
        )
        .select(
            "e.*",
            F.to_timestamp("e.observed_at").alias("observed_ts"),
            "kafka_partition",
            "kafka_offset",
            "kafka_timestamp",
        )
        # Events from before the relisted field existed carry none: treat them as not relisted.
        .withColumn("relisted", F.coalesce(F.col("relisted"), F.lit(False)))
    )


class DeltaSink:
    """foreachBatch target: append the batch to posting_events, then MERGE live_postings."""

    def __init__(self, base: str | Path):
        base = Path(base)
        self.events_path = str(base / "posting_events")
        self.live_path = str(base / "live_postings")

    def __call__(self, batch_df, batch_id: int) -> None:
        if batch_df.isEmpty():
            return
        spark = batch_df.sparkSession
        (
            batch_df.write.format("delta")
            .mode("append")
            .option("txnAppId", APP_ID)
            .option("txnVersion", batch_id)  # a replayed batch id is skipped by Delta
            .save(self.events_path)
        )
        self._merge_live(spark, batch_df)

    def _merge_live(self, spark, batch_df) -> None:
        from delta.tables import DeltaTable
        from pyspark.sql import Window
        from pyspark.sql import functions as F

        # The newest event per posting in this batch (offset breaks a tie in time).
        newest = Window.partitionBy("posting_key").orderBy(
            F.col("observed_ts").desc(), F.col("kafka_offset").desc()
        )
        latest = (
            batch_df.withColumn("_n", F.row_number().over(newest))
            .where("_n = 1")
            .select(
                "posting_key", "company", "company_name", "title", "location", "url",
                "first_published", "relisted",
                (F.col("event") == "posted").alias("is_open"),
                F.col("observed_ts").alias("last_event_at"),
                F.when(F.col("event") == "posted", F.col("observed_ts")).alias("posted_at"),
                F.when(F.col("event") == "closed", F.col("observed_ts")).alias("closed_at"),
            )
        )  # fmt: skip
        if not DeltaTable.isDeltaTable(spark, self.live_path):
            latest.limit(0).write.format("delta").save(self.live_path)
        live = DeltaTable.forPath(spark, self.live_path)
        (
            live.alias("t")
            .merge(latest.alias("s"), "t.posting_key = s.posting_key")
            # Only a newer event changes a row: late or replayed events can't move a job back.
            .whenMatchedUpdate(
                condition="s.last_event_at > t.last_event_at",
                set={
                    "is_open": "s.is_open",
                    "last_event_at": "s.last_event_at",
                    "title": "coalesce(s.title, t.title)",
                    "location": "coalesce(s.location, t.location)",
                    "url": "coalesce(s.url, t.url)",
                    "relisted": "s.relisted or t.relisted",
                    "posted_at": "coalesce(s.posted_at, t.posted_at)",
                    "closed_at": "CASE WHEN s.is_open THEN NULL ELSE s.closed_at END",
                },
            )
            .whenNotMatchedInsertAll()
            .execute()
        )


def run(base: str | Path = "data/stream/delta", bootstrap: str = "localhost:19092",
        available_now: bool = False, every: str = "30 seconds"):  # fmt: skip
    """Start the stream; returns the query (call .awaitTermination())."""
    spark = spark_session()
    base = Path(base)
    raw = (
        spark.readStream.format("kafka")
        .option("kafka.bootstrap.servers", bootstrap)
        .option("subscribe", TOPIC)
        .option("startingOffsets", "earliest")  # first start reads the whole topic
        .option("failOnDataLoss", "false")
        .load()
    )
    writer = (
        parse(raw)
        .writeStream.foreachBatch(DeltaSink(base))
        .option("checkpointLocation", str(base / "_checkpoints" / "kafka_to_delta"))
        .queryName("kafka_to_delta")
    )
    writer = (
        writer.trigger(availableNow=True) if available_now else writer.trigger(processingTime=every)
    )
    return writer.start()


def show(base: str | Path = "data/stream/delta") -> None:
    """Print a short summary of the two tables."""
    from pyspark.sql import functions as F

    spark = spark_session(kafka=False)
    base = Path(base)
    events = spark.read.format("delta").load(str(base / "posting_events"))
    live = spark.read.format("delta").load(str(base / "live_postings"))
    print("posting_events by type:")
    events.groupBy("event").count().orderBy("event").show()
    print("live_postings: open vs closed, by company:")
    live.groupBy("company_name").agg(
        F.sum(F.col("is_open").cast("int")).alias("open"),
        F.sum((~F.col("is_open")).cast("int")).alias("closed"),
        F.sum(F.coalesce(F.col("relisted"), F.lit(False)).cast("int")).alias("relisted"),
    ).orderBy(F.desc("open")).show(25, truncate=False)
    print("newest open postings:")
    live.where("is_open").orderBy(F.desc("posted_at")).select(
        "posted_at", "company_name", "title", "location", "relisted"
    ).show(10, truncate=60)
