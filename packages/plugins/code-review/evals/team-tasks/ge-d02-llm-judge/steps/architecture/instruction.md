The skills are installed in: /opt/review-skills
Use the review-architecture skill. You are the `architecture` reviewer.
Review the change between git refs 6048d4ad611e2ef432b1a3feb7b47eb7bfa05389 and 87ff05a77d6034465622845f44f28de43d40ea43 in the repository in /workspace/repo.
Write your findings to /workspace/review/findings.architecture.json. Write no other file and do not edit the repository.
Before anything else, print your skill file on its own, in a command that prints nothing else, and read it to its last line.
It is long. If the output says it was truncated or stops early, print the missing lines by line range until you have read all of it.
Your skill folder may have a `references/` folder beside the skill file. List it, and read every file in it to its last line, one file per command; if output is truncated, read the missing lines by line range. These files are part of your instructions, not optional reading.
Then read the change one file at a time, each in a command of its own. If output is truncated, read the missing lines before you go on. Never judge a file you have not read all of.
What the change is meant to do: Nightly backup also mirrors the batch bucket's jobs/ (the run data) and skill2env/.
