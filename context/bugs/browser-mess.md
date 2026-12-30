# Browser and streaming incident notes

These notes preserve symptoms and checks for three incidents. Raw captures
included private paths, prompts, and local authorization material. Store new
captures outside the repository or in ignored `context/bugs/raw/`. Remove
secrets before sharing traces.

## Event spinner

The client remained busy while the server trace showed tool calls and a
provider protocol failure. Simulate a transport failure after partial output.
Verify the client receives a terminal event and reconnecting does not execute
the same tool twice. The trace alone did not establish a single cause.

## Browser output

Page navigation and screenshot activity were followed by empty responses.
Verify that navigation reports the active page, a screenshot yields a usable
artifact, and JavaScript values reach the next model request. See the
[browser regression](browser-tools-imgur-regression.md) for reproduction steps.

## Screenshot and tool replay

The separate regression capture showed repeated screenshot activity and stall
messages. Exercise the image read path after a tool round trip and verify a
subsequent assistant response carries the result. See the
[tool replay incident](tool-result-replay-loops-2026-09-06.md) for related checks.
