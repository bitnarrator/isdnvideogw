# Troubleshooting H.221 synchronization

Start the gateway with `python3 gateway.py serve --debug`. If a gateway
service is already running, enable debug logging on that instance.
Debug output goes to stderr and can contain phone numbers and parts of
stream URLs. Redact these before sharing logs.

Keep an AVM Alice call connected for at least 60 seconds. To compare it
with a single-channel call, copy the configuration, set `channels = 1`
under `[line]` and run `python3 gateway.py -c FILE serve --debug`.

## Read the events for each call and B channel

The following labels match the gateway logs.

- `Frame alignment lost` marks a loss of frame alignment.
  `mono` is the monotonic timestamp in seconds. `Interval` is the interval
  since the previous loss on the same receiver. The first loss has no
  interval. Use these intervals to identify periodic failures. Status
  reports appear roughly every five seconds regardless of errors.
- `Reason=FAW` indicates frame alignment word errors in three consecutive
  sub-multiframes (SMFs). `Reason=MFA` indicates three consecutive invalid
  multiframe alignment patterns. Both thresholds can be reached together.
- `Phase` counts SMFs from 0 to 7. The channel number, expected counter
  (`MFExpected`) and observed counter (`MFActual`) refer to the last completed
  multiframe. Decoded values may be unreliable during alignment loss.
  `None` means unknown.
- `Reacquisition` measures the time from loss detection to reacquisition,
  including the time spent searching for alignment.
- `PeerSync` tracks the received A bit. Changes during call setup are
  expected. A change alone does not increment the local loss counter.

## Interpret the status reports

Error counts, peer state changes and multiframe counter jumps accumulate
throughout the call. A jump means the counter departed from its expected
descending sequence modulo 16. Corrupted counter bits can also cause jumps.

`B1LeadMs` compares the latest decoded SMF on each channel in 20 ms
steps modulo 2.56 seconds. Values range from −1280 to +1260 ms.
A positive value means B1 is ahead. Event delivery order can affect a
single reading.

`RxInterval` measures the time between the last two Python data events
for a timeslot. Partial blocks and batched delivery affect this value.
`RxMax` and `ProcessingMax` report the longest arrival interval and
processing time since the previous report. B1 processing includes
transmission and synchronous logging. The time spent writing a report
appears in the next measurement window.

These measurements do not capture USB timestamps or osmo-e1d buffer levels.
Compare events on both B channels with E1 statistics to narrow down the cause.
