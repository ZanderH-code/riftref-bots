import json
import unittest

from aiohttp.test_utils import TestClient, TestServer

from notify_http import create_app

TOKEN = 'k' * 48


class Backend:
    def __init__(self):
        self.response = (202, {'status': 'sent'})
        self.calls = []
        self.error = None

    async def submit(self, payload):
        self.calls.append(payload)
        if self.error:
            raise self.error
        return self.response

    def health(self):
        return {'ok': True, 'enabled': True, 'queue': 2, 'bound': True}


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.backend = Backend()
        self.client = TestClient(TestServer(create_app(self.backend, TOKEN)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_health_and_auth(self):
        response = await self.client.get('/healthz')
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), self.backend.health())
        for headers in ({}, {'Authorization': 'Bearer wrong'}, {'Authorization': 'Basic x'}):
            response = await self.client.post('/notify', json={'body': 'x'}, headers=headers)
            self.assertEqual(response.status, 401)
            self.assertEqual(await response.json(), {'error': 'unauthorized'})
        self.assertEqual(self.backend.calls, [])

    async def test_accepts_bearer_and_forwards_payload(self):
        response = await self.client.post(
            '/notify', json={'title': 't', 'body': 'b'},
            headers={'Authorization': 'Bearer ' + TOKEN})
        self.assertEqual(response.status, 202)
        self.assertEqual(await response.json(), {'status': 'sent'})
        self.assertEqual(self.backend.calls, [{'title': 't', 'body': 'b'}])

    async def test_invalid_json_and_shape(self):
        headers = {'Authorization': 'Bearer ' + TOKEN}
        for data in (b'{broken', b'[]', b''):
            response = await self.client.post('/notify', data=data, headers=headers)
            self.assertEqual(response.status, 400)
        response = await self.client.post('/notify', data='x' * (65 * 1024), headers=headers)
        self.assertEqual(response.status, 400)
        self.assertEqual(self.backend.calls, [])

    async def test_backend_statuses_pass_through(self):
        headers = {'Authorization': 'Bearer ' + TOKEN}
        for status, body in ((409, {'error': 'duplicate'}),
                             (429, {'status': 'queued', 'reason': 'rate'}),
                             (503, {'error': 'unbound'})):
            self.backend.response = (status, body)
            response = await self.client.post('/notify', json={'body': 'b'}, headers=headers)
            self.assertEqual(response.status, status)
            self.assertEqual(await response.json(), body)

    async def test_backend_exception_is_generic_503(self):
        self.backend.error = RuntimeError('secret internal detail')
        response = await self.client.post(
            '/notify', json={'body': 'b'},
            headers={'Authorization': 'Bearer ' + TOKEN})
        self.assertEqual(response.status, 503)
        self.assertEqual(await response.json(), {'error': 'unavailable'})
        self.assertNotIn('secret', await response.text())

    async def test_constant_time_comparison_is_used(self):
        from unittest.mock import patch
        with patch('notify_http.hmac.compare_digest', wraps=__import__('hmac').compare_digest) as compare:
            response = await self.client.post(
                '/notify', json={'body': 'b'},
                headers={'Authorization': 'Bearer ' + TOKEN})
        self.assertEqual(response.status, 202)
        compare.assert_called_once()


if __name__ == '__main__':
    unittest.main()
