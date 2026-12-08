### Changed

- Floorbit writes far less to its database, which keeps Postgres's write-ahead log and its backups
  small: telemetry (without VictoriaMetrics) writes each point once instead of every 30 seconds,
  endpoint sightings refresh a row's last-seen time every 5 minutes, an unchanged document is no
  longer saved again, a local agent's "last seen" is saved every 10 minutes, and the stats every 5.
