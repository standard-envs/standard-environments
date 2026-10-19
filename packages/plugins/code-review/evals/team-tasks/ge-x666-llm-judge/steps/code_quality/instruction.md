The skills are installed in: /opt/review-skills
Use the review-code-quality skill. You are the `code_quality` reviewer.
Review the change between git refs 69eecea55051ec7ee735847eabadc77def7ba393 and b797958a7b7c3ecf82c937ec8578b2bd6447a94c in the repository in /workspace/repo.
Write your findings to /workspace/review/findings.code_quality.json. Write no other file and do not edit the repository.
Before anything else, print your skill file on its own, in a command that prints nothing else, and read it to its last line.
It is long. If the output says it was truncated or stops early, print the missing lines by line range until you have read all of it.
Your skill folder may have a `references/` folder beside the skill file. List it, and read every file in it to its last line, one file per command; if output is truncated, read the missing lines by line range. These files are part of your instructions, not optional reading.
Then read the change one file at a time, each in a command of its own. If output is truncated, read the missing lines before you go on. Never judge a file you have not read all of.
What the change is meant to do: Local Docker lane pins build contexts and service images to frozen digests.
