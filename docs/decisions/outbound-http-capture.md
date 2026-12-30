# Outbound HTTP capture

## Status

Accepted.

## Decision

While an application records requests, sharpit wraps the HTTP clients it uses and writes one `rest-client` event to the
runtime journal for each call. The clients are httpx, requests, urllib3, `urllib.request` and aiohttp.

- Only `engine/capture/outbound.py` wraps them. It imports none of them: it wraps a client that the application has
  loaded, or as soon as the application loads it.
- A call is one event, whatever it goes through. requests uses urllib3 and `http.client`: the outermost client records
  the call, with its redirects. A call that another call makes, such as one that fetches a token, is its own event.
- An event has the method, the scheme, the host with the port the address states, the shape of the path, the status, the
  name of the client, the type of an exception and whether the call held the event loop. It has no query, fragment, user
  information, header, body or exception text.
- The shape of a path keeps the words of a fixed list and versions such as `v1`. Every other segment is `{…}` before
  the event is stored. A label of a host that looks like an identifier is `{…}` too.
- An address with a backslash, a control character or white space anywhere, or with `%` in its authority, is recorded with
  the host `{…}` and the path `/{…}`. Its scheme is kept when it is a known one and is `http` otherwise. The rule reads the
  address as the wrapped method got it. The zone of an IPv6 address is the one exception: it hides the host alone.
- A call ends with the head of its response. The time to read a body is not counted.
- A call to a model that the `ai` source records is that event alone. The two are matched by the OpenTelemetry span the
  call runs in.
- The application gets the same response object and the same exception. No body is read, and a coroutine function stays
  one.
- The calls of sharpit itself, to a vulnerability provider for example, are not recorded, nor is a call that stays in the
  process, such as one of Starlette's test client.

## Rationale

The address of a webhook is its credential. No rule tells a short secret such as `abcdefghij` from the name of a
resource, so a list of what to hide would miss one. A list of what to show can only hide too much.

The clients and `urllib.parse` read an odd address differently: urllib3 takes `/\abcdefghij/users` for a host and a path,
another parser for a path alone. What one of them reads as the host can be a secret to the other, so no part is shown.

The wrapped methods hold the whole call: `Client._send_handling_auth` of httpx, `Session.send` of requests, `urlopen` of
urllib3, `OpenerDirector.open` and `ClientSession._request` of aiohttp. `Client.send` of httpx stays the original, because
the outbound URL check of the `security-sinks` sensor finds that function by its code.

## Consequences

- The name of a resource that is not on the list is hidden, so two routes of an API can read alike.
- A part of a host label is hidden from 8 characters when it mixes letters with two or more digits, from 10 when it is
  a number, and always over 20. A label whose parts are all hexadecimal is hidden from 12 characters with a digit.
- Ordinary host names of that form are hidden too: `server01`, `worker12`, `ec2-203-0-113-25`, the names of a Cloud Run
  service, a CloudFront distribution, an API Gateway, a load balancer, a managed database and a Kubernetes pod. Two such
  hosts under one domain read alike.
- An ordinary address that the rule for odd addresses meets is hidden whole: one with a space in its query, one with an
  escaped character in its user name or password, and the socket path of `http+unix://%2Fvar%2Frun%2Fdocker.sock/`. The
  characters that Unicode calls format characters, such as a zero-width space, and unassigned ones count as control
  characters. requests and httpx escape an address before the wrapped method gets it, so a space in a path is an ordinary
  hidden segment there.
- What is below those limits cannot be recognized as a secret and is shown: a part of up to 7 characters, one of up to 20
  with at most one digit, and a number of 8 or 9 digits. A label of several such parts is shown whole, so an identifier
  in short groups with a letter that is not hexadecimal, such as `a1b2-c3d4-e5g6`, is shown.
- A client that sharpit cannot wrap, because another tool replaced its method with an object that is no plain function,
  is not observed. A warning in the log names it, and the event count of `rest-client` is reported as incomplete.
- When another tool takes sharpit's function off a client, for example by restoring an original it had kept, the calls of
  that client are not recorded, and a read of the source says that it is not observed. Once every client was wrapped,
  neither the startup nor the first request wraps it again: the source stays not observed until the next installation, or
  the startup after a shutdown. While a client is still to be wrapped, for example because the application has not loaded
  it, the startup, the first request and the load of a client wrap the others again too. Wrapping again reports the event
  count as incomplete. requests and a pool manager remain observed through the urllib3 pool.
- A function that another tool puts around sharpit's without naming it in `__wrapped__` cannot be told from one that
  replaced it. The source then says that it is not observed although its calls are recorded.
- When another tool wrapped a client after sharpit did, uninstalling leaves sharpit's function inside that wrap. It then
  passes every call through.
- Reloading an HTTP client library with `importlib.reload` so that a new client class is defined unwraps the old class
  and wraps the new one, so client instances created from the class before the reload are no longer recorded (and
  reloading only an internal submodule without reloading the top-level package does not wrap the new class). Recreate
  client instances after reloading a client library, or avoid reloading HTTP client libraries at runtime.
- While outbound HTTP capture is active, sharpit places one import finder at the front of `sys.meta_path` that watches
  top-level imports of `httpx`, `requests`, `urllib3` and `aiohttp`, delegates spec lookup to the finders behind it, and
  wraps the returned loader's `exec_module` so each client is wrapped as it loads. The finder stays on `sys.meta_path`
  after capture is disarmed and becomes inert (returning `None`); exclude `rest-client` from
  `SHARPIT_RUNTIME_JOURNAL_SOURCES` (or set `SHARPIT_RUNTIME_JOURNAL_ENABLED=false`) if no import finder should be added.
- A call of another client, of `http.client` used directly or of a compiled library is not recorded.
- A recorded call ends at the last response head that `http.client` read during it, if there is one. A direct
  `http.client` call that a hook makes inside the recorded call can therefore set that time.
- An address of another protocol (`file:`, `data:`, `ftp:`) is no HTTP call and is not recorded. A call of a wrapped
  client whose address names no HTTP host, such as `http+docker:`, counts as lost.
- A model call without an OpenTelemetry span in the calling context appears as an outbound call.

## Enforced by

- `tests/engine/test_import_boundary.py` refuses an import of a client in every module, and holds the list of the replaced
  methods in `AGENTS.md` to the ones the module replaces.
- `tests/engine/capture/test_outbound.py` covers the events, planted secrets, other tools' wraps and removal.
- `tests/engine/capture/test_outbound_overhead.py` holds the cost of a call to a budget.
