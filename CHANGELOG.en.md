# DB STAT changes

[Русский](CHANGELOG.md) | **English**

## Next version

### Before you update

- A migration is applied: the standard page sizes 10, 20 and 50 become records in the settings.
- Reload the DB STAT pages open in your browser.

### Fixed

- Data and buttons of the previous server do not appear after you switch the connection.
- A closed connection form is not saved and does not switch the server. Escape in the type list does not close the form, Enter saves it.
- A long connection list scrolls.
- The favorites star does not remove an object that was added in another tab.
- The group members chart is drawn, and the "superusers / regular" captions show the right numbers.
- The server decides when a session ends: a wrong computer clock no longer signs you out.
- Starting maintenance does not scroll the table to the top, and its result does not open over another dialog.
- An unexpected server response is shown as an error, not as an empty list.
- Sizes, dates, numbers and word forms are the same on all pages, and the English translation is more complete.
- All buttons and columns are reachable on a phone, in a narrow window and at 200% zoom.
- Better contrast, visible keyboard focus, dialogs return the focus, the menu closes with Escape.

## 1.1

### Before you update

- Back up the application database: the update applies migrations. You can return to 1.0 only with this copy.
- Keep the same `SECRET_KEY` and `DB_CONNECTION_ENCRYPTION_KEY`, otherwise connection passwords cannot be decrypted.
- All users have to log in again once.
- The application now polls connections every 5 minutes to collect history. To turn this off: `METRICS_INTERVAL_SECONDS=0`.
- Finished PDF reports older than 90 days are deleted. To keep them forever: `REPORT_RETENTION_DAYS=0`.
- Behind a reverse proxy set `CLIENT_ADDRESS_HEADER`, otherwise the login lockout is shared by everyone.
- The container now runs 8 threads per process instead of 2, so there may be more connections to your databases.

Step-by-step instructions are in [docs/DEVELOPMENT.en.md](docs/DEVELOPMENT.en.md#update).

### New

- Server health: checks, charts for a day, a week and a month, events, notifications to Slack, Mattermost and Rocket.Chat.
- Heavy queries from `pg_stat_statements`.
- Indexes: unused, duplicate and invalid.
- Resources for Greenplum and Greengage: queues and groups, spill files, bloated tables.
- Access to a connection is granted in the interface.
- The `backup_db` command copies the application database without stopping the application.
- PgBouncer support, including `pool_mode = transaction`.

### Data

- Greenplum and Greengage 6 work: queries are chosen by server version.
- Sizes, dead rows, cache, activity and index scans are collected from all segments.
- "Locks" shows who is really in the way.
- Tables without ANALYZE show an estimated row count instead of zero.
- A partitioned table is one row with its total size.
- A PDF report is created even while a very long query is running on the server.
- Databases in WIN1251, LATIN1 and SQL_ASCII no longer break pages.

### Operations

- You can cancel only a query without closing the session. The action does not touch another session with the same PID.
- VACUUM FULL asks for confirmation and is not repeated after a failure.
- VACUUM and ANALYZE without rights end with an error instead of "completed".
- Changing a connection's address cancels queued operations, so they never run on the new server.
- Administrators see each other's jobs and can cancel them.

### Security

- Password guessing is limited per user and address, and parallel attempts do not get around it.
- Changing a password ends previous sessions.
- A connection password is not sent to another address; a deleted connection forgets its password and access.
- A connection whose creator was deleted can be taken over only by someone who already has access to it.
- The audit log cannot be changed through Django admin. Logins there are recorded too.
- The first administrator's password is random unless it is set.
- Styles, icons, charts and fonts are part of the project: no internet access is needed.

### Speed and convenience

- Thousands of partitions: tables, schemas and memory open in under a second instead of 10–20.
- A PDF over a slow network is created about three times faster.
- A database server that hangs does not delay the others.
- Full SQL text with copying, page addresses and the Back button, refresh without losing the selection.
- English mode does not translate object names or SQL.
- Easier to use from the keyboard and on a phone, with better text contrast.

## 1.0

First release.
