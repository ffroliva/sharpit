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

The wrapped methods hold the whole call: `Client._send_handling_auth` of httpx, `Session.send` of requests, `urlopen` of
urllib3, `OpenerDirector.open` and `ClientSession._request` of aiohttp. `Client.send` of httpx stays the original, because
the outbound URL check of the `security-sinks` sensor finds that function by its code.

## Consequences

- The name of a resource that is not on the list is hidden, so two routes of an API can read alike.
- A short host label made of letters only cannot be recognized as a secret and is shown.
- A client that sharpit cannot wrap, because another tool replaced its method with an object that is no plain function,
  is not observed. A warning in the log names it, and the event count of `rest-client` is reported as incomplete.
- When another tool wrapped a client after sharpit did, uninstalling leaves sharpit's function inside that wrap. It then
  passes every call through.
- A call of another client, of `http.client` used directly or of a compiled library is not recorded.
- A model call without an OpenTelemetry span in the calling context appears as an outbound call.

## Enforced by

- `tests/engine/test_import_boundary.py` permits the clients' names in that one file.
- `tests/engine/capture/test_outbound.py` covers the events, planted secrets, other tools' wraps and removal.
- `tests/engine/capture/test_outbound_overhead.py` holds the cost of a call to a budget.
