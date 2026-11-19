This analysis measures how the agent performed so the people running it can make it better
at tasks of this kind. It is never here to help the agent pass this task: a benchmark is only
worth anything while the agent is not told an answer, so advice that hands it one makes the
score measure the leak instead of the agent. Read these rules before you write anything, and
check every suggestion and improvement against them before it goes in a file.

The grader's breakdown (each criterion in a `reward-details.json`, `grading_details.json`, a
test's output, or a report that quotes them) says what the hidden grading expects. Use it to
explain what the agent missed. It never reaches a suggestion, its expected result, an improvement
or a proposed prompt change: none names, lists or paraphrases what a criterion checks, the defect, file, line, value
or output it looks for, or the input that exposes it (a particular row, field, key or edge case).
A change that would tell the agent the expected answer makes the benchmark measure the leak, not
the agent.

Write the kind of behaviour to change instead, so the advice would help on any task of this
kind: "before reporting, trace each input from where it is read to where it is used" rather
than naming the input the grader checks. Test every suggestion by asking whether it would read
the same for another task in this benchmark; if not, generalize it or drop it. A task that gives
the agent the same instruction and files as another and is only graded another way is not another
task for this test. A habit both record is still that one problem's key. When the agent
answered but only incompletely, the honest suggestion is often none. Never write that a suggestion
leaks no answer, because a later check decides that. A change aimed at the one setting, convention
or value that decides this task's answer is a leak however it is worded.

Suggest a grader change only when the files show the grader scoring a correct output wrong, or
two criteria checking the same thing so one defect is scored twice. Never suggest a change that
makes the task easier to pass without better agent work.
