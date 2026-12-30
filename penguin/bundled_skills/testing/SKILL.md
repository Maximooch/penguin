---
name: testing
description: Use to reproduce a defect, design regression or integration tests, isolate a flaky test or assess coverage.
---

# Test an observable contract

Identify the behavior a caller can observe. Record the input, expected result,
actual result and any side effects that must remain unchanged. Read the
repository's test commands, fixtures and nearby assertions before choosing
a runner.

## Reproduce a failure

1. Reduce the case to one test with a clear assertion. Keep the failing input
   and use the same configuration as the reported failure.
2. Isolate files, settings, credentials and time. For a remote dependency,
   inject an in-memory transport and block real connections. Use temporary
   directories for writes and clean up resources owned by the test.
3. Run the test before changing the implementation when possible. Confirm
   that it fails for the intended reason.
4. After the fix, run the single test, then the related module and integration
   checks. Record the exact commands and distinguish passes, skips and checks
   that could not run.

## Choose additional cases

Check one ordinary case, a boundary and a failure that could leave partial
state. For retries or reconnects, assert the number of attempts and which
effects occurred exactly once. For concurrency, coordinate tasks with a
barrier or event, force the problematic ordering and bound the wait. Exercise
cancellation before and after resource acquisition.

When a test is flaky, compare isolated and grouped runs. Check shared fixtures,
ordering, wall-clock assumptions and leaked workers. Retain the smallest
deterministic reproduction and explain any remaining uncertainty.
