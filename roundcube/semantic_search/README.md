# roundcube-semantic-search

A Roundcube plugin that answers mail searches by meaning. It sends the query to a local
semantic search service and lists the matching messages, which Roundcube then reads from the
IMAP server as usual. No message text is stored by the plugin.

## Triggering a semantic search

- Turn on **Semantic search (AI)** in the search options menu, or
- start the query with `~`, for example `~papal encyclicals on work`.

Anything else is an ordinary Roundcube search.

## Search service

The plugin calls `POST /search` on the service with a bearer token:

```json
{"mailbox": "user@example.com", "query": "...", "folders": ["INBOX"],
 "since": null, "before": null, "limit": 60, "min_score": 0.3}
```

and expects `{"indexed": true, "results": [{"folder": "INBOX", "uid": 1234}, ...]}`, best
match first. If the service fails, or the mailbox is not indexed, Roundcube runs its normal
search and shows a notice.

## Installation

Copy the plugin into Roundcube's `plugins/semantic_search` folder (on Plesk:
`/usr/share/psa-roundcube/plugins/semantic_search`) and add `semantic_search` to
`$config['plugins']`.

## Configuration

`config.inc.php`:

| Option | Default | Meaning |
| --- | --- | --- |
| `semantic_search_api_url` | `http://127.0.0.1:8095/search` | Search endpoint |
| `semantic_search_token_file` | `/etc/mail-semantic-search/api.token` | File holding the bearer token (readable by the web server) |
| `semantic_search_timeout` | `8` | Request timeout in seconds |
| `semantic_search_limit` | `60` | Maximum number of results |
| `semantic_search_min_score` | `0.30` | Minimum similarity score |

Requires Roundcube 1.6 and PHP 8.0+.

## Search results across pages

Roundcube runs a stored search again in several cases: listing a page while the folder is in
threads mode, changing the sort column, and refreshing the list after a delete, move, flag
change or new mail. Those requests do not carry the query, so the plugin keeps the hits of the
last semantic search in the session and answers re-runs of the same search with them. It also
keeps threads mode off while semantic results are listed, because they have no thread structure.

## Tests

`tests/pagination_test.php` runs Roundcube's own search and paging code with an in-memory IMAP
server and a stub search service. Point it at a Roundcube source tree of the deployed version:

```bash
RC_DIR=/path/to/roundcubemail-1.6.22 php tests/pagination_test.php
```
