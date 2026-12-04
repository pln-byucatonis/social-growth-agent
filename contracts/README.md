# Growth Desk ↔ ops portal contracts

JSON Schema draft 2020-12. The ops portal keeps identical copies of these files; change both in the same release.

| Contract | File | Written by | Read by |
| --- | --- | --- | --- |
| Media inbox sidecar v1 | `media_inbox_sidecar.v1.schema.json` | portal "Send to Growth Desk" → `s3://pln-dam/social-agent/media/inbox/<source>/<id>.json` | `pln_agent/media_inbox.py` |
| Calendar feed v1 | `calendar_feed.v1.schema.json` | portal Events → `s3://pln-dam/social-agent/calendar/ops-events.json` | `pln_agent/calendar_feed.py` |
| Talent handles v1 | `talent_handles.v1.schema.json` | portal people → `s3://pln-dam/social-agent/talent/handles.json` | `pln_agent/talent_handles.py` |
| Episode clip sidecar (`pln-episode-clip/1`) | `episode_clip_sidecar.v1.schema.json` | pln-fast-aws episode pipeline | `pln_agent/episode_inbox.py` |
| Ops DB v1 | `ops_db.json` | portal (tables); agent writes `social_post.origin`, `social_post.media.growth` | `ops_sources.py`, `audience.py`, `scout.py`, `curation.py`, `moment_finder.py`, `ops_link.py` |

`ops_db.json` lists, under `reads` and `writes`, the tables and columns the agent uses; as a schema it validates the
`{"growth": {...}}` value merged into `social_post.media`. Each file carries a `version`.

`examples/<contract>.<case>.json` must match; `examples/invalid/<contract>.<case>.json` must not. The agent's tests
(`tests/test_contracts.py`) feed both to the real readers and check its SQL names only listed ops columns.
Check any file or S3 object: `python scripts/contracts_check.py <file | s3://bucket/key | s3://bucket/prefix/>`.
