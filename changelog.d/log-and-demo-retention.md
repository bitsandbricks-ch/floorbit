### Added

- `FLOORBIT_AUDIT_RETENTION_DAYS` (90 days by default): older audit entries are removed from the
  database once an hour. Every audit entry is also printed to the container's log (`[audit] {...}`),
  which keeps the whole trail.
- `FLOORBIT_DEMO_RETENTION` (7 days by default): what the demo's live feed adds (timeline, check-in
  history, recording, sightings and telemetry of the demo devices) is removed once an hour when older.

### Changed

- Logs in the database (audit log, timeline, recording) are cut by deleting their oldest lines in
  small batches instead of being written again.
