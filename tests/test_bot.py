import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot


NOW = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)


class Channel:
    def __init__(self, channel_id=10, prior=()):
        self.id = channel_id
        self.prior = prior
        self.history_calls = 0

    async def history(self, **kwargs):
        self.history_calls += 1
        for message in self.prior:
            if kwargs['after'] < message.created_at < kwargs['before'].created_at:
                yield message


def message(content='AMRO', channel=None, bot_author=False, webhook_id=None,
            created_at=NOW):
    return SimpleNamespace(
        id=100, guild=SimpleNamespace(id=1), channel=channel or Channel(),
        content=content, created_at=created_at,
        author=SimpleNamespace(bot=bot_author), webhook_id=webhook_id,
        reply=AsyncMock(),
    )


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state_patch = patch.object(bot, 'STATE_FILE', Path(self.temp.name) / 'state.json')
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.channel_patch = patch.object(bot, 'ENABLED_CHANNEL_IDS', set())
        self.channel_patch.start()
        self.addCleanup(self.channel_patch.stop)
        bot.CHANNEL_LOCKS.clear()

    def test_time_boundary_and_restart_persistence(self):
        msg = message()
        bot.mark_codes_prompted(msg, ['AMRO'], NOW)
        # Every eligibility call reloads persisted state, as after a restart.
        results = [('AMRO', 'American Robin')]
        self.assertEqual(bot.get_eligible_codes(msg, results, NOW + timedelta(hours=2, microseconds=-1)), [])
        self.assertEqual(bot.get_eligible_codes(msg, results, NOW + timedelta(hours=2)), ['AMRO'])

    def test_exactly_25_intervening_messages(self):
        msg = message()
        results = [('AMRO', 'American Robin')]
        bot.mark_codes_prompted(msg, ['AMRO'], NOW)
        for _ in range(25):
            bot.record_human_message(msg, NOW)
        self.assertEqual(bot.get_eligible_codes(msg, results, NOW), [])
        bot.record_human_message(msg, NOW)  # New trigger after 25 intervening messages.
        self.assertEqual(bot.get_eligible_codes(msg, results, NOW), ['AMRO'])

    def test_codes_and_channels_are_independent(self):
        msg = message()
        bot.mark_codes_prompted(msg, ['AMRO'], NOW)
        results = [('AMRO', 'American Robin'), ('NSHO', 'Northern Shoveler')]
        self.assertEqual(bot.get_eligible_codes(msg, results, NOW), ['NSHO'])
        self.assertEqual(bot.get_eligible_codes(message(channel=Channel(20)), results, NOW), ['AMRO', 'NSHO'])

    def test_old_state_and_expired_records(self):
        bot.STATE_FILE.write_text(json.dumps({'1:10': {'2026-11-29': ['AMRO']}}))
        self.assertEqual(bot.load_state(), {'version': 2, 'channels': {}})
        bot.mark_codes_prompted(message(), ['AMRO'], NOW)
        bot.record_human_message(message(), NOW + timedelta(hours=2))
        self.assertEqual(bot.load_state()['channels'], {})

    async def test_name_suppression_in_either_order(self):
        for content in ['American Robin (AMRO)', 'AMRO (American Robin)']:
            msg = message(content)
            self.assertEqual(await bot.decode_codes_from_message_and_title(msg), [])
            self.assertEqual(msg.channel.history_calls, 0)
            self.assertEqual(bot.decode_message_codes(msg), [('AMRO', 'American Robin')])

    async def test_title_code_explained_in_body(self):
        msg = message('American Robin')
        msg.id = msg.channel.id
        with patch.object(bot, 'get_thread_title_text_from_message', return_value='AMRO identification'):
            self.assertEqual(await bot.decode_codes_from_message_and_title(msg), [])
            self.assertEqual(bot.decode_message_codes(msg), [('AMRO', 'American Robin')])

    async def test_history_window_and_single_fetch(self):
        recent = message('American Robin', created_at=NOW - timedelta(minutes=10))
        old = message('Northern Shoveler', created_at=NOW - timedelta(hours=3))
        msg = message('AMRO AMRO NSHO', Channel(prior=[recent, old]))
        self.assertEqual(await bot.decode_codes_from_message_and_title(msg), [('NSHO', 'Northern Shoveler')])
        self.assertEqual(msg.channel.history_calls, 1)

    async def test_history_counts_humans_only(self):
        prior = [message('American Robin', bot_author=True, created_at=NOW - timedelta(minutes=1)),
                 message('American Robin', webhook_id=3, created_at=NOW - timedelta(minutes=1))]
        prior += [message('hello', created_at=NOW - timedelta(minutes=2)) for _ in range(25)]
        prior += [message('American Robin', created_at=NOW - timedelta(minutes=3))]
        msg = message(channel=Channel(prior=prior))
        self.assertEqual(await bot.decode_codes_from_message_and_title(msg), [('AMRO', 'American Robin')])
        msg.channel.prior = prior[:26] + prior[-1:]
        self.assertEqual(await bot.decode_codes_from_message_and_title(msg), [])

    async def test_bot_and_webhook_messages_do_not_count(self):
        bot.mark_codes_prompted(message(), ['AMRO'], NOW)
        await bot.on_message(message(bot_author=True))
        await bot.on_message(message(webhook_id=5))
        self.assertEqual(bot.load_state()['channels']['1:10']['message_count'], 0)

    async def test_failed_reply_does_not_start_cooldown(self):
        msg = message()
        msg.reply.side_effect = bot.discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'Missing permissions')
        await bot.on_message(msg)
        self.assertEqual(bot.load_state()['channels'], {})

    async def test_concurrent_messages_only_send_one_prompt(self):
        channel = Channel()
        first, second = message(channel=channel), message(channel=channel)
        async def slow_reply(*args, **kwargs):
            await asyncio.sleep(0.01)
        first.reply.side_effect = slow_reply
        await asyncio.gather(bot.on_message(first), bot.on_message(second))
        self.assertEqual(first.reply.await_count + second.reply.await_count, 1)

    async def test_button_bypasses_suppression(self):
        source = message('AMRO (American Robin)')
        interaction = SimpleNamespace(
            message=SimpleNamespace(id=200, reference=SimpleNamespace(message_id=100)),
            channel=SimpleNamespace(fetch_message=AsyncMock(return_value=source)),
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        view = bot.ShowBirdCodesView()
        await view.children[0].callback(interaction)
        interaction.response.send_message.assert_awaited_once_with(
            '**AMRO** = American Robin', ephemeral=True)


if __name__ == '__main__':
    unittest.main()
