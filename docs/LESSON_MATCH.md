# Would past lessons fit new prompts?

The idea: when you send a prompt, engram shows the one stored lesson that fits it, and otherwise stays silent. Nothing in engram does this. `bench/lesson_match.py` measures whether it would be worth having, before it is built.

**Outcome (2026-12-24): not built.** A run over a real vault and real prompts failed the bar below by a wide margin under all three rules, though the synthetic trial had looked good. The closest matches by meaning scored about as high as the good ones in the trial, so a high score showed a shared topic, not a useful lesson. Run it on your own vault before reopening the idea.

[RETRIEVAL_EVAL.md](RETRIEVAL_EVAL.md) cannot answer this. It checks whether the right thought is among the top 10 of a search someone chose to run. A lesson that comes up by itself has no search behind it, most prompts have no fitting lesson, and a wrong one costs attention every time. So the question here is whether there is a score above which the top lesson usually helps.

## What it measures

For each prompt, three rules each pick one lesson:

| Rule | Picks | Score |
|---|---|---|
| `meaning` | the nearest vector | cosine similarity |
| `words` | the best keyword match, English function words left out | BM25 |
| `both` | the nearest vector among the 10 best keyword matches | cosine similarity |

- A lesson is a thought with the prefix `Lesson`, `Pattern`, `Decision`, `Friction`, `Resolution` or `Workflow`.
- Only lessons created before the prompt's session began count. A later one did not exist yet, and one written during the session is already in the conversation.
- A lesson counts once per session, at its best score, because it would not be raised twice.

Each rule's lessons are sorted by score and cut after the first 10, 20 and 30. A cut stands for a gate: "show a lesson only at this score or more". For each cut the report gives how many of the shown lessons helped, how many different lessons they were, and how many helped per 100 prompts.

## The rule for reading it

Fixed before any result was read: the idea is worth building only if, at some cut with **at least 20 lessons shown, at least 75% would have helped**. Below that it interrupts more than it helps, and a search you or the assistant asks for is the better tool.

- 15 of 20 leaves real doubt: the true share could be as low as about 53% (95% Wilson interval). Treat a bare pass as a reason to judge more prompts, not to build.
- Up to six cuts can pass (three rules, two cuts of 20 or more), so the best one looks a little better than it is.
- Look at the number of different lessons too. Twenty hits on one lesson show that this lesson belongs in your standing instructions, not that the idea works.

## Over synthetic data

```bash
uv run python -m bench.lesson_match trial
```

It uses the 156 synthetic thoughts of the retrieval benchmark and the 60 prompts in `bench/fixtures/lesson_match_prompts.jsonl`, written as someone types them in a coding session. 26 have a lesson worth raising, 14 touch the topic of a lesson that would not help, and 20 are about something else. `fits` lists the lessons worth raising, labelled before any score was read.

This checks the method and compares the rules with each other. Its shares say nothing about your vault: the mix of prompts is made up, and so is how many of them a lesson fits. The trial therefore prints no verdict.

Measured 2026-12-24 on a Linux machine with the pinned `BAAI/bge-small-en-v1.5`. The 156 thoughts include 114 lessons. Three of the cuts it prints:

| rule | shown | helped | share | lowest score shown |
|---|---:|---:|---:|---:|
| `meaning` | 10 | 10 | 1.00 | 0.804 |
| `meaning` | 20 | 16 | 0.80 | 0.736 |
| `meaning` | 30 | 21 | 0.70 | 0.708 |
| `words` | 10 | 8 | 0.80 | 13.094 |
| `words` | 20 | 14 | 0.70 | 10.795 |
| `words` | 30 | 18 | 0.60 | 7.693 |
| `both` | 10 | 10 | 1.00 | 0.804 |
| `both` | 20 | 16 | 0.80 | 0.736 |
| `both` | 30 | 21 | 0.70 | 0.701 |

- The score does separate fitting lessons from the rest: the ten best all help, and past the 35th nothing `meaning` adds helps.
- `meaning` beats `words`, and asking for shared words as well (`both`) gains nothing here.
- Do not carry a gate over from this table. Here 43% of the prompts have a fitting lesson; in real use far fewer will, so the same gate would let through a larger share of wrong ones.

## Over your own memory

```bash
uv run python -m bench.lesson_match real
```

It draws 300 prompts at random from the Claude Code sessions in `~/.claude/projects`, picks the lessons, then shows you up to 90 pairs one at a time and asks whether seeing that lesson would have helped. Answer `y` or `n`; `u` takes back the last answer; `q` stops, and the same command goes on where you left off. The pairs come shuffled, without the rule or the score, so neither sways the answer. At the end it prints the table and the verdict.

Answer `y` only when the lesson would have changed what happened next. "Related" is an `n`.

| Option | Effect |
|---|---|
| `--vault NAME`, `--config PATH` | another vault, as for `engram brief` |
| `--transcripts PATH ...` | other transcripts, files or folders |
| `--prompts N`, `--depth N` | prompts drawn (300), lessons judged per rule (30) |
| `--seed N` | another random draw |
| `--include-sensitive` | also match `sensitive` thoughts |
| `--restart` | discard the review, with its answers, and start over |

What it reads and keeps:

- The index is opened read-only, so it is safe beside the daemon, and nothing is written to the vault. The only model it runs is the on-device embedder, and it uses no network.
- `block` thoughts never appear, `sensitive` ones only with the option, and a tier `mcp.withhold_bodies_for` withholds never does.
- Sessions a program started (`claude -p`, the SDKs), subagent turns, slash commands and text the client added are left out, and so are prompts under four words.
- The pairs and your answers are kept in `~/.local/state/engram/lesson-match.json`, readable by you alone. Secret-shaped strings in prompts are redacted, but it is your own text: delete the file when you are done. The final table and verdict hold only numbers and the model's name.

## Limits

- Fits are one person's judgement, made with hindsight.
- A lesson edited later is matched as it reads today, not as it read then.
- The embedder reads the first 512 tokens of a prompt; prompts are cut to 2000 characters for both rankings.
- It counts wrong interruptions and helpful ones, not the lessons that should have come up and did not.
- The time per prompt is measured with the model already loaded. A hook that starts fresh for each prompt also pays the load time shown in the report, every time, unless the daemon answers it.
