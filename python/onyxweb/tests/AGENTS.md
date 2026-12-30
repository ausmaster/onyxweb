# Tests: the general contract

Read this file in full before you read or change a test in `python/onyxweb/tests` or
`python/server/tests`. Read it again after a context compaction. The root `AGENTS.md` names
the contracts (C1 to C18); this file says how each one is tested.

## The method

A contract file tests its contract with a few general checks. Each check runs over a corpus.

- **A general check** states a property that holds for every input. Examples: "every view of
  a page agrees", "a fetch leaves nothing for the next fetch", "a refused request names its
  cause".
- **A corpus** is a table of inputs: pages, options, requests, sequences of calls.
- **An edge case is an input in the corpus**, never a test function and never a set of
  assertions. Every check reads every input.
- **A check compares against the whole**: the document, a fresh client, the stored output. It
  does not compare against values picked by hand for 1 input.

The count of test functions in a contract file stays near the count of properties the
contract states. The corpus grows; the checks do not.

`python/onyxweb/tests/test_c8_output_model.py` is the reference: 4 checks over `CORPUS`.

## A fix or a feature

1. Find the general check that states the behaviour.

2. Run it on an input that shows the fault. When the corpus holds no such input, add it.

3. See the check fail for the right reason. Then change the product.

4. When no check states the behaviour, the contract lacks a property. Add the check, and run
   it over the whole corpus.

These are faults in a change, and a review rejects them:

- A test named after a fix, a bug or an issue.
- A test name longer than 3 words. A check is named for its subject (`test_views`), and its
  docstring states the property.
- A second test for a behaviour that a general check already states.
- An input that makes no check fail when its behaviour breaks.
- An assertion on a hand-picked value where the check can compare against the whole.

## Stored output

A check of the form "the output equals the stored one" keeps its expected output in
`golden/<contract>/<input>.json`.

- The files are generated. Run the contract file with `UPDATE_GOLDEN=1` to rewrite them; in
  that mode the test skips, so a rewrite never shows as a pass.
- Never edit a stored file by hand, and never rewrite one to turn a red run green.
- The diff of a stored file is the change a caller sees. The pull request explains each hunk.
- Stored output pins values. A property that can be stated as an invariant is stated as an
  invariant, because an invariant also holds for inputs nobody wrote down.

## Cost

- A test launches a browser only when its contract is about launching or closing one. Every
  other test uses the shared client.
- An input that needs a real browser runs through 1 entry route. The other routes reach the
  same core, so they run against the fake client.
- A test waits for an event, not for a fixed time, wherever the product gives an event.

## Workers and servers

- The suites run on xdist workers. Each worker has its own Chrome and its own profile.
- Ports are what workers can share. A test keeps a port bound for as long as it needs it, or
  draws a fixed port from its worker's own range.
- Both conftests make the `httpserver` fixture threaded. A server a test builds itself is
  threaded too, or a spare socket that Chrome holds open stalls it.

## Removal

- A test or an input that no deliberate break can make fail is deleted.
- When a general check covers an older test, the same change deletes the older test.
- A contract file written before this method is reworked before a change adds to it.

## Proof for a rework

A rework of a contract file reports 3 things:

1. The deliberate breaks the old file catches, each one switched on, seen red, and restored.

2. The same breaks against the reworked file. Each one is red there too.

3. Lines, test functions, cases and seconds, before and after.
