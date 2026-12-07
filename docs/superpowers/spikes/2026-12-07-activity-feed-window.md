# Spike: Live Activity journal window size (D-window)

Status: provisional default, workstation only. Plan step 2 (the same harness on a CI or sbx runner) has not run; the
window is pinned only after that run. The 50 ms ceiling and the 25 ms target are unchanged.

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

## Verdict

- The predicted 2,000-event window is about nine times over the target, and a 500-event text window is over the
  ceiling itself. Both windows are cut.
- A text window of 200 over a default window of 150 exceeds the target in all three repeats.
- A window below the default page (`activity_max_entries`, 200) cannot fill that page, so 200 is the floor as well as
  the largest window at or under the target on the quietest run (default 24.63, text 23.72).
- Provisional default: `FEED_WINDOW_EVENTS = 200` and `TEXT_WINDOW_EVENTS = 200`. With equal windows, a text query
  searches no events older than the default read does.
- These numbers come from one workstation, and 200 sits at the target with no margin: under 39 % load it read 28.08
  (default) and 27.03 (text). The runner measurement decides the pinned value; if 200 is over the target there, the
  read itself must get cheaper rather than the window going below the page.
- A memo of masked values across reads would make a repeated read cheap, but it adds read-path state that BootUI does
  not have, and a cold read stays at the cost above. It is a separate proposal.
