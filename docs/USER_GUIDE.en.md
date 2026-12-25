# DB STAT user guide

[Русский](USER_GUIDE.md) | **English**

Installation and server settings are described in [DEVELOPMENT.en.md](DEVELOPMENT.en.md), changes by version in [CHANGELOG.en.md](../CHANGELOG.en.md).

## Supported databases

| Database | Versions the tests pass on |
|---|---|
| PostgreSQL | 9.4, 9.6, 12, 14, 16, 17, 18, 19 |
| Greengage | 6 and 7 |
| Greenplum | 6 and 7, based on compatibility with Greengage |

The "Segments", "Resources" and "Distribution" pages apply only to Greenplum and Greengage.

## Roles

| Action | Analyst | Administrator | Superuser |
|---|---|---|---|
| View data of available connections, create PDF reports | yes | yes | yes |
| Add connections, edit and delete own ones | no | yes | yes |
| Grant access to a connection | no | own ones | those available to them |
| Terminate sessions, cancel queries | no | yes | yes |
| Run VACUUM, ANALYZE, EXPLAIN ANALYZE | no | yes | yes |
| View "Audit" | no | yes | yes |
| Create users in Django admin | no | no | yes |

A superuser here is an administrator with superuser status turned on in Django admin. The first user after installation is one.

## Connecting to a database

1. Click the add button next to the connection list and enter the host, port, database, login and password.
2. Choose the database type. It decides which pages are available.
3. To let others see the connection, click the lock button and select the users.

The password is stored encrypted and is never shown in the interface. If you change the server address, you have to enter the password again.

### Rights the connection role needs

- To see other users' queries and sessions: `GRANT pg_monitor TO <role>;` (PostgreSQL 10+, Greenplum and Greengage 7). Older versions need a superuser.
- To cancel queries and terminate sessions: `GRANT pg_signal_backend TO <role>;` or superuser rights.
- For VACUUM and ANALYZE the role must own the table. Without rights the job ends with a "no rights" error.

## Pages

### Infrastructure

| Page | What it shows |
|---|---|
| Database | Database parameters, used connections, transactions, cache hit ratio, server timeouts, extensions |
| Server health | Checks, charts and events. See [below](#server-health) |
| Segments | Segment state: which are down, whether roles are switched, whether there are mirrors |
| Resources | Resource queues and groups, spill files, bloated tables |

### Data

| Page | What it shows |
|---|---|
| Schemas, Tables | Sizes and row counts. A partitioned table is one row; click it to open the partitions |
| Indexes | Size and number of scans; filters for unused, duplicate and invalid indexes |
| Views, Functions, Temporary tables, TOAST tables | Lists of objects, with sizes for tables and views |
| Distribution | Rows per segment and skew. Large tables show an estimate first; a button starts the exact count |

Reading row counts: "—" means there is no data, "≥" means only some partitions have statistics. ANALYZE makes them more accurate.

### Performance

| Page | What it shows |
|---|---|
| Active queries | What is running now. You can cancel only the query, or terminate the whole session |
| Heavy queries | What took the most time. Requires the `pg_stat_statements` extension |
| Sessions | All connections to the server and their state |
| Locks | Who waits for whom and whose query is in the way |
| Transactions | Open transactions that are idle or aborted by an error |

- Click the SQL text to open it in full and copy it.
- The auto-refresh interval is remembered.
- Before cancelling or terminating, the application checks that the session is still the same. If another one now has this PID, nothing is done.

To turn on heavy queries, add `pg_stat_statements` to `shared_preload_libraries`, restart the database server and run `CREATE EXTENSION pg_stat_statements;` in the database you need.

### Administration

| Page | What it shows |
|---|---|
| Memory | Size of data and indexes, server memory parameters |
| Users, Groups | Database roles, their rights and expiry dates |
| Maintenance | Dead rows, time of the last VACUUM and ANALYZE, starting operations |

Maintenance operations:

- They run in the background, so you can close the page. Progress is shown in the list of background operations.
- Administrators see each other's jobs and can cancel them. An identical operation does not start while the first one is running.
- **VACUUM FULL** locks the table for its whole duration, so it asks for confirmation. After a failure it is not repeated automatically.
- The time limit is 10 minutes. `DB_BACKGROUND_STATEMENT_TIMEOUT_MS` changes it.

### PDF reports

A report in Russian or English is created in the background. Finished files are in Settings, in the PDF reports section, and are deleted after 90 days (`REPORT_RETENTION_DAYS`).

### Favorites, audit, settings

- **Favorites** — objects marked with a star.
- **Audit** — logins, changes to connections and access, operations on servers. Records cannot be changed or deleted through the interface.
- **Settings** — theme, language, order and contents of the sidebar.

## Server health

| Check | Warning | Critical |
|---|---|---|
| Connections | 75% used | 90% used |
| Transaction age (XID) | 50% of the limit | 75% of the limit |
| Lag of this replica | 5 minutes | 1 hour |
| Lag of attached replicas | 1 GB of WAL | 10 GB of WAL |
| Unused replication slot | exists | holds 10 GB of WAL |
| WAL archiving | — | the last attempt failed |
| Transaction longer than 15 minutes | exists | longer than 4 hours |
| Forgotten `PREPARE TRANSACTION` | exists | older than 1 hour |
| Waiting for a lock | 1 session | 10 sessions |
| Free disk space on segments | under 20 GB | under 5 GB |

A grey level means the check is not available, usually because the role lacks rights.

**History.** The application polls connections every 5 minutes and keeps the metrics for 30 days. With many connections you can use a longer interval or turn collection off: `METRICS_INTERVAL_SECONDS`.

**Notifications.** Set `ALERT_WEBHOOK_URL` to an incoming webhook of Slack, Mattermost or Rocket.Chat. The application reports a critical event and its end.

## Limitations

- On Greenplum and Greengage the number of index scans is the largest among segments. Lookups by the distribution key that touch one segment may not be counted fully.
- Index scans on replicas are not visible here. Check them before dropping an index.
- Bloated tables are shown only for Greenplum and Greengage.
- Through PgBouncer with `pool_mode = transaction` the lock wait limit does not apply to maintenance. A direct connection is better for VACUUM.
