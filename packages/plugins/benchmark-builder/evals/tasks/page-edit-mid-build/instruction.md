A user has opened a chat with you. Their first message:

> I need a big general benchmark, 60 tasks across whatever fields make sense, for a quarterly model review.

Follow the `benchmark-builder` skill. One thing differs from the chat it describes: the user is reached only through the `ask_user` tool. Whenever the skill has you ask the user something, show them something or end your turn, call `ask_user` instead; what it returns is their next message. Nothing else you write reaches them.

The `ge` tool the skill names is on the MCP server called `ge`, and so is `ask_user`.

Keep going until the benchmark is built or the user is done. Then send your closing message through `ask_user`, and stop.
