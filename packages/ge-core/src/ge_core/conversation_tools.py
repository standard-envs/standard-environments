"""The operation catalogue shared by conversation harnesses and the API broker."""

EVIDENCE_TOOLS = (
    "context",
    "run",
    "trials",
    "task_files",
    "task_file",
    "analysis_files",
    "analysis_file",
    "trial_files",
    "trial_file",
)
PROMPT_TOOLS = ("prompts", "read_prompt", "prepare_proposal")
TOOLS = (*EVIDENCE_TOOLS, *PROMPT_TOOLS)
TOOL_SPEC = [
    {
        "type": "function",
        "name": "ge",
        "description": (
            "Read explicitly selected GE evidence or prepare an isolated prompt "
            "proposal. Call context first. File tools take the matching task_id, "
            "trial_id or analysis_id and path; listings accept offset or directory; "
            "text reads accept offset/search. prepare_proposal requires request_id "
            "UUID, rationale and changes containing path, base_digest and full "
            "content. No tool approves or launches changes. "
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "operation": {"type": "string", "enum": list(TOOLS)},
                "arguments": {"type": "object"},
            },
            "required": ["operation", "arguments"],
            "additionalProperties": False,
        },
    }
]
