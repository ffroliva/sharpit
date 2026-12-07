# Spike: Live Activity journal window size (D-window)

Status: measured on a workstation and on a runner. The window is 200/200, decided by the maintainer on 2026-12-07
(D-window). The 50 ms ceiling and the 25 ms target are unchanged.

## Question

How many of the newest journal events can the Live Activity journal read (`render_feed`) decide, mask and render while
staying at most 25 ms (half the 50 ms ceiling), for the default read (`FEED_WINDOW_EVENTS`) and for a text query
(`TEXT_WINDOW_EVENTS`)?

## Method

- A throwaway harness, not committed: a 50,000-event ring built once in the plan's mix (40 % SQL with a different
  literal in every statement, 20 % HTTP with distinct routes, 30 % log, 10 % exception).
- It times the whole `render_feed` call at `MASKED`: decide, group, shown-SQL masking for the N+1 key, route and value
  masking, filter, rows, counts, KPIs. It also times the buffer feed that `METADATA_ONLY` falls back to.
- Each figure is the median of five runs, each the best of three, from a cold read (no cache across reads).
- Workstation: 22 CPUs, Windows 11, CPython 3.13.7, run with `uv run --no-sync`. The CPU load is reported with each
  table.

## Numbers (ms)

The first workstation run (load 0-10 %) used the windows the plan predicted:

| Window | MASKED default | MASKED text | METADATA_ONLY default | METADATA_ONLY text |
|---|---|---|---|---|
| 500 | 67.75 | 70.88 | 1.89 | 2.38 |
| 1,000 | 143.14 | 162.62 | 1.88 | 2.34 |
| 2,000 | 216.42 | 274.46 | 1.79 | 2.27 |

No predicted window fits. A profile at window 500 puts about 70 % of the read in masking SQL text: every SQL event in
the window is lexed and masked on every read. Masking alone, without the rest of the read, costs 39 ms at 500 events
(35 ms of it SQL) and 15 ms at 200.

Smaller windows, both windows equal (load about 23 %):

| Window | MASKED default | MASKED text | Text window 500, default = window |
|---|---|---|---|
| 100 | 16.74 | 14.58 | 65.21 |
| 150 | 24.47 | 18.27 | 60.82 |
| 200 | 24.63 | 23.72 | 62.45 |
| 250 | 29.03 | 30.56 | 61.42 |
| 300 | 35.93 | 38.23 | 60.96 |

Under load about 39 %, both windows equal: 150 read 24.87 (default) and 20.11 (text); 200 read 28.08 and 27.03.

Default window 150 with a text window of 200, three repeats (load about 24 %): default 22.76, 22.42, 28.94; text read
29.51, 25.24, 33.78.

## Runner numbers (ms)

The same harness at the commit that set the windows, run twice on a Docker sbx cloud box: 8 vCPU AMD EPYC, Linux,
CPython 3.14.10, load average below 0.4 before and after each pass. "Text at 200" is a text query over a text window
of 200 events with the default window set to the row's window.

| Window | MASKED default | MASKED text (equal windows) | MASKED text at 200 | METADATA_ONLY default | METADATA_ONLY text |
|---|---|---|---|---|---|
| 100 | 14.32-14.56 | 13.50-13.68 | 26.03-26.59 | 1.69-1.72 | 2.07-2.11 |
| 150 | 21.07-21.16 | 19.37-20.07 | 25.56-26.35 | 1.71-1.73 | 2.10-2.12 |
| 200 | 27.33-28.00 | 25.74-26.35 | 26.12-26.24 | 1.71-1.73 | 2.12 |
| 250 | 32.32-33.51 | 32.19-33.17 | 26.83-27.26 | 1.71 | 2.10-2.11 |
| 300 | 37.64-38.40 | 38.39-39.37 | 27.21-28.36 | 1.71-1.72 | 2.09-2.11 |
| 500 | 57.13-58.05 | 63.46-65.20 | 30.84-31.13 | 1.71-1.72 | 2.08-2.12 |

Each cell is the range of the two passes' medians. Against the workstation's smaller-window table (load about 23 %),
the runner's default read is faster at window 100 (14.3-14.6 against 16.74) and 5-15 % slower at 200 to 300 (27.3-28.0
against 24.63 at 200). The text read at a 200-event text window costs 25.6-26.6 ms with a default window of 100 to
200 and rises to 31.1 ms at 500, consistent with the text read also computing the default read's counts and KPIs
over the default window. The metadata-only buffer feed costs about 1.7 ms at every window.

## Verdict

- The predicted 2,000-event window is about nine times over the target, and a 500-event text window is over the
  ceiling itself. Both windows are cut.
- A text window of 200 over a default window of 150 exceeds the target in all three repeats.
- A window below the default page (`activity_max_entries`, 200) cannot fill that page, so 200 is the floor as well as
  the largest window at or under the target on the quietest run (default 24.63, text 23.72).
- Provisional default: `FEED_WINDOW_EVENTS = 200` and `TEXT_WINDOW_EVENTS = 200`. With equal windows, a text query
  searches no events older than the default read does.
- On the runner no window both fills the 200-row default page and stays under the 25 ms target: 150 is the largest
  window under the target (21.1-21.2 ms) and cannot fill the page, and 200 reads 27.3-28.0 ms. Window 200 stays under
  the 50 ms read budget with a margin of about 22 ms, and so does the text read at a 200-event text window (about 26
  ms).
- The window is `FEED_WINDOW_EVENTS = 200` and `TEXT_WINDOW_EVENTS = 200`, decided by the maintainer on 2026-12-07
  (D-window): the 25 ms target is headroom, the 50 ms read budget is the enforced limit. Meeting the 25 ms target at 200 needs a cheaper read, not a smaller window; that is a
  separate proposal.
- A memo of masked values across reads would make a repeated read cheap, but it adds read-path state that BootUI does
  not have, and a cold read stays at the cost above. It is a separate proposal.
