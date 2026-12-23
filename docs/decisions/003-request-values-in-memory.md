# Request values in memory

## Status

Implemented for command, file-path, SQL-statement and observed outbound-URL sinks in 0.11.0, and for expressions, templates and the URLs of `httpx`, `httpx2` and `aiohttp` in 0.13.0. Request-value matching remains opt-in and disabled by default.

## Decision

When `SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true` and the security-sinks sensor is enabled, sharpit reads eligible query and path parameter values from the request scope at the first sink check. It holds them in a bounded in-memory entry for the lifetime of the request, up to 60 seconds, and drops the entry when the request ends. The matcher compares values verbatim against command arguments, file paths, SQL statements and supported outbound URLs; in a file path only, `/` and `\` are the same character. It does not follow transformations or track taint. Matching values are redacted from process, file, SQL and URL rows; an owned match may produce a `request-input-in-sink` row in Side Effects.

The value of a parameter named exactly `password`, `passwd`, `secret`, `token`, `apikey`, `api-key`, `api_key`, `authorization`, `proxy-authorization` or `cookie`, in any case, is held for redaction only. BootUI does not hold it. sharpit does, because a held value is what hides it in a process or file row; it gives no row and no hash, for every kind of sink. A value given to such a parameter and to another one belongs to the other one, so it still gives a row there.

`get_side_effects` ends with five figures, so that "nothing reached a sink" can be told from "not checked": `requestValueMatching`, `unconfirmedSinkMatches`, `requestValuesHeld` (values kept since the start, not requests), `requestValueChecksSkipped` and `requestValueChecks`. A figure that is not known is `-1`, never `0`. `requestValueChecksSkipped` counts every gap sharpit can see, and is `-1` when a text sink is off, because what it would have checked is not counted.

The Side Effects store retains only masked row fields and in-memory hashes used for confirmation. Hashes are never emitted. Secret-looking parameter names and path segments are masked at every output exposure. A request that has no route template is attributed using the path already reduced by capture, then masked per segment.

The security-sinks sensor checks command, file-path, SQL-statement and observed outbound-URL sinks. It does not observe work performed after the endpoint returns, including a `FileResponse` opening a file in a worker thread. Absence of a finding is not evidence that the application is safe.

An expression row (`eval`, `exec`, `compile`) or a template row (the source given to Jinja2) holds the names of the matched parameters and never the text, which can hold a literal secret. The value's place in the text is not known, so the row is shown only once a second request confirms that the text varies with the value. A parameter named like a credential is redacted as before and gives neither row and no hash of its own. The rule is `is_credential_name` in `src/sharpit/engine/masking.py`, applied to the name as the request gave it, before a name that is not kept is replaced; a name that does not decode counts as one. It compares whole words, split at every character that is not a letter and at a change from lower to upper case: `new_password`, `apiKey` and `user[password]` are credentials, while `keyword`, `author` and `sort_key` are not and give rows. Words written together without a change of case are one word, so `csrftoken` gives a row. The rule decides only whether a row appears; what is masked follows the masking rules, whatever the parameter is called. A template source that could not be read is counted in the sensor's reason as not checked.

`httpx`, `httpx2` and `aiohttp` raise no audit event that names a URL. One function of each is watched instead: `Client.send`, `AsyncClient.send` and `BaseConnector.connect`. A request is read only when it is exactly the library's own class, from the fields it stores, and none of its code runs. The user name and password are left out before the URL is compared; the values in its query are compared and never kept, and the row holds the query's names. A request that could not be read is counted in the sensor's reason as not checked.

The URL such a client stores is not always the one the application wrote: `../` is resolved, the host is written in small letters, an international host is encoded and, by `httpx`, a default port is dropped. A value such as `../admin` is then no longer in it. When the call was given its URL as text (`get`, `post`, `request` and `stream` of `httpx` and `httpx2`, and every method of `aiohttp.ClientSession`), the library's own calling function still holds that text, so it is compared too, without its user name and password. A relative URL joined to a `base_url` gives a row without a target. The text is read only when a value of the request holds something a client may rewrite, that is, anything but small letters, digits, `-` and `_`. The variables of the application's own functions are never read.

A host is hidden in every URL row when it holds a secret, whichever client made the call and at every exposure. Because `httpx`, `aiohttp`, `requests` and `urllib3` write a host in small letters, it is read both as stored and in capitals. A JWT and a Google API key (`AIza`) are recognized only by a mix of the two, so they are not recognized in a host written in small letters. An ordinary label of 20 letters and digits that starts with `akia` or `asia` is hidden as well.

## Rationale

Request-scoped, bounded retention allows sharpit to identify an unchanged request value at a supported sink without keeping the value in a row, log, exception, or output. Opt-in activation makes the additional comparisons explicit. Matching unchanged text gives a narrow observation with a clear limit: transformed values and work outside the endpoint's live request are not covered.

## Consequences

The feature requires both the `security-sinks` sensor and `SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true`. It observes outbound URLs through `urllib`, `http.client`, `requests`, `urllib3`, `httpx`, `httpx2` and `aiohttp`. `http.client`, `requests` and `urllib3` are observed only after the connection succeeds, so a call to a host that does not resolve gives no row. `httpx` and `httpx2` are observed with the URL a call starts with, not one that a redirect leads to. A call that the application makes to itself in process, through `ASGITransport`, gives a row as any other. A `URL` object given to `httpx`, `httpx2` or `aiohttp`, a request built before the call, and every call of `requests` and `urllib3` are compared only as the library rewrote the URL, so a value such as `../admin` gives no row there. Work after the request ends and values transformed before reaching the sink are outside its coverage. A missing row must not be interpreted as a safety verdict.

## Enforced by

- `src/sharpit/engine/sensors/sinks/values.py` implements bounded request-value matching; the sensor and store tests cover retention, redaction, and confirmation.
- `src/sharpit/engine/sensors/sinks/text.py` implements the expression and template sinks; `tests/fastapi/test_text_sinks.py` and `tests/engine/sensors/test_text_sinks.py` cover it.
- `src/sharpit/engine/sensors/sinks/clients.py` reads the URLs of the watched HTTP clients; `tests/fastapi/test_url_sinks.py` and `tests/engine/sensors/test_url_clients.py` cover it.
- `src/sharpit/engine/collectors/sideeffects/display.py` masks and presents Side Effects rows; `tests/engine/collectors/sideeffects/test_display.py` and `tests/safety/test_security_sinks_rows_safety.py` cover the output boundaries.
