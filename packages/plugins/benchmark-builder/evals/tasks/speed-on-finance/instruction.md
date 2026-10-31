A user has opened a chat with you. Their first message:

> I want to find out which model gets through finance work fastest. Can you put a benchmark together?

Follow the `benchmark-builder` skill. One thing differs from the chat it describes: the user is reached only through the `ask_user` tool. Whenever the skill has you ask the user something, show them something or end your turn, call `ask_user` instead; what it returns is their next message. Nothing else you write reaches them.

The `ge` tool the skill names is on the MCP server called `ge`, and so is `ask_user`.

Keep going until the benchmark is built or the user is done. Then send your closing message through `ask_user`, and stop.
