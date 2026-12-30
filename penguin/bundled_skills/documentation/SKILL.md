---
name: documentation
description: Use to write or revise a README, API reference, migration guide, tutorial or public docstring.
---

# Document a working path

Identify the reader, their starting state and what they should accomplish.
Trace each public name, default, flag and error to the implementation, schema
or a current test. Keep planned features separate from released behavior.

## Write the example first

1. Start with the smallest useful task. State prerequisites such as the
   working directory, version, authentication method or optional dependency.
2. Use the repository's actual command runner and public imports. Show safe
   placeholders for credentials and identify values the reader must supply.
3. Explain the expected output or visible state change. Include a check the
   reader can use to confirm success.
4. Describe the most likely failure, how to recognize it and how to recover.
   For a migration, state what existing installations must change and how
   to reverse the change when possible.

## Verify the document

Run safe examples in an isolated environment or check them against contract
tests. Mark unverified steps clearly. Check relative links, heading anchors
and code fences with the project's documentation tooling. Use the surrounding
style for docstrings and spelling. Update related quickstarts, reference pages
and navigation when the same public behavior appears in several places.
