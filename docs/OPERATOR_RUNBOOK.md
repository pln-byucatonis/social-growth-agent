# Growth Desk operator runbook

What runs on its own, what needs a person, and what to do when something breaks. Pages are in the ops portal under
Social > Growth Desk.

## Every day

1. **Factory gauge** (`/gauge`): posts a day, share on autopilot, hours from footage to post, followers. Any problem
   the hourly health check found is listed at the top, with a link.
2. **Run sheet** (`/runsheet`): review each post on one card (rendered video, caption, slot). Approve books the next
   open slot. Use *Rewrite with my notes* to send a draft back to the writers with what to change.
3. **Autopilot** (`/autopilot`): what autopilot approved this week. *Pull back* anything that shouldn't go out; it
   returns to review and that lane's streak restarts.
4. **Dropped** (`/dropped`): what the editor, critic or a reviewer took out, with the reason. Restore if wrong.

## What runs on its own

| When | What | Where |
| --- | --- | --- |
| every minute | publisher, autopilot (switched-on lanes only), status polling | `worker._tick` |
| hourly | pipeline health → CloudWatch `PLN/SocialAgent` → alarms → `pln-social-agent-health` email | `health.py` |
| every 6 h | ops clips, AI inbox, sent footage (`media_inbox`), episodes, calendar feed, event packs, talent handles, ops post links | `worker._tick` (do_ops) |
| daily | token keep-warm for every connected account | `oauth.keep_warm` |
| weekly | which hook angles beat each account's typical post (fed to the writers) | `learning.py` |
| daily 10:00 / 10:15 / 10:30 UTC | ops portal ingest: Instagram, Facebook, YouTube | EventBridge `pln-social-ingest-*` |

## Autopilot

- A lane is one account × one format. It may post on its own when a person has switched it on (and the global switch
  is on) **and** people approved its last **20** posts in a row. Each post also needs a writers'-room critic score of
  **8/10** or better.
- Always held for a person: sponsor content, rights blockers or review flags, names not confirmed, PREDCT/market
  clips, validation errors, posts the writers' room hasn't scored.
- Any reject or pull-back resets the lane's streak, so it stops posting on its own until people approve 20 in a row
  again. The global switch on `/autopilot` stops every lane at once; the publish kill switch stops all publishing.

## Inputs

- **Send to Growth Desk** (Clip Library, DAM): footage plus a sidecar land in `pln-dam/social-agent/media/inbox/`.
  Ticked "PLN owns this footage" → drafted right away; otherwise it waits for a licence in Assets & rights.
- **Events** (ops portal `/events`): each save rewrites `pln-dam/social-agent/calendar/ops-events.json`. Every event
  gets a preview (4 days out), day-of, highlights (once footage dated that day is in Assets) and recap brief.
- **Briefs** (`/briefs`): brand, goal, date, how many → planned drafts. **Brand voice** (`/voice`): rules that feed the
  writer, editor and critic.
- **Talent handles** (ops portal people records): exported to `pln-dam/social-agent/talent/handles.json`. Confirmed
  athletes may be tagged with exactly that handle; any other `@handle` scores zero.

## Alarms (email to the `pln-social-agent-health` topic)

| Alarm | Means | Do |
| --- | --- | --- |
| no new drafts | nothing drafted for worked accounts in 24 h, or the agent stopped reporting | check App Runner logs; check sources on `/gauge` |
| nothing published | no post out in 48 h | run sheet: anything approved and booked? publishing on? |
| post failed | a publish failed | open the post; the error is on the run sheet status strip |
| runner stalled | a runner task in progress > 6 h | Agent Team: close it, or check the CodeBuild runner |
| review queue over 30 | > 30 posts waiting for 3 h | work the run sheet, or park accounts that can't post |
| Meta login expiring | < 14 days left | Accounts → Connect with Meta |

## Deploy

**Normally nothing to do: merge to `main` and it ships.** GitHub Actions `Deploy` (`.github/workflows/deploy.yml`):

1. runs the full CI (`ci.yml`: unit tests in 8 shards + the suite on Postgres 16); red CI = no deploy
   the Postgres jobs gate too (set the repository variable `PG_BLOCKING=false` only as an emergency escape hatch).
   Pull requests can't merge until the `ci-ok` check passes (required on `main` in the repository's branch rules);
2. `git archive` of the merged commit → `s3://pln-social-agent-build-975050328168/src/agent-src.zip`;
3. CodeBuild `pln-social-agent-build` (`deploy/buildspec.yml`) pushes ECR `pln-social-agent:<git sha>` and
   `:latest`, and first copies the outgoing `:latest` to `:previous`;
