"""Bridge and other nonparticipant senders cannot prove delivery via local replies."""
import json
from pathlib import Path
import sys
import unittest

from test_query import MailboxCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib' / 'query'))
from envelopes import publication_time  # noqa: E402


class BridgeQueryTests(MailboxCase):
    def test_strict_and_compat_classify_external_senders_conservatively(self):
        for sender in ('phone-bridge', 'slack-bridge', 'discord-bridge', 'external-bridge', 'unlisted-person'):
            with self.subTest(sender=sender):
                self.letter(sender, **{'from': sender})
                strict = self.query('from=' + sender)
                self.assertIn('answered: "unknown"', strict)
                self.assertIn('reply_route: "external"', strict)
                card = self.query('from=' + sender, compat=True)['cards'][0]
                self.assertEqual((card['answered'], card['reply_route']), ('unknown', 'external'))
        self.letter('normal', **{'from': 'alpha'})
        self.assertIn('answered: "no"', self.query('from=alpha'))
        card = self.query('from=alpha', compat=True)['cards'][0]
        self.assertEqual((card['answered'], card['reply_route']), ('no', 'letterbox'))

    def test_sender_with_a_mailbox_is_a_participant_not_a_name_pattern(self):
        for folder in ("inbox", "processed"):
            (self.box / "phone-bridge" / folder).mkdir(parents=True)
        self.letter("registered", **{"from": "phone-bridge"})
        self.assertIn('reply_route: "letterbox"', self.query('from=phone-bridge'))
        card = self.query('from=phone-bridge', compat=True)['cards'][0]
        self.assertEqual((card['answered'], card['reply_route']), ('no', 'letterbox'))

    def test_external_recipient_also_uses_conservative_route(self):
        self.letter("outward", agent="alpha", **{"from": "alpha", "to": "unknown-target"})
        self.assertIn('reply_route: "external"', self.query('to=unknown-target'))
        card = self.query('to=unknown-target', compat=True)['cards'][0]
        self.assertEqual((card['answered'], card['reply_route']), ('unknown', 'external'))

    def test_owed_card_uses_external_route_and_does_not_claim_delivery(self):
        self.letter('phone', type='info', requires_ack='false', **{'from': 'phone-bridge'})
        result = self.command('query', 'view=owed', 'to=beta')
        self.assertEqual(result.returncode, 0, result.stderr)
        card = json.loads(result.stdout)['cards'][0]
        self.assertTrue(card['relay'])
        self.assertEqual((card['reply_route'], card['answered']), ('external', 'unknown'))

    def test_unattested_external_id_time_is_never_assumed_utc(self):
        fields = {'id': '2026-01-01T120000-phone-bridge-info-message-deadbeef',
                  'from': 'phone-bridge', 'to': 'beta'}
        self.assertEqual(publication_time(fields, id_utc_attested=True, participants={'alpha', 'beta'}),
                         (None, 'id_unspecified'))
        self.assertEqual(publication_time({**fields, 'from': 'alpha'}, id_utc_attested=True,
                                          participants={'alpha', 'beta'})[1], 'id_utc_attested')


    def test_strict_external_missing_sent_never_uses_id_time(self):
        ids = {}
        for sender in ('phone-bridge', 'external-bridge', 'alpha'):
            ident = '2026-01-01T120000-' + sender + '-info-topic-deadbeef'
            ids[sender] = ident
            self.letter(ident, type='info', sent='', **{'from': sender})
        dated = '2026-01-01T120001-phone-bridge-info-dated-deadbeef'
        self.letter(dated, type='info', sent='2026-01-01T12:00:01Z', **{'from': 'phone-bridge'})
        for bound in ('since=2025-12-31T00:00:00Z', 'until=2026-01-02T00:00:00Z'):
            with self.subTest(bound=bound):
                out = self.query('to=beta', bound)
                self.assertIn('count=2 scanned=4 unknown_time=2', out)
                self.assertIn('id: "' + ids['alpha'] + '"', out)
                self.assertIn('id: "' + dated + '"', out)
                self.assertNotIn('id: "' + ids['phone-bridge'] + '"', out)
                self.assertNotIn('id: "' + ids['external-bridge'] + '"', out)
        for bound in ('since=2026-01-02T00:00:00Z', 'until=2025-12-31T00:00:00Z'):
            with self.subTest(bound=bound):
                out = self.query('to=beta', bound)
                self.assertIn('count=0 scanned=4 unknown_time=2', out)


if __name__ == '__main__':
    unittest.main()
