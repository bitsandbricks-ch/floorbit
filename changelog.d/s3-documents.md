### Added

- Switch config copies and archived events can live in an S3-compatible bucket instead of the
  database (`FLOORBIT_S3_BUCKET`, `FLOORBIT_S3_ENDPOINT`, `FLOORBIT_S3_REGION`, `FLOORBIT_S3_PREFIX`,
  `FLOORBIT_S3_ACCESS_KEY[_FILE]`, `FLOORBIT_S3_SECRET_KEY[_FILE]`); off unless set. Existing ones move
  there by themselves, or all at once with `flask --app app storage move-blobs` (`--back` brings them home).