4. App Runner StartDeployment (auto-deploy stays off) and waits for the operation to SUCCEED;
5. smoke test (`scripts/smoke.py`): `/healthz` 200 with `ok: true`, and `/internal/tick` refuses a keyless call;
6. if step 4 or 5 fails it **rolls back automatically** to the image that was live before the run and
   the job goes red (look at the run's log and summary).

Deploys and rollbacks queue behind each other (never two at once); if several merges land while one deploys,
only the newest is deployed next. Re-deploy main by hand: Actions → Deploy → Run workflow. Tables are created on start.
Portal: Amplify builds `main` on merge.

**PRs:** CI runs on every pull request and branch push; mark the `ci-ok` check as required on `main`.
Shards are balanced from `scripts/test_timings.json`; after big test changes refresh it (time each module,
write seconds per module) so shards stay even. New test modules are picked up automatically.

### Roll back

- **GitHub:** Actions → Rollback → Run workflow (branch `main`), `tag` = `previous` (the image live before the
  last build), a git sha of an earlier deploy, or a `sha256:` digest. It re-points `:latest`, redeploys, smoke tests.
- **Laptop** (AWS credentials for account 975050328168): `scripts/rollback.sh [previous|<sha>|sha256:…]`.
- Pick a tag: `aws ecr describe-images --repository-name pln-social-agent --query
  'reverse(sort_by(imageDetails,&imagePushedAt))[:15].[imagePushedAt,imageTags]' --output table`.
- A rollback only swaps the image; it does not undo database migrations. Fix forward with a new merge.

### If GitHub Actions is down (manual path)

From a clean checkout of the commit to ship, with AWS credentials, region us-east-1:

```bash
git archive --format=zip -o /tmp/agent-src.zip HEAD
aws s3 cp /tmp/agent-src.zip s3://pln-social-agent-build-975050328168/src/agent-src.zip
aws codebuild start-build --project-name pln-social-agent-build \
  --environment-variables-override name=IMAGE_TAG,value=$(git rev-parse HEAD),type=PLAINTEXT
# wait for SUCCEEDED: aws codebuild batch-get-builds --ids <build id> --query 'builds[0].buildStatus'
scripts/apprunner_deploy.sh          # StartDeployment + wait for SUCCEEDED
python3 scripts/smoke.py https://mrcgdq8d2e.us-east-1.awsapprunner.com
# bad? scripts/rollback.sh previous
```

Without the override the build is tagged `manual-<UTC timestamp>`. Run the tests first
(`python -m unittest discover -s tests`, or one CI shard: `python scripts/test_shards.py --shards 8 --index 0 --run`).

## Schema migrations (agent database `growth`)

The Postgres schema is the numbered files in `migrations/postgres/` (`001_init.sql`, `002_additive_columns.sql`, ...).
On start the app applies any file not yet recorded in `schema_migrations` (version, name, applied_at, checksum), in
order, in one transaction under a Postgres advisory lock: a second instance starting at the same time waits, then
finds nothing to do. If a file fails, the whole run rolls back and the app does not start (App Runner keeps the old
version serving). SQLite (local dev, tests) still builds straight from `db.TABLES`.

- **Never edit a migration that has been applied anywhere.** Its checksum is recorded; a changed file stops the
  boot with "applied migration(s) were edited". Restore the file and put the change in a new one.
- **To change the schema:** edit `db.TABLES` / `db.INDEXES`, then `python -m pln_agent migrate --make <name>` writes
  the next numbered file (new tables, added columns, indexes; drops and type changes are listed as comments for you
  to write by hand). Review it and commit both. `tests/test_migrations.py` fails while the two disagree.
- No `CREATE INDEX CONCURRENTLY`, `VACUUM` or `ALTER TYPE ... ADD VALUE` (they cannot run in a transaction). A
  migration waits at most 60 s for a table lock, then fails the boot rather than stall the live app.
- **Check before a deploy:** `python -m pln_agent --db "$PLN_DATABASE_URL" migrate --status` (applied, pending,
  edited files, and columns `db.TABLES` has that the database lacks; exit 1 if a file was edited) and
  `migrate --dry-run` (what would run). `migrate` applies them by hand.
- **Baseline:** production was built before numbered migrations. On its first start with this code the migrator
  sees the tables but no `schema_migrations`, records `001_init` as applied without running it, then runs `002`,
  which adds any column or index an older boot missed (and takes no locks when nothing is missing).

## Contracts with the ops portal

`contracts/` holds the JSON Schemas (draft 2020-12) for what the portal and the agent exchange: the media inbox
sidecar, the calendar feed (`ops-events.json`), talent `handles.json`, the episode clip sidecar
(`pln-episode-clip/1`), and `ops_db.json` (the portal tables and columns the agent reads, and the two it writes:
`social_post.origin` and `social_post.media.growth`). The portal keeps identical copies. A reader skips a file that
does not match and says why (Assets → inbox results, the calendar refresh result). To check a file by hand:

    python scripts/contracts_check.py s3://pln-dam/social-agent/calendar/ops-events.json
    python scripts/contracts_check.py s3://pln-dam/social-agent/media/inbox/
    python scripts/contracts_check.py --list

A change either side needs is a contract change: edit the schema here and in the portal in the same release, add
an example to `contracts/examples/` (and a bad one to `contracts/examples/invalid/`). A breaking change is a new
version file, read alongside the old one until the writer has moved.
