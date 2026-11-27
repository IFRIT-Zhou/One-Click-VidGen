"""Authenticated loopback Streamable HTTP; remote access via secure tunnel."""
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager

from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route


def create_http_app(server, token):
    if len(token) < 32 or not token.isascii() or any(c.isspace() for c in token):
        raise ValueError('HTTP token must be at least 32 ASCII characters without whitespace')
    manager = StreamableHTTPSessionManager(server, stateless=True, json_response=True)

    class Endpoint:
        async def __call__(self, scope, receive, send):
            headers = dict(scope.get('headers', []))
            # Not a browser API: reject cross-origin requests even with a token.
            if b'origin' in headers:
                await Response(status_code=403)(scope, receive, send)
                return
            if not hmac.compare_digest(headers.get(b'authorization', b''),
                                       ('Bearer ' + token).encode('ascii')):
                await Response(status_code=401, headers={'WWW-Authenticate': 'Bearer'})(scope, receive, send)
                return
            # Log protocol names only, never headers, IDs, arguments or responses.
            started = time.monotonic()
            method = 'unknown'
            status = None
            body = bytearray()
            known = {'initialize', 'notifications/initialized', 'tools/list', 'tools/call',
                     'resources/list', 'resources/read', 'resources/templates/list',
                     'prompts/list', 'ping', 'notifications/cancelled'}
            async def receive_logged():
                nonlocal method
                message = await receive()
                if message['type'] == 'http.request':
                    if len(body) <= 65536:
                        body.extend(message.get('body', b''))
                    if not message.get('more_body', False):
                        try:
                            value = json.loads(body)
                            candidate = value.get('method') if isinstance(value, dict) else None
                            method = candidate if candidate in known else 'other'
                        except (ValueError, UnicodeError):
                            method = 'unparsed'
                        body.clear()
                        logging.warning('MCP HTTP received method=%s', method)
                return message
            async def send_logged(message):
                nonlocal status
                if message['type'] == 'http.response.start':
                    status = message['status']
                await send(message)
            try:
                await manager.handle_request(scope, receive_logged, send_logged)
            finally:
                logging.warning('MCP HTTP completed method=%s status=%s elapsed=%.3fs',
                                method, status, time.monotonic() - started)

    @asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    return Starlette(routes=[Route('/mcp', Endpoint(), methods=['POST', 'GET', 'DELETE'])],
                     lifespan=lifespan)
