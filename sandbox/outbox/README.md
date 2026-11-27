# sandbox/outbox — SMTP sink mailbox

This directory is empty by design. Nothing is ever really sent anywhere.

When the mock vendor world in `src/billwarden/vendors.py` is running, its
minimal SMTP sink listens on `127.0.0.1:8825`. Any mail the agent "sends" to a
sandbox address (e.g. `disputes@cloudbox.sandbox.local`) is written here as a
plain `.eml` file named `<timestamp>_<n>.eml`. No mail leaves this machine.

To inspect what the agent sent, just open the files in this directory.
