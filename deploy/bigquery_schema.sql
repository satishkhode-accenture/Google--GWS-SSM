-- BigQuery audit log table for GWS SSM Renewals
-- Every agent/service action is recorded here with its source reference,
-- rule/agent version, and approver.

CREATE TABLE IF NOT EXISTS `gws_ssm_audit.renewal_events` (
  event_time      TIMESTAMP   NOT NULL,
  case_id         STRING      NOT NULL,
  actor           STRING      NOT NULL,   -- agent or service name
  action          STRING      NOT NULL,   -- e.g. "baseline_built", "quote_created"
  source_ref      STRING,                 -- source system record ID
  approver        STRING,                 -- analyst email if human approved
  details_json    STRING,                 -- JSON blob of additional context
  _ingested_at    TIMESTAMP   DEFAULT CURRENT_TIMESTAMP()
)
PARTITION BY DATE(event_time)
CLUSTER BY case_id, actor
OPTIONS (
  description = "Immutable audit trail for GWS SSM renewal cases",
  partition_expiration_days = 1825   -- 5 years
);
