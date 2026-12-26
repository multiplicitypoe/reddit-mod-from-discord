# Contributing to modmail

Start with one decision you want to improve. Open a pull request with a fictional example, what the moderator should see, and a case where the same advice would be wrong. The owner reviews changes and decides when to deploy. No live credentials or mail exports are needed.

## Follow a case through the code

| Step | Where to look |
| --- | --- |
| Read the conversation and verify the member and item | [Devvit mail](devvit/src/server/mail.ts) and [item lookup](devvit/src/server/mailContext.ts) |
| Gather earlier links, parents and ban notices | [Sources](src/reddit_mod_from_discord/discord_ui/mail_sources.py) and [history](src/reddit_mod_from_discord/discord_ui/mail_history.py) |
| Suggest an action and check the draft | [Recommendations](src/reddit_mod_from_discord/discord_ui/mail_advice.py) and [local decisions and Plan](src/reddit_mod_from_discord/discord_ui/mail_plan.py) |
| Show the thread, draft and buttons | [Inbox and threads](src/reddit_mod_from_discord/discord_ui/mail_topics.py) and [actions](src/reddit_mod_from_discord/discord_ui/mail_cards.py) |

## Requests to return after a permanent conduct ban

For a first request after most of a verified one-year wait, show the same review a moderator would get after the anniversary. The date still matters for an early refusal. Keep the original date, and never restart the wait for asking early.

Read up to 50 visible comments since the ban outside the paired communities. Show the actual sample size. Check concerning replies against their surrounding conversations. Distinguish a personal attack on another participant from a frustrated reaction to a story about someone else. Handle disputes over the original facts separately.

Only a moderator can choose to lift a ban. The action form separates the member reply from an optional, editable private note in that modmail conversation. If either is unconfirmed, check the thread before acting again.

## Moderator applications

[Application review](src/reddit_mod_from_discord/discord_ui/applications.py) runs on first delivery of a new application in an enabled inbox. [Devvit](devvit/src/server/application.ts) pages through up to 1,000 recent posts and 1,000 recent comments across Reddit. Only contributions in the paired communities enter the review. Each note shows how many were read and how many were found. These are sample counts. Deleted content, sensitive posts and text beyond 10,000 characters per item or 220,000 overall can limit coverage. The reviewer reads the returned text in batches, then checks up to two examples against the original exchanges. Form answers stay out of the model calls.

A red note needs either a confirmed personal attack or no community activity in a nonempty, uncapped visible history. A limited sample with no matches, mixed conduct or weak evidence gets yellow. Green needs a checked constructive example and at least three readable items. Blue adds activity on ten days in the last 90 or a statement about moderation experience or helping on the community Discord. Treat those statements as self-reported.

The first 20 applications per community per UTC day can use the conduct review. After that the note shows counts only. The private note leaves the conversation open. Follow-ups, duplicate deliveries and card refreshes never submit a new assessment. Keep applications out of automatic replies and archiving.

## Comparing a second implementation

A good first PR would compare decisions offline for the same member message. Start with a post that was held and then approved. A reply linking the live post makes sense. Change the example so the member now asks about a different post. The old suggestion should expire.

Compare the recommended **action**, the **reason** a moderator sees, and the **reply** a member would receive. Keep any private note separate. For the Discord result, inspect `Plan.why`, `draft`, `post`, `close`, `archive_first` and `closing_note`. A draft tied to approval can only be sent after approval succeeds.

For a future handoff, match the community, conversation, member message and current revision. Use one sender per turn. If another worker already handled it, refresh the Discord thread. If delivery is uncertain, check Reddit before retrying. Test a late follow-up, a changed target, a moderator stepping in and a timeout after a successful reply.

## Run locally

Use Python 3.11 and Node 24. From the repository root, in a fresh virtual environment, run

```sh
python -m pip install -r requirements.txt pytest
PYTHONPATH=src python -m pytest -q tests/test_mail*.py tests/test_applications.py
(cd devvit && npm ci && npm test)
```

Run the full Python suite with `PYTHONPATH=src python -m pytest -q tests`. Use synthetic cases only. Keep private conversations, screenshots, logs and deployment configuration out of commits and pull requests.

## Replies that go out without a press

When a filter held a post and it's up now, the bot sends the fixed "Your post is up now!" reply itself and closes the conversation. It only does this for a first message, after checking on Reddit that the post is up and theirs, and when a separate check is at least 90% sure the reply answers everything they asked. Questions about avoiding the filter, another post or a moderator's decision stay on the card. Every other reply needs a moderator.
