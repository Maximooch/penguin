# Local notebook execution

The `code_execution` tool runs a stateful IPython worker for a local session,
agent and working directory. It runs as your OS user. A worker can read
the files and environment accessible to that user. Treat a request to run
Python with the same care as a shell command.

The worker is unavailable in hosted or isolated runtimes and protected
command scopes. A separate process keeps cell changes to the current
directory, environment and standard streams out of the server. It does
not enforce a security sandbox. Kernel sandbox settings and the archive
protection flag disable this notebook.

## State and timeouts

- The executor retains up to four interpreters, retiring the least recently
  used one when a new scope needs a slot. A return after eviction, timeout,
  worker failure or server restart starts a new namespace.
- A cell starts in the selected working directory. Python variables persist
  between successful cells. Save important results to files before changing
  the working directory or leaving a session.
- The time limit comes from `PENGUIN_TOOL_TIMEOUT_CODE`, then
  `PENGUIN_TOOL_TIMEOUT`, then 300 seconds. An expired deadline prevents a
  queued cell from starting. The built-in executor stops the timed-out
  worker and never replays a cell automatically. File changes that have
  already happened remain in place.
- The encoded request is limited to 1 MiB. The displayed response is
  limited to 131,072 characters. Use files for larger data. Interactive
  stdin is unavailable. Native programs should use the process tools.
- A custom injected in-process executor still reports `code_execution_busy`
  until a timed-out call returns. It cannot be terminated safely by Penguin.

## Named processes

Python integrations can keep importing `ProcessManager` from
`penguin.utils`. The private `penguin.utils.process_manager` module has
been retired. Each manager delegates to the standard process supervisor.
Use `await manager.enter_process(name)` to get an attachment with an
asynchronous `read(size)` method. Reads wait for up to five seconds.
Output uses the supervisor's bounded capture and stream labels.

Leaving an attachment keeps the process alive for later use. Stop it
explicitly with `await manager.stop_process(name)` or close the manager
with `await manager.close()`. Close a standalone `NotebookExecutor` with
`await executor.close()`. Closing it releases both interpreters and named
processes.
