# What the "just posted" check remembers between rounds (stream/cloud.py): one item per tier A
# company, keyed by its slug, holding its postings as gzipped JSON plus a version number for
# optimistic locking. Provisioned at 5 read and 5 write units: inside the always-free 25/25,
# and each 15-minute round reads 20 small items and writes only the companies that changed.
resource "aws_dynamodb_table" "stream_state" {
  name           = "job-radar-stream-state"
  billing_mode   = "PROVISIONED"
  read_capacity  = 5
  write_capacity = 5
  hash_key       = "company"

  attribute {
    name = "company"
    type = "S"
  }

  point_in_time_recovery {
    enabled = false # rebuilt by itself: the first round after a loss only re-records the boards
  }

  server_side_encryption {
    enabled = true
  }
}
