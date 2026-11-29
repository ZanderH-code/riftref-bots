import tempfile
import unittest

import notify_sender
import notify_store

TOKEN = 'a' * 48
OPENID = 'mock-openid-value'


class Response:
    def __init__(self, status=200, data=None):
        self.status = status
        self.data = {} if data is None else data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


class Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


class SenderTests(unittest.IsolatedAsyncioTestCase):
    def sender(self, responses, **kwargs):
        async def token(force=False):
            return TOKEN
        self.session = Session(responses)
        return notify_sender.ProactiveSender(
            self.session, 'app', 'secret', api='https://api.example',
            auth_api='https://auth.example', token_provider=token, **kwargs)

    async def test_payload_has_no_passive_reply_identifiers(self):
        sender = self.sender([Response(200, {'id': 'message'})])
        result = await sender.send_proactive(OPENID, 'x' * 3000)
        self.assertEqual(result, {'status': 200})
        url, kwargs = self.session.calls[0]
        self.assertIn('/v2/users/', url)
        self.assertTrue(url.endswith('/messages'))
        self.assertNotIn(OPENID, kwargs['json'])
        self.assertEqual(set(kwargs['json']), {'content', 'msg_type'})
        self.assertNotIn('msg_id', kwargs['json'])
        self.assertNotIn('event_id', kwargs['json'])
        self.assertNotIn('msg_seq', kwargs['json'])
        self.assertLessEqual(len(kwargs['json']['content'].encode()), 1800)
        self.assertEqual(kwargs['headers'], {'Authorization': 'QQBot ' + TOKEN})

    async def test_access_token_endpoint_and_cache(self):
        session = Session([Response(200, {'access_token': TOKEN, 'expires_in': 7200}),
                           Response(200, {}), Response(200, {})])
        sender = notify_sender.ProactiveSender(
            session, 'app', 'secret', api='https://api.example',
            auth_api='https://auth.example')
        await sender.send_proactive(OPENID, 'one')
        await sender.send_proactive(OPENID, 'two')
        self.assertEqual(len(session.calls), 3)
        auth_url, auth_kwargs = session.calls[0]
        self.assertEqual(auth_url, 'https://auth.example/app/getAppAccessToken')
        self.assertEqual(auth_kwargs['json'], {'appId': 'app', 'clientSecret': 'secret'})

    async def test_error_mapping_and_safe_messages(self):
        cases = ((304031, 'user_closed'), (304049, 'rate_recipient'),
                 (40034100, 'rate_recipient'), (304050, 'rate_global'),
                 (40054005, 'duplicate'), (500, 'transient'),
                 (400, 'platform'))
        for code, reason in cases:
            with self.subTest(code=code):
                sender = self.sender([Response(400 if code != 500 else 500,
                                               {'code': code, 'message': 'secret body'})])
                with self.assertRaises(notify_sender.NotifySendError) as caught:
                    await sender.send_proactive(OPENID, 'body')
                self.assertEqual(caught.exception.reason, reason)
                self.assertNotIn(OPENID, str(caught.exception))
                self.assertNotIn(TOKEN, str(caught.exception))
                self.assertNotIn('secret body', str(caught.exception))

    async def test_auth_and_transport_errors_are_safe(self):
        sender = self.sender([Response(401, {'message': 'secret'})])
        with self.assertRaises(notify_sender.NotifySendError) as caught:
            await sender.send_proactive(OPENID, 'body')
        self.assertEqual(caught.exception.reason, 'auth')
        self.assertNotIn(OPENID, str(caught.exception))

        class Broken:
            def post(self, *args, **kwargs):
                raise OSError('connection to mock-openid-value failed')
        async def token(force=False):
            return TOKEN
        sender = notify_sender.ProactiveSender(
            Broken(), 'app', 'secret', token_provider=token)
        with self.assertRaises(notify_sender.NotifySendError) as caught:
            await sender.send_proactive(OPENID, 'body')
        self.assertEqual(caught.exception.reason, 'transient')
        self.assertNotIn(OPENID, str(caught.exception))

    async def test_passive_flush_acknowledges_only_successes(self):
        with tempfile.TemporaryDirectory() as directory:
            store = notify_store.NotifyStore(directory)
            for index in range(4):
                store.enqueue({'body': str(index), 'key': str(index)})
            sent = []

            async def send_text(text):
                if len(sent) == 1:
                    raise RuntimeError('send failed')
                sent.append(text)

            with self.assertRaises(RuntimeError):
                await notify_sender.flush_passive(store, send_text, limit=3)
            self.assertEqual(len(sent), 1)
            self.assertEqual(store.count(), 3)
            # First item was acknowledged; failed second remains at the head.
            self.assertEqual(store.peek()[0]['body'], '1')
            self.assertIn('（1/3）', sent[0])


if __name__ == '__main__':
    unittest.main()
