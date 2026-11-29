# Discord bird banding code bot

Recognizes uppercase four- and five-letter bird/NFC codes, plus lowercase `zeep`,
and offers a **Show me** button. Clicking it returns a private explanation.
`/birdcode` provides an explicit lookup independent of automatic prompt rules.

## Automatic prompts

Each code has its own cooldown in each channel or thread. After a successful
prompt, that code can prompt again when **either**:

- 25 human-authored messages have intervened, excluding the new triggering message; or
- two hours have elapsed.

Messages without bird codes count. Bot and webhook messages do not count.
Messages received while the bot is offline are not counted toward the message
threshold; the time threshold continues to apply.

A common name anywhere in the current message or thread title suppresses the
corresponding automatic prompt. The bot also checks the most recent 25 human
messages within the two hours preceding the current message. It fetches that
history once per candidate message. Bot and webhook messages are excluded.
Thread-title codes are considered only on the original post, and an explanation
in the post body suppresses them too.

Clicking **Show me** decodes the source message (and its title for an original
thread post) without cooldown or common-name suppression. It uses the current
source content; a deleted source cannot be decoded.

## Configuration and operation

Install `requirements.txt`, set `DISCORD_TOKEN`, and run `python bot.py`.
The bot requests the Message Content intent; enable that intent for the application.
The existing `Procfile` provides the worker entry point.

`ENABLED_CHANNEL_IDS` is optional: a comma-separated list of channel IDs. If unset
or empty, all accessible channels are enabled. For threads, either the thread ID
or its parent channel ID can match. Channel access and reply permissions still
apply; history access is needed for historical common-name suppression.

Cooldowns are saved atomically to `bird_code_state.json` beside `bot.py`. Preserve
that file on persistent storage if cooldowns should survive redeployments.
Expired records are pruned when human messages arrive. This state implementation
supports **one bot process**; multiple replicas would need shared state and locking.
On the first run of this version, old daily cooldown records are reset because
they do not contain prompt timestamps. No credentials or runtime state belong in Git.

## Tests

```sh
python -m unittest discover -s tests -v
```

Tests use mocked Discord messages and temporary state files; they do not connect
to Discord or send messages.
